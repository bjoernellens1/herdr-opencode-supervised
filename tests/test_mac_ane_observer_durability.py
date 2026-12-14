"""Verify the Mac observer fixture's durable admission without using Core ML."""

import hashlib
import json
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
DRIVER = runpy.run_path(str(ROOT / "docs/bench/mac-ane-observer-durability.py"))
NAMESPACE = DRIVER["observe"].__globals__
SMOKE = NAMESPACE["SMOKE"]
SMOKE_NAMESPACE = SMOKE["managed_admission"].__wrapped__.__globals__


class MacAneObserverDurabilityTest(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        directory = Path(private.name).resolve()
        self.lease = directory / "native-mac-accelerator.lease"
        runner = directory / "runner"
        data = b"fixture runner bytes"
        runner.write_bytes(data)
        self.args = SimpleNamespace(
            state=directory / "state", runner=runner, runner_sha256=hashlib.sha256(data).hexdigest(),
            model_dir=directory / "unavailable-model", tokenizer_dir=directory / "unavailable-tokenizer",
        )
        self.pins = json.loads(SMOKE["PINS"].read_text())

    def write_native_receipt(self, args, admission):
        self.assertTrue(self.lease.is_dir())
        self.assertFalse(admission.child_unresolved())
        args.evidence_dir.mkdir(mode=0o700)
        receipt = {"accepted": True, "child_started": True, "child_reaped": True, "child_exit": 0, "child_pid": 147,
                   "runner_sha256": self.args.runner_sha256, "result": {"answer": "LIME"},
                   "runtime_source_pin": self.pins["runtime"]["revision"], "model": self.pins["model"]["revision"],
                   "tokenizer": self.pins["tokenizer"]["revision"], "ane_placement": "unverified"}
        NAMESPACE["ADAPTER"]["write_json"](args.evidence_dir / "receipt.json", receipt, durable=True)

    def test_deferral_restart_delivery_and_duplicate_use_one_guarded_invocation(self):
        native = Mock(side_effect=self.write_native_receipt)
        with patch.dict(SMOKE_NAMESPACE, benchmark_lease=lambda: self.lease, require_normal_pressure=lambda: None), \
                patch.dict(SMOKE, benchmark_lease=lambda: self.lease, smoke_with_admission=native), \
                patch.dict(NAMESPACE, worker=DRIVER["observe"]):
            receipt = DRIVER["proof"](self.args)
        native.assert_called_once()
        self.assertTrue(receipt["accepted"])
        self.assertEqual(receipt["deferred"]["reason"], "accelerator_busy")
        self.assertEqual([receipt[name]["status"] for name in ("deferred", "delivered", "duplicate")],
                         ["deferred", "delivered", "duplicate"])
        self.assertEqual(receipt["delivered"]["receipt"], receipt["duplicate"]["receipt"])
        self.assertFalse(self.lease.exists())
        self.assertEqual(receipt, json.loads((self.args.state / "result.json").read_bytes()))

    def test_busy_or_duplicate_never_resolves_runner_or_stages_model(self):
        event = DRIVER["new_event"](self.args.state)
        unavailable = SimpleNamespace(**{**vars(self.args), "runner": self.args.state / "unavailable-runner"})
        native = Mock(side_effect=self.write_native_receipt)
        with patch.dict(SMOKE_NAMESPACE, benchmark_lease=lambda: self.lease, require_normal_pressure=lambda: None), \
                patch.dict(SMOKE, smoke_with_admission=native):
            with SMOKE["accelerator_lease"]():
                busy = DRIVER["observe"](unavailable, event)
                self.assertEqual((busy["status"], busy["reason"]), ("deferred", "accelerator_busy"))
                native.assert_not_called()
                self.assertFalse((self.args.state / "native").exists())
            delivered = DRIVER["observe"](self.args, event)
            with SMOKE["accelerator_lease"](), patch.dict(SMOKE, managed_admission=Mock(side_effect=AssertionError)):
                duplicate = DRIVER["observe"](unavailable, event)
        self.assertEqual(duplicate["status"], "duplicate")
        self.assertEqual(duplicate["receipt"], delivered["receipt"])
        native.assert_called_once()
        self.assertFalse(self.lease.exists())

    def test_unresolved_delivery_stays_blocked_after_restart(self):
        event = DRIVER["new_event"](self.args.state)
        native = Mock(side_effect=ValueError("native outcome unknown"))
        with patch.dict(SMOKE_NAMESPACE, benchmark_lease=lambda: self.lease, require_normal_pressure=lambda: None), \
                patch.dict(SMOKE, smoke_with_admission=native):
            with self.assertRaisesRegex(ValueError, "native outcome unknown"):
                DRIVER["observe"](self.args, event)
            with patch.dict(SMOKE, managed_admission=Mock(side_effect=AssertionError)):
                restarted = DRIVER["observe"](self.args, event)
        self.assertEqual(restarted["status"], "blocked")
        native.assert_called_once()
        self.assertFalse(self.lease.exists())
        with DRIVER["ledger"](self.args.state) as db:
            row = db.execute("SELECT state, receipt FROM observation WHERE id=?", (event,)).fetchone()
            self.assertEqual(tuple(row), ("submitted", None))


if __name__ == "__main__":
    unittest.main()
