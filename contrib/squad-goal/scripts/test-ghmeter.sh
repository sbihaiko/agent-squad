#!/bin/bash
# seconds: 0.5
# (#3145) Every `gh` call a run session makes spends GraphQL points with no line in any api.log. `ghmeter.py` is the gh
# a session runs: it measures the points the call cost from the GraphQL pool's own reading before and after, writes one
# call-log line naming the caller (the run id), and hands back the call's output and exit code untouched. A call already
# carrying the door's marker (`SG_GH_DOOR`) is not logged twice, and a REST call spends no GraphQL points, so no reading.
# Offline: a stub gh answers the rate-limit probe and the call itself; the lines are the file $T/st/api.log.
d=$(cd "$(dirname "$0")" && pwd); T=$(mktemp -d); fail=0; ok() { echo "ok   $1"; }; ko() { echo "FAIL $1"; fail=1; }
G=/usr/bin/grep
mkdir -p "$T/bin" "$T/st"
cat > "$T/bin/gh" <<J
#!/bin/bash
echo "\$*" >> "$T/calls"
if [ "\${1:-} \${2:-}" = "api rate_limit" ]; then
  n=\$(cat "$T/probe.n" 2>/dev/null || echo 1000); echo \$((n - 13)) > "$T/probe.n"; echo \$n; exit 0
fi
case "\$1" in fail) echo boom >&2; exit 3;; *) echo '{"n":7}'; exit 0;; esac
J
chmod +x "$T/bin/gh"
run() { PATH="$T/bin:$d/session-bin:$PATH" SG_STATE= SG_GH_LOG_DIR="$T/st" SG_GH_CALLER="${CALLER:-run-20261202-1a2b3c}" "$d/session-bin/gh" "$@"; }

# 1) a GraphQL-spending call is one line naming the caller and the points it cost
out=$(run issue view 7); rc=$?
[ "$rc" = 0 ] && [ "$out" = '{"n":7}' ] && ok "1 the call's output and exit code pass through" || ko "1 the call's output/exit changed: rc=$rc out='$out'"
line=$(cat "$T/st/api.log" 2>/dev/null)
case "$line" in *" GraphQL "*) ok "1 the call is logged as a GraphQL call";; *) ko "1 no GraphQL line: '$line'";; esac
[ "$(echo "$line" | awk '{print $6}')" = "run-20261202-1a2b3c" ] && ok "1 the line names the run id as the caller" || ko "1 the caller is not the run id: '$line'"
[ "$(echo "$line" | awk '{print $7}')" = "13" ] && ok "1 the line names the points the call cost" || ko "1 the cost is not 13: '$line'"

# 2) a call that fails passes its exit code and its stderr, and is logged with its outcome
rm -f "$T/st/api.log" "$T/probe.n"
err=$(run fail 2>&1 >/dev/null); rc=$?
[ "$rc" = 3 ] && [ "$err" = boom ] && ok "2 a failed call keeps its exit code and stderr" || ko "2 rc=$rc err='$err'"
[ "$(awk '{print $5}' "$T/st/api.log" 2>/dev/null)" = failed ] && ok "2 the failing call is logged as failed" || ko "2 no failed line: '$(cat "$T/st/api.log" 2>/dev/null)'"

# 3) a REST call spends no GraphQL points: it is logged REST with no cost, and the pool is never probed
rm -f "$T/st/api.log" "$T/calls"
run api repos/o/r/issues >/dev/null
$G -q rate_limit "$T/calls" && ko "3 a REST call probed the GraphQL pool" || ok "3 a REST call reads no pool"
[ "$(awk '{print $2" "$7}' "$T/st/api.log")" = "REST -" ] && ok "3 a REST call is logged REST with no points" || ko "3 REST line wrong: '$(cat "$T/st/api.log")'"

# 4) a local verb is no GitHub call: it is not measured and not logged
rm -f "$T/st/api.log" "$T/calls"
PATH="$T/bin:$d/session-bin:$PATH" SG_GH_LOG_DIR="$T/st" SG_GH_CALLER=run-x "$d/session-bin/gh" --version >/dev/null
[ -f "$T/st/api.log" ] && ko "4 a local verb wrote a line: '$(cat "$T/st/api.log")'" || ok "4 a local verb writes no line"

# 5) a call that carries the door's marker is not logged twice: the door already wrote its line
rm -f "$T/st/api.log"
PATH="$T/bin:$d/session-bin:$PATH" SG_GH_DOOR=1 SG_GH_LOG_DIR="$T/st" SG_GH_CALLER=run-x "$d/session-bin/gh" issue view 7 >/dev/null
[ -f "$T/st/api.log" ] && ko "5 a door call was logged a second time" || ok "5 a door call is not logged twice"

# 6) a caller that names none is unattributed, never the run id of another session
rm -f "$T/st/api.log" "$T/probe.n"
PATH="$T/bin:$d/session-bin:$PATH" SG_GH_LOG_DIR="$T/st" env -u SG_GH_CALLER -u SG_GH_PASS "$d/session-bin/gh" issue view 7 >/dev/null
[ "$(awk '{print $6}' "$T/st/api.log" 2>/dev/null)" = unattributed ] && ok "6 a session that names no caller is unattributed" || ko "6 caller wrong: '$(cat "$T/st/api.log" 2>/dev/null)'"

# 7) the shim is never its own "real gh": a session PATH carries session-bin FIRST, so the resolution must skip it and
#    find the gh behind it. Skipping it by argv[0] does not work -- the shim execs this Python module, so argv[0] is the
#    module, not the shim -- and the call would recurse through the shim forever.
PY=$(command -v python3)
res=$(cd "$d" && PATH="$d/session-bin:$T/bin" /usr/bin/env -u SG_REAL_GH "$PY" -c 'import ghmeter; print(ghmeter.real_gh())')
[ "$res" = "$T/bin/gh" ] && ok "7 the shim resolves the real gh, never itself" || ko "7 real gh resolved to '$res'"

rm -rf "$T"; exit $fail
