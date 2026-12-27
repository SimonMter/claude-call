"""Voicebridge: answer a Claude Code session in tmux by voice from a phone.

Listens on loopback only. `tailscale serve` is the only way in from other devices.
"""
import asyncio
import ctypes
import functools
import hashlib
import io
import json
import os
import re
import signal
import subprocess
import threading
import time
import wave
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import numpy as np
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

HOME = Path(os.environ.get("VOICEBRIDGE_HOME", Path.home() / "voicebridge"))
STATIC = Path(__file__).resolve().parent / "static"
CUSTOM = HOME / "custom/static"  # your own versions of files in static/


def load_config():
    cfg = {}
    path = HOME / "config.env"
    if path.exists():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                cfg[key.strip()] = value.strip()
    return {**cfg, **{k[12:]: v for k, v in os.environ.items() if k.startswith("VOICEBRIDGE_")}}


CFG = load_config()
AFK_SECONDS = float(CFG.get("AFK_SECONDS", "120"))
RING_SECONDS = float(CFG.get("RING_SECONDS", "45"))
RETRY_SECONDS = float(CFG.get("RETRY_SECONDS", "180"))  # 0: never ring a second time
LOUDNESS = float(CFG.get("VOICE_LOUDNESS", "0.22"))
TMUX = [CFG.get("TMUX_BIN", "tmux")] + (["-L", CFG["TMUX_SOCKET"]] if CFG.get("TMUX_SOCKET") else [])
ALLOWED_HOSTS = {"127.0.0.1", "localhost"} | {h for h in [CFG.get("PUBLIC_HOST")] if h}
ALLOWED_USER = CFG.get("TAILSCALE_USER", "")
TEST = "test"
SHELLS = {"bash", "zsh", "fish", "sh", "dash", "ksh", "tcsh"}


# ---------- tmux ----------

class BridgeError(Exception):
    pass


def tmux(*args):
    try:
        r = subprocess.run([*TMUX, *args], capture_output=True, text=True, timeout=5)
    except FileNotFoundError:
        raise BridgeError("tmux is not installed")
    if r.returncode:
        raise BridgeError(f"tmux: {r.stderr.strip()}")
    return r.stdout


def claude_panes():
    """Every tmux pane that runs Claude Code."""
    try:
        rows = tmux("list-panes", "-a", "-F", "\t".join(f"#{{{f}}}" for f in (
            "pane_id", "pane_current_command", "pane_tty", "pane_current_path", "pane_title"))).splitlines()
    except BridgeError:
        return []
    return [dict(zip(("pane", "command", "tty", "path", "title"), r.split("\t"))) for r in rows if r.split("\t")[1] == "claude"]


def is_working(pane, title):
    """Claude Code shows a spinner in the title, and a line such as "Thinking… (12s)"."""
    return bool(re.match(r"[\u2800-\u28ff]", title) or
                any(re.match(r"[^\w\s❯●⎿│─] \S+…", line) for line in read_screen(pane)[0]))


CLAUDE_HOME = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
_steps = {}  # conversation file -> (its size, what it says)


def describe_step(name, given):
    """One tool call in plain words."""
    file = Path(str(given.get("file_path") or given.get("notebook_path") or "")).name
    if name == "Bash":
        return given.get("description") or "Running a command"
    if file:
        return {"Read": "Reading ", "Write": "Writing "}.get(name, "Editing ") + file
    if name in ("Agent", "Task"):
        return "Helper: " + (given.get("description") or "working")
    return {"Grep": "Searching the code", "Glob": "Looking for files", "WebSearch": "Searching the web", "WebFetch": "Reading a web page",
            "AskUserQuestion": "Asking you a question", "TodoWrite": "Planning", "ExitPlanMode": "Showing its plan"}.get(
                name, given.get("description") or "Using " + name.split("__")[-1].replace("_", " "))


def read_steps(lines):
    """What was asked last, and what Claude has done since, from the end of a conversation log."""
    asked, said, steps, known, running = "", "", [], set(), {}
    for line in lines:
        if b'"user"' not in line and b'"assistant"' not in line and b'"call-started"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") == "call-started" and entry.get("name"):  # written before the message it belongs to
            entry = {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": entry.get("toolUseId"), "name": entry["name"], "input": entry.get("input")}]}}
        kind, content = entry.get("type"), (entry.get("message") or {}).get("content")
        if kind not in ("user", "assistant") or entry.get("isSidechain") or entry.get("isMeta") or entry.get("isCompactSummary"):
            continue
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else [b for b in content or [] if isinstance(b, dict)]
        for b in blocks:
            text = str(b.get("text") or "").strip()
            if kind == "user" and b.get("type") == "text" and text and not text.startswith(("<", "[", "Caveat:")):
                asked, said, steps, running = text, "", [], {}
            elif kind == "assistant" and b.get("type") == "text" and text:
                said = text
            elif b.get("type") == "tool_use":
                if b.get("id") and b["id"] in known:
                    continue
                known.add(b.get("id"))
                steps.append(describe_step(b.get("name") or "a tool", b.get("input") or {})[:140])
                running[b.get("id")] = steps[-1]
            elif b.get("type") == "tool_result":
                running.pop(b.get("tool_use_id"), None)
    return {"asked": asked[:400], "said": speakable(said)[:400], "steps": steps[-6:], "running": next(reversed(running.values()), "")}


def activity(pid):
    """What the Claude Code process is doing now. Uses its own files, so it is None if a version stores them differently."""
    try:
        info = json.loads((CLAUDE_HOME / f"sessions/{int(pid)}.json").read_text())
        folder = re.sub(r"[^A-Za-z0-9]", "-", info["cwd"])
        log = CLAUDE_HOME / "projects" / folder / (info["sessionId"] + ".jsonl")
        size = log.stat().st_size if log.exists() else 0
        if _steps.get(log, (None,))[0] != size:
            lines = []
            if size:
                with log.open("rb") as f:
                    f.seek(max(0, size - 3_000_000))
                    lines = f.read().split(b"\n")[1 if size > 3_000_000 else 0:]
            if len(_steps) > 50:
                _steps.clear()
            _steps[log] = (size, read_steps(lines))
        out = dict(_steps[log][1])
        busy = info.get("status") == "busy"
        running = out.pop("running")
        out["now"] = (running or "Thinking") if busy else ""
        started = info.get("promptedAt") if busy else info.get("statusUpdatedAt")
        out["busy"], out["seconds"] = busy, max(0, round(time.time() - started / 1000)) if started else None
        return out
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def claude_processes():
    """Terminal -> process id, for every running Claude Code."""
    found = {}
    for proc in Path("/proc").iterdir():
        try:
            if proc.name.isdigit() and (proc / "comm").read_text().strip() == "claude":
                tty = os.readlink(proc / "fd/0")
                if tty.startswith("/dev/pts/"):
                    found[tty] = int(proc.name)
        except OSError:
            continue
    return found


def pane_activity(pane):
    tty = next((p["tty"] for p in claude_panes() if p["pane"] == pane), None)
    pid = claude_processes().get(tty)
    return activity(pid) if pid else None


def list_sessions():
    out, ttys, processes = [], set(), claude_processes()
    for p in claude_panes():
        ttys.add(p["tty"])
        m = messages.get(p["pane"])
        try:
            can_type, dialog = inspect_pane(p["pane"])
        except BridgeError:
            continue
        side = parse_side(*read_screen(p["pane"]))
        if dialog:
            status = "needs a decision"
        elif not can_type and not (side and side["overlay"]):
            status = "busy"
        elif is_working(p["pane"], p["title"]):
            status = "working"
        elif m and not m["answered"]:
            status = "waiting for you"
        else:
            status = "ready"
        # Claude Code sets the terminal title to a symbol and a short summary of the task.
        title = re.sub(r"^[^\w(]+", "", p["title"]).strip()
        out.append({"pane": p["pane"], "project": Path(p["path"]).name or "/", "title": "" if title == "Claude Code" else title,
                    "status": status, "last": m["text"][:200] if m else "", "activity": activity(processes.get(p["tty"], 0)),
                    "callable": True, "in_call": bool(call and call["pane"] == p["pane"])})
    for tty, pid in processes.items():
        if tty not in ttys:
            try:
                project = Path(os.readlink(f"/proc/{pid}/cwd")).name or "/"
            except OSError:
                continue
            out.append({"pane": "", "project": project, "title": "", "status": "started outside tmux, cannot be called", "last": "",
                        "activity": activity(pid), "callable": False, "in_call": False})
    return out


def claude_pane(pane):
    """Check that a pane reported by a hook still exists and still runs Claude."""
    for line in tmux("list-panes", "-a", "-F", "#{pane_id}\t#{pane_current_command}").splitlines():
        found, command = line.split("\t", 1)
        if found == pane:
            if command in SHELLS:
                raise BridgeError("Claude Code has exited in that terminal")
            return pane
    raise BridgeError("That Claude session has been closed")


RULE = re.compile(r"^─{5,}")
INPUT = re.compile(r"^❯(\s|$)")
OPTION = re.compile(r"^\s+(❯)?\s*(\d)\.\s+(\S.*?)\s*$")
HINT = re.compile(r"\besc to cancel\b|\benter to (confirm|select|submit)\b", re.I)


def parse_screen(lines, pane=""):
    """Returns (can_type, dialog) for a Claude Code screen.

    The input box is a "❯" line directly under a horizontal rule, closed by another rule.
    A dialog is whatever follows the last rule and ends in a key hint such as "esc to cancel".
    Anything else is treated as neither, so nothing gets typed into it.
    """
    rules = [i for i, line in enumerate(lines) if RULE.match(line)]
    if not rules:
        return False, None
    below = lines[rules[-1] + 1:]
    if any(HINT.search(line) for line in below):
        options = [m for m in map(OPTION.match, below) if m]
        hints = " ".join(line for line in below if HINT.search(line))
        choices = [{"key": m[2], "label": m[3]} for m in options]
        if "to switch" in hints:
            choices.append({"key": "Right", "label": "Next question"})
        free = next((m[2] for m in options if m[3] == "Type something else"), None)
        screen = "\n".join(line for line in below if line.strip() and not line.startswith("╌"))
        return False, {"options": choices, "screen": screen, "freeText": free,
                       "cursor": next((m[2] for m in options if m[1]), None),
                       "id": hashlib.sha256(f"{pane}\n{screen}".encode()).hexdigest()[:16]}
    return len(rules) > 1 and bool(INPUT.match(lines[rules[-2] + 1])), None


def read_screen(pane):
    """The visible lines and the cursor position (column, row)."""
    # The input box uses a no-break space after the cursor.
    lines = tmux("capture-pane", "-p", "-t", pane).replace("\xa0", " ").rstrip().splitlines()
    x, y = tmux("display-message", "-p", "-t", pane, "#{cursor_x} #{cursor_y}").split()
    return lines, (int(x), int(y))


def inspect_pane(pane):
    if pane == TEST or pane.startswith("ask-"):
        return True, None
    claude_pane(pane)
    return parse_screen(read_screen(pane)[0], pane)


def parse_overlay(lines):
    """In a small terminal, /btw covers the input box: a "▔" rule, the questions, the answer, key hints."""
    top = next((i for i in range(len(lines) - 1, -1, -1) if re.match(r"\s*▔{5,}", lines[i])), None)
    if top is None:
        return None
    body = lines[top + 1:]
    asked = [i for i, line in enumerate(body) if re.match(r" {1,3}/btw\b", line)]
    if not asked:
        return None
    # The answer is indented by four spaces, the key hints (which can wrap) by two.
    end = next((i for i in range(asked[-1] + 1, len(body)) if re.match(r" {1,3}\S", body[i])), len(body))
    rows = [line.strip() for line in body[asked[-1] + 1:end]]
    more = any(row.endswith("↓") for row in rows)
    rows = [re.sub(r"\s*[↑↓]$", "", row) for row in rows]
    while rows and not rows[0]:
        rows.pop(0)
    while rows and not rows[-1]:
        rows.pop()
    waiting = "to copy" not in " ".join(body[end:])
    return {"question": body[asked[-1]].strip().removeprefix("/btw").strip(" …"), "rows": rows, "more": more,
            "answer": "" if waiting else join_rows(rows), "focused": True, "done": not waiting and bool(rows), "overlay": True}


def join_rows(rows):
    """Undo the line wrapping of the terminal, but keep paragraphs."""
    return re.sub(r"(?<!\n)\n(?!\n)", " ", "\n".join(rows)).strip()


def read_overlay(pane, side):
    """The whole answer, scrolling down where it does not fit."""
    rows = side["rows"]
    for _ in range(60):
        if not side["more"]:
            break
        tmux("send-keys", "-t", pane, "Down")
        time.sleep(0.15)
        side = parse_overlay(read_screen(pane)[0])
        if not side:
            break
        new = side["rows"]
        overlap = next((k for k in range(min(len(rows), len(new)), 0, -1) if rows[-k:] == new[:k]), 0)
        rows = rows + new[overlap:]
    return join_rows(rows)


def parse_side(lines, cursor=(0, 0)):
    """The panel that /btw opens: to the right of the conversation, as a box in a narrow terminal,
    or over the input box in a small one.

    Returns None without a panel, else its last question, the answer, whether that is complete,
    and whether the panel has the keyboard.
    """
    overlay = parse_overlay(lines)
    if overlay:
        return overlay
    top = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith("╭") and "✕" in lines[i]), None)
    if top is not None:
        end = next((i for i in range(top, len(lines)) if lines[i].startswith("╰")), len(lines))
        body = [line.strip().strip("│") for line in lines[top + 1:end]]
        focused = top < cursor[1] < end
    else:
        columns = [line.index("│") for line in lines if line.find("│") > 20]
        column = max(set(columns), key=columns.count, default=0)
        if columns.count(column) < 8:
            return None
        body = [line[line.index("│", column - 3) + 1:] if line.find("│", column - 3) >= 0 else "" for line in lines]
        focused = cursor[0] > column
    rules = [i for i, line in enumerate(body) if line.strip().startswith("─────")]
    if not rules:
        return None
    box = next((i for i in rules if i + 1 < len(body) and body[i + 1].strip().startswith("❯")), rules[0])
    hint = " ".join(body[box + 1:])
    talk = body[:box]
    asked = next((i for i in range(len(talk) - 1, -1, -1) if talk[i].strip().startswith("❯")), None)
    question, answer = "", ""
    if asked is not None:
        start = next((i for i in range(asked, len(talk)) if talk[i].strip().startswith("●")), len(talk))
        question = " ".join(line.strip(" ❯") for line in talk[asked:start]).strip()
        answer = join_rows([line.strip().removeprefix("●").strip() for line in talk[start:]])
    return {"overlay": False, "question": question, "answer": answer, "focused": focused, "done": bool(answer) and "esc to stop" not in hint}


def leave_side_panel(pane):
    """Give the keyboard back to the main input box. Text typed for Claude must not land in the panel."""
    side = parse_side(*read_screen(pane))
    if side and side["focused"]:
        if not side["done"] and side["question"]:
            raise BridgeError("A side question is being answered in that terminal. Try again in a moment.")
        tmux("send-keys", "-t", pane, "Escape")
        time.sleep(0.4)
        side = parse_side(*read_screen(pane))
        if side and side["focused"]:
            raise BridgeError("The side question panel has the keyboard, so nothing was typed.")


SIDE_HINT = " (Spoken question: answer in one to three spoken sentences, same language, no markdown.)"


def ask_side(pane, text):
    """Ask through /btw. This does not interrupt Claude or add to the conversation."""
    text = "".join(c for c in re.sub(r"\s+", " ", text) if c.isprintable()).strip()
    with tmux_lock:
        claude_pane(pane)
        leave_side_panel(pane)
        can_type, dialog = inspect_pane(pane)
        if dialog or not can_type:
            raise BridgeError("Claude needs a decision first. Call the session itself for that.")
        tmux("send-keys", "-t", pane, "-l", "--", f"/btw {text}{SIDE_HINT}")
        time.sleep(0.5)
        tmux("send-keys", "-t", pane, "Enter")
    squeeze = lambda s: re.sub(r"\W", "", s)
    deadline = time.time() + 90
    while time.time() < deadline:
        time.sleep(0.7)
        lines, cursor = read_screen(pane)
        side = parse_side(lines, cursor)
        shown = squeeze(side["question"])[:40] if side else ""
        if side and side["done"] and shown and squeeze(text + SIDE_HINT).startswith(shown):
            with tmux_lock:
                if side["overlay"]:
                    side["answer"] = read_overlay(pane, side)
                    leave_side_panel(pane)
                elif side["focused"]:  # close only this answer, so the terminal looks as before
                    tmux("send-keys", "-t", pane, "C-x")
                    time.sleep(0.1)
                    tmux("send-keys", "-t", pane, "x")
                    time.sleep(0.4)
                    leave_side_panel(pane)
            return side["answer"]
    raise BridgeError("The side question got no answer")


tmux_lock = threading.Lock()


def send_text(pane, text, dialog_id=None):
    """Type a reply into the input box, or into the open question's free-text option."""
    text = re.sub(r"\s+", " ", text)
    text = "".join(c for c in text if c.isprintable()).strip()
    if not text:
        raise BridgeError("The reply is empty")
    if pane == TEST:
        store(TEST, "reply", f"I heard you say: {text}. The call works. You can hang up now.", "test")
        return text
    with tmux_lock:
        leave_side_panel(pane)
        can_type, dialog = inspect_pane(pane)
        if dialog:
            if not dialog["freeText"]:
                raise BridgeError("Claude is showing a choice. Pick one of the buttons instead.")
            if dialog["id"] != dialog_id:
                raise BridgeError("The question on screen has changed. Read it again before answering.")
            tmux("send-keys", "-t", pane, dialog["freeText"])
            time.sleep(0.4)
            now = inspect_pane(pane)[1]
            if not now or now["cursor"] != dialog["freeText"] or now["freeText"] != dialog["freeText"]:
                raise BridgeError("Could not open the free-text answer, so nothing was typed.")
        elif not can_type:
            raise BridgeError("Claude's input box is not visible, so nothing was typed.")
        elif dialog_id:
            raise BridgeError("That question is no longer open, so nothing was typed.")
        tmux("send-keys", "-t", pane, "-l", "--", text)
        time.sleep(0.4)  # lets the TUI take the text in before Enter arrives
        tmux("send-keys", "-t", pane, "Enter")
    return text


def send_choice(pane, key, dialog_id):
    with tmux_lock:
        leave_side_panel(pane)
        dialog = inspect_pane(pane)[1]
        if not dialog or dialog["id"] != dialog_id:
            raise BridgeError("The prompt on screen has changed. Read it again before choosing.")
        if key != "Escape" and key not in {o["key"] for o in dialog["options"]}:
            raise BridgeError("That option is not on screen.")
        tmux("send-keys", "-t", pane, key)


# ---------- messages ----------

messages = {}  # pane id -> the last thing that Claude session said


def store(pane, kind, text, session, cwd="", quiet=False):
    messages[pane] = {"id": str(time.time_ns()), "pane": pane, "kind": kind, "text": text, "time": time.time(),
                      "session": session, "project": Path(cwd).name if cwd else "", "answered": False,
                      "called": quiet, "ask": None, "bye": False, "next": None}
    return messages[pane]


voice_language = "en"  # what the user spoke last
hushed = set()  # panes whose Claude said goodbye: what it writes after that is no reason to call


def latest():
    waiting = [m for m in messages.values() if not m["answered"]]
    return max(waiting or messages.values(), key=lambda m: m["time"], default=None)


def describe(event, last=None):
    """Turn a hook payload into (kind, text). None means there is nothing new to say."""
    name = event.get("hook_event_name")
    if name == "Stop":
        return "reply", event.get("last_assistant_message") or "Claude has finished and is waiting for you."
    if name == "PermissionRequest":
        tool, data = event.get("tool_name", "a tool"), event.get("tool_input") or {}
        if tool == "AskUserQuestion":
            parts = []
            for q in data.get("questions", []):
                options = "\n".join(f"{i}. {o.get('label')}" for i, o in enumerate(q.get("options", []), 1))
                parts.append(f"{q.get('question')}\n{options}")
            return "choice", "\n\n".join(parts) or "Claude has a question."
        if tool == "ExitPlanMode":
            return "choice", "Claude has a plan ready for approval.\n\n" + data.get("plan", "")
        detail = data.get("command") or data.get("file_path") or data.get("url") or json.dumps(data)[:500]
        why = f"{data['description']}\n\n" if data.get("description") else ""
        return "choice", f"Claude asks permission to use {tool}.\n\n{why}{detail}"
    if name == "Notification" or "message" in event:
        kind = {"permission_prompt": "choice", "elicitation_dialog": "choice"}.get(event.get("notification_type"), "reply")
        # The generic notification follows the detailed hook event for the same wait. Keep the detailed one.
        if name and last and not last["answered"] and last["kind"] == kind and last["session"] == event.get("session_id"):
            return None
        return kind, event.get("message") or "Claude is waiting for you."
    return None


async def push(kind):
    topic = CFG.get("NTFY_TOPIC")
    if not topic:
        return
    # Only this fixed wording leaves the tailnet, never what Claude said.
    body = {"choice": "Claude needs a decision", "left": "Claude left you a message"}.get(kind, "Claude is waiting for your reply")
    headers = {"Title": "Voicebridge", "Priority": "high", "Tags": "speech_balloon"}
    if CFG.get("NTFY_CLICK") == "1" and CFG.get("PUBLIC_HOST"):
        headers["Click"] = f"https://{CFG['PUBLIC_HOST']}/"
    url = f"{CFG.get('NTFY_SERVER', 'https://ntfy.sh')}/{topic}"
    started = time.time()
    for attempt in range(1, 6):
        try:
            async with httpx.AsyncClient(timeout=4) as client:
                r = await client.post(url, content=body, headers=headers)
            if r.status_code < 400:
                print(f"push sent in {time.time() - started:.1f}s, attempt {attempt}", flush=True)
                return
            print(f"push refused: HTTP {r.status_code}", flush=True)
            if r.status_code < 500 and r.status_code != 429:
                return
        except httpx.HTTPError as e:
            print(f"push attempt {attempt} failed: {type(e).__name__}", flush=True)
        await asyncio.sleep(attempt)


# ---------- away from the PC? ----------

class IdleInfo(ctypes.Structure):
    _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int), ("kind", ctypes.c_int),
                ("since", ctypes.c_ulong), ("idle", ctypes.c_ulong), ("mask", ctypes.c_ulong)]


def desktop_idle():
    """Seconds since the last key press or mouse move, or infinity with nobody logged in."""
    try:
        x11, xss = ctypes.CDLL("libX11.so.6"), ctypes.CDLL("libXss.so.1")
    except OSError:
        return float("inf")
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XDefaultRootWindow.argtypes = x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    xss.XScreenSaverQueryInfo.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(IdleInfo)]
    os.environ.setdefault("XAUTHORITY", str(Path.home() / ".Xauthority"))
    display = x11.XOpenDisplay(os.environ.get("DISPLAY", ":0").encode())
    if not display:
        return float("inf")
    try:
        info = IdleInfo()
        ok = xss.XScreenSaverQueryInfo(display, x11.XDefaultRootWindow(display), ctypes.byref(info))
        return info.idle / 1000 if ok else float("inf")
    finally:
        x11.XCloseDisplay(display)


def last_typed(pane=None):
    """When a key was last pressed in a terminal attached to tmux. Replies from the phone do not count."""
    try:
        session = tmux("display-message", "-p", "-t", pane, "#{session_id}").strip() if pane else None
        rows = [r.split("\t") for r in tmux("list-clients", "-F", "#{session_id}\t#{client_activity}").splitlines()]
        return max((float(t) for sid, t in rows if session in (None, sid)), default=0)
    except BridgeError:
        return 0


def idle_seconds():
    if "FAKE_IDLE" in CFG:  # tests
        return float(CFG["FAKE_IDLE"])
    return min(desktop_idle(), time.time() - last_typed())


# ---------- staying awake ----------

AWAKE_FILE = HOME / "awake.json"  # the screen settings to put back, also after a crash
inhibitor = None


def xset(*args):
    env = {"DISPLAY": ":0", "XAUTHORITY": str(Path.home() / ".Xauthority"), **os.environ}
    try:
        r = subprocess.run(["xset", *args], capture_output=True, text=True, timeout=5, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return None if r.returncode else r.stdout


def screen_settings():
    """What the screen does when nobody touches the PC, or None without an X desktop."""
    q = xset("q") or ""
    saver = re.search(r"timeout:\s+(\d+)\s+cycle:\s+(\d+)", q)
    dpms = re.search(r"Standby:\s+(\d+)\s+Suspend:\s+(\d+)\s+Off:\s+(\d+)", q)
    if not saver:
        return None
    return {"saver": list(saver.groups()), "dpms": list(dpms.groups()) if dpms else None,
            "dpms_on": "DPMS is Enabled" in q}


def hold_screen():
    """No blanking, so also no automatic lock. Repeated, as other programs may switch it on again."""
    now = screen_settings()
    if not now or (now["saver"][0] == "0" and not now["dpms_on"]):
        return
    if not AWAKE_FILE.exists():
        AWAKE_FILE.write_text(json.dumps(now))
    xset("s", "off")
    xset("-dpms")


def release_screen():
    try:
        old = json.loads(AWAKE_FILE.read_text())
    except (OSError, ValueError):
        return
    if xset("s", *old["saver"]) is None:
        return  # no desktop right now, try again later
    if old["dpms"]:
        xset("dpms", *old["dpms"])
    xset("+dpms" if old["dpms_on"] else "-dpms")
    AWAKE_FILE.unlink()


def keep_awake(on):
    """While Claude Code is open the PC must not sleep, or the phone cannot reach it."""
    global inhibitor
    if on:
        if inhibitor is None or inhibitor.poll() is not None:
            try:
                inhibitor = subprocess.Popen(["systemd-inhibit", "--what=sleep:idle", "--who=voicebridge",
                                              "--why=Claude Code is running", "--mode=block", "sleep", "infinity"],
                                             start_new_session=True)
                print("keeping the PC awake while Claude is open", flush=True)
            except OSError as e:
                print(f"cannot block sleep: {e}", flush=True)
        hold_screen()
    else:
        if inhibitor:
            # systemd-inhibit does not pass the signal on to its sleep, so both are stopped.
            try:
                os.killpg(inhibitor.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            inhibitor.wait(timeout=5)
            inhibitor = None
            print("Claude is closed, the PC may sleep again", flush=True)
        release_screen()


def route_device():
    """The network the PC reaches the internet through."""
    try:
        rows = [r.split() for r in Path("/proc/net/route").read_text().splitlines()[1:]]
    except OSError:
        return None
    return min(((int(r[6]), r[0]) for r in rows if r[1] == r[7] == "00000000"), default=(0, None))[1]


async def stay_awake():
    network = None
    while True:
        if (now := route_device()) != network:
            network = now
            print(f"the PC is online through {now or 'nothing'}", flush=True)
        try:
            await asyncio.to_thread(lambda: keep_awake(CFG.get("KEEP_AWAKE", "1") != "0" and bool(claude_processes())))
        except Exception as e:
            print(f"keep awake: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(10)


# ---------- calls ----------

phones = set()  # one queue per connected phone app
call = None
CALLS_FILE = HOME / "calls.json"
calls_lock = threading.Lock()


def call_history():
    try:
        return json.loads(CALLS_FILE.read_text())
    except (OSError, ValueError):
        return []


def remember_call(ended, why):
    """Add a call to the list of recent calls. Only who, when and how long, not what was said."""
    result = "answered" if ended.get("answered") else why if why in ("missed", "declined") else "cancelled"
    entry = {"time": ended["started"], "project": ended.get("project", ""), "pane": ended["pane"], "direction": ended.get("direction", "in"),
             "btw": ended["btw"], "result": result, "seconds": round(time.time() - ended["answered"]) if ended.get("answered") else 0}
    try:
        with calls_lock:
            partial = CALLS_FILE.with_suffix(".tmp")
            partial.write_text(json.dumps([entry, *call_history()][:100]))
            partial.replace(CALLS_FILE)
    except OSError as e:
        print(f"call history not saved: {e}", flush=True)


def tell_phones(event):
    for q in phones:
        q.put_nowait(event)


def ring_event():
    return {"type": "ring", "id": call["id"], "about": call["about"]}


def start_call(message):
    global call
    message["called"] = True
    now = time.time()
    warm_up()
    call = {"id": message["id"], "project": "Test call" if message["pane"] == TEST else message["project"], "direction": "in", "greeting": None, "btw": False, "side": None, "pane": message["pane"], "status": "ringing", "started": now, "seen": now,
            "acked": False, "pushed": False,
            "about": "Claude wants to talk to you" if message["ask"] else "Claude needs a decision" if message["kind"] == "choice" else "Claude is waiting for you"}
    print(f"calling, {len(phones)} phone(s) connected", flush=True)
    tell_phones(ring_event())


to_push = []  # kinds of push notifications that the watcher still has to send


def not_reached(m):
    """A ring that nobody answered. True if it will ring again, else the message is left for later."""
    if m["pane"] == TEST:
        return False
    if RETRY_SECONDS and "retry_at" not in m:
        m.update(retry_at=time.time() + RETRY_SECONDS, called=False)
        return True
    hushed.add(m["pane"])  # what Claude writes next is no reason to ring a third time
    m.update(left=m["text"], called=True)
    if asking(m):
        m["ask"]["status"] = "missed"
    m["answered"] = False  # calling back starts with it
    to_push.append("left")
    return False


def end_call(why):
    global call
    if call:
        print(f"call over: {why}", flush=True)
        tell_phones({"type": "cancel", "id": call["id"], "missed": why == "missed"})
        remember_call(call, why)
        m = messages.get(call["pane"])
        if call["btw"]:
            m = None  # a side question says nothing about the main conversation
        if m and m["bye"]:
            m["answered"] = True
            if m["next"]:  # what Claude wrote while it was saying goodbye
                m = store(m["pane"], *m["next"], quiet=True)
        if m and why == "missed":
            not_reached(m)
        elif m:
            m["called"] = True  # it was heard or turned down, so it is no reason to ring again
            if asking(m):
                m["ask"]["status"], m["answered"] = why, True
        call = None


def asking(m):
    """True while a call-user command is waiting for the answer to this message."""
    return bool(m and m["ask"] and m["ask"]["status"] == "waiting")


def settle(m):
    """Mark a message as dealt with if it was handled at the PC."""
    if m["ask"]:
        # Claude called on purpose, so only the end of its command stops the ringing.
        if asking(m) and time.time() - m["ask"]["polled"] > 8:
            m["ask"]["status"], m["answered"] = "abandoned", True
        return
    if m["answered"] or m["pane"] == TEST or time.time() - m["time"] < 3:
        return
    try:
        _, dialog = inspect_pane(m["pane"])
        if (m["kind"] == "choice" and not dialog) or last_typed(m["pane"]) > m["time"] + 1:
            m["answered"] = True
    except BridgeError:
        m["answered"] = True


def tick():
    """Runs every two seconds. Returns True when the ntfy fallback is needed."""
    now = time.time()
    if call and call["status"] == "ringing":
        m = messages.get(call["pane"])
        if m:
            settle(m)
        if not m or m["answered"] or m["id"] != call["id"]:
            end_call("answered at the PC")
        elif now - call["started"] > RING_SECONDS:
            end_call("missed")
        elif not call["acked"] and not call["pushed"] and now - call["started"] > 6:
            call["pushed"] = True
            return True
    elif call:
        # Long enough to come back after closing the call screen by accident.
        m = messages.get(call["pane"])
        if now - call["seen"] > 180:
            end_call("connection lost")
        elif m and m["bye"] and now - m["time"] > 8 and now - call["seen"] > 8:
            end_call("Claude hung up")  # nobody has the call screen open to hear the goodbye
        elif call["pane"].startswith("ask-") and asking(m) and now - m["ask"]["polled"] > 8:
            end_call("the command was stopped")  # nobody is left to hear the answer
    elif time.time() - speech_used > 600:
        unload_whisper()
    if not call:
        waiting = sorted((m for m in list(messages.values()) if not m["answered"] and not m["called"]), key=lambda m: m["time"])
        for m in waiting:
            settle(m)
            if m["answered"] or now < m.get("retry_at", 0):
                continue
            if asking(m):
                start_call(m)
                break
            if now - m["time"] < 3 or idle_seconds() < AFK_SECONDS:
                continue
            start_call(m)
            break
    return False


async def watch():
    while True:
        try:
            if await asyncio.to_thread(tick) and call:
                spawn(push(messages[call["pane"]]["kind"]))
            while to_push:
                spawn(push(to_push.pop()))
        except Exception as e:
            print(f"watcher: {type(e).__name__}: {e}", flush=True)
        await asyncio.sleep(2)


background = set()


def spawn(coro):
    task = asyncio.create_task(coro)
    background.add(task)
    task.add_done_callback(background.discard)


# ---------- speech ----------

RATE, FRAME = 16000, 512
_models, _model_lock = {}, threading.Lock()


# Supertonic voices. Each one speaks German and English.
VOICES = {
    "F5": "Gentle and soft", "F1": "Calm, a little lower", "F2": "Bright and cheerful", "F3": "Clear, like a presenter", "F4": "Crisp and confident",
    "M5": "Warm and soft", "M4": "Friendly and gentle", "M2": "Deep and calm", "M1": "Lively and upbeat", "M3": "Polished and confident",
}
VOICE_FILE = HOME / "voice.json"
SUPERTONIC = HOME / "models/supertonic-3"
# Used when Supertonic is not installed.
PIPER = {"en": CFG.get("PIPER_VOICE", "en_US-lessac-medium"), "de": CFG.get("PIPER_VOICE_DE", "de_DE-thorsten-medium")}
speech_used = time.time()


def load_voice():
    """The voice in use, and the favourite female and male one, which the button in a call switches between."""
    choice = {"voice": "F5", "F": "F5", "M": "M5"}
    try:
        saved = json.loads(VOICE_FILE.read_text())
        choice.update({k: saved[k] for k in choice if saved.get(k) in VOICES})
    except (OSError, ValueError, AttributeError):
        pass
    return choice


def save_voice(name):
    """A voice name, or "switch" for the favourite of the other gender."""
    choice = load_voice()
    if name == "switch":
        name = choice["M" if choice["voice"][0] == "F" else "F"]
    choice["voice"] = choice[name[0]] = name
    partial = VOICE_FILE.with_suffix(".tmp")
    partial.write_text(json.dumps(choice))
    partial.replace(VOICE_FILE)
    return choice


def load_cuda():
    """The GPU needs cuBLAS 12. Ollama ships it, so use that copy unless the system has one."""
    folders = [CFG["CUDA_LIBS"]] if CFG.get("CUDA_LIBS") else ["", "/usr/local/lib/ollama/cuda_v12", "/usr/lib/ollama/cuda_v12"]
    for folder in folders:
        try:
            for lib in ("libcublasLt.so.12", "libcublas.so.12"):
                ctypes.CDLL(os.path.join(folder, lib), mode=ctypes.RTLD_GLOBAL)
            return
        except OSError:
            continue
    raise OSError("libcublas.so.12 was not found")


def warm_up():
    """Load speech recognition and the voice while the phone is still ringing."""
    global speech_used
    speech_used = time.time()
    for name in ("supertonic", "whisper"):
        threading.Thread(target=model, args=(name,), daemon=True).start()


def unload_whisper():
    """Give the graphics memory back when no call has needed it for a while."""
    with _model_lock:
        if _models.pop("whisper", None):
            print("speech recognition unloaded", flush=True)


def model(name):
    with _model_lock:
        if name not in _models:
            if name == "whisper":
                from faster_whisper import WhisperModel
                path = str(HOME / "models/whisper" / CFG.get("WHISPER_MODEL", "large-v3-turbo"))
                started = time.time()
                try:
                    if CFG.get("WHISPER_DEVICE") == "cpu":
                        raise RuntimeError("set to CPU")
                    load_cuda()
                    _models[name] = WhisperModel(path, device="cuda", compute_type="float16")
                    # Libraries are only looked up on first use, so find out now whether the GPU works.
                    list(_models[name].transcribe(np.zeros(RATE, "float32"), language="en")[0])
                except (RuntimeError, OSError, ValueError) as e:
                    print(f"GPU not used: {e}", flush=True)
                    fallback = HOME / "models/whisper" / CFG.get("WHISPER_CPU_MODEL", "large-v3-turbo")
                    _models[name] = WhisperModel(str(fallback) if fallback.exists() else path, device="cpu", compute_type="int8",
                                                 cpu_threads=int(CFG.get("WHISPER_THREADS", "8")))
                print(f"speech recognition ready on {_models[name].model.device} in {time.time() - started:.1f}s", flush=True)
            elif name == "supertonic":
                try:
                    from supertonic import TTS
                    _models[name] = TTS(model_dir=SUPERTONIC, auto_download=False,
                                        intra_op_num_threads=int(CFG.get("VOICE_THREADS", "6")))
                except Exception as e:
                    print(f"natural voices not available, using Piper: {type(e).__name__}: {e}", flush=True)
                    _models[name] = None
            elif name in PIPER:
                from piper_tts import PiperVoice
                _models[name] = PiperVoice.load(HOME / "models/piper" / (PIPER[name] + ".onnx"))
            elif name == "vad":
                from faster_whisper.vad import get_vad_model
                _models[name] = get_vad_model()
        return _models[name]


GERMAN = set("der die das und ist nicht ich du wir sie es ein eine einen mit auf für von zu den dem im soll kann habe hast "
             "wurde sind oder aber noch jetzt auch wie was bitte ja nein mir dir dich mich hallo danke tschüss fertig".split())
ENGLISH = set("the and is not i you we they it a an with on for of to in should can have has was are or but still now also "
              "how what please yes no me hello thanks bye done that this".split())


def text_language(text):
    words = re.findall(r"[a-zäöüß]+", re.sub(r"```.*?(```|\Z)", " ", text.lower(), flags=re.S))
    german = sum(w in GERMAN for w in words) + sum(any(c in w for c in "äöüß") for w in words)
    english = sum(w in ENGLISH for w in words)
    return voice_language if german == english else "de" if german > english else "en"


def speakable(text, language="en"):
    on_screen = " Codeblock, steht auf dem Bildschirm. " if language == "de" else " Code block, shown on screen. "
    text = re.sub(r"```.*?(```|\Z)", on_screen, text, flags=re.S)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", "ein Link" if language == "de" else "a link", text)
    text = re.sub(r"^\s*\|?[\s:|-]+\|?\s*$", "", text, flags=re.M)
    text = re.sub(r"^\s*(#+|[-*+]|>)\s+", "", text, flags=re.M)
    text = re.sub(r"[*`|]|(?<!\w)_|_(?!\w)", " ", text)
    text = re.sub(r"([^\s.!?:;,])[ \t]*\n+", r"\1.\n", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 2500:
        text = text[:2500].rsplit(" ", 1)[0] + (". Der Rest steht auf dem Bildschirm." if language == "de" else ". The rest is on screen.")
    return text


def in_parts(text, first=120, size=280):
    """Whole sentences together, so that a long answer starts at once. The first part is the shortest."""
    parts = [""]
    for sentence in re.split(r"(?<=[.!?:])\s+", text):
        if parts[-1] and len(parts[-1]) + len(sentence) > (first if len(parts) == 1 else size):
            parts.append("")
        parts[-1] = f"{parts[-1]} {sentence}".strip()
    return parts


tts_lock = threading.Lock()


def louder(sound):
    """Rounds off the peaks that would not fit, so that the rest can be loud."""
    knee, room = 0.6, 0.37
    size = np.abs(sound)
    return np.sign(sound) * np.where(size > knee, knee + room * np.tanh((size - knee) / room), size)


def synthesize(text, language, voice):
    buf = io.BytesIO()
    natural = model("supertonic")
    with wave.open(buf, "wb") as w:
        if natural:
            sound, _ = natural.synthesize(text, natural.get_voice_style(voice), lang=language, speed=float(CFG.get("VOICE_SPEED", "1.0")))
            sound = np.ravel(sound)
            loud = sound[np.abs(sound) > 0.01]
            if len(loud):  # the voices are quiet and differ in volume
                sound = louder(sound * (LOUDNESS / np.sqrt(np.mean(loud ** 2))))
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(natural.sample_rate)
            w.writeframes((sound * 32767).astype("<i2").tobytes())
        else:
            model(language).synthesize_wav(text, w)
    return buf.getvalue()


@functools.lru_cache(maxsize=24)
def _speech(text, language, voice):
    return compress(synthesize(text, language, voice))


def speech(text, language, voice):
    """Ready-made audio and its type. A repeated request, such as a retry on bad Wi-Fi, waits for the first one."""
    with tts_lock:
        return _speech(text, language, voice)


# Words that speech recognition would otherwise mishear. Project names are added from the open sessions.
VOCABULARY = "Claude, Claude Code, Git, commit, push, pull request, branch, merge, bug, API, server, Python, JavaScript, tmux"


def compress(wav):
    """About a tenth of the size, which matters on weak Wi-Fi. Falls back to plain WAV without ffmpeg."""
    try:
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-c:a", "libopus", "-b:a", "40k", "-f", "ogg", "-"],
                           input=wav, capture_output=True, timeout=20)
        if r.returncode == 0 and r.stdout:
            return r.stdout, "audio/ogg"
    except (OSError, subprocess.TimeoutExpired):
        pass
    return wav, "audio/wav"


def transcribe(audio):
    """German or English, whichever fits better. Returns (text, language)."""
    global voice_language, speech_used
    speech_used = time.time()
    whisper = model("whisper")
    odds = dict(whisper.detect_language(audio)[2]) if whisper.model.is_multilingual else {"en": 1}
    # "Ja" or "okay" alone says little, so lean slightly towards the language used before.
    scores = {lang: odds.get(lang, 0) * (1.5 if lang == voice_language else 1) for lang in ("en", "de")}
    language = CFG.get("LANGUAGE") or max(scores, key=scores.get)
    names = {Path(p["path"]).name for p in claude_panes()} | set(filter(None, CFG.get("VOCABULARY", "").split(",")))
    segments, _ = whisper.transcribe(audio, language=language, beam_size=5, condition_on_previous_text=False,
                                     hotwords=", ".join([VOCABULARY, *sorted(names)]))
    text = " ".join(s.text.strip() for s in segments if s.no_speech_prob < 0.8 or s.avg_logprob > -0.8).strip()
    voice_language = language
    print(f"heard {len(audio) / RATE:.1f}s of {language}, took {time.time() - speech_used:.1f}s", flush=True)
    return text, language


class Endpointer:
    """Streaming Silero VAD. feed() returns 'speech' when talking starts and 'end' when it stops."""
    START, STOP, NEED, SILENCE = 0.5, 0.35, 4, int(float(CFG.get("PAUSE_SECONDS", "1.8")) * RATE / FRAME)
    PREROLL, MAX, GIVE_UP = int(0.8 * RATE / FRAME), int(90 * RATE / FRAME), int(20 * RATE / FRAME)

    def __init__(self):
        self.session = model("vad").session
        self.h = np.zeros((1, 1, 128), "float32")
        self.c = np.zeros((1, 1, 128), "float32")
        self.context = np.zeros(64, "float32")
        self.frames, self.voiced, self.quiet, self.talking = [], 0, 0, False

    def feed(self, frame):
        x = np.concatenate([self.context, frame])[None]
        p, self.h, self.c = self.session.run(None, {"input": x, "h": self.h, "c": self.c})
        p, self.context = float(np.ravel(p)[0]), frame[-64:]
        self.frames.append(frame)
        if not self.talking:
            self.voiced = self.voiced + 1 if p >= self.START else 0
            if self.voiced >= self.NEED:
                self.talking = True
                self.frames = self.frames[-(self.PREROLL + self.NEED):]
                return "speech"
            return "nospeech" if len(self.frames) >= self.GIVE_UP else None
        self.quiet = self.quiet + 1 if p < self.STOP else 0
        return "end" if self.quiet >= self.SILENCE or len(self.frames) >= self.MAX else None

    def audio(self):
        return np.concatenate(self.frames) if self.frames else np.zeros(0, "float32")


UNFINISHED = set("und oder aber weil dass also ähm äh wenn ob der die das ein eine einen mit für von zu and or but because so um uh that if the a an with for of to".split())


def complete(text):
    """True if this sounds like the end of a sentence, so that there is no need to wait for more."""
    words = re.findall(r"\w+", text.lower())
    return bool(words) and bool(re.search(r"[^.…][.!?]$", text.strip())) and words[-1] not in UNFINISHED


class Opus:
    """Turns the phone's compressed sound back into 16 kHz PCM."""
    def __init__(self):
        import av
        self.packet = av.Packet
        self.codec = av.CodecContext.create("opus", "r")
        self.codec.sample_rate, self.codec.layout = 48000, "mono"
        self.resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)

    def __call__(self, data):
        return b"".join(out.to_ndarray().tobytes() for frame in self.codec.decode(self.packet(data)) for out in self.resampler.resample(frame))


# ---------- web ----------

@asynccontextmanager
async def lifespan(_):
    def warm():
        for name in ("vad", "supertonic", "whisper"):
            try:
                model(name)
            except Exception as e:
                print(f"could not load {name}: {e}", flush=True)
    threading.Thread(target=warm, daemon=True).start()
    spawn(watch())
    spawn(stay_awake())
    yield
    keep_awake(False)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def refusal(conn):
    """Why a request must be refused, or None. Guards against DNS rebinding, other
    websites driving this server from a browser, and other people on the tailnet."""
    host = conn.headers.get("host", "").rsplit(":", 1)[0]
    if host not in ALLOWED_HOSTS:
        return "unknown host"
    origin = conn.headers.get("origin")
    if origin and re.sub(r"^https?://", "", origin).rsplit(":", 1)[0] != host:
        return "cross-origin request"
    # tailscale serve sets this header itself and drops any copy the client sent.
    user = conn.headers.get("tailscale-user-login")
    if host not in {"127.0.0.1", "localhost"} and (not ALLOWED_USER or user != ALLOWED_USER):
        return "not your Tailscale account"
    return None


@app.middleware("http")
async def guard(request: Request, call_next):
    why = refusal(request)
    if why:
        return JSONResponse({"detail": why}, 403)
    if request.method == "POST" and not request.headers.get("content-type", "").startswith("application/json"):
        return JSONResponse({"detail": "JSON only"}, 415)
    began = time.monotonic()
    response = await call_next(request)
    if request.url.path in ("/call", "/dial", "/tts"):  # the steps of a call, never what was said
        print(f"{request.method} {request.url.path} {response.status_code} {time.monotonic() - began:.1f}s", flush=True)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "default-src 'self'; media-src 'self' blob:; frame-ancestors 'none'"
    return response


@app.exception_handler(BridgeError)
async def bridge_error(_, e):
    return JSONResponse({"detail": str(e)}, 409)


def local_only(request):
    if request.headers.get("tailscale-user-login") or request.headers.get("x-forwarded-for"):
        raise HTTPException(403, "only from this PC")


@app.post("/notify")
async def notify(request: Request):
    local_only(request)
    try:
        event = await request.json()
    except ValueError:
        raise HTTPException(400, "not JSON")
    if not isinstance(event, dict):
        raise HTTPException(400, "expected an object")
    pane = request.headers.get("x-tmux-pane", "")
    if not re.fullmatch(r"%\d+", pane):
        raise HTTPException(400, "not from a tmux pane")
    last = messages.get(pane)
    if asking(last):
        return {"stored": False}  # the question being asked by phone comes first
    if event.get("hook_event_name") == "UserPromptSubmit":
        if last:
            last["answered"] = True
        hushed.discard(pane)
        # Claude cannot tell a spoken reply from a typed one, so say so. The hook prints this.
        if call and call["pane"] == pane and time.time() - call.get("typed", 0) < 20:
            return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": PHONE_NOTE}}
        return {"stored": False}
    result = describe(event, last)
    if not result:
        return {"stored": False}
    # Claude resumes by itself when a subagent finishes, so that is no reason to call.
    # Shell tasks do not count: a dev server can run for hours.
    resumes = any(t.get("type") != "shell" for t in event.get("background_tasks") or [])
    if last and last["bye"] and not last["answered"] and call and call["pane"] == pane:
        last["next"] = (*result, event.get("session_id"), event.get("cwd") or "")
        return {"stored": True}
    quiet = resumes or (pane in hushed and result[0] == "reply")
    left = last.get("left") if last and not last["answered"] and result[0] == "reply" else None
    if left:  # the message left for the user stays in front of what Claude wrote since
        result = (result[0], f"{left}\n\n{result[1]}")
    m = store(pane, *result, event.get("session_id"), event.get("cwd") or "", quiet=quiet)
    if left:
        m["left"] = left
    return {"stored": True}


PHONE_NOTE = (
    "The user spoke this message in a live phone call (speech recognition, so small mistakes are possible). "
    "Your final text is read aloud to them, so keep it short and conversational, without markdown, code or paths, "
    "in the language they spoke. They hear nothing while you work. So if this needs more than a few seconds, finish talking "
    "before you start: right away, use call-user '<what you understood, and whether there is anything else>'. When they have said everything, hang up with: "
    "call-user --bye '<you start now and will call back>'. Only then do the work, and call them with call-user when it is done. "
    "If they say goodbye or clearly want to end the call, hang up with: "
    "call-user --bye '<short goodbye>'. Otherwise the call stays open for their next sentence.")


def caller(body):
    """Who runs call-user: a tmux pane, or "ask-…" for a Claude session outside tmux."""
    if re.fullmatch(r"%\d+", body.pane):
        return body.pane
    return "ask-" + (re.sub(r"[^\w-]", "", body.session)[:64] or "unknown")


class HangUp(BaseModel):
    text: str = ""
    pane: str = ""
    session: str = ""


@app.post("/hangup")
async def hang_up(body: HangUp, request: Request):
    """Claude ends its own call, with or without a last sentence."""
    local_only(request)
    if not call or call["pane"] != caller(body):
        raise BridgeError("This session is not in a call")
    hushed.add(call["pane"])
    if body.text.strip() and call["status"] == "active":
        m = store(call["pane"], "reply", body.text, None, quiet=True)
        m["bye"] = True
    else:
        end_call("Claude hung up")
    return {"ok": True}


class Dial(BaseModel):
    pane: str
    btw: bool = False


GREETING = {"en": "Hi, this is Claude in {}. What can I do for you?", "de": "Hallo, hier ist Claude in {}. Was kann ich für dich tun?"}
GREETING_SIDE = {"en": "Side question about {}. What would you like to know?", "de": "Zwischenfrage zu {}. Was möchtest du wissen?"}
GOODBYE = re.compile(r"(ok(ay)?|gut|danke|thanks|thank you|alles klar)?[ ,.!]*(good ?bye|bye( bye)?|tschüss|tschüs|ciao|auf wiederhören|bis (dann|später)|hang up|leg auf|auflegen)[ ,.!]*", re.I)


@app.get("/sessions")
def sessions():
    return {"sessions": list_sessions(), "call": call_info(call), "version": page_version()}


def page_version():
    """Changes when the pages change, so that an open app knows it should load them again."""
    return hashlib.sha1(repr(sorted((f.name, f.stat().st_mtime_ns) for folder in (STATIC, CUSTOM) if folder.is_dir() for f in folder.iterdir())).encode()).hexdigest()[:12]


def call_info(c):
    return c and {"id": c["id"], "status": c["status"], "pane": c["pane"], "project": c.get("project", ""),
                  "seconds": round(time.time() - c["answered"]) if c.get("answered") else 0,
                  "greeting": c["greeting"], "btw": c["btw"], "side": c["side"]}


@app.get("/calls")
def calls():
    return {"calls": call_history()}


@app.post("/dial")
def dial(body: Dial):
    """The user calls one of the open sessions."""
    global call
    if call:
        raise BridgeError("A call is already going on")
    session = next((s for s in claude_panes() if s["pane"] == body.pane), None)
    if not session:
        raise BridgeError("That Claude session is no longer open")
    warm_up()
    project, now = Path(session["path"]).name or "your PC", time.time()
    m = messages.get(body.pane)
    if m is None:
        m = store(body.pane, "reply", "", None, session["path"], quiet=True)
        m["answered"] = True
    # With something still open, Claude starts with that instead of a greeting.
    greeting = None
    if body.btw or m["answered"]:
        greeting = (GREETING_SIDE if body.btw else GREETING)[voice_language].format(re.sub(r"[-_.]+", " ", project))
    call = {"id": str(time.time_ns()), "project": Path(session["path"]).name, "direction": "out", "answered": now, "pane": body.pane, "status": "active", "started": now, "seen": now, "acked": True,
            "pushed": True, "about": "", "greeting": greeting, "btw": body.btw, "side": None}
    print("the user is calling", flush=True)
    return {"id": call["id"]}


class Ask(BaseModel):
    text: str
    pane: str = ""
    session: str = ""
    cwd: str = ""


@app.post("/ask")
async def ask(body: Ask, request: Request):
    """Claude decided to call. Rings at once, or speaks in the call that is already open."""
    local_only(request)
    if not body.text.strip():
        raise HTTPException(400, "nothing to say")
    pane = caller(body)
    if asking(messages.get(pane)):
        raise BridgeError("This session is already calling the user")
    for old in [p for p, m in messages.items() if p.startswith("ask-") and m["answered"] and not (call and call["pane"] == p)]:
        del messages[old]
    m = store(pane, "reply", body.text, None, body.cwd)
    m["ask"] = {"status": "waiting", "reply": None, "polled": time.time()}
    if not call:
        start_call(m)
    return {"id": m["id"]}


@app.get("/ask")
def ask_status(id: str, request: Request):
    local_only(request)
    m = next((m for m in messages.values() if m["id"] == id and m["ask"]), None)
    if not m:
        return {"status": "gone", "reply": None}
    m["ask"]["polled"] = time.time()
    return {"status": m["ask"]["status"], "reply": m["ask"]["reply"]}


@app.get("/presence")
def presence(request: Request):
    local_only(request)
    idle = idle_seconds()
    return {"idle": None if idle == float("inf") else round(idle), "away": idle >= AFK_SECONDS,
            "phones": len(phones), "in_call": call is not None}


@app.post("/test-call")
async def test_call(request: Request):
    local_only(request)
    return ring_test()


@app.post("/call-me")
async def call_me():
    """The test button in the phone app."""
    return ring_test()


def ring_test():
    if call:
        raise BridgeError("A call is already going on")
    store(TEST, "reply", "Hi, this is Claude with a test call. Say something, and I will repeat it.", "test")
    start_call(messages[TEST])
    return {"phones": len(phones)}


class Diary(BaseModel):
    lines: list[str]


@app.post("/log")
def phone_log(body: Diary):
    """What the phone noted about its calls, sometimes long after, once it reached the PC again."""
    for line in body.lines[:100]:
        print("phone: " + "".join(c for c in line[:200] if c.isprintable()), flush=True)
    return {"ok": True}


@app.get("/phone")
async def phone():
    """A line-by-line JSON stream that the phone app keeps open. This is how it learns to ring."""
    async def events():
        q = asyncio.Queue()
        phones.add(q)
        print(f"phone app connected, {len(phones)} now", flush=True)
        try:
            yield json.dumps({"type": "hello", "call": call and call["id"]}) + "\n"
            if call and call["status"] == "ringing":
                yield json.dumps(ring_event()) + "\n"
            while True:
                try:
                    yield json.dumps(await asyncio.wait_for(q.get(), 45)) + "\n"
                except asyncio.TimeoutError:
                    yield '{"type":"ping"}\n'
        finally:
            phones.discard(q)
            print(f"phone app disconnected, {len(phones)} left", flush=True)
    return StreamingResponse(events(), media_type="application/x-ndjson")


class CallAction(BaseModel):
    id: str
    action: str


@app.post("/call")
async def call_action(body: CallAction):
    if not call or call["id"] != body.id:
        raise BridgeError("The call is over")
    if body.action == "ringing":
        call["acked"] = True
    elif body.action == "accept":
        call.update(status="active", acked=True, seen=time.time(), answered=call.get("answered") or time.time())
        tell_phones({"type": "accepted", "id": body.id})
    elif body.action in ("decline", "hangup"):
        end_call("declined" if body.action == "decline" else "hung up")
    else:
        raise HTTPException(400, "unknown action")
    return {"ok": True}


@app.get("/state")
def get_state(pane: str | None = None, call_id: str | None = None):
    current = call
    if current and current["id"] == call_id:
        current["seen"] = time.time()
        pane = current["pane"]
    m = messages.get(pane) if pane else latest()
    out = {"message": m, "dialog": None, "canType": False, "problem": None,
           "call": call_info(current), "now": None}
    if current and current["id"] == call_id and current["status"] == "active" and not current["btw"] and pane.startswith("%"):
        doing = pane_activity(pane)
        out["now"] = doing and doing["now"]
    if m:
        try:
            out["canType"], out["dialog"] = inspect_pane(m["pane"])
        except BridgeError as e:
            out["problem"] = str(e)
    return out


class Reply(BaseModel):
    pane: str
    text: str
    dialog: str | None = None


class Choice(BaseModel):
    pane: str
    key: str
    dialog: str


def known(pane):
    if pane not in messages:
        raise BridgeError("That Claude session is not known here")
    return messages[pane]


@app.post("/reply")
def reply(body: Reply):
    m = known(body.pane)
    current = call
    if current and current["btw"] and current["pane"] == body.pane:
        if GOODBYE.fullmatch(body.text.strip()):
            end_call("hung up")
            return {"sent": body.text}
        # Long wait: the page shows that Claude is thinking until this returns.
        answer = ask_side(body.pane, body.text[:4000])
        current["side"] = {"id": str(time.time_ns()), "text": answer}
        return {"sent": body.text}
    if asking(m):
        text = body.text.strip()
        if not text:
            raise BridgeError("The reply is empty")
        m["ask"].update(status="answered", reply=text[:8000])
        m["answered"] = True
        return {"sent": text}
    if body.pane.startswith("ask-"):
        raise BridgeError("Claude is no longer waiting for this answer")
    if call and call["pane"] == body.pane:
        call["typed"] = time.time()  # before typing, because the prompt hook fires at once
    sent = send_text(body.pane, body.text[:8000], body.dialog)
    m["answered"] = True
    return {"sent": sent}


@app.post("/choose")
def choose(body: Choice):
    m = known(body.pane)
    send_choice(body.pane, body.key, body.dialog)
    m["answered"] = True
    return {"sent": body.key}


@app.get("/tts")
def tts(text: str | None = None, id: str | None = None, voice: str | None = None, part: int = 0):
    """One part of the speech. After the last part comes a 404."""
    if text is None:
        m = next((m for m in messages.values() if m["id"] == id), None) or (None if part else latest())
        text = m["text"] if m else ""
    language = text_language(text)
    text = speakable(text, language)
    parts = in_parts(text)
    if not text or not 0 <= part < len(parts):
        raise HTTPException(404, "nothing to say")
    voice = voice if voice in VOICES else load_voice()["voice"]
    audio, kind = speech(parts[part], language, voice)
    if part + 1 < len(parts):  # have the next one ready in time
        threading.Thread(target=speech, args=(parts[part + 1], language, voice), daemon=True).start()
    return Response(audio, media_type=kind, headers={"Cache-Control": "no-store"})


class Voice(BaseModel):
    voice: str


SAMPLE = {"en": "Hi, I'm Claude. This is how I sound on the phone.", "de": "Hallo, ich bin Claude. So klinge ich am Telefon."}


@app.get("/voice")
def get_voice():
    return {"voice": load_voice()["voice"], "sample": SAMPLE[voice_language],
            "voices": [{"id": v, "about": about} for v, about in VOICES.items()]}


@app.post("/voice")
def set_voice(body: Voice):
    if body.voice != "switch" and body.voice not in VOICES:
        raise HTTPException(400, "unknown voice")
    return {"voice": save_voice(body.voice)["voice"]}


EARLY, SHORT_PAUSE = int(0.5 * RATE / FRAME), int(float(CFG.get("SHORT_PAUSE_SECONDS", "0.9")) * RATE / FRAME)


def whisper_on_gpu():
    """Understanding speech ahead of time is only worth it where that is quick."""
    whisper = _models.get("whisper")
    return bool(whisper) and whisper.model.device == "cuda"


@app.websocket("/audio")
async def audio(ws: WebSocket):
    """In: 16 kHz mono int16 PCM, or Opus packets after the text 'opus'; 'check' for a possible interruption; 'stop'. Out: JSON events, then the transcript."""
    if refusal(ws) or not ws.headers.get("origin"):
        await ws.close(1008)
        return
    await ws.accept()
    try:
        if call:
            call["seen"] = time.time()
        ep, buf, event, count, decode, early = await asyncio.to_thread(Endpointer), b"", None, 0, bytes, None
        guess = whisper_on_gpu()
        while event not in ("end", "nospeech"):
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                if buf or count:
                    print("sound connection dropped while someone was talking", flush=True)
                return
            if msg.get("text") == "stop":
                event = "end" if ep.talking else "nospeech"
                break
            if msg.get("text") == "check":  # is this the user interrupting, or just noise? Be sure.
                ep.START, ep.NEED = 0.7, int(0.35 * RATE / FRAME)
            if msg.get("text") == "opus":
                decode = Opus()
            if msg.get("bytes"):
                buf += decode(msg["bytes"])
            while len(buf) >= FRAME * 2 and event not in ("end", "nospeech"):
                frame = np.frombuffer(buf[:FRAME * 2], "<i2").astype("float32") / 32768
                buf = buf[FRAME * 2:]
                event = ep.feed(frame)
                count += 1
                # Understand it during the pause already. If the sentence is complete, the pause can be short.
                if ep.quiet == 0:
                    early = None
                elif guess and ep.talking and not early and ep.quiet >= EARLY:
                    early = asyncio.create_task(asyncio.to_thread(transcribe, ep.audio()))
                if early and early.done() and event != "end" and ep.quiet >= SHORT_PAUSE and not early.exception() and complete(early.result()[0]):
                    event = "end"
                    await ws.send_json({"type": event})
                if count % 32 == 0:  # about every second, so that the phone notices a dead connection
                    await ws.send_json({"type": "ack"})
                if event:
                    await ws.send_json({"type": event})
                if call:
                    call["seen"] = time.time()  # someone is talking, so the call is alive
        text, language = "", None
        if event == "end":
            text, language = await (early or asyncio.to_thread(transcribe, ep.audio()))
        await ws.send_json({"type": "transcript", "text": text, "language": language})
        await ws.close()
    except (WebSocketDisconnect, RuntimeError):
        pass


@app.get("/call")
def call_page():
    return FileResponse(STATIC / "call.html")


@app.get("/voicebridge.apk")
def apk():
    path = HOME / "voicebridge.apk"
    if not path.exists():
        raise HTTPException(404, "the app has not been built")
    return FileResponse(path, media_type="application/vnd.android.package-archive", filename="voicebridge.apk")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


pages = StaticFiles(directory=STATIC)
pages.all_directories = [CUSTOM, STATIC]
app.mount("/", pages)

if __name__ == "__main__":
    import uvicorn
    # No access log: /tts URLs can contain what Claude said.
    uvicorn.run(app, host="127.0.0.1", port=int(CFG.get("PORT", "8765")), access_log=False,
                proxy_headers=False, ws_max_size=1 << 20,
                timeout_graceful_shutdown=2)  # phones hold a connection open for ever
