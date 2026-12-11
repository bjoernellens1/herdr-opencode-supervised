"""CPU-only verification of the controlled cloud handback and action fence."""
import json
from pathlib import Path
import select
import signal
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from test_supervisor import SUP, SupBase


RECOVERY_CHILD = Path(__file__).with_name("fixtures") / "recovery_process.py"


class ManagedHandback(SupBase):
    project = "hos-handback"
    cloud = "codex:main"
    local = "local-supervisor"

    def setUp(self):
        super().setUp()
        self.env["HOS_SUPERVISOR_AUTO_FAILOVER"] = "1"
        self.call("init", "--holder", self.cloud)
        self.exhausted = self.signal("codex", "quota_exhausted", "exhausted")["id"]
        reservation = self.call(
            "activation-reserve", "--source", "codex", "--cloud-holder", self.cloud, "--generation", "1",
            "--local-holder", self.local, "--signal-id", str(self.exhausted), "--lanes",
            json.dumps({"gpu": {"state": "ready", "qualified": True, "profile": "q8"}}),
        )["attempt"]
        self.attempt = reservation["id"]
        receipt = {key: reservation[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.call("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal="t9")))
        self.checkpoint = {
            "repository": "team/hos", "revision": "a" * 40, "plan": {"path": "PLAN.md", "sha256": "a" * 64},
            "tasks": [{"id": "alpha", "title": "Verify handback", "state": "active", "acceptance": ["Run tests."]}],
            "assignments": [{"name": "reviewer", "task": "alpha", "source": "opencode", "session": "session-a"}],
            "pending_decisions": [{"id": "rollout", "task": "alpha", "question": "Approve deployment?"}],
            "evidence": [],
        }

    def call(self, *args, **kwargs):
        return self.sup_json("--project", self.project, *args, **kwargs)

    def signal(self, source, kind, key, *args):
        return self.call("signal", "--source", source, "--kind", kind, "--dedupe", key, *args)

    def recover(self, exhausted=None):
        exhausted = self.exhausted if exhausted is None else exhausted
        return self.signal("codex", "quota_recovered", f"ready-{exhausted}", "--expect-exhausted", str(exhausted))["id"]

    def save(self, generation=2, previous=0):
        result = subprocess.run([sys.executable, str(SUP), "--project", self.project,
                                 "handover-save", "--holder", self.local, "--generation", str(generation),
                                 "--expect-sequence", str(previous)], input=json.dumps(self.checkpoint),
                                env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def handback_args(self, command, *, holder=None, generation=2, sequence=1, recovery=None, approve=True):
        identity = holder or (self.cloud if command == "handback-claim" else self.local)
        arguments = [command, "--attempt", self.attempt, "--holder", identity, "--generation", str(generation),
                     "--checkpoint-sequence", str(sequence)]
        if command == "handback-stage":
            arguments.extend(("--recovery-signal", str(recovery), "--pending", "preserve"))
        if approve:
            arguments.append("--approve")
        return arguments

    def handback(self, command, *, expect=0, **kwargs):
        return self.call(*self.handback_args(command, **kwargs), expect=expect)

    def owner(self):
        row = self.call("owner")
        return row["state"], row["holder"], row["generation"]

    def action(self, command):
        return (command, "pending-send", "--holder", self.local, "--generation", "2", "--kind", "send",
                "--target", "reviewer", "--payload-sha256", "b" * 64)

    def lose_handback_reply(self, arguments, expected_owner):
        command = [sys.executable, "-u", str(RECOVERY_CHILD), "after-commit", str(self.state.parent),
                   "--project", self.project, *arguments]
        with subprocess.Popen(command, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as process:
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0], f"{arguments[0]} did not reach the post-commit boundary")
                # The fault injector emits a boundary marker before the CLI can reply.
                boundary = json.loads(process.stdout.readline())
                self.assertEqual(boundary["boundary"], "after-commit")
                self.assertEqual(self.owner(), expected_owner)
                process.kill()
                self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
                self.assertEqual(process.stdout.read(), "")
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)
        return boundary["value"]

    def test_explicit_approval_fences_both_then_grants_original_cloud_once(self):
        self.save()
        recovery = self.recover()
        self.call(*self.action("action-approve"))
        self.handback("handback-stage", recovery=recovery, approve=False, expect=2)
        self.handback("handback-stage", recovery=recovery, holder="other", expect=3)
        staged = self.handback("handback-stage", recovery=recovery)
        self.assertEqual(self.handback("handback-stage", recovery=recovery), staged)
        self.assertEqual(staged["owner"]["pending_holder"], self.cloud)
        self.assertEqual(self.owner(), ("managed_handback_pending", self.local, 2))
        self.call(*self.action("action-reserve"), expect=3)
        self.call("check", "--holder", self.cloud, "--generation", "3", expect=3)
        self.call("claim", "--holder", self.cloud, expect=4)
        self.call("transfer", "--to", self.cloud, "--abort-handback", expect=4)
        self.handback("handback-claim", holder="codex:other", expect=3)
        self.handback("handback-claim", approve=False, expect=2)
        result = self.handback("handback-claim")
        self.assertEqual(self.owner(), ("active", self.cloud, 3))
        self.assertEqual(self.handback("handback-claim"), result)
        self.assertEqual(self.call("claim", "--holder", self.cloud)["generation"], 3)
        self.assertEqual(self.call("handover-read")["handover"]["checkpoint"], self.checkpoint)
        self.call("check", "--holder", self.local, "--generation", "2", expect=3)
        self.assertEqual(sum(r["event"] == "managed_handback_claimed" for r in self.call("journal")), 1)

    def test_sigkill_after_claim_commit_preserves_checkpoint_and_report_acknowledgements(self):
        local_pin = ("--holder", self.local, "--generation", "2")
        cloud_pin = ("--holder", self.cloud, "--generation", "3")
        self.call("report", "--worker", "reviewer", "--id", "seen", "--text", "Checkpoint verified.")
        self.call("ack", "seen", *local_pin)
        pending = ("report", "--worker", "reviewer", "--id", "pending", "--text", "Worker finished during handback.")
        self.call(*pending)
        self.save()
        self.handback("handback-stage", recovery=self.recover())
        before = self.call("handover-read")
        reports = self.call("inbox")

        claim = self.handback_args("handback-claim")
        receipt = self.lose_handback_reply(claim, ("active", self.cloud, 3))

        self.handback("handback-claim", holder="codex:other", expect=3)
        self.handback("handback-claim", approve=False, expect=2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            retries = [pool.submit(self.call, *claim) for _ in range(2)]
            for retry in retries:
                self.assertEqual(retry.result(), receipt)
        after = self.call("handover-read")
        self.assertEqual(after["handover"], before["handover"])
        self.assertEqual(after["reports"], before["reports"])
        self.assertEqual(self.call(*pending), {"id": "pending", "duplicate": True})
        self.assertEqual(self.call("inbox"), reports)
        self.assertEqual([row["id"] for row in self.call("inbox", "--unacked")], ["pending"])
        self.call("ack", "pending", *local_pin, expect=3)
        self.call("ack", "pending", *cloud_pin)
        self.assertEqual(self.call("inbox", "--unacked"), [])
        self.assertEqual({row["id"]: (row["acked_by"], row["acked_generation"]) for row in self.call("inbox")},
                         {"seen": (self.local, 2), "pending": (self.cloud, 3)})
        self.assertEqual(self.owner(), ("active", self.cloud, 3))
        self.assertEqual(sum(row["event"] == "managed_handback_claimed" for row in self.call("journal", "--tail", "100")), 1)

    def test_sigkill_after_stage_and_abort_preserves_fences_and_pending_report(self):
        saved = self.save()
        self.call("report", "--worker", "reviewer", "--id", "pending", "--text", "Keep this report.")
        self.call(*self.action("action-approve"))
        before = self.call("handover-read")
        reports = self.call("inbox", "--unacked")
        recovery = self.recover()

        stage = self.handback_args("handback-stage", recovery=recovery)
        staged = self.lose_handback_reply(stage, ("managed_handback_pending", self.local, 2))
        self.assertEqual(staged["owner"]["pending_holder"], self.cloud)
        self.assertEqual(self.call(*stage), staged)
        self.handback("handback-stage", recovery=recovery, sequence=saved["sequence"] + 1, expect=3)
        self.call(*self.action("action-reserve"), expect=3)
        self.call("check", "--holder", self.cloud, "--generation", "3", expect=3)

        abort = self.handback_args("handback-abort")
        aborted = self.lose_handback_reply(abort, ("active", self.local, 3))
        self.assertEqual(aborted["handback"]["state"], "aborted")
        self.assertEqual(self.call(*abort), aborted)
        self.call("check", "--holder", self.local, "--generation", "3")
        self.call(*self.action("action-reserve"), expect=3)
        self.call("check", "--holder", self.cloud, "--generation", "3", expect=3)
        self.handback("handback-claim", expect=3)
        self.handback("handback-stage", recovery=recovery, expect=3)
        self.assertEqual(self.call("handover-read")["handover"], before["handover"])
        self.assertEqual(self.call("inbox", "--unacked"), reports)
        transitions = [row["event"] for row in self.call("journal", "--tail", "100")
                       if row["event"].startswith("managed_handback_")]
        self.assertEqual(transitions, ["managed_handback_staged", "managed_handback_aborted"])

    def test_completed_handback_allows_exactly_one_fresh_exhaustion_activation(self):
        first_attempt = self.attempt
        self.call("report", "--worker", "reviewer", "--id", "first", "--text", "First review completed.")
        self.save()
        first_recovery = self.recover()
        self.handback("handback-stage", recovery=first_recovery)
        self.handback("handback-claim")
        self.call("ack", "first", "--holder", self.cloud, "--generation", "3")

        activation = ("--source", "codex", "--cloud-holder", self.cloud, "--local-holder", self.local, "--lanes",
                      json.dumps({"gpu": {"state": "ready", "qualified": True, "profile": "q8"}}))
        pin = ("--expect-holder", self.cloud, "--expect-generation")
        self.assertEqual(self.call("activation-plan", *activation, "--generation", "3")["reason"],
                         "no_current_exhaustion")
        old = self.call("activation-reserve", *activation, "--generation", "3", "--signal-id", str(self.exhausted))
        self.assertEqual((old["status"], old["attempt"]["id"]), ("already_attempted", first_attempt))
        fresh = self.signal("codex", "quota_exhausted", "exhausted", *pin, "3")["id"]
        self.assertGreater(fresh, first_recovery)
        self.assertEqual(self.signal("codex", "quota_exhausted", "exhausted", *pin, "3"), {"duplicate": True})
        self.assertEqual(self.signal("codex", "quota_exhausted", "old-holder", *pin, "1"), {"stale": True})
        self.assertEqual(self.signal("codex", "quota_recovered", "old-recovery", "--expect-exhausted",
                                     str(self.exhausted)), {"stale": True})
        request = ("activation-reserve", *activation, "--signal-id", str(fresh), "--generation")
        self.assertEqual(self.call(*request, "1")["reason"], "owner_changed")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda generation: self.call(*request, generation), ("3", "3")))
        self.assertCountEqual([result["status"] for result in results], ["reserved", "already_attempted"])
        second = results[0]["attempt"]
        self.assertEqual({result["attempt"]["id"] for result in results}, {second["id"]})
        self.assertNotEqual(second["id"], first_attempt)
        self.assertEqual((second["signal_id"], second["cloud_generation"], second["generation"]), (fresh, 3, 4))

        receipt = {key: second[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.call("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal="t10")))
        self.assertEqual(self.owner(), ("active", self.local, 4))
        self.call("report", "--worker", "reviewer", "--id", "latest", "--text", "Second review completed.")
        self.call("ack", "latest", "--holder", self.local, "--generation", "2", expect=3)
        self.call("ack", "latest", "--holder", self.cloud, "--generation", "3", expect=3)
        self.checkpoint["pending_decisions"][0]["question"] = "Review the second rollout?"
        self.save(generation=4, previous=1)
        self.attempt = second["id"]
        self.handback("handback-stage", generation=4, sequence=2, recovery=first_recovery, expect=4)
        recovery = self.signal("codex", "quota_recovered", "fresh-recovery", "--expect-exhausted", str(fresh), *pin, "3")
        self.handback("handback-stage", generation=4, sequence=2, recovery=recovery["id"])
        self.handback("handback-claim", generation=4, sequence=2)
        self.assertEqual(self.owner(), ("active", self.cloud, 5))
        self.call("ack", "latest", "--holder", self.cloud, "--generation", "5")
        after = self.call("handover-read")
        self.assertEqual(after["handover"]["checkpoint"], self.checkpoint)
        self.assertEqual(after["handover"]["sequence"], 2)
        reports = {row["id"]: (row["generation"], row["acked_by"], row["acked_generation"])
                   for row in after["reports"]}
        self.assertEqual(reports, {"first": (2, self.cloud, 3), "latest": (4, self.cloud, 5)})
        events = [row["event"] for row in self.call("journal")]
        self.assertEqual(events.count("activation_reserved"), 2)
        self.assertEqual(events.count("managed_handback_claimed"), 2)

    def test_rejects_unlinked_recovery_wrong_source_and_unapproved_checkpoint(self):
        linked = self.recover()
        self.handback("handback-stage", recovery=linked, expect=4)
        self.save()
        self.handback("handback-stage", recovery=linked, sequence=2, expect=4)
        other = self.signal("claude", "quota_exhausted", "other")["id"]
        other = self.signal("claude", "quota_recovered", "ready-other", "--expect-exhausted", str(other))["id"]
        self.handback("handback-stage", recovery=other, expect=4)
        vague = self.signal("codex", "quota_recovered", "unlinked")["id"]
        self.handback("handback-stage", recovery=vague, expect=4)
        self.assertEqual(self.owner(), ("active", self.local, 2))

    def test_recovery_must_remain_fresh_at_claim_and_abort_fences_old_local_generation(self):
        self.save()
        recovery = self.recover()
        self.handback("handback-stage", recovery=recovery)
        with sqlite3.connect(self.state / "supervisor.db") as db:
            db.execute("UPDATE signals SET ts='malformed' WHERE id=?", (recovery,))
        self.handback("handback-claim", expect=4)
        with sqlite3.connect(self.state / "supervisor.db") as db:
            db.execute("UPDATE signals SET ts=? WHERE id=?", (time.time() - 7 * 3600, recovery))
        self.handback("handback-claim", expect=4)
        newer_exhaustion = self.signal("codex", "quota_exhausted", "again")["id"]
        self.handback("handback-claim", expect=4)
        aborted = self.handback("handback-abort")
        self.assertEqual(self.handback("handback-abort"), aborted)
        self.assertEqual(self.owner(), ("active", self.local, 3))
        self.call("check", "--holder", self.local, "--generation", "2", expect=3)
        self.handback("handback-claim", expect=3)
        fresh = self.recover(newer_exhaustion)
        self.save(generation=3, previous=1)
        self.handback("handback-stage", generation=3, sequence=2, recovery=fresh)
        self.handback("handback-claim", generation=3, sequence=2)
        self.assertEqual(self.owner(), ("active", self.cloud, 4))

    def test_pending_action_and_new_handback_are_exclusive(self):
        self.save()
        recovery = self.recover()
        self.call(*self.action("action-approve"))
        stage = self.handback_args("handback-stage", recovery=recovery)
        with ThreadPoolExecutor(max_workers=2) as pool:
            reservation = pool.submit(self.sup, "--project", self.project, *self.action("action-reserve"), expect=None)
            handback = pool.submit(self.sup, "--project", self.project, *stage, expect=None)
        outcomes = reservation.result().returncode, handback.result().returncode
        self.assertIn(outcomes, ((0, 4), (3, 0)))
        if outcomes == (0, 4):
            self.call("action-resolve", "pending-send", "--holder", self.local, "--generation", "2",
                      "--outcome", "unknown")
            self.handback("handback-stage", recovery=recovery, expect=4)
            self.call("action-resolve", "pending-send", "--holder", self.local, "--generation", "2",
                      "--outcome", "absent")
            self.handback("handback-stage", recovery=recovery)
        self.assertEqual(self.owner(), ("managed_handback_pending", self.local, 2))

    def test_disabled_opt_in_keeps_current_owner(self):
        self.save()
        recovery = self.recover()
        self.env["HOS_SUPERVISOR_AUTO_FAILOVER"] = "0"
        self.handback("handback-stage", recovery=recovery, expect=2)
        self.assertEqual(self.owner(), ("active", self.local, 2))

    def test_local_first_requires_managed_handback_and_approval(self):
        self.env["HOS_SUPERVISOR_POLICY"] = "local-first"
        self.call("transfer", "--to", self.cloud, expect=3)
        self.call("handback", "--to", self.cloud, expect=3)
        self.save()
        recovery = self.recover()
        self.handback("handback-stage", recovery=recovery, approve=False, expect=2)
        self.handback("handback-stage", recovery=recovery)
        self.handback("handback-claim", approve=False, expect=2)
        self.handback("handback-claim")
        self.assertEqual(self.owner(), ("active", self.cloud, 3))

    def test_local_only_blocks_cloud_claim_but_can_abort_existing_handback(self):
        self.save()
        recovery = self.recover()
        self.env["HOS_SUPERVISOR_POLICY"] = "local-only"
        self.handback("handback-stage", recovery=recovery, expect=2)
        self.env["HOS_SUPERVISOR_POLICY"] = "auto-failover"
        self.handback("handback-stage", recovery=recovery)
        self.env["HOS_SUPERVISOR_POLICY"] = "local-only"
        self.handback("handback-claim", expect=2)
        self.handback("handback-abort")
        self.assertEqual(self.owner(), ("active", self.local, 3))
