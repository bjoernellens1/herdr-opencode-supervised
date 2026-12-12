import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from test_supervisor import SupBase


class ActionLedger(SupBase):
    project = "hos-actions"
    holder = "codex:default"
    digest = hashlib.sha256(b"fixture payload").hexdigest()

    def setUp(self):
        super().setUp()
        self.call("init", "--holder", self.holder)

    def call(self, *args, **kwargs):
        return self.sup_json("--project", self.project, *args, **kwargs)

    def authority(self, holder=None, generation=1):
        return ("--holder", holder or self.holder, "--generation", str(generation))

    def command(self, command, action="request-1", *, holder=None, generation=1, kind="send", target="worker-1",
                digest=None):
        return (command, action, *self.authority(holder, generation), "--kind", kind, "--target", target,
                "--payload-sha256", self.digest if digest is None else digest)

    def approve(self, action="request-1", **kwargs):
        return self.call(*self.command("action-approve", action, **kwargs))

    def reserve(self, action="request-1", *, expect=0, **kwargs):
        return self.call(*self.command("action-reserve", action, **kwargs), expect=expect)

    def resolve(self, outcome, action="request-1", *args, **kwargs):
        return self.call("action-resolve", action, *self.authority(), "--outcome", outcome, *args, **kwargs)

    def test_requires_project_owner_and_exact_approval(self):
        command = self.command("action-approve")
        self.sup(*command, expect=2)
        self.sup("--project", "default", *command, expect=2)
        self.sup("--project", "unmanaged", *command, expect=3)
        self.assertEqual(self.sup_json("--project", "unmanaged", "check", *self.authority()), {"managed": False})
        for bad in ({"holder": "other"}, {"generation": 2}, {"target": "../other-project"}, {"digest": "bogus"}):
            with self.subTest(bad=bad):
                expected = 3 if any(key in bad for key in ("holder", "generation")) else 2
                self.call(*self.command("action-approve", **bad), expect=expected)
        self.reserve(expect=2)
        row = self.approve()
        self.assertEqual((row["state"], row["payload_sha256"]), ("approved", self.digest))
        self.assertEqual(self.approve(), row)
        self.assertIsNone(self.call("action-status"))
        for conflict in ({"target": "worker-2"}, {"kind": "cancel"}, {"digest": "a" * 64}):
            with self.subTest(conflict=conflict):
                self.reserve(expect=4, **conflict)
        self.sup("--project", "other", "action-status", row["id"], expect=2)

    def test_concurrent_retries_get_exactly_one_delivery_grant(self):
        self.approve()
        with ThreadPoolExecutor(max_workers=8) as pool:
            reservations = list(pool.map(lambda _: self.reserve(), range(8)))
        self.assertEqual(sum(r["granted"] for r in reservations), 1)
        self.assertTrue(all(r["action"]["state"] == "reserved" for r in reservations))
        # A restarted process inspects the pending action and cannot send again.
        self.assertEqual(self.call("action-status"), reservations[0]["action"])
        self.assertFalse(self.reserve()["granted"])

    def test_reconciliation_blocks_dispatch_and_transfer_until_observed(self):
        self.approve()
        self.resolve("absent", expect=4)
        self.reserve()
        self.approve("request-2")
        self.reserve("request-2", expect=4)
        state = self.resolve("unknown")
        self.assertEqual(state["state"], "uncertain")
        self.assertEqual(self.resolve("unknown"), state)
        self.assertFalse(self.reserve()["granted"])
        self.call("transfer", "--to", "claude", "--abort-handback", expect=4)
        self.call("handback", "--to", "claude", expect=4)
        self.reserve("request-2", expect=4)
        resolved = self.resolve("applied", "request-1", "--reference", "native-terminal-1")
        self.assertEqual((resolved["state"], resolved["reference"]), ("applied", "native-terminal-1"))
        self.assertEqual(self.resolve("applied", "request-1", "--reference", "native-terminal-1"), resolved)
        self.resolve("absent", expect=4)
        self.assertFalse(self.reserve()["granted"])
        self.assertIsNone(self.call("action-status"))
        self.assertEqual(self.call("handback", "--to", "claude")["state"], "handback_pending")
        self.assertEqual(self.call("claim", "--holder", "claude")["generation"], 2)
        self.reserve("request-2", expect=3)
        self.reserve("request-2", holder="claude", generation=2, expect=4)

    def test_verified_absence_never_reopens_a_delivery_grant(self):
        self.approve()
        self.assertTrue(self.reserve()["granted"])
        self.assertEqual(self.resolve("absent")["state"], "absent")
        self.assertFalse(self.reserve()["granted"])
        self.assertEqual(self.call("transfer", "--to", "claude")["generation"], 2)

    def test_f4_activation_stays_queued_while_effect_is_pending(self):
        self.approve()
        self.reserve()
        env = dict(self.env, HOS_SUPERVISOR_AUTO_FAILOVER="1")
        signal = self.call("signal", "--source", "codex", "--kind", "quota_exhausted")
        inputs = ("--source", "codex", "--cloud-holder", self.holder, "--generation", "1",
                  "--local-holder", "local-supervisor", "--lanes",
                  json.dumps({"gpu": {"state": "ready", "profile": "q8", "qualified": True}}))
        self.assertEqual(self.call("activation-plan", *inputs)["reason"], "action_reconciliation_required")
        result = self.call("activation-reserve", *inputs, "--signal-id", str(signal["id"]), env=env)
        self.assertEqual(result["status"], "queued")
        self.assertEqual(self.call("owner")["generation"], 1)
        self.resolve("absent")
        result = self.call("activation-reserve", *inputs, "--signal-id", str(signal["id"]), env=env)
        self.assertEqual(result["status"], "reserved")
        self.reserve(expect=3)

    def test_reserve_and_transfer_race_has_one_winner(self):
        self.approve()
        with ThreadPoolExecutor(max_workers=2) as pool:
            reserve = pool.submit(self.sup, "--project", self.project, *self.command("action-reserve"), expect=None)
            transfer = pool.submit(self.sup, "--project", self.project, "transfer", "--to", "claude", expect=None)
        pair = reserve.result(), transfer.result()
        outcomes = tuple(result.returncode for result in pair)
        self.assertIn(outcomes, ((0, 4), (3, 0)))
        if outcomes == (0, 4):
            self.assertTrue(json.loads(pair[0].stdout)["granted"])
            self.assertEqual(self.call("owner")["generation"], 1)
        else:
            self.assertIsNone(self.call("action-status"))
            self.assertEqual(self.call("owner")["generation"], 2)

    def test_failed_journal_rolls_back_approval_reserve_and_resolution(self):
        def watch_event(event):
            with closing(sqlite3.connect(self.state / "supervisor.db")) as db:
                db.execute("DROP TRIGGER IF EXISTS fail_journal")
                if event is not None:
                    db.execute(f"CREATE TRIGGER fail_journal BEFORE INSERT ON journal WHEN NEW.event='{event}' "
                               "BEGIN SELECT RAISE(ABORT, 'fixture journal write failed'); END")

        watch_event("action_approved")
        self.call(*self.command("action-approve"), expect=1)
        self.call("action-status", "request-1", expect=2)
        watch_event(None)
        self.approve()
        watch_event("action_reserved")
        failure = self.sup("--project", self.project, *self.command("action-reserve"), expect=1)
        self.assertEqual(failure.stdout, "")
        self.assertEqual(self.call("action-status", "request-1")["state"], "approved")
        watch_event(None)
        self.assertTrue(self.reserve()["granted"])
        watch_event("action_applied")
        self.resolve("applied", expect=1)
        self.assertEqual(self.call("action-status")["state"], "reserved")
        self.call("transfer", "--to", "claude", expect=4)
        watch_event(None)
        self.assertEqual(self.resolve("applied")["state"], "applied")

    def test_scoped_pi_report_and_native_custody_commit_together(self):
        action, report, reference = "request-1", "fixture-pi-report", "a" * 32 + ":t1"
        self.approve(kind="spawn")
        self.reserve(kind="spawn")
        self.resolve("applied", action, "--reference", reference)
        native = {"session": "01a2658c-8169-7c8e-81fb-091e976b12cf", "job": "b" * 32,
                  "evidence": [128, 24, 42, "c" * 64]}
        body = "Fixture Pi report"
        command = ("report", "--worker", "pi-worker", "--text", body, "--id", report,
                   "--spawn", action, "--reference", reference, *self.authority())
        database = self.state / "supervisor.db"
        with closing(sqlite3.connect(database)) as db:
            db.execute("CREATE TRIGGER fail_pi_custody BEFORE INSERT ON pi_action_custody "
                       "BEGIN SELECT RAISE(ABORT, 'fixture custody write failed'); END")
        self.call(*command, "--pi-custody", json.dumps(native), expect=1)
        self.assertEqual(self.call("inbox"), [])
        self.call("pi-custody", action, expect=2)
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP TRIGGER fail_pi_custody")
        self.assertFalse(self.call(*command, "--pi-custody", json.dumps(native))["duplicate"])
        self.assertTrue(self.call(*command, "--pi-custody", json.dumps(native, sort_keys=True))["duplicate"])
        self.call(*command, "--pi-custody", json.dumps(dict(native, job="d" * 32)), expect=4)
        self.assertEqual(len(self.call("inbox")), 1)
        receipt = self.call("pi-custody", action)
        self.assertEqual({key: receipt[key] for key in native}, native)
        self.assertEqual((receipt["report_id"], receipt["report_sha256"]),
                         (report, hashlib.sha256(body.encode()).hexdigest()))
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE reports SET body=? WHERE id=?", ("tampered body", report))
        self.call("pi-custody", action, expect=4)
