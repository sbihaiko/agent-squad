"""#3182: a scratch path is the contract's `.scratch/` folder or a `.scratch_*` file. Any other name is work."""
from pathlib import Path

from squad import actions, git
from tests.gitrepo import make_repo, sh


def write(repo, name, text="x\n"):
    p = Path(repo) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


def committed(repo):
    return sh(repo, "git", "show", "--name-only", "--format=", "HEAD").split()


def test_a_commit_keeps_a_tracked_file_under_a_scratchpad_folder(tmp_path):
    repo = make_repo(tmp_path / "wt")
    write(repo, ".scratchpad/foo.py")
    r = actions.commit(repo, "work (Refs #3182)")
    assert r.ok and r.reasons == [] and committed(repo) == [".scratchpad/foo.py"]


def test_a_commit_keeps_a_file_under_a_scratchboard_name_beside_a_scratch_file(tmp_path):
    repo = make_repo(tmp_path / "wt")
    write(repo, ".scratchboard/app.py")
    write(repo, ".scratch_cc_buf.txt")
    write(repo, ".scratch/log.txt")
    r = actions.commit(repo, "work (Refs #3182)")
    assert r.ok and committed(repo) == [".scratchboard/app.py"]
    assert sorted(sh(repo, "git", "ls-files", "--others").split()) == [".scratch/log.txt", ".scratch_cc_buf.txt"]


def test_a_scratch_only_tree_is_no_change_at_a_commit(tmp_path):
    repo = make_repo(tmp_path / "wt")
    head = git.head(repo)
    write(repo, ".scratch_cc_buf.txt")
    write(repo, ".scratch/log.txt")
    r = actions.commit(repo, "work (Refs #3182)")
    assert r.ok and r.reasons == ["nothing_to_commit"] and git.head(repo) == head


def test_the_dirty_probe_with_skip_scratch_keeps_a_scratchpad_path(tmp_path):
    repo = make_repo(tmp_path / "wt")
    write(repo, ".scratchpad/foo.py")
    write(repo, ".scratch_cc_buf.txt")
    lines = git.dirty(repo, skip_scratch=True)
    assert [ln.split(maxsplit=1)[1] for ln in lines] == [".scratchpad/foo.py"]
