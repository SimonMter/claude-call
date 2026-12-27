# Voicebridge

Claude Code calls your Android phone when it needs you. You talk, it answers, and the work goes on.

Speech recognition and voices run on your own PC. The phone reaches it only through your private [Tailscale](https://tailscale.com) network.

> **Unofficial hobby project.** Not made, endorsed or supported by Anthropic. "Claude" is Anthropic's trademark. Voicebridge was built for one setup (Debian 13, X11, an NVIDIA graphics card, Android) and has not been tested on others.

## What it does

- **Claude calls you** when it asks something or finishes while you are away from the PC. The phone rings with a full call screen, locked or not.
- **You call Claude.** The app lists your open Claude Code sessions, what each one is doing, and your recent calls.
- **Side questions** go through `/btw`, so they do not interrupt Claude's work.
- **Claude can decide to call**, for example when you say "call me when you're done", and it can hang up.
- **Real conversation:** interrupt Claude by talking, mute yourself, and speak German or English. The language is detected each time.
- **Ten voices**, five female and five male.

## How it works

```
Claude Code in tmux ──hooks──> server.py on your PC <──Tailscale──> Android app
                    <──types your reply──
```

Claude Code hooks tell the server what Claude said. The server rings the app, reads the text aloud, turns your speech into text and types it into that session.

You count as away after 120 seconds without a key press or mouse move. It does not ring if you typed in that terminal after Claude spoke, and never for a call you declined. If you do not pick up, it rings once more after three minutes. After that the message is left in the app, with a missed call notification, and calling back starts with it.

## Before you start

You need:

- Linux with systemd and Python 3 (tested with 3.13), `tmux`, `ffmpeg` and `curl`
- An X11 desktop with `libXss` (Debian: `libxss1`). On Wayland the PC cannot tell whether you are there, so you may always count as away
- [Claude Code](https://code.claude.com/docs) (tested with 2.1.358)
- Tailscale on the PC and the phone, with MagicDNS and HTTPS certificates turned on
- Android 12 or newer
- To build the app: JDK 17, `zip`, and the Android SDK with platform 36 and build-tools 36.0.0
- About 3 GB of disk space

An NVIDIA graphics card is recommended. Recognition uses it if cuBLAS 12 is found, for example the copy that Ollama installs. Otherwise it runs on the processor, which is slower.

## Setup

**1. Install the server.** Run this in the folder of this repo:

```bash
mkdir -p ~/voicebridge/models/piper ~/.local/bin ~/.claude/skills ~/.config/systemd/user
ln -s "$PWD"/{server.py,hook.sh,hook-prompt.sh,voicectl,claude-tmux,call-user,skill,voicebridge.service,static,android,requirements.txt} ~/voicebridge/
ln -s ~/voicebridge/{voicectl,call-user} ~/.local/bin/
ln -s ~/voicebridge/skill ~/.claude/skills/call-user
cd ~/voicebridge
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

`~/.local/bin` must be in your `PATH`.

**2. Download the speech models** (about 2 GB), still in `~/voicebridge`:

```bash
.venv/bin/python -c "from faster_whisper import download_model as d; d('large-v3-turbo', output_dir='models/whisper/large-v3-turbo')"
.venv/bin/hf download Supertone/supertonic-3 --include 'onnx/*' 'voice_styles/*' config.json LICENSE --local-dir models/supertonic-3
# Simpler voices, used only if the ones above are missing
(cd models/piper && ../../.venv/bin/python -m piper_tts.download_voices en_US-lessac-medium de_DE-thorsten-medium)
```

**3. Create `~/voicebridge/config.env`:**

```ini
PUBLIC_HOST=my-pc.my-tailnet.ts.net
TAILSCALE_USER=me@example.com
```

`PUBLIC_HOST` is the PC's full MagicDNS name, `TAILSCALE_USER` your Tailscale login. Only this login is let in.

**4. Start it** and make it reachable in your tailnet:

```bash
cp voicebridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now voicebridge
loginctl enable-linger    # also start at boot
tailscale serve --bg 8765
```

**5. Connect Claude Code.** Merge this into `~/.claude/settings.json`. Keep what is already there:

```json
{
  "hooks": {
    "Stop": [{ "hooks": [{ "type": "command", "command": "$HOME/voicebridge/hook.sh", "async": true, "timeout": 10 }] }],
    "PermissionRequest": [{ "hooks": [{ "type": "command", "command": "$HOME/voicebridge/hook.sh", "async": true, "timeout": 10 }] }],
    "Notification": [{ "matcher": "permission_prompt|idle_prompt|elicitation_dialog", "hooks": [{ "type": "command", "command": "$HOME/voicebridge/hook.sh", "async": true, "timeout": 10 }] }],
    "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "$HOME/voicebridge/hook-prompt.sh", "timeout": 5 }] }]
  },
  "permissions": {
    "allow": ["Skill(call-user)", "Bash(call-user *)"]
  }
}
```

The `permissions` part is optional. It lets Claude call you without asking first.

Then add this to `~/.bashrc` and open a new terminal, so that `claude` runs inside tmux:

```bash
claude() { "$HOME/voicebridge/claude-tmux" "$@"; }
```

**6. Build and install the app:**

```bash
~/voicebridge/android/build.sh
```

It looks for the SDK in `~/Android/Sdk`, or in `ANDROID_HOME`. On the phone, open `https://<PUBLIC_HOST>/voicebridge.apk`, install it, open it and allow what it asks for. Then try **Settings → Test call**.

Keep `~/voicebridge/android.keystore` and `android.keystore.pass` private and safe. Updates must be signed with the same key.

## Volume

The app plays calls on the loudspeaker (or your headset), at the media volume. Then you cannot interrupt Claude by talking; tap **Talk** instead. The **Speaker** button switches to phone call sound, where interrupting works. Next to it is a volume slider, from 50% to 250%; above 100% the sound gets a little rougher. The phone remembers both.

## Everyday use

```bash
claude                     # as usual, in any terminal
command claude             # without tmux and calls
call-user "Dinner?"        # ring the phone and print the spoken answer
call-user --bye "Bye!"     # say goodbye and hang up
voicectl status            # also: start, stop, call (test call)
journalctl --user -u voicebridge   # includes what the phone noted about failed calls, never what was said
```

After changing `server.py`, run `voicectl stop && voicectl start`. This ends a call that is going on. The app loads changed pages by itself.

## Options

All of these are optional and go into `config.env`. Restart the server afterwards.

| Option | Default | Meaning |
| :- | :- | :- |
| `AFK_SECONDS` | `120` | You count as away after this time |
| `KEEP_AWAKE` | `1` | While Claude Code is open: no sleep, no screen timeout, no automatic lock. `0` turns this off |
| `RING_SECONDS` | `45` | How long it rings |
| `RETRY_SECONDS` | `180` | Wait before ringing a second time. `0` rings only once |
| `LANGUAGE` | detected | `de` or `en`, to fix the language |
| `VOCABULARY` | | Names it should recognise, separated by commas |
| `PAUSE_SECONDS` | `1.8` | Silence that ends your turn |
| `SHORT_PAUSE_SECONDS` | `0.9` | The same after a complete sentence (graphics card only) |
| `VOICE_SPEED` | `1.0` | Speaking speed |
| `VOICE_LOUDNESS` | `0.22` | How loud the natural voices are. `0.16` is soft, above `0.35` starts to sound pressed |
| `WHISPER_MODEL` | `large-v3-turbo` | Folder name in `models/whisper` |
| `WHISPER_DEVICE` | | `cpu` leaves the graphics card alone |
| `CUDA_LIBS` | | Folder with the cuBLAS 12 libraries |
| `NTFY_TOPIC` | off | Sends a push through [ntfy](https://ntfy.sh) if the app does not respond. Use a long random name, because anyone who knows it can read along |
| `NTFY_SERVER` | `https://ntfy.sh` | Your own ntfy server |
| `NTFY_CLICK` | off | `1` adds a link to the push, which reveals your PC's name to the ntfy server |

## Your own look

The name, icon and call screen figure can be replaced without touching this repo:

- `APP_NAME` in `config.env`: the app's name on the phone
- `~/voicebridge/custom/android/res/drawable/icon.xml` and `small.xml`: the app icon and the notification icon, as Android vector drawables
- `~/voicebridge/custom/static/`: your version of any file in `static/`, for example `character.js` for the figure on the call screen

Name and icons are built into the app, so run `android/build.sh` and install it again.

## Privacy and safety

- **Your PC stays unlocked while Claude Code is open**, and the screen stays on, unless you set `KEEP_AWAKE=0`. Lock it yourself when you leave it where others can reach it.
- **What leaves your network:** speech is processed on your PC. Your words then go to Claude like anything you type into Claude Code. ntfy pushes contain only fixed wording.
- **Who gets in:** the server listens on `127.0.0.1`. `tailscale serve` is the only way in from outside, and only your own login is accepted. Never use Tailscale Funnel with it.
- **Your Tailscale account is the key.** Whoever controls it can talk to your Claude sessions, and those can run commands on your PC.
- **Permission prompts** are only answered with an explicit button, never by voice, and only if the prompt is still the one you were shown.
- **Stored on the PC:** `calls.json` holds who called, when and for how long, but not what was said.
- **It depends on Claude Code's screen layout and internal files.** An update can break replies or the activity display until this project is adjusted. If the screen is not recognised, nothing is typed.

## Files

| File | Purpose |
| :- | :- |
| `server.py` | The server: calls, speech, terminal |
| `static/` | The app's pages and the call screen |
| `android/` | The Android app, built without Gradle |
| `claude-tmux` | Runs `claude` inside tmux |
| `hook.sh`, `hook-prompt.sh` | Claude Code hooks |
| `call-user`, `skill/` | Let Claude call you, and tell it when to |
| `voicectl`, `voicebridge.service` | Control the server |
| `tests/` | `~/voicebridge/.venv/bin/python -m unittest discover tests` |

## License

[MIT](LICENSE). The models and libraries are installed separately and have their own licenses. Among them, [Supertonic 3](https://huggingface.co/Supertone/supertonic-3) uses OpenRAIL-M, which restricts some uses, and Piper uses GPL-3.0.
