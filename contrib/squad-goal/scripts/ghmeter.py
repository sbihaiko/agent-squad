#!/usr/bin/env python3
"""The `gh` a run session runs: one call-log line per call, naming the caller and the GraphQL points it cost (#3145).

A child session reaches GitHub with its own `gh` calls, and each one spends points with no record: on 2026-12-02 the
hourly GraphQL budget fell 3300 points past every line in the three profiles' api.log. This module is installed as `gh`
first on a session's PATH (`session-bin/gh`), so every call the session makes comes through here:

* the real `gh` runs with the same argv, and its stdout, its stderr and its exit code go back untouched;
* before and after, the GraphQL pool's own `remaining` is read (`gh api rate_limit`, which spends no point of either
  pool), and the difference is the cost of the call;
* one api.log line names the caller (`SG_GH_CALLER`, the run id; else `SG_GH_PASS`; else `unattributed`) and the state
  directory the line lands in (`SG_GH_LOG_DIR`, else `$SG_STATE`), the same line every door writes (ghread.log_call).

A REST call (`gh api <route>`) spends no GraphQL point, so it is not measured; it is still one line, at cost `-`. A local
verb (`gh --version`, `gh help`) reaches no GitHub, so it writes no line. A call already carrying the door's marker
(`SG_GH_DOOR`) is logged once, by the door.

The two readings and the call run under one lock (`$SG_STATE/ghmeter.lock`), so two sessions' calls do not take each
other's points: the deltas partition the hour, and their sum is the drop. A lock another caller holds past
`LOCK_WAIT_SECONDS` is no reading, never a wrong one: the line is written with cost `-`.

    ghmeter.py run -- <gh argv...>    # the shim: measure, run, log, pass the result through
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path

import ghread

CALLER_ENV = "SG_GH_CALLER"
LOG_DIR_ENV = "SG_GH_LOG_DIR"
DOOR_ENV = "SG_GH_DOOR"          # the door already logs its own call: never a second line
REAL_ENV = "SG_REAL_GH"          # the real `gh`, for a caller that knows it
LOCK_NAME = "ghmeter.lock"
LOCK_WAIT_SECONDS = 5.0
LOCAL_VERBS = {"help", "version", "completion", "alias", "config", "extension", "browse"}
POOL = ["api", "rate_limit", "--jq", ".resources.graphql.remaining"]


def _clean(text: str) -> str:
    """One log field with no whitespace or quote, so a line always splits into its eight fields."""
    return "".join(c if c.isalnum() or c in "._/?:=&-%" else "." for c in text)


SHIM = Path(__file__).resolve().parent / "session-bin" / "gh"


def real_gh(env: dict[str, str] | None = None) -> str:
    """The `gh` this shim stands in front of: `SG_REAL_GH`, else the first `gh` on PATH that is not this shim.

    The shim's own path is known from this module's location, never from `argv[0]`: the shim execs this module, so
    `argv[0]` names the module. A session's PATH carries the shim first, so a resolution that did not skip it by its own
    resolved path would find the shim and recurse through it forever."""
    env = env if env is not None else os.environ
    if named := env.get(REAL_ENV):
        return named
    for part in env.get("PATH", "").split(os.pathsep):
        if not part:
            continue
        candidate = Path(part) / "gh"
        try:
            found = candidate.is_file() and os.access(candidate, os.X_OK)
            same = candidate.resolve() == SHIM
        except OSError:
            continue
        if found and not same:
            return str(candidate)
    return "gh"


def caller(env: dict[str, str] | None = None) -> str:
    """The caller a line names: the run id a session carries, else the pass, else never a guess."""
    env = env if env is not None else os.environ
    name = env.get(CALLER_ENV) or env.get("SG_GH_PASS") or ""
    return name if ghread.valid_pass(name) else ghread.UNATTRIBUTED


def state_dir(env: dict[str, str] | None = None) -> Path:
    """Where the line lands: the session's own log directory, else `$SG_STATE`, else the loop's default."""
    env = env if env is not None else os.environ
    named = env.get(LOG_DIR_ENV) or env.get("SG_STATE")
    return Path(named) if named else ghread.state_dir()


def is_local(args: list[str]) -> bool:
    """0 when the call reaches no GitHub at all (`--version`, `gh help`): a local verb writes no line, because no points
    were spent and no call was made."""
    words = [a for a in args if not a.startswith("-")]
    return not words or words[0] in LOCAL_VERBS


def spends_graphql(args: list[str]) -> bool:
    """0 when the call may spend GraphQL points, so the pool is read around it. A local verb and a REST `api` route
    spend none, and two extra reads on every `gh api` would be pure cost."""
    words = [a for a in args if not a.startswith("-")]
    if not words or words[0] in LOCAL_VERBS:
        return False
    if words[0] == "api":
        return len(words) > 1 and words[1].startswith("graphql")
    return True


def route_of(args: list[str]) -> str:
    """The route a line names: the `api` route itself, else the verb and its first word (`issue.view`)."""
    words = [a for a in args if not a.startswith("-")]
    if not words:
        return "gh"
    if words[0] == "api" and len(words) > 1:
        return _clean(words[1])
    return _clean(".".join(words[:2]))


def remaining(real: str, env: dict[str, str]) -> int | None:
    """The GraphQL points left this hour, as GitHub's own rate-limit read reports them, or None when it cannot say.

    `api rate_limit` spends no point of either pool, so the reading around a call costs nothing but the two requests."""
    try:
        p = subprocess.run([real, *POOL], capture_output=True, text=True, timeout=30, env=env)
        text = p.stdout.strip()
        return int(text) if p.returncode == 0 and text.isdigit() else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


@contextlib.contextmanager
def _measure_lock(directory: Path):
    """One caller measures at a time, so the deltas partition the hour. A lock held past the wait yields None: the call
    still runs, and its line carries no points rather than another caller's."""
    held = None
    try:
        import fcntl
        directory.mkdir(parents=True, exist_ok=True)
        handle = (directory / LOCK_NAME).open("a+")
        deadline = 0.0
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = handle
                break
            except OSError:
                if deadline == 0.0:
                    deadline = time.monotonic() + LOCK_WAIT_SECONDS
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
    except OSError:
        held = None
    try:
        yield held is not None
    finally:
        if held is not None:
            with contextlib.suppress(OSError):
                import fcntl
                fcntl.flock(held, fcntl.LOCK_UN)
            held.close()


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] != "run" or argv[2] != "--":
        sys.stderr.write(f"usage: {argv[0] if argv else 'ghmeter.py'} run -- <gh argv...>\n")
        return 64
    args = argv[3:]
    env = dict(os.environ)
    real = real_gh(env)
    if env.get(DOOR_ENV) or is_local(args):
        return subprocess.run([real, *args], env=env).returncode
    state = state_dir(env)
    who = caller(env)
    route = route_of(args)
    measured = spends_graphql(args)
    before = after = None
    with _measure_lock(state) as holding:
        if measured and holding:
            before = remaining(real, env)
        p = subprocess.run([real, *args], capture_output=True, env=env)
        if measured and holding:
            after = remaining(real, env)
    sys.stdout.buffer.write(p.stdout)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(p.stderr)
    sys.stderr.buffer.flush()
    cost = None
    if before is not None and after is not None and after <= before:
        cost = before - after
    transport = "GraphQL" if cost else "REST"
    ghread.log_call(state, route, ghread.MISS, ghread.ANSWER if p.returncode == 0 else ghread.FAILED,
                    transport=transport, pass_name=who, cost=cost, remaining=after)
    return p.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv))
