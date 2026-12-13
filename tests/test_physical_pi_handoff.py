import io
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
import private_hos_pi_inflight_handback as handoff


class PhysicalPiHandbackTests(unittest.TestCase):
    def test_refused_tool_delta_exposes_only_allowlisted_names_and_count(self):
        calls = [{"function": {"name": "bash", "arguments": "private arguments"}},
                 {"function": {"name": "private-marker", "arguments": "private arguments"}}]
        with self.assertRaises(RuntimeError) as rejected:
            handoff.reject_tool_delta(calls)
        self.assertIn("entries=2, known names=bash", str(rejected.exception))
        self.assertNotIn("private arguments", str(rejected.exception))
        self.assertNotIn("private-marker", str(rejected.exception))

    def test_retired_request_uses_only_the_approved_history(self):
        body = {"model": handoff.MODEL, "stream": True, "reasoning_effort": "medium", "max_tokens": 16384,
                "stream_options": {"include_usage": True}, "messages": [
                    {"role": "system", "content": "Private Pi worker"},
                    {"role": "user", "content": handoff.INITIAL_LEAD + handoff.WORKER_SCOPE + handoff.SEED},
                    {"role": "assistant", "content": "Saved."},
                    {"role": "user", "content": handoff.RESUME_LEAD + handoff.WORKER_SCOPE + handoff.PHYSICAL_RETIRED_TASK},
                ]}
        handoff.check_physical_handoff_request(body, 1)
        for field in ("model", "reasoning_effort", "max_tokens", "stream_options", "messages"):
            with self.subTest(field=field), self.assertRaises((RuntimeError, TypeError)):
                handoff.check_physical_handoff_request({**body, field: []}, 1)

    def test_terminal_hold_preserves_native_text_and_distinguishes_timing(self):
        content = f"{handoff.RETIRED_REPLY}\n1. bench handback progress line"
        def frame(delta, reason):
            return f'data: {json.dumps({"choices": [{"delta": delta, "finish_reason": reason}]})}\n\n'.encode()

        prefix = frame({"content": content}, None) + frame({}, "stop")
        terminal = b"data: [DONE]\n\n"
        server = SimpleNamespace(guard=threading.Lock(), seed_outputs=[])
        handler = object.__new__(handoff.PhysicalHandoffBridge)
        handler.server, handler.wfile = server, io.BytesIO()
        handoff.PhysicalHandoffBridge.configure(server)
        def release(timeout):
            self.assertEqual(handler.wfile.getvalue(), prefix)
            self.assertIsNone(server.handoff_physical)
            return True

        with patch.object(server.handoff_release, "wait", side_effect=release):
            handler.read_retired_stream(io.BytesIO(prefix + terminal))
        self.assertEqual(handler.wfile.getvalue(), prefix + terminal)
        self.assertEqual(server.handoff_physical["answer_sha256"], handoff.sha(content.encode()))
        self.assertEqual(server.handoff_physical["response_sha256"], handoff.sha(prefix + terminal))

        server.handoff_request = {"id": "r3", "body_bytes": 100}
        server.seed_outputs[:] = [2, 8]
        server.handoff_released_ns = 11
        server.handoff_physical["done_ns"] = 9
        result = {"verified": True, "handback_generation": 3, "underlying_requests": 3,
                  "successor_report_ack_generation": 3, "retired_report_fenced": True,
                  "retired_answer_sha256": handoff.sha(content.encode()), "handback_claim_ns": [4, 6]}
        journal = ("request=r3 event=received method=POST path=/v1/chat/completions body_bytes=100\n"
                   "request=r3 event=completed method=POST path=/v1/chat/completions status=200 outcome=completed\n")
        with patch.object(handoff.subprocess, "check_output", return_value=journal):
            observed = handoff.verify_physical_handoff(server, "a" * 32, result)
            self.assertTrue(observed["physical_output_straddled_claim"])
            server.seed_outputs[:] = [2, 3]
            observed = handoff.verify_physical_handoff(server, "a" * 32, result)
            self.assertFalse(observed["physical_output_straddled_claim"])
            self.assertTrue(observed["physical_terminal_event_held_across_claim"])


if __name__ == "__main__":
    unittest.main()
