"""The `gh` a session finds first writes one call-log line and hands the call through (#3145).

The shim is the door for a run session: its agent runs `gh` itself, and those points reached no log. Every case drives
the shim against a stub `gh` script, so nothing here touches the network, and `SG_REAL_GH` names the stub.
"""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "contrib/squad-goal/scripts"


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
ghshim = _load("ghshim", SCRIPTS / "ghshim.py")

RUN = "run-20261203-123517-f9ddbd"


def _stub(tmp_path: Path, *, rc: int = 0, body: str = '{"number": 1}', remaining: int = 4321,
          resource: str = "graphql") -> Path:
    """A real `gh` stand-in: it prints the header block `--include` asks for, then the body, and exits `rc`."""
    p = tmp_path / "bin" / "gh"
    p.parent.mkdir(parents=True, exist_ok=True)
    head = (f"printf 'HTTP/2.0 200 OK\\r\\nx-ratelimit-resource: {resource}\\r\\n"
            f"x-ratelimit-remaining: {remaining}\\r\\n\\r\\n'")
    p.write_text(
        "#!/bin/sh\n"
        f'[ "$2" = "--include" ] && {head}\n'
        f"printf '%s' '{body}'\n"
        f"exit {rc}\n"
    )
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return p


def _log(tmp_path: Path) -> list[ghread.Call]:
    path = tmp_path / "state" / ghread.LOG_FILE
    if not path.exists():
        return []
    return [c for c in (ghread.parse_call(line) for line in path.read_text().splitlines()) if c is not None]


def _run(tmp_path: Path, argv: list[str], *, pwd: Path | None = None, rc: int = 0,
         body: str = '{"number": 1}', resource: str = "graphql") -> tuple[int, str]:
    stub = _stub(tmp_path, rc=rc, body=body, resource=resource)
    env = dict(os.environ, SG_REAL_GH=str(stub), SG_STATE=str(tmp_path / "state"), SG_GH_PASS="")
    env.pop("SG_GH_PASS", None)
    env["PWD"] = str(pwd or tmp_path)
    p = subprocess.run([sys.executable, str(SCRIPTS / "ghshim.py"), *argv],
                       capture_output=True, text=True, env=env, cwd=str(tmp_path))
    return p.returncode, p.stdout


def test_the_shim_names_the_run_it_works_for_by_the_worktree_path(tmp_path: Path) -> None:
    """Item 3: the caller is the run id, read from the path the child stands in, with no env handed down."""
    ws = tmp_path / "runs" / RUN / "ws"
    ws.mkdir(parents=True)
    env = dict(os.environ, PWD=str(ws))
    env.pop("SG_GH_PASS", None)

    saved = os.environ.copy()
    os.environ.update(env)
    try:
        assert ghshim.caller() == RUN
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_a_gh_api_call_is_logged_as_the_run_that_made_it(tmp_path: Path) -> None:
    rc, out = _run(tmp_path, ["api", "repos/o/r/issues/1"], pwd=tmp_path / "runs" / RUN / "ws")

    assert rc == 0
    assert out == '{"number": 1}'            # the header block never reaches the caller
    calls = _log(tmp_path)
    assert len(calls) == 1
    assert calls[0].pass_name == RUN
    assert calls[0].route == "repos/o/r/issues/1"
    assert calls[0].transport == "REST"


def test_a_rest_call_never_writes_the_core_pools_reading_in_the_graphql_column(tmp_path: Path) -> None:
    """Item 6 is the GraphQL pool's reading: a REST answer's header is the core pool and belongs in no GraphQL line."""
    _run(tmp_path, ["api", "repos/o/r/issues/1"], resource="core")

    assert _log(tmp_path)[0].remaining is None


def test_a_graphql_call_names_the_points_its_own_pool_had_left(tmp_path: Path) -> None:
    _run(tmp_path, ["api", "graphql", "-f", "query={rateLimit{cost remaining}}"])

    assert _log(tmp_path)[0].remaining == 4321


def test_a_graphql_answer_carries_the_cost_it_states(tmp_path: Path) -> None:
    """Item 1: the answer's own `data.rateLimit.cost` is the points the call spent."""
    body = '{"data":{"rateLimit":{"cost":7,"remaining":4300}}}'
    _run(tmp_path, ["api", "graphql", "-f", "query={rateLimit{cost}}"], body=body)

    assert _log(tmp_path)[0].cost == 7


def test_a_filtered_answer_names_no_cost_and_is_never_a_guess(tmp_path: Path) -> None:
    """`-q` leaves no field to read, and the shim never re-runs the call to find one."""
    _run(tmp_path, ["api", "graphql", "-q", ".data.rateLimit", "-f", "query={rateLimit{cost}}"], body="3584")

    assert _log(tmp_path)[0].cost is None


def test_a_graphql_call_is_logged_as_graphql(tmp_path: Path) -> None:
    _run(tmp_path, ["api", "graphql", "-f", "query={viewer{login}}"])

    assert _log(tmp_path)[0].transport == "GraphQL"


def test_a_verb_gh_answers_itself_is_logged_as_a_call_with_no_reading(tmp_path: Path) -> None:
    """A call the shim cannot see the headers of is a call, never a call worth zero points."""
    _run(tmp_path, ["issue", "view", "1"])

    call = _log(tmp_path)[0]
    assert (call.transport, call.route, call.remaining) == ("gh", "issue:view", None)


def test_a_call_that_changes_github_is_logged_as_a_write(tmp_path: Path) -> None:
    """A write in the miss column would read as a snapshot the cache did not hold (#1328)."""
    _run(tmp_path, ["api", "-X", "POST", "repos/o/r/issues/1/labels", "-f", "labels[]=bug"])
    _run(tmp_path, ["issue", "close", "1"])

    assert [c.cache for c in _log(tmp_path)] == ["write", "write"]


def test_a_flag_value_is_never_mistaken_for_the_route(tmp_path: Path) -> None:
    """A write names its route, not the `POST` that follows `-X`."""
    assert ghshim.route_of(["api", "-X", "POST", "repos/o/r/issues/1/labels", "-f", "labels[]=bug"]) == "repos/o/r/issues/1/labels"
    assert ghshim.route_of(["api", "--jq", ".x", "repos/o/r"]) == "repos/o/r"


def test_a_refused_call_keeps_its_exit_code_and_its_words(tmp_path: Path) -> None:
    rc, out = _run(tmp_path, ["api", "repos/o/r"], rc=1, body='{"message":"Not Found"}')

    assert rc == 1
    assert out == '{"message":"Not Found"}'


def test_the_shim_adds_include_only_to_a_gh_api_call_and_never_twice(tmp_path: Path) -> None:
    assert ghshim.with_include(["api", "repos/o/r"])
    assert not ghshim.with_include(["issue", "view", "1"])
    assert not ghshim.with_include(["api", "--include", "repos/o/r"])


def test_an_unwritable_state_folder_loses_the_line_and_never_the_call(tmp_path: Path) -> None:
    blocked = tmp_path / "state"
    blocked.write_text("not a folder")

    rc, out = _run(tmp_path, ["api", "repos/o/r"], pwd=tmp_path)

    assert rc == 0
    assert out == '{"number": 1}'
