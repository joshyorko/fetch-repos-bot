#!/usr/bin/env bash
# Run one Fetch Repos Bot pass on this host: seed -> producer -> N shared-queue
# consumers -> reporter. All RCC processes share one run-scoped SQLite DB and
# run dir under $FRB_STATE_DIR (outside output/).
#
#   FRB_ORG=<org-or-user> scripts/run_pipeline.sh
#   FRB_INPUT_FILE=devdata/fixtures/offline.json FRB_MAX_WORKERS=3 scripts/run_pipeline.sh
#
# Environment:
#   FRB_ORG / FRB_INPUT_FILE  what to fetch (see fetchbot/seed.py)
#   FRB_MAX_WORKERS           upper bound on concurrent consumers (default 4)
#   FRB_RUN_ID                reuse/resume a run (default: generated)
#   FRB_STATE_DIR             state root (default <repo>/.fetch-repos)
#   FRB_REQUIRE_SUCCESS=1     also fail when any repo failed (default: fail only if incomplete)
#   RCC                       rcc binary (default: rcc on PATH)
#
# Exit status: the Reporter's (0 = reconciled complete), or the first setup error.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
RCC="${RCC:-rcc}"
export FRB_RUN_ID="${FRB_RUN_ID:-run-$(date -u +%Y%m%dT%H%M%SZ)-$RANDOM}"
export FRB_STATE_DIR="${FRB_STATE_DIR:-$ROOT/.fetch-repos}"
MAX_WORKERS="${FRB_MAX_WORKERS:-4}"
RUN_DIR="$FRB_STATE_DIR/runs/$FRB_RUN_ID"
# Private repositories need a token. Without GITHUB_TOKEN/GH_TOKEN, reuse the GitHub
# CLI login once for every worker (FRB_USE_GH_AUTH=0 disables this).
if [[ -z "${GITHUB_TOKEN:-}${GH_TOKEN:-}" && "${FRB_USE_GH_AUTH:-1}" != "0" ]] && command -v gh >/dev/null 2>&1; then
  if gh_token="$(gh auth token 2>/dev/null)" && [[ -n "$gh_token" ]]; then
    export GITHUB_TOKEN="$gh_token"
  fi
  unset gh_token
fi
mkdir -p "$RUN_DIR/logs/console"

stage() {  # machine-readable progress for the Assistant / CI summary
  printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >> "$RUN_DIR/stages.log"
  echo "==> [$FRB_RUN_ID] $*"
}
rcc_task() {  # rcc_task <Task> <console-log-name>
  "$RCC" run -r robot.yaml -t "$1" --silent > "$RUN_DIR/logs/console/$2.log" 2>&1
}

if ! [[ "$MAX_WORKERS" =~ ^[1-9][0-9]*$ ]]; then
  echo "FRB_MAX_WORKERS must be a positive integer" >&2; exit 2
fi

stage "seed"
if ! rcc_task Seed seed; then
  stage "failed seed"; cat "$RUN_DIR/logs/console/seed.log" >&2; exit 3
fi

stage "producer"
producer_rc=0
rcc_task Producer producer || producer_rc=$?

pending=0
if rcc_task QueueStatus queue-status && [[ -f "$RUN_DIR/pending-repos.txt" ]]; then
  pending="$(tr -dc '0-9' < "$RUN_DIR/pending-repos.txt")"
fi
workers=$(( pending < MAX_WORKERS ? pending : MAX_WORKERS ))
if (( producer_rc != 0 )); then
  stage "producer failed rc=$producer_rc; skipping consumers, reconciling"
  workers=0
fi

if (( workers > 0 )); then
  stage "consumers $workers pending=$pending"
  pids=()
  for i in $(seq 1 "$workers"); do
    FRB_WORKER_ID="worker-$i" rcc_task Consumer "worker-$i" &
    pids+=("$!")
  done
  failed_workers=0
  for pid in "${pids[@]}"; do wait "$pid" || failed_workers=$((failed_workers + 1)); done
  stage "consumers joined failed_workers=$failed_workers"
else
  stage "consumers skipped pending=$pending"
fi

stage "reporter"
reporter_rc=0
rcc_task Reporter reporter || reporter_rc=$?
grep -a '^{"verdict"' "$RUN_DIR/logs/console/reporter.log" | tail -n 1 || true
stage "done rc=$reporter_rc"
echo "Report:    $RUN_DIR/final/report.json"
echo "Dashboard: $RUN_DIR/dashboard.html"
exit "$reporter_rc"
