#!/bin/bash
# Cross-family code review through OmniRoute with OpenCodeReview (ocr).
#
# Usage: cross_review.sh [<pr-number | worktree-path>] [--model <route>] [--brief "<what to check>"]
#   No target: the pull request of the current branch.
#   --model:   one reviewer route. Without it, the routes in VERDICT_REVIEW_MODELS are tried in
#              order until one completes: different model families on different quotas.
#
# The author of the code here is a Claude model, so a Claude reviewer is refused: the point is a
# second opinion from another family. The review is of an exact commit, is stored per commit and
# per reviewer, and fails closed: an incomplete review, or one whose tool calls failed, is not a pass.
set -uo pipefail
REPO=/home/nick/dev/verdict-core
BASE=/tmp/claude-takeover
CHAIN="${VERDICT_REVIEW_MODELS:-cx/gpt-6.1-sol antigravity/gemini-3.8-flash-high gc/grok-4.7}"

target=""; model=""; brief=""
while [ $# -gt 0 ]; do
  case "$1" in
    --model) model="${2:-}"; shift 2 ;;
    --brief) brief="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) if [ -z "$target" ]; then target="$1"; shift; else echo "unexpected argument: $1" >&2; exit 2; fi ;;
  esac
done

# The review scripts live in /tmp; put them back from the durable copy after a reboot.
if [ ! -x "$BASE/review_pr.sh" ] || [ ! -f "$BASE/run_review.py" ]; then
  bash "$REPO/.claude/tools-backup/restore.sh" >/dev/null || { echo "review scripts missing and could not be restored" >&2; exit 2; }
fi

if [ -z "$target" ]; then
  target=$(gh pr view --json number --jq .number 2>/dev/null) || { echo "no pull request for the current branch: pass a PR number or a worktree path" >&2; exit 2; }
fi
if [ -z "$brief" ]; then
  title=""
  [ -d "$target" ] || title=$(cd "$REPO" && gh pr view "$target" --json title --jq .title 2>/dev/null)
  brief="verdict-core change${title:+: $title}. Check that it does what it says, that every new test would fail without the change, that nothing weakens an existing test, gate or safety invariant, that bad input fails closed, and that documents describe only what the code does."
fi

[ -n "$model" ] && CHAIN="$model"
for m in $CHAIN; do
  case "$m" in
    *claude*|cc/*|anthropic/*)
      echo "refused reviewer $m: the author is a Claude model, so this would not be a cross-family review" >&2
      [ -n "$model" ] && exit 2 || continue ;;
  esac
  # cx/gpt-6.1-sol keeps the plain record name, so reviews already stored for a commit are reused.
  suffix=""; [ "$m" = "cx/gpt-6.1-sol" ] || suffix=".$(printf '%s' "$m" | tr '/:' '--')"
  echo "== cross-family review by $m"
  REVIEW_RECORD_SUFFIX="$suffix" "$BASE/review_pr.sh" "$target" "$brief" "$m"
  rc=$?
  if [ $rc -eq 0 ]; then
    echo "== review complete (reviewer $m). Findings are claims to check, not orders."
    exit 0
  fi
  echo "== reviewer $m did not complete (exit $rc): NOT a pass"
done
echo "== no reviewer completed. NOT a pass."
exit 1
