"""Action nodes: deterministic code with declared side effects. No model, no spend.

Effects: worktree_create, worktree_revert, commit, merge_land. Each one returns an ActionResult. The engine
records the workspace state in the outcome event, so a resume can tell what a person changed.
"""
import re
from dataclasses import dataclass, field
from pathlib import Path

from squad import git


@dataclass
class ActionResult:
    ok: bool
    reasons: list = field(default_factory=list)
    head: str | None = None
    extra: dict = field(default_factory=dict)


def branch_name(run_id, logical, item):
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", logical).strip("-")
    return f"squad/{run_id}/{slug}" + (f"-{item}" if item is not None else "")


def worktree_create(target, path, branch, timeout=None):
    path = Path(path)
    if path.exists():
        return ActionResult(False, ["workspace_exists"])
    path.parent.mkdir(parents=True, exist_ok=True)
    r = git.run(["worktree", "add", "-b", branch, str(path), "HEAD"], target, timeout=timeout)
    if r.returncode != 0:
        return ActionResult(False, ["worktree_create_failed"], extra={"stderr": r.stderr.strip()})
    return ActionResult(True, [], git.head(path))


def worktree_revert(path, head, timeout=None):
    """Discard the work in a worktree that this run made, back to the recorded HEAD."""
    if not Path(path).exists() or head is None:
        return ActionResult(False, ["workspace_missing"])
    git.run(["reset", "--hard", head], path, timeout=timeout)
    git.run(["clean", "-fd"], path, timeout=timeout)
    return ActionResult(True, [], git.head(path))


def commit(path, message, timeout=None, exclude=None):
    """Stage and commit every change under `path`. Never staged: the run's own folder and every scratch path (#3182)."""
    if not git.dirty(path, exclude, skip_scratch=True):
        return ActionResult(True, ["nothing_to_commit"], git.head(path))
    git.run(["add", "-A", "--", ".", *git.SCRATCH_EXCLUDES, *([f":(exclude){exclude}"] if exclude else [])], path, timeout=timeout)
    r = git.run(["-c", "user.name=agent-squad", "-c", "user.email=squad@localhost", "commit", "-m", message], path, timeout=timeout)
    if r.returncode != 0:
        return ActionResult(False, ["commit_failed"], extra={"stderr": r.stderr.strip()})
    return ActionResult(True, [], git.head(path))


def merge_land(target, worktree, branch, message, timeout=None, replace=False):
    """Commit pending work in the worktree, then merge its branch into the target's current branch.

    The result carries the tip the merge started from, so a reader compares it with the head it recorded: a landing that
    moved the tip by nothing carries no work and is no delivery (ADR-0145 rule 12: a wave with nothing ahead of its base
    lands empty and moves no card, #464).

    The merge message carries each `Refs #N` line of the branch's own commits: a check that reads the head's message for its
    issue reads the merge, not the child's commit (#818). A `Closes` line is never carried.

    `replace` is the tip a fix run cut its target at (#2561): the work branch's old tip, which its child may rebase onto a
    newer base. When the target still stands on that tip and the tip is no ancestor of the branch, the target moves to the
    branch head and the result carries `rewritten`: a merge would conflict with the branch's own old commits. A target that
    moved since the cut (a sibling's landing, a node commit) keeps the merge, so a replace never drops landed work."""
    before = git.head(target)
    c = commit(worktree, message, timeout)
    if not c.ok:
        return c
    tip = git.run(["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], target, timeout=timeout)
    head = git.head(worktree)
    flag: dict = {}
    switched = tip.returncode == 0 and tip.stdout.strip() != head
    if switched:    # the child left the named branch (#2864): its head is the work, and it lands only when it holds the branch's tip
        if git.run(["merge-base", "--is-ancestor", tip.stdout.strip(), head], target, timeout=timeout).returncode != 0:
            return ActionResult(False, ["land_branch_switched"], git.head(target), {"branch": branch, "head": head})
        branch, flag = head, {"land_branch_switched": True}
    if replace and before == replace and git.run(["merge-base", "--is-ancestor", "HEAD", branch], target, timeout=timeout).returncode == 1:
        r = git.run(["reset", "-q", "--hard", branch], target, timeout=timeout)
        if r.returncode != 0:
            return ActionResult(False, ["land_replace_failed"], git.head(target), {"stderr": r.stderr.strip()[-400:]})
        return ActionResult(True, [], git.head(target), {"before": before, "rewritten": True, **flag})
    log = git.run(["log", "--format=%B", f"HEAD..{branch}"], target, timeout=timeout)
    refs = dict.fromkeys(m.group(0) for m in re.finditer(r"(?m)^Refs #\d+$", log.stdout if log.returncode == 0 else ""))
    if refs:
        message = message + "\n\n" + "\n".join(refs)
    r = git.run(["-c", "user.name=agent-squad", "-c", "user.email=squad@localhost", "merge", "--no-ff", "-m", message, branch], target, timeout=timeout)
    if r.returncode != 0:
        git.run(["merge", "--abort"], target)
        return ActionResult(False, ["merge_conflict"], git.head(target), {"stderr": (r.stdout + r.stderr).strip()[-400:]})
    return ActionResult(True, [], git.head(target), {"before": before, **flag})
