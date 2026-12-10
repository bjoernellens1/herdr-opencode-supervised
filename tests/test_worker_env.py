import argparse
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_env", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)

class WorkerEnv(unittest.TestCase):
    def test_accelerators_hidden_and_secrets_removed(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for name in ("STATE", "CONFIG", "LOGS"):
            self.addCleanup(setattr, hos, name, getattr(hos, name))
        hos.STATE, hos.CONFIG, hos.LOGS = root / "locks", root, root / "logs"
        (root / ".git").write_text("gitdir: fake")
        task = root / "task.md"
        task.write_text("test")
        args = argparse.Namespace(worktree=str(root), task=str(task), backend="gpu", role="implementer",
                                  timeout=10, opencode=None, npu_profile=None)
        seen = {}
        def run(argv, **kwargs):
            seen["env"] = kwargs["env"]
            Path(kwargs["stdout"].name).write_text("")
            return 0
        host = {"HIP_VISIBLE_DEVICES": "0", "CUDA_VISIBLE_DEVICES": "0", "OPENAI_API_KEY": "x"}
        with patch.dict(os.environ, host), patch.object(hos, "git", return_value=str(root)), \
             patch.object(hos, "require_opencode_v2", return_value="2.5.0"), \
             patch.object(hos, "require_local_gpu_model"), \
             patch.object(hos, "stop"), patch.object(hos, "assert_off"), patch.object(hos, "ctl"), \
             patch.object(hos, "ready"), patch.object(hos, "mem_available_gib", return_value=100.0), \
             patch.object(hos, "run_child", side_effect=run):
            self.assertEqual(hos.worker(args), 0)
            # only the child's copy changes; a later `hos experiment` in this process still sees the GPU
            self.assertEqual(os.environ["HIP_VISIBLE_DEVICES"], "0")
        env = seen["env"]
        for key in ("HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES", "GPU_DEVICE_ORDINAL"):
            self.assertEqual(env[key], "-1", key)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertEqual(env["CARGO_NET_OFFLINE"], "true")
        import json
        cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(cfg["agents"]["hos-implementer"]["steps"], 200)
        self.assertEqual(cfg["providers"]["hos-gpu"]["settings"]["baseURL"], "http://127.0.0.1:18080/v1")

if __name__ == "__main__":
    unittest.main()
