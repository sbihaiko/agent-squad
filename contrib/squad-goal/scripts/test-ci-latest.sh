#!/bin/bash
# seconds: 0.5
# Regression test for ci_latest.py (#3167): a commit's check runs are collapsed to the newest run of each workflow, so a
# green rerun of a workflow releases the branch that an older red run of the same workflow still marks.
# The stub answers the same body whatever the route asks: a query string is not a filter (the defect of #3167 was the
# belief that filter=latest collapses two workflow runs; it collapses attempts inside one suite only).
# usage: bash test-ci-latest.sh [scripts dir]
d=${1:-$(cd "$(dirname "$0")" && pwd)}; T=$(mktemp -d); fail=0; ok() { echo "ok   $1"; }; ko() { echo "FAIL $1"; fail=1; }
run() { printf '%s' "$1" > "$T/cr.json"; printf '%s' "$2" > "$T/runs.json"; python3 "$d/ci_latest.py" "$T/cr.json" "$T/runs.json" 2>&1; }

# Case 1: the observed case of #3167. Suite 900 is an older dispatch of workflow 1: its `build` failed. Suite 901 is a
# later dispatch of the same workflow: its `build` succeeded. The answer must drop the older failure and keep the rest.
CR='{"check_runs":[
 {"id":1,"name":"build","status":"completed","conclusion":"failure","check_suite":{"id":900}},
 {"id":2,"name":"host-tests","status":"completed","conclusion":"success","check_suite":{"id":900}},
 {"id":3,"name":"publish","status":"completed","conclusion":"skipped","check_suite":{"id":900}},
 {"id":4,"name":"build","status":"completed","conclusion":"success","check_suite":{"id":901}},
 {"id":5,"name":"host-tests","status":"completed","conclusion":"success","check_suite":{"id":901}},
 {"id":6,"name":"publish","status":"completed","conclusion":"skipped","check_suite":{"id":901}}]}'
RUNS='{"workflow_runs":[
 {"id":700,"workflow_id":11,"check_suite_id":900,"created_at":"2026-12-11T13:00:00Z","status":"completed","conclusion":"failure"},
 {"id":701,"workflow_id":11,"check_suite_id":901,"created_at":"2026-12-11T15:30:00Z","status":"completed","conclusion":"success"}]}'
r=$(run "$CR" "$RUNS"); n=$(printf '%s' "$r" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(len(d["check_runs"]))' 2>/dev/null)
ids() { printf '%s' "$1" | python3 -c 'import json,sys; print(",".join(str(c["id"]) for c in json.load(sys.stdin)["check_runs"]))' 2>/dev/null; }
[ "$(ids "$r")" = "4,5,6" ] && ok "1 the older dispatch is dropped and the newer success kept" || ko "1 expected ids 4,5,6, got '$(ids "$r")'"

# Case 2: the newest run of the workflow is still in progress. Its checks are the answer, so the pass waits instead of
# landing on an older success.
CR2='{"check_runs":[
 {"id":1,"name":"build","status":"completed","conclusion":"success","check_suite":{"id":900}},
 {"id":4,"name":"build","status":"in_progress","conclusion":null,"check_suite":{"id":901}}]}'
RUNS2='{"workflow_runs":[
 {"id":700,"workflow_id":11,"check_suite_id":900,"created_at":"2026-12-11T13:00:00Z","status":"completed","conclusion":"success"},
 {"id":701,"workflow_id":11,"check_suite_id":901,"created_at":"2026-12-11T15:30:00Z","status":"in_progress","conclusion":null}]}'
r=$(run "$CR2" "$RUNS2")
[ "$(ids "$r")" = "4" ] && ok "2 the newest run in progress decides" || ko "2 the older success decided: $r"

# Case 3: two different workflows both post a check named `build`, and the newest run of one of them is red. A name-keyed
# collapse hides that red; a workflow-keyed one keeps it. The answer must keep both newest runs.
CR3='{"check_runs":[
 {"id":1,"name":"build","status":"completed","conclusion":"success","check_suite":{"id":900}},
 {"id":4,"name":"build","status":"completed","conclusion":"failure","check_suite":{"id":950}}]}'
RUNS3='{"workflow_runs":[
 {"id":700,"workflow_id":11,"check_suite_id":900,"created_at":"2026-12-11T13:00:00Z","status":"completed","conclusion":"success"},
 {"id":750,"workflow_id":22,"check_suite_id":950,"created_at":"2026-12-11T14:00:00Z","status":"completed","conclusion":"failure"}]}'
r=$(run "$CR3" "$RUNS3")
[ "$(ids "$r")" = "1,4" ] && ok "3 a red in another workflow is kept beside the first workflow's check" || ko "3 expected ids 1,4, got '$(ids "$r")'"

# Case 4: no actions runs (another app, or the read failed). Every check is kept: the collapse never hides a check it
# cannot attribute.
r=$(run "$CR" '{"workflow_runs":[]}')
n=$(printf '%s' "$r" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["check_runs"]))' 2>/dev/null)
[ "$n" = 6 ] && ok "4 an empty run list keeps every check" || ko "4 expected 6 kept, got '$n': $r"

# Case 5: a check whose suite belongs to no listed run is kept.
CR5='{"check_runs":[
 {"id":1,"name":"build","status":"completed","conclusion":"success","check_suite":{"id":900}},
 {"id":9,"name":"audit","status":"completed","conclusion":"failure","check_suite":{"id":999}}]}'
r=$(run "$CR5" "$RUNS")
[ "$(ids "$r")" = "9" ] && ok "5 an unattributable check is kept, the superseded suite is dropped" || ko "5 expected id 9, got '$(ids "$r")'"

# Case 6: an empty check-run list stays empty.
r=$(run '{"check_runs":[]}' '{"workflow_runs":[]}')
[ "$(printf '%s' "$r" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["check_runs"]))' 2>/dev/null)" = 0 ] && ok "6 an empty answer stays empty" || ko "6 empty answer changed: $r"

rm -rf "$T"; exit $fail
