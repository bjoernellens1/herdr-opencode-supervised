"""CPU checks for the disposable Mac GPU interruption fixture's ownership gate."""

import importlib.util
import os
from pathlib import Path
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("mac_omlx_child_recovery", ROOT / "docs/bench/mac-omlx-child-recovery.py")
MAC = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MAC
SPEC.loader.exec_module(MAC)


class MacChildRecoveryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.owned = MAC.Process(411, 1, os.getuid(), "Mon Dec 14 01:00:00 2026", "owned launchd controller")
        self.child = MAC.Process(412, 411, os.getuid(), "Mon Dec 14 01:00:01 2026", "owned oMLX child")
        self.original = (self.owned, self.child, self.root / "run-exact")
        self.pins = (b"profile", b"private agent")
        self.status = {"pid": self.child.pid}
        self.fixture = object.__new__(MAC.Fixture)
        self.fixture.adapter = {"LAUNCHCTL": "/bin/launchctl", "memory_pressure": lambda: 1,
                                "live_runtime_processes": lambda *_: [412, 414]}
        self.fixture.agent = SimpleNamespace(target="gui/41/local.hos.mac-gpu.test", plist=self.root / "agent.plist")

    def test_only_exact_fresh_child_is_signaled(self):
        with patch.object(self.fixture, "loaded", return_value=True), \
                patch.object(self.fixture, "runtime", return_value=self.original), \
                patch.object(MAC, "process", side_effect=[self.owned, self.child]) as observe, \
                patch.object(MAC.os, "kill") as send:
            self.fixture.crash_only_child(self.original, self.pins, self.status)
        self.assertEqual([call.args for call in observe.call_args_list], [(411,), (412,)])
        send.assert_called_once_with(412, signal.SIGKILL)

    def test_reused_pid_or_detached_foreign_child_is_never_signaled(self):
        for changed in (
            MAC.Process(412, 411, os.getuid(), "Mon Dec 14 02:00:01 2026", self.child.command),
            MAC.Process(412, 513, os.getuid(), self.child.born, self.child.command),
        ):
            with self.subTest(changed=changed), patch.object(self.fixture, "loaded", return_value=True), \
                    patch.object(self.fixture, "runtime", return_value=self.original), \
                    patch.object(MAC, "process", side_effect=[self.owned, changed]), \
                    patch.object(MAC.os, "kill") as send:
                with self.assertRaisesRegex(ValueError, "final PID state"):
                    self.fixture.crash_only_child(self.original, self.pins, self.status)
                send.assert_not_called()

    def test_pid_timestamp_and_complete_argv_are_kept(self):
        observed = " 412 411 501 Mon Dec  1 04:56:07 2026 /path with spaces/omlx -B -c script -x 42\n"
        with patch.object(MAC, "run_command", return_value=SimpleNamespace(stdout=observed)):
            self.assertEqual(MAC.process(412), MAC.Process(412, 411, 501,
                             "Mon Dec 1 04:56:07 2026", "/path with spaces/omlx -B -c script -x 42"))

    def test_launchd_run_count_must_belong_to_the_exact_plist(self):
        for stdout in ("\tpath = /tmp/different.plist\n\truns = 1\n",
                       f"\tpath = {self.fixture.agent.plist}\n\truns = 1\n\truns = 2\n"):
            with patch.object(MAC, "run_command", return_value=SimpleNamespace(stdout=stdout)):
                with self.assertRaisesRegex(ValueError, "exact private job"):
                    self.fixture.run_count()
        with patch.object(MAC, "run_command", return_value=SimpleNamespace(
                stdout=f"\tpath = {self.fixture.agent.plist}\n\truns = 1\n")):
            self.assertEqual(self.fixture.run_count(), 1)


if __name__ == "__main__":
    unittest.main()
