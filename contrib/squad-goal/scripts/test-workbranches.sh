#!/bin/bash
# seconds: 1.99
# Regression test for workbranches.sh (#3146): the pass lists the remote's branches with `git ls-remote`, which is free, and
# reads the open-issue list only when at least one head names an issue. An idle profile spends no GitHub read on a work-branch
# pass: the open-issue list of the aggregate door is one GraphQL query, so reading it with no work branch burns points every
# cycle for nothing. Stub gh (every argv logged), a bare local remote, temp state dir. One line per case.
# usage: bash test-workbranches.sh [scripts dir]
d=${1:-$(cd "$(dirname "$0")" && pwd)}; T=$(mktemp -d); fail=0; ok() { echo "ok   $1"; }; ko() { echo "FAIL $1"; fail=1; }
trap 'rm -rf "$T"' EXIT
G=/usr/bin/git; mkdir -p "$T/s" "$T/st" "$T/bin" "$T/co"
cp "$d/workbranches.sh" "$d/address.sh" "$d/ghread.py" "$d/ghthrottle.py" "$d/ghcall.sh" "$T/s/" 2>/dev/null
cat > "$T/s/env.sh" <<J
export SG_STATE=$T/st SG_REPO=x/y SG_CHECKOUT=$T/co SG_LAND_REMOTE=\${SG_LAND_REMOTE:-$T/origin.git}
export SG_GH_AGGREGATE_WINDOW=0 SG_GH_CACHE_WINDOW=0 SG_GH_COOLDOWN=0.001 SG_GH_COOLDOWN_JITTER=0.001
. "$T/s/address.sh"; . "$T/s/ghcall.sh"
J
# wb: one sg_work_branches call, then its exit code, its reason and its list, each on a named line.
cat > "$T/s/wb.sh" <<'J'
#!/bin/bash
. "$(dirname "$0")/env.sh"; . "$(dirname "$0")/workbranches.sh"
sg_work_branches "$SG_LAND_REMOTE"; rc=$?
printf 'rc=%s\n' "$rc"; printf 'err=%s\n' "$wb_err"; printf 'closed=%s\n' "$(printf '%s' "$wb_closed" | tr '\n' '|')"; printf 'list=%s\n' "$(printf '%s' "$wb_list" | tr '\n' '|')"
J
# The stub: the open-issue list as the aggregate query answers it; every argv logged.
cat > "$T/bin/gh" <<J
#!/bin/bash
echo "\$*" >> "$T/gh.log"
case "\$*" in
  *"issues(states: OPEN"*) n=\$(for x in \${OPEN:-7}; do printf '{"number":%s,"title":"t","body":"","state":"OPEN","labels":{"nodes":[]}},' "\$x"; done); echo "{\"data\":{\"repository\":{\"issues\":{\"pageInfo\":{\"hasNextPage\":false},\"nodes\":[\${n%,}]}}}}";;
  *) echo '{}';;
esac
J
chmod +x "$T/bin/gh"; export PATH="$T/bin:$PATH"
(cd "$T/co" && $G init -q -b main && echo x > f && $G add f && $G -c user.email=a@b -c user.name=t commit -q -m init && $G branch -q dev)
$G clone -q --bare "$T/co" "$T/origin.git"
push() { rm -rf "$T/w"; $G clone -q "$T/origin.git" "$T/w" 2>/dev/null
  (cd "$T/w" && $G checkout -q -b "$1" origin/dev && echo y > "g-$(printf '%s' "$1" | tr / _)" && $G add -A && $G -c user.email=a@b -c user.name=t commit -q -m "work $1" && $G push -q origin "$1" 2>/dev/null); rm -rf "$T/w"; }
wb() { bash "$T/s/wb.sh" 2>&1; }
calls() { awk '/issues\(states: OPEN/ { n++ } END { print n + 0 }' "$T/gh.log" 2>/dev/null; }

# 1) a remote with only main and dev reads no open-issue list
: > "$T/gh.log"; r=$(wb)
case "$r" in "rc=0"*"list=") ok "an idle remote lists no work branch and succeeds";; *) ko "idle: '$r'";; esac
[ "$(calls)" = 0 ] && [ ! -s "$T/gh.log" ] && ok "an idle remote spends no GitHub read" || ko "idle remote made $(calls) open-issue read(s): $(cat "$T/gh.log")"
# 2) a branch that is not a work branch reads no open-issue list either
push feature/7-q; : > "$T/gh.log"; r=$(wb)
[ "$(calls)" = 0 ] && ok "a non-work branch spends no open-issue read" || ko "a non-work branch made $(calls) read(s)"
# 3) a work branch with an open issue is listed, and the read happens once
push gui/7-x; : > "$T/gh.log"; r=$(OPEN=7 wb)
tip=$($G -C "$T/origin.git" rev-parse gui/7-x)
case "$r" in *"list=$tip gui/7-x 7|"*) ok "a work branch with an open issue is listed";; *) ko "listed: '$r'";; esac
[ "$(calls)" = 1 ] && ok "the open-issue list is read once for the work branches" || ko "one work branch made $(calls) reads"
# 4) a work branch whose issue is closed is not listed, and the read that proves it still happens
push gui/8-y; : > "$T/gh.log"; r=$(OPEN=7 wb)
lst=$(printf '%s\n' "$r" | sed -n 's/^list=//p'); cl=$(printf '%s\n' "$r" | sed -n 's/^closed=//p')
case "$lst" in *"gui/8-y"*) ko "a branch whose issue is closed was listed";; *) ok "a branch whose issue is closed is not listed";; esac
case "$cl" in *"$($G -C "$T/origin.git" rev-parse gui/8-y) gui/8-y 8|"*) ok "a closed work branch is kept as sha, branch and issue (#3174)";; *) ko "closed work branch not kept: '$cl'";; esac
[ "$(calls)" = 1 ] && ok "the closed issue is proved by one read" || ko "closed issue: $(calls) reads"
# 5) an unreadable remote fails before any GitHub read
: > "$T/gh.log"; r=$(SG_LAND_REMOTE=$T/none.git wb)
case "$r" in "rc=1"*"err=the remote branch list is not readable"*) ok "an unreadable remote fails and names the list";; *) ko "unreadable: '$r'";; esac
[ "$(calls)" = 0 ] && ok "an unreadable remote reads no open-issue list" || ko "unreadable remote made $(calls) read(s)"
exit "$fail"
