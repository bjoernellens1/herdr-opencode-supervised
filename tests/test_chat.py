import argparse, importlib.machinery, importlib.util, subprocess, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_chat", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader("hos_chat", loader); hos = importlib.util.module_from_spec(spec); loader.exec_module(hos)

class Chat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        p = patch.object(hos, "STATE", Path(self.tmp.name)); p.start(); self.addCleanup(p.stop)

    def run_chat(self, **kw):
        args = argparse.Namespace(dir=self.tmp.name, backend="gpu", role=None, npu_profile=None, opencode=None)
        vars(args).update(kw)
        calls = []
        def fake_run(argv, **k):
            calls.append((argv, k)); self.assertEqual(hos.lease_status(argv[3].split("/")[0][4:]), "held")
            return subprocess.CompletedProcess(argv, 0)
        with patch.object(hos, "require_opencode_v2", return_value="2.5.0"), patch.object(hos, "stop") as stop, \
             patch.object(hos, "check_memory"), patch.object(hos, "require_local_gpu_model"), patch.object(hos, "select_npu_model"), \
             patch.object(hos, "ctl"), patch.object(hos, "ready"), patch.object(hos, "host_env", return_value={}), \
             patch.object(hos.sp, "run", side_effect=fake_run):
            self.assertEqual(hos.chat(args), 0)
        return calls, stop

    def test_gpu_chat_uses_worker_model_and_releases(self):
        calls, stop = self.run_chat()
        argv, kw = calls[0]
        self.assertEqual(argv[:5], ["opencode", "--standalone", "--model", "hos-gpu/worker", "--agent"])
        self.assertEqual(kw["env"]["HIP_VISIBLE_DEVICES"], "-1")
        self.assertEqual([c.args[0] for c in stop.call_args_list], ["gpu", "gpu"])
        self.assertEqual(hos.lease_status("gpu"), "free")

    def test_auto_light_role_prefers_npu_profile(self):
        calls, _ = self.run_chat(backend="auto", role="explorer", npu_profile="quality")
        self.assertIn("hos-npu/quality", calls[0][0])
        self.assertEqual(hos.lease_status("npu"), "free")

    def test_default_npu_chat_uses_light_editor(self):
        calls, _ = self.run_chat(backend="npu")
        argv = calls[0][0]
        self.assertIn("hos-npu/balanced", argv)
        self.assertEqual(argv[argv.index("--agent") + 1], "hos-light-editor")

    def test_parser_defaults_to_npu(self):
        with patch("sys.argv", ["hos", "chat"]), patch.object(hos, "chat", return_value=0) as chat:
            hos.main()
        self.assertEqual(chat.call_args.args[0].backend, "npu")

if __name__ == "__main__":
    unittest.main()
