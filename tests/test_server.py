"""Run: ~/voicebridge/.venv/bin/python -m unittest discover tests"""
import asyncio
import json
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

RULE = "─" * 40
scratch = tempfile.TemporaryDirectory()
server.CALLS_FILE = Path(scratch.name) / "calls.json"  # never the real call history


def parse(text):
    return server.parse_screen(text.strip("\n").splitlines())


class Screens(unittest.TestCase):
    def test_input_box(self):
        self.assertEqual(parse(f"● Done\n{RULE}\n❯ \n{RULE}\n  ? for shortcuts"), (True, None))

    def test_earlier_numbered_message_is_not_a_dialog(self):
        self.assertEqual(parse(f"❯ 1. do this\n  2. then that\n{RULE}\n❯ \n{RULE}\n  hint"), (True, None))

    def test_permission_prompt_takes_buttons_only(self):
        can, d = parse(f"❯ go\n{RULE}\n Bash command\n touch x\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n esc to cancel")
        self.assertFalse(can)
        self.assertEqual([o["key"] for o in d["options"]], ["1", "2"])
        self.assertIsNone(d["freeText"])

    def test_unnumbered_prompt_is_not_typed_into(self):
        can, d = parse(f"{RULE}\n Trust this folder?\n ❯ No, exit\n   Yes\n enter to confirm · esc to cancel")
        self.assertFalse(can)
        self.assertEqual(d["options"], [])

    def test_question_with_free_text(self):
        _, d = parse(f"{RULE}\n  Tabs?\n  ❯ 1. Yes\n    2. Type something else\n  enter to select · esc to cancel")
        self.assertEqual(d["freeText"], "2")

    def test_multi_select(self):
        _, d = parse(f"{RULE}\n  Which?\n  ❯ 1. [ ] A\n    2. [ ] Type something else\n       Next\n  ←/→ to switch · esc to cancel")
        self.assertIsNone(d["freeText"])
        self.assertEqual(d["options"][-1]["key"], "Right")

    def test_unknown_screen(self):
        self.assertEqual(parse("❯ hello"), (False, None))

    def panel(self, hint, answer=True, cursor=(74, 11)):
        left = "lighthouse text".ljust(70) + "│"
        body = [" ask    ✕", "", " ❯ what is seven times", "   six?", "", " ● It is", "   42.", "", "   Yes."]
        if not answer:
            body = body[:5] + [" ✶ Answering…"]
        rows = [left + b for b in body] + [left] * (10 - len(body)) + [left + "─" * 30, left + " ❯ Ask a side question", left + "─" * 30, left + "   " + hint]
        return server.parse_side(rows + [RULE * 3, "❯ ", RULE * 3], cursor)

    def test_side_panel(self):
        s = self.panel("esc to go back · ctrl+x x to close")
        self.assertEqual((s["question"], s["answer"], s["done"], s["focused"]), ("what is seven times six?", "It is 42.\n\nYes.", True, True))
        self.assertFalse(self.panel("esc to stop · ctrl+x x to close")["done"])
        self.assertFalse(self.panel("esc to stop", answer=False)["done"])
        self.assertFalse(self.panel("ctrl+x tab to type here", cursor=(2, 15))["focused"])

    def test_side_box_in_a_narrow_terminal(self):
        rows = ["text", "╭───────✕─╮", "│ ❯ Say three words.   │", "│ ● One two three.  │", "│ ───────────── │", "│ ❯ Ask a side question │",
                "│   esc to go back │", "╰──────╯", RULE, "❯ ", RULE]
        s = server.parse_side(rows, (4, 5))
        self.assertEqual((s["answer"], s["done"], s["focused"]), ("One two three.", True, True))

    def overlay(self, *rows, hint="  tab to browse · c to copy · f to fork · esc to close"):
        return server.parse_side(["Claude Code", "", "▔" * 80, "  /btw An earlier question", "  /btw What are you doing? (Spoken quest…", "", *rows, "", hint])

    def test_overlay_in_a_small_terminal(self):
        s = self.overlay("    I am not doing", "    anything.", "", "    You?")
        self.assertEqual((s["question"], s["answer"], s["done"], s["more"]), ("What are you doing? (Spoken quest", "I am not doing anything.\n\nYou?", True, False))
        self.assertTrue(self.overlay("    one, two,      ↓", hint="  ↑/↓ to scroll · c to copy · esc to")["more"])
        self.assertFalse(self.overlay("    ✻ Answering…", hint="  esc to close")["done"])

    def test_no_side_panel(self):
        self.assertIsNone(server.parse_side(["a", RULE, "❯ ", RULE]))


class Events(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(server.describe({"hook_event_name": "Stop", "last_assistant_message": "Hi"}), ("reply", "Hi"))
        kind, text = server.describe({"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": "ls"}})
        self.assertEqual(kind, "choice")
        self.assertIn("ls", text)

    def test_followup_notification_does_not_replace_the_real_text(self):
        last = {"kind": "reply", "session": "s", "answered": False}
        event = {"hook_event_name": "Notification", "notification_type": "idle_prompt", "message": "waiting", "session_id": "s"}
        self.assertIsNone(server.describe(event, last))
        self.assertEqual(server.describe(event, {**last, "answered": True}), ("reply", "waiting"))


class Speech(unittest.TestCase):
    def test_language_of_claudes_text(self):
        server.voice_language = "en"
        self.assertEqual(server.text_language("Ich bin fertig. Soll ich die Tests starten?"), "de")
        self.assertEqual(server.text_language("I am done. Should I run the tests?"), "en")
        self.assertEqual(server.text_language("OK"), "en")


class Pauses(unittest.TestCase):
    def test_complete_sentences(self):
        for text in ("Run the tests.", "Soll ich das machen?", "Ja."):
            self.assertTrue(server.complete(text), text)
        for text in ("Run the tests and.", "Ich glaube, dass", "Well...", "Also…", "", "."):
            self.assertFalse(server.complete(text), text)


class Voices(unittest.TestCase):
    def test_switch_goes_between_the_favourites(self):
        saved = server.VOICE_FILE
        with tempfile.TemporaryDirectory() as folder:
            server.VOICE_FILE = Path(folder) / "voice.json"
            try:
                self.assertEqual(server.load_voice()["voice"], "F5")
                server.save_voice("M2")
                self.assertEqual(server.save_voice("switch")["voice"], "F5")
                self.assertEqual(server.save_voice("switch")["voice"], "M2")
                server.VOICE_FILE.write_text('{"voice": "../../x"}')
                self.assertEqual(server.load_voice()["voice"], "F5")
            finally:
                server.VOICE_FILE = saved


class Activity(unittest.TestCase):
    def test_steps_since_the_last_request(self):
        def line(kind, *blocks, **more):
            return json.dumps({"type": kind, "message": {"content": list(blocks)}, **more}).encode()
        tool = lambda name, **given: {"type": "tool_use", "name": name, "input": given}
        log = [line("user", {"type": "text", "text": "Old request"}), line("assistant", tool("Bash", command="ls", description="List files")),
               json.dumps({"type": "user", "message": {"content": "Fix the login"}}).encode(),
               line("assistant", {"type": "text", "text": "I'll **look** first."}, tool("Read", file_path="/a/login.py")),
               line("user", {"type": "tool_result", "content": "secret file"}), line("user", {"type": "text", "text": "note"}, isMeta=True),
               line("assistant", tool("Bash", command="x"), isSidechain=True), b'{"type": "assistant", "broken',
               line("assistant", {**tool("Bash", command="pytest", description="Run the tests"), "id": "t2"})]
        got = server.read_steps(log)
        self.assertEqual((got["asked"], got["said"], got["steps"], got["running"]),
                         ("Fix the login", "I'll look first.", ["Reading login.py", "Run the tests"], "Run the tests"))
        self.assertEqual(server.read_steps(log + [line("user", {"type": "tool_result", "tool_use_id": "t2", "content": "ok"})])["running"], "")

    def test_running_step_is_counted_once(self):
        started = json.dumps({"type": "call-started", "toolUseId": "t1", "name": "Bash", "input": {"description": "Run the tests"}}).encode()
        line_of_text = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Now the tests."}]}}).encode()
        same = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"description": "Run the tests"}}]}}).encode()
        got = server.read_steps([started, line_of_text, same])
        self.assertEqual((got["steps"], got["running"]), (["Run the tests"], "Run the tests"))

    def test_unknown_process(self):
        self.assertIsNone(server.activity(0))


class Parts(unittest.TestCase):
    def test_nothing_is_lost(self):
        text = "Yes. " + " ".join(f"This is sentence number {i}, and it is not very long." for i in range(30))
        parts = server.in_parts(text)
        self.assertEqual(" ".join(parts), text)
        self.assertLessEqual(len(parts[0]), 120)
        self.assertLessEqual(max(map(len, parts)), 280)
        self.assertEqual(server.in_parts("Okay"), ["Okay"])


class Calls(unittest.TestCase):
    """Decides when the phone rings, with tmux and idle time replaced."""
    local = SimpleNamespace(headers={})

    def setUp(self):
        self.idle, self.typed, self.dialog = 999, 0, None
        self.saved = {n: getattr(server, n) for n in ("idle_seconds", "last_typed", "inspect_pane", "warm_up")}
        server.idle_seconds = lambda: self.idle
        server.last_typed = lambda pane=None: self.typed
        server.inspect_pane = lambda pane: (not self.dialog, self.dialog)
        server.warm_up = lambda: None
        server.messages.clear()
        server.hushed.clear()
        server.call = None

    def tearDown(self):
        for name, f in self.saved.items():
            setattr(server, name, f)

    def say(self, pane="%1", kind="reply", age=10, **kw):
        server.store(pane, kind, "hi", "s", **kw)
        server.messages[pane]["time"] -= age
        return server.messages[pane]

    def test_calls_once_when_away(self):
        self.say()
        server.tick()
        self.assertEqual(server.call["status"], "ringing")
        server.end_call("declined")
        server.tick()
        self.assertIsNone(server.call)

    def test_no_call_at_the_pc_then_call_after_leaving(self):
        self.idle = 5
        self.say()
        server.tick()
        self.assertIsNone(server.call)
        self.idle = 500
        server.tick()
        self.assertIsNotNone(server.call)

    def test_no_call_if_typed_since(self):
        m = self.say()
        self.typed = m["time"] + 5
        server.tick()
        self.assertIsNone(server.call)

    def test_no_call_while_subagents_run(self):
        self.say(quiet=True)
        server.tick()
        self.assertIsNone(server.call)

    def test_ringing_stops_when_answered_at_the_pc(self):
        self.dialog = {"id": "x"}
        self.say(kind="choice")
        server.tick()
        self.assertIsNotNone(server.call)
        self.dialog = None
        server.tick()
        self.assertIsNone(server.call)

    def test_missed_and_fallback(self):
        self.say()
        server.tick()
        server.call["started"] -= 7
        self.assertTrue(server.tick())
        self.assertFalse(server.tick())
        server.call["started"] -= 60
        server.tick()
        self.assertIsNone(server.call)

    def ask(self, pane="%1"):
        m = server.store(pane, "reply", "question", None)
        m["ask"] = {"status": "waiting", "reply": None, "polled": server.time.time()}
        return m

    def test_claude_can_call_while_user_is_at_the_pc(self):
        self.idle = 0
        m = self.ask()
        server.tick()
        self.assertEqual(server.call["id"], m["id"])
        self.typed = server.time.time() + 5  # typing does not cancel a deliberate call
        server.tick()
        self.assertIsNotNone(server.call)
        server.end_call("declined")
        self.assertEqual(m["ask"]["status"], "declined")
        server.tick()
        self.assertIsNone(server.call)

    def test_ringing_stops_when_the_command_is_gone(self):
        m = self.ask()
        server.tick()
        m["ask"]["polled"] -= 20
        server.tick()
        self.assertIsNone(server.call)

    def test_accepted_call_ends_when_the_command_is_gone(self):
        m = self.ask("ask-1")
        server.tick()
        server.call["status"] = "active"
        server.tick()
        self.assertIsNotNone(server.call)
        m["ask"]["polled"] -= 20
        server.tick()
        self.assertIsNone(server.call)

    def test_answer_goes_to_the_command_not_the_terminal(self):
        m = self.ask()
        server.reply(server.Reply(pane="%1", text="go ahead"))
        self.assertEqual((m["ask"]["status"], m["ask"]["reply"]), ("answered", "go ahead"))

    def test_second_message_continues_the_call_outside_tmux(self):
        def say(text, session="s-1"):
            return asyncio.run(server.ask(server.Ask(text=text, session=session), self.local))["id"]
        say("first")
        server.call["status"] = "active"
        number, pane = server.call["id"], server.call["pane"]
        server.reply(server.Reply(pane=pane, text="yes"))
        second = say("second")
        other = say("from another session", "s-2")
        state = server.get_state(call_id=number)
        self.assertEqual((state["call"]["id"], state["message"]["id"]), (number, second))
        with self.assertRaises(server.BridgeError):  # only the session that is talking can hang up
            asyncio.run(server.hang_up(server.HangUp(session="s-2"), self.local))
        server.end_call("hung up")
        server.tick()
        self.assertEqual(server.call["id"], other)

    def test_no_second_ring_for_what_was_heard_in_a_call(self):
        self.say()
        server.tick()
        server.call["status"] = "active"
        self.say()  # Claude finishes during the call, then the user hangs up
        server.end_call("hung up")
        server.tick()
        self.assertIsNone(server.call)

    def test_what_claude_writes_during_its_goodbye_does_not_ring(self):
        self.say()
        server.tick()
        server.call["status"] = "active"
        m = self.say()
        m["bye"], m["next"] = True, ("reply", "Done.", "s", "")
        server.end_call("hung up")
        self.assertEqual(server.messages["%1"]["text"], "Done.")
        server.messages["%1"]["time"] -= 10
        server.tick()
        self.assertIsNone(server.call)

    def test_recent_calls(self):
        server.CALLS_FILE.unlink(missing_ok=True)
        for why, accept in (("missed", False), ("declined", False), ("answered at the PC", False), ("hung up", True)):
            self.say(cwd="/home/me/my-project")
            server.tick()
            if accept:
                asyncio.run(server.call_action(server.CallAction(id=server.call["id"], action="accept")))
            server.end_call(why)
        history = server.call_history()
        self.assertEqual([c["result"] for c in history], ["answered", "cancelled", "declined", "missed"])
        self.assertEqual({(c["project"], c["direction"]) for c in history}, {("my-project", "in")})

    def test_second_session_waits_for_the_first_call(self):
        self.say("%1", age=20)
        self.say("%2")
        server.tick()
        self.assertEqual(server.call["pane"], "%1")
        server.end_call("hung up")
        server.tick()
        self.assertEqual(server.call["pane"], "%2")


class Awake(unittest.TestCase):
    def test_holds_the_screen_and_puts_the_old_settings_back(self):
        state = {"s": ["600", "600"], "dpms": True}
        calls = []

        def xset(*a):
            calls.append(a)
            if a == ("q",):
                return (f"  timeout:  {state['s'][0]}    cycle:  {state['s'][1]}\n"
                        "  Standby: 600    Suspend: 700    Off: 800\n"
                        f"  DPMS is {'Enabled' if state['dpms'] else 'Disabled'}\n")
            if a == ("s", "off"):
                state["s"] = ["0", "600"]
            elif a[0] == "s":
                state["s"] = list(a[1:])
            elif a[0] in ("+dpms", "-dpms"):
                state["dpms"] = a[0] == "+dpms"
            return ""

        with mock.patch.object(server, "xset", xset), \
                mock.patch.object(server, "AWAKE_FILE", Path(scratch.name) / "awake.json"):
            server.hold_screen()
            self.assertEqual(state, {"s": ["0", "600"], "dpms": False})
            server.hold_screen()  # a second time must not remember the held state as the old one
            server.release_screen()
            self.assertEqual(state, {"s": ["600", "600"], "dpms": True})
            self.assertIn(("dpms", "600", "700", "800"), calls)
            self.assertFalse(server.AWAKE_FILE.exists())


class Diary(unittest.TestCase):
    def test_phone_lines_cannot_forge_log_lines(self):
        with mock.patch("builtins.print") as out:
            server.phone_log(server.Diary(lines=["a\nfake line", "x" * 500] + ["y"] * 200))
        printed = [c.args[0] for c in out.call_args_list]
        self.assertEqual(printed[0], "phone: afake line")
        self.assertEqual(len(printed), 100)
        self.assertEqual(len(printed[1]), len("phone: ") + 200)


class NotReached(unittest.TestCase):
    def setUp(self):
        server.messages.clear()
        server.hushed.clear()
        server.to_push.clear()
        self.patches = [mock.patch.object(server, "warm_up"), mock.patch.object(server, "RETRY_SECONDS", 180)]
        for p in self.patches:
            p.start()
        self.m = server.store("%9", "reply", "Should I go on?", None)
        self.m["ask"] = {"status": "waiting", "reply": None, "polled": server.time.time()}

    def tearDown(self):
        for p in self.patches:
            p.stop()
        server.call = None

    def ring(self, why):
        server.start_call(self.m)
        server.end_call(why)

    def test_rings_twice_then_leaves_the_message(self):
        self.ring("missed")
        self.assertEqual(self.m["ask"]["status"], "waiting")
        self.assertFalse(self.m["called"])
        server.tick()  # too early for the second ring
        self.assertIsNone(server.call)
        self.m["retry_at"] = 0
        server.tick()
        self.assertEqual(server.call["pane"], "%9")
        server.end_call("missed")
        self.assertEqual((self.m["ask"]["status"], self.m["answered"], self.m["called"]), ("missed", False, True))
        self.assertIn("%9", server.hushed)
        self.assertEqual(server.to_push, ["left"])

    def test_a_declined_call_does_not_ring_again(self):
        self.ring("declined")
        self.assertEqual((self.m["ask"]["status"], self.m["answered"]), ("declined", True))
        self.assertNotIn("retry_at", self.m)


class Loudness(unittest.TestCase):
    def test_peaks_stay_in_range(self):
        out = server.louder(server.np.array([-3.0, -0.5, 0.0, 0.5, 3.0]))
        self.assertLess(abs(out).max(), 0.98)
        self.assertEqual(list(out[1:4]), [-0.5, 0.0, 0.5])


if __name__ == "__main__":
    unittest.main()
