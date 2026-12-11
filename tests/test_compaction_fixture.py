import fcntl
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


FIXTURE = Path(__file__).resolve().parents[1] / "scripts" / "hos-bench-compaction"
NATIVE = os.environ.get("HOS_TEST_OPENCODE")


class FixtureQualification(unittest.TestCase):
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
