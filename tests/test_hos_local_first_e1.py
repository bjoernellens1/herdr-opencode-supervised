"""CPU checks for native E1 evidence boundaries."""

import copy
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


DRIVER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/hos-local-first-e1.py"))
REVIEW = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/hos-local-first-e1-review.py"))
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
        data["messages"][0]["text"] = PROMPT.decode().rstrip() + " "
        self.assertEqual(self.answer(data)[1], DRIVER["sha"](PROMPT.rstrip() + b" "))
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

    def test_only_exact_tracked_instruction_injection_is_allowed_in_native_export(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory).resolve()
            policy = checkout / "AGENTS.md"
            policy.write_text("Use read-only tools.\n")
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            data = example_export()
            data["info"]["location"]["directory"] = str(checkout)
            row = {"type": "synthetic", "description": "Loaded AGENTS.md",
                   "metadata": {"instruction": {"paths": [str(policy)]}},
                   "text": f"Instructions from: {policy}\n{policy.read_text()}"}
            data["messages"].insert(2, row)

            def answer():
                return DRIVER["response"](data, SID, checkout, PROMPT, {"read"})[0]

            with self.assertRaisesRegex(RuntimeError, "does not match the tracked source"):
                answer()
            subprocess.run(["git", "-C", str(checkout), "add", "--", "AGENTS.md"], check=True)
            self.assertEqual(answer(), b"Read-only result.")
            row["text"] += "Hidden second prompt."
            with self.assertRaisesRegex(RuntimeError, "does not match the tracked source"):
                answer()

    def test_interrupted_turn_keeps_elapsed_and_unknown_usage(self):
        proof = {"state": "native_turn_started", "local_prompt_tokens": None}
        with self.assertRaises(TimeoutError), DRIVER["elapsed"](proof, "wall_seconds"):
            raise TimeoutError("scripted deadline")
        self.assertGreaterEqual(proof["wall_seconds"], 0)
        with tempfile.TemporaryDirectory() as output:
            DRIVER["save_receipt"](Path(output), proof)
            self.assertEqual(json.loads((Path(output) / "receipt.json").read_text()), proof)

    def test_strict_pi_profile_or_gateway_policy_refuses_legacy_capture_before_launch(self):
        hos = runpy.run_path(str(DRIVER["ROOT"] / "scripts/hos"))
        key = hos["WORKER_HARNESS_POLICY"]
        with tempfile.TemporaryDirectory() as output:
            profile = Path(output) / "host.env"
            args = SimpleNamespace(profile=profile, profile_sha256="fixture", installed=None, hc=None, opencode=None)
            for profile_text, client, gateway, refused in (
                (f"{key}=pi-only\n", "pi-only", "mixed", True),
                ("", "mixed", "pi-only", True),
                ("", "pi-only", "mixed", True),
                (f"{key}=mixed\n", "mixed", "pi-only", False),
            ):
                with self.subTest(profile_text=profile_text, client=client, gateway=gateway):
                    profile.write_text(profile_text)
                    lane = SimpleNamespace(
                        hos=hos, profile=profile, settings={key: client}, cold=Mock(),
                        gateway_env={"PATH": "/usr/bin:/bin", key: gateway},
                    )
                    fixture = SimpleNamespace(InstalledLane=Mock(return_value=lane), private_environment=Mock())
                    legacy_probe = Mock(side_effect=RuntimeError("legacy runtime verification reached"))
                    proof = {}
                    with patch.dict(sys.modules, {"private_hos_managed_q8_gateway": fixture}), \
                            patch.dict(os.environ, {"PATH": "/usr/bin:/bin"}, clear=True), \
                            patch.dict(DRIVER["run"].__globals__, {"verify_assets": legacy_probe}):
                        error = "requires mixed HOS policy" if refused else "legacy runtime verification reached"
                        with self.assertRaisesRegex(RuntimeError, error):
                            DRIVER["run"](args, ROOT, PROMPT, proof)
                    self.assertEqual(legacy_probe.call_count, 0 if refused else 1)
                    fixture.private_environment.assert_not_called()
                    lane.cold.assert_not_called()
                    self.assertEqual(proof, {})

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

    def test_e1_waits_for_cold_status_and_allows_native_title_overlap(self):
        class ExportReached(Exception):
            pass

        live = {"state": "live", "pid": 42, "status": {"state": "running"}}
        finished = dict(live, status={"state": "done"})
        lane = SimpleNamespace(
            cold=Mock(), epoch=None, verify_running=Mock(side_effect=[False, TimeoutError, True, True]),
            status=Mock(side_effect=[{"active": 2}, {"active": 0}]),
            hos={"METRICS": Path("/unused"), "mem_available_gib": lambda: 60, "shared_active": lambda _: False},
        )
        events = [{"core": {"id": "test-core"}}, {"started": True, "turn": 0}, live, live, live, finished]
        native = Mock(side_effect=events)
        fixture = SimpleNamespace(metric_boundary=Mock(), marker_ready=lambda _: True,
                                  native_export=Mock(side_effect=ExportReached))
        clock = DRIVER["measure_turn"].__globals__["time"]
        with patch.object(clock, "sleep"), self.assertRaises(ExportReached):
            DRIVER["measure_turn"](SimpleNamespace(turn_seconds=600, opencode="/opencode"),
                                   lane, ROOT, PROMPT, {}, native, "t1", "test-core", 42, lambda: None,
                                   fixture, {}, {})
        self.assertEqual(lane.verify_running.call_count, 4)
        self.assertEqual(lane.status.call_count, 2)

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


class LocalFirstE1ReviewTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.cloud, self.local, self.output = root / "cloud", root / "local", root / "packet"
        self.cloud.mkdir()
        self.local.mkdir()
        prompt = (b"Trace an asynchronous HOS assignment from CLI creation through the Herdr terminal, lease acquisition "
                  b"and terminal-state persistence. Give a compact trace with exact source lines. Make no edits.\n")
        sha = DRIVER["sha"]
        common = dict(source_revision=DRIVER["REVISION"], prompt_sha256=sha(prompt), source_index_sha256="b" * 64,
                      checkout_unchanged=True)
        self.enterContext(patch.dict(REVIEW["DRIVER"], frozen_checkout=lambda _: common["source_index_sha256"]))
        cloud_answer = b"See /scratch/checkout/scripts/hos:12."
        native = b"\n".join(json.dumps(event).encode() for event in (
            {"type": "thread.started", "thread_id": "some-thread"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": cloud_answer.decode()}},
            {"type": "turn.completed", "usage": {"input_tokens": 2, "cached_input_tokens": 0, "output_tokens": 1}},
        ))
        self.cloud_receipt = dict(common, schema_version=1, arm="cloud-first", task="E1", mode="live", completed=True,
                                  provider_retry_policy="native-default", provider_requests=None,
                                  sparse_patterns=["/*", "!/PLAN.md", "!/docs/bench/"],
                                  enrollment_session_matched=True, permission_preflight=True, native_turns=1, exit_code=0,
                                  native_usage=REVIEW["EVAL"]["codex_receipt"](native, cloud_answer)[0],
                                  native_receipt_sha256=sha(native), visible_result_sha256=sha(cloud_answer))
        (self.cloud / "prompt.txt").write_bytes(prompt)
        (self.cloud / "result").write_bytes(cloud_answer)
        (self.cloud / "native.jsonl").write_bytes(native)
        snapshot = example_export()
        snapshot["messages"][0]["text"] = prompt.decode().rstrip()
        local_answer = f"Read {ROOT}/scripts/hos:34."
        snapshot["messages"][-2]["content"][-1]["text"] = local_answer
        (self.local / "native-export.json").write_text(json.dumps(snapshot))
        (self.local / "answer.txt").write_text(local_answer)
        local_receipt = dict(common, state="ready_for_blind_grading", activation_native_session_match=True,
                             normal_idle_cleanup_verified=True, native_turn=0, native_core="core",
                             native_terminal="terminal", activation_id="activation", gpu_invocation="gpu",
                             gateway_invocation="gateway", profile_sha256="a" * 64, native_requests=1,
                             native_request_ids=["r1"], gateway_session_digest_verified=False,
                             local_prompt_tokens=None, local_generated_tokens=None, cached_prompt_tokens=None,
                             reasoning_tokens=None, native_session=SID, native_prompt_sha256=sha(prompt.rstrip()),
                             visible_result_sha256=sha(local_answer.encode()))
        (self.local / "receipt.json").write_text(json.dumps(local_receipt))

    def prepare(self, local_pi_assignment=None):
        (self.cloud / "receipt.json").write_text(json.dumps(self.cloud_receipt))
        REVIEW["prepare"](self.cloud, self.local, ROOT, self.output, local_pi_assignment)

    def test_only_opaque_answers_in_review_directory(self):
        self.prepare()
        key_path = self.output / "operator-key.json"
        self.assertEqual(key_path.stat().st_mode & 0o777, 0o600)
        key = json.loads(key_path.read_text())
        copies = {path.name: path.read_bytes() for path in (self.output / "review").iterdir()}
        self.assertEqual(copies.keys(), key.keys())
        self.assertEqual(set(copies.values()), {b"See scripts/hos:12.", b"Read scripts/hos:34."})
        self.assertEqual({row["arm"] for row in key.values()}, {"cloud-first", "local-first"})
        for alias, answer in copies.items():
            self.assertRegex(alias, r"^[a-f0-9]{32}\.txt$")
            self.assertEqual(key[alias]["review_copy_sha256"], DRIVER["sha"](answer))

    def test_refuses_scripted_capture_and_changed_answer(self):
        self.cloud_receipt["mode"] = "scripted"
        with self.assertRaisesRegex(RuntimeError, "completed live"):
            self.prepare()
        self.cloud_receipt["mode"] = "live"
        (self.local / "answer.txt").write_text("Altered local result")
        with self.assertRaisesRegex(RuntimeError, "differs from its native export"):
            self.prepare()
        self.assertFalse(self.output.exists())

    def test_physical_pi_requires_the_verified_capture_and_matching_cleanup(self):
        assignment = self.local.parent / "assignment.txt"
        window = b"sealed window"
        (self.local / "window.json").write_bytes(window)
        sha = DRIVER["sha"]
        answer = (self.local / "answer.txt").read_bytes()
        physical = {"container_id": "c" * 64, "sha256": "d" * 64}
        verified = {"physical": physical, "source_index_sha256": self.cloud_receipt["source_index_sha256"],
                    "native_requests": 8, "answer_sha256": sha(answer)}
        completion = {"state": "private_physical_capture", "container_id": physical["container_id"],
                      "host_owned_sha256": physical["sha256"], "window_sha256": sha(window), "requests": 8,
                      "container_released": False, "installed_profile_unchanged": True}
        receipt = self.local / "host-completion.json"
        receipt.write_text(json.dumps(completion))
        with patch.dict(REVIEW["prepare"].__globals__, PI_VERIFY=lambda *_: verified):
            with self.assertRaisesRegex(RuntimeError, "physical Pi E1 capture and cleanup"):
                self.prepare(assignment)
            self.assertFalse(self.output.exists())
            completion["container_released"] = True
            receipt.write_text(json.dumps(completion))
            (self.local / "answer.txt").write_bytes(b"Changed after verification")
            with self.assertRaisesRegex(RuntimeError, "verified transcript"):
                self.prepare(assignment)
        (self.local / "answer.txt").write_bytes(answer)
        verify = self.enterContext(patch.dict(REVIEW["prepare"].__globals__, PI_VERIFY=Mock(return_value=verified)))
        self.prepare(assignment)
        verify["PI_VERIFY"].assert_called_once_with(self.local, ROOT, assignment)
        key = json.loads((self.output / "operator-key.json").read_text())
        local = next(row for row in key.values() if row["arm"] == "local-first")
        self.assertEqual(local["receipt_sha256"], sha(receipt.read_bytes()))
