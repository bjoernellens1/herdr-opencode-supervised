import io
import json
from pathlib import Path
import runpy
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


FIXTURE = Path(__file__).resolve().parent / "fixtures"
with patch.object(sys, "path", [str(FIXTURE), *sys.path]):
    RELAY = runpy.run_path(str(FIXTURE / "private_hos_q8_continuation.py"))
MARKER = "PRIVATE-TAKEOVER-0123456789ab"
APPROVED_ID = "HOS-481637"


def encoded(stage, **overrides):
    messages = [{"role": "user", "content": RELAY["prompt_for"](MARKER) + " "}]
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
                               (0, encoded(0, messages=[{"role": "user", "content": RELAY["prompt_for"](MARKER)},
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

    def test_approved_task_contract_uses_sealed_task_id_as_data(self):
        trial = RELAY["Trial"](marker=APPROVED_ID)
        with tempfile.TemporaryDirectory() as temp, patch.object(subprocess, "check_output", return_value="a" * 40):
            root = Path(temp)
            checkout = root / "checkout"
            checkout.mkdir()
            (root / "config").mkdir()
            controller = Mock(return_value={"sequence": 1})
            trial.setup(root, checkout, {"XDG_CONFIG_HOME": str(root / "config")}, SimpleNamespace(), controller)
        checkpoint = json.loads(controller.call_args.kwargs["data"])
        self.assertEqual([(task["id"], task["state"]) for task in checkpoint["tasks"]],
                         [(trial.absent, "blocked"), (APPROVED_ID, "active")])
        self.assertEqual(checkpoint["evidence"][0]["task"], APPROVED_ID)
        self.assertNotIn("Approved task:", json.dumps(checkpoint))
        self.assertNotIn("Return exactly", json.dumps(checkpoint))
        prompt = RELAY["prompt_for"](APPROVED_ID)
        self.assertIn("visible reply", prompt)
        self.assertIn("Approved task: <id>", prompt)
        self.assertNotIn(APPROVED_ID, prompt)
        self.assertNotIn(trial.absent, prompt)
        messages = [{"role": "user", "content": prompt}]
        RELAY["check_request"](0, encoded(0, messages=messages), APPROVED_ID)
        messages.append({"role": "tool", "content": json.dumps(checkpoint)})
        RELAY["check_request"](1, encoded(1, messages=messages), APPROVED_ID)
        with self.assertRaisesRegex(ValueError, "checkpoint arrived outside"):
            RELAY["check_request"](0, encoded(0, messages=messages), APPROVED_ID)
        messages[-1]["content"] = json.dumps({"id": trial.absent, "state": "blocked"})
        with self.assertRaisesRegex(ValueError, "checkpoint arrived outside"):
            RELAY["check_request"](1, encoded(1, messages=messages), APPROVED_ID)

    def test_approved_task_requires_exact_visible_reply_for_the_active_id(self):
        receipt = "Approved task: " + APPROVED_ID
        stream = RELAY["scripted_stream"]
        RELAY["response_receipt"](1, stream(RELAY["MODEL"], {"content": receipt}, "stop"), APPROVED_ID)
        for reply in ({"content": "Approved task: HOS-000000"}, {"content": "HOS accepted " + APPROVED_ID},
                      {"reasoning_content": receipt}, {"content": receipt + "\nDone."}):
            with self.subTest(reply=reply), self.assertRaises(RELAY["RelayDiagnostic"]) as rejection:
                RELAY["response_receipt"](1, stream(RELAY["MODEL"], reply, "stop"), APPROVED_ID)
            self.assertEqual(rejection.exception.code, "response_receipt_mismatch")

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
            for private in (RELAY["prompt_for"](MARKER), MARKER, "foreign-model-canary"):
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


class RelayTerminalControlTests(unittest.TestCase):
    def test_control_changes_only_terminal_tool_choice_and_attests_bytes(self):
        first = encoded(0, tool_choice="auto") + b"\n"
        terminal = encoded(1, tool_choice="auto", reasoning_effort="xhigh", seed=7) + b"\n"
        for stage, source, enabled in ((0, first, True), (1, terminal, False), (1, terminal, True)):
            with self.subTest(stage=stage, enabled=enabled):
                decoded = RELAY["check_request"](stage, source, MARKER)
                forwarded, proof = RELAY["forward_body"](stage, source, decoded, enabled)
                expected = stage == 1 and enabled
                self.assertEqual(source == forwarded, not expected)
                self.assertEqual(proof["source_request_sha256"], RELAY["hashlib"].sha256(source).hexdigest())
                self.assertEqual(proof["forwarded_request_sha256"], RELAY["hashlib"].sha256(forwarded).hexdigest())
                self.assertEqual(proof["request_control"], {"changed_fields": ["tool_choice"] if expected else [],
                    "source_tool_choice": "auto", "forwarded_tool_choice": "none" if expected else "auto"})
                if expected:
                    self.assertEqual(json.loads(forwarded), {**decoded, "tool_choice": "none"})
                    self.assertNotIn(MARKER, json.dumps(proof))

    def test_controlled_socket_forwards_verified_checkpoint_once(self):
        upstream = RELAY["cpu_upstream"](MARKER, terminal_tool_choice_none=True)
        forwarded = []

        def observe(stage, raw):
            forwarded.append((stage, raw))
            return upstream(stage, raw)

        def transfer(path, stage, raw):
            with socket.socket(socket.AF_UNIX) as connection:
                connection.connect(str(path))
                connection.sendall(RELAY["frame"](stage, raw))
                with connection.makefile("rb") as stream:
                    return RELAY["read_frame"](stream, RELAY["REPLY_LIMIT"])[0]

        first, terminal = encoded(0), encoded(1)
        for malformed_terminal in (False, True):
            with self.subTest(malformed_terminal=malformed_terminal), tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "relay.sock"
                forwarded.clear()
                with socketserver.UnixStreamServer(str(path), RELAY["Relay"]) as server:
                    server.marker, server.upstream = MARKER, observe
                    server.records, server.attempts, server.next_stage = [], [], 0
                    server.terminal_tool_choice_none = True
                    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
                    thread.start()
                    try:
                        self.assertEqual(transfer(path, 0, first), 0)
                        if malformed_terminal:
                            self.assertEqual(transfer(path, 1, encoded(0)), 1)
                            self.assertEqual(transfer(path, 1, terminal), 1)
                        else:
                            self.assertEqual(transfer(path, 1, terminal), 0)
                            self.assertEqual(transfer(path, 1, terminal), 1)
                            self.assertEqual(json.loads(forwarded[1][1]), {**json.loads(terminal), "tool_choice": "none"})
                    finally:
                        server.shutdown()
                        thread.join()
                # The relay publishes its audit attempt after sending the reply frame.
                expected_error = "request_handover_unaccepted" if malformed_terminal else "request_stage_mismatch"
                self.assertEqual(server.attempts[-1]["error_code"], expected_error)
                self.assertEqual(forwarded[0], (0, first))
                self.assertEqual(len(forwarded), 1 if malformed_terminal else 2)

    def test_comparison_keeps_only_sanitized_terminal_fields(self):
        provider = "managed_gufo_q8_mtp_relay"
        baseline = {"provider": provider, "passed": False, "relay_attempts": [{"stage": "checkpoint_consumed",
            "status": "refused", "error_code": "response_tool_index_mismatch", "response": {"tool_chunks": 20,
            "marker_in_visible": False, "marker_in_reasoning": True, "exact_visible_receipt": False,
            "unexpected_private_field": MARKER}}]}
        controlled = {"provider": provider, "passed": True, "terminal_tool_choice_none": True, "relay_attempts": [
            {"stage": "checkpoint_consumed", "status": "accepted", "response": {"finish": "stop", "tool_chunks": 0,
            "marker_in_visible": True, "exact_visible_receipt": True, "completion_tokens": 9}}]}
        report = RELAY["compare_arms"](baseline, controlled)
        self.assertEqual(report["unchanged_baseline_terminal"]["error_code"], "response_tool_index_mismatch")
        self.assertTrue(report["controlled_terminal"]["exact_visible_receipt"])
        self.assertNotIn(MARKER, json.dumps(report))
        for invalid in ({**baseline, "provider": "private_cpu_relay_sse"},
                        {**baseline, "terminal_tool_choice_none": True}):
            with self.assertRaisesRegex(ValueError, "legacy fixture and matching provider mode"):
                RELAY["compare_arms"](invalid, controlled)

    def test_receipt_contract_comparison_requires_same_terminal_control(self):
        provider = "managed_gufo_q8_mtp_relay"
        baseline = {"provider": provider, "terminal_tool_choice_none": True, "relay_attempts": [
            {"stage": "checkpoint_consumed", "status": "refused", "error_code": "response_receipt_mismatch"}]}
        candidate = {"provider": provider, "receipt_contract": "approved_task_id", "terminal_tool_choice_none": True}
        comparison = RELAY["compare_arms"](baseline, candidate)
        self.assertEqual(comparison["compared_factor"], "receipt_contract")
        self.assertEqual(comparison["unchanged_baseline_terminal"]["error_code"], "response_receipt_mismatch")
        with self.assertRaisesRegex(ValueError, "matching provider mode and comparison settings"):
            RELAY["compare_arms"]({**baseline, "terminal_tool_choice_none": False}, candidate)
