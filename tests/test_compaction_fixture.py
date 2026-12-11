import fcntl
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


FIXTURE = Path(__file__).resolve().parents[1] / "scripts" / "hos-bench-compaction"
NATIVE = os.environ.get("HOS_TEST_OPENCODE")
PROFILE_512K = {"opencode": {
    "providers": {"hos-gpu": {"models": {"worker": {
        "limit": {"context": 524288, "input": 507904, "output": 16384},
    }}, "settings": {}}},
    "compaction": {"auto": True, "background": False, "buffer": "15%", "keep": {"tokens": 32000}},
}}


class FixtureQualification(unittest.TestCase):
    def test_recall_diagnostics_distinguish_format_and_content_without_recording_text(self):
        fixture = runpy.run_path(str(FIXTURE))
        score, expected = fixture["recall_result"], fixture["EXPECTED"]
        exact = json.dumps(expected)
        self.assertEqual(score(exact)["status"], "exact")
        self.assertEqual(score(f"```json\n{exact}\n```"), {"facts_present": 5, "status": "code_fence"})
        self.assertEqual(score(" ")["status"], "empty")
        mismatch = score(json.dumps({**expected, "revision": "fake-revision", "additional": "private value"}))
        self.assertEqual(mismatch, {"facts_present": 4, "status": "mismatch",
                                    "mismatched_fields": ["revision"], "unexpected_field_count": 1})

    def test_decision_diagnostics_distinguish_omission_reorder_and_invalid_shapes(self):
        fixture = runpy.run_path(str(FIXTURE))
        score, expected = fixture["recall_result"], fixture["SUSTAINED_EXPECTED"][1]
        first, update = expected["decisions"]
        missing = {key: value for key, value in expected.items() if key != "decisions"}
        for answer, diagnostic in (
                ({"decisions": [first]}, {"shape": "array", "count": 1, "known_indices": [1]}),
                ({"decisions": [update]}, {"shape": "array", "count": 1, "known_indices": [2]}),
                ({"decisions": [update, first]}, {"shape": "array", "count": 2, "known_indices": [2, 1]}),
                ({"decisions": [first, first, {"private": "unreported"}] + ["unknown"] * 8},
                 {"shape": "array", "count": 11, "known_indices": [1, 1, 0, 0, 0, 0, 0, 0]}),
                ({}, {"shape": "missing"}),
                ({"decisions": None}, {"shape": "null"}),
                ({"decisions": "unreported"}, {"shape": "other"})):
            with self.subTest(diagnostic=diagnostic):
                result = score(json.dumps({**missing, **answer}), expected)
                self.assertEqual(result["status"], "mismatch")
                self.assertEqual(result["mismatched_fields"], ["decisions"])
                self.assertEqual(result["decision_diagnostics"], diagnostic)
        exact = score(json.dumps(expected), expected)
        self.assertEqual(exact["status"], "exact")
        self.assertNotIn("decision_diagnostics", exact)

    def test_constraint_diagnostics_distinguish_omission_and_reorder(self):
        fixture = runpy.run_path(str(FIXTURE))
        score, expected = fixture["recall_result"], fixture["SUSTAINED_EXPECTED"][1]
        first, second, third = expected["constraints"]
        for values, indices in (([first, third], [1, 3]),
                                ([third, first, second], [3, 1, 2]),
                                ([first, "private text", {"unreported": 1}], [1, 0, 0])):
            with self.subTest(indices=indices):
                result = score(json.dumps({**expected, "constraints": values}), expected)
                self.assertEqual(result["status"], "mismatch")
                self.assertEqual(result["mismatched_fields"], ["constraints"])
                self.assertEqual(result["constraint_diagnostics"], {
                    "shape": "array", "count": len(values), "known_indices": indices,
                })
                self.assertNotIn("decision_diagnostics", result)
        self.assertNotIn("constraint_diagnostics", score(json.dumps(expected), expected))

    def test_experiment_lease_requires_both_inherited_lock_files(self):
        verify = runpy.run_path(str(FIXTURE))["verify_experiment_lease"]
        with tempfile.TemporaryDirectory() as runtime, patch.dict(os.environ, XDG_RUNTIME_DIR=runtime):
            state = Path(runtime) / "hos"
            state.mkdir()
            with (state / "gpu.lock").open("w") as gpu, (state / "experiment-gpu.lock").open("w") as experiment:
                with self.assertRaisesRegex(ValueError, "inherited HOS GPU experiment"):
                    verify()
                fcntl.flock(gpu.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(ValueError, "inherited HOS GPU experiment"):
                    verify()
                fcntl.flock(experiment.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                verify()

    def test_candidate_requires_actual_pinned_model_properties(self):
        verify = runpy.run_path(str(FIXTURE))["validate_candidate_props"]
        props = {"model_alias": "hos-qwen4", "total_slots": 1, "modalities": {"vision": False},
                 "model_path": "/models/Qwen4-UD-Q8_K_XL.gguf", "build_info": "gufo 0.41.0",
                 "default_generation_settings": {"n_ctx": 524288}}
        verify(props)
        for fields in ({"total_slots": 2}, {"modalities": {"vision": True}}, {"build_info": "gufo 0.40.0"},
                       {"default_generation_settings": {"n_ctx": 262144}}, {"model_path": "Q4.gguf"}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "pinned Q8 512K"):
                verify({**props, **fields})

    def test_managed_invocation_needs_the_requested_effective_speculation(self):
        verify = runpy.run_path(str(FIXTURE))["verify_managed_speculation"]
        invocation = "a" * 32
        profile = "/private/candidate.env"
        unit = f"ActiveState=active\nInvocationID={invocation}\nMainPID=101\n"
        mtp = b"podman\0--speculative\0mtp\0"
        dflash = b"podman\0--speculative\0dflash2\0--dflash-model\0/models/drafter.gguf\0"
        for expected, argv, valid in (
                ("mtp", mtp, True), ("dflash2", dflash, True), ("mtp", dflash, False),
                ("dflash2", mtp, False), ("mtp", mtp + b"--speculative\0mtp\0", False),
                ("mtp", mtp + b"--dflash-model\0/models/drafter.gguf\0", False),
                ("dflash2", b"podman\0--speculative\0dflash2\0", False)):
            with self.subTest(expected=expected, argv=argv), patch.dict(os.environ, HOS_HOST_ENV=profile), \
                    patch.object(subprocess, "check_output", return_value=unit), \
                    patch.object(Path, "read_bytes", side_effect=[os.fsencode(f"HOS_HOST_ENV={profile}\0"), argv]):
                if valid:
                    verify(invocation, expected)
                else:
                    with self.assertRaisesRegex(ValueError, "requested .* speculation"):
                        verify(invocation, expected)

    def test_long_prompt_must_be_measured_on_successful_fill_before_compaction(self):
        qualifies = runpy.run_path(str(FIXTURE))["long_fill_before_compaction"]
        fill = {"phase": "fill", "upstream_status": 200, "prompt_tokens": 110001}
        compact = {**fill, "phase": "compact"}
        self.assertTrue(qualifies([fill, compact]))
        for rows in ([compact, fill], [compact], [{**fill, "upstream_status": 429}],
                     [{**fill, "prompt_tokens": 100000}], [{**fill, "prompt_tokens": "110001"}],
                     [{**fill, "upstream_status": None}]):
            with self.subTest(rows=rows):
                self.assertFalse(qualifies(rows))

    def test_sustained_watchdog_requires_one_exact_native_argument(self):
        verify = runpy.run_path(str(FIXTURE))["verify_managed_speculation"]
        invocation = "a" * 32
        profile = "/private/candidate.env"
        unit = f"ActiveState=active\nInvocationID={invocation}\nMainPID=101\n"
        watchdog = b"--stall-timeout-ms\x00300000\x00"
        for flags, valid in ((watchdog, True), (b"", False), (b"--stall-timeout-ms\x0060000\x00", False),
                             (watchdog * 2, False)):
            argv = b"podman\0--speculative\0mtp\0" + flags
            with self.subTest(flags=flags), patch.dict(os.environ, HOS_HOST_ENV=profile), \
                    patch.object(subprocess, "check_output", return_value=unit), \
                    patch.object(Path, "read_bytes", side_effect=[os.fsencode(f"HOS_HOST_ENV={profile}\0"), argv]):
                if valid:
                    verify(invocation, "mtp", 300000)
                else:
                    with self.assertRaisesRegex(ValueError, "attested native stall watchdog"):
                        verify(invocation, "mtp", 300000)

    def test_sustained_live_gates_require_two_measured_phases_and_checkpoint_recall(self):
        fixture = runpy.run_path(str(FIXTURE))
        reduce = fixture["sustained_result"]
        answers = {cycle: json.dumps(expected) for cycle, expected in enumerate(fixture["SUSTAINED_EXPECTED"], 1)}
        summaries = [{"status": "completed", "reason": "auto", "summary": answer} for answer in answers.values()]
        requests = []
        for cycle in (1, 2):
            requests.extend([
                {"phase": "compact", "cycle": cycle, "contains_all_facts": True, "contains_original_task": cycle == 1,
                 "contains_checkpoint": cycle == 2, "contains_approval_update": cycle == 2,
                 "prompt_tokens": 441878, "upstream_status": 200},
                {"phase": "recall", "cycle": cycle, "checkpoint_has_all_facts": True,
                 "contains_original_task": False, "contains_approval_update": False},
            ])
        self.assertTrue(reduce(summaries, requests, answers, [], live=True)["passed"])
        for index, value in ((0, {"prompt_tokens": 399999}), (2, {"upstream_status": 429}),
                             (3, {"contains_approval_update": True}), (3, {"checkpoint_has_all_facts": False})):
            with self.subTest(value=value):
                changed = requests[:]
                changed[index] = {**changed[index], **value}
                self.assertFalse(reduce(summaries, changed, answers, [], live=True)["passed"])
        self.assertFalse(reduce(summaries[:1], requests, answers, [], live=True)["passed"])
        self.assertFalse(reduce(summaries, requests, {1: answers[1], 2: answers[1]}, [], live=True)["passed"])

    def test_sustained_order_control_requires_labels_in_storage_and_recall(self):
        fixture = runpy.run_path(str(FIXTURE))
        results = fixture["SUSTAINED_EXPECTED"]
        initial, update, recall_prompt = fixture["sustained_prompts"](True)
        self.assertTrue(fixture["retains_order_labels"](initial, results[0]))
        self.assertIn("HOS-D02: " + results[1]["decisions"][1], update)
        self.assertFalse(any(value in recall_prompt for value in fixture["facts"](results[1])))
        answers = {cycle: json.dumps(expected) for cycle, expected in enumerate(results, 1)}
        checkpoints = [{"status": "completed", "reason": "auto",
                        "summary": "\n".join(f"{label} {value}" for label, value in fixture["ordered_entries"](expected))
                        + "\n" + answers[cycle]} for cycle, expected in enumerate(results, 1)]
        requests = []
        for cycle in (1, 2):
            requests.extend([
                {"phase": "compact", "cycle": cycle, "contains_all_facts": True,
                 "contains_original_task": cycle == 1, "contains_checkpoint": cycle == 2,
                 "contains_approval_update": cycle == 2},
                {"phase": "recall", "cycle": cycle, "checkpoint_has_all_facts": True,
                 "checkpoint_has_order_labels": True, "contains_original_task": False,
                 "contains_approval_update": False},
            ])
        reduce = fixture["sustained_result"]
        self.assertTrue(reduce(checkpoints, requests, answers, [], live=False, ordered_checkpoint=True)["passed"])
        without_labels = [checkpoints[0], {**checkpoints[1], "summary": answers[2]}]
        report = reduce(without_labels, requests, answers, [], live=False, ordered_checkpoint=True)
        self.assertFalse(report["passed"])
        self.assertTrue(report["phases"][1]["gates"]["checkpoint_retains_exact_facts"])
        self.assertFalse(report["phases"][1]["gates"]["recorded_checkpoint_retains_order_labels"])
        requests[-1]["checkpoint_has_order_labels"] = False
        self.assertFalse(reduce(checkpoints, requests, answers, [], live=False, ordered_checkpoint=True)["passed"])

    def run_native_512k(self, *, sustained=False, ordered_checkpoint=False):
        fixture = runpy.run_path(str(FIXTURE))
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            projects = state / "project"
            projects.mkdir()
            with fixture["ThreadingHTTPServer"](("127.0.0.1", 0), fixture["FixtureProvider"]) as provider:
                provider.live, provider.fault, provider.requests = False, None, []
                thread = threading.Thread(target=provider.serve_forever)
                thread.start()
                try:
                    result = fixture["run_fixture"](NATIVE, state, projects, provider, PROFILE_512K, 445000,
                                                    sustained=sustained, ordered_checkpoint=ordered_checkpoint)
                finally:
                    provider.shutdown()
                    thread.join()
        return result

    @unittest.skipUnless(NATIVE, "set HOS_TEST_OPENCODE to the actual OpenCode V2 executable")
    def test_native_512k_stages_reach_provider_before_compaction(self):
        result = self.run_native_512k()
        self.assertEqual(result["mode"], "offline")
        self.assertTrue(result["passed"], result)
        self.assertNotIn("real_prompt_above_100k", result["gates"])
        self.assertEqual(result["compaction_count"], 1)
        fills = []
        for request in result["requests"]:
            if request["phase"] == "compact":
                break
            if request["phase"] == "fill":
                fills.append(request["fill_words_on_wire"])
        self.assertEqual(fills, [110000, 220000, 330000])

    @unittest.skipUnless(NATIVE, "set HOS_TEST_OPENCODE to the actual OpenCode V2 executable")
    def test_native_512k_sustained_recompaction_preserves_decisions(self):
        result = self.run_native_512k(sustained=True)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["compaction_count"], 2)
        self.assertEqual([phase["recall_answer"]["facts_present"] for phase in result["phases"]], [6, 7])
        self.assertTrue(all(phase["compaction_prompt_tokens"] > 400000 for phase in result["phases"]))
        self.assertTrue(all("measured_high_occupancy" not in phase["gates"] for phase in result["phases"]))

    @unittest.skipUnless(NATIVE, "set HOS_TEST_OPENCODE to the actual OpenCode V2 executable")
    def test_native_512k_ordered_checkpoint_control(self):
        result = self.run_native_512k(sustained=True, ordered_checkpoint=True)
        self.assertTrue(result["passed"], result)
        self.assertTrue(result["ordered_checkpoint"])
        self.assertEqual(result["compaction_count"], 2)
        for phase in result["phases"]:
            self.assertTrue(phase["gates"]["recorded_checkpoint_retains_order_labels"])
            self.assertTrue(phase["gates"]["recall_checkpoint_retains_order_labels"])

    @unittest.skipUnless(NATIVE, "set HOS_TEST_OPENCODE to the actual OpenCode V2 executable")
    def test_native_compaction_fixture(self):
        for fault in (None, "drop-revision", "bad-template"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                result = Path(tmp) / "result.json"
                flags = ["--fault", fault] if fault else []
                proc = subprocess.run([sys.executable, str(FIXTURE), "--opencode", NATIVE,
                                       "--out", str(result), *flags], text=True, capture_output=True, timeout=100)
                self.assertEqual(proc.returncode, 1 if fault else 0, proc.stderr or proc.stdout)
                data = json.loads(result.read_text())
                self.assertEqual(data, json.loads(proc.stdout))
                self.assertEqual(data["mode"], "offline")
                self.assertIs(data["passed"], fault is None)
                if fault == "drop-revision":
                    self.assertTrue(data["gates"]["native_auto_compaction"])
                    self.assertTrue(data["gates"]["recall_uses_checkpoint"])
                    self.assertFalse(data["gates"]["checkpoint_retains_exact_facts"])
                    self.assertFalse(data["gates"]["final_answer_matches"])
                elif fault == "bad-template":
                    self.assertIn("compaction.failed", data["errors"])
                    self.assertFalse(data["gates"]["native_auto_compaction"])
                else:
                    self.assertEqual(data["compaction_count"], 1)
                    self.assertEqual([row["phase"] for row in data["requests"]], ["initial", "fill", "compact", "recall"])
                    self.assertTrue(all(data["gates"].values()))
