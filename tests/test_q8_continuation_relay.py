import io
import json
from pathlib import Path
import runpy
import socket
import socketserver
import struct
import sys
import tempfile
import threading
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


def native_frame(event):
    return b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n"


class RelayDiagnosticsTests(unittest.TestCase):
    def test_request_diagnostics_distinguish_malformed_scope_and_checkpoint(self):
        cases = ((0, b"[]", "request_json_malformed"),
                 (0, encoded(0, messages={}), "request_messages_malformed"),
                 (0, encoded(0, model="foreign-model-canary"), "request_scope_mismatch"),
                 (1, encoded(0), "request_checkpoint_mismatch"))
        for stage, payload, expected in cases:
            evidence = {}
            with self.subTest(error=expected), self.assertRaises(RELAY["RelayDiagnostic"]) as rejection:
                RELAY["check_request"](stage, payload, MARKER, evidence)
            self.assertEqual(rejection.exception.code, expected)
            serialized = json.dumps(evidence)
            for private in (RELAY["PROMPT"], MARKER, "foreign-model-canary"):
                self.assertNotIn(private, serialized)

    def test_visible_receipt_diagnostics_distinguish_wrapping_object_and_reasoning(self):
        cases = (
            ({"content": "sensitive prefix HOS accepted " + MARKER}, "text", True, False, True),
            ({"content": json.dumps({"private key": MARKER})}, "json_object", True, False, False),
            ({"content": "{invalid json " + MARKER}, "malformed_json", True, False, False),
            ({"reasoning_content": "internal text HOS accepted " + MARKER}, "empty", False, True, False),
        )
        for delta, shape, visible, reasoning, extra in cases:
            evidence = {}
            reply = native_frame({"choices": [{"index": 0, "finish_reason": "stop", "delta": delta}],
                                  "usage": {"completion_tokens": 2517}})
            with self.subTest(shape=shape), self.assertRaises(RELAY["RelayDiagnostic"]) as rejection:
                RELAY["response_receipt"](1, reply, MARKER, evidence)
            self.assertEqual(rejection.exception.code, "response_receipt_mismatch")
            self.assertEqual((evidence["finish"], evidence["completion_tokens"], evidence["visible_shape"]),
                             ("stop", 2517, shape))
            self.assertEqual((evidence["marker_in_visible"], evidence["marker_in_reasoning"], evidence["extra_visible_text"]),
                             (visible, reasoning, extra))
            self.assertFalse(evidence["exact_visible_receipt"])
            for private in (MARKER, "private key", "sensitive prefix", "internal text"):
                self.assertNotIn(private, json.dumps(evidence))

    def test_malformed_stream_objects_and_native_usage_have_fixed_codes(self):
        cases = (
            (native_frame([]), "response_malformed_telemetry"),
            (native_frame({"choices": [{}]}), "response_choice_index_mismatch"),
            (native_frame({"choices": [{"index": 0, "delta": []}]}), "response_delta_malformed"),
            (native_frame({"choices": [{"index": 0, "delta": {"content": {"canary": MARKER}}}]}), "response_content_malformed"),
            (native_frame({"usage": {"completion_tokens": "invalid private usage"}}), "response_usage_malformed"),
            (native_frame({"usage": {"completion_tokens": 7}}).removesuffix(b"data: [DONE]\n\n"), "response_truncated_stream"),
        )
        for reply, expected in cases:
            evidence = {}
            with self.subTest(error=expected), self.assertRaises(RELAY["RelayDiagnostic"]) as rejection:
                RELAY["response_receipt"](1, reply, MARKER, evidence)
            self.assertEqual(rejection.exception.code, expected)
            self.assertNotIn(MARKER, json.dumps(evidence))
            self.assertNotIn("invalid private usage", json.dumps(evidence))

    def test_terminal_tool_call_and_non_boolean_verification_are_never_accepted(self):
        reply = native_frame({"choices": [{"index": 0, "finish_reason": "stop",
                              "delta": {"content": "HOS accepted " + MARKER, "tool_calls": [{"index": 0}]}}]})
        with self.assertRaises(RELAY["RelayDiagnostic"]) as rejection:
            RELAY["response_receipt"](1, reply, MARKER, {})
        self.assertEqual(rejection.exception.code, "response_unexpected_followup_tool")
        first = RELAY["cpu_upstream"](MARKER)(0, b"ignored").replace(b"true", b"1")
        with self.assertRaises(RELAY["RelayDiagnostic"]) as rejection:
            RELAY["response_receipt"](0, first, MARKER, {})
        self.assertEqual(rejection.exception.code, "response_tool_arguments_mismatch")

    def test_unix_relay_preserves_refused_stage_without_wire_text(self):
        scripted = RELAY["cpu_upstream"](MARKER)
        private_text = "Unexpected private content " + MARKER
        denied_reply = native_frame({"choices": [{"index": 0, "finish_reason": "stop",
                                                  "delta": {"content": private_text}}]})
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "relay.sock"
            with socketserver.UnixStreamServer(str(path), RELAY["Relay"]) as server:
                server.marker = MARKER
                server.upstream = lambda stage, raw: scripted(stage, raw) if stage == 0 else denied_reply
                server.records, server.attempts, server.next_stage = [], [], 0
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
                thread.start()
                try:
                    statuses = []
                    for stage in range(2):
                        with socket.socket(socket.AF_UNIX) as connection:
                            connection.connect(str(path))
                            connection.sendall(RELAY["frame"](stage, encoded(stage)))
                            with connection.makefile("rb") as stream:
                                statuses.append(RELAY["read_frame"](stream, RELAY["REPLY_LIMIT"])[0])
                finally:
                    server.shutdown()
                    thread.join()
            self.assertEqual(statuses, [0, 1])
            self.assertEqual([row["status"] for row in server.attempts], ["accepted", "refused"])
            refused = server.attempts[1]
            self.assertEqual((refused["stage"], refused["phase"], refused["error_code"]),
                             ("checkpoint_consumed", "response", "response_receipt_mismatch"))
            self.assertNotIn(MARKER, json.dumps(server.attempts))
            self.assertNotIn(private_text, json.dumps(server.attempts))
            self.assertEqual(len(server.records), 1)
