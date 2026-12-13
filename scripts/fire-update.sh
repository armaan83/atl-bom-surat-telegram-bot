#!/usr/bin/env bash
# External twice-daily trigger for the Telegram bot.
#
# GitHub's own `schedule` cron is unreliable on the free plan: it drops runs
# and fires hours late (measured 3 of 12 windows, each 3-4 h late, while
# GitHub's status page said "all systems operational"). So an external
# scheduler calls this script at 10:05 AM and 10:05 PM Atlanta time instead.
#
# What it does:
#   1. Asks GitHub whether its own cron already produced a run in the last
#      WINDOW_MINUTES (90). If yes, the slot is covered -> do nothing.
#   2. Otherwise dispatch the workflow with mode=all, mark_seen=true so the
#      headlines in this run count as sent.
#
# Even if this script double-fires or races GitHub's cron, the duplicate-send
# guard in bot.py (MIN_SEND_GAP_MINUTES, default 6 h) means you only ever
# receive one update per slot.
#
# Auth: the GitHub token comes from the local credential store via
# `git credential fill` — nothing secret is stored in this file or the repo.

set -uo pipefail

REPO="armaan83/atl-bom-surat-telegram-bot"
WORKFLOW_ID="450800875"
WINDOW_MINUTES="${WINDOW_MINUTES:-90}"   # lookback for "GitHub already ran"
MODE="${MODE:-all}"                      # override with MODE=test for a ping
MARK_SEEN="${MARK_SEEN:-true}"

# Run from the repo root so `git credential fill` finds the remote/helper.
cd "$(dirname "$0")/.." || exit 1

TOKEN=$(printf 'protocol=https\nhost=github.com\n\n' \
        | git credential fill 2>/dev/null | sed -n 's/^password=//p')
if [ -z "$TOKEN" ]; then
  echo "ERROR: no GitHub token available from 'git credential fill'" >&2
  exit 1
fi

# Did GitHub's own schedule already cover this slot? Any failure here is
# treated as "no" so we still deliver — bot.py's guard absorbs duplicates.
ALREADY=$(curl -fsS --max-time 30 \
    -H "Authorization: Bearer $TOKEN" \
    "https://api.github.com/repos/$REPO/actions/runs?event=schedule&per_page=10" \
  | python3 -c '
import json, sys, datetime
window = datetime.timedelta(minutes=int(sys.argv[1]))
now = datetime.datetime.now(datetime.timezone.utc)
runs = json.load(sys.stdin)["workflow_runs"]
recent = [
    r for r in runs
    if now - datetime.datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) < window
    and r["conclusion"] in (None, "success")   # None = still queued/running
]
print("yes" if recent else "no")
' "$WINDOW_MINUTES" 2>/dev/null || echo "no")

if [ "$ALREADY" = "yes" ]; then
  echo "GitHub's own schedule already fired in the last ${WINDOW_MINUTES} min — slot covered, nothing to do."
  exit 0
fi

echo "No recent scheduled run — dispatching mode=$MODE mark_seen=$MARK_SEEN"
CODE=$(curl -sS --max-time 30 -X POST \
    -H "Authorization: Bearer $TOKEN" \
    -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/$REPO/actions/workflows/$WORKFLOW_ID/dispatches" \
    -d "{\"ref\":\"main\",\"inputs\":{\"mode\":\"$MODE\",\"mark_seen\":$MARK_SEEN}}" \
    -o /dev/null -w '%{http_code}')
echo "dispatch HTTP $CODE"
[ "$CODE" = "204" ] || exit 1
