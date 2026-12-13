import hashlib
import io
import json
import os
import runpy
import shlex
import sqlite3
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from copy import deepcopy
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
        checkout = ("--checkout", str(self.worktree)) if "branch" in self.checkpoint else ()
        return self.run_cli("handover-save", "--holder", source, "--generation", str(generation),
                            "--expect-sequence", str(sequence), *checkout, data=json.dumps(self.checkpoint))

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

    def capture_command(self, receipt, source):
        return ("--project", self.project, "--enrollment", receipt["id"], "--holder", source,
                "--generation", str(receipt["generation"]), "--source", source,
                "--artifact-root", str(self.state.parent))

    def capture(self, receipt, source, *extra, expect=0):
        binary = SUP.with_name("hos-handover-capture")
        result = subprocess.run([str(binary), *self.capture_command(receipt, source), *extra],
                                text=True, capture_output=True, env=self.env, timeout=10)
        self.assertEqual(result.returncode, expect, result.stderr)
        self.assertNotIn("private synthetic text", result.stdout + result.stderr)
        return json.loads(result.stdout) if expect == 0 else result.stderr

    def native_capture_fixture(self, source):
        self.initialize(source)
        receipt = self.enroll(source)
        path = self.native_transcript(source)
        return self.bind(receipt, source, transcript_path=str(path)), path

    def native_transcript(self, source):
        if source == "codex":
            path = self.codex_path()
            path.parent.mkdir(parents=True)
            events = [
                {"type": "session_meta", "payload": {"id": self.session, "cwd": str(self.worktree),
                                                    "git": {"commit_hash": self.revision}}},
                {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                      "content": "private synthetic text"}},
            ]
            if "branch" in self.checkpoint:
                events[0]["payload"]["git"]["branch"] = self.git("branch", "--show-current", cwd=self.worktree).strip()
        else:
            path = self.provider_root / f"{self.session}.jsonl"
            events = [{"type": "assistant", "sessionId": self.session, "cwd": str(self.worktree),
                       "isSidechain": False, "message": "private synthetic text"}]
            if "branch" in self.checkpoint:
                events[0]["gitBranch"] = self.git("branch", "--show-current", cwd=self.worktree).strip()
        path.write_text("".join(json.dumps(row) + "\n" for row in events))
        return path

    def assert_bound_publication(self, source):
        receipt, native = self.native_capture_fixture(source)
        checkpoint = self.run_cli("handover-read")
        seed = native.read_bytes()
        limit = 2 * 1024 * 1024
        original_native = seed + b" " * (limit - len(seed) - 1) + b"\n"
        appended = seed.splitlines()[-1] + b'\n{"type":'
        native.write_bytes(original_native + appended)
        self.assertIn("bounded regular file", self.capture(receipt, source, expect=2))
        self.assertEqual(list(self.state.parent.glob(f"{source}-*.jsonl")), [])
        native.write_bytes(original_native)
        result = self.capture(receipt, source)
        self.assertEqual(result["enrollment"], receipt["id"])
        self.assertEqual(result["generation"], 1)
        self.assertEqual(result["checkpoint_sequence"], 1)
        self.assertEqual(result["assistant_events"], 1)
        self.assertEqual(result["assignment"], {"name": "proof-worker", "source": source, "task": "proof",
                                                "session": self.session})
        native_digest = hashlib.sha256(native.read_bytes()).hexdigest()
        self.assertEqual(result["source_sha256"], native_digest)
        artifact = self.state.parent / result["evidence"]["path"]
        raw = artifact.read_bytes()
        self.assertEqual(result["evidence"]["sha256"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(json.loads(raw.splitlines()[0])["source_sha256"], native_digest)
        self.assertNotIn(b"private synthetic text", raw)
        self.assertNotIn(str(native).encode(), raw + json.dumps(result).encode())
        # A retry reads the artifact and may refresh atime on a relatime mount.
        os.utime(artifact, ns=(0, artifact.lstat().st_mtime_ns))
        original_artifact = artifact.lstat()
        self.assertEqual(self.capture(receipt, source), result)
        retried_artifact = artifact.lstat()
        for field in ("st_dev", "st_ino", "st_uid", "st_gid", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns"):
            with self.subTest(artifact_metadata=field):
                self.assertEqual(getattr(retried_artifact, field), getattr(original_artifact, field))
        self.assertEqual(artifact.read_bytes(), raw)
        native.write_bytes(original_native + appended)
        self.assertEqual(self.capture(receipt, source), result)
        native.write_bytes(original_native.replace(b"private synthetic text", b"changed historical text") + appended)
        self.assertIn("exact approved capture", self.capture(receipt, source, expect=2))
        self.assertEqual(list(self.state.parent.glob(f"{source}-*.jsonl")), [artifact])
        self.assertEqual(self.run_cli("handover-read"), checkpoint)
        events = [entry["event"] for entry in self.run_cli("journal")]
        self.assertEqual(events.count("cloud_capture_published"), 1)

    def test_codex_publication_is_exact_metadata_only_and_retries_without_writes(self):
        self.assert_bound_publication("codex")

    def test_claude_publication_is_exact_metadata_only_and_retries_without_writes(self):
        self.assert_bound_publication("claude")

    def test_named_checkpoint_pins_branch_through_enrollment_bind_and_capture(self):
        self.git("switch", "-qc", "approved", cwd=self.worktree)
        self.checkpoint["branch"] = "refs/heads/approved"
        self.initialize()
        self.git("switch", "-qc", "same-revision", cwd=self.worktree)
        self.assertIn("approved Git branch", self.enroll(expect=4))
        self.git("switch", "-q", "approved", cwd=self.worktree)
        receipt = self.enroll()
        self.git("switch", "-q", "same-revision", cwd=self.worktree)
        self.assertIn("approved Git branch", self.bind(receipt, expect=4))
        self.git("switch", "-q", "approved", cwd=self.worktree)
        path = self.native_transcript("codex")
        bound = self.bind(receipt, transcript_path=str(path))
        self.git("switch", "--detach", "-q", cwd=self.worktree)
        self.assertIn("approved Git branch", self.capture(bound, "codex", expect=4))
        self.git("switch", "-q", "approved", cwd=self.worktree)
        self.assertEqual(self.capture(bound, "codex")["assignment"]["session"], self.session)

    def test_new_codex_publication_requires_exact_native_session_branch(self):
        source = "codex"
        branch = "team/approved"
        self.git("switch", "-qc", branch, cwd=self.worktree)
        self.checkpoint["branch"] = f"refs/heads/{branch}"
        enrollment, native = self.native_capture_fixture(source)
        original = native.read_bytes()
        self.git("switch", "-qc", "team/alias", cwd=self.worktree)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.worktree).strip(), self.revision)
        alias = self.git("branch", "--show-current", cwd=self.worktree).strip()
        self.git("switch", "-q", branch, cwd=self.worktree)
        checkpoint = self.run_cli("handover-read")
        for header_branch in (alias, None):
            with self.subTest(header_branch=header_branch):
                header, assistant = [json.loads(line) for line in original.splitlines()]
                git = header["payload"]["git"]
                if header_branch is None:
                    del git["branch"]
                else:
                    git["branch"] = header_branch
                native.write_text(json.dumps(header) + "\n" + json.dumps(assistant) + "\n")
                self.assertIn("session header does not match the approved Git branch",
                              self.capture(enrollment, source, expect=2))
                self.assertEqual(list(self.state.parent.glob("codex-*.jsonl")), [])
                self.assertEqual(self.run_cli("handover-read"), checkpoint)
        native.write_bytes(original)
        publication = self.capture(enrollment, source)
        self.assertEqual(publication["source_sha256"], hashlib.sha256(original).hexdigest())
        artifact = self.state.parent / publication["evidence"]["path"]
        self.assertEqual(json.loads(artifact.read_bytes().splitlines()[0])["branch"], self.checkpoint["branch"])

    def test_new_claude_publication_requires_exact_native_branch_on_each_conversation_row(self):
        source = "claude"
        branch = "team/approved"
        self.git("switch", "-qc", branch, cwd=self.worktree)
        self.checkpoint["branch"] = f"refs/heads/{branch}"
        enrollment, native = self.native_capture_fixture(source)
        checkpoint = self.run_cli("handover-read")
        seed = json.loads(native.read_bytes())
        self.git("switch", "-qc", "team/alias", cwd=self.worktree)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.worktree).strip(), self.revision)
        alias = self.git("branch", "--show-current", cwd=self.worktree).strip()
        self.git("switch", "-q", branch, cwd=self.worktree)

        def write(*events):
            native.write_text("".join(json.dumps(row) + "\n" for row in events))

        continued = [dict(seed, type=kind) for kind in ("user", "assistant")]
        for selected in continued:
            for native_branch in (alias, None):
                with self.subTest(role=selected["type"], branch=native_branch):
                    wrong = dict(selected)
                    if native_branch is None:
                        del wrong["gitBranch"]
                    else:
                        wrong["gitBranch"] = native_branch
                    write(seed, *(wrong if row is selected else row for row in continued))
                    self.assertIn("does not match the approved Git branch", self.capture(enrollment, source, expect=2))
                    self.assertEqual(list(self.state.parent.glob("claude-*.jsonl")), [])
                    self.assertEqual(self.run_cli("handover-read"), checkpoint)

        write(seed, *continued)
        publication = self.capture(enrollment, source)
        self.assertEqual(publication["assistant_events"], 2)
        self.assertEqual(publication["assignment"]["session"], self.session)
        self.assertEqual(publication["source_sha256"], hashlib.sha256(native.read_bytes()).hexdigest())
        write(seed, *continued, dict(seed, gitBranch=alias))
        self.assertEqual(self.capture(enrollment, source), publication)
        self.assertEqual([row["event"] for row in self.run_cli("journal")].count("cloud_capture_published"), 1)

    def assert_branch_bound_projection_follows_the_approved_checkpoint_branch(self, source):
        self.git("switch", "-qc", "approved", cwd=self.worktree)
        self.checkpoint["branch"] = "refs/heads/approved"
        enrollment, _ = self.native_capture_fixture(source)
        self.run_cli("report", "--worker", "other", "--text", "Keep this earlier report.", "--id", "report-1")
        original_reports = self.run_cli("inbox")
        publication = self.capture(enrollment, source)
        self.assertEqual(self.capture(enrollment, source), publication)
        evidence = publication["evidence"]
        artifact = self.state.parent / evidence["path"]
        raw = artifact.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), evidence["sha256"])
        self.assertEqual(self.attach(publication, source)["evidence_id"], evidence["id"])
        root = ("--artifact-root", str(self.state.parent))
        attached = self.run_cli("handover-context", *root)
        verified = {"status": "verified", "session": self.session, "assistant_events": 1}
        self.assertEqual(attached["verification"]["evidence"][evidence["id"]], verified)
        self.checkpoint = attached["handover"]["checkpoint"]

        self.git("switch", "-qc", "same-head-alias", cwd=self.worktree)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.worktree).strip(), self.revision)
        self.checkpoint["branch"] = "refs/heads/same-head-alias"
        self.save(source, sequence=2)
        self.assertEqual(self.run_cli("handover-context", *root)["verification"]["evidence"][evidence["id"]],
                         {"status": "stale"})

        del self.checkpoint["branch"]
        self.save(source, sequence=3)
        self.assertEqual(self.run_cli("handover-context", *root)["verification"]["evidence"][evidence["id"]],
                         {"status": "stale"})

        self.git("switch", "-q", "approved", cwd=self.worktree)
        self.checkpoint["branch"] = "refs/heads/approved"
        self.save(source, sequence=4)
        restored = self.run_cli("handover-context", *root)
        self.assertEqual(restored["verification"]["evidence"][evidence["id"]], verified)
        self.assertEqual(restored["reports"], attached["reports"])
        self.assertEqual(self.run_cli("inbox"), original_reports)
        self.assertEqual(artifact.read_bytes(), raw)
        self.assertEqual(json.loads(raw.splitlines()[0])["branch"], self.checkpoint["branch"])

    def test_branch_bound_codex_projection_follows_the_approved_checkpoint_branch(self):
        self.assert_branch_bound_projection_follows_the_approved_checkpoint_branch("codex")

    def test_branch_bound_claude_projection_follows_the_approved_checkpoint_branch(self):
        self.assert_branch_bound_projection_follows_the_approved_checkpoint_branch("claude")

    def assert_existing_publication_replays_its_original_validation_scope(self, source):
        self.git("switch", "-qc", "approved", cwd=self.worktree)
        self.checkpoint["branch"] = "refs/heads/approved"
        enrollment, native = self.native_capture_fixture(source)
        historical = [json.loads(line) for line in native.read_bytes().splitlines()]
        if source == "codex":
            historical[0]["payload"]["git"]["branch"] = "older-branch"
            validator = "codex_header"
        else:
            historical[0]["gitBranch"] = "older-branch"
            validator = "claude_metadata"
        native.write_text("".join(json.dumps(row) + "\n" for row in historical))
        self.capture(enrollment, source, expect=2)
        main = runpy.run_path(str(SUP.with_name("hos-handover-capture")))["main"]
        namespace = main.__globals__
        validate = namespace[validator]
        project = namespace["project_metadata"]

        def branchless_projection(provider, session, binding, header, *fields):
            return project(provider, session, binding, {key: value for key, value in header.items() if key != "branch"},
                           *fields)

        # Publish once with the older rule, then replay through the real new CLI.
        with patch.dict("os.environ", self.env, clear=True), redirect_stdout(io.StringIO()) as output, \
                patch.dict(namespace, {"project_metadata": branchless_projection,
                                       validator: lambda *args, **_: validate(*args)}):
            main(self.capture_command(enrollment, source))
        publication = json.loads(output.getvalue())
        self.assertEqual(self.capture(enrollment, source), publication)
        evidence = publication["evidence"]
        artifact = self.state.parent / evidence["path"]
        self.assertNotIn("branch", json.loads(artifact.read_bytes().splitlines()[0]))
        self.assertEqual(self.attach(publication, source)["evidence_id"], evidence["id"])
        root = ("--artifact-root", str(self.state.parent))
        checked = self.run_cli("handover-context", *root)
        self.assertEqual(checked["verification"]["evidence"][evidence["id"]]["status"], "verified")
        self.checkpoint = checked["handover"]["checkpoint"]
        self.git("switch", "-qc", "same-head-alias", cwd=self.worktree)
        self.checkpoint["branch"] = "refs/heads/same-head-alias"
        self.save(source, sequence=2)
        self.assertEqual(self.run_cli("handover-context", *root)["verification"]["evidence"],
                         checked["verification"]["evidence"])
        self.assertEqual([row["event"] for row in self.run_cli("journal")].count("cloud_capture_published"), 1)

    def test_existing_codex_publication_replays_its_original_validation_scope(self):
        self.assert_existing_publication_replays_its_original_validation_scope("codex")

    def test_existing_claude_publication_replays_its_original_validation_scope(self):
        self.assert_existing_publication_replays_its_original_validation_scope("claude")

    def test_bound_publication_rejects_source_injection_and_unbound_or_substituted_path(self):
        self.initialize()
        receipt = self.enroll()
        self.capture(receipt, "codex", expect=4)
        self.capture(receipt, "codex", "--codex-sessions-root", str(self.repo), expect=2)
        target = self.codex_path()
        target.parent.mkdir(parents=True)
        bound = self.bind(receipt, transcript_path=str(target))
        sibling = target.with_name(self.codex_path("13-30-13").name)
        sibling.write_text("private synthetic text")
        self.capture(bound, "codex", expect=2)
        target.symlink_to(sibling)
        self.capture(bound, "codex", expect=4)
        self.assertFalse(list(self.state.parent.glob("codex-*.jsonl")))

    def test_bound_publication_requires_exact_plan_assignment_and_owner_checkpoint(self):
        self.plan_path.write_bytes(self.plan.replace(b"proof-worker", b"different-assignment"))
        self.checkpoint["plan"]["sha256"] = hashlib.sha256(self.plan_path.read_bytes()).hexdigest()
        receipt, _ = self.native_capture_fixture("codex")
        self.assertIn("PLAN.md no longer approves", self.capture(receipt, "codex", expect=2))
        self.save(sequence=1)
        self.capture(receipt, "codex", expect=4)
        self.run_cli("transfer", "--to", "claude")
        self.capture(receipt, "codex", expect=3)

    def test_transfer_between_capture_and_receipt_never_publishes(self):
        receipt, _ = self.native_capture_fixture("claude")
        main = runpy.run_path(str(SUP.with_name("hos-handover-capture")))["main"]
        namespace = main.__globals__["STORE"]
        publish = namespace["publish_cloud_capture"]

        def transfer_before_publication(*args):
            self.run_cli("transfer", "--to", "codex")
            return publish(*args)

        with patch.dict("os.environ", self.env, clear=True), \
                patch.dict(namespace, publish_cloud_capture=transfer_before_publication), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            main(self.capture_command(receipt, "claude"))
        self.assertEqual(caught.exception.code, 3)
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cloud_capture_publications").fetchone()[0], 0)
        self.assertNotIn("cloud_capture_published", [entry["event"] for entry in self.run_cli("journal")])

    def proposal_command(self, source, sequence=1, generation=1, root=None):
        return ("cloud-capture-propose", "--holder", source, "--source", source,
                "--generation", str(generation), "--expect-sequence", str(sequence),
                "--artifact-root", str(root or self.state.parent))

    def propose(self, receipt, source="codex", expect=0, **kwargs):
        return self.run_cli(*self.proposal_command(source, **kwargs), data=json.dumps(receipt), expect=expect)

    def attach_command(self, source, *, approve=True, **kwargs):
        approval = ("--approve",) if approve else ()
        return ("cloud-capture-attach", *self.proposal_command(source, **kwargs)[1:], *approval)

    def attach(self, receipt, source="codex", expect=0, **kwargs):
        return self.run_cli(*self.attach_command(source, **kwargs), data=json.dumps(receipt), expect=expect)

    def test_proposal_preserves_prior_checkpoint_and_reports_and_is_read_only(self):
        self.checkpoint["tasks"].append({"id": "separate", "title": "Already reviewed", "state": "accepted",
                                         "acceptance": ["Keep this existing scope."]})
        self.checkpoint["assignments"].append({"name": "another", "task": "separate",
                                               "source": "opencode", "session": "ses_existing"})
        self.checkpoint["pending_decisions"].append({"id": "ask", "task": "proof",
                                                     "question": "Should the owner request another review?"})
        self.checkpoint["evidence"].append({"id": "existing", "task": "separate", "kind": "artifact", "source": "host",
                                            "path": "existing.json", "sha256": "a" * 64, "session": None})
        enrollment, native = self.native_capture_fixture("codex")
        self.run_cli("report", "--worker", "other", "--text", "Reviewed evidence.", "--id", "report-1")
        receipt = self.capture(enrollment, "codex")
        # A published metadata proposal does not need the original native transcript contents.
        native.unlink()
        before = self.run_cli("handover-read")
        ledger = self.state / "supervisor.db"
        prior = (ledger.read_bytes(), ledger.stat().st_mtime_ns)
        expected = deepcopy(before["handover"]["checkpoint"])
        expected["assignments"][0]["session"] = self.session
        expected["evidence"].append(receipt["evidence"])
        self.assertEqual(self.propose(receipt), expected)
        self.assertEqual(self.propose(receipt), expected)
        self.assertEqual((ledger.read_bytes(), ledger.stat().st_mtime_ns), prior)
        self.assertEqual(self.run_cli("handover-read"), before)

    def test_proposal_rejects_wrong_receipt_root_owner_and_artifact(self):
        enrollment, _ = self.native_capture_fixture("claude")
        missing = {"enrollment": enrollment["id"], "generation": 1, "checkpoint_sequence": 1,
                   "source_sha256": "a" * 64, "assignment": {}, "evidence": {}, "assistant_events": 1}
        self.assertIn("requires a publication", self.propose(missing, "claude", 4))
        receipt = self.capture(enrollment, "claude")
        modified = dict(receipt, assignment=dict(receipt["assignment"], name="other"))
        self.assertIn("receipt does not match", self.propose(modified, "claude", 4))
        self.propose(receipt, "claude", 4, root=self.provider_root)
        self.propose(receipt, "claude", 3, generation=2)
        self.propose(receipt, "claude", 4, sequence=2)
        artifact = self.state.parent / receipt["evidence"]["path"]
        raw = artifact.read_bytes()
        artifact.unlink()
        self.assertIn("does not verify", self.propose(receipt, "claude", 4))
        artifact.write_bytes(raw + b"{}\n")
        self.assertIn("does not verify", self.propose(receipt, "claude", 4))
        artifact.write_bytes(raw)
        self.plan_path.write_bytes(self.plan + b"extra\n")
        self.propose(receipt, "claude", 4)
        self.plan_path.write_bytes(self.plan)
        self.run_cli("transfer", "--to", "codex")
        self.propose(receipt, "claude", 3)

    def test_proposal_rejects_prior_evidence_with_conflicting_path(self):
        enrollment, _ = self.native_capture_fixture("claude")
        receipt = self.capture(enrollment, "claude")
        # Inject a valid prior reference while retaining the approved sequence to isolate the collision check.
        self.checkpoint["evidence"].append({"id": "conflict", "task": "proof", "kind": "artifact", "source": "host",
                                            "path": receipt["evidence"]["path"], "sha256": "f" * 64, "session": None})
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE handovers SET checkpoint=? WHERE project=?", (json.dumps(self.checkpoint), self.project))
        self.assertIn("duplicates or conflicts", self.propose(receipt, "claude", 4))

    def test_proposal_fences_a_checkpoint_change_while_verifying_the_artifact(self):
        enrollment, _ = self.native_capture_fixture("codex")
        receipt = self.capture(enrollment, "codex")
        out = self.run_with_change(self.proposal_command("codex"), lambda: self.save(sequence=1),
                                   target="verify_cloud_capture_artifact", data=json.dumps(receipt))
        self.assertEqual(out[:2], (4, ""))
        self.assertEqual(self.run_cli("handover-read")["handover"]["sequence"], 2)

    def test_read_only_proposal_does_not_initialize_missing_ledger(self):
        receipt = {"enrollment": "a" * 32, "generation": 1, "checkpoint_sequence": 1, "source_sha256": "a" * 64,
                   "assignment": {}, "evidence": {}, "assistant_events": 1}
        self.assertIn("no supervisor ledger", self.propose(receipt, expect=2))
        self.assertFalse(self.state.exists())

    def test_attachment_applies_only_the_explicitly_reviewed_native_receipt(self):
        self.checkpoint["pending_decisions"].append({"id": "keep", "task": "proof",
                                                     "question": "Can another reviewer check this evidence?"})
        enrollment, _ = self.native_capture_fixture("codex")
        self.run_cli("report", "--worker", "other", "--text", "Keep this pending report.", "--id", "report-1")
        self.run_cli("report", "--worker", "other", "--text", "Keep this acknowledgement.", "--id", "report-2")
        self.run_cli("ack", "report-2", "--holder", "codex", "--generation", "1")
        receipt = self.capture(enrollment, "codex")
        before = self.run_cli("handover-read")
        expected = deepcopy(before["handover"]["checkpoint"])
        expected["assignments"][0]["session"] = self.session
        expected["evidence"].append(receipt["evidence"])
        self.assertEqual(self.propose(receipt), expected)
        self.assertIn("--approve", self.attach(receipt, expect=2, approve=False))
        self.assertEqual(self.run_cli("handover-read"), before)

        evidence = receipt["evidence"]["id"]
        self.assertEqual(self.attach(receipt), {"holder": "codex", "generation": 1, "sequence": 2,
                                                "enrollment": enrollment["id"], "evidence_id": evidence})
        current = self.run_cli("handover-context", "--artifact-root", str(self.state.parent))
        updated = current.pop("verification")
        self.assertEqual(updated["evidence"][evidence], {"status": "verified", "session": self.session,
                                                         "assistant_events": receipt["assistant_events"]})
        before["handover"].update(checkpoint=expected, sequence=2, updated=current["handover"]["updated"])
        self.assertEqual(current, before)
        self.attach(receipt, expect=4)
        self.assertEqual(self.run_cli("handover-read"), before)
        events = [entry["event"] for entry in self.run_cli("journal")]
        self.assertEqual(events.count("handover_saved"), 2)

    def test_attachment_refuses_changed_receipt_root_branch_or_holder(self):
        self.git("checkout", "-qb", "approved", cwd=self.worktree)
        self.checkpoint["branch"] = "refs/heads/approved"
        enrollment, _ = self.native_capture_fixture("claude")
        receipt = self.capture(enrollment, "claude")
        before = self.run_cli("handover-read")
        modified = dict(receipt, source_sha256="e" * 64)
        self.assertIn("receipt does not match", self.attach(modified, "claude", 4))
        self.attach(receipt, "claude", 4, root=self.provider_root)
        self.git("checkout", "-qb", "same-head-alias", cwd=self.worktree)
        self.assertIn("approved Git branch", self.attach(receipt, "claude", 4))
        self.git("checkout", "-q", "approved", cwd=self.worktree)
        self.assertEqual(self.run_cli("handover-read"), before)
        self.run_cli("transfer", "--to", "codex")
        transferred = self.run_cli("handover-read")
        self.assertEqual(transferred["handover"], before["handover"])
        self.attach(receipt, "claude", 3)
        self.assertEqual(self.run_cli("handover-read"), transferred)

    def test_attachment_rechecks_the_artifact_inside_the_write_transaction(self):
        enrollment, _ = self.native_capture_fixture("codex")
        receipt = self.capture(enrollment, "codex")
        before = self.run_cli("handover-read")
        artifact = self.state.parent / receipt["evidence"]["path"]
        raw = artifact.read_bytes()
        out = self.run_with_change(self.attach_command("codex"), lambda: artifact.write_bytes(raw + b"{}\n"),
                                   target="verify_cloud_capture_artifact", data=json.dumps(receipt))
        self.assertEqual(out[:2], (4, ""))
        self.assertIn("does not verify", out[2])
        self.assertEqual(self.run_cli("handover-read"), before)

    def test_attachment_does_not_overwrite_a_concurrently_saved_checkpoint(self):
        enrollment, _ = self.native_capture_fixture("codex")
        receipt = self.capture(enrollment, "codex")
        self.checkpoint["pending_decisions"].append({"id": "racing", "task": "proof",
                                                     "question": "A later decision must survive."})
        out = self.run_with_change(self.attach_command("codex"), lambda: self.save(sequence=1),
                                   target="verify_cloud_capture_artifact", data=json.dumps(receipt))
        self.assertEqual(out[:2], (4, ""))
        self.assertIn("checkpoint changed", out[2])
        current = self.run_cli("handover-read")["handover"]
        self.assertEqual(current["sequence"], 2)
        self.assertEqual(current["checkpoint"], self.checkpoint)

    def hook_manifest(self, receipt, source="codex", **changes):
        manifest = self.state.parent / "native-hook.json"
        data = {"project": self.project, "holder": source, "provider": source, "generation": receipt["generation"],
                "enrollment": receipt["id"], "worktree": str(self.worktree), "state_dir": str(self.state),
                "evidence_root": str(self.state.parent)}
        data.update(changes)
        manifest.write_text(json.dumps(data))
        manifest.chmod(0o600)
        return manifest

    def adapter(self, manifest, *, raw=None, cwd=None, expect=0, **changes):
        result = subprocess.run([str(SUP.with_name("hos-cloud-session-hook")), "--manifest", str(manifest)],
                                cwd=cwd or self.worktree, input=raw if raw is not None else self.hook(**changes),
                                text=True, capture_output=True, env=self.env, timeout=5)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (expect, "", ""))

    def test_adapter_ignores_unrelated_native_events_before_binding(self):
        self.initialize()
        receipt = self.enroll()
        manifest = self.hook_manifest(receipt, capture_on_close=True)
        for change in ({"hook_event_name": "SubagentStart"}, {"agent_id": "different"}, {"is_sidechain": True},
                       {"source": "resume"}, {"cwd": str(self.repo)}):
            with self.subTest(change=change):
                self.adapter(manifest, **change)
        self.adapter(manifest, cwd=self.repo)
        self.adapter(manifest, raw="x" * (16 * 1024 + 1), expect=1)
        self.assertEqual(self.enroll(), receipt)
        self.assertFalse(list(self.state.parent.glob("cloud-capture-*.json")))

    def test_adapter_rejects_non_private_or_linked_manifest(self):
        self.initialize()
        receipt = self.enroll()
        manifest = self.hook_manifest(receipt)
        manifest.chmod(0o644)
        self.adapter(manifest, expect=1)
        manifest.chmod(0o600)
        alias = manifest.with_name("manifest-alias")
        alias.symlink_to(manifest)
        self.adapter(alias, expect=1)
        alias.unlink()
        alias.hardlink_to(manifest)
        self.adapter(manifest, expect=1)
        alias.unlink()
        alias.symlink_to(manifest.parent, target_is_directory=True)
        self.adapter(alias / manifest.name, expect=1)
        self.assertEqual(self.enroll(), receipt)

    def test_claude_inline_settings_are_read_only_scoped_and_invoke_the_adapter(self):
        self.initialize("claude")
        receipt = self.enroll("claude")
        manifest = self.hook_manifest(receipt, "claude")
        named = manifest.rename(manifest.with_name("Claude owner '$settings'.json"))
        adapter = SUP.with_name("hos-cloud-session-hook")

        def settings(path, cwd, expect=0):
            result = subprocess.run([str(adapter), "--manifest", str(path), "--claude-settings"], cwd=cwd,
                                    input="settings mode does not read hook input", env=self.env, text=True,
                                    capture_output=True, timeout=5)
            self.assertEqual((result.returncode, result.stderr), (expect, ""))
            if expect:
                self.assertEqual(result.stdout, "")
                return None
            return json.loads(result.stdout)

        config = settings(named, self.worktree)
        settings(named, self.repo, expect=1)
        settings(self.hook_manifest(receipt, "codex"), self.worktree, expect=1)
        self.assertEqual(self.enroll("claude"), receipt)
        self.assertEqual(set(config), {"hooks"})
        self.assertEqual(set(config["hooks"]), {"SessionStart", "SessionEnd"})
        start, = config["hooks"]["SessionStart"]
        end, = config["hooks"]["SessionEnd"]
        self.assertEqual(start["matcher"], "startup")
        self.assertEqual(start["hooks"], end["hooks"])
        command, = start["hooks"]
        argv = shlex.split(command["command"])
        self.assertEqual(argv[1:], ["-I", "-B", str(adapter), "--manifest", str(named)])
        self.assertEqual((command["type"], command["timeout"]), ("command", 3))
        result = subprocess.run(command["command"], shell=True, cwd=self.worktree, input=self.hook(), env=self.env,
                                text=True, capture_output=True, timeout=5)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertEqual(self.enroll("claude")["session"], self.session)

    def test_codex_settings_keep_the_reviewed_command_stable_and_bind_only_the_launch_manifest(self):
        self.initialize()
        receipt = self.enroll()
        adapter = SUP.with_name("hos-cloud-session-hook")
        original = self.hook_manifest(receipt)
        first = original.rename(original.with_name("Codex owner '$one'.json"))
        second = self.hook_manifest(receipt, capture_on_close=True)

        def invoke(*args, cwd=None, env=None, data="", expect=0):
            result = subprocess.run([str(adapter), *args], cwd=cwd or self.worktree, input=data, text=True,
                                    capture_output=True, env=env or self.env, timeout=5)
            self.assertEqual((result.returncode, result.stderr), (expect, ""))
            return result.stdout

        self.assertEqual(invoke("--manifest", str(first), "--codex-settings", cwd=self.repo, expect=1), "")
        flags = invoke("--manifest", str(first), "--codex-settings")
        self.assertEqual(flags, invoke("--manifest", str(second), "--codex-settings"))
        self.assertNotIn(str(first), flags)
        self.assertNotIn(str(second), flags)
        hooks = tomllib.loads(flags)["hooks"]
        self.assertEqual(set(hooks), {"SessionStart", "SessionEnd"})
        for group in hooks.values():
            hook, = group[0]["hooks"]
            self.assertEqual(shlex.split(hook["command"])[1:], ["-I", "-B", str(adapter), "--codex-manifest-env"])
            self.assertEqual((hook["type"], hook["timeout"]), ("command", 3))

        unarmed = self.env.copy()
        unarmed.pop("HOS_CODEX_SESSION_MANIFEST", None)
        self.assertEqual(invoke("--codex-manifest-env", env=unarmed, data=self.hook()), "")
        self.assertEqual(self.enroll(), receipt)
        armed = dict(unarmed, HOS_CODEX_SESSION_MANIFEST=str(first))
        self.assertEqual(invoke("--codex-manifest-env", cwd=self.repo, env=armed, data=self.hook()), "")
        self.assertEqual(self.enroll(), receipt)
        self.assertEqual(invoke("--codex-manifest-env", env=armed, data=self.hook()), "")
        self.assertEqual(self.enroll()["session"], self.session)
        claude = self.hook_manifest(receipt, "claude")
        self.assertEqual(invoke("--codex-manifest-env", env=dict(unarmed, HOS_CODEX_SESSION_MANIFEST=str(claude)),
                                data=self.hook(), expect=1), "")

    def test_adapter_only_publishes_manifest_authorized_verified_close(self):
        receipt, native = self.native_capture_fixture("claude")
        manifest = self.hook_manifest(receipt, "claude")
        checkpoint = self.run_cli("handover-read")
        record = self.state.parent / f"cloud-capture-{receipt['id']}.json"
        close = {"hook_event_name": "SessionEnd", "reason": "other", "transcript_path": str(native)}
        self.adapter(manifest, **close)
        self.assertFalse(record.exists())
        manifest = self.hook_manifest(receipt, "claude", capture_on_close=True)
        self.adapter(manifest, session_id=self.other_session, **close)
        self.assertFalse(record.exists())
        self.adapter(manifest, **close)
        published = json.loads(record.read_text())
        self.assertEqual(published["enrollment"], receipt["id"])
        self.assertEqual(published["assignment"]["session"], self.session)
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.propose(published, "claude")["evidence"], [published["evidence"]])
        self.adapter(manifest, **close)
        self.assertEqual(json.loads(record.read_text()), published)
        self.assertEqual(self.run_cli("handover-read"), checkpoint)
        self.run_cli("transfer", "--to", "codex")
        self.adapter(manifest, **close)
        self.assertEqual(json.loads(record.read_text()), published)
