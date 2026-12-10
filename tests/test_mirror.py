import importlib.machinery, importlib.util, json, os, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_mirror", str(Path(__file__).resolve().parents[1] / "scripts/hos-mirror"))
spec = importlib.util.spec_from_loader("hos_mirror", loader); mirror = importlib.util.module_from_spec(spec); loader.exec_module(mirror)

class Mirror(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "s/x/tasks").mkdir(parents=True)
        self.jsonl = self.tmp / "agent.jsonl"
        self.jsonl.write_text(json.dumps({"attributionAgent": "coder"}) + "\n")
        os.symlink(self.jsonl, self.tmp / "s/x/tasks/abc1234567.output")
        self.calls, self.live = [], {"supervisor"}
        def fake_run(cmd):
            self.calls.append(cmd)
            if cmd[:2] == ["hc", "ls"]:
                return json.dumps({"terminals": [{"name": n, "state": "live"} for n in self.live]})
            if cmd[:3] == ["hc", "run", "--bg"]:
                self.live.add(cmd[cmd.index("--name") + 1])
            return ""
        for p in (patch.object(mirror, "run", side_effect=fake_run),
                  patch.object(mirror, "CLAUDE_TASKS", str(self.tmp / "*/*/tasks/*.output")), patch.object(mirror, "UNITS", [])):
            p.start(); self.addCleanup(p.stop)

    def started(self):
        return [c[c.index("--name") + 1] for c in self.calls if c[:3] == ["hc", "run", "--bg"]]

    def test_active_subagent_gets_follower_under_parent_and_dashboard(self):
        state = {"terms": {}, "seen": {}}
        mirror.tick(state, time.time())
        name = state["terms"]["claude:abc1234567"]
        self.assertCountEqual(self.started(), [name, mirror.DASH])
        cmd = next(c for c in self.calls if name in c)
        self.assertEqual(cmd[cmd.index("--parent") + 1], "supervisor")
        self.assertIn("hos-transcript-follow", cmd[-1])
        mirror.tick(state, time.time())  # idempotent
        self.assertEqual(len(self.started()), 2)

    def test_finished_task_closes_after_grace(self):
        state = {"terms": {}, "seen": {}}
        mirror.tick(state, time.time())
        name = state["terms"]["claude:abc1234567"]
        old = time.time() - 400; os.utime(self.jsonl, (old, old))
        mirror.tick(state, time.time() + mirror.GRACE_S + 1)
        self.assertIn(["hc", "kill", name], self.calls)
        self.assertNotIn("claude:abc1234567", state["terms"])

    def test_unowned_bg_terminal_is_never_killed(self):
        self.live.add("bg-someone-elses")
        state = {"terms": {}, "seen": {}}
        mirror.tick(state, time.time())
        self.assertNotIn(["hc", "kill", "bg-someone-elses"], self.calls)

    def test_owned_orphan_is_closed(self):
        self.live.add("bg-old-1234")
        state = {"terms": {}, "seen": {}, "owned": ["bg-old-1234"]}
        mirror.tick(state, time.time())
        self.assertIn(["hc", "kill", "bg-old-1234"], self.calls)

if __name__ == "__main__":
    unittest.main()
