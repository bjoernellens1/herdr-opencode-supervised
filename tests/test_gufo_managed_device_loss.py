"""CPU checks for the managed Gufo process-local watchdog receipt."""

import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "docs/bench/gufo-managed-device-loss.py"
BLOCKED = runpy.run_path(str(SCRIPT))["blocked_writer_fault"]
RUNNER = BLOCKED.__globals__
INVOCATION = "a" * 32


def received(request_id, body_bytes, path="/v1/completions"):
    return f"[http] request={request_id} event=received method=POST path={path} body_bytes={body_bytes}"


class GufoManagedDeviceLoss(unittest.TestCase):
    def test_watchdog_arms_after_writer_blocks_and_keeps_client_open(self):
        self.check_blocked_client(10.2)

    def test_watchdog_refuses_an_early_or_late_exit(self):
        for duration in (8, 14):
            with self.subTest(duration=duration):
                with self.assertRaisesRegex(RuntimeError, "ten-second watchdog window"):
                    self.check_blocked_client(duration)

    def check_blocked_client(self, duration):
        with TemporaryDirectory() as temporary:
            markers = Path(temporary)
            peer = Mock()
            clock = SimpleNamespace(monotonic=Mock(side_effect=(0, 1)))
            invocation = Mock(return_value={"InvocationID": INVOCATION, "ActiveState": "active"})
            sent = []

            def send(payload):
                self.assertTrue((markers / "loss").is_file())
                self.assertTrue((markers / "block_writer").is_file())
                self.assertFalse((markers / "armed").exists())
                http, body = payload.split(b"\r\n\r\n", 1)
                self.assertIn(b"POST /v1/completions HTTP/1.1", http)
                request = json.loads(body)
                self.assertTrue(request["stream"])
                self.assertFalse(request["cache_prompt"])
                sent.append(len(body))
                (markers / "writer_blocked").touch()

            def exit_receipt(owned, path, deadline):
                self.assertEqual((owned, path, deadline), (INVOCATION, markers, 14))
                self.assertTrue((markers / "writer_blocked").is_file())
                self.assertTrue((markers / "armed").is_file())
                peer.close.assert_not_called()
                lines = [received("r3", 110), received("r4", sent[0])]
                return {"exit_status": 75}, lines, 1 + duration

            peer.sendall.side_effect = send
            with patch.dict(RUNNER, {"time": clock, "loss_receipt": exit_receipt}), \
                    patch.dict(RUNNER["REPLAY"], {"service": invocation}), \
                    patch.object(RUNNER["socket"], "create_connection", return_value=peer) as connect:
                try:
                    result = BLOCKED(INVOCATION, "Private fixture prompt.", markers, "r3")
                finally:
                    peer.close.assert_called_once_with()
            connect.assert_called_once_with(("127.0.0.1", 18080), timeout=5)
            self.assertEqual(result["request_id"], "r4")
            self.assertEqual(result["exit_status"], 75)
            self.assertEqual(result["shutdown_watchdog_s"], duration)
            self.assertTrue(result["client_held_through_exit"])

    def test_writer_preflight_refuses_prior_arm_and_replacement(self):
        wait_for_writer = RUNNER["wait_for_writer"]
        with TemporaryDirectory() as temporary:
            markers = Path(temporary)
            (markers / "writer_blocked").touch()
            (markers / "armed").touch()
            same = Mock(return_value={"InvocationID": INVOCATION, "ActiveState": "active"})
            changed = Mock(return_value={"InvocationID": "b" * 32, "ActiveState": "active"})
            with patch.dict(RUNNER["REPLAY"], {"service": same}):
                with self.assertRaisesRegex(RuntimeError, "before the writer block"):
                    wait_for_writer(INVOCATION, markers)
            (markers / "armed").unlink()
            with patch.dict(RUNNER["REPLAY"], {"service": changed}):
                with self.assertRaisesRegex(RuntimeError, "owned Gufo invocation"):
                    wait_for_writer(INVOCATION, markers)

    def test_writer_preflight_is_bounded_when_no_marker_arrives(self):
        with TemporaryDirectory() as temporary, patch.dict(
                RUNNER, {"time": SimpleNamespace(monotonic=Mock(side_effect=(0, 15)))}):
            with self.assertRaisesRegex(RuntimeError, "writer never blocked"):
                RUNNER["wait_for_writer"](INVOCATION, Path(temporary))

    def test_blocked_request_identity_refuses_missing_or_contaminated_journal(self):
        identify = RUNNER["blocked_request_id"]
        warm, blocked = received("r3", 110), received("r4", 128)
        for lines in ([warm], [blocked, warm], [warm, blocked, received("r5", 256)],
                      [warm, received("r4", 129)], [warm, received("r4", 128, "/v1/chat/completions")]):
            with self.subTest(lines=lines):
                with self.assertRaisesRegex(RuntimeError, "isolate one blocked request"):
                    identify(lines, "r3", 128)


if __name__ == "__main__":
    unittest.main()
