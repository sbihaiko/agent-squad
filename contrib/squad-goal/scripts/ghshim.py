#!/usr/bin/env python3
"""The one door a session's `gh` passes through (#3145).

A run session's agent runs `gh` on its own -- a read of an issue, a `pr view`, a `gh api` of a route. Those calls spend
points with no line in any `api.log`, so the loop reads "the machine is quiet" while a session spends the hour. The
shim stands first on the session's PATH (`claude-sandboxed.sh`), writes one call-log line as the run it belongs to, and
hands the same argv to the real `gh` with the same exit code and the same bytes on each stream.

Where the points come from: GitHub puts its reading in the `x-ratelimit-remaining` header, which `gh api --include`
prints in front of the body. The shim adds `--include` to a `gh api` call whose stdout is a pipe, reads the header,
strips the block before the caller sees it, and logs what it read. A call that hands back no header -- any gh verb that
is not `gh api`, whose request the shim cannot see -- is logged as a call with no points, never as a call worth zero.

It never changes an outcome. A missing real `gh`, an unwritable state folder or a body it cannot split hands the call
to `gh` unchanged and writes no line: the log is a measurement, and a measurement never costs a call.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import ghread

SHIM_ENV = "SG_REAL_GH"          # the real binary, when a caller pins it
RUN_DIR = r"/runs/run-\d{8}-\d{6}-[0-9a-f]+"
SESSION = "session"              # the caller of a gh call that belongs to no run (an operator session, a hand pass)


def real_gh(argv0: str | None = None) -> str | None:
    """The `gh` the shim hands the call to: `$SG_REAL_GH`, else the first `gh` on `PATH` that is not this shim.

    The shim's own directory is skipped by path, never by name: a second copy of the shim earlier on `PATH` would
    otherwise call itself, and a session would spend the whole call in a loop."""
    pinned = os.environ.get(SHIM_ENV, "")
    if pinned and os.path.isfile(pinned):
        return pinned
    here = Path(__file__).resolve().parent
    mine = (here / "gh-shim").resolve()
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d:
            continue
        found = Path(d).resolve() / "gh"
        if found == mine / "gh" or not found.is_file() or not os.access(found, os.X_OK):
            continue
        return str(found)
    return shutil.which("gh")


def caller() -> str:
    """The run that makes the call: its id from the worktree path, else the pass that exported one, else `session`.

    A child works inside `runs/run-<id>/ws/...`, so the path is the run's own name and needs no env handed down (#3145).
    The path is read from `PWD`, never from a guess about where a child may stand."""
    found = re.search(RUN_DIR, os.environ.get("PWD", os.getcwd()))
    if found:
        return found.group(0).rsplit("/", 1)[-1]
    return ghread.current_pass() if os.environ.get(ghread.PASS_ENV) else SESSION


_WRITE_METHODS = {"POST", "PATCH", "PUT", "DELETE"}
# The gh verbs that change GitHub without a method flag, as the interface check names them (#8).
_WRITE_VERBS = {
    ("pr", "comment"), ("pr", "merge"), ("pr", "close"), ("pr", "reopen"), ("pr", "create"), ("pr", "edit"),
    ("pr", "ready"), ("pr", "review"), ("issue", "comment"), ("issue", "close"), ("issue", "reopen"),
    ("issue", "create"), ("issue", "edit"), ("issue", "delete"), ("issue", "transfer"), ("issue", "pin"),
    ("issue", "unpin"), ("project", "item-add"), ("project", "item-edit"), ("project", "item-archive"),
    ("label", "create"), ("label", "edit"), ("label", "delete"), ("release", "create"), ("release", "edit"),
}


def is_write(args: list[str]) -> bool:
    """Whether the call changes GitHub, so its line is a write and never a snapshot miss (#1328, #3145)."""
    if not args:
        return False
    for i, a in enumerate(args):
        if a in ("-X", "--method") and i + 1 < len(args) and args[i + 1].upper() in _WRITE_METHODS:
            return True
        if a.startswith("--method=") and a.partition("=")[2].upper() in _WRITE_METHODS:
            return True
    return tuple(args[:2]) in _WRITE_VERBS


def transport_of(args: list[str]) -> str:
    """`GraphQL` for the one request a `gh api graphql` makes, `REST` for a `gh api` route, `gh` for gh's own verbs."""
    if not args:
        return "gh"
    if args[0] != "api":
        return "gh"
    return "GraphQL" if "graphql" in args else "REST"


# The `gh api` flags whose value is the next token, so the route is not mistaken for `POST` or a header (#3145).
_VALUE_FLAGS = {"-X", "--method", "-H", "--header", "-f", "--raw-field", "-F", "--field", "-q", "--jq",
                "-t", "--template", "--input", "--cache", "--hostname"}


def route_of(args: list[str]) -> str:
    """The route the log names: the `gh api` path, or the verb a caller ran (`issue:view`). One token, never a space."""
    if args and args[0] == "api":
        it = iter(args[1:])
        for a in it:
            if a in _VALUE_FLAGS:
                next(it, None)
                continue
            if a.startswith("-"):
                continue
            return "".join(a.split())
        return "api"
    return ":".join(a for a in args[:2] if not a.startswith("-")) or "gh"


def with_include(args: list[str]) -> bool:
    """Whether the shim inserts `--include`: only a `gh api` call it can split, never one that already asks, never a tty.

    A caller that reads a body gets the body: the block is stripped before stdout. A terminal keeps gh's own rendering,
    because a person reading a page is not a measurement and gh colors what it prints."""
    if not args or args[0] != "api" or "--include" in args or "-i" in args:
        return False
    if "--paginate" in args or "--slurp" in args:
        return False   # a page's own header block would follow the one the shim strips
    return not sys.stdout.isatty()


def graphql_points(headers: dict[str, str]) -> int | None:
    """The points the response names, and only when it names the GraphQL pool.

    `x-ratelimit-remaining` answers for the pool the request spent (`x-ratelimit-resource`): a REST call's header is the
    core pool, and writing it in a column the GraphQL report reads would misprice the hour (#3145)."""
    if headers.get("x-ratelimit-resource", "").strip().lower() != "graphql":
        return None
    value = headers.get("x-ratelimit-remaining", "").strip()
    return int(value) if value.isdigit() else None


def graphql_cost(body: str) -> int | None:
    """The points a GraphQL answer says it cost, when the answer still carries `data.rateLimit.cost` on stdout.

    A caller that filtered the body with `-q` or `--template` left no field to read, and the shim never re-runs the call
    to find one: the cost is then unknown, never guessed (#3145)."""
    import json

    try:
        value = json.loads(body)
    except ValueError:
        return None
    limit = ((value.get("data") if isinstance(value, dict) else None) or {})
    number = (limit.get("rateLimit") or {}).get("cost") if isinstance(limit, dict) else None
    return number if isinstance(number, int) and not isinstance(number, bool) else None


def strip_headers(body: str) -> tuple[str, dict[str, str]]:
    """The body without the header block `--include` put in front of it, and the headers, names lowercased."""
    if not body.startswith("HTTP/"):
        return body, {}
    head, sep, rest = body.partition("\r\n\r\n")
    if not sep:
        head, sep, rest = body.partition("\n\n")
    if not sep:
        return body, {}
    headers: dict[str, str] = {}
    for line in head.splitlines()[1:]:
        name, _, value = line.partition(":")
        if name.strip():
            headers[name.strip().lower()] = value.strip()
    return rest, headers


def main(argv: list[str]) -> int:
    args = argv[1:]
    gh = real_gh(argv[0] if argv else None)
    if gh is None:
        sys.stderr.write("ghshim: no gh on PATH\n")
        return 127
    include = with_include(args)
    call = ([gh, args[0], "--include", *args[1:]] if include else [gh, *args])
    try:
        done = subprocess.run(call, capture_output=True, text=True, check=False)
    except OSError as exc:
        sys.stderr.write(f"ghshim: {exc}\n")
        return 127
    body, remaining, cost = done.stdout, None, None
    if include:
        body, headers = strip_headers(done.stdout)
        remaining = graphql_points(headers)
    if transport_of(args) == "GraphQL":
        cost = graphql_cost(body)
    log(args, remaining, done.returncode, cost)
    sys.stdout.write(body)
    sys.stderr.write(done.stderr)
    return done.returncode


def log(args: list[str], remaining: int | None, rc: int, cost: int | None = None) -> None:
    """One line in the profile's `api.log`. It never raises: a log the call cannot write is a lost line, not a lost call."""
    outcome = ghread.ANSWER if rc == 0 else ghread.REFUSED
    try:
        ghread.log_call(None, route_of(args), ghread.WRITE if is_write(args) else ghread.MISS, outcome,
                        transport=transport_of(args), pass_name=caller(), remaining=remaining, cost=cost)
    except Exception:   # noqa: BLE001 - the call outranks the line, whatever went wrong in the writer
        return


if __name__ == "__main__":
    sys.exit(main(sys.argv))
