"""CPU checks for exact native Q8 checkpoint and installed gateway evidence."""

import copy
import fcntl
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import sys
sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from private_hos_managed_q8_gateway import (InstalledLane, gpu_receipts_after, managed_handback, metric_boundary,
                                           owns_gpu_lock, verify_export)
from private_hos_continuation import HANDOVER_TOOL, prompt_for, receipt_for
from private_hos_scoped_q8_worker import (PARENT_REPLY, SPAWN_TOOL, done_report, spawn_prompt, verify_parent_spawn,
                                         verify_worker_export, worker_payload)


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

    def test_native_spawn_requires_exact_arguments_and_applied_receipt(self):
        request = {"action_id": "native-spawn", "role": "tester", "name": "worker", "task": "Check HEAD",
                   "expected_head": "a" * 40}
        grant = {"id": "native-spawn", "state": "applied", "reference": "fixture:t2"}
        prompt = spawn_prompt(request)
        snapshot = transcript()
        user, dispatch, reply, _ = snapshot["messages"]
        user["text"] = prompt
        tool, = dispatch["content"]
        tool["name"] = SPAWN_TOOL
        tool["state"] = {"status": "completed", "input": dict(request),
                         "content": [{"type": "text", "text": json.dumps(grant)}]}
        reply["content"] = [{"type": "text", "text": PARENT_REPLY}]
        verify_parent_spawn(snapshot, SESSION, CHECKOUT, prompt, request, grant)

        with patch.dict(tool["state"]["input"], task="Another task"):
            with self.assertRaisesRegex(RuntimeError, "exact applied action"):
                verify_parent_spawn(snapshot, SESSION, CHECKOUT, prompt, request, grant)
        with self.assertRaisesRegex(RuntimeError, "exact applied action"):
            verify_parent_spawn(snapshot, SESSION, CHECKOUT, prompt, request, {**grant, "reference": "fixture:t3"})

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

    def test_managed_handback_keeps_the_verified_gpu_and_gateway_invocations(self):
        trial = Mock()
        trial.handback_after_continuation.return_value = {"claimed_generation": 3, "cloud_ack_committed": True}
        lane = SimpleNamespace(gateway=("gateway-epoch", 42), epoch="gpu-epoch", verify_running=Mock(return_value=True))
        continuation = {"native_turn": 0, "sequence": 1, "revision": "head", "receipt_sha256": "digest"}
        proof = managed_handback(trial, lane, "root", "env", "native", "controller", "attempt", continuation)
        trial.handback_after_continuation.assert_called_once_with("root", None, "env", "native", "controller",
                                                                  "attempt", continuation, pending_report=None)
        self.assertEqual(lane.verify_running.call_count, 2)
        self.assertEqual(proof, {"claimed_generation": 3, "cloud_ack_committed": True,
                                 "same_managed_gateway_gpu_invocations": True})

    def test_managed_handback_refuses_a_lost_or_replaced_gpu_invocation(self):
        trial = Mock()
        lane = SimpleNamespace(gateway=("gateway-epoch", 42), epoch=None, verify_running=Mock(return_value=True))
        with self.assertRaisesRegex(RuntimeError, "not available for handback"):
            managed_handback(trial, lane, None, None, None, None, None, {})
        trial.handback_after_continuation.assert_not_called()
        lane.epoch = "gpu-epoch"

        def reloaded(*_args, **_kwargs):
            lane.epoch = "other-epoch"
            return {"claimed_generation": 3}

        trial.handback_after_continuation.side_effect = reloaded
        with self.assertRaisesRegex(RuntimeError, "invocation changed during handback"):
            managed_handback(trial, lane, None, None, None, None, None, {})

    def test_scoped_payload_binds_exact_checkout_head_and_shared_q8_mode(self):
        request = {"action_id": "spawn", "role": "tester", "name": "worker", "task": "marker",
                   "expected_head": "a" * 40}
        approved = worker_payload(Path("/private/worker"), Path("/private/repo/.git"), request)
        self.assertEqual(approved, {"role": "tester", "name": "worker", "task": "marker", "expected_head": "a" * 40,
                                    "cwd": "/private/worker", "git_common_dir": "/private/repo/.git",
                                    "mode": "shared-gpu-q8"})
        self.assertEqual(request["action_id"], "spawn")

    def test_exact_native_worker_reply_requires_one_matching_read_only_head_check(self):
        worktree = Path("/private/worker")
        task, head, marker = "Verify the assigned HEAD before reporting.", "a" * 40, "WORKER-MARKER"
        assistant = {"type": "assistant", "agent": "hos-tester", "model": MODEL, "time": {"completed": 12}}
        tool = {"type": "tool", "name": "shell", "state": {
            "status": "completed", "input": {"command": "git rev-parse HEAD"},
            "content": [{"type": "text", "text": head + "\n"}],
            "metadata": {"status": "completed", "exit": 0, "truncated": False}}}
        row = {**assistant, "rawFinish": "stop", "content": [{"type": "text", "text": done_report(head, marker)}]}
        snapshot = {"info": {"id": SESSION, "location": {"directory": str(worktree)}, "outcome": "succeeded"},
                    "messages": [{"type": "user", "text": "HOS worker task\n" + task},
                                 {**assistant, "rawFinish": "tool_calls", "content": [tool]}, row,
                                 {"type": "idle", "outcome": "succeeded"}]}
        self.assertEqual(verify_worker_export(snapshot, SESSION, worktree, task, head, marker), done_report(head, marker))
        for key, value in (("content", [{"type": "text", "text": "b" * 40}]),
                           ("metadata", {"status": "completed", "exit": 1, "truncated": False})):
            with self.subTest(key=key), patch.dict(tool["state"], {key: value}), \
                    self.assertRaisesRegex(RuntimeError, "completed shell result"):
                verify_worker_export(snapshot, SESSION, worktree, task, head, marker)
        for params in ({"command": "git rev-parse HEAD && touch junk"}, {"workdir": "/private/other"},
                       {"background": True}):
            with self.subTest(params=params), patch.dict(tool["state"]["input"], params), \
                    self.assertRaisesRegex(RuntimeError, "exact foreground checkout check"):
                verify_worker_export(snapshot, SESSION, worktree, task, head, marker)
        snapshot["messages"][1]["content"].append(tool)
        with self.assertRaisesRegex(RuntimeError, "exactly one native shell tool"):
            verify_worker_export(snapshot, SESSION, worktree, task, head, marker)
        snapshot["messages"][1]["content"].pop()
        row["content"] = [{"type": "text", "text": marker}]
        with self.assertRaisesRegex(RuntimeError, "visible DONE report"):
            verify_worker_export(snapshot, SESSION, worktree, task, head, marker)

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
