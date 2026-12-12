import hashlib
import io
import json
import os
import runpy
import sqlite3
import subprocess
import sys
from contextlib import closing, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from test_supervisor import SUP, SupBase


class ResumePinnedReads(SupBase):
    project = "resume-reads"
    holder = "claude:resume"
    readers = ("inbox", "handover-read", "handover-context")

    def setUp(self):
        super().setUp()
        self.root = self.state.parent / "checkout"
        self.root.mkdir()
        plan = b"# approved plan\n"
        (self.root / "PLAN.md").write_bytes(plan)
        self.checkpoint = {
            "repository": "fixture/hos", "revision": "a" * 40,
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan).hexdigest()},
            "tasks": [], "assignments": [], "pending_decisions": [], "evidence": [],
        }

    def call(self, *args, expect=0):
        result = self.sup("--project", self.project, *args, expect=expect)
        if expect:
            self.assertFalse(result.stdout)
            return result.stderr
        return json.loads(result.stdout)

    def pins(self, generation=1, sequence=1):
        return ("--holder", self.holder, "--generation", str(generation), "--expect-sequence", str(sequence))

    def save(self, previous, *, expect=0):
        command = (sys.executable, str(SUP), "--project", self.project, "handover-save", *self.pins(sequence=previous))
        result = subprocess.run(command, input=json.dumps(self.checkpoint), text=True, capture_output=True,
                                env=self.env, timeout=10)
        self.assertEqual(result.returncode, expect, result.stderr)
        if expect:
            self.assertFalse(result.stdout)
            return result.stderr
        self.assertEqual(json.loads(result.stdout)["sequence"], previous + 1)

    def report(self):
        self.call("report", "--id", f"{self.project}-report", "--worker", "reviewer", "--text", "original report")

    def initialize(self):
        self.call("init", "--holder", self.holder)
        self.save(0)
        self.report()

    def test_exact_scope_checks_all_three_reads_and_ack(self):
        self.initialize()
        before = (self.state / "supervisor.db").read_bytes()
        reports = self.call("inbox", "--unacked", *self.pins())
        self.assertEqual([report["body"] for report in reports], ["original report"])
        self.assertEqual(self.call("handover-read", *self.pins())["handover"]["checkpoint"], self.checkpoint)
        context = self.call("handover-context", "--artifact-root", str(self.root), *self.pins())
        self.assertEqual(context["verification"], {"plan": {"status": "verified"}, "evidence": {}})
        self.assertEqual((self.state / "supervisor.db").read_bytes(), before)
        report_id = reports[0]["id"]
        self.assertEqual(self.call("ack", report_id, *self.pins()), {"id": report_id, "acked": True})
        self.assertEqual(self.call("ack", report_id, *self.pins()), {"id": report_id, "already_acked": True})
        self.assertEqual(self.call("inbox", "--unacked", *self.pins()), [])

    def test_stale_owner_or_changed_checkpoint_denies_payload_and_does_not_ack(self):
        self.initialize()
        report_id = f"{self.project}-report"
        operations = [(name,) for name in self.readers] + [("ack", report_id)]
        for operation in operations:
            self.assertIn("FENCED", self.call(*operation, *self.pins(generation=2), expect=3))
        self.save(1)
        for operation in operations:
            self.assertIn("checkpoint sequence", self.call(*operation, *self.pins(), expect=4))
        self.call("handback", "--to", "codex:next")
        for operation in operations:
            self.assertIn("FENCED", self.call(*operation, *self.pins(sequence=2), expect=3))
        self.assertIsNone(self.call("inbox")[0]["acked_by"])

    def test_partial_scope_and_missing_owner_are_rejected_without_changing_legacy_access(self):
        self.report()
        report_id = f"{self.project}-report"
        holder, generation, sequence = (self.pins()[index:index + 2] for index in (0, 2, 4))
        for command in self.readers:
            for partial in (holder, generation, sequence, holder + generation, holder + sequence, generation + sequence):
                with self.subTest(command=command, partial=partial):
                    self.call(command, *partial, expect=2)
            self.assertIn("active project owner", self.call(command, *self.pins(), expect=3))
        self.assertIn("active project owner", self.call("ack", report_id, *self.pins(), expect=3))
        self.assertIsNone(self.call("handover-read")["owner"])
        self.assertEqual(self.call("inbox")[0]["body"], "original report")
        self.assertEqual(self.call("ack", report_id, *holder, *generation), {"id": report_id, "acked": True})

    def test_action_reservation_checks_scope_before_grant_and_replay(self):
        self.call("init", "--holder", self.holder)
        action = "scoped-spawn"
        owner_pin = ("--holder", self.holder, "--generation", "1")
        approval = (action, "--kind", "spawn", "--target", "worker", "--payload-sha256", "a" * 64)
        approved = self.call("action-approve", *approval, *owner_pin)
        reserve = ("action-reserve", *approval, *owner_pin)
        sequence_one = (*reserve, "--expect-sequence", "1")
        for invalid in ("0", "-1", str(2**63)):
            with self.subTest(sequence=invalid):
                self.assertIn("positive", self.call(*reserve, "--expect-sequence", invalid, expect=2))
        self.assertIn("checkpoint sequence", self.call(*sequence_one, expect=4))
        self.assertEqual(self.call("action-status", action), approved)

        self.save(0)
        self.assertIn("FENCED", self.call("action-reserve", *approval, *self.pins(generation=2), expect=3))
        granted = self.call(*sequence_one)
        held = granted["action"]
        self.assertTrue(granted["granted"])
        self.assertEqual(held["state"], "reserved")
        self.assertEqual(held["checkpoint_sequence"], 1)
        self.assertEqual(self.call(*sequence_one), {"granted": False, "action": held})
        self.assertEqual(self.call("handover-read", *self.pins())["handover"]["sequence"], 1)

        self.assertIn("pinned by unresolved action", self.save(1, expect=4))
        self.assertEqual(self.call("action-status", action), held)
        uncertain = self.call("action-resolve", action, *owner_pin, "--outcome", "unknown")
        self.assertEqual((uncertain["state"], uncertain["checkpoint_sequence"]), ("uncertain", 1))
        self.assertIn("pinned by unresolved action", self.save(1, expect=4))
        self.assertEqual(self.call(*sequence_one), {"granted": False, "action": uncertain})

        absent = self.call("action-resolve", action, *owner_pin, "--outcome", "absent")
        self.assertEqual((absent["state"], absent["checkpoint_sequence"]), ("absent", 1))
        self.save(1)
        self.assertIn("checkpoint sequence", self.call("handover-read", *self.pins(), expect=4))
        self.assertIn("checkpoint sequence", self.call(*sequence_one, expect=4))
        self.assertIn("not bound", self.call(*reserve, "--expect-sequence", "2", expect=4))
        self.assertEqual(self.call(*reserve), {"granted": False, "action": absent})
        self.assertEqual(self.call("handover-read", *self.pins(sequence=2))["handover"]["sequence"], 2)

        applied = "applied-spawn"
        self.call("action-approve", applied, *approval[1:], *owner_pin)
        self.assertTrue(self.call("action-reserve", applied, *approval[1:], *self.pins(sequence=2))["granted"])
        receipt = self.call("action-resolve", applied, *owner_pin, "--outcome", "applied", "--reference", "worker-result")
        self.assertEqual((receipt["state"], receipt["checkpoint_sequence"]), ("applied", 2))
        self.save(2)

    def test_action_checkpoint_migration_preserves_unbound_receipts(self):
        self.initialize()
        action = ("legacy-spawn", "--kind", "spawn", "--target", "worker", "--payload-sha256", "a" * 64)
        owner_pin = self.pins()[:-2]
        self.call("action-approve", *action, *owner_pin)
        grant = self.call("action-reserve", *action, *owner_pin)
        self.assertTrue(grant["granted"])
        self.assertNotIn("checkpoint_sequence", grant["action"])
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db:
            db.execute("ALTER TABLE supervisor_actions DROP COLUMN checkpoint_sequence")
        controller = runpy.run_path(str(SUP))
        connect = controller["connect"]
        status = controller["cmd_action_status"]
        args = SimpleNamespace(project=self.project, project_explicit=True, id=action[0])
        with patch.dict(os.environ, self.env, clear=True), redirect_stdout(io.StringIO()) as output:
            with patch.dict(status.__globals__, connect=lambda project, **_: connect(project, readonly=True)):
                self.assertEqual(status(args), 0)
            self.assertEqual(json.loads(output.getvalue()), grant["action"])
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db:
            self.assertNotIn("checkpoint_sequence", {row[1] for row in db.execute("PRAGMA table_info(supervisor_actions)")})
        self.save(1)  # Migration leaves the pre-existing reserved action unbound.
        self.assertEqual(self.call("action-status", action[0]), grant["action"])
        self.assertIn("not bound", self.call("action-reserve", *action, *self.pins(sequence=2), expect=4))
        self.assertEqual(self.call("action-reserve", *action, *owner_pin), {"granted": False, "action": grant["action"]})

    def test_pinned_payload_shares_the_snapshot_with_owner_and_checkpoint_check(self):
        controller = runpy.run_path(str(SUP))
        check = controller["require_checkpoint_scope"]
        state = self.state / "supervisor.db"
        for command in ("cmd_inbox", "cmd_handover_read"):
            self.project = command
            self.initialize()
            with closing(sqlite3.connect(state)) as setup:
                self.assertEqual(setup.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")

            def transfer_after_check(db, project, scope):
                owner = check(db, project, scope)
                with closing(sqlite3.connect(state, timeout=2)) as writer, writer:
                    writer.execute("UPDATE owner SET holder='codex:next', generation=2 WHERE project=?", (project,))
                    writer.execute("UPDATE handovers SET sequence=2 WHERE project=?", (project,))
                    writer.execute("UPDATE reports SET body='new owner only' WHERE project=?", (project,))
                return owner

            handler = controller[command]
            args = SimpleNamespace(project=self.project, holder=self.holder, generation=1, expect_sequence=1,
                                   unacked=False, cmd="handover-read")
            output = io.StringIO()
            with patch.dict(os.environ, self.env, clear=True), redirect_stdout(output), \
                    patch.dict(handler.__globals__, require_checkpoint_scope=transfer_after_check):
                self.assertEqual(handler(args), 0)
            result = json.loads(output.getvalue())
            if command == "cmd_inbox":
                self.assertEqual(result[0]["body"], "original report")
            else:
                self.assertEqual(result["owner"]["holder"], self.holder)
                self.assertEqual(result["handover"]["sequence"], 1)
            self.call(args.cmd if command == "cmd_handover_read" else "inbox", *self.pins(), expect=3)

    def test_context_does_not_assemble_evidence_from_swapped_roots(self):
        body = b"approved result\n"
        self.checkpoint["tasks"] = [{"id": "review", "title": "Review", "state": "active", "acceptance": ["Verify result"]}]
        self.checkpoint["evidence"] = [{"id": "review-result", "task": "review", "kind": "artifact", "source": "host",
                                       "path": "result.log", "sha256": hashlib.sha256(body).hexdigest(),
                                       "session": None}]
        self.initialize()
        replacement = self.root.with_name("replacement-evidence")
        replacement.mkdir()
        (replacement / "result.log").write_bytes(body)
        controller = runpy.run_path(str(SUP))
        verify = controller["artifact_check"]
        handler = controller["cmd_handover_read"]

        def verify_then_replace(root, ref, *args, **kwargs):
            proof = verify(root, ref, *args, **kwargs)
            if ref["path"] == "PLAN.md":
                self.assertEqual(proof, {"status": "verified"})
                self.root.rename(self.root.with_name("retired-evidence"))
                replacement.rename(self.root)
            return proof

        args = SimpleNamespace(project=self.project, holder=self.holder, generation=1, expect_sequence=1,
                               artifact_root=str(self.root), cmd="handover-context")
        with patch.dict(os.environ, self.env, clear=True), redirect_stdout(io.StringIO()) as output, \
                patch.dict(handler.__globals__, artifact_check=verify_then_replace):
            self.assertEqual(handler(args), 0)
        result = json.loads(output.getvalue())["verification"]
        self.assertEqual(result, {"plan": {"status": "unavailable"},
                                  "evidence": {"review-result": {"status": "unavailable"}}})
        fresh = self.call("handover-context", "--artifact-root", str(self.root), *self.pins())
        self.assertEqual(fresh["verification"]["plan"], {"status": "missing"})
        self.assertEqual(fresh["verification"]["evidence"]["review-result"], {"status": "verified"})

    def test_context_rechecks_scope_after_external_artifact_verification(self):
        controller = runpy.run_path(str(SUP))
        verify = controller["artifact_check"]
        handler = controller["cmd_handover_read"]
        for project, sql, error in (
                ("owner-moved", "UPDATE owner SET holder='codex:next', generation=2 WHERE project=?", "Fenced"),
                ("checkpoint-moved", "UPDATE handovers SET sequence=2 WHERE project=?", "Conflict")):
            with self.subTest(project=project):
                self.project = project
                self.initialize()

                def verify_then_move(*args, **kwargs):
                    proof = verify(*args, **kwargs)
                    with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
                        db.execute(sql, (project,))
                    return proof

                args = SimpleNamespace(project=project, holder=self.holder, generation=1, expect_sequence=1,
                                       artifact_root=str(self.root), cmd="handover-context")
                with patch.dict(os.environ, self.env, clear=True), redirect_stdout(io.StringIO()) as output, \
                        patch.dict(handler.__globals__, artifact_check=verify_then_move):
                    with self.assertRaises(controller[error]):
                        handler(args)
                self.assertEqual(output.getvalue(), "")
