"""CPU checks for native E1 evidence boundaries."""

import copy
import json
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


DRIVER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/hos-local-first-e1.py"))
SID = "ses_1234567890AB"
ROOT = Path("/private/public-e1")
PROMPT = b"Read the approved evidence.\n"


def example_export():
    return {"info": {"id": SID, "location": {"directory": str(ROOT)}, "outcome": "succeeded"},
            "messages": [
                {"type": "user", "text": PROMPT.decode().rstrip()},
                {"type": "assistant", "agent": "hos-local-supervisor", "time": {"completed": 12},
                 "model": {"providerID": "hos-gpu", "id": "worker"}, "rawFinish": "tool_calls",
                 "content": [{"type": "tool", "name": "read", "state": {"status": "completed"}}]},
                {"type": "assistant", "agent": "hos-local-supervisor", "time": {"completed": 13},
                 "model": {"providerID": "hos-gpu", "id": "worker"}, "rawFinish": "stop",
                 "content": [{"type": "reasoning", "text": "Private deliberation."},
                             {"type": "text", "text": "Read-only result."}]},
                {"type": "idle", "outcome": "succeeded"}]}


class LocalFirstE1Tests(unittest.TestCase):
    def answer(self, data):
        return DRIVER["response"](data, SID, ROOT, PROMPT, {"read", "glob", "grep"})

    def test_exact_native_turn(self):
        result, digest = self.answer(example_export())
        self.assertEqual(result, b"Read-only result.")
        self.assertEqual(digest, DRIVER["sha"](PROMPT.rstrip()))
        data = example_export()
        data["messages"][1]["content"][0]["state"]["status"] = "error"
        self.assertEqual(self.answer(data)[0], result)

    def test_rejects_mismatched_or_mutating_native_turn(self):
        for kind in ("checkout", "session", "second turn", "input", "tool", "tool status", "model", "finish"):
            with self.subTest(kind=kind):
                data = copy.deepcopy(example_export())
                if kind == "checkout":
                    data["info"]["location"]["directory"] += "-other"
                elif kind == "session":
                    data["info"]["id"] += "A"
                elif kind == "second turn":
                    data["messages"].insert(1, data["messages"][0])
                elif kind == "input":
                    data["messages"][0]["text"] += " hidden follow-up"
                elif kind == "tool":
                    data["messages"][1]["content"][0]["name"] = "shell"
                elif kind == "tool status":
                    data["messages"][1]["content"][0]["state"]["status"] = "running"
                elif kind == "model":
                    data["messages"][1]["model"]["providerID"] = "cloud"
                else:
                    data["messages"][-2]["rawFinish"] = "length"
                with self.assertRaises(RuntimeError):
                    self.answer(data)

    def test_interrupted_turn_keeps_elapsed_and_unknown_usage(self):
        proof = {"state": "native_turn_started", "local_prompt_tokens": None}
        with self.assertRaises(TimeoutError), DRIVER["elapsed"](proof, "wall_seconds"):
            raise TimeoutError("scripted deadline")
        self.assertGreaterEqual(proof["wall_seconds"], 0)
        with tempfile.TemporaryDirectory() as output:
            DRIVER["save_receipt"](Path(output), proof)
            self.assertEqual(json.loads((Path(output) / "receipt.json").read_text()), proof)

    def test_completion_returning_after_the_deadline_cannot_reach_grading(self):
        proof = {}
        lane = SimpleNamespace(
            cold=Mock(), verify_running=lambda: True, status=lambda: {"active": 0},
            hos={"METRICS": Path("/unused"), "mem_available_gib": lambda: 60, "shared_active": lambda _: False},
        )
        events = [{"core": {"id": "test-core"}}, {"started": True, "turn": 0},
                  {"state": "live", "pid": 42, "status": {"state": "done"}}]
        native = Mock(side_effect=events)
        fixture = SimpleNamespace(metric_boundary=Mock(), marker_ready=lambda _: True, native_export=Mock())
        clock = DRIVER["measure_turn"].__globals__["time"]
        with patch.object(clock, "monotonic", side_effect=[0, 599, 601, 601]):
            with self.assertRaisesRegex(RuntimeError, "benchmark deadline"):
                DRIVER["measure_turn"](SimpleNamespace(turn_seconds=600), lane, ROOT, PROMPT, {}, native,
                                       "t1", "test-core", 42, lambda: None, fixture, {}, proof)
        fixture.native_export.assert_not_called()
        self.assertEqual(proof, {"state": "native_turn_started", "wall_seconds": 601})

    def test_interrupted_publication_allows_failure_receipt_to_replace_it(self):
        with tempfile.TemporaryDirectory() as output:
            root = Path(output)
            with patch.object(Path, "replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    DRIVER["save_receipt"](root, {"state": "ready_for_blind_grading"})
            self.assertEqual(list(root.iterdir()), [])
            proof = {"state": "failed", "error_type": "KeyboardInterrupt"}
            DRIVER["save_receipt"](root, proof)
            self.assertEqual(json.loads((root / "receipt.json").read_text()), proof)

    def test_usage_requires_journal_match_and_never_treats_missing_as_zero(self):
        row = {"backend": "gpu", "source": "agent", "status": 200, "prompt_tokens": 20,
               "completion_tokens": 10, "reasoning_tokens": 4,
               "reported_opencode_session_sha256": DRIVER["sha"](SID.encode())}
        summary = DRIVER["usage_summary"]([row], SID, 1)
        self.assertEqual(summary, {"native_requests": 1, "local_prompt_tokens": 20,
                                   "local_generated_tokens": 10, "cached_prompt_tokens": None,
                                   "reasoning_tokens": 4, "gateway_session_digest_verified": True})
        for count in (None, 2):
            self.assertIsNone(DRIVER["usage_summary"]([row], SID, count)["local_prompt_tokens"])
        partial = DRIVER["usage_summary"]([row, dict(row, prompt_tokens=0, completion_tokens=0)], SID, 2)
        self.assertIsNone(partial["local_prompt_tokens"])
        self.assertIsNone(partial["local_generated_tokens"])
        with self.assertRaisesRegex(RuntimeError, "other native session"):
            DRIVER["usage_summary"]([dict(row, reported_opencode_session_sha256="wrong")], SID, 1)
        with self.assertRaisesRegex(RuntimeError, "unexpected NPU"):
            DRIVER["usage_summary"]([row, {"backend": "npu"}], SID, 1)

    def test_usage_with_one_unattributed_gpu_receipt_keeps_all_tokens_unknown(self):
        row = {"backend": "gpu", "source": "agent", "status": 200, "prompt_tokens": 20,
               "completion_tokens": 10, "reasoning_tokens": 4, "cached_tokens": 7}
        attributed = dict(row, reported_opencode_session_sha256=DRIVER["sha"](SID.encode()))
        for unattributed in (row, dict(row, reported_opencode_session_sha256=None)):
            with self.subTest(unattributed=unattributed):
                self.assertEqual(DRIVER["usage_summary"]([attributed, unattributed], SID, 2),
                                 {"native_requests": 2, "local_prompt_tokens": None,
                                  "local_generated_tokens": None, "cached_prompt_tokens": None,
                                  "reasoning_tokens": None, "gateway_session_digest_verified": False})
