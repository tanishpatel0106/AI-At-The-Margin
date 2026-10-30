#!/usr/bin/env bash
# Run the whole experiment unattended, so the results and dashboard are ready in the morning.
#
#   conda activate aim            # or: source .venv/bin/activate
#   bash scripts/run_overnight.sh            # live API calls (finishes in ~3-5 hours)
#   MODE=batch bash scripts/run_overnight.sh # Stages A/B via Batch APIs: ~half price, can take longer
#
# Before you walk away:
#   1. Stay for the first minute: `aim verify` connects to WRDS and you must approve the Duo push.
#   2. Confirm the cost prompt (the total of the dry runs is printed).
#   3. Keep the Mac on power with the lid open (the script uses `caffeinate` to stop it sleeping).
#
# Safe to re-run: completed calls and WRDS pulls are reused, only missing work is done.
# Per-stage spending caps live in config/experiment.yaml (collection.budget_cap_usd).

set -u
cd "$(dirname "$0")/.."

MODE="${MODE:-live}"
STAMP="$(date +%Y%m%d_%H%M%S)"
mkdir -p logs
LOG="logs/overnight_${STAMP}.log"
FAILED=""

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

if ! command -v aim >/dev/null 2>&1; then
  echo "aim is not on PATH: activate the environment first (conda activate aim)." >&2
  exit 1
fi

say() { echo "[$(date +%H:%M:%S)] $*" | tee -a "$LOG"; }

# run <label> <command...>: runs a step, logs it, records failures and carries on.
run() {
  label="$1"
  shift
  say ">>> $label"
  if "$@" >>"$LOG" 2>&1; then
    say "    ok"
  else
    say "    FAILED (see $LOG)"
    FAILED="$FAILED\n  - $label"
  fi
}

say "Overnight run started (mode: $MODE). Log: $LOG"

# 1. Phase 0: approve the Duo push on your phone now.
say ">>> aim verify (approve the WRDS Duo push now)"
aim verify 2>&1 | tee -a "$LOG"
if [ "${PIPESTATUS[0]}" -ne 0 ]; then
  say "aim verify reported a HALT. Fix the issue in docs/PHASE0_VERIFICATION.md and re-run."
  exit 1
fi

# 2. Cache the security master while the WRDS session is fresh.
run "aim wrds pull (security master)" aim wrds pull

# 3. Dry runs (required before spending) and one confirmation for the whole night.
BATCH_FLAG=""
if [ "$MODE" = "batch" ]; then BATCH_FLAG="--batch"; fi
for stage in A B C; do
  if [ "$stage" = "C" ]; then
    aim plan --stage "$stage" --dry-run 2>&1 | tee -a "$LOG" | tail -3
  else
    aim plan --stage "$stage" --dry-run $BATCH_FLAG 2>&1 | tee -a "$LOG" | tail -3
  fi
done
printf "\nStart collection for all three stages now? [y/N] "
read -r answer
case "$answer" in
  y|Y|yes|YES) ;;
  *) say "Cancelled before any spend."; exit 0 ;;
esac

# Keep the Mac awake until this script exits.
if command -v caffeinate >/dev/null 2>&1; then
  caffeinate -dimsu -w $$ &
fi

# 4. Collection (Phase 5). Live mode: A, B, C in turn. Batch mode: submit A/B, run C live, then poll.
if [ "$MODE" = "batch" ]; then
  run "submit Stage A batch" aim collect --stage A --batch --yes --skip-verify
  run "submit Stage B batch" aim collect --stage B --batch --yes --skip-verify
  run "collect Stage C (live, web search)" aim collect --stage C --yes --skip-verify
  say ">>> polling batches every 10 minutes (up to 20 hours)"
  for i in $(seq 1 120); do
    aim batch-poll --stage A >>"$LOG" 2>&1
    aim batch-poll --stage B >>"$LOG" 2>&1
    if ! grep -q '"state": "submitted"' data/processed/batches.json 2>/dev/null; then
      say "    all batches collected"
      break
    fi
    sleep 600
  done
else
  run "collect Stage A (1,440 calls)" aim collect --stage A --yes --skip-verify
  run "collect Stage B (720 calls)" aim collect --stage B --yes --skip-verify
  run "collect Stage C (480 calls, web search)" aim collect --stage C --yes --skip-verify
fi
# A second pass picks up any calls that failed on transport errors.
run "retry transport failures" sh -c "aim collect --stage A --resume --yes --skip-verify && aim collect --stage B --resume --yes --skip-verify && aim collect --stage C --resume --yes --skip-verify"

# 5. Parsing, resolution, factors (Phases 3-4), then analysis + dashboard (Phase 6).
run "parse" aim parse
run "resolve tickers" aim resolve
run "factors: ACWI proxy" aim factors build --universe acwi_proxy --skip-verify
run "factors: US broad" aim factors build --universe us_broad --skip-verify
run "CRSP validation" aim wrds validate-crsp
run "refresh: exposures, analysis, figures, RESULTS.md, dashboard" aim refresh

say "Finished."
if [ -n "$FAILED" ]; then
  say "Steps that failed:$(printf "$FAILED")"
  say "Re-run this script, or the single commands, after fixing them (completed work is kept)."
  say "If WRDS steps failed on a Duo timeout, run: aim factors build && aim refresh (and approve the push)."
fi
say "View the results: aim dashboard serve  ->  http://127.0.0.1:8765  (switch the dataset to 'live')"
say "Report: docs/RESULTS.md   Figures: data/outputs/figures/"
