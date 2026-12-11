"""CPU checks for exact native Q8 checkpoint and installed gateway evidence."""

import copy
import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import sys
sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from private_hos_managed_q8_gateway import (InstalledLane, gpu_receipts_after, metric_boundary,
                                           owns_gpu_lock, verify_export)
from private_hos_continuation import HANDOVER_TOOL, prompt_for, receipt_for


MARKER = "HOS-553181"
SESSION = "ses_fixture"
CHECKOUT = "/private/checkout"
MODEL = {"id": "worker", "providerID": "hos-gpu", "variant": "default"}
HANDOVER = {"handover": {"sequence": 1, "checkpoint": {"tasks": [{"id": MARKER, "state": "active"}]}},
            "verification": {"plan": {"status": "verified"}}}


def transcript():
    assistant = {"type": "assistant", "agent": "hos-local-supervisor", "model": MODEL, "time": {"completed": 12}}
    tool = {"type": "tool", "name": HANDOVER_TOOL, "state": {
        "status": "completed", "input": {"verify": True},
        "content": [{"type": "text", "text": json.dumps(HANDOVER)}]}}
    return {"info": {"id": SESSION, "location": {"directory": CHECKOUT}, "outcome": "succeeded"},
            "messages": [{"type": "user", "text": prompt_for(MARKER) + " "},
                         {**assistant, "rawFinish": "tool_calls", "content": [tool]},
                         {**assistant, "rawFinish": "stop", "content": [
                             {"type": "reasoning", "text": "first thought"},
                             {"type": "text", "text": receipt_for(MARKER)}]},
                         {"type": "idle", "outcome": "succeeded"}]}


class ManagedQ8GatewayTakeover(unittest.TestCase):
    def test_exact_native_verified_tool_and_visible_final(self):
        verify_export(transcript(), SESSION, CHECKOUT, MARKER, HANDOVER)

    def test_refuses_wrong_path_model_tool_or_reasoning_only_receipt(self):
        for failure in ("alternate_checkout", "wrong_model", "unverified", "stale_checkpoint", "secondary_tool",
                        "reasoning_only", "duplicate_turn"):
            with self.subTest(failure=failure), self.assertRaises((RuntimeError, ValueError)):
                value = copy.deepcopy(transcript())
                _, read, reply, idle = value["messages"]
                if failure == "alternate_checkout":
                    value["info"]["location"]["directory"] = "/other"
                if failure == "wrong_model":
                    read["model"]["providerID"] = "mock"
                if failure == "unverified":
                    read["content"][0]["state"]["input"] = {"verify": False}
                if failure == "stale_checkpoint":
                    read["content"][0]["state"]["content"] = [{"type": "text", "text": '{"handover":{"sequence":0}}'}]
                if failure == "secondary_tool":
                    reply["content"].append(read["content"][0])
                if failure == "reasoning_only":
                    reply["content"] = [{"type": "reasoning", "text": receipt_for(MARKER)}]
                if failure == "duplicate_turn":
                    value["messages"].append(idle)
                verify_export(value, SESSION, CHECKOUT, MARKER, HANDOVER)

    def test_body_free_gateway_evidence_uses_only_appended_complete_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "metrics.jsonl"
            native = {"backend": "gpu", "source": "agent", "status": 200}
            path.write_text(json.dumps(native) + "\n")
            boundary = metric_boundary(path)
            with path.open("a") as log:
                for row in (native, native, {**native, "backend": "npu"}, {**native, "status": 503}):
                    log.write(json.dumps(row) + "\n")
                log.write(json.dumps(native))
            self.assertEqual(gpu_receipts_after(path, boundary), 2)
            path.rename(path.with_suffix(".old"))
            path.write_text(json.dumps(native) + "\n")
            with self.assertRaisesRegex(RuntimeError, "gateway metrics changed"):
                gpu_receipts_after(path, boundary)

    def test_real_cpu_flock_checks_exact_gateway_pid(self):
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary)
            with (state / "gpu.lock").open("a+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertTrue(owns_gpu_lock(state, os.getpid()))
                self.assertFalse(owns_gpu_lock(state, os.getpid() + 1))
            self.assertFalse(owns_gpu_lock(state, os.getpid()))

    def test_existing_experiment_refuses_before_native_start(self):
        lane = object.__new__(InstalledLane)
        with tempfile.TemporaryDirectory() as temporary:
            lane.profile = Path(temporary) / "profile"
            lane.profile.write_bytes(b"synthetic")
            from hashlib import sha256
            lane.digest = sha256(b"synthetic").hexdigest()
            lane.home, lane.override = Path(temporary), None
            lane.gateway = ("gateway", 42)
            lane.gateway_epoch = lambda: lane.gateway
            lane.selected_profile = lambda _: (lane.profile, lane.home, None)
            lane.status = lambda: {"held": False, "active": 0}
            lane.hos = {"gufo_service_epoch": lambda: ("inactive", None),
                        "preempt_requested": lambda _: True,
                        "assert_off": Mock()}
            with self.assertRaisesRegex(RuntimeError, "requires a cold, unreserved"):
                lane.cold()
            lane.hos["assert_off"].assert_not_called()
            lane.floor, lane.settings = 16, {}
            lane.hos.update(preempt_requested=lambda _: False, shared_active=lambda _: False,
                            lease_status=lambda _: "free", mem_available_gib=lambda: 50, footprint_gib=lambda *_: 66)
            with self.assertRaisesRegex(RuntimeError, "cold Q8 needs 66.0 GiB plus the 16.0 GiB floor"):
                lane.cold()
            lane.hos["assert_off"].assert_not_called()


if __name__ == "__main__":
    unittest.main()
