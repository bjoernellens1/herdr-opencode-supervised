"""CPU receipt checks for the installed-gateway cache smoke runner."""

import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch


FIXTURES = Path(__file__).resolve().parent / "fixtures"
with patch.object(sys, "path", [str(FIXTURES), *sys.path]):
    PROBE = runpy.run_path(str(FIXTURES / "private_opencode_managed_cache.py"))


class ManagedCacheSmoke(unittest.TestCase):
    def setUp(self):
        self.turns = [(label, f"ses_fixture{label}", 0) for label in "ABAB"]
        self.receipts = [{PROBE["DIGEST_FIELD"]: PROBE["digest"](session.encode()), "status": 200,
                          "prompt_tokens": 30, "cached_tokens": 0} for _, session, _ in self.turns]

    def test_zero_and_missing_warm_cache_are_distinct(self):
        inspect = PROBE["inspect_receipts"]
        self.assertEqual(inspect(self.receipts, self.turns)["cache_use_outcome"], "warm_reuse_zero")
        self.receipts[-1].pop("cached_tokens")
        row = inspect(self.receipts, self.turns)
        self.assertEqual(row["cache_use_outcome"], "warm_receipt_missing")
        self.assertIsNone(row["turns"][-1]["cached_tokens"])
        self.assertTrue(row["attribution_passed"])

    def test_rejects_misattribution_extra_receipt_and_conflicting_positive_cache(self):
        inspect = PROBE["inspect_receipts"]
        with self.assertRaisesRegex(RuntimeError, "exactly four"):
            inspect(self.receipts + [self.receipts[0]], self.turns)
        with self.assertRaisesRegex(RuntimeError, "exact native session"):
            inspect([self.receipts[1], *self.receipts[1:]], self.turns)
        with self.assertRaisesRegex(RuntimeError, "disagrees"):
            inspect(self.receipts, [*self.turns[:-1], (*self.turns[-1][:2], 12)])

    def test_receipt_window_excludes_old_and_other_backends(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "metrics.jsonl"
            path.write_text('{"backend":"gpu","source":"agent","status":200}\n')
            boundary = PROBE["metric_boundary"](path)
            with path.open("a") as stream:
                print(json.dumps({**self.receipts[0], "backend": "npu", "source": "agent"}), file=stream)
                print(json.dumps({**self.receipts[1], "backend": "gpu", "source": "agent", "ignored": "canary"}), file=stream)
            self.assertEqual(PROBE["receipt_rows"](path, boundary), [self.receipts[1]])
            path.rename(Path(temp) / "old.jsonl")
            path.write_text("{}\n")
            with self.assertRaisesRegex(RuntimeError, "boundary changed"):
                PROBE["receipt_rows"](path, boundary)

    def test_sustained_requires_measured_cold_progress_and_warm_agreement_for_every_turn(self):
        inspect = PROBE["inspect_receipts"]
        turns, receipts, native = [], [], []
        key = PROBE["DIGEST_FIELD"]
        for index, label in enumerate(PROBE["Q8_ORDER"]):
            session = f"ses_fixture{label}"
            cached = 0 if index < 2 else 49700
            turns.append((label, session, cached))
            receipts.append({key: PROBE["digest"](session.encode()), "status": 200,
                             "prompt_tokens": 50000, "cached_tokens": cached})
            native.append({key: receipts[-1][key], "prompt_tokens": 50000,
                           "gufo_cache_tokens": cached, "prefill": None if index >= 2 else
                           {"prompt_tokens": 50000, "cached_tokens": 0, "advances": 2, "uncached_tokens": 1400}})
        result = inspect(receipts, turns, native)
        self.assertTrue(result["sustained_passed"])
        self.assertIsNone(result["turns"][-1]["prefill"])

        with patch.dict(native[-1], gufo_cache_tokens=None):
            result = inspect(receipts, turns, native)
            self.assertFalse(result["sustained_passed"])
            self.assertIsNone(result["turns"][-1]["gufo_cache_tokens"])
        with patch.dict(native[0]["prefill"], advances=0, uncached_tokens=0):
            result = inspect(receipts, turns, native)
            self.assertFalse(result["sustained_passed"])
            self.assertEqual(result["turns"][0]["prefill"]["advances"], 0)
        with patch.dict(native[-1], gufo_cache_tokens=49701):
            with self.assertRaisesRegex(RuntimeError, "Gufo cache count disagrees"):
                inspect(receipts, turns, native)
        with patch.dict(receipts[0], prompt_tokens=2000), patch.dict(native[0], prompt_tokens=2000):
            with self.assertRaisesRegex(RuntimeError, "measured prompt depth"):
                inspect(receipts, turns, native)
