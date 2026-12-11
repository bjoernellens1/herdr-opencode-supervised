import hashlib
import io
import json
import runpy
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from unittest.mock import patch

from test_supervisor import SUP, SupBase


class CloudSessionEnrollment(SupBase):
    project = "hos-native"
    session = "550e8400-e29b-41d4-a716-446655440000"
    other_session = "550e8400-e29b-41d4-a716-446655440001"
    plan = b"- [~] Verify proof {#proof}\n  by: proof-worker\n"

    def setUp(self):
        super().setUp()
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")
        self.repo = self.state.parent / "repo"
        self.worktree = self.state.parent / "worker"
        self.provider_root = self.state.parent / "transcripts"
        self.provider_root.mkdir()
        self.git("init", "-q", str(self.repo), cwd=self.state.parent)
        self.git("commit", "-q", "--allow-empty", "-m", "fixture")
        self.git("worktree", "add", "-q", "--detach", str(self.worktree))
        self.plan_path = self.repo / "PLAN.md"
        self.plan_path.write_bytes(self.plan)
        self.revision = self.git("rev-parse", "HEAD").strip()
        self.checkpoint = {
            "repository": "team/hos", "revision": self.revision,
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(self.plan).hexdigest()},
            "tasks": [{"id": "proof", "title": "Verify proof", "state": "active",
                       "acceptance": ["Verify native owner enrollment."]}],
            "assignments": [{"name": "proof-worker", "task": "proof", "source": "codex", "session": None}],
            "pending_decisions": [], "evidence": [],
        }

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", "-C", str(cwd or self.repo), "-c", "user.name=HOS Fixture",
             "-c", "user.email=fixture@example.invalid", *args],
            text=True, env=self.env, timeout=5,
        )

    def run_cli(self, command, *args, data=None, expect=0, project=None):
        command = [str(SUP), "--project", project or self.project, command, *args]
        result = subprocess.run(command, input=data, text=True, capture_output=True, env=self.env, timeout=10)
        if expect is None:
            return result
        self.assertEqual(result.returncode, expect, result.stderr)
        if result.returncode:
            self.assertFalse(result.stdout)
            return result.stderr
        return json.loads(result.stdout)

    def initialize(self, source="codex"):
        self.checkpoint["assignments"][0]["source"] = source
        self.run_cli("init", "--holder", source)
        self.save(source)

    def save(self, source="codex", *, generation=1, sequence=0):
        return self.run_cli("handover-save", "--holder", source, "--generation", str(generation),
                            "--expect-sequence", str(sequence), data=json.dumps(self.checkpoint))

    def enroll(self, source="codex", *, sequence=1, generation=1, expect=0, project=None, **changes):
        return self.run_cli(*self.enroll_command(source, sequence, generation, **changes),
                            expect=expect, project=project)

    def enroll_command(self, source="codex", sequence=1, generation=1, **changes):
        pins = {"repo": self.repo, "worktree": self.worktree, "provider-root": self.provider_root,
                "task": "proof", "assignment": "proof-worker"}
        pins.update(changes)
        flags = [field for key, value in pins.items() for field in ("--" + key, str(value))]
        return ("cloud-session-enroll", "--holder", source, "--source", source, "--generation", str(generation),
                "--expect-sequence", str(sequence), "--approve", *flags)

    def bind(self, receipt, provider="codex", *, expect=0, data=None, project=None, **changes):
        return self.run_cli(*self.bind_command(receipt, provider),
                            data=data if data is not None else self.hook(**changes), expect=expect, project=project)

    def bind_command(self, receipt, provider="codex"):
        return ("cloud-session-bind", "--holder", provider, "--source", provider,
                "--generation", str(receipt["generation"]), "--enrollment", receipt["id"])

    def hook(self, **changes):
        hook = {"session_id": self.session, "hook_event_name": "SessionStart", "source": "startup",
                "cwd": str(self.worktree), "transcript_path": None}
        hook.update(changes)
        return json.dumps(hook)

    def run_with_change(self, command, change, *, target="cloud_files", data=""):
        main = runpy.run_path(str(SUP))["main"]
        namespace = main.__globals__
        verify = namespace[target]

        def verify_and_change(*args):
            result = verify(*args)
            change()
            return result

        stdin = io.TextIOWrapper(io.BytesIO(data.encode()))
        with patch.dict("os.environ", self.env, clear=True), patch("sys.stdin", stdin), \
                patch.dict(namespace, {target: verify_and_change}), redirect_stderr(io.StringIO()) as err, \
                redirect_stdout(io.StringIO()) as out:
            code = main(["--project", self.project, *command])
        return code, out.getvalue(), err.getvalue()

    def codex_path(self, time="12-30-13"):
        return self.provider_root / "2026/12/11" / f"rollout-2026-12-11T{time}-{self.session}.jsonl"

    def test_codex_start_and_late_path_retries_do_not_change_checkpoint(self):
        self.initialize()
        checkpoint = self.run_cli("handover-read")
        receipt = self.enroll()
        self.assertEqual(self.enroll(), receipt)
        self.assertIsNone(receipt["session"])
        self.bind(receipt, hook_event_name="SessionEnd", expect=4)
        started = self.bind(receipt)
        self.assertEqual(started["session"], self.session)
        self.assertFalse(started["path_bound"])
        self.assertEqual(self.bind(receipt), started)
        path = self.codex_path()
        path.parent.mkdir(parents=True)
        # A regular native file may be opaque here. This stage never parses or publishes it.
        path.write_text("private transcript content outside enrollment")
        ended = self.bind(receipt, hook_event_name="SessionEnd", transcript_path=str(path))
        self.assertTrue(ended["path_bound"])
        self.assertEqual(self.bind(receipt, hook_event_name="SessionEnd", transcript_path=str(path)), ended)
        self.assertEqual(self.enroll(), ended)
        self.bind(receipt, transcript_path=str(self.codex_path("13-30-13")), expect=4)
        self.bind(receipt, session_id=self.other_session, expect=4)
        self.bind(receipt, project="other", expect=3)
        self.assertEqual(self.run_cli("handover-read"), checkpoint)
        events = [entry["event"] for entry in self.run_cli("journal")]
        self.assertEqual(events.count("cloud_session_enrolled"), 1)
        self.assertEqual(events.count("cloud_session_bound"), 2)

    def test_claude_root_only_and_scoped_path(self):
        self.initialize("claude")
        receipt = self.enroll("claude")
        path = self.provider_root / f"{self.session}.jsonl"
        foreign = self.state.parent / f"{self.session}.jsonl"
        foreign.write_text("outside approved provider directory")
        for update in ({"source": "resume"}, {"source": "fork"}, {"agent_id": "child"},
                       {"hook_event_name": "SubagentStart"}, {"is_sidechain": True}):
            with self.subTest(update=update):
                self.bind(receipt, "claude", transcript_path=str(path), expect=2, **update)
        self.bind(receipt, "claude", transcript_path=str(foreign), expect=4)
        self.bind(receipt, "claude", transcript_path=str(path), cwd=str(self.repo), expect=4)
        path.symlink_to(foreign)
        self.bind(receipt, "claude", transcript_path=str(path), expect=4)
        path.unlink()
        bound = self.bind(receipt, "claude", transcript_path=str(path))
        self.assertTrue(bound["path_bound"])
        self.bind(receipt, "claude", data='{"session_id":"x","session_id":"y"}', expect=2)
        self.bind(receipt, "claude", data=" " * (16 * 1024 + 1), expect=2)

    def test_enrollment_requires_active_approved_assignment_and_exact_git_project(self):
        self.enroll(expect=3)
        self.initialize()
        self.enroll(sequence=2, expect=4)
        self.enroll(assignment="other", expect=4)
        self.enroll(task="other", expect=4)
        other = self.state.parent / "other"
        self.git("init", "-q", str(other))
        self.git("commit", "-q", "--allow-empty", "-m", "foreign", cwd=other)
        self.enroll(worktree=other, expect=4)
        # A second checkout of the same Git project still needs this exact enrollment revision.
        self.git("commit", "-q", "--allow-empty", "-m", "new", cwd=self.worktree)
        self.enroll(expect=4)
        self.git("reset", "-q", "--hard", self.revision, cwd=self.worktree)
        self.checkpoint["tasks"][0]["state"] = "blocked"
        self.save(sequence=1)
        self.enroll(sequence=2, expect=4)

    def test_bind_refuses_plan_revision_root_and_checkpoint_drift(self):
        self.initialize()
        receipt = self.enroll()
        self.plan_path.write_bytes(self.plan + b"extra\n")
        self.bind(receipt, expect=4)
        self.plan_path.write_bytes(self.plan)
        self.git("commit", "-q", "--allow-empty", "-m", "different revision", cwd=self.worktree)
        self.bind(receipt, expect=4)
        self.git("reset", "-q", "--hard", self.revision, cwd=self.worktree)
        original_root = self.provider_root.with_name("original-transcripts")
        self.provider_root.rename(original_root)
        self.provider_root.mkdir()
        self.bind(receipt, expect=4)
        self.provider_root.rmdir()
        original_root.rename(self.provider_root)
        self.save(sequence=1)
        self.bind(receipt, expect=4)
        self.enroll(sequence=2, expect=4)

    def test_transfer_fences_old_receipt_and_old_approval(self):
        self.initialize()
        receipt = self.enroll()
        self.run_cli("transfer", "--to", "claude")
        self.bind(receipt, expect=3)
        self.enroll(expect=3)
        self.enroll("claude", generation=2, expect=4)
        self.checkpoint["assignments"][0]["source"] = "claude"
        self.save("claude", generation=2, sequence=1)
        second = self.enroll("claude", generation=2, sequence=2)
        self.assertNotEqual(second["id"], receipt["id"])
        self.bind(dict(second, id=receipt["id"]), "claude", expect=4)
        self.assertEqual(self.bind(second, "claude")["session"], self.session)

    def test_concurrent_distinct_session_hooks_bind_only_one(self):
        self.initialize()
        receipt = self.enroll()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda session: self.bind(receipt, expect=None, session_id=session),
                                    (self.session, self.other_session)))
        self.assertEqual(sorted(row.returncode for row in results), [0, 4])
        winner = next(json.loads(row.stdout) for row in results if row.returncode == 0)
        self.assertEqual(self.enroll(), winner)

    def test_existing_ledger_picks_up_enrollment_table_without_checkpoint_changes(self):
        self.initialize()
        before = self.run_cli("handover-read")
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("DROP TABLE cloud_session_enrollments")
        self.assertIsNone(self.enroll()["session"])
        self.assertEqual(self.run_cli("handover-read"), before)

    def test_plan_changed_during_path_verification_never_binds_session(self):
        self.initialize()
        receipt = self.enroll()
        code, _, err = self.run_with_change(
            self.bind_command(receipt), lambda: self.plan_path.write_bytes(self.plan + b"extra\n"),
            target="cloud_transcript", data=self.hook(transcript_path=str(self.codex_path())))
        self.assertEqual(code, 4)
        self.assertIn("changed during verification", err)
        self.plan_path.write_bytes(self.plan)
        self.assertEqual(self.enroll(), receipt)

    def test_owner_can_transfer_during_file_verification_and_fences_enroll(self):
        self.initialize()
        code, out, err = self.run_with_change(self.enroll_command(),
                                              lambda: self.run_cli("transfer", "--to", "claude"))
        self.assertEqual((code, out), (3, ""))
        self.assertIn("FENCED", err)
        self.assertNotIn("cloud_session_enrolled", [entry["event"] for entry in self.run_cli("journal")])

    def test_checkpoint_can_advance_during_file_verification_and_fences_bind(self):
        self.initialize()
        receipt = self.enroll()
        code, out, err = self.run_with_change(self.bind_command(receipt), lambda: self.save(sequence=1),
                                              data=self.hook())
        self.assertEqual((code, out), (4, ""))
        self.assertIn("checkpoint changed", err)
        self.assertNotIn("cloud_session_bound", [entry["event"] for entry in self.run_cli("journal")])

    def test_exact_concurrent_retries_reuse_committed_receipt_and_binding(self):
        self.initialize()
        code, out, _ = self.run_with_change(self.enroll_command(), self.enroll)
        self.assertEqual(code, 0)
        receipt = json.loads(out)
        self.assertEqual(self.enroll(), receipt)
        code, out, _ = self.run_with_change(self.bind_command(receipt), lambda: self.bind(receipt), data=self.hook())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["session"], self.session)
        events = [entry["event"] for entry in self.run_cli("journal")]
        self.assertEqual(events.count("cloud_session_enrolled"), 1)
        self.assertEqual(events.count("cloud_session_bound"), 1)
