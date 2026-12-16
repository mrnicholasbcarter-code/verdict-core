#!/bin/bash
# PreToolUse(Bash): block `git stash` in this project (operator rule: no git stash
# across worktrees; the stash stack is shared by every worktree, and a stray
# `stash pop` conflicted the main checkout on 2026-11-23 twice).
# `git stash list` and `git stash show` are read-only and stay allowed.
# This file is versioned; the registration is not. Register it per machine in .claude/settings.local.json
# (git-ignored):
#   {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
#     "command": "\"$CLAUDE_PROJECT_DIR\"/.claude/hooks/block-git-stash.sh"}]}]}}
# What counts as a stash (#1407): git at the start of a line or after ; & | ( { ! or a backtick, after
# leading whitespace, VAR=value assignments, a wrapper (then, do, else, exec, command, env, nohup, time,
# sudo, xargs) or `bash|sh|zsh|dash -c "`, also as a path (/usr/bin/git); git's global options are
# skipped with their arguments, so `git -C stash status` is not a stash and `git -C repo stash` is.
# Without jq, or without a PCRE matcher (grep -P, else perl), the command cannot be parsed: the hook then
# blocks any command that mentions both git and stash, rather than letting every command through.
input=$(cat)
REASON='git stash is blocked in verdict-core: the stash stack is shared by all worktrees. To check whether a failure is pre-existing, run the test in a detached worktree of origin/main (git worktree add --detach /tmp/base-check origin/main) or commit a WIP commit first. git stash list/show are allowed.'
COARSE='This hook cannot parse the command (it needs jq, and grep -P or perl), so it blocks every command that mentions git and stash. Install jq and GNU grep or perl. git stash is blocked in verdict-core: the stash stack is shared by all worktrees.'
PATTERN=$(cat <<'EOF'
(?:^|[;&|({!`]|\b(?:then|do|else|exec|command|env|nohup|time|sudo|xargs)\s|\b(?:ba|z|da)?sh\s+-[A-Za-z]*c[A-Za-z]*\s+["'])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*(?:\S*/)?git(?:\s+(?>-[Cc]\s+\S+|--(?:git-dir|work-tree|namespace|super-prefix|config-env|attr-source)(?:=\S*|\s+\S+)|-\S+))*\s+stash\b(?!\s+(?:list|show)\b)
EOF
)
deny() {
  # A fixed string with no quotes or backslashes, so no jq is needed to write the answer.
  printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"%s"}}\n' "$1"
  exit 0
}
# 0: the command is a stash, 1: it is not, 2: no PCRE matcher could run.
pcre_match() {
  local rc
  if printf 'x\n' | grep -Pq 'x' 2>/dev/null; then
    printf '%s\n' "$1" | grep -Pq -- "$PATTERN" 2>/dev/null
    rc=$?
  elif command -v perl >/dev/null 2>&1; then
    printf '%s\n' "$1" | PATTERN="$PATTERN" perl -ne 'BEGIN { $p = $ENV{PATTERN} } $hit = 1 if /$p/; END { exit($hit ? 0 : 1) }' 2>/dev/null
    rc=$?
  else
    rc=2
  fi
  return $(( rc > 1 ? 2 : rc ))
}
if command -v jq >/dev/null 2>&1 && cmd=$(printf '%s' "$input" | jq -r '.tool_input.command // ""' 2>/dev/null); then
  pcre_match "$cmd"
  case $? in
    0) deny "$REASON";;
    1) exit 0;;
  esac
fi
# jq or a PCRE matcher is missing, or the input is not JSON: fail closed on anything that mentions git and stash (#1407).
if [[ $input == *git* && $input == *stash* ]]; then
  deny "$COARSE"
fi
exit 0
