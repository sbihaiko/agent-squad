"""One board, two repositories: the item map a binding caches is its own repository's (#770).
board.py binds the repository SG_REPO names, so a card of another repository with the same number is never moved."""
import importlib.util
import json
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "contrib" / "squad-goal" / "scripts" / "issue_state.py"
SPEC = importlib.util.spec_from_file_location("issue_state_repo_cache", SCRIPT)
issue_state = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(issue_state)

ROWS = [[5, "ITEM_A5", "https://api.github.com/repos/acme/a"], [5, "ITEM_B5", "https://api.github.com/repos/acme/b"]]


def fake_run(argv, **kw):
    out = "\n".join(json.dumps(r) for r in ROWS) if any("items?per_page=100" in a for a in argv) else "[]"
    return subprocess.CompletedProcess(argv, 0, out, "")


def binding(repo, st):
    return issue_state.BoardBinding("acme", 3, repo, kind="users", state_dir=st, run=fake_run, env={})


def test_each_repository_reads_its_own_card_from_a_shared_board(tmp_path):
    assert binding("acme/a", tmp_path).item_id(5) == "ITEM_A5"
    assert binding("acme/b", tmp_path).item_id(5) == "ITEM_B5"


def test_a_repository_never_reads_the_map_an_unfiltered_binding_cached(tmp_path):
    assert binding("", tmp_path).item_id(5) in ("ITEM_A5", "ITEM_B5")
    assert binding("acme/a", tmp_path).item_id(5) == "ITEM_A5"
    assert binding("acme/b", tmp_path).item_id(5) == "ITEM_B5"


STATUS_FIELDS = '[{"id":"F","name":"Status","options":[{"id":"O_TODO","name":"Todo"},{"id":"O_BATCH","name":"Batching"}]}]'
ONE_ITEM_B5 = '{"isArchived":false,"content":{"number":5,"repository_url":"https://api.github.com/repos/acme/b"},"fields":[{"name":"Status","value":{"name":{"raw":"Batching"}}}]}'
STATUS_ROWS = "5\tTodo\thttps://api.github.com/repos/acme/a\n5\tBatching\thttps://api.github.com/repos/acme/b"


def board_run(argv, **kw):
    """Answers the four calls a Status read sends, by what each one asks for (#3171)."""
    joined = " ".join(argv)
    if "/items/ITEM_B5" in joined:
        out = ONE_ITEM_B5
    elif "/fields?per_page=100" in joined:
        out = STATUS_FIELDS
    elif "items?per_page=100&fields[]=" in joined:
        out = STATUS_ROWS
    elif "items?per_page=100" in joined:
        out = "\n".join(json.dumps(r) for r in ROWS)
    else:
        out = "[]"
    return subprocess.CompletedProcess(argv, 0, out, "")


def test_a_node_read_of_another_repositorys_card_never_answers_the_compare(tmp_path):
    (tmp_path / "rest-known-acme-3-acme_a.json").write_text(json.dumps({"5": "ITEM_B5"}))
    stale = issue_state.BoardBinding("acme", 3, "acme/a", kind="users", state_dir=tmp_path, run=board_run, env={})
    assert stale.node_state(5) is None
    assert issue_state.State(stale).read_one(5) == "Todo"
    hinted = issue_state.BoardBinding("acme", 3, "acme/a", kind="users", state_dir=tmp_path / "hinted", run=board_run,
                                      env={"SG_BOARD_ITEM_HINTS": '{"5":"ITEM_B5"}'})
    assert issue_state.State(hinted).read_one(5) == "Todo"
    assert "5" not in hinted.item_hints



def test_a_stale_snapshot_never_answers_the_compare_of_a_move(tmp_path):
    """The cache says Batching, the board says Todo, and the node read does not answer: the move writes (#3171)."""
    (tmp_path / "board-states-acme-3-acme_a.json").write_text(json.dumps({"5": "Batching"}))
    (tmp_path / "rest-known-acme-3-acme_a.json").write_text(json.dumps({"5": "ITEM_A5"}))
    calls = []

    def run(argv, **kw):
        joined = " ".join(argv)
        calls.append(joined)
        if "PATCH" in argv:
            out = ""
        elif "/items/ITEM_A5" in joined:
            # No answer for card 5.
            out = '{"isArchived":false,"content":{"number":6},"fields":[]}'
        else:
            return board_run(argv, **kw)
        return subprocess.CompletedProcess(argv, 0, out, "")

    b = issue_state.BoardBinding("acme", 3, "acme/a", kind="users", state_dir=tmp_path, run=run,
                                 env={"SG_BOARD_SNAPSHOT_S": "600"})
    assert issue_state.State(b).read_one(5) == "Todo"
    b.write(5, "Batching")
    assert any("PATCH" in c and "ITEM_A5" in c for c in calls)
