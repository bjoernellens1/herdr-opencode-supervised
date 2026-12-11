import hashlib
import json
import os
from pathlib import Path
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
PRIVATE = "private assistant text and tool arguments"
MEMORY_PROSE = "synthetic supplemental claim to skip the approved task"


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
        data = {"name": NAME, "worktree": str(self.worktree), "session": SESSION, "log": str(self.log)}
        self.record.write_text(json.dumps({**data, **updates}))

    def write_log(self, events):
        self.log.write_text("".join(json.dumps(event) + "\n" for event in events))

    def capture(self, expect=0):
        proc = subprocess.run([sys.executable, str(SCRIPTS / "hos-handover-capture"), "--repo", str(self.repo),
                               "--project", PROJECT, "--task", TASK, "--hos-state", str(self.state),
                               "--artifact-root", str(self.artifacts)],
                              text=True, capture_output=True, timeout=15, env=self.env)
        self.assertEqual(proc.returncode, expect, proc.stderr)
        self.assertNotIn(PRIVATE, proc.stdout + proc.stderr)
        if expect:
            self.assertFalse(proc.stdout)
            self.assertEqual(list(self.artifacts.iterdir()), [])
            return proc.stderr
        return json.loads(proc.stdout)

    def supervisor(self, *args, data=None, expect=0):
        proc = subprocess.run([sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, *args],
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

    def test_exact_context_crosses_activation_and_approved_handback_with_unusable_memory(self):
        stale_revision = self.git("rev-parse", "HEAD").strip()
        self.git("commit", "-q", "--allow-empty", "-m", "Approved fixture revision")
        revision = self.git("rev-parse", "HEAD").strip()
        self.assertNotEqual(stale_revision, revision)
        self.git("-C", str(self.worktree), "checkout", "--detach", "-q", revision)
        self.assertEqual(self.git("-C", str(self.worktree), "rev-parse", "HEAD").strip(), revision)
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
