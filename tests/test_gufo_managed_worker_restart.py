"""Provider-free checks for the installed Gufo fault boundary."""

from contextlib import contextmanager, redirect_stderr
import importlib.util
import io
import json
from pathlib import Path
import signal
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch


BENCH = Path(__file__).resolve().parents[1] / "docs/bench"


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, BENCH / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RESTART = load("gufo_worker_restart", "gufo-managed-worker-restart.py")
SHARING = load("gufo_sharing_for_restart", "gufo-managed-q4-sharing.py")


class NativePiReply(unittest.TestCase):
    SESSION = "019bcac0-c0a0-7bee-8101-abcd12345678"
    FOREIGN = "019bcac0-c0a0-7bee-8101-abcd12345679"

    def event(self, kind, *, session=None, **fields):
        return json.dumps({"type": kind, "sessionID": session or self.SESSION, **fields}).encode() + b"\n"

    def test_extracts_the_turn_from_driver_events_and_merged_plain_diagnostics(self):
        log = (b"[pi] runtime diagnostic\n" + self.event("pi_session") + b"provider stderr notice\n"
               + self.event("text", part={"text": "HOS-"}) + b"\n"
               + self.event("text", part={"text": "RESTART-KEY"}) + b"worker cleanup notice\n")
        self.assertEqual(RESTART.native_pi_reply(log, self.SESSION), "HOS-RESTART-KEY")
        interrupted = self.event("pi_session") + b"Pi worker refused: fixture connection closed\n"
        self.assertEqual(RESTART.native_pi_reply(interrupted, self.SESSION), "")

    def test_rejects_missing_duplicate_foreign_or_malformed_native_evidence(self):
        marker = self.event("pi_session")
        text = self.event("text", part={"text": "HOS-RESTART-KEY"})
        for log in (
                b"HOS-RESTART-KEY\n", text, text + marker, marker + marker + text,
                self.event("pi_session", session=self.FOREIGN) + text,
                marker + self.event("text", session=self.FOREIGN, part={"text": "HOS-RESTART-KEY"}),
                marker + self.event("text", part={"text": ["invalid"]}),
                marker + b'{"type":"text"\n' + text,
                marker + text.replace(b'"type": "text"', b'"type": "text", "type": "text"')):
            with self.subTest(log=log), self.assertRaises(RuntimeError):
                RESTART.native_pi_reply(log, self.SESSION)


class PinnedGufoLoss(unittest.TestCase):
    def setUp(self):
        self.before = {
            "unit": ["a" * 32, 436, "300", "/hos-gpu.service"],
            "gufo": ["b" * 64, 884, "401", "/hos-gpu.service/gufo"],
            "lease": "c" * 32,
        }
        self.posts = ["r8", "r9"]
        self.hos = {}
        self.ops = Mock()
        self.ops.open.return_value = 17
        self.ops.attest.return_value = self.before
        self.ops.in_flight.return_value = True
        self.ops.requests.return_value = self.posts

    @contextmanager
    def guard(self):
        with patch.multiple(
            RESTART, os=SimpleNamespace(pidfd_open=self.ops.open, close=self.ops.close),
            signal=SimpleNamespace(pidfd_send_signal=self.ops.send, SIGKILL=signal.SIGKILL),
            request_ids=self.ops.requests, no_unrelated_hip_holders=self.ops.holders,
        ):
            yield lambda: RESTART.pinned_process_loss(
                self.before, self.ops.attest, self.ops.in_flight, self.hos, self.posts,
            )

    def assert_refused_and_closed(self):
        self.ops.send.assert_not_called()
        self.ops.close.assert_called_once_with(17)

    def test_exact_pin_rechecks_requests_and_holders_before_only_signaling_descriptor(self):
        with self.guard() as attempt:
            attempt()
        self.assertEqual(self.ops.mock_calls, [
            call.open(884), call.attest(), call.in_flight(), call.requests("a" * 32, 2),
            call.holders(self.hos, self.before["gufo"]), call.in_flight(), call.attest(),
            call.send(17, signal.SIGKILL), call.close(17),
        ])

    def test_foreign_moved_or_reused_process_cannot_be_signaled(self):
        for index, replacement in ((0, "d" * 64), (2, "402"), (3, "/another.scope")):
            with self.subTest(index=index):
                self.ops.reset_mock(side_effect=True, return_value=False)
                changed = list(self.before["gufo"])
                changed[index] = replacement
                self.ops.attest.side_effect = [self.before, {**self.before, "gufo": changed}]
                with self.guard() as attempt, self.assertRaisesRegex(RuntimeError, "changed at the cut"):
                    attempt()
                self.assert_refused_and_closed()

    def test_identity_change_at_pidfd_open_prevents_reading_other_scope(self):
        self.ops.attest.return_value = {**self.before, "lease": "d" * 32}
        with self.guard() as attempt, self.assertRaisesRegex(RuntimeError, "ownership or worker activity changed"):
            attempt()
        self.ops.requests.assert_not_called()
        self.ops.holders.assert_not_called()
        self.assert_refused_and_closed()

    def test_inactive_or_changed_worker_cannot_be_signaled(self):
        for later in (False, RuntimeError("registered worker changed")):
            with self.subTest(later=later):
                self.ops.reset_mock(side_effect=True, return_value=False)
                self.ops.in_flight.side_effect = [True, later]
                with self.guard() as attempt, self.assertRaises(RuntimeError):
                    attempt()
                self.assert_refused_and_closed()

    def test_changed_request_receipts_or_hip_holders_block_loss(self):
        self.ops.requests.return_value = ["r8", "r10"]
        with self.guard() as attempt, self.assertRaisesRegex(RuntimeError, "request identity changed"):
            attempt()
        self.ops.holders.assert_not_called()
        self.assert_refused_and_closed()
        self.ops.reset_mock(side_effect=True, return_value=False)
        self.ops.requests.return_value = self.posts
        self.ops.holders.side_effect = RuntimeError("unrelated HIP holder")
        with self.guard() as attempt, self.assertRaisesRegex(RuntimeError, "unrelated HIP holder"):
            attempt()
        self.assert_refused_and_closed()

    def test_hip_holders_must_be_only_verified_cgroup_members(self):
        members = Mock(return_value={884: "401"})
        for status, output in ((0, b"884"), (0, b"884 997"), (1, b""), (0, b"unknown")):
            with self.subTest(status=status, output=output), patch.object(
                RESTART.subprocess, "run", return_value=subprocess.CompletedProcess([], status, stdout=output)
            ) as fuser:
                if output == b"884":
                    RESTART.no_unrelated_hip_holders({"overlap_scope_pids": members}, self.before["gufo"])
                else:
                    with self.assertRaisesRegex(RuntimeError, "unrelated or unverifiable HIP holder"):
                        RESTART.no_unrelated_hip_holders({"overlap_scope_pids": members}, self.before["gufo"])
                members.assert_called_with("/hos-gpu.service/gufo", 884, "401")
                fuser.assert_called_once_with(["/usr/bin/fuser", "/dev/kfd"], capture_output=True, timeout=5)

    def test_ungated_cli_refuses_before_contacting_installed_gateway(self):
        with patch.object(SHARING, "live_probe") as live, patch.object(
            SHARING.sys, "argv",
            ["probe", "--process-loss", "--hc", "/native/hc", "--pi-prefix", "/native/pi"],
        ), redirect_stderr(io.StringIO()) as errors:
            with self.assertRaises(SystemExit) as failure:
                SHARING.main()
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("requires an approved managed window", errors.getvalue())
        live.assert_not_called()
