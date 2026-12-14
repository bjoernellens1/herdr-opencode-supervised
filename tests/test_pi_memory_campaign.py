"""Verify the frozen local memory benchmark envelope without inference."""

import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch
import uuid


ROOT = Path(__file__).resolve().parents[1]
CAMPAIGN = runpy.run_path(str(ROOT / "docs/bench/pi-memory-campaign.py"))
SESSION = "019b0000-0000-7000-8000-000000000001"


class PiMemoryCampaignTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.out = Path(scratch.name).resolve() / "campaign"
        with patch.dict(CAMPAIGN["prepare"].__globals__, package_pin=lambda _: ({"pi_version": "fixture"}, b"")):
            prepared = CAMPAIGN["prepare"](self.out, Path("/unused"))
        self.digest = prepared["manifest_sha256"]
        self.manifest, _ = CAMPAIGN["schedule"](self.out, self.digest)

    def seal(self, pair, arm, *, reason="stop", session=None, continuation_sha256=None):
        name = CAMPAIGN["slot_id"](pair, arm)
        pending = self.out / "runs" / f".pending-{name}"
        pending.mkdir()
        for path in ("native.jsonl", "native.stderr", "requests.json", "session.jsonl"):
            (pending / path).write_bytes(b"fixture")
        rubric = json.loads((self.out / "checks" / f"{pair['task']}.json").read_bytes())
        answer = {}
        for key, check in rubric["claims"].items():
            lines = CAMPAIGN["frozen"].source_lines(ROOT, check["path"])
            line = next(i for i, body in enumerate(lines, 1) if check["anchor"] in body)
            answer[key] = {"value": check["value"], "line": line, "path": check["path"]}
        (pending / "result").write_text(json.dumps(answer))
        CAMPAIGN["seal_turn"](pending, self.out, pair, arm, self.digest,
                              {"prompt_tokens": 40, "cached_tokens": 0, "generated_tokens": 7},
                              0.1, session or str(uuid.uuid4()), ["fixture-request"], reason,
                              continuation_sha256=continuation_sha256)
        return pending

    def test_schedule_counterbalances_pairs_and_refuses_changed_retrieval(self):
        pairs = self.manifest["pairs"]
        self.assertEqual(len(pairs), 20)
        self.assertEqual(pairs[0]["order"], ["baseline", "memory"])
        self.assertEqual(pairs[1]["order"], ["memory", "baseline"])
        artifact = self.out / "memory" / f"{pairs[0]['task']}.txt"
        artifact.write_bytes(artifact.read_bytes() + b"unapproved")
        with self.assertRaisesRegex(RuntimeError, "retrieval packet changed"):
            CAMPAIGN["schedule"](self.out, self.digest)

    def test_bare_json_opt_in_pins_the_same_instruction_in_both_arms(self):
        separate = self.out.with_name("bare-json")
        with patch.dict(CAMPAIGN["prepare"].__globals__, package_pin=lambda _: ({"pi_version": "fixture"}, b"")):
            prepared = CAMPAIGN["prepare"](separate, Path("/unused"), bare_json=True)
        manifest, protocol = CAMPAIGN["schedule"](separate, prepared["manifest_sha256"])
        self.assertNotEqual(prepared["manifest_sha256"], self.digest)
        self.assertEqual(manifest["pairs"], self.manifest["pairs"])
        common = CAMPAIGN["common_context"](True)
        self.assertTrue(protocol["bare_json"])
        self.assertIn("Do not wrap it in Markdown fences", common)
        self.assertEqual(protocol["retrieval"]["baseline_sha256"], CAMPAIGN["sha"](common.encode()))
        for task in manifest["pairs"]:
            self.assertTrue((separate / "memory" / f"{task['task']}.txt").read_text().startswith(common))

    def test_resume_publishes_sealed_slot_and_preserves_partial_attempt(self):
        pair = self.manifest["pairs"][0]
        baseline = self.seal(pair, "baseline")
        slots, runs, grades = CAMPAIGN["ledger"](self.out, self.manifest, self.digest)
        self.assertFalse(baseline.exists())
        self.assertEqual((len(runs), len(grades), slots[0][1]), (1, 1, "memory"))
        partial = self.out / "runs" / f".pending-{pair['task']}-memory"
        partial.mkdir()
        (partial / "native.jsonl").write_bytes(b"interrupted")
        with self.assertRaisesRegex(RuntimeError, "--retry-incomplete"):
            CAMPAIGN["ledger"](self.out, self.manifest, self.digest)
        slots, runs, _ = CAMPAIGN["ledger"](self.out, self.manifest, self.digest, retry=True)
        self.assertEqual((len(runs), slots[0][1]), (1, "memory"))
        retained, = (self.out / "interrupted").iterdir()
        self.assertEqual((retained / "native.jsonl").read_bytes(), b"interrupted")

    def test_a_truncated_native_answer_stays_a_reject_with_usage(self):
        pair = self.manifest["pairs"][0]
        self.seal(pair, "baseline", reason="length")
        _, runs, grades = CAMPAIGN["ledger"](self.out, self.manifest, self.digest)
        self.assertEqual(runs[0]["native_finish_reason"], "length")
        self.assertFalse(grades[0]["accepted"])
        self.assertEqual((runs[0]["input_total"], runs[0]["output"], grades[0]["evidence_correct"]), (40, 7, 2))
        self.assertIsNone(runs[0]["cache_write"])

    def test_scoring_refuses_a_mixed_native_session(self):
        pair = self.manifest["pairs"][0]
        self.seal(pair, "baseline", session="same")
        CAMPAIGN["ledger"](self.out, self.manifest, self.digest)
        self.seal(pair, "memory", session="same")
        with self.assertRaisesRegex(RuntimeError, "session is reused"):
            CAMPAIGN["ledger"](self.out, self.manifest, self.digest)

    def capped_evidence(self, stage, *, final_error=None):
        successful = {"role": "assistant", "api": "openai-completions", "provider": "hos",
                      "model": CAMPAIGN["MODEL"], "stopReason": "toolUse", "content": [{"type": "toolCall"}]}
        rejected = dict(successful, stopReason="error", content=[],
                        errorMessage=final_error or "429 " + CAMPAIGN["CAP_HTTP_MESSAGE"])
        records = [{"status": 200, "request_id": f"r{i}", "complete": True,
                    "usage": {"prompt_tokens": 40, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 0}}}
                   for i in range(CAMPAIGN["STEPS"])]
        header = {"type": "session", "id": SESSION, "cwd": "/work", "timestamp": "2026-12-14T12:00:00Z"}
        rows = [header, *({"type": "message_end", "message": message}
                         for message in [successful] * len(records) + [rejected]),
                {"type": "agent_end", "willRetry": False, "messages": [rejected]},
                {"type": "agent_settled", "aborted": False}]
        (stage / "native.jsonl").write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        refusals = [CAMPAIGN["CAP_REFUSAL"]]
        CAMPAIGN["write"](stage / "requests.json", {"exit_status": 0, "wall_s": 12.5,
                                                     "records": records, "refusals": refusals})
        return records, refusals

    def test_exact_native_cap_seals_binary_rejection_and_preserves_measured_usage(self):
        pair = self.manifest["pairs"][0]
        slot = CAMPAIGN["slot_id"](pair, "baseline")
        stage = self.out / "runs" / f".pending-{slot}"
        stage.mkdir()
        records, refusals = self.capped_evidence(stage)
        result, reason = CAMPAIGN["native_result"](stage, 0, records, refusals, SESSION)
        self.assertEqual((result, reason), (b"", CAMPAIGN["CAP_FINISH"]))
        (stage / "result").write_bytes(result)
        (stage / "native.stderr").touch()
        (stage / "session.jsonl").write_text(json.dumps({"type": "session", "id": SESSION}) + "\n")
        CAMPAIGN["seal_turn"](stage, self.out, pair, "baseline", self.digest, CAMPAIGN["measured_requests"](records),
                              12.5, SESSION, [item["request_id"] for item in records], reason, invocation="owned-gufo")
        slots, rows, grades = CAMPAIGN["ledger"](self.out, self.manifest, self.digest)
        self.assertFalse(grades[0]["accepted"])
        self.assertEqual((rows[0]["native_session"], rows[0]["gufo_invocation"], rows[0]["native_finish_reason"]),
                         (SESSION, "owned-gufo", CAMPAIGN["CAP_FINISH"]))
        self.assertEqual((rows[0]["input_total"], rows[0]["output"], len(rows[0]["request_ids"])), (480, 84, 12))
        self.assertEqual(slots[0], (pair, "memory"))

    def test_transport_refusals_and_wrong_native_provenance_cannot_be_scored_as_caps(self):
        stage = self.out / "pending"
        stage.mkdir()
        records, refusals = self.capped_evidence(stage)
        for exit_status, current, failures, session in (
                ("timeout", records, refusals, SESSION), (0, records[:-1], refusals, SESSION),
                (0, records, refusals + ["provider shape changed"], SESSION),
                (0, records, refusals, "019b0000-0000-7000-8000-000000000002")):
            with self.subTest(exit=exit_status, failures=failures, session=session), self.assertRaises(RuntimeError):
                CAMPAIGN["native_result"](stage, exit_status, current, failures, session)
        (stage / "requests.json").unlink()
        self.capped_evidence(stage, final_error="429 an upstream limit")
        with self.assertRaisesRegex(RuntimeError, "exact local request bound"):
            CAMPAIGN["native_result"](stage, 0, records, refusals, SESSION)
        with self.assertRaisesRegex(RuntimeError, "failed reserved provider response"):
            CAMPAIGN["measured_requests"](records[:-1] + [dict(records[-1], status=429)])
        with self.assertRaisesRegex(RuntimeError, "failed reserved provider response"):
            CAMPAIGN["measured_requests"](records[:-1] + [dict(records[-1], complete=False)])

    def test_explicit_continuation_keeps_original_prefix_and_pins_each_new_seal(self):
        original = self.out.with_name("legacy")
        suffix = self.out.with_name("suffix")
        earlier = dict(CAMPAIGN["implementation_pins"](),
                       **{CAMPAIGN["DRIVER"]: CAMPAIGN["PREVIOUS_DRIVER_SHA256"]})
        with patch.dict(CAMPAIGN["prepare"].__globals__, package_pin=lambda _: ({"pi_version": "fixture"}, b""),
                        implementation_pins=lambda: earlier):
            self.digest = CAMPAIGN["prepare"](original, Path("/unused"), bare_json=True)["manifest_sha256"]
        self.out = original
        self.manifest, _ = CAMPAIGN["schedule"](original, self.digest, previous_driver=True)
        (original / "campaign.lock").touch()
        pair = self.manifest["pairs"][0]
        baseline = self.seal(pair, "baseline")
        baseline = baseline.rename(original / "runs" / CAMPAIGN["slot_id"](pair, "baseline"))
        capped = original / "runs" / f".pending-{CAMPAIGN['slot_id'](pair, 'memory')}"
        capped.mkdir()
        self.capped_evidence(capped)
        original_bytes = {path.relative_to(original): path.read_bytes() for path in original.rglob("*") if path.is_file()}
        incompatible = dict(CAMPAIGN["implementation_pins"](), **{"scripts/gpu-server": "0" * 64})
        with patch.dict(CAMPAIGN["prepare"].__globals__, implementation_pins=lambda: incompatible):
            with self.assertRaisesRegex(RuntimeError, "frozen benchmark implementation changed"):
                CAMPAIGN["prepare_continuation"](original, suffix, self.digest)
        self.assertFalse(suffix.exists())
        prepared = CAMPAIGN["prepare_continuation"](original, suffix, self.digest)
        self.assertEqual((prepared["original_sealed_turns"], prepared["remaining_turns"]), (1, 39))
        cap, = prepared["historical_unscored_request_caps"]
        self.assertEqual((cap["slot"], cap["native_requests"], cap["input_total"]),
                         (CAMPAIGN["slot_id"](pair, "memory"), 12, 480))
        self.assertEqual({path.relative_to(original): path.read_bytes() for path in original.rglob("*") if path.is_file()},
                         original_bytes)
        self.assertEqual((suffix / baseline.relative_to(original) / "seal.json").read_bytes(),
                         (baseline / "seal.json").read_bytes())
        with self.assertRaisesRegex(RuntimeError, "frozen benchmark implementation changed"):
            CAMPAIGN["schedule"](suffix, self.digest)
        with self.assertRaisesRegex(RuntimeError, "continuation record changed"):
            CAMPAIGN["read_continuation"](suffix, self.digest, "0" * 64)
        pin = prepared["continuation_sha256"]
        continuation = CAMPAIGN["read_continuation"](suffix, self.digest, pin)
        slots, rows, _ = CAMPAIGN["ledger"](suffix, self.manifest, self.digest, continuation=continuation)
        self.assertEqual((slots[0], len(rows)), ((pair, "memory"), 1))
        self.out = suffix
        self.seal(pair, "memory", continuation_sha256=pin)
        slots, rows, _ = CAMPAIGN["ledger"](suffix, self.manifest, self.digest, continuation=continuation)
        self.assertEqual((slots[0][0], len(rows)), (self.manifest["pairs"][1], 2))
        with self.assertRaisesRegex(RuntimeError, "sealed native run changed"):
            CAMPAIGN["ledger"](suffix, self.manifest, self.digest)
        (suffix / baseline.relative_to(original) / "seal.json").write_bytes(b"modified")
        with self.assertRaisesRegex(RuntimeError, "original sealed prefix changed"):
            CAMPAIGN["ledger"](suffix, self.manifest, self.digest, continuation=continuation)


if __name__ == "__main__":
    unittest.main()
