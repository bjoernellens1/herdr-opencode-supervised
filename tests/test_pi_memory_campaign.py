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


class PiMemoryCampaignTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.out = Path(scratch.name).resolve() / "campaign"
        with patch.dict(CAMPAIGN["prepare"].__globals__, package_pin=lambda _: ({"pi_version": "fixture"}, b"")):
            prepared = CAMPAIGN["prepare"](self.out, Path("/unused"))
        self.digest = prepared["manifest_sha256"]
        self.manifest, _ = CAMPAIGN["schedule"](self.out, self.digest)

    def seal(self, pair, arm, *, reason="stop", session=None):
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
                              0.1, session or str(uuid.uuid4()), ["fixture-request"], reason)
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


if __name__ == "__main__":
    unittest.main()
