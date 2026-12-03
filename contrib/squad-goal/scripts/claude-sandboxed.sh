#!/bin/sh
# The CLI the SDK starts for a child session (#1469). The kernel refuses a signal to a process outside the session, whatever
# spells it, so no text rule has to guess. Without sandbox-exec no child starts: no OS wall, no session.
[ -x /usr/bin/sandbox-exec ] || { echo "claude-sandboxed: /usr/bin/sandbox-exec is missing; no child session starts without the signal wall" >&2; exit 1; }
# The session's `gh` reaches the call log first (#3145): every call it spends writes one line as the run that made it.
# The shim hands the call to the real `gh` with the same argv and the same exit code; a session that finds no shim
# spends exactly as it did before, so the wall below outranks it.
_d=$(cd "$(dirname "$0")" && pwd)
[ -x "$_d/gh-shim/gh" ] && PATH="$_d/gh-shim:$PATH" && export PATH
exec /usr/bin/sandbox-exec -p "${SQUAD_SIGNAL_PROFILE:?the signal profile is unset}" "${SQUAD_CLAUDE_CLI:?the CLI is unset}" "$@"
