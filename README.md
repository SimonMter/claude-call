# claude-call

Voicebridge: Claude Code calls your Android phone when it needs you. Self-hosted, reachable only over Tailscale.

Start `claude` as usual. If it asks something or finishes while you are away from the PC, the phone rings. Accept, hear what Claude said, speak, and the reply is typed into that session. The call goes on until you hang up. Several sessions can run at once and call one after another.

Claude can also ring on its own with `call-user "..."`, even if you are at the PC, and hang up with `call-user --bye "..."`.

You can call Claude too: the app lists the open sessions, each with a normal call and a side question. A side question goes through `/btw`, so it does not interrupt Claude or add to its conversation.

You and Claude can speak German or English. The language is detected for every sentence.

You count as away after 120 seconds (`AFK_SECONDS`) without a key press or mouse move. There is no call if you typed in that terminal after Claude spoke, while Claude waits for its own subagents, or twice for the same message. If the app does not answer within 6 seconds, an ntfy alert is sent instead.

## Layout

This repo holds the source. `~/voicebridge` links to it and adds what is not in git: `.venv`, `models/` and `config.env` (contains the private ntfy topic).

| File | Purpose |
| :- | :- |
| `server.py` | FastAPI server on `127.0.0.1:8765` |
| `static/` | Call screen (`/call`) and message page (`/`) |
| `android/` | Android app that rings. `android/build.sh` builds it without Gradle |
| `claude-tmux` | Runs `claude` inside tmux. `~/.bashrc` defines `claude` to use it |
| `hook.sh` | Claude Code hook for `Stop`, `PermissionRequest` and `Notification` |
| `call-user`, `skill/` | Lets Claude decide to call, and tells it when to. The spoken answer is printed for Claude |
| `hook-prompt.sh` | Hook for `UserPromptSubmit`. Tells Claude when a prompt was spoken in a call |
| `voicectl` | `start`, `stop`, `status`, `call` (test call) |
| `voicebridge.service` | systemd user unit |

## Use

    claude            # in any terminal
    command claude    # without tmux and calls
    voicectl call     # test call
    journalctl --user -u voicebridge

After editing `server.py`, run `voicectl stop && voicectl start`.

## Setup on a new PC

    mkdir -p ~/voicebridge/models/piper
    ln -s "$PWD"/{server.py,hook.sh,voicectl,claude-tmux,call-user,hook-prompt.sh,skill,voicebridge.service,static,android,requirements.txt} ~/voicebridge/
    cd ~/voicebridge && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    (cd models/piper && ../../.venv/bin/python -m piper_tts.download_voices en_US-lessac-medium de_DE-thorsten-medium)
    # Natural voices (Supertonic 3, about 400 MB). Without them, Piper speaks.
    .venv/bin/hf download Supertone/supertonic-3 --include 'onnx/*' 'voice_styles/*' config.json LICENSE --local-dir models/supertonic-3
    .venv/bin/python -c "from faster_whisper import download_model as d; d('large-v3-turbo', output_dir='models/whisper/large-v3-turbo')"

The app shows what each session is working on. This comes from Claude Code's own files (`~/.claude/sessions` and the conversation logs), whose format can change with an update. Then the app only shows "working" or "ready".

Pick one of the ten voices in the app under Settings. The button in a call switches between your female and male favourite. The choice is stored in `voice.json`, the list of recent calls (who, when, how long) in `calls.json`.

Then create `config.env`, copy the unit to `~/.config/systemd/user/`, run `systemctl --user enable --now voicebridge`, add the hooks to `~/.claude/settings.json`, add `claude() { "$HOME/voicebridge/claude-tmux" "$@"; }` to `~/.bashrc`, and run `tailscale serve --bg 8765`. For calls that Claude starts, link `call-user` into `~/.local/bin` and `skill` to `~/.claude/skills/call-user`. To start at boot, run `loginctl enable-linger`.

For the app, run `android/build.sh` and open `https://<PUBLIC_HOST>/voicebridge.apk` on the phone. Keep `~/voicebridge/android.keystore` and its `.pass` file: updates must be signed with the same key.

`config.env` needs `PUBLIC_HOST` (the PC's MagicDNS name), `TAILSCALE_USER` (your Tailscale login) and `NTFY_TOPIC` (long and random). Optional: `NTFY_SERVER`, `NTFY_CLICK`, `AFK_SECONDS`, `RING_SECONDS`, `LANGUAGE` (`de` or `en`, to skip detection), `VOCABULARY` (names it should know, separated by commas), `PAUSE_SECONDS` (silence that ends your turn, 1.8), `WHISPER_MODEL`, `WHISPER_DEVICE` (`cpu` to leave the GPU alone), `CUDA_LIBS`, `PIPER_VOICE`, `PIPER_VOICE_DE`.

Speech recognition runs on an NVIDIA GPU if cuBLAS 12 is found, for example the copy that Ollama installs, and on the CPU otherwise. It frees the graphics memory after 10 minutes without a call.

## Safety

- The server listens on loopback. `tailscale serve` is the only way in, and only your own Tailscale login is accepted.
- Alerts contain fixed wording, never what Claude said.
- Permission prompts are answered only with an explicit button, and only if the prompt on screen is still the one you were shown. Dictated text is refused there.
- Nothing is typed unless Claude's input box or a question's free-text option is on screen. This relies on Claude Code's screen layout, so an update could make replies be refused until `parse_screen` is adjusted.

## Tests

    ~/voicebridge/.venv/bin/python -m unittest discover tests
