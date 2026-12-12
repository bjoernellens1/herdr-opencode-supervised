"""CPU controls for managed ACP execution ownership and process retirement."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_local_handover_access import load


class FakeNative:
    def __init__(self):
        self.sent = []
        self.reply = threading.Event()
        self.saw_prompt = threading.Event()
        self.retiring = threading.Event()
        self.drain = threading.Event()
        self.reason = "end_turn"
        self.error = False
        self.clean = True

    def send(self, method, params, *, request=None):
        self.sent.append((method, params, request))
        if method == "session/prompt":
            self.saw_prompt.set()

    def wait(self, request, timeout, *, handle_update):
        if not self.reply.wait(4) or self.error:
            raise RuntimeError("no matching terminal reply")
        return {"stopReason": self.reason}

    def retire(self):
        self.retiring.set()
        return self.drain.wait(4) and self.clean


class ManagedACP(unittest.TestCase):
    def setUp(self):
        module = load("hos-managed-acp")
        args = SimpleNamespace(worker="a" * 32 + ":t42", session="ses_fixture", worktree=Path.cwd(), timeout=5)
        self.broker = module.Broker(args)
        self.child = FakeNative()
        self.broker.native = self.child
        self.a = dict(self.broker.scope(), execution="1" * 32)
        self.b = dict(self.broker.scope(), execution="2" * 32)
        self.events = []
        verify = patch.object(self.broker, "verify_checkout")
        out = patch.object(self.broker, "output_line", side_effect=self.events.append)
        verify.start()
        out.start()
        self.addCleanup(out.stop)
        self.addCleanup(verify.stop)
        self.addCleanup(self.finish)

    def finish(self):
        self.child.reply.set()
        self.child.drain.set()
        if self.broker.thread is not None:
            self.broker.thread.join(timeout=5)
            self.assertFalse(self.broker.thread.is_alive())

    def start_a(self):
        self.broker.prompt(dict(self.a, text="fixture"))
        self.assertTrue(self.child.saw_prompt.wait(3))

    def test_exact_native_stop_once_and_no_next_prompt_before_retirement(self):
        self.start_a()
        with self.assertRaises(ValueError):
            self.broker.stop(self.b)
        self.assertFalse(self.broker.stop(self.a)["replay"])
        self.assertTrue(self.broker.stop(self.a)["replay"])
        self.assertEqual(self.child.sent[1:], [("$/cancel_request", {"requestId": self.child.sent[0][2]}, None)])
        self.child.reason = "cancelled"
        self.child.reply.set()
        self.assertTrue(self.child.retiring.wait(3))
        with self.assertRaises(ValueError):
            self.broker.prompt(dict(self.b, text="must wait"))
        self.finish()
        self.assertEqual((self.events[0]["stopReason"], self.events[0]["native_reply"], self.events[0]["retired"]),
                         ("cancelled", True, True))
        self.assertTrue(self.broker.stop(self.a)["replay"])
        self.assertEqual(len(self.child.sent), 2)

    def test_missing_native_reply_and_unconfirmed_retirement_seal_admission(self):
        self.start_a()
        self.child.error = True
        self.child.clean = False
        self.finish()
        self.assertEqual((self.events[0]["state"], self.events[0]["native_reply"], self.events[0]["retired"]),
                         ("uncertain", False, False))
        self.assertTrue(self.broker.stop(self.a)["replay"])
        with self.assertRaises(ValueError):
            self.broker.prompt(dict(self.b, text="must stay fenced"))
        self.assertEqual(len(self.child.sent), 1)

    def test_wrong_scope_and_slash_command_do_not_dispatch(self):
        for field in ("worker", "session", "invocation"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.broker.prompt(dict(self.a, **{field: "foreign", "text": "fixture"}))
        with self.assertRaises(ValueError):
            self.broker.prompt(dict(self.a, text=" /compact"))
        self.assertEqual(self.child.sent, [])


class ManagedACPGroupCleanup(unittest.TestCase):
    def test_retire_cleans_remaining_owned_group_after_leader_exit(self):
        module = load("hos-managed-acp")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            executable = root / "fake-acp"
            pid_path = root / "descendant.pid"
            executable.write_text(
                f"#!{sys.executable}\n"
                "import pathlib, subprocess, sys\n"
                "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
                "                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                f"pathlib.Path({str(pid_path)!r}).write_text(str(child.pid))\n"
            )
            executable.chmod(0o700)
            unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
            native = module.NativeACP(executable, root)
            try:
                options = os.WEXITED | os.WNOHANG | os.WNOWAIT
                deadline = time.monotonic() + 4
                while os.waitid(os.P_PID, native.child.pid, options) is None:
                    self.assertLess(time.monotonic(), deadline, "test group leader did not exit")
                    time.sleep(.02)
                descendant = int(pid_path.read_text())
                self.assertIsNone(native.child.returncode)
                self.assertEqual(os.getpgid(descendant), native.child.pid)
                self.assertNotEqual(os.getpgid(unrelated.pid), native.child.pid)
                self.assertTrue(native.group_has_live_members())
                self.assertFalse(native.retire(), "forced cleanup must remain uncertain")
                self.assertEqual(native.child.returncode, 0)
                self.assertFalse(native.group_has_live_members())
                self.assertIsNone(unrelated.poll())
                with patch.object(module.os, "killpg") as kill_group:
                    self.assertFalse(native.force_stop())
                    kill_group.assert_not_called()
            finally:
                native.force_stop()
                unrelated.terminate()
                unrelated.wait(timeout=5)
