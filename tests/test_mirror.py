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
        p = patch.object(mirror, "CODEX_SESSIONS", str(self.tmp / "codex/*/*/rollout-*.jsonl")); p.start(); self.addCleanup(p.stop)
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

    def codex_file(self, name, meta, age=0):
        d = self.tmp / "codex/2026/12"; d.mkdir(parents=True, exist_ok=True)
        f = d / name
        recs = [{"type": "session_meta", "payload": meta},
                {"type": "response_item", "timestamp": "2026-12-10T10:00:01Z",
                 "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "checking volumes"}]}},
                {"type": "response_item", "timestamp": "2026-12-10T10:00:02Z",
                 "payload": {"type": "custom_tool_call", "name": "exec", "input": "rg -n foo"}},
                {"type": "event_msg", "timestamp": "2026-12-10T10:00:03Z",
                 "payload": {"type": "task_complete", "last_agent_message": "all good"}}]
        f.write_text("".join(json.dumps(r) + "\n" for r in recs))
        if age:
            old = time.time() - age; os.utime(f, (old, old))
        return f

    def test_codex_subagents_are_discovered_but_not_user_sessions_or_stale_ones(self):
        sub = {"id": "sub-1", "thread_source": "subagent", "agent_nickname": "Banach", "agent_role": "quick",
               "parent_thread_id": "p"}
        self.codex_file("rollout-a.jsonl", sub)
        self.codex_file("rollout-user.jsonl", {"id": "u-1", "thread_source": "user"})
        self.codex_file("rollout-old.jsonl", dict(sub, id="sub-old"), age=3600)
        found = mirror.codex_sources(time.time())
        self.assertEqual(list(found), ["codex:sub-1"])
        label, cmd = found["codex:sub-1"]
        self.assertEqual(label, "codex Banach quick")
        self.assertIn("hos-transcript-follow", cmd)

    def test_follower_renders_codex_rollout(self):
        import subprocess, sys
        f = self.codex_file("rollout-b.jsonl", {"id": "sub-2", "thread_source": "subagent"})
        script = Path(__file__).resolve().parents[1] / "scripts/hos-transcript-follow"
        try:
            out = subprocess.run([sys.executable, str(script), str(f)], capture_output=True, text=True, timeout=3).stdout
        except subprocess.TimeoutExpired as exc:  # the follower tails forever; take what it printed
            out = (exc.stdout or b"").decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        self.assertIn("checking volumes", out)
        self.assertIn("> exec: rg -n foo", out)
        self.assertIn("done: all good", out)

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
