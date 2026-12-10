import argparse, json, importlib.machinery, importlib.util, os, tempfile, threading, unittest
from pathlib import Path
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_agent", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader("hos_agent", loader); hos = importlib.util.module_from_spec(spec); loader.exec_module(hos)

class Agent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        for name, value in (("STATE", Path(self.tmp.name)), ("ASSIGNMENTS", Path(self.tmp.name) / "assignments")):
            p = patch.object(hos, name, value); p.start(); self.addCleanup(p.stop)

    def run_agent(self, **kw):
        args = argparse.Namespace(dir=self.tmp.name, backend="auto", role="implementer", name="impl-1",
                                  npu_profile=None, opencode=None)
        vars(args).update(kw)
        seen = {}
        test = self
        class FakeChild:
            pid = os.getpid()
            def __init__(self, argv, **k):
                seen["argv"], seen["kw"] = argv, k
            def wait(self):
                # while the terminal is open the agent holds no accelerator and is registered as interactive
                test.assertEqual((hos.lease_status("gpu"), hos.lease_status("npu")), ("free", "free"))
                rec = hos.load_record(args.name)
                test.assertTrue(rec["interactive"])
                seen["agents"] = rec
                return 0
        with patch.object(hos, "require_opencode_v2", return_value="2.5.0"), patch.object(hos, "ensure_gateway"), \
             patch.object(hos.sp, "Popen", FakeChild):
            self.assertEqual(hos.agent(args), 0)
        return seen

    def test_gpu_agent_points_provider_at_gateway_and_holds_no_lease(self):
        seen = self.run_agent()
        self.assertEqual(seen["argv"], ["opencode", "--standalone", self.tmp.name])
        cfg = json.loads(seen["kw"]["env"]["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(cfg["model"], "hos-gpu/worker")
        self.assertEqual(cfg["default_agent"], "hos-implementer")
        self.assertEqual(cfg["providers"]["hos-gpu"]["settings"]["baseURL"], "http://127.0.0.1:18090/v1")
        self.assertEqual(seen["kw"]["env"]["HIP_VISIBLE_DEVICES"], "-1")
        self.assertEqual(hos.load_record("impl-1")["state"], "done")

    def test_auto_light_role_uses_npu_gateway(self):
        seen = self.run_agent(role="explorer", name="exp-1")
        cfg = json.loads(seen["kw"]["env"]["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(cfg["model"], "hos-npu/quality")
        self.assertEqual(cfg["providers"]["hos-npu"]["settings"]["baseURL"], "http://127.0.0.1:18091/v1")

    def test_cloud_keys_removed(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "x"}):
            seen = self.run_agent()
        self.assertNotIn("OPENAI_API_KEY", seen["kw"]["env"])

    def test_heavy_role_not_on_npu(self):
        with self.assertRaises(ValueError):
            self.run_agent(backend="npu")

    def test_second_agent_in_same_directory_refused(self):
        import contextlib
        with contextlib.ExitStack() as other:
            hos.worktree_lock(other, Path(self.tmp.name).resolve())
            with self.assertRaises(hos.Busy):
                self.run_agent()

    def test_agents_listing_does_not_claim_a_lease(self):
        hos.save_record({"name": "impl-2", "role": "implementer", "backend": "gpu", "worktree": "/x", "state": "running",
                         "created": 1.0, "steers": 0, "pid": os.getpid(), "start": hos.proc_start(os.getpid()),
                         "session": None, "log": "/x", "interactive": True})
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            hos.agents(argparse.Namespace(json=True))
        rows = json.loads(buf.getvalue())["assignments"]
        self.assertFalse(rows[0]["holds_lease"])

    def test_agents_enriched_with_herdr_inventory(self):
        hos.save_record({"name": "impl-4", "role": "implementer", "backend": "gpu", "worktree": "/x", "state": "running",
                         "created": 1.0, "steers": 0, "pid": os.getpid(), "start": hos.proc_start(os.getpid()),
                         "session": None, "log": "/x", "interactive": True})
        ls = json.dumps({"terminals": [
            {"name": "impl-4", "state": "live", "status": "working", "address": "t9", "parent": "t3"},
            {"name": "supervisor", "state": "live", "agent": "claude-code", "status": "idle", "address": "t3"},
            {"name": "plain", "state": "live", "agent": "bash", "address": "t5"},
            {"name": "bg-claude-x-1234", "state": "live", "agent": "bash", "address": "t6"},
            {"name": "gone", "state": "finished", "agent": "codex"}]})
        import io, contextlib
        class R: stdout = ls
        buf = io.StringIO()
        with patch.object(hos, "hc", return_value=R), contextlib.redirect_stdout(buf):
            hos.agents(argparse.Namespace(json=True))
        out = json.loads(buf.getvalue())
        self.assertEqual(out["assignments"][0]["terminal"], {"address": "t9", "status": "working", "parent": "t3"})
        self.assertEqual([t["name"] for t in out["terminals"]], ["supervisor"])  # no bash, no mirror followers, no finished
        buf = io.StringIO()
        with patch.object(hos, "hc", return_value=R), contextlib.redirect_stdout(buf):
            hos.agents(argparse.Namespace(json=False))
        self.assertIn("working", buf.getvalue()); self.assertIn("supervisor", buf.getvalue())

    def test_steer_and_cancel_use_hc_for_interactive_agents(self):
        hos.save_record({"name": "impl-3", "role": "implementer", "backend": "gpu", "worktree": "/x", "state": "running",
                         "created": 1.0, "steers": 0, "pid": os.getpid(), "start": hos.proc_start(os.getpid()),
                         "session": None, "log": "/x", "interactive": True})
        calls = []
        with patch.object(hos, "hc", side_effect=lambda *a, **k: calls.append(a)):
            hos.steer(argparse.Namespace(name="impl-3", text="keep the API"))
            hos.cancel(argparse.Namespace(name="impl-3"))
        self.assertEqual(calls, [("send", "impl-3", "keep the API"), ("kill", "impl-3")])
        rec = hos.load_record("impl-3")
        self.assertEqual((rec["state"], rec["steers"]), ("cancelled", 1))

class Status(unittest.TestCase):
    def test_osc_sequence(self):
        self.assertEqual(hos.osc_status("working"), b"\x1b]7501;state=working:app=hos\x1b\\")

    def test_loop_reports_changes_only_and_clears(self):
        out, stop = [], threading.Event()
        states = iter(["idle", "idle", "working", "working"])
        def probe(_):
            try:
                return next(states)
            except StopIteration:
                stop.set(); return "working"
        hos.status_loop("gpu", stop, out.append, interval=0, probe=probe)
        self.assertEqual(out, [hos.osc_status(s) for s in ("idle", "working", "clear")])

    def test_unreachable_gateway_is_idle(self):
        with patch.object(hos, "GATEWAY_PORTS", {"gpu": 1}):
            self.assertEqual(hos.lane_state("gpu", timeout=0.2), "idle")

if __name__ == "__main__":
    unittest.main()
