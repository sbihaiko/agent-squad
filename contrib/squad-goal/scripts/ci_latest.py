#!/usr/bin/env python3
"""Collapse a commit's check runs to the newest run of each workflow (#3167).

The commit check-runs route answers with every check run that any workflow ever wrote for the sha. `filter=latest`
is the default and it collapses attempts inside one check suite only, never two dispatches of one workflow. So a
green rerun of a workflow leaves the red of an older dispatch in the answer, and the landing pass holds a branch
whose checks are green (EglantinePS5 #19, 2026-12-11).

This reads the actions runs of the sha, keeps the newest run of each workflow, and answers only the check runs that
belong to those runs. A check run that belongs to no listed run (another app, or an unreadable suite) is kept: the
collapse never hides a check it cannot attribute.

usage: ci_latest.py <check-runs.json> <actions-runs.json>
"""
import json
import sys


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def main():
    check_runs = load(sys.argv[1]).get("check_runs") or []
    runs = load(sys.argv[2]).get("workflow_runs") or []

    newest = {}
    for r in runs:
        wid = r.get("workflow_id")
        if wid is None:
            continue
        key = (r.get("created_at") or "", r.get("id") or 0)
        if wid not in newest or key > newest[wid][0]:
            newest[wid] = (key, r)

    current = set()
    current_unfinished = set()
    for _, r in newest.values():
        sid = r.get("check_suite_id")
        if sid is None:
            continue
        current.add(sid)
        if r.get("status") != "completed":
            current_unfinished.add(sid)

    known = {r.get("check_suite_id") for r in runs if r.get("check_suite_id") is not None}

    kept = []
    for c in check_runs:
        sid = (c.get("check_suite") or {}).get("id")
        if sid is None or sid not in known or sid in current:
            kept.append(c)

    # A newest run that has written no check yet must read as running, never as nothing to check: an empty answer
    # would send the landing pass to its local-gate fallback and land the branch on no proof.
    have = {((c.get("check_suite") or {}).get("id")) for c in kept}
    for sid in sorted(current_unfinished - have):
        kept.append({"name": "workflow run", "status": "in_progress", "conclusion": None,
                     "check_suite": {"id": sid}})

    print(json.dumps({"check_runs": kept}))


main()
