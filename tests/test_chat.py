import argparse, json, importlib.machinery, importlib.util, os, tempfile, unittest
from pathlib import Path
import signal
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_chat", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader("hos_chat", loader); hos = importlib.util.module_from_spec(spec); loader.exec_module(hos)

class Chat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        for name, value in (("STATE", Path(self.tmp.name)), ("ASSIGNMENTS", Path(self.tmp.name) / "assignments")):
            p = patch.object(hos, name, value); p.start(); self.addCleanup(p.stop)
        settings = patch.object(hos, "host_env", return_value={})
        settings.start()
        self.addCleanup(settings.stop)

    def run_chat(self, *, child_rc=0, **kw):
        args = argparse.Namespace(dir=self.tmp.name, backend="gpu", role=None, npu_profile=None, opencode=None)
        vars(args).update(kw)
        calls = []
        test = self
        class FakeChild:
            pid = os.getpid()
            def __init__(self, argv, **k):
                cfg = json.loads(k["env"]["OPENCODE_CONFIG_CONTENT"])
                calls.append((argv, k, cfg)); test.assertEqual(hos.lease_status(cfg["model"].split("/")[0][4:]), "held")
            def wait(self):
                name = "chat-" + calls[-1][2]["model"].split("/")[0][4:]
                with hos.assignment_operator(name):
                    rec = hos.load_record(name)
                test.assertEqual(hos.effective_state(rec), "running")  # visible to hos agents / hos cancel
                return child_rc
        with patch.object(hos, "require_opencode_v2", return_value="2.5.0"), patch.object(hos, "stop") as stop, \
             patch.object(hos, "check_memory"), patch.object(hos, "require_local_gpu_model"), patch.object(hos, "select_npu_model"), \
             patch.object(hos, "ctl"), patch.object(hos, "ready"), patch.object(hos, "host_env", return_value={}), \
             patch.object(hos.sp, "Popen", FakeChild), \
             patch.object(hos, "chat_runtime_dropin", return_value=Path(self.tmp.name) / "dropin.conf"):
            self.assertEqual(hos.chat(args), child_rc)
        return calls, stop

    def test_gpu_chat_uses_worker_model_and_releases(self):
        calls, stop = self.run_chat()
        argv, kw, cfg = calls[0]
        self.assertEqual(argv, ["opencode", "--standalone", self.tmp.name])
        self.assertEqual(cfg["model"], "hos-gpu/worker")
        self.assertEqual(cfg["default_agent"], "hos-implementer")
        self.assertEqual(cfg["agents"]["hos-implementer"]["steps"], 200)
        self.assertEqual(cfg["providers"]["hos-gpu"]["settings"]["baseURL"], "http://127.0.0.1:18080/v1")
        self.assertEqual(kw["env"]["HIP_VISIBLE_DEVICES"], "-1")
        self.assertNotIn("OPENAI_API_KEY", kw["env"])
        self.assertEqual([c.args[0] for c in stop.call_args_list], ["gpu", "gpu"])
        self.assertEqual(hos.lease_status("gpu"), "free")
        self.assertEqual(hos.load_record("chat-gpu")["state"], "done")

    def test_signalled_owner_records_failure_and_releases_lane(self):
        self.run_chat(child_rc=-signal.SIGKILL)
        record = hos.load_record("chat-gpu")
        self.assertEqual((record["state"], record["rc"]), ("failed", -signal.SIGKILL))
        self.assertEqual(hos.lease_status("gpu"), "free")
        self.assertEqual(hos.lease_status("agent-gpu"), "free")

    def test_auto_light_role_prefers_npu_profile(self):
        calls, _ = self.run_chat(backend="auto", role="explorer", npu_profile="quality")
        self.assertEqual(calls[0][2]["model"], "hos-npu/quality")
        self.assertEqual(hos.lease_status("npu"), "free")

    def test_default_npu_chat_uses_light_editor(self):
        calls, _ = self.run_chat(backend="npu")
        self.assertEqual(calls[0][2], {"model": "hos-npu/quality", "default_agent": "hos-light-editor",
                                       "providers":{"hos-npu":{"settings":{"baseURL":"http://127.0.0.1:18081/v1"}}}})

    def test_reserved_chat_names_cannot_replace_resumable_pi_records(self):
        for backend in ("gpu", "npu"):
            name = "chat-" + backend
            previous = {"name": name, "backend": "gpu", "harness": "pi", "state": "done",
                        "session": "019b85a4-ab96-7e00-8000-0123456789ab", "pi_job_id": "a" * 32}
            hos.save_record(previous)
            args = argparse.Namespace(dir=self.tmp.name, backend=backend, role=None, npu_profile=None, opencode=None)
            with self.subTest(backend=backend), patch.dict(os.environ, {"HOS_SHARE": "off"}), \
                 patch.object(hos, "stop") as stop, patch.object(hos, "ctl") as control, \
                 patch.object(hos.sp, "Popen") as launch, self.assertRaisesRegex(ValueError, "belongs to Pi"):
                hos.chat(args)
            self.assertEqual(hos.load_record(name), previous)
            stop.assert_not_called()
            control.assert_not_called()
            launch.assert_not_called()

    def test_finished_chat_keeps_its_name_when_reopened(self):
        self.run_chat()
        old = hos.load_record("chat-gpu")
        self.run_chat()
        reopened = hos.load_record("chat-gpu")
        self.assertEqual((reopened["state"], reopened["chat"]), ("done", True))
        self.assertNotEqual(reopened["foreground"], old["foreground"])

    def test_backend_defaults_to_npu_in_mixed_mode(self):
        calls, _ = self.run_chat(backend=None)
        self.assertTrue(calls[0][2]["model"].startswith("hos-npu/"))

    def test_backend_defaults_to_gpu_in_pi_only_mode(self):
        settings = {"HOS_WORKER_HARNESS_POLICY": "pi-only"}
        args = argparse.Namespace(dir=self.tmp.name, backend=None, role=None, npu_profile=None, opencode=None)
        with patch.object(hos, "host_env", return_value=settings), patch.object(hos, "agent", return_value=0) as agent:
            self.assertEqual(hos.chat(args), 0)
        launched = agent.call_args.args[0]
        self.assertEqual((launched.backend, launched.role, launched.harness), ("gpu", "light-editor", "pi"))

if __name__ == "__main__":
    unittest.main()
