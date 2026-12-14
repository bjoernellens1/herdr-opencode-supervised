from contextlib import ExitStack, contextmanager
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import runpy
import select
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
ALPHA = "ALPHA-CONTEXT-72"
BETA = "BETA-PRIVATE-FIXTURE-96"
HOLDER = "fixture-codex"
REPORT = "same-report-id"
CONTEXT_CLI = """import runpy, sys
from pathlib import Path
script, directory = sys.argv[1:3]
sys.argv = [script, *sys.argv[3:]]
main = runpy.run_path(script)["main"]
main.__globals__["CONFIG"] = Path(directory)
raise SystemExit(main())
"""


def rpc(number, name, args):
    return {"jsonrpc": "2.0", "id": number, "method": "tools/call",
            "params": {"name": name, "arguments": args}}


class FixtureBoundary(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory(prefix="hos-context-boundary-")
        self.addCleanup(private.cleanup)
        self.root = Path(private.name)
        profile = self.root / "host.env"
        profile.write_text("HOS_WORKER_HARNESS_POLICY=mixed\n")
        self.env = {"PATH": os.environ["PATH"], "HOS_SUPERVISOR_STATE_DIR": str(self.root / "supervisor"),
                    "HOS_HOST_ENV": str(profile),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}

    def run_command(self, command, *, env=None, stdin=None):
        proc = subprocess.run(command, input=stdin, env=self.env if env is None else env,
                              text=True, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def supervisor(self, project, *args, data=None):
        stdout = self.run_command([sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", project, *args],
                                  stdin=json.dumps(data) if data is not None else None)
        return json.loads(stdout)

    def seed(self, project, repo, marker):
        evidence_root = self.root / ("evidence-" + project)
        evidence_root.mkdir()
        revision = self.run_command(["git", "-C", str(repo), "rev-parse", "HEAD"]).strip()
        namespace = f"hos-fixtures/{project}"
        plan = f"# Fixture plan\n\n- [~] Verify {marker} {{#scope-fixture}}\n"
        (evidence_root / "PLAN.md").write_text(plan)
        memory = json.dumps({"project": project, "repository": namespace, "revision": revision, "source": "memex",
                             "task": "scope-fixture", "summary": marker})
        (evidence_root / "observation.json").write_text(memory)
        checkpoint = {
            "repository": namespace, "revision": revision,
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan.encode()).hexdigest()},
            "tasks": [{"id": "scope-fixture", "title": f"Verify {marker}", "state": "active",
                       "acceptance": ["Keep this fixture within its project."]}],
            "pending_decisions": [], "assignments": [],
            "evidence": [{"id": "observation", "task": "scope-fixture", "kind": "memory", "source": "memex",
                          "path": "observation.json", "sha256": hashlib.sha256(memory.encode()).hexdigest(),
                          "session": None}],
        }
        self.supervisor(project, "init", "--holder", HOLDER)
        self.supervisor(project, "handover-save", "--holder", HOLDER, "--generation", "1",
                        "--expect-sequence", "0", data=checkpoint)
        self.supervisor(project, "report", "--worker", "evidence", "--id", REPORT, "--text", marker)
        return evidence_root, revision

    def call_mcp(self, env, *calls):
        reqs = [rpc(i, name, args) for i, (name, args) in enumerate(calls)]
        stdin = "".join(json.dumps(req) + "\n" for req in reqs)
        output = self.run_command([sys.executable, str(SCRIPTS / "hos-mcp")], env=env, stdin=stdin)
        return [json.loads(line)["result"] for line in output.splitlines()]

    def acknowledge_and_kill(self, env):
        proc = subprocess.Popen([sys.executable, str(SCRIPTS / "hos-mcp")], env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            proc.stdin.write(json.dumps(rpc(1, "hos_ack", {"id": REPORT})) + "\n")
            proc.stdin.flush()
            self.assertTrue(select.select([proc.stdout], [], [], 10)[0], "no acknowledgement response")
            reply = json.loads(proc.stdout.readline())["result"]
            self.assertFalse(reply["isError"], reply)
        finally:
            proc.kill()
            proc.communicate(timeout=10)

    def test_scoped_context_and_reports_survive_mcp_process_death(self):
        fixture = self.root / "fixture"
        self.run_command([sys.executable, str(ROOT / "context/eval/create_fixture.py"), str(fixture)])
        alpha = fixture / "alpha/shared-name"
        beta = fixture / "beta/shared-name"
        linked_alpha = fixture / "alpha/linked-worktree"
        linked_beta = fixture / "beta/linked-worktree"
        self.run_command(["git", "-C", str(beta), "worktree", "add", "--detach", str(linked_beta)])
        self.assertEqual(alpha.name, beta.name)
        alpha_root, revision_alpha = self.seed("alpha", alpha, ALPHA)
        beta_root, revision_beta = self.seed("beta", beta, BETA)
        self.assertNotEqual(revision_alpha, revision_beta)
        calls = self.root / "native-invoked"
        native = self.root / "hc-tripwire"
        native.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(calls)!r}).touch()\n")
        native.chmod(0o700)
        env = dict(self.env, HOS_SUPERVISOR_PROJECT="alpha", HOS_SUPERVISOR_ID=HOLDER, HOS_SUPERVISOR_GEN="1",
                   HOS_HANDOVER_ARTIFACT_ROOT=str(alpha_root), HOS_HC=str(native),
                   HOS_MCP_PROJECT_ROOT=str(alpha), HOS_MCP_DELEGATION_WORKTREE=str(linked_alpha))
        denied, wrong_arg = self.call_mcp(
            {**env, "HOS_MCP_DELEGATION_WORKTREE": str(linked_beta)},
            ("hos_spawn", {"action_id": "scope-offline", "role": "explorer", "name": "read-only-probe",
                           "task": "Inspect the fixture.", "expected_head": revision_beta}),
            ("hos_handover", {"verify": True, "project": "beta"}),
        )
        self.assertTrue(denied["isError"])
        self.assertIn("outside the configured project", denied["content"][0]["text"])
        self.assertTrue(wrong_arg["isError"])
        self.assertIn("accepts only a boolean verify flag", wrong_arg["content"][0]["text"])
        self.assertNotIn(BETA, json.dumps([denied, wrong_arg]))
        self.assertFalse(calls.exists())

        self.acknowledge_and_kill(env)
        handover, inbox = self.call_mcp(env, ("hos_handover", {"verify": True}), ("hos_inbox", {"unacked": True}))
        self.assertFalse(handover["isError"])
        self.assertFalse(inbox["isError"])
        self.assertEqual(json.loads(inbox["content"][0]["text"]), [])
        restored = json.loads(handover["content"][0]["text"])
        self.assertIn(ALPHA, json.dumps(restored))
        self.assertNotIn(BETA, json.dumps(restored))
        self.assertEqual(restored["verification"]["evidence"]["observation"]["status"], "verified")
        self.assertEqual(restored["reports"][0]["acked_generation"], 1)
        self.assertEqual(restored["reports"][0]["acked_by"], HOLDER)
        self.assertEqual(self.supervisor("beta", "inbox", "--unacked")[0]["body"], BETA)
        (wrong_root,) = self.call_mcp({**env, "HOS_HANDOVER_ARTIFACT_ROOT": str(beta_root)},
                                     ("hos_handover", {"verify": True}))
        self.assertNotIn(BETA, json.dumps(wrong_root))
        conflict = json.loads(wrong_root["content"][0]["text"])["verification"]["evidence"]["observation"]
        self.assertEqual(conflict, {"status": "conflicting"})
        self.supervisor("alpha", "transfer", "--to", "new-holder")
        (stale,) = self.call_mcp(env, ("hos_ack", {"id": REPORT}))
        self.assertTrue(stale["isError"])
        self.assertIn("FENCED", stale["content"][0]["text"])
        self.assertFalse(calls.exists())

    def context_observer(self, action):
        return self.run_command([sys.executable, "-c", CONTEXT_CLI, str(SCRIPTS / "hos-context"),
                                 str(self.root / "context-config"), "observer", action])

    @contextmanager
    def observer_gateway(self, profile):
        gateway = runpy.run_path(str(SCRIPTS / "hos-gateway"))
        hos = gateway["load_hos"]()
        hos.CONFIG = self.root / "context-config"
        hos.STATE = self.root / "gateway-state"
        hos.METRICS = self.root / "observer.jsonl"
        hos.ctl = Mock(side_effect=AssertionError("unexpected service control"))
        lane = gateway["Lane"](hos, "npu")
        lane.observer_profile = profile
        lane.begin = Mock(side_effect=AssertionError("unexpected model admission"))
        proxy = Mock(side_effect=AssertionError("unexpected provider forwarding"))
        handler = type("Observer", (gateway["Handler"],), {"lane": lane, "proxy": proxy})
        with gateway["ThreadingHTTPServer"](("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            try:
                yield server.server_port, lane
                proxy.assert_not_called()
                lane.begin.assert_not_called()
                hos.ctl.assert_not_called()
                self.assertFalse(lane.held)
            finally:
                server.shutdown()
                thread.join(timeout=3)

    def ask_observer(self, port, model, expected_status):
        conn = HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            data = json.dumps({"model": model, "messages": [{"role": "user", "content": BETA}]})
            conn.request("POST", "/observer/v1/chat/completions", data, {"Content-Type": "application/json"})
            with conn.getresponse() as response:
                self.assertEqual(response.status, expected_status)
                self.assertEqual(response.getheader("Retry-After"), "60" if expected_status == 503 else None)
                output = response.read().decode()
                self.assertNotIn(BETA, output)
                return json.loads(output)["error"]["message"]
        finally:
            conn.close()

    def test_context_pause_survives_gateway_recreation_without_model_admission(self):
        with self.observer_gateway(None) as (port, _):
            self.assertIn("observer disabled", self.ask_observer(port, "unknown", 503))
        self.assertIn("paused", self.context_observer("pause"))
        with self.observer_gateway("balanced") as (port, lane):
            self.assertIn("observer paused", self.ask_observer(port, lane.observer_model(), 503))
            self.assertIn("configured local model", self.ask_observer(port, "unknown", 400))
        path = self.root / "observer.jsonl"
        self.assertNotIn(BETA, path.read_text())
        stats = runpy.run_path(str(SCRIPTS / "hos-context"))["observer_stats"](path)
        self.assertEqual((stats["recorded_requests"], stats["deferred_503"], stats["usage_reported"]), (2, 2, 0))
        self.assertIn("Pause removed", self.context_observer("resume"))
        self.assertFalse((self.root / "context-config/context-observer.paused").exists())

    def test_observer_defers_before_forwarding_when_experiment_reserves_npu(self):
        with self.observer_gateway("balanced") as (port, lane):
            hos = lane.hos
            reservation = hos.experiment_lock("npu")
            with ExitStack() as owner:
                hos.acquire(owner, [reservation])
                self.assertEqual(hos.lease_status(reservation), "held")
                with patch.object(hos, "acquire", wraps=hos.acquire) as acquire:
                    self.ask_observer(port, lane.observer_model(), 503)
                acquire.assert_not_called()
                self.assertEqual(hos.lease_status(reservation), "held")
                self.assertEqual(hos.lease_status("agent-npu"), "free")
            self.assertEqual(hos.lease_status(reservation), "free")
            self.assertEqual(hos.lease_status("agent-npu"), "free")

        stats = runpy.run_path(str(SCRIPTS / "hos-context"))["observer_stats"](self.root / "observer.jsonl")
        self.assertEqual((stats["recorded_requests"], stats["deferred_503"], stats["usage_reported"]), (1, 1, 0))
