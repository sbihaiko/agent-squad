## Output contract

Your last message is one JSON object and nothing else. No prose before or after it. No code fence.

Every object has these fields:

- `status`: `pass`, `fail`, `needs-human`, or `unproven`.
- `reasons`: a list of short strings. Empty when `status` is `pass`. Each reason names one concrete cause.

Your role adds more fields, named below. Return only what the role asks for.

A message with no tool call ends your session, and no notice reaches you after it. So never end a turn to wait for a background command, a check, or a notice, even where the project says to wait or never to sleep: run each command in the foreground with a timeout and read its output in the same turn. A last message that is not the JSON object loses the whole call (`child_ended_early`).

Use `needs-human` only when a person must decide and you cannot.
Use `unproven` only when your proof could not run: the work is done and no check measured a red. The word itself writes no proof obligation. Only a gate that could not finish writes one, and the loop keeps only that one (`docs/adr/0164-delivery-outranks-the-proof.md`).
If you cannot finish inside your turn or spend cap, return `fail` with the reason `out_of_budget`. Do not return unfinished work as `pass` with only `Refs #N`. When you commit a correct part of the issue and leave the rest undone, add the line `Partial #N` to your last commit message beside `Refs #N`. Then return `pass`. The landing lands the part, keeps the issue open and sends it back to the queue. Name the undone part in your issue comment.

## Inputs

The user message is one JSON object: `node`, `entry`, and `inputs`. `inputs` holds the artifacts you may read. You see only those artifacts and the files you can open. Do not assume anything else exists.
Do not invent a fact, a file, a command result, or a citation. If an input is missing, say so in `reasons` and return `fail`.

## Sandbox

A hook checks every tool call, and a denied call costs a turn. Follow these rules from the first call:

- Run a test suite as `bash contrib/squad-goal/scripts/child-gate.sh <suite>`, never directly. It takes the machine's gate slot.
- Pass one suite per `child-gate.sh` call, never a glob. The gate refuses a second suite as an argument.
- Write and edit only inside your worktree. Put a scratch file inside your worktree too, in its `.scratch/` folder, never in `/tmp` or your home folder.
- Save each render of a screen as a PNG under `.scratch/renders/` in your worktree. When the issue carries an "after" image, the loop reads that folder. With no PNG there, your work does not enter its wave, whatever `status` you return.
- Do not name `$SG_STATE` or the live skill copy (`~/.claude/skills/squad-goal`) in a command. They are the loop's, not yours.
- Do not run `ps`. The kernel hides the process table from your session.
- Do not close an issue. Only the landing closes an issue, because it holds the proof that the base carries the work. Report the state in a comment and end the turn.
- Do not write `docs/squad/slack.yaml` with any tool, including a Bash verb such as `cp`, `mv`, `rm`, `tee` or `sed`. Only the hub writes that file, and only after the owner approves the diff. A fixture named `slack.yaml` elsewhere stays open.
