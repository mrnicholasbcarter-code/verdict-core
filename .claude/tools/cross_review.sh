#!/bin/bash
# Cross-family code review through OmniRoute with OpenCodeReview (ocr): the script the
# /cross-review command of the verdict-cross-review plugin runs.
#
# Usage: cross_review.sh [<pr-number | worktree-path>] [--model <route>] [--brief "<what to check>"]
#   No target: the pull request of the current branch.
#   --model:   one reviewer route, and only that one: if it is unavailable the review fails closed.
#              Without it, the routes in VERDICT_REVIEW_MODELS are tried in order until one
#              completes: different model families on different quotas.
#
# The author's family is REVIEW_AUTHOR_FAMILY (default claude: the /cross-review command runs in
# Claude sessions). A reviewer of that family is refused, by the route asked for and by the model
# that answered: the point is a second opinion from another family. The review is of an exact
# commit, is stored per commit and per reviewer (<sha>.<route>.json), is reused only when the
# stored record's model is the reviewer asked for, and fails closed: an incomplete review, one whose
# tool calls failed, or one answered by another model than the one asked for is not a pass (#1445).
set -uo pipefail
TOOLS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$TOOLS/../.." && pwd)"
CHAIN="${VERDICT_REVIEW_MODELS:-cx/gpt-6.2-sol antigravity/gemini-3.8-flash-high gc/grok-4.7}"
export REVIEW_AUTHOR_FAMILY="${REVIEW_AUTHOR_FAMILY:-claude}"
# shellcheck source=review_pr.sh
source "$TOOLS/review_pr.sh"  # review_family only: review_pr.sh returns before doing anything when sourced

target=""; model=""; brief=""
while [ $# -gt 0 ]; do
  case "$1" in
    --model) model="${2:-}"; shift 2 ;;
    --brief) brief="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) if [ -z "$target" ]; then target="$1"; shift; else echo "unexpected argument: $1" >&2; exit 2; fi ;;
  esac
done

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
  refused=""
  [ "$(review_family "$m")" = "$REVIEW_AUTHOR_FAMILY" ] && refused=1
  if [ "$REVIEW_AUTHOR_FAMILY" = claude ]; then
    case "${m,,}" in *claude*|anthropic/*) refused=1 ;; esac
  fi
  if [ -n "$refused" ]; then
    echo "refused reviewer $m: the author is a $REVIEW_AUTHOR_FAMILY model, so this would not be a cross-family review" >&2
    [ -n "$model" ] && exit 2 || continue
  fi
  echo "== cross-family review by $m"
  # An empty suffix makes review_pr.sh name the record after the reviewer route.
  REVIEW_RECORD_SUFFIX="" bash "$TOOLS/review_pr.sh" "$target" "$brief" "$m"
  rc=$?
  if [ $rc -eq 0 ]; then
    echo "== review complete (reviewer $m). Findings are claims to check, not orders."
    exit 0
  fi
  echo "== reviewer $m did not complete (exit $rc): NOT a pass"
done
echo "== no reviewer completed. NOT a pass."
exit 1
