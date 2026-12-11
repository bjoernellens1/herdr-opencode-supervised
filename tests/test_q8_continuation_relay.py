import io
import json
from pathlib import Path
import runpy
import struct
import sys
import unittest
from unittest.mock import Mock, patch


FIXTURE = Path(__file__).resolve().parent / "fixtures"
with patch.object(sys, "path", [str(FIXTURE), *sys.path]):
    RELAY = runpy.run_path(str(FIXTURE / "private_hos_q8_continuation.py"))
MARKER = "PRIVATE-TAKEOVER-0123456789ab"


def encoded(stage, **overrides):
    messages = [{"role": "user", "content": RELAY["PROMPT"] + " "}]
    if stage:
        messages.append({"role": "tool", "content": '{"checkpoint":"' + MARKER + '"}'})
    return json.dumps({"model": "hos-qwen4", "stream": True, "messages": messages,
                       "tools": [{"function": {"name": RELAY["HANDOVER_TOOL"]}}], **overrides}).encode()


class RelayScopeTests(unittest.TestCase):
    def test_only_exact_two_primary_request_shapes_are_accepted(self):
        for stage in range(2):
            RELAY["check_request"](stage, encoded(stage), MARKER)
        for stage, payload in ((0, encoded(1)), (1, encoded(0)), (0, encoded(0, model="foreign")),
                               (0, encoded(0, tools=[{"function": {"name": "shell"}}])),
                               (0, encoded(0, messages=[{"role": "user", "content": RELAY["PROMPT"]},
                                                        {"role": "system", "content": [{"type": "image_url"}]}]))):
            with self.subTest(stage=stage, size=len(payload)), self.assertRaises(ValueError):
                RELAY["check_request"](stage, payload, MARKER)

    def test_provider_reply_must_select_tool_then_return_exact_receipt(self):
        mock = RELAY["cpu_upstream"](MARKER)
        first = RELAY["response_receipt"](0, mock(0, b"ignored"), MARKER)
        second = RELAY["response_receipt"](1, mock(1, b"ignored"), MARKER)
        self.assertEqual((first["finish"], second["finish"]), ("tool_calls", "stop"))
        with self.assertRaises(ValueError):
            RELAY["response_receipt"](1, mock(1, b"ignored"), MARKER + "a")
        with self.assertRaisesRegex(ValueError, "single verified handover tool"):
            wrong = mock(0, b"ignored").replace(RELAY["HANDOVER_TOOL"].encode(), b"shell")
            RELAY["response_receipt"](0, wrong, MARKER)

    def test_unix_frames_bound_body_and_refuse_truncation(self):
        packet = RELAY["frame"](1, b"approved")
        self.assertEqual(RELAY["read_frame"](io.BytesIO(packet), 8), (1, b"approved"))
        for raw in (packet[:-1], struct.pack("!BI", 0, 9), struct.pack("!BI", 0, 0)):
            with self.assertRaises(ValueError):
                RELAY["read_frame"](io.BytesIO(raw), 8)

    def test_live_path_refuses_missing_lease_before_accessing_an_upstream(self):
        protected = Mock(side_effect=RuntimeError("no inherited leases"))
        with patch.object(RELAY["runpy"], "run_path", return_value={"require_exclusive_experiment_fds": protected}), \
                patch.object(RELAY["WIRE"], "post") as post:
            with self.assertRaisesRegex(RuntimeError, "no inherited leases"):
                RELAY["managed_upstream"]("a" * 32)
            post.assert_not_called()
        protected.assert_called_once()
