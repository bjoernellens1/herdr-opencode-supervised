"""CPU-only proactive local-first handback and aborted-origin rebind fixtures."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from test_supervisor import SupBase, SUP


class ProactiveHandback(SupBase):
    project = "hos-proactive"
    local = "local-qwen4"
    cloud = "claude:review"
    revision = "a" * 40

    def setUp(self):
        super().setUp()
        self.env["HOS_SUPERVISOR_POLICY"] = "local-first"
        self.worktree = str(Path(self.tmp.name) / "worktree")
        self.attempt = self.call(
            "bootstrap-reserve", "--request-id", "local-review", "--local-holder", self.local, "--generation", "0",
            "--worktree", self.worktree, "--revision", self.revision, "--backend", "gpu", "--profile", "q8",
            "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}', "--approve",
        )["attempt"]
        self.receipt = {k: self.attempt[k] for k in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.call("activation-finalize", "--receipt", json.dumps(dict(self.receipt, outcome="ready", terminal="t9")))

    def call(self, *args, **kwargs):
        return self.sup_json("--project", self.project, *args, **kwargs)

    def checkpoint(self, generation=1, previous=0):
        value = {"repository": "team/hos", "revision": self.revision,
                 "plan": {"path": "PLAN.md", "sha256": "a" * 64}, "tasks": [], "assignments": [],
                 "pending_decisions": [], "evidence": []}
        command = [sys.executable, str(SUP), "--project", self.project, "handover-save", "--holder", self.local,
                   "--generation", str(generation), "--expect-sequence", str(previous)]
        result = subprocess.run(command, input=json.dumps(value), env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["sequence"]

    def arguments(self, command, *, holder=None, cloud=None, sequence=1, generation=1, approve=True, recovery=None):
        holder = holder or (self.cloud if command == "handback-claim" else self.local)
        values = [command, "--attempt", self.attempt["id"], "--holder", holder, "--generation", str(generation),
                  "--checkpoint-sequence", str(sequence)]
        if command == "handback-stage":
            values.extend(("--pending", "preserve"))
            values.extend(("--cloud-holder", cloud or self.cloud) if recovery is None else ("--recovery-signal", str(recovery)))
        if approve:
            values.append("--approve")
        return values

    def handback(self, command, *, expect=0, **kwargs):
        return self.call(*self.arguments(command, **kwargs), expect=expect)

    def test_selected_cloud_claims_with_reviewed_checkpoint_and_zero_quota_signals(self):
        self.handback("handback-stage", expect=4)
        self.checkpoint()
        self.handback("handback-stage", recovery=9, expect=2)
        self.handback("handback-stage", cloud="local-other", expect=2)
        self.handback("handback-stage", approve=False, expect=2)
        self.handback("handback-stage", sequence=2, expect=4)
        self.handback("handback-stage", generation=2, expect=3)
        self.sup("--project", "other", *self.arguments("handback-stage"), expect=2)
        staged = self.handback("handback-stage")
        self.assertEqual(staged, self.handback("handback-stage"))
        self.assertEqual(staged["owner"]["pending_holder"], self.cloud)
        self.assertEqual(staged["handback"]["trigger"], "bootstrap")
        self.assertNotIn("recovery_id", staged["handback"])
        self.handback("handback-stage", cloud="codex:other", expect=3)
        self.handback("handback-claim", holder="codex:other", expect=3)
        self.handback("handback-claim", approve=False, expect=2)
        self.call("check", "--holder", self.local, "--generation", "1", expect=3)
        self.call("check", "--holder", self.cloud, "--generation", "2", expect=3)
        self.call("claim", "--holder", self.cloud, expect=4)
        self.call("transfer", "--to", self.cloud, expect=4)
        result = self.handback("handback-claim")
        self.assertEqual((result["owner"]["holder"], result["owner"]["generation"]), (self.cloud, 2))
        self.assertEqual(result, self.handback("handback-claim"))
        self.handback("handback-abort", expect=3)
        self.assertEqual(self.call("signals"), [])
        events = [row["event"] for row in self.call("journal")]
        self.assertEqual(events.count("proactive_handback_staged"), 1)
        self.assertEqual(events.count("proactive_handback_claimed"), 1)

    def test_local_only_disallows_escalation_and_can_restore_local_owner(self):
        self.checkpoint()
        self.env.update(HOS_SUPERVISOR_POLICY="local-only", HOS_SUPERVISOR_AUTO_FAILOVER="1")
        self.handback("handback-stage", expect=2)
        self.assertEqual(self.call("owner")["holder"], self.local)
        self.env["HOS_SUPERVISOR_POLICY"] = "local-first"
        self.handback("handback-stage")
        self.env["HOS_SUPERVISOR_POLICY"] = "local-only"
        self.handback("handback-claim", expect=2)
        aborted = self.handback("handback-abort")
        self.assertEqual((aborted["owner"]["holder"], aborted["owner"]["generation"]), (self.local, 2))
        self.assertEqual(aborted, self.handback("handback-abort"))

    def test_proactive_stage_and_action_reservation_are_exclusive(self):
        self.checkpoint()
        action = ("dispatch", "--holder", self.local, "--generation", "1", "--kind", "send", "--target", "worker",
                  "--payload-sha256", "b" * 64)
        self.call("action-approve", *action)
        with ThreadPoolExecutor(max_workers=2) as pool:
            effect = pool.submit(self.sup, "--project", self.project, "action-reserve", *action, expect=None)
            stage = pool.submit(self.sup, "--project", self.project, *self.arguments("handback-stage"), expect=None)
        codes = effect.result().returncode, stage.result().returncode
        self.assertIn(codes, ((0, 4), (3, 0)))
        if codes == (0, 4):
            resolve = ("action-resolve", "dispatch", "--holder", self.local, "--generation", "1", "--outcome")
            self.call(*resolve, "unknown")
            self.handback("handback-stage", expect=4)
            self.call(*resolve, "absent")
            self.handback("handback-stage")
        self.assertEqual(self.call("owner")["state"], "managed_handback_pending")

    def test_rebind_covers_only_contiguous_proactive_aborts_and_original_native_intent(self):
        self.checkpoint()
        self.handback("handback-stage")
        self.handback("handback-abort")
        self.checkpoint(generation=2, previous=1)
        self.handback("handback-stage", cloud="codex:main", sequence=2, generation=2)
        self.handback("handback-abort", sequence=2, generation=2)
        argv = ["hos", "agent", "--role", "local-supervisor", self.worktree]
        launch = dict(self.receipt, phase="submitted", core="c" * 32, root=self.worktree, revision=self.revision,
                      terminal="t9", argv=argv)
        path = self.state / "launches" / (self.attempt["id"] + ".json")
        path.parent.mkdir()
        path.write_text(json.dumps(launch))
        proof = {"id": self.attempt["id"], "holder": self.local, "launch_generation": 1, "generation": 3,
                 "terminal": "t9", "core": "c" * 32, "cwd": self.worktree,
                 "argv_sha256": hashlib.sha256(json.dumps(argv, separators=(",", ":")).encode()).hexdigest()}
        command = ("activation-rebind", "--proof", json.dumps(proof))
        self.call(*command, "--check-only", expect=3)
        self.assertEqual(self.call(*command)["generation"], 3)
        self.assertEqual(self.call(*command, "--check-only")["terminal"], "t9")
        path.write_text(json.dumps(dict(launch, revision="b" * 40)))
        self.call(*command, "--check-only", expect=3)
