"""CPU-only checks of atomic local rebind and the pinned MCP session."""
import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import select
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_supervisor import SCRIPTS, SUP, SupBase


RECOVERY_CHILD = Path(__file__).with_name("fixtures") / "recovery_process.py"


NATIVE = '''
import json
import sys
from pathlib import Path

root = Path(__file__).parent
args = sys.argv[1:]
if args[:2] == ['server', 'status']:
    print(json.dumps({'core': {'id': (root / 'core').read_text()}}))
elif args[:2] == ['get', 't9']:
    print((root / 'native.json').read_text())
else:
    sys.exit(2)
'''


class LocalRebind(SupBase):
    project = "hos-test"
    cloud = "codex:main"
    local = "local-supervisor"
    core = "a" * 32

    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name)
        self.env["HOS_SUPERVISOR_POLICY"] = "auto-failover"
        self.call("init", "--holder", self.cloud)
        exhausted = self.call("signal", "--source", "codex", "--kind", "quota_exhausted")["id"]
        self.activation = self.call(
            "activation-reserve", "--source", "codex", "--cloud-holder", self.cloud, "--generation", "1",
            "--local-holder", self.local, "--signal-id", str(exhausted), "--lanes",
            '{"gpu":{"state":"ready","profile":"q8","qualified":true}}',
        )["attempt"]
        self.attempt = self.activation["id"]
        receipt = {key: self.activation[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.call("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal="t9")))
        self.recovery = self.call("signal", "--source", "codex", "--kind", "quota_recovered",
                                  "--expect-exhausted", str(exhausted))["id"]
        self.argv = [sys.executable, "/opt/hos/hos", "agent", "--role", "local-supervisor", str(self.root)]
        self.native = {"address": "t9", "name": self.activation["launch_name"], "state": "live", "keep": False,
                       "labels": {"hos-activation": self.attempt}, "cwd": str(self.root), "argv": self.argv}
        self.save_native()
        launches = self.state / "launches"
        launches.mkdir()
        self.intent = launches / (self.attempt + ".json")
        self.intent.write_text(json.dumps(dict(receipt, core=self.core, phase="submitted", argv=self.argv,
                                               root=str(self.root), terminal="t9")))
        fake = self.root / "hc"
        fake.write_text("#!" + sys.executable + "\n" + NATIVE)
        fake.chmod(0o700)
        self.env.update(HOS_HC=str(fake), HOS_SUPERVISOR_PROJECT=self.project, HOS_SUPERVISOR_ID=self.local,
                        HOS_SUPERVISOR_GEN="2", HOS_MCP_LOCAL_SUPERVISOR="1", HC_TERMINAL_ID="t9",
                        HOS_SUPERVISOR_ACTIVATION_ID=self.attempt)
        self.env.pop("HOS_MCP_DELEGATION_WORKTREE", None)
        loader = importlib.machinery.SourceFileLoader("rebind_mcp", str(SCRIPTS / "hos-mcp"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        self.mcp = importlib.util.module_from_spec(spec)
        loader.exec_module(self.mcp)

    def call(self, *args, **kwargs):
        return self.sup_json("--project", self.project, *args, **kwargs)

    def save_native(self, core=None, **changes):
        (self.root / "core").write_text(core or self.core)
        (self.root / "native.json").write_text(json.dumps(dict(self.native, **changes)))

    def checkpoint(self, generation=2, previous=0):
        snapshot = {"repository": "team/hos", "revision": "a" * 40,
                    "plan": {"path": "PLAN.md", "sha256": "a" * 64}, "tasks": [], "assignments": [],
                    "evidence": [], "pending_decisions": []}
        result = subprocess.run([sys.executable, str(SUP), "--project", self.project,
                                 "handover-save", "--holder", self.local, "--generation", str(generation),
                                 "--expect-sequence", str(previous)], input=json.dumps(snapshot),
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["sequence"]

    def handback(self, command, generation=2, sequence=1):
        pin = ("--attempt", self.attempt, "--holder", self.cloud if command == "handback-claim" else self.local,
               "--generation", str(generation), "--checkpoint-sequence", str(sequence), "--approve")
        extra = ("--recovery-signal", str(self.recovery), "--pending", "preserve") if command == "handback-stage" else ()
        return self.call(command, *pin, *extra)

    def abort(self, generation=2, previous=0):
        sequence = self.checkpoint(generation, previous)
        self.handback("handback-stage", generation, sequence)
        self.handback("handback-abort", generation, sequence)

    def action(self, command, generation=2):
        return self.call(command, "old-action", "--holder", self.local, "--generation", str(generation),
                         "--kind", "send", "--target", "worker", "--payload-sha256", "b" * 64,
                         expect=0 if command == "action-approve" else (3 if generation == 2 else 4))

    def journal(self):
        return [json.loads(row["detail"]) for row in self.call("journal") if row["event"] == "local_supervisor_rebound"]

    def test_only_audited_rebind_updates_mcp_and_never_reopens_old_approval(self):
        self.action("action-approve")
        self.abort()
        before = self.call("owner")
        with patch.dict("os.environ", self.env, clear=True):
            self.mcp.adopt_generation()
            self.assertEqual(self.mcp.GEN, 2)
            self.assertEqual(set(self.mcp.active_tools()), {"hos_rebind"})
            with self.assertRaisesRegex(RuntimeError, "FENCED"):
                self.mcp.require_current()
            with self.assertRaisesRegex(RuntimeError, "no audited rebind"):
                self.mcp.scoped_parent(self.project, self.local, 3)
            result = json.loads(self.mcp.t_local_rebind({"generation": 3}))
            self.assertEqual(result["terminal"], "t9")
            self.assertEqual(self.mcp.GEN, 3)
            self.mcp.require_current()
            self.assertEqual(self.mcp.scoped_parent(self.project, self.local, 3)[1], "t9")
            self.assertEqual(json.loads(self.mcp.t_local_rebind({"generation": 3})), result)
        self.action("action-reserve")
        self.action("action-reserve", generation=3)
        self.assertEqual(self.call("action-status", "old-action")["state"], "approved")
        self.assertEqual(self.call("owner"), before)
        self.assertEqual([row["generation"] for row in self.journal()], [3])

    def test_sigkill_after_rebind_commit_requires_retry_before_native_adoption(self):
        self.action("action-approve")
        self.abort()
        checkpoint = self.call("handover-read")["handover"]
        receipts = []
        project_action = self.mcp.project_action

        def lose_rebind_reply(project, command, *args):
            if command != "activation-rebind":
                return project_action(project, command, *args)
            self.assertEqual(project, self.project)
            invoke = [sys.executable, "-B", "-u", str(RECOVERY_CHILD), "after-commit", str(self.root),
                      "--project", project, command, *args]
            with subprocess.Popen(invoke, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as process:
                try:
                    self.assertTrue(select.select([process.stdout], [], [], 10)[0],
                                    "rebind did not reach the post-commit boundary")
                    line = process.stdout.readline()
                    self.assertTrue(line, "rebind exited before committing its receipt")
                    boundary = json.loads(line)
                    self.assertEqual(boundary["boundary"], "after-commit")
                    receipts.append(boundary["value"])
                    self.assertEqual([row["generation"] for row in self.journal()], [3])
                    process.kill()
                    self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
                    self.assertEqual(process.stdout.read(), "")
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=5)
            raise RuntimeError("rebind controller exited before its reply")

        with patch.dict("os.environ", self.env, clear=True):
            self.mcp.adopt_generation()
            with patch.object(self.mcp, "project_action", side_effect=lose_rebind_reply):
                with self.assertRaisesRegex(RuntimeError, "exited before its reply"):
                    self.mcp.t_local_rebind({"generation": 3})
            self.assertEqual(self.mcp.GEN, 2)
            self.assertEqual(set(self.mcp.active_tools()), {"hos_rebind"})
            with self.assertRaisesRegex(RuntimeError, "FENCED"):
                self.mcp.require_current()
            (committed,) = receipts
            self.assertEqual((committed["generation"], committed["terminal"], committed["core"]), (3, "t9", self.core))
            self.assertEqual(json.loads(self.mcp.t_local_rebind({"generation": 3})), committed)
            self.assertEqual(self.mcp.GEN, 3)
            self.mcp.require_current()

        self.action("action-reserve")
        self.action("action-reserve", generation=3)
        self.assertEqual(self.call("action-status", "old-action")["state"], "approved")
        self.assertEqual(self.call("handover-read")["handover"], checkpoint)
        self.assertEqual([row["generation"] for row in self.journal()], [3])

    def test_rebind_requires_original_native_core_and_command(self):
        self.abort()
        cases = ({"core": "c" * 32}, {"argv": ["changed"]}, {"cwd": str(self.root / "other")},
                 {"name": "wrong"}, {"keep": True}, {"labels": {"hos-activation": "wrong"}})
        with patch.dict("os.environ", self.env, clear=True):
            self.mcp.adopt_generation()
            for change in cases:
                with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, "FENCED"):
                    self.save_native(**change)
                    self.mcp.t_local_rebind({"generation": 3})
                self.assertEqual(self.mcp.GEN, 2)
            self.save_native()
            self.intent.unlink()
            with self.assertRaisesRegex(RuntimeError, "launch evidence is unavailable"):
                self.mcp.t_local_rebind({"generation": 3})
        self.assertEqual(self.journal(), [])

    def test_contiguous_abort_chain_is_required_and_cloud_claim_cannot_be_rebound(self):
        self.abort()
        self.abort(generation=3, previous=1)
        with patch.dict("os.environ", self.env, clear=True):
            self.mcp.adopt_generation()
            with self.assertRaisesRegex(RuntimeError, "FENCED"):
                self.mcp.t_local_rebind({"generation": 3})
            self.assertEqual(json.loads(self.mcp.t_local_rebind({"generation": 4}))["generation"], 4)
        sequence = self.checkpoint(generation=4, previous=2)
        self.handback("handback-stage", 4, sequence)
        self.handback("handback-claim", 4, sequence)
        self.call("transfer", "--to", self.local)
        with patch.dict("os.environ", self.env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "solely through approved handback aborts"):
                self.mcp.t_local_rebind({"generation": 6})
        self.assertEqual([row["generation"] for row in self.journal()], [4])

    def test_rebind_and_restaging_share_one_owner_transaction(self):
        self.abort()
        sequence = self.checkpoint(generation=3, previous=1)
        proof = {"id": self.attempt, "holder": self.local, "launch_generation": 2, "generation": 3,
                 "terminal": "t9", "core": self.core, "cwd": str(self.root),
                 "argv_sha256": hashlib.sha256(json.dumps(self.argv, separators=(",", ":")).encode()).hexdigest()}
        with ThreadPoolExecutor(max_workers=2) as pool:
            adoption = pool.submit(self.sup, "--project", self.project, "activation-rebind", "--proof",
                                   json.dumps(proof), expect=None)
            stage = pool.submit(self.handback, "handback-stage", 3, sequence)
        status = adoption.result().returncode
        self.assertIn(status, (0, 3))
        self.assertEqual(stage.result()["owner"]["state"], "managed_handback_pending")
        self.assertEqual(len(self.journal()), int(status == 0))
        with patch.dict("os.environ", self.env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "FENCED"):
                self.mcp.scoped_parent(self.project, self.local, 3)
