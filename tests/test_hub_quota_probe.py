"""A quota probe is not a login: the hub's `agy -p /quota` refresh must never open a browser.

A hub started from a checkout whose HOME carries no credential made agy fall back to its interactive OAuth flow, and
every dashboard refresh opened another Google account page. The probe now runs with a PATH whose `open` does nothing,
and a CLI that answers `not authenticated` reads as no quota at all.
"""
import importlib.util
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HUB_PY = ROOT / "contrib/squad-goal/scripts/hub.py"


@pytest.fixture(scope="module")
def hub():
    os.environ.setdefault("SG_REPO", "x/y")
    os.environ.setdefault("SG_OWNER", "x")
    os.environ.setdefault("SG_PROJECT", "4")
    os.environ["SG_HUB_DIR"] = tempfile.mkdtemp()
    spec = importlib.util.spec_from_file_location("hub_quota_probe", HUB_PY)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_probe_path_names_a_no_op_open(hub):
    d = hub.no_browser_dir()
    opener = Path(d) / "open"
    assert opener.exists()
    assert opener.stat().st_mode & stat.S_IXUSR
    out = subprocess.run(["sh", "-c", f"PATH={d}:$PATH command -v open"], capture_output=True, text=True)
    assert out.stdout.strip() == str(opener)


def test_the_no_op_open_opens_nothing(hub):
    d = hub.no_browser_dir()
    marker = Path(tempfile.mkdtemp()) / "opened"
    r = subprocess.run(["sh", "-c", f"PATH={d}:$PATH open https://accounts.google.com && touch {marker}"],
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout == "" and marker.exists()   # the stub answered, and it printed no page


def test_an_unauthenticated_agy_reads_as_no_quota(hub, monkeypatch):
    """The CLI's own words for the case that opened the pages: the probe answers nothing, and it raises no window."""
    d = Path(tempfile.mkdtemp())
    agy = d / "agy"
    agy.write_text('#!/bin/sh\necho "Print mode: not authenticated, trying silent auth"\n'
                   'echo "Print mode: silent auth failed" >&2\nexit 1\n')
    agy.chmod(0o755)
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")
    assert hub.q_agy() is None


LOGIN_PROMPT = ("Authentication required. Please visit the URL to log in:\n"
                "  https://accounts.google.com/o/oauth2/auth?client_id=x\n\n"
                "Waiting for authentication (timeout 60s)...\n"
                "Or, paste the authorization code here and press Enter:\n")


@pytest.mark.parametrize("stream", ["output", "stderr"])
def test_an_expired_agy_login_names_the_login_not_a_timeout(hub, monkeypatch, stream):
    """The expired login: agy asks for an interactive login and waits past the probe's deadline. The Usage row must
    say the login expired and name the command that logs in again, never a bare timeout (#3138). The prompt rides
    stdout in the report and stderr in a live probe, so the probe reads both."""
    def fake_run(*a, **k):
        raise subprocess.TimeoutExpired(a[0], 20, **{stream: LOGIN_PROMPT})
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(hub, "quota", {})
    hub.quota_store("gemini", hub.q_agy)
    err = hub.quota_row("gemini")["err"]
    assert "login expired" in err.lower()
    assert "agy" in err and "log in" in err.lower()
    assert "timed out" not in err.lower()


def test_a_timeout_with_no_login_prompt_still_reads_as_a_timeout(hub, monkeypatch):
    """A probe that never asked for a login keeps its timeout reason, so the new login branch never hides a hang."""
    def fake_run(*a, **k):
        raise subprocess.TimeoutExpired(a[0], 20, output="", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(hub, "quota", {})
    hub.quota_store("gemini", hub.q_agy)
    assert "timed out" in hub.quota_row("gemini")["err"].lower()


CLAUDE_NO_WINDOW = '{"type":"result","subtype":"error_during_execution","is_error":true}\n'


def _broken_claude(*a, **k):
    return subprocess.CompletedProcess(a[0], 1, stdout=CLAUDE_NO_WINDOW,
                                       stderr="API Error: 401 authentication_error\nsecond line\n")


def test_a_claude_probe_with_no_rate_limit_event_records_why_the_row_is_stale(hub, monkeypatch):
    """A `claude -p` stream with no rate_limit_event used to read as None, and quota_store kept the old reading with
    no reason: a broken probe and an idle account read the same. The probe records its exit code, the result subtype
    and the first stderr line, and the Usage row shows them next to the age of the last reading (#3139)."""
    monkeypatch.setattr(subprocess, "run", _broken_claude)
    monkeypatch.setattr(hub, "quota", {"claude": {"windows": [{"label": "weekly", "pct": 88.0, "resets": None}],
                                                  "asof": time.time() - 95 * 3600}})
    hub.quota_store("claude", hub.q_claude)
    row = hub.quota_row("claude")
    err = row["err"]
    assert row["unavailable"] is True
    assert "no reading: the last one is 95 h old" in err   # the age of the last reading stays
    assert "exit 1" in err                                  # and the reason rides beside it
    assert "error_during_execution" in err
    assert "401 authentication_error" in err
    assert "second line" not in err                         # the first stderr line only


def test_a_broken_claude_probe_names_its_reason_with_no_prior_reading(hub, monkeypatch):
    """With no reading to keep, the row still names why the probe answered nothing, never a blank row."""
    monkeypatch.setattr(subprocess, "run", _broken_claude)
    monkeypatch.setattr(hub, "quota", {})
    hub.quota_store("claude", hub.q_claude)
    err = hub.quota_row("claude")["err"]
    assert "exit 1" in err and "error_during_execution" in err and "401 authentication_error" in err
