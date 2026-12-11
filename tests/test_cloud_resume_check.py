"""Verify read-only admission of the original enrolled session after quota handback."""

import hashlib
import json
import subprocess
import sys

from test_supervisor import SUP, SupBase


class CloudResumeCheck(SupBase):
    project = "fixture-resume"
    local = "fixture-local"
    session = "550e8400-e29b-41d4-a716-446655440000"
    other_session = "550e8400-e29b-41d4-a716-446655440001"

    def setUp(self):
        super().setUp()
        self.env.update(HOS_SUPERVISOR_AUTO_FAILOVER="1", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null")
        self.repo = self.state.parent / "repo"
        self.worktree = self.state.parent / "session checkout"
        self.provider_root = self.state.parent / "native"
        self.repo.mkdir()
        self.provider_root.mkdir()
        self.git("init", "-q")
        self.git("commit", "--allow-empty", "-qm", "approved revision")
        self.git("worktree", "add", "-q", "--detach", str(self.worktree))
        self.plan = self.repo / "PLAN.md"
        self.plan.write_text("Original plan")
        self.checkpoint = {
            "repository": "fixture/hos", "revision": self.git("rev-parse", "HEAD"),
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(self.plan.read_bytes()).hexdigest()},
            "tasks": [{"id": "proof", "title": "Resume the original session", "state": "active", "acceptance": ["Read report."]}],
            "assignments": [{"name": "reviewer", "task": "proof", "source": "claude", "session": None}],
            "pending_decisions": [], "evidence": [],
        }

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", "-C", str(cwd or self.repo), "-c", "user.name=HOS Fixture",
             "-c", "user.email=fixture@example.invalid", *args], env=self.env, text=True, timeout=5,
        ).strip()

    def call(self, *args, data=None, expect=0):
        result = subprocess.run([sys.executable, str(SUP), "--project", self.project, *args],
                                input=json.dumps(data) if data is not None else None,
                                env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expect, result.stderr)
        if expect:
            self.assertFalse(result.stdout)
            return result.stderr
        return json.loads(result.stdout)

    def save(self, holder, generation, previous):
        return self.call("handover-save", "--holder", holder, "--generation", str(generation),
                         "--expect-sequence", str(previous), data=self.checkpoint)["sequence"]

    def activate(self, provider="claude", *, enroll=True):
        self.provider, self.cloud = provider, f"{provider}:review"
        assignment = self.checkpoint["assignments"][0]
        assignment["source"] = provider
        self.call("init", "--holder", self.cloud)
        self.save(self.cloud, 1, 0)
        if enroll:
            self.enrollment = self.call(
                "cloud-session-enroll", "--holder", self.cloud, "--source", provider, "--generation", "1",
                "--expect-sequence", "1", "--task", "proof", "--assignment", "reviewer", "--repo", str(self.repo),
                "--worktree", str(self.worktree), "--provider-root", str(self.provider_root), "--approve",
            )["id"]
            if provider == "claude":
                self.transcript = self.provider_root / f"{self.session}.jsonl"
            else:
                self.transcript = self.provider_root / "2026/12/11" / f"rollout-2026-12-11T12-30-13-{self.session}.jsonl"
                self.transcript.parent.mkdir(parents=True)
            self.transcript.write_text("Private transcript body")
            self.call("cloud-session-bind", "--holder", self.cloud, "--source", provider, "--generation", "1",
                      "--enrollment", self.enrollment, data={"session_id": self.session, "hook_event_name": "SessionStart",
                                                             "source": "startup", "cwd": str(self.worktree),
                                                             "transcript_path": str(self.transcript)})
        assignment["session"] = self.session
        signal = ("signal", "--source", provider)
        exhausted = self.call(*signal, "--kind", "quota_exhausted", "--dedupe", "fixture-exhaustion")
        activation = self.call("activation-reserve", "--source", provider, "--cloud-holder", self.cloud,
                               "--generation", "1", "--local-holder", self.local, "--signal-id", str(exhausted["id"]),
                               "--lanes", '{"gpu":{"state":"ready","qualified":true,"profile":"q8"}}')["attempt"]
        self.attempt = activation["id"]
        receipt = {key: activation[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.call("activation-finalize", "--receipt",
                  json.dumps(dict(receipt, outcome="ready", terminal="fixture-local-terminal")))
        self.recovery = self.call(*signal, "--kind", "quota_recovered", "--dedupe", "fixture-recovery",
                                  "--expect-exhausted", str(exhausted["id"]))["id"]

    def handback(self, command, generation=2, sequence=2):
        holder = self.cloud if command == "handback-claim" else self.local
        options = ("--recovery-signal", str(self.recovery), "--pending", "preserve") if command == "handback-stage" else ()
        return self.call(command, "--attempt", self.attempt, "--holder", holder, "--generation", str(generation),
                         "--checkpoint-sequence", str(sequence), "--approve", *options)

    def stage(self):
        self.save(self.local, 2, 1)
        self.handback("handback-stage")

    def check(self, generation=3, sequence=2, *, attempt=None, expect=0, approve=True):
        return self.call("cloud-session-resume-check", "--holder", self.cloud, "--source", self.provider,
                         "--attempt", attempt or self.attempt, "--generation", str(generation),
                         "--expect-sequence", str(sequence), *(("--approve",) if approve else ()), expect=expect)

    def test_exact_claimed_claude_session_is_read_only(self):
        self.activate("claude")
        self.plan.write_text("Latest approved plan")
        self.checkpoint["plan"]["sha256"] = hashlib.sha256(self.plan.read_bytes()).hexdigest()
        self.stage()
        self.check(expect=3)
        self.handback("handback-claim")
        self.check(approve=False, expect=2)
        self.check(attempt="0" * 32, expect=3)
        self.check(sequence=1, expect=3)
        database = self.state / "supervisor.db"
        prior = database.read_bytes()
        body = self.check()
        self.assertEqual(body, {"project": self.project, "holder": self.cloud, "provider": "claude",
                                "generation": 3, "attempt": self.attempt, "checkpoint_sequence": 2,
                                "original_generation": 1, "enrollment": self.enrollment,
                                "session": self.session, "worktree": str(self.worktree),
                                "revision": self.checkpoint["revision"]})
        self.assertEqual(database.read_bytes(), prior)
        self.call("transfer", "--to", self.local)
        self.check(expect=3)

    def test_codex_uses_original_enrollment_after_aborted_handback(self):
        self.activate("codex")
        self.stage()
        self.handback("handback-abort")
        self.save(self.local, 3, 2)
        self.handback("handback-stage", generation=3, sequence=3)
        self.handback("handback-claim", generation=3, sequence=3)
        body = self.check(generation=4, sequence=3)
        self.assertEqual((body["original_generation"], body["enrollment"], body["session"]),
                         (1, self.enrollment, self.session))

    def test_unenrolled_historical_session_is_refused(self):
        self.activate(enroll=False)
        self.stage()
        self.handback("handback-claim")
        self.assertIn("no bound native session", self.check(expect=4))

    def test_different_checkpoint_session_is_refused(self):
        self.activate()
        self.checkpoint["assignments"][0]["session"] = self.other_session
        self.stage()
        self.handback("handback-claim")
        self.assertIn("one exact original native session", self.check(expect=4))

    def test_ambiguous_checkpoint_session_is_refused(self):
        self.activate()
        exact = self.checkpoint["assignments"][0]
        self.checkpoint["assignments"].append(dict(exact, name="other-reviewer"))
        self.stage()
        self.handback("handback-claim")
        self.assertIn("one exact original native session", self.check(expect=4))

    def test_checkpoint_replacement_revokes_preflight(self):
        self.activate()
        self.stage()
        self.handback("handback-claim")
        self.check()
        self.save(self.cloud, 3, 2)
        self.assertIn("no longer current", self.check(expect=4))

    def test_changed_checkout_plan_and_missing_or_symlink_transcript_are_refused(self):
        self.activate()
        self.stage()
        self.handback("handback-claim")
        self.git("commit", "--allow-empty", "-qm", "unapproved revision", cwd=self.worktree)
        self.check(expect=4)
        self.git("reset", "--hard", self.checkpoint["revision"], cwd=self.worktree)
        self.plan.write_text("Unapproved plan")
        self.check(expect=4)
        self.plan.write_text("Original plan")
        self.transcript.unlink()
        self.assertIn("transcript is unavailable", self.check(expect=4))
        foreign = self.state.parent / "foreign"
        foreign.write_text("Another transcript")
        self.transcript.symlink_to(foreign)
        self.assertIn("transcript is unavailable", self.check(expect=4))
