#!/bin/sh
# Claude Code hook for UserPromptSubmit. If the prompt was spoken in a phone call, the server
# answers with a short note for Claude, and this prints it. Always exits 0, so it blocks nothing.
PATH="$PATH:/usr/bin:/bin"
[ -n "$TMUX_PANE" ] || exit 0
out=$(curl -s -m 3 -H 'Content-Type: application/json' -H "X-Tmux-Pane: $TMUX_PANE" \
  --data-binary @- "http://127.0.0.1:${VOICEBRIDGE_PORT:-8765}/notify" 2>/dev/null)
case $out in *additionalContext*) printf '%s\n' "$out" ;; esac
exit 0
