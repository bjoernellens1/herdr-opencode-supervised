"""CPU checks for the disposable Mac GPU interruption fixture's ownership gate."""

import importlib.util
import os
from pathlib import Path
import plistlib
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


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
        self.owned = MAC.Process(411, 1, os.getuid(), "Mon Dec 14 01:00:00 2026",
                                 "owned launchd controller", "/exact/supervisor")
        self.child = MAC.Process(412, 411, os.getuid(), "Mon Dec 14 01:00:01 2026",
                                 "omlx-server", "/exact/child")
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
            MAC.Process(412, 411, os.getuid(), "Mon Dec 14 02:00:01 2026", self.child.command, self.child.executable),
            MAC.Process(412, 513, os.getuid(), self.child.born, self.child.command, self.child.executable),
            MAC.Process(412, 411, os.getuid(), self.child.born, self.child.command, "/foreign/same-title"),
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
        with patch.object(MAC, "run_command", return_value=SimpleNamespace(stdout=observed)), \
                patch.object(MAC, "executable_path", return_value="/bound/image"):
            self.assertEqual(MAC.process(412), MAC.Process(412, 411, 501,
                             "Mon Dec 1 04:56:07 2026", "/path with spaces/omlx -B -c script -x 42", "/bound/image"))

    def test_framework_argv0_change_retains_exact_remaining_arguments_and_live_image(self):
        version = self.root / "Python.framework/Versions/3.13"
        wrapper = version / "bin/python3.13"
        companion = version / "Resources/Python.app/Contents/MacOS/Python"
        for path in (wrapper, companion):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        tail = ["-I", "-B", "/owner/hos-mac-gpu", "--state", "/owner/state", "_serve"]

        def claim(argv0, actual, suffix):
            return MAC.Process(411, 1, os.getuid(), self.owned.born, " ".join((str(argv0), *suffix)), str(actual))

        self.assertTrue(MAC.supervisor_matches(claim(wrapper, wrapper, tail), [str(wrapper), *tail]))
        self.assertTrue(MAC.supervisor_matches(claim(companion, companion, tail), [str(wrapper), *tail]))
        self.assertFalse(MAC.supervisor_matches(claim(companion, wrapper, tail), [str(wrapper), *tail]))
        self.assertFalse(MAC.supervisor_matches(claim(companion, companion, tail[:-1]), [str(wrapper), *tail]))

    def test_private_mount_must_be_read_only_and_backed_by_the_prepared_image(self):
        image, other, mount = (self.root / name for name in ("prepared.dmg", "other.dmg", "mount"))
        for path in (image, other):
            path.touch()
        mount.mkdir()

        def listing(backing):
            return SimpleNamespace(stdout=plistlib.dumps({"images": [
                {"image-path": str(backing), "system-entities": [{"mount-point": str(mount)}]}
            ]}).decode())

        with patch.object(Path, "is_mount", return_value=True), patch.object(
                MAC.os, "statvfs", return_value=SimpleNamespace(f_flag=os.ST_RDONLY)):
            with patch.object(MAC, "run_command", return_value=listing(image)):
                MAC.verify_image(mount, image)
            with patch.object(MAC, "run_command", return_value=listing(other)):
                with self.assertRaisesRegex(ValueError, "approved signed image"):
                    MAC.verify_image(mount, image)
        with patch.object(Path, "is_mount", return_value=True), patch.object(
                MAC.os, "statvfs", return_value=SimpleNamespace(f_flag=0)):
            with self.assertRaisesRegex(ValueError, "mounted read-only"):
                MAC.verify_image(mount, image)

    def test_native_title_without_the_prepared_bundled_python_is_refused(self):
        scratch = self.root / "run-witness"
        expected = scratch / "image" / MAC.OMLX_EXECUTABLE
        expected.parent.mkdir(parents=True)
        expected.touch()
        binary = self.root / "supervisor-executable"
        binary.touch()
        args = [str(binary), "-I", "-B", "/owner/hos-mac-gpu", "--state", str(self.root), "_serve"]
        pins = b"profile", plistlib.dumps({"ProgramArguments": args})
        observed_supervisor = MAC.Process(411, 1, os.getuid(), self.owned.born, " ".join(args), str(binary))
        observed_child = MAC.Process(412, 411, os.getuid(), self.child.born, "omlx-server", str(expected))
        status = {"state": "ready", "model": "pinned", "context": 8192, "port": 17929, "pid": 412}
        self.fixture.state = self.root
        self.fixture.args = SimpleNamespace(image=self.root / "prepared.dmg")
        self.fixture.model, self.fixture.context, self.fixture.port = "pinned", 8192, 17929
        self.fixture.agent.job = lambda: {"pid": 411}
        self.fixture.adapter["require_owned"] = lambda *_, **__: None
        self.fixture.probe = {"verify_listener": Mock()}
        with patch.object(self.fixture, "pins_unchanged"), patch.object(self.fixture, "cli", return_value=status), \
                patch.object(MAC, "verify_image"):
            with patch.object(MAC, "process", side_effect=[observed_supervisor, observed_child]):
                self.assertEqual(self.fixture.runtime(status, pins), (observed_supervisor, observed_child, scratch))
            wrong_image = MAC.Process(412, 411, os.getuid(), self.child.born, "omlx-server", str(binary))
            with patch.object(MAC, "process", side_effect=[observed_supervisor, wrong_image]):
                with self.assertRaisesRegex(ValueError, "exact private oMLX child"):
                    self.fixture.runtime(status, pins)

    def test_launchd_run_count_must_belong_to_the_exact_plist(self):
        for stdout in ("\tpath = /tmp/different.plist\n\truns = 1\n",
                       f"\tpath = {self.fixture.agent.plist}\n\truns = 1\n\truns = 2\n"):
            with patch.object(MAC, "run_command", return_value=SimpleNamespace(stdout=stdout)):
                with self.assertRaisesRegex(ValueError, "exact private job"):
                    self.fixture.run_count()
        with patch.object(MAC, "run_command", return_value=SimpleNamespace(
                stdout=f"\tpath = {self.fixture.agent.plist}\n\truns = 1\n")):
            self.assertEqual(self.fixture.run_count(), 1)

    def test_suspension_signals_only_the_original_supervisor(self):
        self.fixture.agent.job = lambda: {"pid": self.owned.pid}
        with patch.object(MAC, "process", return_value=self.owned), patch.object(MAC.os, "kill") as send:
            self.fixture.supervisor_signal(self.owned, signal.SIGSTOP)
            send.assert_called_once_with(self.owned.pid, signal.SIGSTOP)
        reused = MAC.Process(self.owned.pid, 1, os.getuid(), self.child.born, self.owned.command, self.owned.executable)
        with patch.object(MAC, "process", return_value=reused), patch.object(MAC.os, "kill") as send:
            with self.assertRaisesRegex(ValueError, "identity changed"):
                self.fixture.supervisor_signal(self.owned, signal.SIGCONT)
            send.assert_not_called()

    def test_suspension_continues_exact_supervisor_even_when_status_check_fails(self):
        self.fixture.probe = {"verify_listener": Mock()}
        self.fixture.port = 17929
        self.fixture.cli = Mock(return_value=self.status)
        with patch.object(self.fixture, "runtime", return_value=self.original), \
                patch.object(self.fixture, "run_count", return_value=1), \
                patch.object(self.fixture, "lease_identity", return_value=((1, 2), (1, 3))), \
                patch.object(self.fixture, "loaded", return_value=False), \
                patch.object(self.fixture, "supervisor_signal") as send, \
                patch.object(self.fixture, "wait_supervisor"), \
                patch.object(MAC, "process", return_value=self.child), \
                patch.object(self.fixture, "adapter_command", return_value=SimpleNamespace(
                    returncode=0, stdout="unexpected readiness", stderr="")):
            with self.assertRaisesRegex(ValueError, "status did not refuse"):
                self.fixture.qualify_suspended_supervisor({}, self.pins)
            self.assertEqual([call.args for call in send.call_args_list],
                             [(self.owned, signal.SIGSTOP), (self.owned, signal.SIGCONT)])


if __name__ == "__main__":
    unittest.main()
