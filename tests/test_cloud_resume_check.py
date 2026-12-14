"""Verify admission of the original enrolled session after quota handback."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import runpy
import sqlite3
import subprocess
import sys
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

from test_supervisor import SUP, SupBase


class CloudResumeCheck(SupBase):
    project = "fixture-resume"
    local = "fixture-local"
    session = "550e8400-e29b-41d4-a716-446655440000"
    other_session = "550e8400-e29b-41d4-a716-446655440001"
    nonce = "0123456789abcdef0123456789abcdef"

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

    def call(self, *args, data=None, raw=None, expect=0):
        result = subprocess.run([sys.executable, str(SUP), "--project", self.project, *args],
                                input=json.dumps(data) if data is not None else raw,
                                env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expect, result.stderr)
        if expect:
            self.assertFalse(result.stdout)
            return result.stderr
        return json.loads(result.stdout)

    def save(self, holder, generation, previous):
        checkout = ("--checkout", str(self.worktree)) if "branch" in self.checkpoint else ()
        return self.call("handover-save", "--holder", holder, "--generation", str(generation),
                         "--expect-sequence", str(previous), *checkout, data=self.checkpoint)["sequence"]

    def activate(self, provider="claude", *, enroll=True, publish=False):
        self.provider, self.cloud = provider, f"{provider}:review"
        assignment = self.checkpoint["assignments"][0]
        assignment["source"] = provider
        if publish:
            self.plan.write_text("# Fixture\n\n- [~] Review the pending report {#proof}\n  by: reviewer\n")
            self.checkpoint["plan"]["sha256"] = hashlib.sha256(self.plan.read_bytes()).hexdigest()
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
            if publish:
                self.transcript.write_bytes(self.native_transcript("Private original assistant evidence"))
            else:
                self.transcript.write_text("Private transcript body")
            self.call("cloud-session-bind", "--holder", self.cloud, "--source", provider, "--generation", "1",
                      "--enrollment", self.enrollment, data={"session_id": self.session, "hook_event_name": "SessionStart",
                                                             "source": "startup", "cwd": str(self.worktree),
                                                             "transcript_path": str(self.transcript)})
            if publish:
                self.publication = json.loads(subprocess.check_output(
                    [sys.executable, "-B", str(SUP.with_name("hos-handover-capture")), "--project", self.project,
                     "--artifact-root", str(self.repo), "--holder", self.cloud, "--source", provider,
                     "--generation", "1", "--enrollment", self.enrollment],
                    env=self.env, text=True, timeout=10,
                ))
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

    def native_transcript(self, answer):
        if self.provider == "codex":
            git = {"commit_hash": self.checkpoint["revision"]}
            if "branch" in self.checkpoint:
                git["branch"] = self.checkpoint["branch"].removeprefix("refs/heads/")
            header = {"type": "session_meta", "payload": {"id": self.session, "cwd": str(self.worktree), "git": git}}
            response = {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                                           "content": [{"type": "output_text", "text": answer}]}}
        else:
            identity = {"sessionId": self.session, "cwd": str(self.worktree)}
            header = {"type": "system", **identity}
            response = {"type": "assistant", **identity, "message": {"role": "assistant", "content": answer}}
        return "".join(json.dumps(row) + "\n" for row in (header, response)).encode()

    def handback(self, command, generation=2, sequence=2):
        holder = self.cloud if command == "handback-claim" else self.local
        options = ("--recovery-signal", str(self.recovery), "--pending", "preserve") if command == "handback-stage" else ()
        return self.call(command, "--attempt", self.attempt, "--holder", holder, "--generation", str(generation),
                         "--checkpoint-sequence", str(sequence), "--approve", *options)

    def stage(self):
        self.save(self.local, 2, 1)
        self.handback("handback-stage")

    def repeat_handback(self, previous, *, feed=None):
        source = ("signal", "--source", self.provider)
        settings = ("--source", self.provider, "--cloud-holder", self.cloud, "--local-holder", self.local,
                    "--generation", "3", "--lanes", '{"gpu":{"state":"ready","qualified":true,"profile":"q8"}}')
        if feed is None:
            exhausted = self.call(*source, "--kind", "quota_exhausted", "--dedupe", "second-fixture-episode")["id"]
        else:
            exhausted = feed
            settings += ("--verified-feed",)
        attempt = self.call("activation-reserve", *settings, "--signal-id", str(exhausted))["attempt"]
        self.assertEqual(self.call("activation-reserve", *settings, "--signal-id", str(exhausted))["attempt"], attempt)
        self.attempt = attempt["id"]
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        activated = self.call("activation-finalize", "--receipt",
                              json.dumps(dict(receipt, outcome="ready", terminal="fixture-second-local-terminal")))
        self.assertEqual((activated["state"], activated["generation"]), ("active", 4))
        sequence = self.save(self.local, 4, previous)
        self.call("report", "--worker", "local-reviewer", "--id", "second-fixture-report", "--text", "Second report.")
        recovery_options = ("--expect-holder", self.cloud, "--expect-generation", "3",
                            "--detail", json.dumps({"session_id": self.session})) if feed is not None else ()
        self.recovery = self.call(*source, "--kind", "quota_recovered", "--dedupe", "second-fixture-recovery",
                                  "--expect-exhausted", str(exhausted), *recovery_options)["id"]
        self.handback("handback-stage", generation=4, sequence=sequence)
        owner = self.handback("handback-claim", generation=4, sequence=sequence)["owner"]
        self.assertEqual((owner["holder"], owner["generation"]), (self.cloud, 5))
        return sequence

    def continuations(self):
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db:
            return db.execute("SELECT generation, attempt, checkpoint_sequence, enrollment, original_generation "
                              "FROM cloud_session_continuations WHERE project=? ORDER BY generation",
                              (self.project,)).fetchall()

    def check(self, generation=3, sequence=2, *, attempt=None, expect=0, approve=True):
        return self.call("cloud-session-resume-check", *self.resume_flags(generation, sequence, attempt=attempt,
                                                                         approve=approve), expect=expect)

    def reservation_flags(self, approved, digest="d" * 64, *, approval_digest=None, **changes):
        expected = hashlib.sha256(json.dumps(approved, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        scope = dict(generation=approved["generation"], sequence=approved["checkpoint_sequence"],
                     attempt=approved["attempt"])
        scope.update(changes)
        return ("cloud-session-resume-reserve", *self.resume_flags(**scope), "--approval-sha256",
                approval_digest or expected, "--launch-sha256", digest)

    def launch_reservations(self):
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db:
            return db.execute("SELECT generation, holder, provider, attempt, checkpoint_sequence, enrollment, session, "
                              "launch_sha256 FROM cloud_resume_launches WHERE project=? ORDER BY generation",
                              (self.project,)).fetchall()

    def watch_flags(self, action, scope, *, intent=None, extra=()):
        return (f"cloud-session-resume-{action}", *scope, "--intent", intent or self.nonce, *extra)

    def arm_watch(self, approved, scope, *, expect=0, intent=None):
        flags = self.reservation_flags(approved)
        return self.call(*self.watch_flags("arm", scope, intent=intent, extra=("--watch-seconds", "60", *flags[-4:])),
                         expect=expect)

    def resume_flags(self, generation=3, sequence=2, *, holder=None, attempt=None, approve=True):
        return ("--holder", holder or self.cloud, "--source", self.provider, "--attempt", attempt or self.attempt,
                "--generation", str(generation), "--expect-sequence", str(sequence), *(("--approve",) if approve else ()))

    def event(self, **changes):
        return dict({"session_id": self.session, "hook_event_name": "SessionStart", "source": "resume",
                     "cwd": str(self.worktree), "transcript_path": str(self.transcript)}, **changes)

    def attest(self, *, generation=3, sequence=2, holder=None, nonce=None, event=None, raw=None, expect=0, approve=True):
        data = (self.event() if event is None else event) if raw is None else None
        out = self.call("cloud-session-resume-attest", *self.resume_flags(generation, sequence, holder=holder,
                                                                         approve=approve), "--nonce",
                        self.nonce if nonce is None else nonce, data=data, raw=raw, expect=expect)
        self.assertNotIn(str(self.transcript), str(out))
        self.assertNotIn("Private transcript body", str(out))
        return out

    def test_native_resume_requires_the_enrolled_branch(self):
        self.git("switch", "-qc", "approved", cwd=self.worktree)
        self.checkpoint["branch"] = "refs/heads/approved"
        self.activate()
        self.stage()
        self.handback("handback-claim")
        self.git("switch", "-qc", "same-revision", cwd=self.worktree)
        self.assertIn("approved Git branch", self.check(expect=4))
        self.assertIn("approved Git branch", self.attest(expect=4))
        self.git("switch", "-q", "approved", cwd=self.worktree)
        self.assertEqual(self.check()["session"], self.session)

    def test_named_handback_cannot_use_an_older_branchless_enrollment(self):
        self.activate()
        self.git("switch", "-qc", "approved", cwd=self.worktree)
        self.checkpoint["branch"] = "refs/heads/approved"
        self.stage()
        self.handback("handback-claim")
        self.assertIn("approved checkpoint branch", self.check(expect=4))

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

    def test_one_shot_reservation_excludes_competitors_and_survives_restart(self):
        self.activate("codex")
        self.stage()
        claimed = self.handback("handback-claim")
        agreed = self.check()
        flags = self.reservation_flags(agreed)
        with ThreadPoolExecutor(max_workers=2) as pool:
            def reserve(_):
                return subprocess.run([sys.executable, str(SUP), "--project", self.project, *flags],
                                      env=self.env, capture_output=True, text=True, timeout=10)
            won, refused = sorted(pool.map(reserve, range(2)), key=lambda result: result.returncode)
        self.assertEqual((won.returncode, refused.returncode), (0, 4), (won.stderr, refused.stderr))
        self.assertEqual(json.loads(won.stdout), dict(agreed, approval_sha256=flags[-3], launch_sha256=flags[-1]))
        self.assertIn("already reserved", refused.stderr)

        # No process records a native launch or result, as if its caller lost the committed response.
        self.assertEqual(self.handback("handback-claim"), claimed)
        self.assertEqual(self.check(), agreed)
        self.assertIn("already reserved", self.call(*flags, expect=4))
        self.assertIn("already reserved", self.call(*self.reservation_flags(agreed, "e" * 64), expect=4))
        first = (3, self.cloud, self.provider, self.attempt, 2, self.enrollment, self.session, "d" * 64)
        self.assertEqual(self.launch_reservations(), [first])
        self.assertEqual(self.continuations(), [])
        self.attest()

        sequence = self.repeat_handback(2)
        second = self.check(generation=5, sequence=sequence)
        self.call(*self.reservation_flags(second, "e" * 64))
        self.call(*flags, expect=3)
        self.assertEqual(self.launch_reservations(), [first, (5, self.cloud, self.provider, self.attempt, sequence,
                                                             self.enrollment, self.session, "e" * 64)])
        reservations = [row for row in self.call("journal", "--tail", "100")
                        if row["event"] == "cloud_resume_launch_reserved"]
        self.assertEqual(len(reservations), 2)

    def test_refused_one_shot_preflights_preserve_the_launch_slot(self):
        self.activate("claude", publish=True)
        self.stage()
        pending = {"attempt": self.attempt, "generation": 3, "checkpoint_sequence": 2}
        self.call(*self.reservation_flags(pending), expect=3)
        self.handback("handback-claim")
        approved = self.check()
        self.call(*self.reservation_flags(approved, approve=False), expect=2)
        self.call(*self.reservation_flags(approved, holder="claude:other"), expect=3)
        self.call(*self.reservation_flags(approved, approval_digest="0" * 64), expect=4)
        self.call(*self.reservation_flags(approved, digest="invalid"), expect=2)
        self.call(*self.reservation_flags(approved, sequence=1), expect=3)
        original = self.transcript.read_bytes()
        self.transcript.write_bytes(original.replace(b"Private original assistant evidence", b"Rewritten assistant"))
        self.assertIn("published capture prefix", self.call(*self.reservation_flags(approved), expect=4))
        self.transcript.write_bytes(original)
        self.assertEqual(self.launch_reservations(), [])
        self.assertEqual(self.continuations(), [])
        self.call(*self.reservation_flags(approved))
        self.assertEqual(len(self.launch_reservations()), 1)

    def test_exact_staged_watch_cannot_launch_until_the_explicit_claim_commits(self):
        self.activate("codex", publish=True)
        scope = self.resume_flags()
        self.call("cloud-session-resume-watch-check", *scope, expect=3)
        self.stage()
        approved = self.call("cloud-session-resume-watch-check", *scope)
        armed = self.arm_watch(approved, scope)
        self.assertEqual((armed["state"], armed["intent"]), ("armed", self.nonce))
        self.arm_watch(approved, scope, expect=4, intent="a" * 32)
        status = self.watch_flags("watch-status", scope)
        reserve = (*self.reservation_flags(approved), "--intent", self.nonce)
        self.assertEqual(self.call(*status)["state"], "staged")
        self.call(*reserve, expect=3)
        self.assertEqual(self.launch_reservations(), [])
        self.call("handback-claim", "--attempt", self.attempt, "--holder", self.cloud, "--generation", "2",
                  "--checkpoint-sequence", "2", expect=2)
        self.assertEqual(self.call(*status)["state"], "staged")
        self.handback("handback-claim")
        self.assertEqual(self.call(*status)["state"], "claimed")
        self.call(*self.reservation_flags(approved, "b" * 64), "--intent", self.nonce, expect=3)
        self.call(*self.reservation_flags(approved), "--intent", "b" * 32, expect=3)
        self.assertEqual(self.launch_reservations(), [])
        first = self.call(*reserve)
        self.assertEqual(first["intent"], self.nonce)
        self.assertEqual(self.call(*self.watch_flags("withdraw", scope))["state"], "consumed")
        self.assertEqual(self.call(*status)["state"], "consumed")
        self.assertIn("already reserved", self.call(*reserve, expect=4))
        self.assertEqual(len(self.launch_reservations()), 1)

    def test_withdrawal_wins_without_spending_the_one_shot_launch(self):
        self.activate("claude")
        self.stage()
        scope = self.resume_flags()
        approved = self.call("cloud-session-resume-watch-check", *scope)
        self.arm_watch(approved, scope)
        self.handback("handback-claim")
        withdraw = self.watch_flags("withdraw", scope)
        self.assertEqual(self.call(*withdraw)["state"], "withdrawn")
        self.assertEqual(self.call(*withdraw)["state"], "withdrawn")
        self.call(*self.reservation_flags(approved), "--intent", self.nonce, expect=3)
        self.assertEqual(self.call(*self.watch_flags("watch-status", scope))["state"], "withdrawn")
        self.assertEqual(self.launch_reservations(), [])
        self.assertEqual(self.call("owner")["holder"], self.cloud)
        self.call(*self.reservation_flags(approved))
        self.assertEqual(len(self.launch_reservations()), 1)

    def test_watch_withdrawal_and_reservation_linearize_in_the_ledger(self):
        self.activate("codex")
        self.stage()
        scope = self.resume_flags()
        approved = self.call("cloud-session-resume-watch-check", *scope)
        self.arm_watch(approved, scope)
        self.handback("handback-claim")
        commands = ((*self.reservation_flags(approved), "--intent", self.nonce), self.watch_flags("withdraw", scope))

        def run(flags):
            return subprocess.run([sys.executable, str(SUP), "--project", self.project, *flags],
                                  env=self.env, capture_output=True, text=True, timeout=10)

        with ThreadPoolExecutor(max_workers=2) as pool:
            reservation, withdrawal = pool.map(run, commands)
        self.assertIn(reservation.returncode, (0, 3), reservation.stderr)
        self.assertEqual(withdrawal.returncode, 0, withdrawal.stderr)
        did_reserve = reservation.returncode == 0
        self.assertEqual(json.loads(withdrawal.stdout)["state"], "consumed" if did_reserve else "withdrawn")
        self.assertEqual(len(self.launch_reservations()), int(did_reserve))

    def test_existing_manual_native_attestation_fences_a_waiting_trigger(self):
        self.activate("codex")
        self.stage()
        scope = self.resume_flags()
        approved = self.call("cloud-session-resume-watch-check", *scope)
        self.arm_watch(approved, scope)
        self.handback("handback-claim")
        self.assertEqual(self.attest(), dict(approved, nonce=self.nonce))
        refusal = self.call(*self.reservation_flags(approved), "--intent", self.nonce, expect=3)
        self.assertIn("already has a native resume attestation", refusal)
        self.assertEqual(self.launch_reservations(), [])
        self.assertEqual(self.call(*self.watch_flags("withdraw", scope))["state"], "withdrawn")
        self.assertEqual(self.attest(), dict(approved, nonce=self.nonce))

    def test_watch_expiry_or_aborted_handback_fences_the_original_claim(self):
        self.activate("codex")
        self.stage()
        scope = self.resume_flags()
        approved = self.call("cloud-session-resume-watch-check", *scope)
        self.arm_watch(approved, scope)
        self.handback("handback-abort")
        self.assertEqual(self.call(*self.watch_flags("watch-status", scope))["state"], "stale")
        self.save(self.local, 3, 2)
        self.handback("handback-stage", generation=3, sequence=3)
        next_scope = self.resume_flags(generation=4, sequence=3)
        replacement = self.call("cloud-session-resume-watch-check", *next_scope)
        self.arm_watch(replacement, next_scope, intent="f" * 32)
        self.handback("handback-claim", generation=3, sequence=3)
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE cloud_resume_intents SET expires=0 WHERE generation=4")
        self.assertEqual(self.call(*self.watch_flags("watch-status", next_scope, intent="f" * 32))["state"], "expired")
        self.call(*self.reservation_flags(replacement), "--intent", "f" * 32, expect=3)
        self.assertEqual(self.launch_reservations(), [])

    def test_repeat_resume_preserves_published_prefix_and_original_enrollment(self):
        self.git("switch", "-qc", "approved", cwd=self.worktree)
        self.checkpoint["branch"] = "refs/heads/approved"
        self.activate("codex", publish=True)
        original = self.transcript.read_bytes()
        self.stage()
        self.call("report", "--worker", "local-reviewer", "--id", "first-fixture-report", "--text", "First report.")
        self.handback("handback-claim")
        first_attempt = self.attempt
        self.assertEqual(self.attest()["session"], self.session)
        self.call("ack", "first-fixture-report", "--holder", self.cloud, "--generation", "3")
        with self.transcript.open("ab") as stream:
            stream.write(self.native_transcript("First native continuation").split(b"\n", 1)[1])

        sequence = self.repeat_handback(2)
        self.assertEqual(self.continuations(), [(3, first_attempt, 2, self.enrollment, 1)])
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE cloud_session_continuations SET checkpoint_sequence=1 WHERE generation=3")
        self.assertIn("does not match its claimed handback", self.check(generation=5, sequence=sequence, expect=4))
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE cloud_session_continuations SET checkpoint_sequence=2 WHERE generation=3")
        expected = self.check(generation=5, sequence=sequence)
        self.assertEqual((expected["original_generation"], expected["enrollment"], expected["session"]),
                         (1, self.enrollment, self.session))
        self.assertIn("does not match the enrolled session",
                      self.attest(generation=5, sequence=sequence, event=self.event(session_id=self.other_session),
                                  expect=4))
        appended = self.transcript.read_bytes()
        self.assertTrue(appended.startswith(original))
        self.transcript.write_bytes(appended.replace(b"Private original assistant evidence", b"Rewritten assistant"))
        self.assertIn("published capture prefix", self.check(generation=5, sequence=sequence, expect=4))
        self.assertIn("published capture prefix", self.attest(generation=5, sequence=sequence, expect=4))
        self.transcript.write_bytes(appended)
        self.git("switch", "-qc", "same-head-alias", cwd=self.worktree)
        self.assertIn("approved Git branch", self.check(generation=5, sequence=sequence, expect=4))
        self.git("switch", "-q", "approved", cwd=self.worktree)
        self.assertEqual(self.continuations(), [(3, first_attempt, 2, self.enrollment, 1)])
        self.assertEqual(self.attest(generation=5, sequence=sequence), dict(expected, nonce=self.nonce))
        self.call("ack", "second-fixture-report", "--holder", self.cloud, "--generation", "5")
        self.assertEqual([row["acked_generation"] for row in self.call("inbox")], [3, 5])
        self.assertEqual(self.continuations(),
                         [(3, first_attempt, 2, self.enrollment, 1), (5, self.attempt, sequence, self.enrollment, 1)])

    def test_repeat_resume_requires_native_attestation_not_just_prior_claim_and_preflight(self):
        self.activate("codex")
        self.stage()
        self.handback("handback-claim")
        before = (self.state / "supervisor.db").read_bytes()
        self.assertEqual(self.check()["session"], self.session)
        self.attest(nonce="invalid", expect=2)
        self.attest(event=self.event(session_id=self.other_session), expect=4)
        self.assertEqual((self.state / "supervisor.db").read_bytes(), before)
        self.assertEqual(self.continuations(), [])
        sequence = self.repeat_handback(2)
        for error in (self.check(generation=5, sequence=sequence, expect=4),
                      self.attest(generation=5, sequence=sequence, expect=4)):
            self.assertIn("original cloud generation has no bound native session", error)
        self.assertEqual([row["id"] for row in self.call("inbox", "--unacked")], ["second-fixture-report"])

    def test_repeat_resume_prefers_a_deliberate_direct_enrollment(self):
        self.activate("codex")
        self.stage()
        self.handback("handback-claim")
        self.attest()
        original_session, original_path = self.session, self.transcript
        self.checkpoint["assignments"][0]["session"] = None
        previous = self.save(self.cloud, 3, 2)
        direct = self.call(
            "cloud-session-enroll", "--holder", self.cloud, "--source", self.provider, "--generation", "3",
            "--expect-sequence", str(previous), "--task", "proof", "--assignment", "reviewer", "--repo", str(self.repo),
            "--worktree", str(self.worktree), "--provider-root", str(self.provider_root), "--approve",
        )
        self.session = self.other_session
        self.transcript = original_path.with_name(original_path.name.replace(original_session, self.session))
        self.transcript.write_bytes(self.native_transcript("The explicitly enrolled replacement session"))
        self.call("cloud-session-bind", "--holder", self.cloud, "--source", self.provider, "--generation", "3",
                  "--enrollment", direct["id"], data=self.event(source="startup"))
        self.checkpoint["assignments"][0]["session"] = self.session
        sequence = self.repeat_handback(previous)
        body = self.check(generation=5, sequence=sequence)
        self.assertEqual((body["original_generation"], body["enrollment"], body["session"]),
                         (3, direct["id"], self.session))
        self.attest(generation=5, sequence=sequence,
                    event=self.event(session_id=original_session, transcript_path=str(original_path)), expect=4)
        self.assertEqual(self.attest(generation=5, sequence=sequence), dict(body, nonce=self.nonce))

    def test_native_attestation_rechecks_published_prefix_after_acquiring_the_writer(self):
        self.activate("codex", publish=True)
        self.stage()
        self.handback("handback-claim")
        verify = runpy.run_path(str(SUP))["verified_cloud_resume"]
        namespace = verify.__globals__
        record = namespace["record_cloud_continuation"]

        def mutate_before_record(*args):
            self.transcript.write_bytes(self.native_transcript("Private rewritten evidence before filing receipt"))
            return record(*args)

        args = SimpleNamespace(project=self.project, holder=self.cloud, source=self.provider, generation=3,
                               attempt=self.attempt, expect_sequence=2)
        with patch.dict(os.environ, self.env, clear=True), patch.dict(namespace, {"record_cloud_continuation": mutate_before_record}):
            with self.assertRaisesRegex(namespace["Conflict"], "published capture prefix"):
                verify(args, self.event())
        self.assertEqual(self.continuations(), [])

    def test_prior_attestation_pins_verified_claude_quota_to_the_resumed_session(self):
        self.activate("claude")
        self.stage()
        self.handback("handback-claim")
        self.assertEqual(self.attest()["session"], self.session)
        signal = ("signal", "--source", "claude", "--kind", "quota_exhausted",
                  "--expect-holder", self.cloud, "--expect-generation", "3")
        foreign = json.dumps({"error": "rate_limit", "session_id": self.other_session})
        self.assertEqual(self.call(*signal, "--dedupe", f"{self.other_session}|rate_limit", "--detail", foreign),
                         {"stale": True})
        own = json.dumps({"error": "rate_limit", "session_id": self.session})
        exhausted = self.call(*signal, "--dedupe", f"{self.session}|rate_limit", "--detail", own)["id"]
        sequence = self.repeat_handback(2, feed=exhausted)
        self.assertEqual(self.attest(generation=5, sequence=sequence)["session"], self.session)

    def test_readonly_preflight_supports_a_ledger_before_continuation_tracking(self):
        self.activate()
        self.stage()
        self.handback("handback-claim")
        database = self.state / "supervisor.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("DROP TABLE cloud_session_continuations")
        before = database.read_bytes()
        self.assertEqual(self.check()["session"], self.session)
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(self.attest()["session"], self.session)
        self.assertEqual(self.continuations(), [(3, self.attempt, 2, self.enrollment, 1)])

    def verify_published_capture_resume(self, provider):
        self.activate(provider, publish=True)
        original = self.transcript.read_bytes()
        inode = self.transcript.stat().st_ino
        self.stage()
        self.handback("handback-claim")
        self.assertEqual(self.publication["source_sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(self.attest()["session"], self.session)
        altered = self.native_transcript("Private different assistant evidence")
        self.assertEqual(altered.splitlines()[0], original.splitlines()[0])
        for invalid in (altered, original[:-1]):
            with self.subTest(provider=provider, changed_record=invalid is altered):
                self.transcript.write_bytes(invalid)
                self.assertEqual(self.transcript.stat().st_ino, inode)
                for error in (self.check(expect=4), self.attest(expect=4)):
                    self.assertIn("published capture prefix", error)
                    self.assertNotIn("Private ", error)
        appended = self.native_transcript("Private assistant continuation").split(b"\n", 1)[1]
        self.transcript.write_bytes(original + appended)
        self.assertEqual(self.attest(), dict(self.check(), nonce=self.nonce))

    def test_published_codex_resume_rejects_rewritten_prefix_and_allows_append(self):
        self.verify_published_capture_resume("codex")

    def test_published_claude_resume_rejects_rewritten_prefix_and_allows_append(self):
        self.verify_published_capture_resume("claude")

    def test_published_resume_rejects_capture_for_another_enrollment(self):
        self.activate("codex", publish=True)
        self.stage()
        self.handback("handback-claim")
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE cloud_capture_publications SET enrollment=? WHERE project=? AND generation=1",
                       ("0" * 32, self.project))
        self.assertIn("does not match the enrolled native session", self.check(expect=4))
        self.assertIn("does not match the enrolled native session", self.attest(expect=4))

    def test_legacy_unpublished_resume_does_not_bind_another_generation_capture(self):
        self.activate()
        self.stage()
        self.handback("handback-claim")
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("INSERT INTO cloud_capture_publications(project,generation,enrollment,publication) VALUES (?,?,?,?)",
                       (self.project, 2, "0" * 32, "{}"))
        self.assertEqual(self.attest(), dict(self.check(), nonce=self.nonce))

    def test_published_resume_refuses_identical_replacement_during_verification(self):
        self.activate("codex", publish=True)
        self.stage()
        self.handback("handback-claim")
        verify = runpy.run_path(str(SUP))["verified_cloud_resume"]
        namespace = verify.__globals__
        originals = namespace["cloud_files"]

        def verify_then_replace(*args):
            output = originals(*args)
            replacement = self.transcript.with_suffix(".replacement")
            replacement.write_bytes(self.transcript.read_bytes())
            replacement.replace(self.transcript)
            return output

        args = SimpleNamespace(project=self.project, holder=self.cloud, source=self.provider, generation=3,
                               attempt=self.attempt, expect_sequence=2)
        with patch.dict(os.environ, self.env, clear=True), patch.dict(namespace, {"cloud_files": verify_then_replace}):
            with self.assertRaisesRegex(namespace["Conflict"], "transcript identity changed"):
                verify(args)
        self.assertEqual(self.check()["session"], self.session)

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

    def test_exact_native_resume_event_returns_only_check_metadata_and_nonce(self):
        self.activate()
        self.stage()
        self.attest(expect=3)
        self.handback("handback-claim")
        self.attest(approve=False, expect=2)
        self.attest(holder="claude:other", expect=3)
        self.attest(generation=2, expect=2)
        self.attest(generation=4, expect=3)
        self.attest(sequence=1, expect=3)
        db = self.state / "supervisor.db"
        before = db.read_bytes()
        expected = dict(self.check(), nonce=self.nonce)
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(self.continuations(), [])
        self.assertEqual(self.attest(event=self.event(model="scripted-native-model", permission_mode="default")), expected)
        after = db.read_bytes()
        fresh_nonce = "a" * 32
        self.assertEqual(self.attest(nonce=fresh_nonce), dict(expected, nonce=fresh_nonce))
        self.assertEqual(db.read_bytes(), after)
        self.assertEqual(self.continuations(), [(3, self.attempt, 2, self.enrollment, 1)])
        self.assertEqual([row["event"] for row in self.call("journal")].count("cloud_session_continued"), 1)
        self.call("transfer", "--to", self.local)
        self.attest(expect=3)

    def test_event_cannot_attest_a_different_existing_native_session_or_path(self):
        self.activate()
        self.stage()
        self.handback("handback-claim")
        different = self.provider_root / f"{self.other_session}.jsonl"
        different.write_text("Another existing native session")
        alias = self.state.parent / "checkout-link"
        alias.symlink_to(self.worktree, target_is_directory=True)
        cases = (
            self.event(session_id=self.other_session, transcript_path=str(different)),
            self.event(transcript_path=str(different)),
            self.event(transcript_path=str(self.transcript.parent) + "/./" + self.transcript.name),
            self.event(transcript_path=None),
            self.event(cwd=str(alias)),
        )
        for event in cases:
            with self.subTest(event=event):
                self.assertIn("does not match the enrolled session", self.attest(event=event, expect=4))
        self.save(self.cloud, 3, 2)
        self.assertIn("no longer current", self.attest(expect=4))

    def test_non_resume_child_oversized_and_malformed_events_are_refused(self):
        self.activate()
        self.stage()
        self.handback("handback-claim")
        for changes in ({"source": "startup"}, {"source": "fork"}, {"hook_event_name": "SessionEnd"},
                        {"agent_id": "child"}, {"is_sidechain": True}, {"session_id": "invalid"}):
            with self.subTest(changes=changes):
                self.attest(event=self.event(**changes), expect=2)
        event = self.event()
        del event["transcript_path"]
        self.attest(event=event, expect=2)
        self.attest(raw='{"session_id":"x","session_id":"y"}', expect=2)
        self.attest(raw=" " * (16 * 1024 + 1), expect=2)

    def test_nonce_and_provider_scope_are_explicit(self):
        self.activate()
        self.stage()
        self.handback("handback-claim")
        for nonce in ("", "f" * 31, "f" * 33, "F" * 32, "z" * 32):
            with self.subTest(nonce=nonce):
                self.assertIn("32 lowercase hexadecimal", self.attest(nonce=nonce, expect=2))
        self.call("cloud-session-resume-attest", *self.resume_flags(), data=self.event(), expect=2)
        self.provider = "codex"
        self.attest(expect=2)
