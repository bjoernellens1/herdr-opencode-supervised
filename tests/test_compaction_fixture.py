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
from unittest.mock import MagicMock, patch
from urllib.request import Request, urlopen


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

    def test_split_second_cycle_changes_only_the_fourth_fill_turn(self):
        fixture = runpy.run_path(str(FIXTURE))

        def schedule(split):
            return [(cycle, phase, text.count(fixture["FILL_WORD"]) if phase == "fill" else text)
                    for cycle, phase, text in fixture["sustained_turns"](445000, True, split_second_cycle_fill=split)]

        original = schedule(False)
        split_at = [position for position, row in enumerate(original) if row == (2, "fill", 110000)][3]
        self.assertEqual(schedule(True), original[:split_at] + [(2, "fill", 55000)] * 2 + original[split_at + 1:])

    def test_verbatim_ledger_keeps_approval_values_and_recall_unchanged(self):
        fixture = runpy.run_path(str(FIXTURE))
        prompts = fixture["sustained_prompts"]
        initial, update, recall = prompts(True, verbatim_ledger=True)
        self.assertIn(fixture["VERBATIM_LEDGER"], initial)
        self.assertIn(fixture["VERBATIM_LEDGER"], update)
        self.assertTrue(fixture["retains_order_labels"](initial, fixture["SUSTAINED_EXPECTED"][0]))
        self.assertIn("HOS-D02: " + fixture["DECISIONS"][1], update)
        self.assertEqual(recall, prompts(True)[2])

    def test_order_label_diagnostics_distinguish_formatting_swaps_and_missing(self):
        fixture = runpy.run_path(str(FIXTURE))
        expected = fixture["SUSTAINED_EXPECTED"][0]
        first, second, third = expected["constraints"]
        report = fixture["order_label_diagnostics"](
            f"1. **HOS-C01:**\t`{first}`\n- HOS-C02: {third}\nHOS-C03: {second}\n{expected['decisions'][0]}",
            expected,
        )
        self.assertEqual(report, {"HOS-C01": "formatting_only", "HOS-C02": "unpaired", "HOS-C03": "unpaired",
                                  "HOS-D01": "absent"})

    def test_probe_receipt_has_one_cycle_and_its_own_occupancy_gate(self):
        fixture = runpy.run_path(str(FIXTURE))
        expected = fixture["SUSTAINED_EXPECTED"][0]
        summary = "\n".join(f"{label} {value}" for label, value in fixture["ordered_entries"](expected)) + "\n" + json.dumps(expected)
        compact = [{"status": "completed", "reason": "auto", "summary": summary}]
        requests = [
            {"phase": "compact", "cycle": 1, "contains_all_facts": True, "contains_original_task": True,
             "contains_checkpoint": False, "contains_approval_update": False, "prompt_tokens": 105000,
             "upstream_status": 200},
            {"phase": "recall", "cycle": 1, "checkpoint_has_all_facts": True,
             "checkpoint_has_order_labels": True, "contains_original_task": False, "contains_approval_update": False},
        ]
        result = fixture["sustained_result"](compact, requests, {1: json.dumps(expected)}, [], live=True,
                                               ordered_checkpoint=True, ledger_probe=True)
        self.assertTrue(result["passed"])
        self.assertFalse(result["sustained"])
        self.assertEqual(len(result["phases"]), 1)
        self.assertTrue(result["gates"]["one_native_auto_compaction"])
        self.assertTrue(result["phases"][0]["gates"]["measured_probe_occupancy"])
        self.assertNotIn("measured_high_occupancy", result["phases"][0]["gates"])
        wrapped = {**requests[0], "contains_original_task": False, "probe_transcript_has_original_task": True,
                   "prompt_tokens": 70115}
        result = fixture["sustained_result"](compact, [wrapped, requests[1]], {1: json.dumps(expected)}, [],
                                               live=True, ordered_checkpoint=True, ledger_probe=True)
        self.assertTrue(result["passed"])
        wrapped["probe_transcript_has_original_task"] = False
        result = fixture["sustained_result"](compact, [wrapped, requests[1]], {1: json.dumps(expected)}, [],
                                               live=True, ordered_checkpoint=True, ledger_probe=True)
        self.assertFalse(result["phases"][0]["gates"]["compaction_sources_match_cycle"])

    def test_fill_reasoning_cap_only_rewrites_exact_synthetic_probe_fill_wire(self):
        fixture = runpy.run_path(str(FIXTURE))
        handler = fixture["FixtureProvider"]
        fill = {"role": "user", "content": fixture["fill_prompt"](fixture["LEDGER_PROBE_FILL_STEP"])}
        control = {"role": "user", "content": "Ordinary native continuation"}
        summary = {"role": "user", "content": fixture["SUMMARIZE"]}
        cap = fixture["LEDGER_PROBE_FILL_REASONING_TOKENS"]
        upstream = MagicMock()
        connection = upstream.return_value
        response = connection.getresponse.return_value.__enter__.return_value
        response.status, response.readline.return_value = 200, b""
        with fixture["ThreadingHTTPServer"](("127.0.0.1", 0), handler) as server:
            server.live, server.requests, server.cycle = True, [], 1
            server.ordered_checkpoint, server.verbatim_ledger = True, True
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                with patch.dict(handler.do_POST.__globals__, HTTPConnection=upstream):
                    for probe, scoped, phase, messages, expected_phase, should_cap in (
                        (True, True, "fill", [fill], "fill", True),
                        (True, False, "fill", [fill], "fill", False),
                        (False, True, "fill", [fill], "fill", False),
                        (True, True, "fill", [fill, control], "fill", False),
                        (True, True, "fill", [fill, summary], "compact", False),
                        (True, True, "initial", [control], "initial", False),
                        (True, True, "recall", [fill, control], "recall", False),
                    ):
                        with self.subTest(probe=probe, scoped=scoped, phase=phase, expected_phase=expected_phase):
                            server.ledger_probe, server.cap_fill_reasoning, server.phase = probe, scoped, phase
                            request_body = {"model": "hos-qwen4", "messages": messages, "reasoning_effort": "medium",
                                            "reasoning_budget_tokens": 4096, "max_completion_tokens": 16384}
                            raw = json.dumps(request_body, indent=2).encode()
                            url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
                            with urlopen(Request(url, data=raw), timeout=3) as reply:
                                self.assertEqual(reply.status, 200)
                            forwarded = connection.request.call_args.kwargs["body"]
                            self.assertEqual(server.requests[-1]["phase"], expected_phase)
                            if should_cap:
                                self.assertEqual(json.loads(forwarded), {**request_body, "reasoning_budget_tokens": cap})
                                self.assertEqual(server.requests[-1]["fill_reasoning_budget_tokens"], cap)
                            else:
                                self.assertEqual(forwarded, raw)
                                self.assertNotIn("fill_reasoning_budget_tokens", server.requests[-1])
            finally:
                server.shutdown()
                worker.join()

    @staticmethod
    def frames_with_checkpoint_carryover(fake_frames):
        long_reply_sent = False

        def response(payload, phase, fault, messages, _usage, expected, **options):
            nonlocal long_reply_sent
            # Approximate usage from wire content and simulate the retained
            # 16K completion from the ordered live trace. These counters are
            # scripted and exercise OpenCode's native compaction decision.
            usage = 115 + sum(len(str(item.get("content", ""))) for item in payload["messages"]) // 5
            if " rest" in messages:
                usage += 3300
            frames = list(fake_frames(payload, phase, fault, messages, usage, expected, **options))
            if (not long_reply_sent and phase == "fill" and "<conversation-checkpoint>" in messages
                    and len(expected.get("decisions", ())) == 1):
                long_reply_sent = True
                frames[0]["choices"][0]["delta"]["content"] = " rest" * 16000
                frames[-1]["usage"].update(completion_tokens=16384, total_tokens=usage + 16384)
            frames[-1]["usage"]["prompt_tokens_details"] = {"cached_tokens": max(0, usage - 110100)}
            return frames

        return response

    def run_native_512k(self, *, sustained=False, ordered_checkpoint=False, split_second_cycle_fill=False,
                        checkpoint_carryover=False, ledger_probe=False, damage_label_pairs=False,
                        cap_fill_reasoning=False):
        fixture = runpy.run_path(str(FIXTURE))
        run = fixture["run_fixture"]
        scripted = ({"fake_frames": self.frames_with_checkpoint_carryover(fixture["fake_frames"])}
                    if checkpoint_carryover else {})
        if damage_label_pairs:
            def damage_response(payload, phase, fault, messages, usage, expected, **options):
                frames = list(fixture["fake_frames"](payload, phase, fault, messages, usage, expected, **options))
                if phase == "compact":
                    delta = frames[0]["choices"][0]["delta"]
                    delta["content"] = (delta["content"].replace("HOS-C01:", "**HOS-C01:**")
                                        .replace("HOS-C02:", "fixture-placeholder:")
                                        .replace("HOS-C03:", "HOS-C02:")
                                        .replace("fixture-placeholder:", "HOS-C03:")
                                        .replace("HOS-D01: ", ""))
                return frames

            scripted["fake_frames"] = damage_response
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            projects = state / "project"
            projects.mkdir()
            with fixture["ThreadingHTTPServer"](("127.0.0.1", 0), fixture["FixtureProvider"]) as provider:
                provider.live, provider.fault, provider.requests = False, None, []
                thread = threading.Thread(target=provider.serve_forever)
                thread.start()
                try:
                    with patch.dict(run.__globals__, scripted):
                        fill = fixture["LEDGER_PROBE_FILL_WORDS"] if ledger_probe else 445000
                        result = run(NATIVE, state, projects, provider, PROFILE_512K, fill, sustained=sustained,
                                     ordered_checkpoint=ordered_checkpoint or ledger_probe,
                                     split_second_cycle_fill=split_second_cycle_fill,
                                     verbatim_ledger=ledger_probe, ledger_probe=ledger_probe,
                                     cap_fill_reasoning=cap_fill_reasoning)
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
    def test_native_short_probe_identifies_formatting_swaps_and_missing_labels(self):
        exact = self.run_native_512k(ledger_probe=True, cap_fill_reasoning=True)
        self.assertTrue(exact["passed"], exact)
        self.assertEqual(exact["qualification"], "128k-declared-format-probe")
        self.assertEqual(exact["limits"]["context"], 131072)
        self.assertEqual(exact["compaction_count"], 1)
        self.assertFalse(exact["sustained"])
        self.assertTrue(any(row.get("probe_transcript_has_original_task") for row in exact["requests"]))
        self.assertEqual(exact["fill_reasoning_budget_tokens"], 128)
        capped = [row for row in exact["requests"] if "fill_reasoning_budget_tokens" in row]
        self.assertTrue(capped)
        self.assertTrue(all(row["phase"] == "fill" and row["fill_reasoning_budget_tokens"] == 128 for row in capped))
        self.assertTrue(all(status == "literal" for status in exact["phases"][0]["recorded_checkpoint_order_labels"].values()))

        damaged = self.run_native_512k(ledger_probe=True, damage_label_pairs=True)
        self.assertFalse(damaged["passed"], damaged)
        phase = damaged["phases"][0]
        self.assertEqual(phase["recall_answer"]["status"], "exact")
        self.assertTrue(phase["gates"]["checkpoint_retains_exact_facts"])
        self.assertFalse(phase["gates"]["recorded_checkpoint_retains_order_labels"])
        self.assertFalse(phase["gates"]["recall_checkpoint_retains_order_labels"])
        statuses = {"HOS-C01": "formatting_only", "HOS-C02": "unpaired", "HOS-C03": "unpaired", "HOS-D01": "absent"}
        self.assertEqual(phase["recorded_checkpoint_order_labels"], statuses)
        self.assertEqual(phase["recall_checkpoint_order_labels"], statuses)

    @unittest.skipUnless(NATIVE, "set HOS_TEST_OPENCODE to the actual OpenCode V2 executable")
    def test_native_512k_split_retains_standalone_approval_with_checkpoint_carryover(self):
        common = {"sustained": True, "ordered_checkpoint": True, "checkpoint_carryover": True}
        original = self.run_native_512k(**common)
        split = self.run_native_512k(**common, split_second_cycle_fill=True)
        self.assertFalse(original["passed"], original)
        self.assertTrue(split["passed"], split)
        self.assertTrue(split["split_second_cycle_fill"])
        for result in (original, split):
            self.assertEqual(result["compaction_count"], 2)
            self.assertTrue(any(row.get("completion_tokens") == 16384 for row in result["requests"]))
            first, second = result["phases"]
            self.assertTrue(400000 <= first["compaction_prompt_tokens"] <= 480000)
            self.assertEqual(second["recall_answer"]["status"], "exact")
        self.assertLess(original["phases"][1]["compaction_prompt_tokens"], 400000)
        self.assertFalse(original["phases"][1]["gates"]["compaction_sources_match_cycle"])
        self.assertTrue(400000 <= split["phases"][1]["compaction_prompt_tokens"] <= 480000)
        self.assertTrue(split["phases"][1]["gates"]["compaction_sources_match_cycle"])
        for result, standalone in ((original, False), (split, True)):
            second, = [row for row in result["requests"] if row["phase"] == "compact" and row["cycle"] == 2]
            self.assertTrue(second["contains_all_facts"])
            self.assertEqual(second["contains_approval_update"], standalone)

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
