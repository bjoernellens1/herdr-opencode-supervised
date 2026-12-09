import argparse
import contextlib
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_models", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)

class Models(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("STATE", "CONFIG", "LOGS"):
            self.addCleanup(setattr, hos, name, getattr(hos, name))
        hos.STATE, hos.CONFIG, hos.LOGS = self.root / "locks", self.root, self.root / "logs"
        self.gufo, self.flm, self.nas = self.root / "gufo", self.root / "flm", self.root / "nas"
        self.env = {"GUFO_MODEL_DIR": str(self.gufo), "FLM_MODEL_DIR": str(self.flm),
                    "HOS_MODEL_ARCHIVE": str(self.nas), "GUFO_MODEL_REL": "Daily/m-00001.gguf",
                    "HOS_DAILY_MODELS": "flm/Keep-NPU2"}
        self.make(self.gufo / "Daily", 3)
        self.make(self.flm / "Keep-NPU2", 2)
        self.make(self.flm / "Old-NPU2", 2)
        self.nas.mkdir()
        patcher = patch.object(hos, "assert_off")
        patcher.start(); self.addCleanup(patcher.stop)

    def make(self, path, files):
        path.mkdir(parents=True)
        for i in range(files):
            (path / f"w{i}.bin").write_bytes(os.urandom(1000 + i))

    def age(self, path, days):
        t = time.time() - days * 86400
        for f in path.rglob("*"):
            os.utime(f, (t, t))

    def test_archive_leaves_symlink_and_restore_brings_back(self):
        hos.archive_model("flm/Old-NPU2", self.env)
        link = self.flm / "Old-NPU2"
        self.assertTrue(link.is_symlink())
        self.assertEqual(Path(os.readlink(link)), self.nas / "flm/Old-NPU2")
        self.assertEqual(len(list(link.iterdir())), 2)  # still readable through the link
        self.assertFalse((self.flm / "Old-NPU2.hos-old").exists())
        hos.archive_model("flm/Old-NPU2", self.env)  # idempotent
        hos.restore_model("flm/Old-NPU2", self.env)
        self.assertTrue(link.is_dir() and not link.is_symlink())
        self.assertEqual(len(list(link.iterdir())), 2)
        self.assertTrue((self.nas / "flm/Old-NPU2").is_dir())  # NAS copy kept

    def test_daily_models_stay_local_unless_forced(self):
        for model in ("gufo/Daily", "flm/Keep-NPU2"):
            with self.assertRaises(ValueError):
                hos.archive_model(model, self.env)
        hos.archive_model("flm/Keep-NPU2", self.env, force=True)
        self.assertTrue((self.flm / "Keep-NPU2").is_symlink())

    def test_tier_archives_only_unused_non_daily(self):
        self.age(self.flm / "Old-NPU2", 30)
        self.age(self.flm / "Keep-NPU2", 30)
        self.age(self.gufo / "Daily", 30)
        self.make(self.flm / "Fresh-NPU2", 1)
        hos.tier_models(14, env=self.env)
        self.assertTrue((self.flm / "Old-NPU2").is_symlink())
        for path in (self.flm / "Keep-NPU2", self.flm / "Fresh-NPU2", self.gufo / "Daily"):
            self.assertFalse(path.is_symlink(), path)

    def test_metadata_reads_do_not_count_as_use(self):
        old = self.flm / "Old-NPU2"
        (old / "weights.q4nx").write_bytes(b"\0" * (hos.WEIGHT_MIN_BYTES + 1))
        (old / "config.json").write_text("{}")
        self.age(old, 30)
        os.utime(old / "config.json")  # e.g. `flm list` read the config today
        hos.tier_models(14, env=self.env)
        self.assertTrue(old.is_symlink())

    def test_tier_dry_run_changes_nothing(self):
        self.age(self.flm / "Old-NPU2", 30)
        hos.tier_models(14, dry_run=True, env=self.env)
        self.assertFalse((self.flm / "Old-NPU2").is_symlink())

    def test_archive_refused_while_accelerator_lease_held(self):
        with contextlib.ExitStack() as stack:
            hos.acquire(stack, ["npu"])
            with self.assertRaises(hos.Busy):
                hos.archive_model("flm/Old-NPU2", self.env)
        self.assertFalse((self.flm / "Old-NPU2").is_symlink())

    def test_archive_requires_configured_nas(self):
        env = dict(self.env, HOS_MODEL_ARCHIVE="")
        with self.assertRaises(ValueError):
            hos.archive_model("flm/Old-NPU2", env)

    def test_unreachable_nas_moves_nothing(self):
        env = dict(self.env, HOS_MODEL_ARCHIVE=str(self.root / "unmounted"))
        self.age(self.flm / "Old-NPU2", 30)
        for call in (lambda: hos.archive_model("flm/Old-NPU2", env), lambda: hos.tier_models(14, env=env)):
            with self.assertRaises(RuntimeError):
                call()
        self.assertTrue((self.flm / "Old-NPU2").is_dir() and not (self.flm / "Old-NPU2").is_symlink())
        self.assertFalse((self.root / "unmounted").exists())

    def test_rejects_bad_model_names(self):
        for bad in ("Old-NPU2", "other/Old-NPU2", "flm/../x", "flm/.hidden"):
            with self.assertRaises(ValueError):
                hos.archive_model(bad, self.env)

    def test_archived_gpu_model_blocks_worker_start(self):
        hos.archive_model("gufo/Daily", self.env, force=True)
        with patch.object(hos, "host_env", return_value=self.env):
            with self.assertRaises(RuntimeError):
                hos.require_local_gpu_model()

class NpuProfiles(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("STATE", "CONFIG", "LOGS"):
            self.addCleanup(setattr, hos, name, getattr(hos, name))
        hos.STATE, hos.CONFIG, hos.LOGS = self.root / "locks", self.root, self.root / "logs"

    def test_select_writes_only_known_models(self):
        hos.select_npu_model("qwen4:35b-a3b")
        self.assertEqual((self.root / "locks/npu.env").read_text(), "FLM_MODEL=qwen4:35b-a3b\nFLM_CTX=131072\n")
        with self.assertRaises(ValueError):
            hos.select_npu_model("evil; rm -rf /")

    def test_worker_runs_selected_profile(self):
        (self.root / ".git").write_text("gitdir: fake")
        task = self.root / "task.md"; task.write_text("test")
        args = argparse.Namespace(worktree=str(self.root), task=str(task), backend="npu", role="explorer",
                                  timeout=10, opencode=None, npu_profile="quality")
        seen = {}
        def run(argv, **kwargs):
            seen["argv"] = argv
            Path(kwargs["stdout"].name).write_text("")
            return 0
        with patch.object(hos, "git", return_value=str(self.root)), \
             patch.object(hos, "require_opencode_v2", return_value="2.0.0"), \
             patch.object(hos, "stop"), patch.object(hos, "assert_off"), patch.object(hos, "ctl"), \
             patch.object(hos, "mem_available_gib", return_value=100.0), \
             patch.object(hos, "ready") as ready, patch.object(hos, "run_child", side_effect=run):
            self.assertEqual(hos.worker(args), 0)
        ready.assert_called_once_with("npu", "qwen4:35b-a3b")
        self.assertIn("hos-npu/quality", seen["argv"])
        self.assertIn("FLM_MODEL=qwen4:35b-a3b", (self.root / "locks/npu.env").read_text())

    def test_profiles_match_opencode_config(self):
        import json
        cfg = json.loads((Path(__file__).resolve().parents[1] / "config/opencode.json").read_text())
        models = cfg["providers"]["hos-npu"]["models"]
        self.assertEqual(set(models), set(hos.NPU_PROFILES))
        for profile, tag in hos.NPU_PROFILES.items():
            self.assertEqual(models[profile]["modelID"], tag)

if __name__ == "__main__":
    unittest.main()
