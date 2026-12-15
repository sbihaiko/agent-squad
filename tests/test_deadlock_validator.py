"""The dependency graph's deadlock validator and its read-only audit (#1983).

An edge "A blocked by B" makes A ineligible while B is open, or while B is closed without delivery. The validator is a
pure function: it takes the graph the reads already hold and the proposed edges, and it returns one verdict. A cycle or a
self-edge is invalid; a blocker the reads could not prove is unknown, never valid; an owner hold is held with its actor.

Every case builds its graph by hand. No case reaches GitHub.
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "contrib/squad-goal/scripts/deadlock.py"

_spec = importlib.util.spec_from_file_location("deadlock", MODULE)
deadlock = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(deadlock)

A, B, C, S, L = "o/r#1", "o/r#2", "o/r#3", "o/r#4", "o/r#5"


def node(kind="task", open=True, delivered=False, parent=None, blockers=(), complete=True, read=True, hold=None,
         outside_loop=False):
    return {"kind": kind, "open": open, "delivered": delivered, "parent": parent, "blockers": list(blockers),
            "complete": complete, "read": read, "hold": hold, "outside_loop": outside_loop}


DEADLOCK_CLASSES = [
    pytest.param({A: node(blockers=[B]), B: node()}, [(B, A)], "invalid", id="plain-cycle"),
    pytest.param({A: node()}, [(A, A)], "invalid", id="self-edge"),
    pytest.param({S: node(kind="spec"), A: node(parent=S)}, [(A, S)], "invalid", id="implicit-parent-child-wait"),
    pytest.param({L: node(kind="loop-bug"), A: node()}, [(L, A)], "invalid", id="loop-bug-blocked-by-dispatch-work"),
    pytest.param({L: node(kind="loop-bug"), A: node(outside_loop=True)}, [(L, A)], "valid",
                 id="loop-bug-blocked-by-work-outside-the-loop"),
    pytest.param({A: node()}, [(A, B)], "unknown", id="edge-to-an-issue-never-read"),
    pytest.param({A: node(), B: node(read=False)}, [(A, B)], "unknown", id="edge-to-an-issue-whose-read-failed"),
    pytest.param({A: node(), B: node(complete=False)}, [(A, B)], "unknown", id="blocker-page-missing"),
    pytest.param({A: node(), B: node(hold="owner")}, [(A, B)], "held", id="open-owner-hold"),
    pytest.param({A: node(), B: node(open=False, delivered=False)}, [(A, B)], "held",
                 id="closed-without-delivery"),
    pytest.param({A: node(), B: node(open=False, delivered=True)}, [(A, B)], "valid", id="closed-and-delivered"),
    pytest.param({A: node(), B: node(), C: node()}, [(A, B), (B, C)], "valid", id="plain-chain"),
]


@pytest.mark.parametrize("graph, proposed, expected", DEADLOCK_CLASSES)
def test_each_deadlock_class_has_its_verdict(graph, proposed, expected):
    verdict = deadlock.validate(graph, proposed)
    assert verdict["status"] == expected, verdict
    if expected == "invalid":
        assert verdict["witness"], "an invalid edge names the path that closes the cycle"


def test_a_failed_read_is_never_valid():
    verdict = deadlock.validate({A: node()}, [(A, "o/r#99")])
    assert verdict["status"] == "unknown"


def test_an_owner_hold_names_its_actor():
    verdict = deadlock.validate({A: node(), B: node(hold="owner")}, [(A, B)])
    assert verdict["status"] == "held" and verdict["actor"] == "owner"


def test_two_edges_that_make_a_cycle_together_are_invalid_as_a_batch():
    assert deadlock.validate({A: node(), B: node()}, [(A, B)])["status"] == "valid"
    assert deadlock.validate({A: node(), B: node()}, [(B, A)])["status"] == "valid"
    assert deadlock.validate({A: node(), B: node()}, [(A, B), (B, A)])["status"] == "invalid"


def test_issue_twelve_of_one_repository_is_never_issue_twelve_of_another():
    graph = {"o/a#12": node(), "o/b#12": node(blockers=["o/a#12"])}
    assert deadlock.validate(graph, [("o/a#12", "o/b#12")])["status"] == "invalid"
    assert deadlock.validate({"o/a#12": node()}, [("o/a#12", "o/b#12")])["status"] == "unknown"


def test_a_missing_page_is_unknown_for_its_component_only():
    graph = {A: node(complete=False), B: node(), C: node(), S: node(kind="spec")}
    assert deadlock.validate(graph, [(A, B)])["status"] == "unknown"
    assert deadlock.validate(graph, [(C, S)])["status"] == "valid"


def _audit_cli(tmp_path, issues):
    path = tmp_path / "issues.json"
    path.write_text(json.dumps(issues))
    out = subprocess.run([sys.executable, str(MODULE), "audit", str(path)], capture_output=True, text=True, check=True).stdout
    return out.splitlines()


def test_a_drain_audit_reports_a_loop_bug_on_dispatch_work_as_one_alert(tmp_path):
    issues = [
        {"repo": "o/r", "number": 1, "state": "open", "labels": [{"name": "loop-bug"}], "parent": None,
         "blocked_by_edges": [{"repo": "o/r", "number": 2, "state": "open"}], "blocked_by_complete": True},
        {"repo": "o/r", "number": 2, "state": "open", "labels": [{"name": "bug"}], "parent": None,
         "blocked_by_edges": [], "blocked_by_complete": True},
    ]
    alerts = _audit_cli(tmp_path, issues)
    assert len(alerts) == 1 and alerts[0].startswith("ALERT "), alerts
    assert "o/r#1" in alerts[0] and "o/r#2" in alerts[0], alerts[0]


def test_a_drain_audit_is_silent_for_a_loop_bug_with_no_open_dispatch_work(tmp_path):
    issues = [
        {"repo": "o/r", "number": 1, "state": "open", "labels": [{"name": "loop-bug"}], "parent": None,
         "blocked_by_edges": [], "blocked_by_complete": True},
    ]
    assert _audit_cli(tmp_path, issues) == []


def test_verdict_of_agrees_with_validate_for_a_shared_component():
    issues = [
        {"repo": "o/r", "number": 1, "state": "open", "labels": [], "parent": None,
         "blocked_by_edges": [{"repo": "o/r", "number": 2, "state": "open"}], "blocked_by_complete": True},
        {"repo": "o/r", "number": 2, "state": "open", "labels": [{"name": "frozen:owner"}], "parent": None,
         "blocked_by_edges": [], "blocked_by_complete": True},
    ]
    via_validate = deadlock.validate(deadlock.graph_of(issues), [("o/r#1", "o/r#2")])
    via_verdict = deadlock.verdict_of(issues, "o/r", 1)
    assert via_verdict["status"] == via_validate["status"] == "held"
    assert via_verdict["actor"] == via_validate["actor"] == "owner"


def test_the_audit_reports_each_cause_once(monkeypatch):
    issues = [
        {"repo": "o/r", "number": 1, "state": "open", "labels": [{"name": "loop-bug"}], "parent": None,
         "blocked_by_edges": [{"repo": "o/r", "number": 2, "state": "open"}], "blocked_by_complete": True},
        {"repo": "o/r", "number": 2, "state": "open", "labels": [{"name": "bug"}], "parent": None,
         "blocked_by_edges": [], "blocked_by_complete": True},
    ]

    def no_github(*_args, **_kwargs):
        raise AssertionError("the audit reads only the issues it is given")

    monkeypatch.setattr("subprocess.run", no_github)
    causes = deadlock.audit(issues)
    assert [c["status"] for c in causes] == ["invalid"]
    assert deadlock.new_causes(causes, seen=set()) == causes
    assert deadlock.new_causes(causes, seen={c["cause"] for c in causes}) == []


# --- #3173: a closed parent the open-issue read omits holds no ticket ----------------------------------------------------


def _issue(number, parent=None, parent_state=..., labels=(), complete=True, state="open"):
    """One issue of a pass's read. `parent_state` is set only when the caller gives it, as the read does for a parent."""
    issue = {"repo": "o/r", "number": number, "state": state, "labels": [{"name": x} for x in labels],
             "parent": parent, "blocked_by_edges": [], "blocked_by_complete": complete}
    if parent_state is not ...:
        issue["parent_state"] = parent_state
    return issue


def test_a_closed_parent_the_read_omits_holds_no_ticket():
    issues = [_issue(62, parent=83), _issue(81, parent=83),
              _issue(83, parent=84, parent_state="closed", labels=("spec",))]
    assert deadlock.verdict_of(issues, "o/r", 62)["status"] == "valid"
    assert deadlock.verdict_of(issues, "o/r", 81)["status"] == "valid"
    assert deadlock.audit(issues) == []


def test_a_closed_parent_joins_no_component():
    issues = [_issue(62, parent=83), _issue(83, parent=84, parent_state="closed", labels=("spec",)),
              _issue(90, parent=84, parent_state="closed", complete=False)]
    assert deadlock.verdict_of(issues, "o/r", 62)["status"] == "valid"
    assert deadlock.verdict_of(issues, "o/r", 90)["status"] == "unknown"


@pytest.mark.parametrize("parent_state", [..., None, "open"], ids=["omitted", "null", "open"])
def test_a_parent_the_read_omits_without_a_closed_state_stays_unknown(parent_state):
    issues = [_issue(62, parent=83), _issue(83, parent=84, parent_state=parent_state, labels=("spec",))]
    verdict = deadlock.verdict_of(issues, "o/r", 62)
    assert verdict["status"] == "unknown", verdict
    assert "o/r#84" in verdict["reasons"][0]


def test_a_ticket_blocked_by_its_closed_parent_is_no_cycle():
    issue = _issue(83, parent=84, parent_state="closed", labels=("spec",))
    issue["blocked_by_edges"] = [{"repo": "o/r", "number": 84, "state": "closed"}]
    assert deadlock.verdict_of([issue], "o/r", 83)["status"] == "valid"
