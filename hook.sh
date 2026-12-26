#!/bin/sh
# Claude Code hook: forwards the event to Voicebridge.
# Prints nothing and always exits 0, so it can never approve, deny or block anything.
# Only a Claude inside tmux can be answered from the phone, so others stay silent.
PATH="$PATH:/usr/bin:/bin"
[ -n "$TMUX_PANE" ] || exit 0
curl -s -m 5 -o /dev/null -H 'Content-Type: application/json' -H "X-Tmux-Pane: $TMUX_PANE" \
  --data-binary @- "http://127.0.0.1:${VOICEBRIDGE_PORT:-8765}/notify" 2>/dev/null
exit 0
