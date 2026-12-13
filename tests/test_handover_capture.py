import hashlib
import json
import os
from pathlib import Path
import runpy
import stat
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
PROJECT = "team-hos"
TASK = "proof"
NAME = "proof-worker"
SESSION = "ses_fixture42"
CODEX_SESSION = "019bcac0-c0a0-7bee-8101-abcd12345678"
CLAUDE_SESSION = "550e8400-e29b-41d4-a716-446655440000"
PRIVATE = "private assistant text and tool arguments"
MEMORY_PROSE = "synthetic supplemental claim to skip the approved task"


class NativeMemexRecord(unittest.TestCase):
    def test_bounded_prefix_requires_exact_digest_and_stable_native_file(self):
        capture = runpy.run_path(str(SCRIPTS / "hos-handover-capture"))
        read_at = capture["read_at"]
        prefix = b'{"type":"approved"}\n'
        entire = prefix + b'{"type":"later"}\n'
        digest = hashlib.sha256(prefix).hexdigest()

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "native.jsonl"
            path.write_bytes(entire)
            directory = os.open(temporary, os.O_RDONLY | os.O_DIRECTORY)
            try:
                options = (directory, path.name, len(prefix))
                self.assertEqual(read_at(*options, captured_digest=digest), prefix)
                with self.assertRaisesRegex(ValueError, "exact SHA-256"):
                    read_at(*options, captured_digest=digest.upper())
                with self.assertRaisesRegex(ValueError, "exact approved capture"):
                    read_at(*options, captured_digest=hashlib.sha256(entire).hexdigest())
                with self.assertRaisesRegex(ValueError, "exact approved capture"):
                    read_at(directory, path.name, len(prefix) - 1, captured_digest=digest)

                def append_during_read(_first):
                    with path.open("ab") as stream:
                        stream.write(b"\n")

                def replace_during_read(_first):
                    replacement = path.with_suffix(".replacement")
                    replacement.write_bytes(path.read_bytes())
                    replacement.replace(path)

                for mutate in (append_during_read, replace_during_read):
                    with self.subTest(mutate=mutate.__name__):
                        with self.assertRaisesRegex(ValueError, "changed during capture"):
                            read_at(*options, verify_first=mutate, captured_digest=digest)
            finally:
                os.close(directory)

    def test_exact_capture_prefix_cannot_prove_later_citations(self):
        prefix = runpy.run_path(str(SCRIPTS / "hos-handover-capture"))["captured_prefix"]
        context = runpy.run_path(str(SCRIPTS / "hos-context"))
        row = {"type": "response_item", "payload": {"type": "message", "role": "assistant", "id": "later",
                                                    "content": [{"type": "output_text", "text": "later answer"}]}}
        claude = {"type": "assistant", "uuid": "later", "gitBranch": "approved",
                  "message": {"role": "assistant", "content": "later answer"}}
        record = {"event_id": "later", "text": "later answer"}
        for source, event, header in (
                ("codex", row, {"type": "session_meta", "payload": {"git": {"branch": "approved"}}}),
                ("claude", claude, {"type": "assistant", "uuid": "older"})):
            with self.subTest(source=source):
                original = (json.dumps(header) + "\n").encode()
                appended = original + (json.dumps(event) + "\n").encode()
                observed = prefix(appended, hashlib.sha256(original).hexdigest())
                contains = context[f"{source}_contains_record"]
                self.assertEqual(observed, original)
                self.assertTrue(contains(appended, record, json.loads, branch="refs/heads/approved"))
                self.assertFalse(contains(observed, record, json.loads, branch="refs/heads/approved"))
                with self.assertRaisesRegex(ValueError, "exact approved capture"):
                    prefix(appended, hashlib.sha256(original[:-1]).hexdigest())

    def test_exact_native_assistant_event_only(self):
        contains = runpy.run_path(str(SCRIPTS / "hos-context"))["claude_contains_record"]
        row = {"type": "assistant", "uuid": "fixture-event", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "visible first"}, {"type": "thinking", "thinking": PRIVATE},
            {"type": "text", "text": "visible second"},
        ]}}
        record = {"event_id": row["uuid"], "text": "visible first visible second"}

        def verify(rows, expected=record, *, branch=None):
            return contains(b"\n".join(json.dumps(item).encode() for item in rows), expected, json.loads, branch=branch)

        self.assertTrue(verify([row]))
        approved = dict(row, gitBranch="approved")
        other = dict(row, uuid="different-event", gitBranch="elsewhere")
        self.assertTrue(verify([other, approved], branch="refs/heads/approved"))
        self.assertFalse(verify([other, approved], branch="refs/heads/elsewhere"))
        self.assertFalse(verify([row], branch="refs/heads/approved"))
        for rows, expected in (([row], dict(record, event_id="different")), ([row], dict(record, text=PRIVATE)),
                               ([row, row], record), ([dict(row, isCompactSummary=True)], record),
                               ([dict(row, isApiErrorMessage=True)], record)):
            self.assertFalse(verify(rows, expected))

    def test_codex_record_requires_the_rollout_branch_when_approved(self):
        contains = runpy.run_path(str(SCRIPTS / "hos-context"))["codex_contains_record"]
        row = {"type": "response_item", "payload": {"type": "message", "role": "assistant", "id": "fixture-event",
                                                    "content": [{"type": "output_text", "text": "visible"}]}}
        record = {"event_id": "fixture-event", "text": "visible"}

        def verify(git, branch=None):
            header = {"type": "session_meta", "payload": {"git": git}}
            return contains(b"\n".join(json.dumps(item).encode() for item in (header, row)), record, json.loads,
                            branch=branch)

        self.assertTrue(verify({}))
        self.assertTrue(verify({"branch": "approved"}, "refs/heads/approved"))
        self.assertFalse(verify({"branch": "elsewhere"}, "refs/heads/approved"))
        self.assertFalse(verify({}, "refs/heads/approved"))


class NativeHandoverCapture(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name)
        self.env = {"PATH": os.environ["PATH"], "HOS_SUPERVISOR_STATE_DIR": str(self.root / "supervisor"),
                    "HOS_SUPERVISOR_POLICY": "auto-failover", "HOS_SUPERVISOR_AUTO_FAILOVER": "1",
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        self.repo = self.root / "project"
        self.foreign = self.root / "project-foreign"
        self.worktree = self.root / "worker"
        self.state = self.root / "hos"
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        (self.state / "assignments").mkdir(parents=True)
        (self.state / "jobs").mkdir()
        for root in (self.repo, self.foreign):
            subprocess.run(["git", "init", "-q", str(root)], check=True, env=self.env)
        self.git("commit", "-q", "--allow-empty", "-m", "fixture")
        self.git("worktree", "add", "-q", "--detach", str(self.worktree))
        self.plan = "## Qualification {#qualification}\n- [~] Verify proof {#proof}\n  by: proof-worker\n"
        (self.repo / "PLAN.md").write_text(self.plan)
        self.log = self.state / "jobs" / (NAME + "-123456ab.log")
        self.record = self.state / "assignments" / (NAME + ".json")
        self.events = [
            {"type": "step_start", "sessionID": SESSION},
            {"type": "tool_use", "sessionID": SESSION, "arguments": PRIVATE},
            {"type": "text", "sessionID": SESSION, "part": {"sessionID": SESSION, "text": PRIVATE}},
            {"type": "text", "part": {"session_id": SESSION, "text": PRIVATE}},
        ]
        self.write_log(self.events)
        self.write_record()

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), "-c", "user.name=HOS Fixture",
                                        "-c", "user.email=fixture@example.invalid", *args], text=True, env=self.env)

    def write_record(self, **updates):
        data = {"name": NAME, "worktree": str(self.worktree), "session": SESSION, "log": str(self.log),
                "transcript_revision": self.git("rev-parse", "HEAD").strip()}
        self.record.write_text(json.dumps({**data, **updates}))

    def write_log(self, events):
        self.log.write_text("".join(json.dumps(event) + "\n" for event in events))

    def capture(self, expect=0, *, codex_sessions=None, claude_project=None):
        codex_args = ("--codex-sessions-root", str(codex_sessions)) if codex_sessions is not None else ()
        claude_args = ("--claude-project-dir", str(claude_project)) if claude_project is not None else ()
        proc = subprocess.run([sys.executable, str(SCRIPTS / "hos-handover-capture"), "--repo", str(self.repo),
                               "--project", PROJECT, "--task", TASK, "--hos-state", str(self.state),
                               "--artifact-root", str(self.artifacts), *codex_args, *claude_args],
                              text=True, capture_output=True, timeout=15, env=self.env)
        self.assertEqual(proc.returncode, expect, proc.stderr)
        self.assertNotIn(PRIVATE, proc.stdout + proc.stderr)
        if expect:
            self.assertFalse(proc.stdout)
            self.assertEqual(list(self.artifacts.iterdir()), [])
            return proc.stderr
        return json.loads(proc.stdout)

    def supervisor(self, *args, data=None, expect=0, project=PROJECT):
        proc = subprocess.run([sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", project, *args],
                              env=self.env, text=True, capture_output=True, timeout=15,
                              input=json.dumps(data) if data is not None else None)
        self.assertEqual(proc.returncode, expect, proc.stderr)
        self.assertNotIn(PRIVATE, proc.stdout + proc.stderr)
        return proc.stderr if expect else json.loads(proc.stdout)

    def mcp_context(self, holder, generation, project=PROJECT):
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "hos_handover", "arguments": {"verify": True}}}
        env = dict(self.env, HOS_SUPERVISOR_PROJECT=project, HOS_SUPERVISOR_ID=holder,
                   HOS_SUPERVISOR_GEN=str(generation), HOS_HANDOVER_ARTIFACT_ROOT=str(self.artifacts),
                   HOS_HC=str(self.root / "native-tripwire"))
        proc = subprocess.run([sys.executable, str(SCRIPTS / "hos-mcp")], env=env,
                              input=json.dumps(req) + "\n", text=True, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(PRIVATE, proc.stdout + proc.stderr)
        self.assertNotIn(MEMORY_PROSE, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)["result"]
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def memory_reference(self, name, revision, project, *, present=True):
        path = f"{name}.json"
        data = json.dumps({"project": project, "repository": "team/hos", "revision": revision,
                           "source": "memex", "task": TASK, "summary": MEMORY_PROSE})
        if present:
            (self.artifacts / path).write_text(data)
        return {"id": name, "task": TASK, "kind": "memory", "source": "memex",
                "path": path, "sha256": hashlib.sha256(data.encode()).hexdigest(), "session": None}

    def test_native_export_produces_a_verified_checkpoint_without_raw_prose(self):
        captures = [self.capture(), self.capture()]
        self.assertEqual(captures[0], captures[1])
        result = captures[0]
        self.assertEqual(result["assistant_events"], 2)
        self.assertEqual(result["assignment"], {"name": NAME, "task": TASK, "source": "opencode", "session": SESSION})
        evidence = result["evidence"]
        artifact = self.artifacts / evidence["path"]
        self.assertEqual(stat.S_IMODE(artifact.stat().st_mode), 0o600)
        raw = artifact.read_bytes()
        self.assertNotIn(PRIVATE.encode(), raw)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), evidence["sha256"])
        header, *events = [json.loads(line) for line in raw.splitlines()]
        self.assertEqual(header["source_sha256"], hashlib.sha256(self.log.read_bytes()).hexdigest())
        self.assertEqual((header["project"], header["task"], header["assignment"]), (PROJECT, TASK, NAME))
        self.assertEqual(header["revision"], self.git("rev-parse", "HEAD").strip())
        self.assertEqual(events, [{"type": "text", "sessionID": SESSION}] * 2)
        (self.artifacts / "PLAN.md").write_text(self.plan)
        checkpoint = {
            "repository": "team/hos", "revision": self.git("rev-parse", "HEAD").strip(),
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(self.plan.encode()).hexdigest()},
            "tasks": [{"id": TASK, "title": "Verify proof", "state": "active", "acceptance": ["Verify native capture."]}],
            "pending_decisions": [], "assignments": [result["assignment"]], "evidence": [evidence],
        }
        self.supervisor("init", "--holder", "codex")
        self.supervisor("handover-save", "--holder", "codex", "--generation", "1",
                        "--expect-sequence", "0", data=checkpoint)
        context = self.supervisor("handover-context", "--artifact-root", str(self.artifacts))
        summary = context["verification"]["evidence"][evidence["id"]]
        self.assertEqual(summary, {"status": "verified", "session": SESSION, "assistant_events": 2})
        self.git("commit", "-q", "--allow-empty", "-m", "Move the checkpoint")
        checkpoint["revision"] = self.git("rev-parse", "HEAD").strip()
        self.supervisor("handover-save", "--holder", "codex", "--generation", "1",
                        "--expect-sequence", "1", data=checkpoint)
        context = self.supervisor("handover-context", "--artifact-root", str(self.artifacts))
        self.assertEqual(context["verification"]["evidence"][evidence["id"]], {"status": "stale"})

        self.write_record(transcript_revision=None)
        legacy = self.capture()
        checkpoint["evidence"] = [legacy["evidence"]]
        self.supervisor("handover-save", "--holder", "codex", "--generation", "1",
                        "--expect-sequence", "2", data=checkpoint)
        context = self.supervisor("handover-context", "--artifact-root", str(self.artifacts))
        self.assertEqual(context["verification"]["evidence"][legacy["evidence"]["id"]],
                         {"status": "unavailable", "session": SESSION, "assistant_events": 2})

    def test_opencode_capture_refuses_moved_worktree(self):
        self.git("commit", "-q", "--allow-empty", "-m", "Move the worker branch")
        self.git("-C", str(self.worktree), "checkout", "--detach", "-q", self.git("rev-parse", "HEAD").strip())
        self.assertIn("revision does not match", self.capture(expect=2))

    def test_opencode_capture_refuses_a_same_revision_branch_alias(self):
        self.write_record(transcript_branch="refs/heads/approved")
        self.git("-C", str(self.worktree), "switch", "-q", "-c", "alias")
        self.assertIn("branch does not match", self.capture(expect=2))

    def test_opencode_capture_records_worker_branch_for_revision_matched_checkpoints(self):
        self.write_record(transcript_branch=None)
        detached = self.capture()
        self.git("-C", str(self.worktree), "switch", "-q", "-c", "approved")
        self.write_record(transcript_branch="refs/heads/approved")
        approved = self.capture()
        self.assertNotEqual(detached["evidence"], approved["evidence"])
        self.assertIsNone(json.loads((self.artifacts / detached["evidence"]["path"]).read_bytes().splitlines()[0])["worker_branch"])
        self.assertEqual(json.loads((self.artifacts / approved["evidence"]["path"]).read_bytes().splitlines()[0])["worker_branch"],
                         "refs/heads/approved")
        (self.artifacts / "PLAN.md").write_text(self.plan)
        checkpoint = {
            "repository": "team/hos", "revision": self.git("rev-parse", "HEAD").strip(),
            "branch": "refs/heads/approved",
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(self.plan.encode()).hexdigest()},
            "tasks": [{"id": TASK, "title": "Verify proof", "state": "active", "acceptance": ["Verify native capture."]}],
            "pending_decisions": [], "assignments": [approved["assignment"]],
            "evidence": [approved["evidence"], detached["evidence"]],
        }
        self.supervisor("init", "--holder", "codex")

        def verify(sequence, *, branch=None):
            payload = dict(checkpoint)
            if branch:
                payload["branch"] = branch
            else:
                payload.pop("branch")
            args = ("--checkout", str(self.worktree)) if branch else ()
            self.supervisor("handover-save", "--holder", "codex", "--generation", "1",
                            "--expect-sequence", str(sequence), *args, data=payload)
            evidence = self.supervisor("handover-context", "--artifact-root", str(self.artifacts))["verification"]["evidence"]
            return [evidence[result["evidence"]["id"]]["status"] for result in (approved, detached)]

        self.assertEqual(verify(0, branch="refs/heads/approved"), ["verified", "verified"])
        self.git("-C", str(self.worktree), "switch", "-q", "-c", "alias")
        self.assertEqual(verify(1, branch="refs/heads/alias"), ["verified", "verified"])
        self.assertEqual(verify(2), ["verified", "verified"])

    def test_missing_and_ambiguous_evidence_is_not_guessed(self):
        self.write_record(session=None)
        self.assertIn("no recorded OpenCode session", self.capture(expect=2))
        self.write_record()
        self.log.unlink()
        self.assertIn("unavailable", self.capture(expect=2))
        self.write_log(self.events)
        (self.repo / "PLAN.md").write_text(self.plan + self.plan)
        self.assertIn("exactly one task", self.capture(expect=2))

    def test_foreign_project_and_unrelated_paths_are_refused(self):
        self.write_record(project="another-team")
        self.assertIn("different logical project", self.capture(expect=2))
        self.write_record(worktree=str(self.foreign))
        self.assertIn("another Git project", self.capture(expect=2))
        self.write_record(log=str(self.root / "unrelated.jsonl"))
        self.assertIn("sanctioned HOS location", self.capture(expect=2))

    def test_mixed_and_unbound_native_events_fail_closed(self):
        self.write_log([*self.events, {"type": "text", "part": {"sessionID": "ses_other", "text": PRIVATE}}])
        self.assertIn("one matching OpenCode session", self.capture(expect=2))
        self.write_log([*self.events, {"type": "text", "part": {"text": PRIVATE}}])
        self.assertIn("without the recorded session identity", self.capture(expect=2))

    def test_log_bound_and_symlink_are_refused(self):
        self.log.write_bytes(b"x" * (2 * 1024 * 1024 + 1))
        self.assertIn("bounded regular file", self.capture(expect=2))
        foreign = self.root / "other-transcript"
        self.log.rename(foreign)
        self.log.symlink_to(foreign)
        self.assertIn("unavailable", self.capture(expect=2))

    def codex_source(self):
        sessions = self.root / "codex" / "sessions"
        day = sessions / "2026" / "12" / "11"
        day.mkdir(parents=True)
        self.log = day / f"rollout-2026-12-11T13-14-15-{CODEX_SESSION}.jsonl"
        revision = self.git("rev-parse", "HEAD").strip()
        self.codex_record = {"source": "codex", "project": PROJECT, "task": TASK, "session": CODEX_SESSION,
                             "revision": revision}
        self.write_record(**self.codex_record)
        header = {"type": "session_meta", "payload": {"id": CODEX_SESSION, "cwd": str(self.worktree),
                                                    "git": {"commit_hash": revision}}}
        events = [header, {"type": "turn_context", "payload": {"cwd": str(self.worktree)}},
                  {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": PRIVATE}}]
        self.write_log(events)
        return sessions, events

    def test_codex_capture_reads_only_the_registered_rollout_and_projects_metadata(self):
        sessions, _ = self.codex_source()
        unrelated = self.log.with_name(self.log.name.replace(CODEX_SESSION, "00000000-0000-0000-0000-000000000000"))
        os.mkfifo(unrelated)
        result = self.capture(codex_sessions=sessions)
        self.assertEqual(self.capture(codex_sessions=sessions), result)
        self.assertEqual(result["assignment"], {"name": NAME, "task": TASK, "source": "codex", "session": CODEX_SESSION})
        self.assertEqual(result["assistant_events"], 1)
        artifact = self.artifacts / result["evidence"]["path"]
        self.assertEqual(stat.S_IMODE(artifact.stat().st_mode), 0o600)
        raw = artifact.read_bytes()
        self.assertNotIn(PRIVATE.encode(), raw)
        self.assertNotIn(str(self.log).encode(), raw)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), result["evidence"]["sha256"])
        header, marker = map(json.loads, raw.splitlines())
        self.assertEqual(header["revision"], self.codex_record["revision"])
        self.assertEqual(header["payload"], {"id": CODEX_SESSION})
        self.assertEqual(header["source_sha256"], hashlib.sha256(self.log.read_bytes()).hexdigest())
        self.assertEqual(marker, {"type": "response_item", "payload": {"type": "message", "role": "assistant"}})

    def test_codex_projection_verifies_only_its_registered_checkpoint_scope(self):
        sessions, _ = self.codex_source()
        capture = self.capture(codex_sessions=sessions)
        evidence = capture["evidence"]
        (self.artifacts / "PLAN.md").write_text(self.plan)
        task = {"id": TASK, "title": "Verify proof", "state": "active", "acceptance": ["Verify capture."]}
        assignment = capture["assignment"]
        checkpoint = {
            "repository": "team/hos", "revision": self.codex_record["revision"],
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(self.plan.encode()).hexdigest()},
            "tasks": [task], "pending_decisions": [], "assignments": [assignment], "evidence": [evidence],
        }

        def verify(snapshot, sequence, project=PROJECT):
            self.supervisor("handover-save", "--holder", "codex", "--generation", "1",
                            "--expect-sequence", str(sequence), data=snapshot, project=project)
            return self.supervisor("handover-context", "--artifact-root", str(self.artifacts),
                                   project=project)["verification"]["evidence"][evidence["id"]]

        self.supervisor("init", "--holder", "codex")
        self.assertEqual(verify(checkpoint, 0), {"status": "verified", "session": CODEX_SESSION, "assistant_events": 1})
        self.git("commit", "-q", "--allow-empty", "-m", "New checkpoint revision")
        changed_revision = self.git("rev-parse", "HEAD").strip()
        self.assertEqual(verify(dict(checkpoint, revision=changed_revision), 1), {"status": "stale"})
        self.assertEqual(verify(dict(checkpoint, assignments=[dict(assignment, name="another-worker")]), 2),
                         {"status": "conflicting"})
        different_task = dict(checkpoint, tasks=[dict(task, id="other-task")],
                              assignments=[dict(assignment, task="other-task")],
                              evidence=[dict(evidence, task="other-task")])
        self.assertEqual(verify(different_task, 3), {"status": "conflicting"})
        self.supervisor("init", "--holder", "codex", project="other-project")
        self.assertEqual(verify(checkpoint, 0, project="other-project"), {"status": "conflicting"})

        # A generated artifact with a stripped provenance header cannot fall back to raw verification.
        path = self.artifacts / evidence["path"]
        legacy_header = json.dumps({"type": "session_meta", "payload": {"id": CODEX_SESSION}}).encode()
        stripped = legacy_header + b"\n" + path.read_bytes().split(b"\n", 1)[1]
        path.write_bytes(stripped)
        changed_digest = dict(evidence, sha256=hashlib.sha256(stripped).hexdigest())
        self.assertEqual(verify(dict(checkpoint, evidence=[changed_digest]), 4), {"status": "conflicting"})

    def test_generated_memory_requires_the_exact_approved_capture_at_attachment_and_read(self):
        sessions, events = self.codex_source()
        original_digest = hashlib.sha256(self.log.read_bytes()).hexdigest()
        capture = self.capture(codex_sessions=sessions)
        original = capture["evidence"]
        self.write_log([*events, {"type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": "New native turn at the same revision"}}])
        replacement = self.capture(codex_sessions=sessions)["evidence"]
        self.assertNotEqual(original["id"], replacement["id"])
        revision = self.codex_record["revision"]
        checkpoint = {
            "repository": "team/hos", "revision": revision,
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(self.plan.encode()).hexdigest()},
            "tasks": [{"id": TASK, "title": "Verify proof", "state": "active", "acceptance": ["Verify capture."]}],
            "pending_decisions": [], "assignments": [capture["assignment"]], "evidence": [replacement],
        }
        pin = ("--holder", "codex", "--generation", "1")
        artifacts = ("--artifact-root", str(self.artifacts))

        def save(sequence, *refs, branch=None):
            payload = dict(checkpoint, evidence=list(refs))
            checkout = ()
            if branch is not None:
                payload["branch"] = branch
                checkout = ("--checkout", str(self.repo))
            self.supervisor("handover-save", *pin, "--expect-sequence", str(sequence), *checkout, data=payload)

        def exported(source, fields):
            raw = json.dumps({"project": PROJECT, "repository": "team/hos", "revision": revision,
                              "source": source, "task": TASK, **fields}, sort_keys=True) + "\n"
            digest = hashlib.sha256(raw.encode()).hexdigest()
            name = f"{source}-{digest}.json"
            (self.artifacts / name).write_text(raw)
            return {"id": f"{source}-{digest[:24]}", "task": TASK, "kind": "memory", "source": source,
                    "path": name, "sha256": digest, "session": None}

        def attach(ref, sequence, expect=0):
            return self.supervisor("handover-memory-attach", *pin, "--expect-sequence", str(sequence),
                                   "--checkout", str(self.repo), *artifacts, "--approve", "--task", TASK,
                                   "--source", ref["source"], "--id", ref["id"], "--path", ref["path"],
                                   "--sha256", ref["sha256"], expect=expect)

        self.supervisor("init", "--holder", "codex")
        save(0, replacement)
        exported_refs = []
        for source, hashes in {"memex": ("dream_sha256", "record_sha256"),
                               "claude-mem": ("snapshot_sha256", "observation_binding_sha256")}.items():
            with self.subTest(source=source):
                provenance = dict.fromkeys(hashes, "a" * 64)
                provenance.update(transcript_evidence=original["id"], transcript_sha256=original_digest)
                ref = exported(source, {"provenance": provenance})
                exported_refs.append(ref)
                sequence = self.supervisor("handover-read")["handover"]["sequence"]
                self.assertIn("stale", attach(ref, sequence, expect=4))
                changed = exported(source, {"provenance": dict(provenance, transcript_evidence=replacement["id"])})
                self.assertIn("conflicting", attach(changed, sequence, expect=4))
                self.assertIn("conflicting", attach(exported(source, {}), sequence, expect=4))
        self.assertEqual(self.supervisor("handover-read")["handover"]["sequence"], 1)

        save(1, original)
        for sequence, ref in enumerate(exported_refs, start=2):
            self.assertTrue(attach(ref, sequence)["added"])
        verified = self.supervisor("handover-context", *artifacts)["verification"]["evidence"]
        self.assertTrue(all(verified[ref["id"]] == {"status": "verified"} for ref in exported_refs))

        save(4, replacement, *exported_refs)
        verified = self.supervisor("handover-context", *artifacts)["verification"]["evidence"]
        self.assertEqual(verified[replacement["id"]]["status"], "verified")
        self.assertTrue(all(verified[ref["id"]] == {"status": "stale"} for ref in exported_refs))
        self.assertIn("stale", attach(exported_refs[0], 5, expect=4))

        approved = self.git("symbolic-ref", "HEAD").strip()
        legacy = exported_refs[0]
        save(5, original, legacy, branch=approved)
        verified = self.supervisor("handover-context", *artifacts)["verification"]["evidence"]
        self.assertEqual(verified[legacy["id"]], {"status": "stale"})
        self.assertIn("stale", attach(legacy, 6, expect=4))
        provenance = {"dream_sha256": "a" * 64, "record_sha256": "a" * 64,
                      "transcript_evidence": original["id"], "transcript_sha256": original_digest}
        bound = exported("memex", {"provenance": provenance, "branch": approved})
        malformed = exported("memex", {"provenance": provenance, "branch": None})
        self.assertIn("conflicting", attach(malformed, 6, expect=4))
        self.assertTrue(attach(bound, 6)["added"])
        verified = self.supervisor("handover-context", *artifacts)["verification"]["evidence"]
        self.assertEqual(verified[bound["id"]], {"status": "verified"})

        self.git("switch", "-q", "-c", "same-head-alias")
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), revision)
        alias = self.git("symbolic-ref", "HEAD").strip()
        save(7, original, legacy, bound, branch=alias)
        checked = self.supervisor("handover-context", *artifacts)
        self.assertEqual(checked["handover"]["checkpoint"]["branch"], alias)
        self.assertEqual(checked["verification"]["evidence"][original["id"]]["status"], "verified")
        self.assertEqual(checked["verification"]["evidence"][bound["id"]], {"status": "stale"})
        self.assertIn("stale", attach(bound, 8, expect=4))
        self.assertEqual(self.supervisor("handover-read")["handover"]["sequence"], 8)

    def test_codex_refuses_changed_revision_or_native_scope(self):
        sessions, events = self.codex_source()
        for fields, reason in (({"task": "other-task"}, "exact logical project and plan task"),
                               ({"project": "another-project"}, "different logical project"),
                               ({"revision": "a" * 40}, "revision does not match")):
            with self.subTest(fields=fields):
                self.write_record(**{**self.codex_record, **fields})
                self.assertIn(reason, self.capture(expect=2, codex_sessions=sessions))
        self.write_record(**self.codex_record)
        header = events[0]["payload"]
        for fields in ({"id": "00000000-0000-0000-0000-000000000000"}, {"cwd": str(self.repo)},
                       {"git": {"commit_hash": "b" * 40}}):
            with self.subTest(fields=fields):
                self.write_log([{"type": "session_meta", "payload": {**header, **fields}}, *events[1:]])
                self.assertIn("does not prove the recorded session", self.capture(expect=2, codex_sessions=sessions))
        self.write_log([*events, events[0]])
        self.assertIn("more than one session header", self.capture(expect=2, codex_sessions=sessions))
        self.write_log([*events, {"type": "turn_context", "payload": {"cwd": str(self.foreign)}}])
        self.assertIn("different worktree", self.capture(expect=2, codex_sessions=sessions))
        self.write_log(events)
        self.log.write_bytes(self.log.read_bytes().rstrip())
        self.assertIn("complete record boundary", self.capture(expect=2, codex_sessions=sessions))

    def test_codex_refuses_outside_mismatched_and_symlinked_paths(self):
        sessions, _ = self.codex_source()
        self.assertIn("explicit absolute sessions root", self.capture(expect=2))
        self.assertIn("explicit absolute sessions root", self.capture(expect=2, codex_sessions=self.root / "outside"))
        self.write_record(**self.codex_record, log=str(self.log.parent / "unrelated.jsonl"))
        self.assertIn("does not match the recorded session", self.capture(expect=2, codex_sessions=sessions))
        self.write_record(**self.codex_record)
        day = self.log.parent
        elsewhere = self.root / "alternate"
        day.rename(elsewhere)
        day.symlink_to(elsewhere, target_is_directory=True)
        self.assertIn("unavailable", self.capture(expect=2, codex_sessions=sessions))
        day.unlink()
        elsewhere.rename(day)
        alternate_file = self.root / "another-rollout"
        self.log.rename(alternate_file)
        self.log.symlink_to(alternate_file)
        self.assertIn("unavailable", self.capture(expect=2, codex_sessions=sessions))

    def claude_source(self):
        project = self.root / "claude" / "projects" / "-synthetic-worker"
        project.mkdir(parents=True)
        self.log = project / f"{CLAUDE_SESSION}.jsonl"
        metadata = {"sessionId": CLAUDE_SESSION, "cwd": str(self.worktree), "gitBranch": "HEAD", "isSidechain": False}
        events = [{"type": "queue-operation", "sessionId": CLAUDE_SESSION},
                  {"type": "user", "message": {"content": PRIVATE}, **metadata},
                  {"type": "assistant", "message": {"content": PRIVATE}, **metadata}]
        return project, events

    def register_claude(self, events, **updates):
        self.write_log(events)
        self.write_record(**{
            "source": "claude", "project": PROJECT, "task": TASK, "session": CLAUDE_SESSION,
            "revision": self.git("rev-parse", "HEAD").strip(), "log_sha256": hashlib.sha256(self.log.read_bytes()).hexdigest(),
            **updates,
        })

    def test_claude_capture_seals_one_registered_main_session_without_prose(self):
        project, events = self.claude_source()
        self.register_claude(events)
        os.mkfifo(project / "00000000-0000-0000-0000-000000000000.jsonl")
        result = self.capture(claude_project=project)
        self.assertEqual(self.capture(claude_project=project), result)
        self.assertEqual(result["assignment"], {"name": NAME, "task": TASK, "source": "claude", "session": CLAUDE_SESSION})
        self.assertEqual(result["assistant_events"], 1)
        artifact = self.artifacts / result["evidence"]["path"]
        self.assertEqual(stat.S_IMODE(artifact.stat().st_mode), 0o600)
        raw = artifact.read_bytes()
        self.assertNotIn(PRIVATE.encode(), raw)
        self.assertNotIn(str(self.log).encode(), raw)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), result["evidence"]["sha256"])
        header, marker = map(json.loads, raw.splitlines())
        self.assertEqual(header["source_sha256"], hashlib.sha256(self.log.read_bytes()).hexdigest())
        self.assertEqual(marker, {"type": "assistant", "sessionId": CLAUDE_SESSION})

    def test_generated_claude_memory_requires_a_valid_approved_branch(self):
        project, events = self.claude_source()
        self.register_claude(events)
        capture = self.capture(claude_project=project)
        ref = capture["evidence"]
        revision = self.git("rev-parse", "HEAD").strip()
        self.git("switch", "--quiet", "-c", "approved-memory")
        proof = {"project": PROJECT, "repository": "team/hos", "revision": revision,
                 "source": "claude-mem", "task": TASK, "provenance": {
                     "snapshot_sha256": "a" * 64, "observation_binding_sha256": "b" * 64,
                     "transcript_evidence": ref["id"], "transcript_sha256": hashlib.sha256(self.log.read_bytes()).hexdigest(),
                 }}

        def artifact(fields):
            raw = json.dumps(proof | fields, sort_keys=True) + "\n"
            digest = hashlib.sha256(raw.encode()).hexdigest()
            name = f"claude-mem-{digest}.json"
            (self.artifacts / name).write_text(raw)
            return {"id": f"claude-mem-{digest[:24]}", "task": TASK, "kind": "memory", "source": "claude-mem",
                    "path": name, "sha256": digest, "session": None}

        missing, invalid, valid = (artifact(fields) for fields in (
            {}, {"branch": "refs/heads/not..valid"}, {"branch": "refs/heads/approved-memory"}))
        checkpoint = {
            "repository": "team/hos", "revision": revision, "branch": "refs/heads/approved-memory",
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(self.plan.encode()).hexdigest()},
            "tasks": [{"id": TASK, "title": "Verify proof", "state": "active", "acceptance": ["Verify capture."]}],
            "pending_decisions": [], "assignments": [capture["assignment"]], "evidence": [ref, missing, invalid, valid],
        }
        self.supervisor("init", "--holder", "codex")
        self.supervisor("handover-save", "--holder", "codex", "--generation", "1", "--expect-sequence", "0",
                        "--checkout", str(self.repo), data=checkpoint)
        verification = self.supervisor("handover-context", "--artifact-root", str(self.artifacts))["verification"]["evidence"]
        self.assertEqual(verification[ref["id"]]["status"], "verified")
        self.assertEqual([verification[item["id"]]["status"] for item in (missing, invalid, valid)],
                         ["conflicting", "conflicting", "verified"])

    def test_claude_rejects_unpinned_changed_mixed_and_sidechain_transcripts(self):
        project, events = self.claude_source()
        for changes, reason in (({"log_sha256": None}, "must record the SHA-256"),
                                ({"log_sha256": "a" * 64}, "does not match the registered SHA-256"),
                                ({"revision": "b" * 40}, "revision does not match"),
                                ({"task": "other-task"}, "exact logical project and plan task")):
            with self.subTest(changes=changes):
                self.register_claude(events, **changes)
                self.assertIn(reason, self.capture(expect=2, claude_project=project))
        for changes, reason in (({"isSidechain": True}, "outside the recorded main session"),
                                ({"cwd": str(self.foreign)}, "different session or worktree"),
                                ({"sessionId": "unrelated"}, "different session or worktree")):
            with self.subTest(changes=changes):
                self.register_claude([*events[:-1], {**events[-1], **changes}])
                self.assertIn(reason, self.capture(expect=2, claude_project=project))
        self.register_claude(events[:1])
        self.assertIn("no bound conversation event", self.capture(expect=2, claude_project=project))

    def test_claude_refuses_unrelated_or_symlinked_paths(self):
        project, events = self.claude_source()
        self.register_claude(events)
        self.assertIn("explicit absolute project directory", self.capture(expect=2))
        self.assertIn("explicit absolute project directory", self.capture(expect=2, claude_project=self.root))
        other = self.root / "another-claude-transcript"
        self.log.rename(other)
        self.log.symlink_to(other)
        self.assertIn("unavailable", self.capture(expect=2, claude_project=project))
        self.log.unlink()
        other.rename(self.log)
        moved = self.root / "other-project-dir"
        project.rename(moved)
        project.symlink_to(moved, target_is_directory=True)
        self.assertIn("unavailable", self.capture(expect=2, claude_project=project))

    def test_exact_context_crosses_activation_and_approved_handback_with_unusable_memory(self):
        stale_revision = self.git("rev-parse", "HEAD").strip()
        self.git("commit", "-q", "--allow-empty", "-m", "Approved fixture revision")
        revision = self.git("rev-parse", "HEAD").strip()
        self.assertNotEqual(stale_revision, revision)
        self.git("-C", str(self.worktree), "checkout", "--detach", "-q", revision)
        self.assertEqual(self.git("-C", str(self.worktree), "rev-parse", "HEAD").strip(), revision)
        self.write_record(transcript_revision=revision)
        capture = self.capture()
        evidence = capture["evidence"]
        (self.artifacts / "PLAN.md").write_text(self.plan)
        checkpoint = {
            "repository": "team/hos", "revision": revision,
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(self.plan.encode()).hexdigest()},
            "tasks": [{"id": TASK, "title": "Verify proof", "state": "active", "acceptance": ["Verify exact evidence."]}],
            "pending_decisions": [{"id": "judge", "task": TASK, "question": "Did the evidence pass?"}],
            "assignments": [capture["assignment"]],
            "evidence": [evidence, self.memory_reference("absent", revision, PROJECT, present=False),
                         self.memory_reference("stale", stale_revision, PROJECT),
                         self.memory_reference("foreign", revision, "unrelated-fixture")],
        }
        cloud, local = "codex:fixture", "local-fixture"
        self.supervisor("init", "--holder", cloud)
        self.supervisor("report", "--id", "received", "--worker", NAME, "--text", "Synthetic evidence available.")
        self.supervisor("ack", "received", "--holder", cloud, "--generation", "1")
        self.supervisor("handover-save", "--holder", cloud, "--generation", "1",
                        "--expect-sequence", "0", data=checkpoint)
        exhausted = self.supervisor("signal", "--source", "codex", "--kind", "quota_exhausted",
                                   "--dedupe", "offline-exhaustion")["id"]
        attempt = self.supervisor(
            "activation-reserve", "--source", "codex", "--cloud-holder", cloud, "--generation", "1",
            "--signal-id", str(exhausted), "--local-holder", local, "--lanes",
            json.dumps({"gpu": {"state": "ready", "qualified": True, "profile": "q8"}}),
        )["attempt"]
        local_pending = self.mcp_context(local, 2)
        self.assertEqual(local_pending["owner"]["state"], "activation_pending")
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.supervisor("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal="t9")))
        local_active = self.mcp_context(local, 2)
        self.assertEqual((local_active["owner"]["holder"], local_active["owner"]["generation"]), (local, 2))
        self.assertIn("FENCED", self.supervisor("check", "--holder", cloud, "--generation", "1", expect=3))

        self.supervisor("handover-save", "--holder", local, "--generation", "2",
                        "--expect-sequence", "1", data=checkpoint)
        recovery = self.supervisor("signal", "--source", "codex", "--kind", "quota_recovered",
                                  "--dedupe", "offline-recovery", "--expect-exhausted", str(exhausted))["id"]
        transition = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", "2", "--approve")
        self.supervisor("handback-stage", *transition, "--holder", local, "--pending", "preserve",
                        "--recovery-signal", str(recovery))
        cloud_pending = self.mcp_context(cloud, 3)
        self.assertEqual(cloud_pending["owner"]["state"], "managed_handback_pending")
        self.supervisor("handback-claim", *transition, "--holder", cloud)
        cloud_active = self.mcp_context(cloud, 3)
        self.assertEqual((cloud_active["owner"]["holder"], cloud_active["owner"]["generation"]), (cloud, 3))
        self.assertIn("FENCED", self.supervisor("check", "--holder", local, "--generation", "2", expect=3))
        unrelated = self.mcp_context(cloud, 3, project="unrelated-fixture")
        self.assertIsNone(unrelated["handover"])
        self.assertEqual(unrelated["reports"], [])

        contexts = (local_pending, local_active, cloud_pending, cloud_active)
        for context, sequence in zip(contexts, (1, 1, 2, 2)):
            with self.subTest(state=context["owner"]["state"], sequence=sequence):
                self.assertEqual(context["handover"]["sequence"], sequence)
                self.assertEqual(context["handover"]["checkpoint"], checkpoint)
                self.assertEqual(context["verification"]["plan"], {"status": "verified"})
                self.assertEqual(context["verification"]["evidence"], {
                    evidence["id"]: {"status": "verified", "session": SESSION, "assistant_events": 2},
                    "absent": {"status": "missing"}, "stale": {"status": "stale"},
                    "foreign": {"status": "conflicting"},
                })
                self.assertEqual([(row["id"], row["acked_by"], row["acked_generation"]) for row in context["reports"]],
                                 [("received", cloud, 1)])
