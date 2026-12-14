from contextlib import closing
import hashlib
import json
import select
import signal
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from test_supervisor import SupBase


RECOVERY_CHILD = Path(__file__).with_name("fixtures") / "recovery_process.py"
QUOTA_HOOK = Path(__file__).resolve().parents[1] / "scripts" / "hos-quota-hook"
SCOPE_DIGEST = "b" * 64
MANAGED_LAUNCH_PIN = {"core": "a" * 32, "intent_sha256": "e" * 64}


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

    def request(self, command, *args, lanes=None, generation=1, source="codex", cloud_holder="codex:default", **kwargs):
        return self.call(
            command, "--source", source, "--cloud-holder", cloud_holder, "--local-holder", "local-supervisor",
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

    def cancellation_pin(self, attempt):
        pin = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        return dict(pin, core="a" * 32, terminal="t9", pid=1042, created_ms=123456, intent_sha256="e" * 64)

    def managed_attempt(self, key):
        return self.request("activation-reserve", "--signal-id", str(self.signal(key)),
                            "--launch-pin", json.dumps(MANAGED_LAUNCH_PIN))["attempt"]

    def launch_identity(self, attempt):
        pin = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        return {**pin, **MANAGED_LAUNCH_PIN}

    def verify_owner(self, holder, generation, state="active", pending=None):
        owner = self.call("owner")
        self.assertEqual((owner["holder"], owner["generation"], owner["state"], owner["pending_holder"]),
                         (holder, generation, state, pending))

    def codex_quota_detail(self, reset_offset=3600):
        return {"windows": {"primary": {"resetsAt": int(time.time()) + reset_offset, "windowDurationMins": 300}},
                "exhausted": ["primary"], "reached": None}

    def codex_quota_key(self, detail, scope=SCOPE_DIGEST):
        signature = hashlib.sha256(json.dumps(dict(detail, account_scope=scope), sort_keys=True).encode()).hexdigest()[:16]
        return f"{detail['windows']['primary']['resetsAt']}|{signature}"

    def scoped_codex_signal(self, reset_offset=3600, generation=1, holder="codex:default"):
        detail = self.codex_quota_detail(reset_offset)
        return self.call("signal", "--source", "codex", "--kind", "quota_exhausted", "--expect-holder", holder,
                         "--expect-generation", str(generation), "--account-scope", SCOPE_DIGEST,
                         "--dedupe", self.codex_quota_key(detail), "--detail", json.dumps(detail))["id"]

    def claude_hook(self, event):
        env = dict(self.env, HOS_SUPERVISOR_PROJECT=self.project,
                   HOS_SUPERVISOR_ID="claude:cloud", HOS_SUPERVISOR_GEN="1")
        result = subprocess.run([sys.executable, "-B", QUOTA_HOOK, "claude", "--pinned"],
                                input=json.dumps(event), env=env, text=True, capture_output=True,
                                timeout=5, check=True)
        self.assertEqual((result.stdout, result.stderr), ("", ""))

    def test_verified_feed_refuses_manual_observations_and_unscoped_codex(self):
        manual = self.signal("operator")
        self.assertEqual(self.request("activation-plan")["signal_id"], manual)
        refusal = {"status": "idle", "reason": "unverified_quota_feed"}
        self.assertEqual(self.request("activation-plan", "--verified-feed"), refusal)
        self.assertEqual(self.request("activation-reserve", "--verified-feed", "--signal-id", str(manual)), refusal)
        pinned = ("--expect-holder", "codex:default", "--expect-generation", "1")
        self.call("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "unscoped", *pinned)
        self.assertEqual(self.request("activation-plan", "--verified-feed"), refusal)
        self.call("signal", "--source", "codex", "--kind", "quota_exhausted", "--account-scope", SCOPE_DIGEST,
                  "--dedupe", "manually asserted scope", *pinned)
        self.assertEqual(self.request("activation-plan", "--verified-feed"), refusal)
        self.verify_owner("codex:default", 1)
        self.assertIsNone(self.call("activation-status"))

    def test_verified_feed_reserves_stable_anchor_and_exact_latest_observation(self):
        first = self.scoped_codex_signal()
        latest = self.scoped_codex_signal(7200)
        plan = self.request("activation-plan", "--verified-feed")
        self.assertEqual((plan["status"], plan["signal_id"], plan["observed_signal_id"]), ("ready", first, latest))
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.request("activation-reserve", "--verified-feed",
                                                           "--signal-id", str(first)), range(4)))
        reserved, = [result["attempt"] for result in results if result["status"] == "reserved"]
        self.assertEqual({result["attempt"]["id"] for result in results}, {reserved["id"]})
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db:
            binding = db.execute("SELECT observation_id, account_scope FROM verified_activation_feeds WHERE attempt_id=?",
                                 (reserved["id"],)).fetchone()
        self.assertEqual(binding, (latest, SCOPE_DIGEST))
        active = self.call("activation-finalize", "--receipt", self.outcome(reserved, "ready", "terminal-1"))
        self.assertEqual(active["state"], "active")
        self.verify_owner("local-supervisor", 2)

    def test_verified_feed_rechecks_latest_provenance_after_plan(self):
        exhausted = self.scoped_codex_signal()
        self.assertEqual(self.request("activation-plan", "--verified-feed")["signal_id"], exhausted)
        self.signal("more recent manual observation")
        self.assertEqual(self.request("activation-reserve", "--verified-feed", "--signal-id", str(exhausted))["reason"],
                         "unverified_quota_feed")
        self.verify_owner("codex:default", 1)

    def test_verified_feed_refuses_passed_reset_and_malformed_classification(self):
        expired = self.scoped_codex_signal(-1)
        self.assertEqual(self.request("activation-plan", "--verified-feed")["reason"], "no_current_exhaustion")
        self.assertEqual(self.request("activation-reserve", "--verified-feed", "--signal-id", str(expired))["reason"],
                         "no_current_exhaustion")
        detail = dict(self.codex_quota_detail(), reached=[])
        self.call("signal", "--source", "codex", "--kind", "quota_exhausted", "--expect-holder", "codex:default",
                  "--expect-generation", "1", "--account-scope", SCOPE_DIGEST,
                  "--dedupe", self.codex_quota_key(detail), "--detail", json.dumps(detail))
        self.assertEqual(self.request("activation-plan", "--verified-feed")["reason"], "unverified_quota_feed")
        self.verify_owner("codex:default", 1)

    def test_verified_feed_rejects_expired_and_retired_observations(self):
        old = self.scoped_codex_signal()
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET ts=? WHERE id=?", (time.time() - 7 * 3600, old))
        self.assertEqual(self.request("activation-plan", "--verified-feed")["reason"], "no_current_exhaustion")
        retired = self.scoped_codex_signal(7200)
        self.call("transfer", "--to", "codex:replacement")
        self.assertEqual(self.request("activation-plan", "--verified-feed", generation=2,
                                      cloud_holder="codex:replacement")["reason"], "unverified_quota_feed")
        self.assertEqual(self.request("activation-reserve", "--verified-feed", "--signal-id", str(retired),
                                      generation=2, cloud_holder="codex:replacement")["reason"], "unverified_quota_feed")
        self.verify_owner("codex:replacement", 2)

    def test_verified_feed_cannot_adopt_an_existing_legacy_reservation(self):
        exhausted = self.scoped_codex_signal()
        self.assertEqual(self.reserve(exhausted)["status"], "reserved")
        result = self.request("activation-reserve", "--verified-feed", "--signal-id", str(exhausted))
        self.assertEqual(result, {"status": "idle", "reason": "unverified_quota_feed"})

    def test_verified_feed_finalization_does_not_follow_replaced_scope(self):
        exhausted = self.scoped_codex_signal()
        result = self.request("activation-reserve", "--verified-feed", "--signal-id", str(exhausted))
        self.assertEqual(result["status"], "reserved")
        attempt = result["attempt"]
        scope = "e" * 64
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            detail, = db.execute("SELECT detail FROM signals WHERE id=?", (exhausted,)).fetchone()
            db.execute("UPDATE quota_account_evidence SET scope=? WHERE signal_id=?", (scope, exhausted))
            db.execute("UPDATE quota_owner_pins SET natural_key=? WHERE signal_id=?",
                       (self.codex_quota_key(json.loads(detail), scope), exhausted))
        finalized = self.call("activation-finalize", "--receipt", self.outcome(attempt, "ready", "terminal-1"))
        self.assertEqual((finalized["state"], finalized["reason"]), ("needs_reconciliation", "quota_signal_changed"))
        self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")

    def test_verified_feed_finalization_does_not_fall_back_to_older_observation(self):
        anchor = self.scoped_codex_signal()
        latest = self.scoped_codex_signal(7200)
        attempt = self.request("activation-reserve", "--verified-feed", "--signal-id", str(anchor))["attempt"]
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET ts=? WHERE id=?", (time.time() - 7 * 3600, latest))
        finalized = self.call("activation-finalize", "--receipt", self.outcome(attempt, "ready", "terminal-1"))
        self.assertEqual((finalized["state"], finalized["reason"]), ("needs_reconciliation", "quota_signal_changed"))
        self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")

    def test_verified_claude_feed_rechecks_native_recovery_before_finalizing(self):
        self.project = "hos-claude"
        self.call("init", "--holder", "claude:cloud")
        source = {"source": "claude", "cloud_holder": "claude:cloud"}
        self.call("signal", "--source", "claude", "--kind", "quota_exhausted",
                  "--expect-holder", "claude:cloud", "--expect-generation", "1")
        self.assertEqual(self.request("activation-plan", "--verified-feed", **source)["reason"], "unverified_quota_feed")
        session = "quota-fixture-native-claude"
        self.claude_hook({"hook_event_name": "StopFailure", "error": "rate_limit", "session_id": session})
        plan = self.request("activation-plan", "--verified-feed", **source)
        self.assertEqual(plan["status"], "ready")
        self.assertEqual(plan["signal_id"], plan["observed_signal_id"])
        attempt = self.request("activation-reserve", "--verified-feed", "--signal-id", str(plan["signal_id"]),
                               **source)["attempt"]
        self.claude_hook({"hook_event_name": "Stop", "stop_hook_active": False, "session_id": session,
                          "last_assistant_message": "Fixture complete."})
        finalized = self.call("activation-finalize", "--receipt", self.outcome(attempt, "ready", "terminal-1"))
        self.assertEqual((finalized["state"], finalized["reason"]), ("needs_reconciliation", "quota_signal_changed"))
        self.verify_owner("claude:cloud", 2, "activation_pending", "local-supervisor")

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

    def test_managed_launch_grants_once_and_only_settles_exact_ready(self):
        attempt = self.managed_attempt("managed-ready")
        pin = self.launch_identity(attempt)
        status = ("activation-launch-status", "--attempt", attempt["id"])
        grant = ("activation-launch-grant", "--receipt", json.dumps(pin))
        self.assertEqual(self.call(*status), dict(pin, state="prepared", submission_id=None))
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "ready", "t9"), expect=4)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "absent"), expect=4)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "unknown", "t9"), expect=4)
        self.call("activation-launch-grant", "--receipt", json.dumps(dict(pin, intent_sha256="0" * 64)), expect=4)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.call(*grant), range(4)))
        launch, = (result["launch"] for result in results if result["granted"])
        self.assertRegex(launch["submission_id"], r"^[a-f0-9]{32}$")
        self.assertEqual(launch, dict(pin, state="submitted", submission_id=launch["submission_id"]))
        self.assertEqual([result["launch"] for result in results], [launch] * 4)
        self.assertEqual(self.call(*status), launch)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "unknown", "t9"), expect=4)
        unobserved = self.call("activation-finalize", "--receipt", self.outcome(attempt, "unknown"))
        self.assertIsNone(unobserved["terminal"])
        self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")
        ready = dict(pin, submission_id=launch["submission_id"], outcome="ready", terminal="t9", observed_terminal="t9")
        command = "activation-launch-finalize"
        unknown = dict(ready, outcome="unknown")
        self.call(command, "--receipt", json.dumps(dict(unknown, terminal=None, observed_terminal=None)), expect=4)
        self.call(command, "--receipt", json.dumps(dict(unknown, observed_terminal="t8")), expect=2)
        self.call(command, "--receipt", json.dumps(dict(unknown, submission_id="0" * 32)), expect=4)
        observed = self.call(command, "--receipt", json.dumps(unknown))
        self.assertEqual((observed["state"], observed["terminal"]), ("needs_reconciliation", "t9"))
        self.assertEqual(self.call(*status), launch)
        self.assertEqual(self.call("activation-finalize", "--receipt", self.outcome(attempt, "unknown")), observed)
        self.assertEqual(self.call("activation-finalize", "--receipt", self.outcome(attempt, "unknown", "t9")), observed)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "unknown", "t8"), expect=4)
        self.call(command, "--receipt", json.dumps(dict(ready, observed_terminal="t8")), expect=2)
        self.call(command, "--receipt", json.dumps(dict(ready, submission_id="0" * 32)), expect=4)
        self.call(command, "--receipt", json.dumps(dict(ready, observed_terminal="t8", terminal="t8")), expect=4)
        finalized = self.call(command, "--receipt", json.dumps(ready))
        self.assertEqual((finalized["state"], finalized["terminal"]), ("active", "t9"))
        self.verify_owner("local-supervisor", 2)
        self.assertEqual(self.call(*status), dict(launch, state="ready"))
        journal = self.call("journal", "--tail", "100")
        self.assertEqual(self.call(command, "--receipt", json.dumps(ready)), finalized)
        self.assertEqual(self.call(*grant), {"granted": False, "launch": dict(launch, state="ready")})
        self.assertEqual(self.call("journal", "--tail", "100"), journal)

    def test_prepared_managed_bootstrap_can_roll_back_without_submission(self):
        self.project = "managed-bootstrap"
        self.env["HOS_SUPERVISOR_POLICY"] = "local-first"
        reserve = ("bootstrap-reserve", "--request-id", "managed-fresh", "--generation", "0",
                   "--local-holder", "local-supervisor", "--worktree", "/private/worktree",
                   "--revision", "a" * 40, "--backend", "gpu", "--profile", "q8",
                   "--lanes", json.dumps({"gpu": self.gpu}), "--approve")
        attempt = self.call(*reserve, "--launch-pin", json.dumps(MANAGED_LAUNCH_PIN))["attempt"]
        pin = self.launch_identity(attempt)
        self.call(*reserve, "--launch-pin", json.dumps(dict(MANAGED_LAUNCH_PIN, core="0" * 32)), expect=4)
        self.call("activation-cancel-reserve", "--receipt", json.dumps(self.cancellation_pin(attempt)), expect=4)
        finalize = "activation-launch-finalize"
        absent = dict(pin, submission_id=None, outcome="absent", terminal=None, observed_terminal=None)
        unknown = self.call(finalize, "--receipt", json.dumps(dict(absent, outcome="unknown")))
        self.assertEqual((unknown["state"], unknown["terminal"]), ("needs_reconciliation", None))
        self.assertEqual(self.call("activation-launch-status", "--attempt", attempt["id"]),
                         dict(pin, state="prepared", submission_id=None))
        self.call(finalize, "--receipt", json.dumps(dict(absent, observed_terminal="t9")), expect=4)
        rolled_back = self.call(finalize, "--receipt", json.dumps(absent))
        self.assertEqual((rolled_back["trigger"], rolled_back["state"]), ("bootstrap", "rolled_back"))
        self.verify_owner(None, 2, "unowned")
        self.assertEqual(self.call("activation-launch-grant", "--receipt", json.dumps(pin)),
                         {"granted": False, "launch": dict(pin, state="absent", submission_id=None)})
        self.assertEqual(self.call(finalize, "--receipt", json.dumps(absent)), rolled_back)

    def test_existing_unmanaged_attempt_keeps_legacy_finalize_after_migration(self):
        exhausted = self.signal("unmanaged-launch-upgrade")
        attempt = self.reserve(exhausted)["attempt"]
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("DROP TABLE activation_launches")
        self.assertIsNone(self.call("activation-launch-status", "--attempt", attempt["id"]))
        prior = self.request("activation-reserve", "--signal-id", str(exhausted),
                             "--launch-pin", json.dumps(MANAGED_LAUNCH_PIN))
        self.assertEqual(prior, {"status": "already_attempted", "attempt": attempt})
        self.assertIsNone(self.call("activation-launch-status", "--attempt", attempt["id"]))
        self.assertEqual(self.call("activation-finalize", "--receipt",
                                   self.outcome(attempt, "ready", "terminal-1"))["state"], "active")

    def test_managed_grant_and_prepared_rollback_have_one_winner(self):
        attempt = self.managed_attempt("grant-rollback-race")
        pin = self.launch_identity(attempt)
        gate = Barrier(2)

        def finish(command, receipt):
            gate.wait(timeout=5)
            return self.sup("--project", self.project, command, "--receipt", json.dumps(receipt), expect=None)

        absent = dict(pin, submission_id=None, outcome="absent", terminal=None, observed_terminal=None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            granting = pool.submit(finish, "activation-launch-grant", pin)
            finalizing = pool.submit(finish, "activation-launch-finalize", absent)
            granted, finalized = granting.result(), finalizing.result()
        self.assertEqual(granted.returncode, 0, granted)
        if json.loads(granted.stdout)["granted"]:
            self.assertEqual(finalized.returncode, 4, finalized)
            self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")
        else:
            self.assertEqual(finalized.returncode, 0, finalized)
            self.verify_owner("codex:default", 3)

    def test_database_fences_legacy_owner_updates_before_and_after_grant(self):
        attempt = self.managed_attempt("downgrade-after-lost-grant")
        pin = self.launch_identity(attempt)
        status = ("activation-launch-status", "--attempt", attempt["id"])
        grant = ("activation-launch-grant", "--receipt", json.dumps(pin))
        for phase in ("prepared", "submitted"):
            with self.subTest(phase=phase):
                if phase == "submitted":
                    self.sup("--project", self.project, *grant)
                expected = self.call(*status)
                self.assertEqual(expected["state"], phase)
                with closing(sqlite3.connect(self.state / "supervisor.db")) as db:
                    for holder, generation in (("local-supervisor", 2), ("codex:default", 3)):
                        with self.assertRaisesRegex(sqlite3.IntegrityError, "managed activation must settle"), db:
                            db.execute("UPDATE owner SET holder=?, generation=?, state='active', pending_holder=NULL, "
                                       "updated=? WHERE project=?", (holder, generation, time.time(), self.project))
                    with db:
                        db.execute("UPDATE owner SET updated=? WHERE project=?", (time.time(), self.project))
                self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")
                self.assertEqual(self.call(*status), expected)
        self.assertEqual(self.call(*grant), {"granted": False, "launch": expected})

    def test_managed_ready_obeys_quota_evidence_and_recovers_exact_absent(self):
        attempt = self.managed_attempt("managed-stale-ready")
        pin = self.launch_identity(attempt)
        grant = ("activation-launch-grant", "--receipt", json.dumps(pin))
        launch = self.call(*grant)["launch"]
        self.signal("managed-recovered", kind="quota_recovered")
        native = dict(pin, submission_id=launch["submission_id"], observed_terminal="t9")
        finalize = "activation-launch-finalize"
        result = self.call(finalize, "--receipt", json.dumps(dict(native, outcome="ready", terminal="t9")))
        self.assertEqual((result["state"], result["reason"], result["terminal"]),
                         ("needs_reconciliation", "quota_signal_changed", "t9"))
        self.assertEqual(self.call(*grant), {"granted": False, "launch": launch})
        self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")
        absent = dict(native, outcome="absent", terminal=None)
        for observed in (None, "t8"):
            self.call(finalize, "--receipt", json.dumps(dict(absent, observed_terminal=observed)), expect=4)
        self.assertEqual(self.call(finalize, "--receipt", json.dumps(absent))["state"], "rolled_back")
        self.verify_owner("codex:default", 3)

    def test_managed_cancellation_settles_submission_atomically(self):
        attempt = self.managed_attempt("managed-cancel")
        pin = self.launch_identity(attempt)
        launch = self.call("activation-launch-grant", "--receipt", json.dumps(pin))["launch"]
        cancel = self.cancellation_pin(attempt)
        reserve = "activation-cancel-reserve"
        self.call(reserve, "--receipt", json.dumps(dict(cancel, core="0" * 32)), expect=4)
        reservation = self.call(reserve, "--receipt", json.dumps(cancel))["cancellation"]
        absent = dict(pin, submission_id=launch["submission_id"], outcome="absent", terminal=None, observed_terminal="t9")
        finalize = ("activation-launch-finalize", "--receipt", json.dumps(absent))
        self.call(*finalize, expect=4)
        resolve = ("activation-cancel-resolve", "--receipt",
                   json.dumps(dict(cancel, cancel_id=reservation["cancel_id"], exit_sha256="f" * 64)))
        rolled_back = self.call(*resolve)
        self.assertEqual(rolled_back["state"], "rolled_back")
        self.assertEqual(self.call("activation-launch-status", "--attempt", attempt["id"]), dict(launch, state="absent"))
        self.assertEqual(self.call("activation-cancel-status", "--attempt", attempt["id"]), dict(reservation, state="resolved"))
        journal = self.call("journal", "--tail", "100")
        self.assertEqual(self.call(*resolve), rolled_back)
        self.assertEqual(self.call(*finalize), rolled_back)
        self.assertEqual(self.call("journal", "--tail", "100"), journal)
        self.verify_owner("codex:default", 3)

    def test_exact_cancellation_grant_fences_ready_and_absent_and_replays_resolution(self):
        attempt = self.reserve(self.signal("cancel"))["attempt"]
        pin = self.cancellation_pin(attempt)
        status = ("activation-cancel-status", "--attempt", attempt["id"])
        reserve = ("activation-cancel-reserve", "--receipt", json.dumps(pin))
        self.assertIsNone(self.call(*status))
        with ThreadPoolExecutor(max_workers=4) as pool:
            reservations = list(pool.map(lambda _: self.call(*reserve), range(4)))
        granted, = [result["cancellation"] for result in reservations if result["granted"]]
        self.assertEqual(granted, {**pin, "state": "reserved", "cancel_id": granted["cancel_id"]})
        self.assertEqual([item["cancellation"] for item in reservations], [granted] * 4)
        self.assertEqual(self.call(*status), granted)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "ready", "t9"), expect=4)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "absent"), expect=4)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "unknown", "t8"), expect=4)
        unknown = self.call("activation-finalize", "--receipt", self.outcome(attempt, "unknown", "t9"))
        self.assertEqual((unknown["state"], unknown["terminal"]), ("needs_reconciliation", "t9"))
        self.assertEqual(self.call(*reserve), {"granted": False, "cancellation": granted})
        self.assertEqual(self.call(*status), granted)
        self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")

        receipt = dict(pin, cancel_id=granted["cancel_id"], exit_sha256="f" * 64)
        command = "activation-cancel-resolve"
        for stale in ({"terminal": "t8"}, {"pid": 9999}, {"core": "c" * 32}, {"intent_sha256": "0" * 64},
                      {"created_ms": 123457}, {"cancel_id": "b" * 32}, {"generation": 3}):
            self.call(command, "--receipt", json.dumps({**receipt, **stale}), expect=4)
        rolled_back = self.call(command, "--receipt", json.dumps(receipt))
        self.assertEqual((rolled_back["state"], rolled_back["terminal"]), ("rolled_back", None))
        self.verify_owner("codex:default", 3)
        self.assertEqual(self.call(*status), {**granted, "state": "resolved"})
        self.call("transfer", "--to", "codex:next")
        before = self.call("journal", "--tail", "100")
        self.assertEqual(self.call(command, "--receipt", json.dumps(receipt)), rolled_back)
        self.call(command, "--receipt", json.dumps({**receipt, "exit_sha256": "0" * 64}), expect=4)
        self.assertEqual(self.call("journal", "--tail", "100"), before)
        self.assertEqual(sum(event["event"] == "activation_cancel_reserved" for event in before), 1)
        self.assertEqual(sum(event["event"] == "activation_cancel_resolved" for event in before), 1)
        self.verify_owner("codex:next", 4)

    def test_concurrent_cancel_reservation_and_direct_finalize_have_one_winner(self):
        for outcome in ("ready", "absent"):
            with self.subTest(outcome=outcome):
                self.project = "cancel-race-" + outcome
                self.call("init", "--holder", "codex:default")
                attempt = self.reserve(self.signal("cancel-race"))["attempt"]
                terminal = "t9" if outcome == "ready" else None
                gate = Barrier(2)

                def race(command, receipt):
                    gate.wait(timeout=5)
                    return self.sup("--project", self.project, command, "--receipt", receipt, expect=None)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    cancelling = pool.submit(race, "activation-cancel-reserve", json.dumps(self.cancellation_pin(attempt)))
                    finalizing = pool.submit(race, "activation-finalize", self.outcome(attempt, outcome, terminal))
                    reserved, finalized = cancelling.result(), finalizing.result()
                self.assertEqual(sorted((reserved.returncode, finalized.returncode)), [0, 4], (reserved, finalized))
                if reserved.returncode == 0:
                    self.assertTrue(json.loads(reserved.stdout)["granted"])
                    self.verify_owner("codex:default", 2, "activation_pending", "local-supervisor")
                else:
                    self.assertIsNone(self.call("activation-cancel-status", "--attempt", attempt["id"]))
                    self.assertEqual(json.loads(finalized.stdout)["state"], "active" if outcome == "ready" else "rolled_back")

    def test_cancel_reserve_reply_lost_after_commit_never_grants_again(self):
        attempt = self.reserve(self.signal("cancel-lost-grant"))["attempt"]
        pin = self.cancellation_pin(attempt)
        reserve = ("activation-cancel-reserve", "--receipt", json.dumps(pin))
        argv = [sys.executable, "-B", "-u", str(RECOVERY_CHILD), "after-commit", str(self.state.parent),
                "--project", self.project, *reserve]
        with subprocess.Popen(argv, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0], "reservation never committed")
                boundary = json.loads(process.stdout.readline())
                self.assertTrue(boundary["value"]["granted"])
                process.kill()
                self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)
        self.assertEqual(self.call(*reserve), {**boundary["value"], "granted": False})
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "ready", "t9"), expect=4)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "absent"), expect=4)

    def test_bootstrap_cancellation_pins_terminal_and_restores_unowned_generation(self):
        self.project = "cancel-bootstrap"
        self.env["HOS_SUPERVISOR_POLICY"] = "local-first"
        attempt = self.call("bootstrap-reserve", "--request-id", "cancel-fresh", "--generation", "0",
                            "--local-holder", "local-supervisor", "--worktree", "/private/worktree",
                            "--revision", "a" * 40, "--backend", "gpu", "--profile", "q8",
                            "--lanes", json.dumps({"gpu": self.gpu}), "--approve")["attempt"]
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "unknown", "t9"))
        pin = self.cancellation_pin(attempt)
        reserve = "activation-cancel-reserve"
        self.call(reserve, "--receipt", json.dumps({**pin, "terminal": "t8"}), expect=4)
        self.call(reserve, "--receipt", json.dumps({**pin, "pid": True}), expect=2)
        self.call(reserve, "--receipt", json.dumps(pin)[:-1] + ', "pid": 42}', expect=2)
        result = self.call(reserve, "--receipt", json.dumps(pin))
        self.call(reserve, "--receipt", json.dumps({**pin, "created_ms": 2}), expect=4)
        self.call("activation-finalize", "--receipt", self.outcome(attempt, "absent"), expect=4)
        receipt = dict(pin, cancel_id=result["cancellation"]["cancel_id"], exit_sha256="f" * 64)
        rolled_back = self.call("activation-cancel-resolve", "--receipt", json.dumps(receipt))
        self.assertEqual((rolled_back["trigger"], rolled_back["state"]), ("bootstrap", "rolled_back"))
        self.verify_owner(None, 2, "unowned")

    def test_existing_ledger_finalizes_without_cancellation_and_then_refuses_a_grant(self):
        attempt = self.reserve(self.signal("legacy-ledger"))["attempt"]
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("DROP TABLE activation_cancellations")
        finalized = self.call("activation-finalize", "--receipt", self.outcome(attempt, "ready", "t9"))
        self.assertEqual(finalized["state"], "active")
        self.assertIsNone(self.call("activation-cancel-status", "--attempt", attempt["id"]))
        self.call("activation-cancel-reserve", "--receipt", json.dumps(self.cancellation_pin(attempt)), expect=4)

    def test_cancel_resolution_failure_leaves_the_reservation_pending(self):
        attempt = self.reserve(self.signal("cancel-resolve-rollback"))["attempt"]
        pin = self.cancellation_pin(attempt)
        reservation = self.call("activation-cancel-reserve", "--receipt", json.dumps(pin))["cancellation"]
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db, db:
            db.execute("UPDATE owner SET pending_holder='local-other' WHERE project=?", (self.project,))
        receipt = dict(pin, cancel_id=reservation["cancel_id"], exit_sha256="f" * 64)
        self.call("activation-cancel-resolve", "--receipt", json.dumps(receipt), expect=4)
        self.assertEqual(self.call("activation-cancel-status", "--attempt", attempt["id"]), reservation)
        self.assertEqual(self.call("activation-status", "--attempt", attempt["id"]), attempt)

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
