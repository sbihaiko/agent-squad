"""Every GraphQL call on the machine writes one line with its caller and its points, and one command reads them back
(#3145).

The loop's drivers already spend through the door, so their calls reach `api.log`. What the log did not carry is the
points of a *refused* call: GitHub answers a rate-limit refusal with its own headers, and the remaining points sit in
`x-ratelimit-remaining`. And what did not exist is a reader over every profile at once: the hub, a run session and a
landing pass each spend, and one profile's log answers for one profile only.

Everything here is driven through the seam: a log written as text, and a clock the test sets.
"""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "contrib/squad-goal/scripts"

RATE_LIMIT_MESSAGE = "API rate limit exceeded for user ID 122891372."


def _load(name: str, path: Path):
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader, f"cannot load {path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ghread = _load("ghread", SCRIPTS / "ghread.py")


def _refusal_with_headers(remaining: int) -> str:
    """A GraphQL rate-limit refusal as `gh api --include` hands it over: the headers, then the errors body."""
    body = f'{{"data":null,"errors":[{{"message":"{RATE_LIMIT_MESSAGE}"}}]}}'
    return (f"HTTP/2.0 200 \r\nx-ratelimit-resource: graphql\r\nx-ratelimit-remaining: {remaining}\r\n"
            f"x-ratelimit-used: {5000 - remaining}\r\n\r\n{body}")


def _line(at: float, transport: str, route: str, outcome: str, who: str, cost: int | None) -> str:
    return ghread.call_line(ghread.Call(at, transport, route, "miss", outcome, who, cost, None))


def _profile(root: Path, name: str, lines: list[str]) -> Path:
    d = root / name if name else root
    d.mkdir(parents=True, exist_ok=True)
    (d / ghread.LOG_FILE).write_text("".join(line + "\n" for line in lines))
    return d


def test_a_refused_graphql_read_carries_the_remaining_points_its_headers_name() -> None:
    """Item 6: a `RATE_LIMIT` answer is logged with the points the pool had left at that instant."""
    out = ghread._graphql_outcome(ghread.Transport(rc=0, body=_refusal_with_headers(17)))

    assert out.is_refused
    assert out.remaining == 17


def test_an_answer_that_names_no_remaining_header_stays_unknown_never_zero() -> None:
    """A transport that hands back the body alone is not a call worth zero points."""
    out = ghread._graphql_outcome(ghread.Transport(rc=0, body='{"data":null,"errors":[{"message":"boom"}]}'))

    assert out.is_refused
    assert out.remaining is None


def test_the_cost_report_sums_the_points_of_each_caller_over_the_window(tmp_path: Path) -> None:
    """Items 4 and 7: points and calls per minute, one entry per caller, the heaviest first."""
    now = 1_800_000_000.0
    root = tmp_path
    _profile(root, "agent-squad", [
        _line(now - 60, "GraphQL", "graphql", "answer", "board-states", 1),
        _line(now - 30, "GraphQL", "graphql", "answer", "board-states", 4),
        _line(now - 60, "GraphQL", "graphql", "answer", "reconcile", 2),
        _line(now - 9000, "GraphQL", "graphql", "answer", "reconcile", 40),   # outside the hour: not counted
        _line(now - 60, "REST", "repos/o/r/issues", "answer", "health", 7),   # not a GraphQL call
    ])

    report = ghread.cost_report(minutes=60, root=root, clock=lambda: now)

    assert len(report) == 1
    profile = report[0]
    assert profile.name == "agent-squad"
    assert [(c.caller, c.points, c.calls) for c in profile.callers] == [("board-states", 5, 2), ("reconcile", 2, 1)]
    assert profile.callers[0].per_min == round(2 / 60, 1)


def test_the_cost_report_reads_the_root_log_beside_every_profile(tmp_path: Path) -> None:
    """The hub and a hand pass spend with no profile loaded, so the root log is a spender of its own."""
    now = 1_800_000_000.0
    root = tmp_path
    _profile(root, "", [_line(now - 60, "GraphQL", "graphql", "answer", "hub", 3)])
    _profile(root, "agent-squad", [_line(now - 60, "GraphQL", "graphql", "answer", "board-states", 1)])

    report = ghread.cost_report(minutes=60, root=root, clock=lambda: now)

    assert {p.name for p in report} == {"(no profile)", "agent-squad"}
    assert sum(c.points for p in report for c in p.callers) == 4


def test_a_call_whose_points_are_unknown_counts_its_calls_and_no_points(tmp_path: Path) -> None:
    """A line written before the points columns, or a refusal with no header, is a call with no reading, never a zero."""
    now = 1_800_000_000.0
    root = tmp_path
    _profile(root, "agent-squad", [
        _line(now - 60, "GraphQL", "graphql", "answer", "board-states", None),
        _line(now - 60, "GraphQL", "graphql", "answer", "board-states", 2),
    ])

    caller = ghread.cost_report(minutes=60, root=root, clock=lambda: now)[0].callers[0]

    assert (caller.calls, caller.points, caller.unpriced) == (2, 2, 1)


def test_a_process_that_reads_on_its_own_writes_the_line_naming_itself(monkeypatch, tmp_path: Path) -> None:
    """Item 2: the hub reads for itself, so its read is logged as `hub` and never as `unattributed`."""
    monkeypatch.setenv(ghread.STATE_ENV, str(tmp_path))

    out = ghread.rest_read("repos/o/r/issues", lambda route: ghread.Transport(rc=0, body="[]"), pass_name="hub")

    assert out.is_answer
    (line,) = (tmp_path / ghread.LOG_FILE).read_text().splitlines()
    call = ghread.parse_call(line)
    assert call is not None
    assert (call.transport, call.pass_name, call.outcome) == ("REST", "hub", "answer")


def test_a_failed_read_on_its_own_still_writes_its_line(monkeypatch, tmp_path: Path) -> None:
    """A call that never reached GitHub is a failure with a line, so the hour reads "failed", not "quiet"."""
    monkeypatch.setenv(ghread.STATE_ENV, str(tmp_path))

    out = ghread.rest_read("repos/o/r/issues", lambda route: ghread.Transport(rc=1, detail="no network"), pass_name="hub")

    assert not out.is_answer
    call = ghread.parse_call((tmp_path / ghread.LOG_FILE).read_text().splitlines()[0])
    assert call is not None and call.outcome == "failed"


def test_the_cli_prints_one_line_per_caller_and_a_total_per_profile(tmp_path: Path, capsys) -> None:
    """Item 4 is one command, so the reader has a verb of its own and prints what it read."""
    line = _line(time.time() - 60, "GraphQL", "graphql", "answer", "board-states", 3)
    _profile(tmp_path, "agent-squad", [line])

    rc = ghread.main(["ghread.py", "--costs", "--root", str(tmp_path)])

    out = capsys.readouterr().out
    assert rc == 0
    assert "agent-squad" in out and "board-states" in out
    assert "3" in out

