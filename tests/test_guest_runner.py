"""The guest poller runner: one fresh `claude -p` session per due guest channel (SPEC 2682, #2830).

A fake connector stands for the claude.ai Slack connector, and a fake session runner stands for the sandboxed CLI. Every
id, `ts` and text here is a placeholder.
"""
import io
import json
import os
import shlex
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest
import yaml

from squad import guestrunner as G
from squad import gueststate
from squad import slackpoller as P

CLIENT = "U0CLIENT01"
WS = "T0CLIENT01"
CH = "C0CLISUP01"
OTHER = "C0CLIGEN01"
NOW = datetime(2026, 11, 24, 12, 0, 0, tzinfo=UTC)
SECRET = "SECRET-GUEST-TEXT-2830"

COMMITTED = {
    "version": 1,
    "project": {"language": "en-US", "persona": "iara"},
    "personas": [{"id": "iara", "name": "Iara", "voice": "Sulafat", "tone": "Warm and patient."}],
    "roles": [{"id": "colleague", "actions": ["status"]}],
    "workspaces": [],
}

LOCAL = {
    "version": 1,
    "workspaces": [
        {"id": WS, "label": "client-a", "class": "guest", "persona": "iara",
         "channels": [
             {"id": CH, "name": "support", "mode": "listen+speak", "speak": "draft",
              "roles": ["colleague"],
              "poll": {"mode": "two_state", "fast": "1m", "slow": "10m", "quiet_after": "10m",
                       "thread_open": "30m"}},
             {"id": OTHER, "name": "general", "mode": "listen",
              "poll": {"mode": "exponential", "floor": "5m", "ceiling": "1h", "factor": 2,
                       "idle_window": "15m", "thread_open": "30m"}},
         ]},
    ],
}


class FakeConnector:
    """A read returns the messages of a channel from `oldest`. A post counts as a write call, so a test can prove none
    was made."""

    def __init__(self, messages):
        self.messages = list(messages)
        self.reads = 0
        self.writes = 0

    def read(self, channel=None, oldest=None, limit=100):
        self.reads += 1
        page = [m for m in self.messages if oldest is None or float(m["ts"]) >= float(oldest)]
        return {"ok": True, "messages": page[:limit]}

    def post(self, channel, text):
        self.writes += 1
        return {"ok": True}


def message(ts, text=SECRET, user=CLIENT):
    return {"ts": ts, "user": user, "text": text}


def fake_session(connector, log=None):
    """A session runner: one read through the connector, returned as the CLI's JSON result."""
    def run(argv, **kwargs):
        if log is not None:
            log.append((argv, kwargs))
        page = connector.read(channel=CH)
        stdout = json.dumps({"type": "result", "result": json.dumps({"messages": page["messages"]})})
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
    return run


def make_docs(tmp_path, local=LOCAL):
    root = tmp_path / "repo"
    (root / "docs" / "squad").mkdir(parents=True)
    (root / "docs" / "squad" / "slack.yaml").write_text(yaml.safe_dump(COMMITTED))
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "slack.local.yaml").write_text(yaml.safe_dump(local))
    return root, profile


def make_runner(tmp_path, runner, shadow=True, log=None, local=LOCAL, deliver=None):
    root, profile = make_docs(tmp_path, local)
    state = tmp_path / "state"
    return G.GuestRunner(profile, root, state, shadow=shadow, runner=runner, log=(log or io.StringIO()).write,
                         deliver=deliver)


def deliver_to(connector):
    """The delivery path of a live runner: each delivered decision becomes one post through the connector."""
    def deliver(workspace, channel, message, decision):
        connector.post(channel, message.get("text"))
    return deliver


def prime(state, channel, at, local=LOCAL):
    """Poll one channel at `at`, so its next due time is one interval after `at`."""
    schedule = P.PollSchedule(state / gueststate.SCHEDULE_NAME, COMMITTED, local)
    schedule.polled(WS, channel, at)


def test_tick_starts_one_session_for_each_due_channel_only(tmp_path):
    launches = []
    runner = make_runner(tmp_path, fake_session(FakeConnector([]), launches))
    prime(runner.state_root, CH, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert len(launches) == 1
    assert OTHER in "".join(launches[0][0])
    assert CH not in "".join(launches[0][0])


def test_channel_before_next_due_starts_no_session(tmp_path):
    launches = []
    runner = make_runner(tmp_path, fake_session(FakeConnector([]), launches))
    prime(runner.state_root, CH, NOW - timedelta(seconds=30))
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    assert runner.tick(NOW) == []
    assert launches == []


def test_session_is_one_fresh_claude_print_call_under_the_sandbox(tmp_path):
    launches = []
    runner = make_runner(tmp_path, fake_session(FakeConnector([]), launches))
    runner.tick(NOW)
    argv = launches[0][0]
    assert argv[0] == G.WRAPPER
    assert argv[1] == "-p"
    assert "--no-session-persistence" in argv
    assert "--resume" not in argv and "--continue" not in argv
    settings = json.loads(argv[argv.index("--settings") + 1])
    pre = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    post = settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    assert "guestrunner" in pre and " pre" in pre
    assert "guestrunner" in post and " post " in post and str(runner.state_root) in post


def test_a_poll_session_loads_the_user_settings_that_hold_the_connector(tmp_path):
    """#2854: the CLI loads the claude.ai Slack connector only when its settings sources include the user's, so a poll
    session that asks for no settings source holds no Slack read tool."""
    argv = G.session_argv({"channel": CH, "limit": 100}, WS, tmp_path, tmp_path / "checkpoint.json")
    assert argv[argv.index("--setting-sources") + 1] == "user"


def test_session_answer_with_an_error_key_is_a_failed_poll_never_an_empty_page(tmp_path):
    """#2854: an answer that carries an error is a failed poll. Read as an empty page, it hides the failure as
    `decisions=0`."""
    def session(result, **outer):
        stdout = json.dumps({"type": "result", **outer, "result": result})
        return lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    with pytest.raises(G.SessionFailed):
        G.run_session(["claude"], tmp_path, session(json.dumps({"error": "no such channel"})))
    with pytest.raises(G.SessionFailed):
        G.run_session(["claude"], tmp_path, session("the connector call failed", is_error=True))


def test_a_fenced_json_answer_reads_as_the_bare_one(tmp_path):
    """#2854: a model that wraps its answer in a code fence still returns the page of the channel."""
    page = [{"ts": "1900000000.000100", "text": SECRET}]
    def session(text):
        stdout = json.dumps({"type": "result", "result": text})
        return lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    bare = json.dumps({"messages": page})
    assert G.run_session(["claude"], tmp_path, session(bare)) == page
    assert G.run_session(["claude"], tmp_path, session(f"```json\n{bare}\n```")) == page


CONNECTOR_PAGE = (
    "Avery (Message TS 1900000000.000100)\n"
    "The first placeholder line.\n"
    "\n"
    "Blair (Message TS 1900000001.000200, Thread TS 1900000000.000100)\n"
    "The second placeholder line.\n"
)


def session_of(result):
    """A session runner that answers one fixed result. Every text below is a placeholder."""
    stdout = json.dumps({"type": "result", "result": result})
    return lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")


def test_a_connector_text_page_reads_as_one_message_object_for_each_message(tmp_path):
    """#2855: the connector returns its page as one formatted text block, so a page of neutral text with one header
    line per message reads as one message object for each message."""
    page = G.run_session(["claude"], tmp_path, session_of(json.dumps({"messages": [CONNECTOR_PAGE]})))
    assert [m["ts"] for m in page] == ["1900000000.000100", "1900000001.000200"]
    assert [m["user"] for m in page] == ["Avery", "Blair"]
    assert [m["text"] for m in page] == ["The first placeholder line.", "The second placeholder line."]
    assert page[0].get("thread_ts") is None
    assert page[1]["thread_ts"] == "1900000000.000100"
    flat = G.run_session(["claude"], tmp_path, session_of(json.dumps({"messages": CONNECTOR_PAGE})))
    assert [m["ts"] for m in flat] == ["1900000000.000100", "1900000001.000200"]


def test_a_text_page_the_reader_cannot_understand_is_a_failed_poll(tmp_path):
    """#2855: a page whose shape the reader cannot understand is a failed poll, never an empty page."""
    with pytest.raises(G.SessionFailed):
        G.run_session(["claude"], tmp_path, session_of(json.dumps({"messages": ["a shape with no message"]})))


def test_a_text_page_poll_logs_a_decision_count_above_zero(tmp_path):
    """#2855: a channel that holds messages logs one decision count above zero, never `decisions=0`."""
    log = io.StringIO()
    runner = make_runner(tmp_path, session_of(json.dumps({"messages": [CONNECTOR_PAGE]})), log=log)
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert "poll " + CH + " decisions=2" in log.getvalue()


def post_hook_argv(argv):
    """The arguments of the `PostToolUse` hook of one session argv, as `hook_main` reads them. The word `hook` counts only
    after the module pair `-m squad.guestrunner`, so a wrapper named `hook...` never shifts the arguments."""
    settings = json.loads(argv[argv.index("--settings") + 1])
    command = settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    words = shlex.split(command)
    start = words.index("-m") + 2
    return words[words.index("hook", start) + 1:]


def session_with_a_read_then_no_page():
    """A session that runs its own read hook on the connector's page and then answers with no page at all. The model
    reformats the tool's page, and its answer shape varies from poll to poll."""
    def run(argv, **kwargs):
        read = {"tool_name": "mcp__claude_ai_Slack__slack_read_channel", "tool_input": {"channel_id": CH},
                "tool_response": {"messages": [CONNECTOR_PAGE], "next_cursor": "PLACEHOLDER-CURSOR",
                                  "redacted": False}}
        G.hook_main(post_hook_argv(argv), stdin=io.StringIO(json.dumps(read)), stdout=io.StringIO(),
                    stderr=io.StringIO())
        stdout = json.dumps({"type": "result", "result": "I read the page of the channel."})
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
    return run


def test_a_poll_reads_the_page_its_read_tool_returned_when_the_answer_is_no_page(tmp_path):
    """#2855: the model reformats the tool's page and the shape of its answer varies, so the runner reads the page the
    connector's read tool returned, which the `PostToolUse` hook keeps, and reads the answer only as a fallback."""
    log = io.StringIO()
    runner = make_runner(tmp_path, session_with_a_read_then_no_page(), log=log)
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert "poll " + CH + " decisions=2" in log.getvalue()


def test_a_poll_keeps_no_page_text_on_disk_after_it_reads_the_page(tmp_path):
    """#2855: the page the runner reads is transient, so no message text stays on disk after the poll (story 42)."""
    runner = make_runner(tmp_path, session_with_a_read_then_no_page())
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert page_files_left(runner.state_root / "sessions" / CH) == []


def page_files_left(folder):
    """Every file of one session folder that holds the kept page or an atomic-write temp of it."""
    return sorted(p.name for p in folder.iterdir()
                  if p.name == G.PAGE_NAME or p.name.startswith(f".{G.PAGE_NAME}."))


def session_with_a_read_then_failure(timeout):
    """A session that keeps its page, leaves an atomic-write temp as a killed hook would, and then fails: a non-zero exit,
    or a deadline the runner kills."""
    def run(argv, **kwargs):
        read = {"tool_name": "mcp__claude_ai_Slack__slack_read_channel", "tool_input": {"channel_id": CH},
                "tool_response": {"messages": [CONNECTOR_PAGE], "next_cursor": "PLACEHOLDER-CURSOR"}}
        G.hook_main(post_hook_argv(argv), stdin=io.StringIO(json.dumps(read)), stdout=io.StringIO(),
                    stderr=io.StringIO())
        (kwargs["cwd"] / f".{G.PAGE_NAME}.orphan").write_text(SECRET)
        if timeout:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="")
    return run


def test_a_failed_poll_keeps_no_page_text_on_disk(tmp_path):
    """#2855: a poll that fails after its read keeps no message text on disk either (story 42)."""
    log = io.StringIO()
    runner = make_runner(tmp_path, session_with_a_read_then_failure(timeout=False), log=log)
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert "failed" in log.getvalue()
    assert page_files_left(runner.state_root / "sessions" / CH) == []


def test_a_poll_killed_at_its_deadline_keeps_no_page_text_on_disk(tmp_path):
    """#2855: a poll past its deadline keeps no message text on disk, and no temp of a killed hook either (story 42)."""
    log = io.StringIO()
    runner = make_runner(tmp_path, session_with_a_read_then_failure(timeout=True), log=log)
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert "killed" in log.getvalue()
    assert page_files_left(runner.state_root / "sessions" / CH) == []


def test_the_post_hook_command_keeps_the_page_it_read(tmp_path):
    """#2855: the `PostToolUse` command keeps the page for the runner. The command parses the page and the channel it
    names, so a real poll session never blocks its read on an argument the command does not know."""
    page = tmp_path / "page.json"
    data = {"tool_name": "mcp__claude_ai_Slack__slack_read_channel", "tool_input": {"channel_id": CH},
            "tool_response": {"messages": [CONNECTOR_PAGE]}}
    done = subprocess.run(
        [sys.executable, "-m", "squad.guestrunner", "hook", "post", str(tmp_path / "checkpoint.json"), str(page), CH],
        input=json.dumps(data), capture_output=True, text=True, env={**os.environ, "PYTHONPATH": G.ROOT})
    assert done.returncode == 0, done.stderr
    assert [m["ts"] for m in G.read_page(page)] == ["1900000000.000100", "1900000001.000200"]


def test_the_post_hook_keeps_the_channel_page_and_no_other_read(tmp_path):
    """#2855: a session may read a thread or a search hit before the channel page. Neither one replaces the page the
    runner polls, so the runner never reads another resource as the channel page."""
    checkpoint, page = tmp_path / "checkpoint.json", tmp_path / "page.json"

    def run_hook(tool_name):
        data = {"tool_name": tool_name, "tool_input": {"channel_id": CH},
                "tool_response": {"messages": [CONNECTOR_PAGE], "next_cursor": "PLACEHOLDER-CURSOR"}}
        return G.hook_main(["post", str(checkpoint), str(page), CH], stdin=io.StringIO(json.dumps(data)),
                           stdout=io.StringIO(), stderr=io.StringIO())

    assert run_hook("mcp__claude_ai_Slack__slack_read_thread") == 0
    assert G.read_page(page) is None
    assert run_hook("mcp__claude_ai_Slack__slack_read_channel") == 0
    assert [m["ts"] for m in G.read_page(page)] == ["1900000000.000100", "1900000001.000200"]


def test_session_selects_the_workspace_by_team_id(tmp_path):
    launches = []
    runner = make_runner(tmp_path, fake_session(FakeConnector([]), launches))
    runner.tick(NOW)
    prompt = launches[0][0][2]
    assert WS in prompt


def test_shadow_tick_records_decisions_and_makes_no_write_call(tmp_path):
    connector = FakeConnector([message("1900000000.000100"), message("1900000001.000100")])
    log = io.StringIO()
    runner = make_runner(tmp_path, fake_session(connector), shadow=True, log=log, deliver=deliver_to(connector))
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert connector.writes == 0
    shadow = P.ShadowLog(runner.state_root / P.SHADOW_NAME)
    assert len(shadow.entries(CH)) == 2
    assert "poll " + CH + " decisions=2" in log.getvalue()


def test_shadow_tick_never_calls_deliver_even_when_the_poll_hands_out_a_decision(tmp_path, monkeypatch):
    delivered = []
    runner = make_runner(tmp_path, fake_session(FakeConnector([])), shadow=True,
                         deliver=lambda *args: delivered.append(args))
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    handed = [({"ts": "1900000000.000100", "text": SECRET}, object())]
    monkeypatch.setattr(G.P.Poller, "poll", lambda self, workspace, channel: handed)
    runner.tick(NOW)
    assert delivered == []


def test_live_tick_delivers_each_decision_through_the_connector(tmp_path):
    connector = FakeConnector([message("1900000000.000100"), message("1900000001.000100")])
    runner = make_runner(tmp_path, fake_session(connector), shadow=False, deliver=deliver_to(connector))
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert connector.writes == 2


def test_log_line_per_poll_names_channel_and_count_never_text(tmp_path):
    connector = FakeConnector([message("1900000000.000100")])
    log = io.StringIO()
    runner = make_runner(tmp_path, fake_session(connector), log=log)
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    lines = [line for line in log.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1
    assert CH in lines[0] and "decisions=1" in lines[0]
    assert SECRET not in log.getvalue()


def test_session_past_deadline_is_killed_and_next_tick_polls_again(tmp_path):
    connector = FakeConnector([message("1900000000.000100")])
    calls = []
    good = fake_session(connector)

    def runner_fn(argv, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return good(argv, **kwargs)

    log = io.StringIO()
    runner = make_runner(tmp_path, runner_fn, log=log)
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert calls[0]["timeout"] == G.DEADLINE
    assert "killed" in log.getvalue()
    runner.tick(NOW + timedelta(seconds=60))
    assert len(calls) == 2
    assert "decisions=1" in log.getvalue()


def test_runner_ticks_once_a_minute(tmp_path):
    slept = []
    clock = iter([0.0, 5.0, 100.0, 103.0])
    runner = make_runner(tmp_path, fake_session(FakeConnector([])))
    runner.run(clock=lambda: next(clock), sleep=slept.append, ticks=2)
    assert G.TICK_SECONDS == 60
    assert slept == [55.0]


def test_read_hook_denies_a_write_and_checkpoint_hook_moves_the_cursor(tmp_path):
    checkpoint = tmp_path / "checkpoint.json"
    deny = io.StringIO()
    code = G.hook_main(["pre"], stdin=io.StringIO(json.dumps({"tool_name": "mcp__slack__slack_send_message"})),
                       stdout=deny, stderr=io.StringIO())
    assert code == 0
    assert "deny" in deny.getvalue()
    read = {"tool_name": "mcp__slack__slack_read_channel", "tool_input": {"channel_id": CH},
            "tool_response": {"messages": [message("1900000002.000100")]}}
    assert G.hook_main(["post", str(checkpoint)], stdin=io.StringIO(json.dumps(read)),
                       stdout=io.StringIO(), stderr=io.StringIO()) == 0
    assert P.Checkpoint(checkpoint).get(CH) == "1900000002.000100"


def test_start_and_stop_run_one_runner_per_profile(tmp_path):
    root, profile = make_docs(tmp_path, local={"version": 1, "workspaces": []})
    state = tmp_path / "state"
    pid = G.start(profile, root, state)
    try:
        assert pid > 0
        with pytest.raises(G.RunnerError):
            G.start(profile, root, state)
    finally:
        assert G.stop(profile, state) is True
    assert G.stop(profile, state) is False


def test_start_passes_its_state_folder_to_the_run_command(tmp_path, monkeypatch):
    root, profile = make_docs(tmp_path, local={"version": 1, "workspaces": []})
    state = tmp_path / "custom-state"
    launched = []

    class FakeProcess:
        pid = 4242

    def popen(command, **kwargs):
        launched.append(command)
        return FakeProcess()

    monkeypatch.setattr(G.subprocess, "Popen", popen)
    G.start(profile, root, state)
    command = launched[0]
    assert command[command.index("--state") + 1] == str(state)


def test_stop_keeps_the_pidfile_when_the_runner_ignores_sigterm(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "STOP_WAIT", 0.3)
    profile = tmp_path / "profile"
    profile.mkdir()
    state = tmp_path / "state"
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE, text=True)
    child.stdout.readline()
    pidfile = G.pid_path(state, profile)
    pidfile.parent.mkdir(parents=True)
    pidfile.write_text(f"{child.pid}\n")
    try:
        with pytest.raises(G.RunnerError):
            G.stop(profile, state)
        assert pidfile.exists()
    finally:
        child.kill()
        child.wait()


# The shapes the real CLI and the claude.ai Slack connector send (#2859). The CLI hands a `PostToolUse` hook its tool
# result as MCP content blocks, and the connector wraps the page in a JSON envelope that holds the formatted text page.
REAL_PAGE = (
    "Channel: support (C0CLISUP01)\n"
    "\n"
    "=== Avery Example <avery@example.com> (UTC) on 2026-11-24 12:00:00 +00 ===\n"
    "Message TS: 1900000000.000100\n"
    "> The first placeholder line.\n"
    "\n"
    "=== Blair Example <blair@example.com> (UTC) on 2026-11-24 12:01:00 +00 ===\n"
    "Message TS: 1900000001.000200\n"
    "> The second placeholder line.\n"
    "> The second placeholder line, continued.\n"
)
REAL_ENVELOPE = json.dumps({"messages": REAL_PAGE, "pagination_info": "PLACEHOLDER-CURSOR"})
REAL_TOOL_RESULT = [{"type": "text", "text": REAL_ENVELOPE}]
REAL_TS = ["1900000000.000100", "1900000001.000200"]


def test_the_cli_tool_result_reads_as_the_connector_page():
    """#2859: a real poll session receives its read result as MCP content blocks around a JSON envelope. The reader
    reads that shape as the page, and it never reads it as an empty page while the channel holds messages."""
    assert not P.read_failed(REAL_TOOL_RESULT)
    page = P.messages_of(REAL_TOOL_RESULT)
    assert [m["ts"] for m in page] == REAL_TS
    assert [m["user"] for m in page] == ["Avery Example", "Blair Example"]
    assert page[0]["text"] == "The first placeholder line."
    assert page[1]["text"] == "The second placeholder line.\nThe second placeholder line, continued."


def test_a_poll_keeps_the_page_when_the_cli_hands_its_read_result_as_content_blocks(tmp_path):
    """#2859: the kept page must hold the channel's messages when the CLI hands the read result as content blocks, so a
    poll reads the page on its first try and never depends on the shape of the session's answer."""
    def run(argv, **kwargs):
        read = {"tool_name": "mcp__claude_ai_Slack__slack_read_channel", "tool_input": {"channel_id": CH},
                "tool_response": REAL_TOOL_RESULT}
        G.hook_main(post_hook_argv(argv), stdin=io.StringIO(json.dumps(read)), stdout=io.StringIO(),
                    stderr=io.StringIO())
        stdout = json.dumps({"type": "result", "result": "I read the page of the channel."})
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    argv = G.session_argv({"channel": CH, "limit": 5}, WS, tmp_path, tmp_path / "checkpoint.json",
                          G.page_path(tmp_path))
    page = G.run_session(argv, tmp_path, run)
    assert [m["ts"] for m in page] == REAL_TS


def test_a_session_answer_that_holds_the_connector_page_text_reads_as_the_page(tmp_path):
    """#2859: a session that keeps no page answers with the connector's own page text, alone or in a list. The fallback
    reads that text page instead of raising `no page in the result`."""
    for result in (json.dumps({"messages": REAL_PAGE}), json.dumps({"messages": [REAL_PAGE]})):
        page = G.run_session(["claude"], tmp_path, session_of(result))
        assert [m["ts"] for m in page] == REAL_TS


ESCAPED_PAGE = REAL_PAGE.replace("\n", "\\n")


def test_a_connector_text_page_whose_newlines_arrive_escaped_reads_as_the_page(tmp_path):
    """#3133: the model copies the connector's JSON text, so the page's newlines arrive escaped and the whole page is
    one line of literal `\\n`. The reader decodes it and returns one message object for each message."""
    page = G.run_session(["claude"], tmp_path, session_of(json.dumps({"messages": ESCAPED_PAGE})))
    assert [m["ts"] for m in page] == REAL_TS
    assert [m["user"] for m in page] == ["Avery Example", "Blair Example"]


def test_a_connector_text_page_held_as_content_blocks_inside_messages_reads_as_the_page(tmp_path):
    """#3133: the CLI hands the connector page as MCP content blocks, and a session may answer with them inside
    `messages`. The reader reads that page, never an empty page that hides a channel's new messages."""
    result = json.dumps({"messages": [{"type": "text", "text": REAL_ENVELOPE}]})
    page = G.run_session(["claude"], tmp_path, session_of(result))
    assert [m["ts"] for m in page] == REAL_TS


def test_a_channel_with_new_messages_in_content_blocks_logs_one_decision_per_message(tmp_path):
    """#3133: a channel with two new messages records two decisions, so a page in content blocks never reads as
    `decisions=0`."""
    log = io.StringIO()
    result = json.dumps({"messages": [{"type": "text", "text": REAL_ENVELOPE}]})
    runner = make_runner(tmp_path, session_of(result), log=log)
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert "poll " + CH + " decisions=2" in log.getvalue()


def test_a_session_that_can_only_produce_text_names_the_connector_answer_that_stopped_it(tmp_path):
    """#3133: when the answer holds only text of no page, the failure names the connector answer's structure: its JSON
    keys and its false `ok`. It never holds the answer's text."""
    answer = json.dumps({"ok": False, "error": SECRET})
    with pytest.raises(G.SessionFailed) as caught:
        G.run_session(["claude"], tmp_path, session_of(json.dumps({"messages": answer})))
    reason = str(caught.value)
    assert "no page in the result" in reason
    assert "ok=False" in reason and "error" in reason and "keys error,ok" in reason, reason
    assert SECRET not in reason


CAUSE_FIELDS = ("subtype=error_during_execution", "api_error_status=529", "terminal_reason=max_turns",
                "stop_reason=tool_use", "num_turns=3")


def test_a_failed_poll_names_the_cli_answer_fields_and_never_its_text(tmp_path):
    """#2867: a failure whose stdout parses as a JSON object names the metadata of that answer in the reason, so the
    runner log says why a poll failed. The cause holds the answer's status fields and no result text: the channel's
    content never reaches the log, however the answer nests it."""
    envelope = {"type": "result", "subtype": "error_during_execution", "api_error_status": 529,
                "terminal_reason": "max_turns", "stop_reason": "tool_use", "num_turns": 3}

    def failed(answer, code=0):
        return lambda argv, **kwargs: subprocess.CompletedProcess(argv, code, answer, stderr="")

    def answer(result, **extra):
        return json.dumps({**envelope, **extra, "result": result})

    nested = [{"role": "user", "content": [{"type": "text", "text": SECRET}]},
              {"role": "assistant", "content": SECRET}]
    cases = [
        ("an error answer", failed(answer(SECRET, is_error=True))),
        ("a result that is not JSON", failed(answer(SECRET))),
        ("an answer object that carries an error", failed(answer(json.dumps({"error": SECRET})))),
        ("a page the reader cannot read", failed(answer(json.dumps({"messages": [SECRET]})))),
        ("a result that nests the text", failed(answer(nested))),
        ("a non-zero exit", failed(answer(SECRET), code=1)),
    ]
    for label, runner in cases:
        with pytest.raises(G.SessionFailed) as caught:
            G.run_session(["claude"], tmp_path, runner)
        reason = str(caught.value)
        for field in CAUSE_FIELDS:
            assert field in reason, (label, reason)
        assert SECRET not in reason, (label, reason)


def test_a_cause_names_a_present_field_even_when_its_value_is_not_scalar():
    """#2867: a status field whose value is a bool or a list is named, by its literal or its type, so a failure never
    reads as cause-less when the CLI answered a listed field."""
    assert G.answer_cause({"stop_reason": False, "api_error_status": [529, 503]}) == \
        "api_error_status=<list> stop_reason=False"


def test_a_not_json_answer_names_no_field_and_keeps_the_parse_error_as_its_cause(tmp_path):
    """#2867: the CLI stdout that is not JSON at all carries no field to name, so the reason is the bare not-JSON one,
    and the parse error stays chained so a debugging reader still sees why the answer did not parse."""
    raw = SECRET + " this is not JSON at all"

    def runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, raw, stderr="")

    with pytest.raises(G.SessionFailed) as caught:
        G.run_session(["claude"], tmp_path, runner)
    reason = str(caught.value)
    assert reason == "no page in the result: the CLI answer is not JSON", reason
    assert SECRET not in reason, reason
    assert isinstance(caught.value.__cause__, json.JSONDecodeError), caught.value.__cause__


def test_a_failed_poll_names_the_shape_of_the_page_and_never_its_text(tmp_path):
    """#2859: a page the runner cannot read logs its shape, by keys and types only, never a message text."""
    with pytest.raises(G.SessionFailed) as caught:
        G.run_session(["claude"], tmp_path, session_of(json.dumps({"messages": [SECRET]})))
    reason = str(caught.value)
    assert "no page in the result" in reason
    assert "messages: list of 1 of str" in reason
    assert SECRET not in reason


def test_a_poll_session_holds_the_slack_read_tool_at_start(tmp_path):
    """Tool search defers the connector's tools, and the read hook denies ToolSearch, so a deferred read tool never loads
    and every poll answers text (#3202). The poll session starts with tool search off, so the read tool is present."""
    connector = FakeConnector([message("1900000000.000100")])
    calls = []
    good = fake_session(connector)

    def runner_fn(argv, **kwargs):
        calls.append(kwargs)
        return good(argv, **kwargs)

    runner = make_runner(tmp_path, runner_fn)
    prime(runner.state_root, OTHER, NOW - timedelta(seconds=30))
    runner.tick(NOW)
    assert calls, "the tick started no poll session"
    assert calls[0]["env"]["ENABLE_TOOL_SEARCH"] == "false"


def test_the_read_hook_still_denies_tool_search():
    """The fix turns tool search off; it never widens the hook (#3202, ADR-0178)."""
    assert P.read_denial("ToolSearch") is not None
