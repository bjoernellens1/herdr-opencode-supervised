"""Offline ingest checks with synthetic native receipts and measured metadata."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


EVALUATOR = Path(__file__).resolve().parents[1] / "scripts" / "hos-context-eval"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


class CodexUsageIngest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.prompt = b"Read the synthetic HOS fixture.\n"
        self.final = '{"finding":"Only the synthetic receipt was inspected."}'
        self.result = self.final.encode() + b"\n"
        self.spec = {"task": "fixture-0", "replicate": 1, "supervisor": "codex-fixture", "model": "model-fixture",
                     "revision": "a" * 40, "cold_or_warm": "cold"}
        pairs = [dict(self.spec, task=f"fixture-{number}", prompt_sha256=sha256(self.prompt),
                      acceptance_sha256="c" * 64, evidence_total=1, order=["baseline", "memory"]) for number in range(20)]
        self.manifest = json.dumps({"schema_version": 1, "protocol_sha256": "d" * 64,
                                    "arms": ["baseline", "memory"], "pairs": pairs}).encode()
        self.metadata = dict(self.spec, run_id="fixture-0-memory", arm="memory", position=2, wall_s=2.375,
                             retries=0, manual_handover_tokens=0, exit_code=0)
        self.usage = {"input_tokens": 100, "cached_input_tokens": 40, "cache_write_input_tokens": 20,
                      "output_tokens": 10, "reasoning_output_tokens": 5}

    def events(self, usage):
        return [{"type": "thread.started", "thread_id": "synthetic-thread"}, {"type": "turn.started"},
                {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "phase": "commentary",
                                                     "text": "Synthetic progress."}},
                {"type": "item.completed", "item": {"id": "item_2", "type": "agent_message", "phase": "final_answer",
                                                     "text": self.final}},
                {"type": "turn.completed", "usage": usage}]

    def encoded(self, events):
        return ("\n".join(map(json.dumps, events)) + "\n").encode()

    def ingest(self, *, receipt=None, metadata=None, prompt=None, result=None, manifest_digest=None):
        if receipt is None:
            receipt = self.encoded(self.events(self.usage))
        capture = {**self.metadata, "receipt_sha256": sha256(receipt), **(metadata or {})}
        files = {"receipt": receipt, "capture": json.dumps(capture).encode(), "campaign": self.manifest,
                 "prompt": self.prompt if prompt is None else prompt, "result": self.result if result is None else result}
        for name, value in files.items():
            (self.root / name).write_bytes(value)
        return subprocess.run([sys.executable, EVALUATOR, self.root / "receipt", "--ingest-codex", self.root / "capture",
                               "--campaign", self.root / "campaign", "--campaign-sha256",
                               manifest_digest or sha256(self.manifest), "--prompt", self.root / "prompt",
                               "--result", self.root / "result"], capture_output=True, text=True, timeout=5)

    def refuse(self, expected, **kwargs):
        response = self.ingest(**kwargs)
        self.assertEqual(response.returncode, 1, response.stderr)
        self.assertEqual(response.stdout, "")
        self.assertIn(expected, response.stderr)
        self.assertNotIn(self.final, response.stderr)

    def test_exact_native_buckets_and_artifact_identity(self):
        receipt = self.encoded(self.events(self.usage))
        response = self.ingest(receipt=receipt)
        self.assertEqual(response.returncode, 0, response.stderr)
        row = json.loads(response.stdout)
        self.assertEqual({key: row[key] for key in self.spec}, self.spec)
        self.assertEqual((row["input_uncached"], row["cache_read"], row["cache_write"], row["output"]), (40, 40, 20, 10))
        self.assertEqual(row["input_total"], 100)
        self.assertEqual(row["wall_s"], 2.375)
        self.assertEqual(row["position"], 2)
        self.assertEqual(row["result_sha256"], sha256(self.result))
        self.assertEqual(row["prompt_sha256"], sha256(self.prompt))
        self.assertEqual(row["usage_source"], f"codex-exec-json:sha256:{sha256(receipt)}#line=5")
        self.assertFalse({"accepted", "evidence_correct", "evidence_total"} & row.keys())
        explicit_zero_write = self.encoded(self.events(dict(self.usage, cache_write_input_tokens=0)))
        self.assertEqual(json.loads(self.ingest(receipt=explicit_zero_write).stdout)["cache_write"], 0)

    def test_unknown_impossible_or_duplicate_usage_produces_no_row(self):
        cases = [(dict(self.usage, cache_write_input_tokens=None), "cache-write counter"),
                 (dict(self.usage, cached_input_tokens=None), "unknown"),
                 (dict(self.usage, output_tokens=True), "unknown"),
                 (dict(self.usage, cached_input_tokens=-1), "unknown"),
                 (dict(self.usage, cached_input_tokens=90), "inconsistent"),
                 (dict(self.usage, input_tokens=0, cached_input_tokens=0, cache_write_input_tokens=0), "inconsistent"),
                 (dict(self.usage, reasoning_output_tokens=11), "reasoning")]
        for usage, error in cases:
            with self.subTest(usage=usage):
                self.refuse(error, receipt=self.encoded(self.events(usage)))
        events = self.events(self.usage)
        self.refuse("one usage receipt", receipt=self.encoded([*events, events[-1]]))
        duplicated = self.encoded(events).replace(b'"input_tokens": 100', b'"input_tokens": 100, "input_tokens": 101')
        self.refuse("duplicate Codex receipt field", receipt=duplicated)
        self.refuse("Malformed", receipt=self.encoded(events) + b"{\n")
        self.refuse("successful Codex turn", receipt=self.encoded([*events[:-1], {"type": "turn.failed"}]))
        self.refuse("ordered native final message", receipt=self.encoded([*events[:3], events[-1]]))

    def test_legacy_write_omission_preserves_exact_totals_and_unknown_split(self):
        legacy = self.encoded(self.events({"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 10}))
        ingested = self.ingest(receipt=legacy)
        self.assertEqual(ingested.returncode, 0, ingested.stderr)
        unknown = json.loads(ingested.stdout)
        self.assertEqual((unknown["input_total"], unknown["cache_read"], unknown["output"]), (100, 40, 10))
        self.assertIsNone(unknown["input_uncached"])
        self.assertIsNone(unknown["cache_write"])
        known = json.loads(self.ingest().stdout)
        runs = []
        for task, memory in (("fixture-0", unknown), ("fixture-1", known)):
            baseline = dict(known, task=task, arm="baseline", input_total=120, input_uncached=60)
            runs.extend(dict(row, accepted=True, evidence_total=1, evidence_correct=1)
                        for row in (baseline, dict(memory, task=task)))
        path = self.root / "rows.jsonl"
        path.write_bytes(self.encoded(runs))
        result = subprocess.run([sys.executable, EVALUATOR, path], capture_output=True, check=True, text=True, timeout=5)
        report = json.loads(result.stdout)["strata"][0]["arms"]["memory"]
        self.assertEqual((report["input_total"], report["cache_read"], report["cloud_tokens_total"]), (200, 80, 220))
        self.assertEqual(report["cloud_tokens_per_accepted"], 110)
        self.assertAlmostEqual(report["relative_cloud_token_reduction_pct"], 100 * (1 - 220 / 260))
        self.assertIsNone(report["input_uncached"])
        self.assertIsNone(report["cache_write"])
        for update in ({"input_total": 39}, {"input_total": None}, {"cache_write": 0}):
            with self.subTest(update=update):
                path.write_bytes(self.encoded([runs[0], {**runs[1], **update}, *runs[2:]]))
                bad = subprocess.run([sys.executable, EVALUATOR, path], capture_output=True, text=True, timeout=5)
                self.assertEqual(bad.returncode, 1, bad.stderr)
                self.assertIn("Unknown cache writes require", bad.stderr)
        path.write_bytes(self.encoded([{**runs[0], "input_total": 121}, *runs[1:]]))
        bad = subprocess.run([sys.executable, EVALUATOR, path], capture_output=True, text=True, timeout=5)
        self.assertEqual(bad.returncode, 1, bad.stderr)
        self.assertIn("differs from its reported buckets", bad.stderr)

    def test_cumulative_native_receipt_is_not_scored_as_warm_turn(self):
        campaign = json.loads(self.manifest)
        campaign["pairs"][0]["cold_or_warm"] = "warm"
        self.manifest = json.dumps(campaign).encode()
        self.refuse("cumulative thread totals", metadata={"cold_or_warm": "warm"})

    def test_metadata_and_artifacts_must_match_frozen_run(self):
        self.refuse("Campaign digest", manifest_digest="0" * 64)
        self.refuse("frozen prompt", prompt=b"Changed prompt.\n")
        self.refuse("arm order", metadata={"position": 1})
        self.refuse("frozen campaign run", metadata={"model": "other-model"})
        self.refuse("exact receipt", metadata={"receipt_sha256": "0" * 64})
        self.refuse("successful process", metadata={"exit_code": 1})
        self.refuse("native final message", result=b"Unrelated result.\n")
        for measurement in (None, float("nan"), float("inf"), 0.0, False):
            with self.subTest(measurement=measurement):
                self.refuse("elapsed time", metadata={"wall_s": measurement})
        self.refuse("unknown is not zero", metadata={"manual_handover_tokens": None})
        self.refuse("recorded identities", metadata={"accepted": True})
