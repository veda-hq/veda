#!/bin/bash
# PreToolUse (Bash), PostToolUse (Bash|mcp__ccd_pr__set_monitor|
# mcp__ccd_pr__get_status|mcp__ccd_turn__wrap_up), PostToolUseFailure
# (mcp__ccd_pr__set_monitor) and Stop handler: the list of pull requests this
# session opened, a warning in the model's context (additionalContext) for each
# open one that Auto-fix is not on for, and a hold of the turn's end for it, at
# most twice. Refuses a background `gh pr create`. The handler itself is
# dist/hooks/autofix.js (source: src/hooks/autofix.ts).
exec node "${BASH_SOURCE[0]%/*}/../dist/hooks/autofix.js" "$@"
