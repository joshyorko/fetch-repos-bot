#!/usr/bin/env bash
# Offline acceptance for shared-queue workers (real RCC processes, local fixtures).
#
#   scripts/acceptance.sh [scenario ...]     scenarios: mixed empty interrupted malformed assistant (default: all)
#
# Uses an isolated FRB_STATE_DIR and a fake GITHUB_TOKEN (checked for leaks).
# Fault hooks (fetchbot/faults.py) are enabled only inside this script.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
RCC="${RCC:-rcc}"
WORK="${FRB_ACCEPTANCE_DIR:-$(mktemp -d -t frb-acceptance-XXXXXX)}"
export FRB_STATE_DIR="$WORK/state"
export GITHUB_TOKEN="ghp_ACCEPTANCEfakeToken0000000000000000"
export GIT_TERMINAL_PROMPT=0
FIX="$(scripts/make_fixtures.sh "$WORK/fixtures" 9)"
rm -f output/*.robolog output/log.html  # token scans must only see this suite's logs
SCENARIOS=("$@"); (( ${#SCENARIOS[@]} )) || SCENARIOS=(mixed empty interrupted malformed assistant)
CHECK=(python3 -I tests/acceptance_checks.py)
failures=0
run_dir() { echo "$FRB_STATE_DIR/runs/$FRB_RUN_ID"; }
rcc_task() { "$RCC" run -r robot.yaml "$@" --silent > "$(run_dir)/logs/console/$LOGNAME_.log" 2>&1; }
note() { echo; echo "=== $*"; }

scenario_mixed() {
  export FRB_RUN_ID="acc-mixed-$$" FRB_INPUT_FILE="$FIX/seed-mixed.json" FRB_MAX_WORKERS=3
  export FRB_ALLOW_FAULT_INJECTION=1 FRB_FAULT_SLEEP_BEFORE_CLONE="repo-02=4,repo-05=3,repo-07=2"
  scripts/run_pipeline.sh || { echo "pipeline exit $? (expected 0: complete with failures)"; return 1; }
  "${CHECK[@]}" mixed "$(run_dir)" "$GITHUB_TOKEN"
}

scenario_empty() {
  export FRB_RUN_ID="acc-empty-$$" FRB_INPUT_FILE="$FIX/seed-empty.json" FRB_MAX_WORKERS=3
  scripts/run_pipeline.sh || return 1
  "${CHECK[@]}" empty "$(run_dir)" "$GITHUB_TOKEN"
}

scenario_interrupted() {
  # 6 repos, 2 workers. One worker stalls on repo-02 and is SIGKILLed mid-attempt;
  # the other publishes repo-04's result and dies before releasing the input.
  python3 -I - "$FIX" <<'PY'
import json, sys
src = json.load(open(f"{sys.argv[1]}/seed-good.json"))
src["repos"] = src["repos"][:6]
json.dump(src, open(f"{sys.argv[1]}/seed-six.json", "w"))
PY
  export FRB_RUN_ID="acc-interrupted-$$" FRB_INPUT_FILE="$FIX/seed-six.json"
  mkdir -p "$(run_dir)/logs/console"
  LOGNAME_=seed rcc_task -t Seed && LOGNAME_=producer rcc_task -t Producer || return 1
  declare -A pid
  for w in worker-1 worker-2; do
    FRB_ALLOW_FAULT_INJECTION=1 FRB_FAULT_SLEEP_BEFORE_CLONE="repo-02=120" FRB_FAULT_CRASH_AFTER_RESULT="repo-04" \
      FRB_WORKER_ID="$w" setsid "$RCC" run -r robot.yaml -t Consumer --silent \
      > "$(run_dir)/logs/console/$w.log" 2>&1 &
    pid[$w]=$!
  done
  victim=""
  for _ in $(seq 1 120); do  # find the worker holding repo-02
    hit="$(grep -l '"repo_key": "fixture/repo-02"' "$(run_dir)"/logs/worker-*/launch-*/items/*.log 2>/dev/null | head -1)"
    if [[ -n "$hit" ]]; then victim="$(basename "$(dirname "$(dirname "$(dirname "$hit")")")")"; break; fi
    sleep 0.5
  done
  [[ -n "$victim" ]] || { echo "repo-02 was never reserved"; return 1; }
  other=worker-1; [[ "$victim" == worker-1 ]] && other=worker-2
  wait "${pid[$other]}"; echo "survivor $other exited rc=$? (crash-after-result expected)"
  sleep 1
  kill -KILL -- "-${pid[$victim]}" 2>/dev/null; wait "${pid[$victim]}" 2>/dev/null
  echo "SIGKILLed $victim while it held repo-02"
  LOGNAME_=reporter-before rcc_task -t Reporter && { echo "reporter should fail on an incomplete run"; return 1; }
  "${CHECK[@]}" interrupted-before "$(run_dir)" || return 1
  cp "$(run_dir)/final/report.json" "$(run_dir)/final/report-before-recovery.json"
  # All workers have exited -> recovery is safe. Then resume the same run (no faults).
  FRB_CONFIRM_WORKERS_STOPPED=1 FRB_ORPHAN_MINUTES=0 LOGNAME_=recover rcc_task --dev -t RecoverOrphanedItems || return 1
  cat "$(run_dir)/recoveries.jsonl"
  FRB_MAX_WORKERS=2 scripts/run_pipeline.sh || return 1
  "${CHECK[@]}" interrupted-after "$(run_dir)" "$GITHUB_TOKEN"
}

scenario_malformed() {
  export FRB_RUN_ID="acc-malformed-$$" FRB_INPUT_FILE="$FIX/seed-good.json"
  python3 -I - "$FIX" <<'PY'
import json, sys
src = json.load(open(f"{sys.argv[1]}/seed-good.json"))
src["repos"] = src["repos"][:2]
json.dump(src, open(f"{sys.argv[1]}/seed-two.json", "w"))
PY
  export FRB_INPUT_FILE="$FIX/seed-two.json"
  mkdir -p "$(run_dir)/logs/console"
  LOGNAME_=seed rcc_task -t Seed && LOGNAME_=producer rcc_task -t Producer || return 1
  FRB_ALLOW_FAULT_INJECTION=1 LOGNAME_=inject rcc_task --dev -t InjectMalformedItem || return 1
  FRB_WORKER_ID=worker-1 LOGNAME_=worker-1 rcc_task -t Consumer || true  # the bad item fails, loop continues
  LOGNAME_=reporter rcc_task -t Reporter && { echo "reporter should flag the unexpected item"; return 1; }
  "${CHECK[@]}" malformed "$(run_dir)"
}

scenario_assistant() {
  # Headless Assistant through RCC: its own Robocorp log must not capture the token.
  export FRB_RUN_ID="acc-assistant-$$" FRB_MAX_WORKERS=2
  python3 -I - "$FIX" <<'PY'
import json, sys
src = json.load(open(f"{sys.argv[1]}/seed-good.json"))
src["repos"] = src["repos"][:2]
json.dump(src, open(f"{sys.argv[1]}/seed-two.json", "w"))
PY
  export FRB_INPUT_FILE="$FIX/seed-two.json"
  rm -f output/*.robolog output/log.html
  ASSISTANT_HEADLESS=1 "$RCC" run -r robot.yaml -t AssistantOrg --silent > "$WORK/assistant.log" 2>&1 \
    || { tail -20 "$WORK/assistant.log"; return 1; }
  ls output/*.robolog >/dev/null 2>&1 || { echo "assistant wrote no robolog to scan"; return 1; }
  "${CHECK[@]}" assistant "$(run_dir)" "$GITHUB_TOKEN"
}

for s in "${SCENARIOS[@]}"; do
  note "scenario: $s"
  start=$(date +%s)
  if "scenario_$s"; then echo "PASS $s ($(( $(date +%s) - start ))s)"; else echo "FAIL $s"; failures=$((failures + 1)); fi
  unset FRB_ALLOW_FAULT_INJECTION FRB_FAULT_SLEEP_BEFORE_CLONE FRB_FAULT_CRASH_AFTER_RESULT FRB_INPUT_FILE
done
echo; echo "Acceptance state: $FRB_STATE_DIR"
(( failures == 0 )) && echo "ACCEPTANCE PASSED" || echo "ACCEPTANCE FAILED ($failures)"
exit "$failures"
