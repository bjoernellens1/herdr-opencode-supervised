"""CPU-only coverage for operator-approved proactive local ownership."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from test_supervisor import SupBase


class LocalBootstrap(SupBase):
    project = "local-fixture"
    revision = "a" * 40

    def setUp(self):
        super().setUp()
        self.env["HOS_SUPERVISOR_POLICY"] = "local-only"
        self.worktree = str(Path(self.tmp.name) / "fixture-checkout")

    def call(self, *args, **kwargs):
        return self.sup_json("--project", self.project, *args, **kwargs)

    def request(self, command, *, request_id="new-local", generation=0, holder=None, revision=None,
                approve=True, lanes=None, expect=0):
        lanes = lanes if lanes is not None else {"gpu": {"state": "ready", "qualified": True, "profile": "q8"}}
        return self.call(command, "--request-id", request_id, "--local-holder", "local-supervisor",
                         "--generation", str(generation), "--worktree", self.worktree,
                         "--revision", revision or self.revision, "--backend", "gpu", "--profile", "q8",
                         "--lanes", json.dumps(lanes), *(("--holder", holder) if holder is not None else ()),
                         *(("--approve",) if approve and command == "bootstrap-reserve" else ()), expect=expect)

    def finalize(self, attempt, outcome, terminal=None, **kwargs):
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        return self.call("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome=outcome, terminal=terminal)),
                         **kwargs)

    def test_explicit_approval_and_lane_then_new_generation_without_quota_signal(self):
        self.request("bootstrap-reserve", approve=False, expect=2)
        busy = {"gpu": {"state": "busy", "qualified": True, "profile": "q8"}}
        self.assertEqual(self.request("bootstrap-reserve", lanes=busy)["status"], "queued")
        self.assertEqual(self.request("bootstrap-plan")["status"], "ready")
        self.call("owner", expect=2)
        attempt = self.request("bootstrap-reserve")["attempt"]
        self.assertEqual((attempt["trigger"], attempt["revision"], attempt["worktree"]),
                         ("bootstrap", self.revision, self.worktree))
        self.assertEqual(self.call("activation-status", "--attempt", attempt["id"]), attempt)
        self.assertEqual(self.call("activation-status"), attempt)
        self.assertEqual(self.call("owner")["state"], "activation_pending")
        self.call("check", "--holder", "local-supervisor", "--generation", "1", expect=3)
        self.assertEqual(self.finalize(attempt, "ready", "t17")["state"], "active")
        authority = self.call("check", "--holder", "local-supervisor", "--generation", "1")
        self.assertTrue(authority["ok"])
        self.assertEqual(self.call("signals"), [])
        self.assertEqual(self.request("bootstrap-reserve")["status"], "already_attempted")
        self.request("bootstrap-reserve", revision="b" * 40, expect=4)

    def test_concurrent_retries_and_rollback_preserve_generation_for_an_unowned_project(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            reservations = list(executor.map(lambda _: self.request("bootstrap-reserve"), range(4)))
        self.assertEqual(sum(r["status"] == "reserved" for r in reservations), 1)
        attempt = reservations[0]["attempt"]
        self.assertEqual(self.finalize(attempt, "unknown", "t19")["state"], "needs_reconciliation")
        self.finalize(attempt, "ready", "t23", expect=4)
        self.assertEqual(self.finalize(attempt, "absent")["state"], "rolled_back")
        owner = self.call("owner")
        self.assertEqual((owner["holder"], owner["state"], owner["generation"]), (None, "unowned", 2))
        self.call("transfer", "--to", "local-supervisor", expect=4)
        self.request("bootstrap-reserve", request_id="retry-stale", expect=3)
        retry = self.request("bootstrap-reserve", request_id="retry-approved", generation=2)["attempt"]
        self.assertEqual(retry["generation"], 3)

    def test_scope_and_existing_owner_action_boundaries(self):
        self.env["HOS_SUPERVISOR_POLICY"] = "cloud-only"
        self.call("init", "--holder", "codex:main")
        self.request("bootstrap-reserve", holder="codex:main", generation=1, expect=2)
        self.env["HOS_SUPERVISOR_POLICY"] = "local-first"
        self.request("bootstrap-reserve", holder="codex:other", generation=1, expect=3)
        self.request("bootstrap-reserve", holder="codex:main", generation=2, expect=3)
        action = ("dispatch", "--holder", "codex:main", "--generation", "1", "--kind", "spawn",
                  "--target", "worker", "--payload-sha256", "a" * 64)
        self.call("action-approve", *action)
        self.call("action-reserve", *action)
        self.request("bootstrap-reserve", holder="codex:main", generation=1, expect=4)
        self.call("action-resolve", "dispatch", "--holder", "codex:main", "--generation", "1", "--outcome", "absent")
        attempt = self.request("bootstrap-reserve", holder="codex:main", generation=1)["attempt"]
        self.call("check", "--holder", "codex:main", "--generation", "1", expect=3)
        self.env["HOS_SUPERVISOR_POLICY"] = "auto-failover"
        self.finalize(attempt, "ready", "t7", expect=2)
        self.finalize(attempt, "absent")
        owner = self.call("owner")
        self.assertEqual((owner["holder"], owner["generation"]), ("codex:main", 3))
        self.assertEqual(self.call("signals"), [])

    def test_journal_failure_rolls_back_both_bootstrap_and_new_owner(self):
        self.assertIsNone(self.call("activation-status"))
        with closing(sqlite3.connect(self.state / "supervisor.db")) as db:
            db.execute("CREATE TRIGGER bootstrap_journal_failure BEFORE INSERT ON journal "
                       "WHEN NEW.event='bootstrap_reserved' BEGIN SELECT RAISE(ABORT, 'fixture write failure'); END")
            self.request("bootstrap-reserve", expect=1)
            self.assertIsNone(self.call("activation-status"))
            self.call("owner", expect=2)
            db.execute("DROP TRIGGER bootstrap_journal_failure")
        self.assertEqual(self.request("bootstrap-reserve")["attempt"]["generation"], 1)
