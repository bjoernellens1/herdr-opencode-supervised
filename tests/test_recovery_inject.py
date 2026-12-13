"""Acceptance fixtures for process death, native effects and SQLite recovery."""
import contextlib
import hashlib
import json
from pathlib import Path
import selectors
import signal
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from test_supervisor import SupBase


CHILD = Path(__file__).with_name("fixtures") / "recovery_process.py"


class RecoveryInjection(SupBase):
    project = "hos-recovery"
    holder = "codex:main"
    next_holder = "claude:main"
    core = "a" * 32
    reference = core + ":t42"
    spawn_id = "spawn-42"
    action_id = "send-42"
    text = "Inspect the durable report and verify the requested fixture."
    message_hash = hashlib.sha256(text.encode()).hexdigest()
    pin = ("--holder", holder, "--generation", "1")

    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name)
        self.env.update(HOS_SUPERVISOR_PROJECT=self.project, HOS_SUPERVISOR_ID=self.holder,
                        HOS_SUPERVISOR_GEN="1", HOS_SUPERVISOR_POLICY="auto-failover")
        self.env.pop("HOS_MCP_LOCAL_SUPERVISOR", None)
        cwd = str(self.root / "worker-worktree")
        worktree = hashlib.sha256(cwd.encode()).hexdigest()
        terminal = {"address": "t42", "state": "live", "template": "reviewer", "cwd": cwd, "keep": False,
                    "labels": {"hos-project": self.project, "hos-action": self.spawn_id, "hos-worktree": worktree}}
        (self.root / "native.json").write_text(json.dumps({"core": self.core, "terminal": terminal,
                                                          "spawn_id": self.spawn_id, "text": self.text}))
        self.call("init", "--holder", self.holder)
        spawn = (self.spawn_id, *self.pin, "--kind", "spawn", "--target", f"worktree:{self.core}:{worktree}",
                 "--payload-sha256", "b" * 64)
        self.call("action-approve", *spawn)
        self.call("action-reserve", *spawn)
        self.call("action-resolve", self.spawn_id, *self.pin, "--outcome", "applied", "--reference", self.reference)
        self.approve(self.action_id)

    def call(self, *args, **kwargs):
        return self.sup_json("--project", self.project, *args, **kwargs)

    def action_args(self, action_id):
        payload = {"spawn_action_id": self.spawn_id, "reference": self.reference, "message_sha256": self.message_hash}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return action_id, *self.pin, "--kind", "send", "--target", f"terminal:{self.reference}", "--payload-sha256", digest

    def approve(self, action_id):
        self.call("action-approve", *self.action_args(action_id))

    def journal_events(self, event):
        return [json.loads(row["detail"]) for row in self.call("journal", "--tail", "100") if row["event"] == event]

    def argv(self, mode, *args):
        return [sys.executable, "-u", str(CHILD), mode, self.root, *args]

    @contextlib.contextmanager
    def parked_child(self, mode, *args, stdin=subprocess.PIPE):
        with subprocess.Popen(self.argv(mode, *args), env=self.env, stdin=stdin, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as process:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=10), f"child did not reach {mode}")
                line = process.stdout.readline()
                if not line and process.poll() is not None:
                    self.fail(f"child exited before {mode}: {process.stderr.read()}")
                boundary = json.loads(line)
                self.assertEqual(boundary["boundary"], mode)
                yield process, boundary["value"]
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)

    def crash(self, process):
        process.kill()
        self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)

    def run_child(self, mode, *args, expect=0):
        result = subprocess.run(self.argv(mode, *args), env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expect, result.stderr)
        return result

    def dispatch(self, action_id=None):
        result = self.run_child("dispatch", action_id or self.action_id)
        return json.loads(result.stdout)

    def effects(self):
        effect = self.root / "effects.jsonl"
        return [json.loads(line) for line in effect.read_text().splitlines()] if effect.exists() else []

    def reconcile(self, dispatcher, action_id, *, lose_reply=False):
        # The fixture's native call is synchronous in the dispatcher itself.
        # An exited process here proves that no late delivery can still occur.
        if dispatcher.poll() is None:
            raise RuntimeError("dispatcher has not quiesced")
        effects = [row for row in self.effects() if row["action"] == action_id]
        observed = ("--outcome", "absent")
        if effects:
            expected = {"core": self.core, "terminal": "t42", "action": action_id, "turn": 17,
                        "message_sha256": self.message_hash}
            self.assertEqual(effects, [expected])
            observed = ("--outcome", "applied", "--reference", f"{self.reference}:turn:17")
        command = ("action-resolve", action_id, *self.pin, *observed)
        if lose_reply:
            with self.parked_child("after-commit", "--project", self.project, *command) as (reconciler, _):
                self.crash(reconciler)
        return self.call(*command)

    def assert_interlocked(self):
        self.call("transfer", "--to", self.next_holder, expect=4)
        self.call("handback", "--to", self.next_holder, expect=4)
        plan = self.call("activation-plan", "--source", "codex", "--cloud-holder", self.holder,
                         "--generation", "1", "--local-holder", "local-supervisor", "--lanes",
                         '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')
        self.assertEqual((plan["status"], plan["reason"]), ("queued", "action_reconciliation_required"))
        self.assertEqual(self.call("owner")["generation"], 1)

    def test_sigkill_after_commit_before_delivery_preserves_ack_and_requires_separate_approval(self):
        report = self.call("report", "--worker", "reviewer", "--text", "Review complete.")["id"]
        self.call("ack", report, *self.pin)
        self.call("signal", "--source", "codex", "--kind", "quota_exhausted")
        self.approve("followup")
        with self.parked_child("before-delivery", self.action_id) as (dispatcher, action):
            self.assertEqual(action, self.action_id)
            self.assertEqual(self.call("action-status")["id"], self.action_id)
            self.assertEqual(self.effects(), [])
            self.assertEqual(self.call("inbox", "--unacked"), [])
            with self.assertRaisesRegex(RuntimeError, "quiesced"):
                self.reconcile(dispatcher, self.action_id)
            self.assert_interlocked()
            self.crash(dispatcher)
            with ThreadPoolExecutor(max_workers=4) as pool:
                states = list(pool.map(lambda _: self.dispatch()["state"], range(4)))
            self.assertEqual(states, ["reserved"] * 4)
            blocked = self.run_child("dispatch", "followup", expect=4)
            self.assertIn("reconcile", blocked.stderr)
            self.assertEqual(self.effects(), [])
            self.assertEqual(self.reconcile(dispatcher, self.action_id)["state"], "absent")
        self.assertEqual(self.dispatch()["state"], "absent")
        self.assertEqual(self.effects(), [])
        self.assertEqual(self.dispatch("followup")["state"], "applied")
        self.assertEqual([row["action"] for row in self.effects()], ["followup"])
        self.assertEqual(len([row for row in self.journal_events("action_reserved") if row["id"] == self.action_id]), 1)
        self.call("transfer", "--to", self.next_holder)
        self.assertEqual(self.call("inbox")[0]["acked_by"], self.holder)

    def test_sigkill_after_native_effect_before_resolution_cannot_duplicate(self):
        exhausted = self.call("signal", "--source", "codex", "--kind", "quota_exhausted")["id"]
        self.call("signal", "--source", "codex", "--kind", "quota_recovered", "--expect-exhausted", str(exhausted),
                  "--detail", "[]", expect=2)
        self.assertEqual(self.call("quota-status", "--source", "codex")["signal_id"], exhausted)
        with self.parked_child("after-delivery", self.action_id) as (dispatcher, effect):
            self.assertEqual(self.effects(), [effect])
            self.assertEqual(self.call("action-status")["state"], "reserved")
            self.crash(dispatcher)
            self.assert_interlocked()
            self.assertEqual(self.dispatch()["state"], "reserved")
            self.call("action-resolve", self.action_id, *self.pin, "--outcome", "unknown")
            self.assert_interlocked()
            self.assertEqual(self.dispatch()["state"], "uncertain")
            self.assertEqual(self.reconcile(dispatcher, self.action_id, lose_reply=True)["state"], "applied")
        self.assertEqual(self.dispatch()["delivery"], {"submitted": True, "turn": 17})
        self.assertEqual(self.effects(), [effect])
        self.assertIsNone(self.call("action-status"))
        self.assertEqual(len([row for row in self.journal_events("action_applied") if row["id"] == self.action_id]), 1)
        self.call("transfer", "--to", self.next_holder)

    def test_report_and_ack_retries_preserve_identity_across_commit_reply_loss(self):
        report = ("report", "--worker", "reviewer", "--producer", "herdr:t42", "--text", "Verified fixture.")
        with self.parked_child("after-commit", "--project", self.project, *report) as (child, row):
            self.crash(child)
        retry = self.call(*report)
        self.assertTrue(retry["duplicate"])
        self.assertEqual(row["id"], retry["id"])
        self.assertEqual(len(self.journal_events("report")), 1)

        ack = ("ack", retry["id"], *self.pin)
        with self.parked_child("before-ack-commit", "--project", self.project, *ack) as (child, _):
            self.crash(child)
        self.assertEqual([r["id"] for r in self.call("inbox", "--unacked")], [row["id"]])
        self.assertEqual(self.journal_events("ack"), [])
        with self.parked_child("after-commit", "--project", self.project, *ack) as (child, acknowledged):
            self.assertTrue(acknowledged["acked"])
            self.crash(child)
        self.assertTrue(self.call(*ack)["already_acked"])
        self.assertEqual(len(self.journal_events("ack")), 1)
        self.call("transfer", "--to", self.next_holder)
        self.call(*ack, expect=3)
        self.call("ack", row["id"], "--holder", self.next_holder, "--generation", "2", expect=4)
        self.assertEqual(self.call("inbox")[0]["acked_generation"], 1)
        self.assertEqual(self.call("inbox", "--unacked"), [])

    def test_ack_journal_write_failure_preserves_durable_report(self):
        report = self.call("report", "--worker", "reviewer", "--text", "Awaiting acknowledgement.")["id"]
        original, = self.call("inbox", "--unacked")
        ack = ("ack", report, *self.pin)

        with contextlib.closing(sqlite3.connect(self.state / "supervisor.db")) as db:
            db.execute("""
                CREATE TRIGGER reject_fixture_ack BEFORE INSERT ON journal
                WHEN NEW.event = 'ack'
                BEGIN SELECT RAISE(ABORT, 'fixture ack journal write failed'); END
            """)
            failure = self.sup("--project", self.project, *ack, expect=1)
            self.assertEqual(failure.stdout, "")
            self.assertIn("fixture ack journal write failed", failure.stderr)
            self.assertEqual(self.call("inbox", "--unacked"), [original])
            self.assertEqual(self.journal_events("ack"), [])
            db.execute("DROP TRIGGER reject_fixture_ack")

        self.assertEqual(self.call(*ack), {"id": report, "acked": True})
        self.assertEqual(self.call(*ack), {"id": report, "already_acked": True})
        saved, = self.call("inbox")
        self.assertIsNotNone(saved["acked_at"])
        self.assertEqual(saved, dict(original, acked_by=self.holder, acked_generation=1, acked_at=saved["acked_at"]))
        self.assertEqual(self.call("inbox", "--unacked"), [])
        self.assertEqual(self.journal_events("ack"), [{"id": report, "by": self.holder, "generation": 1}])

    def test_checkpoint_save_process_loss_preserves_exact_commit_boundary_and_report(self):
        plan = b"- [~] Preserve the approved handover {#recovery}\n"
        (self.root / "PLAN.md").write_bytes(plan)
        checkpoint = {
            "repository": "team/hos", "revision": "a" * 40,
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan).hexdigest()},
            "tasks": [{"id": "recovery", "title": "Handover", "state": "active", "acceptance": ["Verify custody."]}],
            "assignments": [{"name": "reviewer", "task": "recovery", "source": "codex", "session": "review-1"}],
            "pending_decisions": [], "evidence": [],
        }
        updated = dict(checkpoint, pending_decisions=[
            {"id": "next", "task": "recovery", "question": "Approve the next scoped check?"},
        ])
        report_id = self.call("report", "--worker", "reviewer", "--text", "Keep this pending report.")["id"]
        inbox = self.call("inbox", "--unacked")
        payload = self.root / "checkpoint.json"
        save = ("--project", self.project, "handover-save", *self.pin, "--expect-sequence")

        def write(payload_data, sequence):
            return subprocess.run(self.argv("controller", *save, str(sequence)), env=self.env,
                                  input=json.dumps(payload_data), text=True, capture_output=True, timeout=10)

        def read(sequence, pin=self.pin):
            return self.call("handover-context", *pin, "--expect-sequence", str(sequence),
                             "--artifact-root", str(self.root))

        initial = write(checkpoint, 0)
        self.assertEqual(initial.returncode, 0, initial.stderr)
        payload.write_text(json.dumps(updated))
        with payload.open("rb") as source, self.parked_child(
                "before-checkpoint-commit", *save, "1", stdin=source) as (writer, proposed):
            self.assertEqual(proposed["sequence"], 2)
            self.assertEqual(read(1)["handover"]["checkpoint"], checkpoint)
            self.call("handover-read", *self.pin, "--expect-sequence", "2", expect=4)
            self.crash(writer)
        self.assertEqual([row["sequence"] for row in self.journal_events("handover_saved")], [1])
        self.assertEqual(self.call("inbox", "--unacked"), inbox)

        with payload.open("rb") as source, self.parked_child(
                "after-commit", *save, "1", stdin=source) as (writer, receipt):
            self.assertEqual(receipt, {"sequence": 2, "holder": self.holder, "generation": 1})
            self.crash(writer)
        committed = read(2)
        self.assertEqual(committed["handover"]["checkpoint"], updated)
        self.assertEqual(committed["verification"]["plan"], {"status": "verified"})
        self.assertEqual(committed["reports"][0]["id"], report_id)
        retry = write(updated, 1)
        self.assertEqual(retry.returncode, 4)
        self.assertIn("checkpoint changed", retry.stderr)
        self.assertEqual(read(2), committed)
        self.assertEqual([row["sequence"] for row in self.journal_events("handover_saved")], [1, 2])

        self.call("transfer", "--to", self.next_holder)
        successor = ("--holder", self.next_holder, "--generation", "2")
        self.call("handover-read", *self.pin, "--expect-sequence", "2", expect=3)
        fresh = read(2, successor)
        self.assertEqual(fresh["handover"], committed["handover"])
        self.assertEqual(fresh["reports"], committed["reports"])
        self.assertEqual(self.call("inbox", "--unacked"), inbox)
        self.assertEqual(self.effects(), [])

    def test_sqlite_writer_contention_refuses_uncommitted_grant_and_ack(self):
        report = self.call("report", "--worker", "reviewer", "--text", "Ready for acknowledgement.")["id"]
        with contextlib.closing(sqlite3.connect(self.state / "supervisor.db", timeout=1)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            for command in (("action-reserve", *self.action_args(self.action_id)), ("ack", report, *self.pin)):
                with self.subTest(command=command[0]):
                    failure = self.run_child("busy", "--project", self.project, *command, expect=1)
                    self.assertIn("database is locked", failure.stderr)
                    self.assertEqual(failure.stdout, "")
            writer.rollback()
        self.assertEqual(self.call("action-status", self.action_id)["state"], "approved")
        self.assertEqual(self.journal_events("ack"), [])
        self.assertEqual(self.call("inbox", "--unacked")[0]["id"], report)
        self.assertEqual(self.effects(), [])
        self.assertEqual(self.dispatch()["state"], "applied")
        self.assertEqual(self.dispatch()["state"], "applied")
        self.assertEqual(len(self.effects()), 1)
        self.assertTrue(self.call("ack", report, *self.pin)["acked"])
        self.assertEqual(len(self.journal_events("ack")), 1)

    def test_sqlite_writer_contention_after_delivery_requires_receipt_reconciliation(self):
        body = "Delivery observed. Awaiting acknowledgement."
        report_id = self.call("report", "--worker", "reviewer", "--text", body)["id"]
        pending, = self.call("inbox", "--unacked")
        self.assertEqual((pending["id"], pending["body"], pending["generation"]), (report_id, body, 1))
        ack = ("ack", report_id, *self.pin)

        reference = f"{self.reference}:turn:17"
        with self.parked_child("receipt-busy", self.action_id) as (dispatcher, resolution):
            self.assertEqual(resolution, [self.action_id, *self.pin, "--outcome", "applied", "--reference", reference])
            effect, = self.effects()
            reserved = self.call("action-status")
            self.assertEqual((reserved["id"], reserved["state"], reserved["reference"]),
                             (self.action_id, "reserved", None))
            with contextlib.closing(sqlite3.connect(self.state / "supervisor.db", timeout=1)) as writer:
                writer.execute("BEGIN IMMEDIATE")
                dispatcher.stdin.write("1")
                dispatcher.stdin.flush()
                self.assertEqual(dispatcher.wait(timeout=5), 4)
                self.assertEqual(dispatcher.stdout.read(), "")
                self.assertIn("database is locked", dispatcher.stderr.read())
                blocked_ack = self.run_child("busy", "--project", self.project, *ack, expect=1)
                self.assertEqual(blocked_ack.stdout, "")
                self.assertIn("database is locked", blocked_ack.stderr)
                writer.rollback()

            self.assertEqual(self.call("action-status"), reserved)
            self.assertEqual(self.dispatch(), reserved)
            self.assertEqual(self.effects(), [effect])
            self.assertEqual(self.call("inbox", "--unacked"), [pending])
            self.assertEqual(self.journal_events("ack"), [])
            applied = self.reconcile(dispatcher, self.action_id)

        self.assertEqual(applied["reference"], reference)
        self.assertEqual(self.dispatch(), dict(applied, delivery={"submitted": True, "turn": 17}))
        self.assertIsNone(self.call("action-status"))
        self.assertEqual(self.effects(), [effect])
        self.assertEqual([row for row in self.journal_events("action_applied") if row["id"] == self.action_id],
                         [{"id": self.action_id, "generation": 1}])
        self.assertEqual(self.call(*ack), {"id": report_id, "acked": True})
        acknowledged, = self.call("inbox")
        self.assertIsNotNone(acknowledged["acked_at"])
        self.assertEqual(acknowledged, dict(pending, acked_by=self.holder, acked_generation=1,
                                            acked_at=acknowledged["acked_at"]))
        self.assertEqual(self.call(*ack), {"id": report_id, "already_acked": True})
        self.assertEqual(self.call("inbox"), [acknowledged])
        self.assertEqual(self.call("inbox", "--unacked"), [])
        self.assertEqual(self.journal_events("ack"), [{"id": report_id, "by": self.holder, "generation": 1}])
