import json
import select
import signal
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from test_supervisor import SupBase


RECOVERY_CHILD = Path(__file__).with_name("fixtures") / "recovery_process.py"


class ActivationController(SupBase):
    def setUp(self):
        super().setUp()
        self.project = "hos-team"
        self.env["HOS_SUPERVISOR_AUTO_FAILOVER"] = "1"
        self.gpu = {"state": "ready", "profile": "q8", "qualified": True}
        self.npu = {"state": "ready", "profile": "quality", "qualified": True}
        self.call("init", "--holder", "codex:default")

    def call(self, *args, **kwargs):
        return self.sup_json("--project", self.project, *args, **kwargs)

    def request(self, command, *args, lanes=None, generation=1, source="codex", **kwargs):
        return self.call(
            command, "--source", source, "--cloud-holder", "codex:default", "--local-holder", "local-supervisor",
            "--generation", str(generation), "--lanes", json.dumps({"gpu": self.gpu} if lanes is None else lanes),
            *args, **kwargs,
        )

    def signal(self, key, kind="quota_exhausted", source="codex"):
        return self.call("signal", "--source", source, "--kind", kind, "--dedupe", key).get("id")

    def reserve(self, signal_id, **kwargs):
        return self.request("activation-reserve", "--signal-id", str(signal_id), **kwargs)

    def outcome(self, attempt, outcome, terminal=None, **changes):
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        return json.dumps(dict(receipt, outcome=outcome, terminal=terminal, **changes))

    def verify_owner(self, holder, generation, state="active", pending=None):
        owner = self.call("owner")
        self.assertEqual((owner["holder"], owner["generation"], owner["state"], owner["pending_holder"]),
                         (holder, generation, state, pending))

    def test_requires_project_and_opt_in_with_matching_source(self):
        signal = self.signal("initial")
        self.sup("activation-status", expect=2)
        self.sup("--project", "default", "activation-status", expect=2)
        env = dict(self.env, HOS_SUPERVISOR_AUTO_FAILOVER="false")
        self.assertEqual(self.request("activation-plan", env=env)["status"], "ready")
        self.reserve(signal, env=env, expect=2)
        self.request("activation-plan", source="claude", expect=2)
        self.sup("--project", "other", "activation-plan", "--source", "codex", "--cloud-holder", "codex:default",
                 "--local-holder", "claude", "--generation", "1", "--lanes", "{}", expect=2)
        self.assertIsNone(self.call("activation-status"))
        self.verify_owner("codex:default", 1)

    def test_requires_fresh_project_and_provider_quota_signal(self):
        self.signal("claude-only", source="claude")
        self.signal("generic-api-error", kind="api_error")
        self.sup_json("--project", "other", "signal", "--source", "codex", "--kind", "quota_exhausted")
        stale = self.signal("old")
        future = self.signal("future")
        with sqlite3.connect(self.state / "supervisor.db") as db:
            db.execute("UPDATE signals SET ts=? WHERE id=?", (time.time() - 24 * 3600, stale))
            db.execute("UPDATE signals SET ts=? WHERE id=?", (time.time() + 24 * 3600, future))
        self.assertEqual(self.request("activation-plan")["reason"], "no_current_exhaustion")
        self.signal("recent")
        self.assertEqual(self.request("activation-plan")["status"], "ready")
        self.assertEqual(self.request("activation-plan", generation=2)["reason"], "owner_changed")

    def test_chooses_only_qualified_lanes_and_queues_when_busy_or_blocked(self):
        signal = self.signal("initial")
        all_ready = {"gpu": self.gpu, "npu": self.npu}
        self.assertEqual(self.request("activation-plan", lanes=all_ready)["backend"], "gpu")
        busy_gpu = dict(self.gpu, state="busy")
        self.assertEqual(self.request("activation-plan", lanes=dict(all_ready, gpu=busy_gpu))["backend"], "npu")
        blocked_npu = dict(self.npu, state="blocked")
        result = self.reserve(signal, lanes=dict(gpu=busy_gpu, npu=blocked_npu))
        self.assertEqual((result["status"], result["reason"]), ("queued", "compatible_lanes_unavailable"))
        bad_gpu = dict(self.gpu, profile="q4")
        bad_npu = dict(self.npu, qualified=False)
        self.assertEqual(self.reserve(signal, lanes=dict(gpu=bad_gpu, npu=bad_npu))["reason"], "no_compatible_lane")
        self.request("activation-plan", lanes=dict(gpu=dict(self.gpu, qualified=1)), expect=2)
        self.verify_owner("codex:default", 1)
        self.assertIsNone(self.call("activation-status"))

    def test_concurrent_reservations_fence_both_holders_until_verified_ready(self):
        signal = self.signal("initial")
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.reserve(signal), range(8)))
        reserved = [result["attempt"] for result in results if result["status"] == "reserved"]
        self.assertEqual(len(reserved), 1)
        attempt = reserved[0]
        self.assertEqual({result["attempt"]["id"] for result in results}, {attempt["id"]})
        self.assertEqual(len(attempt["launch_name"]), 32)
        self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")
        self.call("check", "--holder", "codex:default", "--generation", "1", expect=3)
        self.call("check", "--holder", "local-supervisor", "--generation", "2", expect=3)
        self.call("claim", "--holder", "local-supervisor", expect=3)
        self.call("transfer", "--to", "other", "--abort-handback", expect=4)
        self.call("handback", "--to", "other", expect=4)
        self.signal("duplicate-via-another-hook")
        receipt = self.outcome(attempt, "ready", "terminal-1")
        active = self.call("activation-finalize", "--receipt", receipt)
        self.assertEqual((active["state"], active["terminal"]), ("active", "terminal-1"))
        self.assertEqual(self.call("activation-finalize", "--receipt", receipt), active)
        self.verify_owner("local-supervisor", 2)
        self.call("check", "--holder", "local-supervisor", "--generation", "2")
        self.call("check", "--holder", "codex:default", "--generation", "1", expect=3)

    def test_finalize_recovers_exact_result_after_commit_before_reply_sigkill(self):
        attempt = self.reserve(self.signal("lost-finalize-reply"))["attempt"]
        self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")
        finalize = ("activation-finalize", "--receipt", self.outcome(attempt, "ready", "terminal-1"))
        status = ("activation-status", "--attempt", attempt["id"])
        command = [sys.executable, "-B", "-u", str(RECOVERY_CHILD), "after-commit", str(self.state.parent),
                   "--project", self.project, *finalize]
        with subprocess.Popen(command, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as process:
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0],
                                "finalize did not enter the post-commit boundary")
                line = process.stdout.readline()
                if not line and process.poll() is not None:
                    self.fail(f"finalize exited before the post-commit boundary: {process.stderr.read()}")
                boundary = json.loads(line)
                self.assertEqual(boundary["boundary"], "after-commit")
                self.verify_owner("local-supervisor", 2)
                committed = self.call(*status)
                self.assertEqual(committed, boundary["value"])
                self.assertEqual((committed["state"], committed["generation"], committed["terminal"]),
                                 ("active", 2, "terminal-1"))
                process.kill()
                self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
                self.assertEqual(process.stdout.read(), "")
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)

        journal = self.call("journal", "--tail", "100")
        self.assertEqual([json.loads(row["detail"]) for row in journal if row["event"] == "activation_active"],
                         [{"id": attempt["id"], "generation": 2, "terminal": "terminal-1", "reason": None}])
        self.verify_owner("local-supervisor", 2)
        self.assertEqual(self.call(*status), committed)
        self.assertEqual(self.call(*finalize), committed)
        changed = self.outcome(attempt, "ready", "terminal-2")
        result = self.sup("--project", self.project, "activation-finalize", "--receipt", changed, expect=4)
        self.assertIn("different terminal outcome", result.stderr)
        self.assertEqual(self.call(*status), committed)
        self.assertEqual(self.call("journal", "--tail", "100"), journal)
        self.verify_owner("local-supervisor", 2)
        self.call("check", "--holder", "local-supervisor", "--generation", "2")
        self.call("check", "--holder", "codex:default", "--generation", "1", expect=3)

    def test_unknown_outcome_requires_reconciliation_and_rollback_uses_fresh_generation(self):
        signal = self.signal("initial")
        attempt = self.reserve(signal)["attempt"]
        receipt = self.outcome(attempt, "unknown", "terminal-1")
        result = self.call("activation-finalize", "--receipt", receipt)
        self.assertEqual((result["state"], result["reason"]), ("needs_reconciliation", "launch_outcome_unknown"))
        self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")
        changed_terminal = self.outcome(attempt, "ready", "terminal-2")
        self.call("activation-finalize", "--receipt", changed_terminal, expect=4)
        absent = self.outcome(attempt, "absent")
        self.assertEqual(self.call("activation-finalize", "--receipt", absent)["state"], "rolled_back")
        self.verify_owner("codex:default", 3)
        self.call("check", "--holder", "codex:default", "--generation", "1", expect=3)
        self.call("check", "--holder", "codex:default", "--generation", "3")
        self.call("activation-finalize", "--receipt", changed_terminal, expect=4)
        self.signal("repeated-via-other-hook")
        self.assertEqual(self.request("activation-plan", generation=3)["status"], "already_attempted")
        self.signal("recovered", kind="quota_recovered")
        self.assertEqual(self.request("activation-plan", generation=3)["reason"], "no_current_exhaustion")
        self.assertEqual(self.reserve(self.signal("retry"), generation=3)["attempt"]["generation"], 4)

    def test_changed_evidence_rejects_stale_reservation_and_requires_launch_reconciliation(self):
        stale = self.signal("initial")
        self.signal("recovered", kind="quota_recovered")
        current = self.signal("second")
        self.assertEqual(self.reserve(stale)["reason"], "quota_signal_changed")
        attempt = self.reserve(current)["attempt"]
        self.signal("recovered-again", kind="quota_recovered")
        receipt = self.outcome(attempt, "ready", "terminal-1")
        result = self.call("activation-finalize", "--receipt", receipt)
        self.assertEqual((result["state"], result["reason"], result["terminal"]),
                         ("needs_reconciliation", "quota_signal_changed", "terminal-1"))
        self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")
        self.assertEqual(self.call("activation-status", "--attempt", attempt["id"]), result)

    def test_receipt_identity_and_opt_in_are_required(self):
        attempt = self.reserve(self.signal("initial"))["attempt"]
        receipt = self.outcome(attempt, "ready", "terminal-1")
        self.sup("--project", "other", "activation-finalize", "--receipt", receipt, expect=2)
        self.call("activation-finalize", "--receipt", receipt,
                  env=dict(self.env, HOS_SUPERVISOR_AUTO_FAILOVER="0"), expect=2)
        for field, value in (("generation", 999), ("backend", "npu"), ("profile", "q4"), ("project", "other")):
            changed = json.loads(receipt)
            changed[field] = value
            self.call("activation-finalize", "--receipt", json.dumps(changed), expect=4)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "ready"), expect=2)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "absent", "terminal-1"), expect=2)
        self.assertEqual(self.call("activation-status"), attempt)
