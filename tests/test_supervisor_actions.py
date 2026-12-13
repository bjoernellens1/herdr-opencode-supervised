import hashlib
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from test_supervisor import SUP, SupBase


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

    def test_native_spawn_requires_a_terminal_receipt_on_the_approved_core(self):
        core = "a" * 32
        scope = {"kind": "spawn", "target": f"worktree:{core}:{self.digest}"}
        self.approve(**scope)
        reserved = self.reserve(**scope)["action"]
        self.resolve("applied", expect=2)
        self.assertEqual(self.call("action-status"), reserved)
        pending = self.resolve("unknown")
        for reference in ("legacy-terminal", f"{core}:t", f"{core}:t1:turn:0", "b" * 32 + ":t1"):
            with self.subTest(reference=reference):
                self.resolve("applied", "request-1", "--reference", reference, expect=2)
                self.assertEqual(self.call("action-status"), pending)
        self.call("transfer", "--to", "claude", expect=4)
        reference = f"{core}:t12z"
        applied = self.resolve("applied", "request-1", "--reference", reference)
        self.assertEqual((applied["state"], applied["reference"]), ("applied", reference))
        self.assertEqual(self.resolve("applied", "request-1", "--reference", reference), applied)
        self.assertEqual(self.call("transfer", "--to", "claude")["generation"], 2)

    def test_native_send_and_stop_require_receipts_for_the_approved_terminal(self):
        core = "a" * 32
        terminal = f"{core}:t1"
        foreign = "b" * 32 + ":t1"
        invalid_send = (terminal, f"{core}:t:turn:5", f"{terminal}:turn", f"{terminal}:turn:unknown", f"{terminal}:turn:{2**64}")
        for kind, suffix, invalid in (("send", ":turn:5", invalid_send),
                                      ("cancel", "", (f"{terminal}:turn:5",))):
            with self.subTest(kind=kind):
                scope = {"kind": kind, "target": f"terminal:{terminal}"}
                self.approve(kind, **scope)
                self.reserve(kind, **scope)
                self.resolve("applied", kind, expect=2)
                pending = self.resolve("unknown", kind)
                journal = self.call("journal")
                for bad in (f"{core}:t2{suffix}", foreign + suffix, *invalid):
                    with self.subTest(reference=bad):
                        self.resolve("applied", kind, "--reference", bad, expect=2)
                        self.assertEqual(self.call("action-status"), pending)
                self.assertEqual(self.call("journal"), journal)
                self.assertFalse(self.reserve(kind, **scope)["granted"])
                self.call("transfer", "--to", "claude", expect=4)
                applied = self.resolve("applied", kind, "--reference", terminal + suffix)
                self.assertEqual((applied["state"], applied["reference"]), ("applied", terminal + suffix))
                self.assertEqual(self.resolve("applied", kind, "--reference", terminal + suffix), applied)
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

    def native_report(self, action, report, reference, body="Fixture native NPU report", worker="npu-explorer"):
        return ("report", "--worker", worker, "--text", body, "--id", report,
                "--spawn", action, "--reference", reference, *self.authority(), "--native-provenance")

    def pi_recovery_fixture(self, *, committed_interrupted=False, newer=False, same_owner=False):
        core = "a" * 32
        checkout = hashlib.sha256(self.tmp.name.encode()).hexdigest() if same_owner else "b" * 64
        target = f"worktree:{core}:{checkout}"
        native = {"session": "01a2658c-8169-7c8e-81fb-091e976b12cf", "job": "c" * 32,
                  "evidence": [128, 24, 42, "d" * 64]}
        successor = "claude:next"

        def applied(action, terminal, holder=None, generation=1):
            reference = f"{core}:{terminal}"
            options = {"holder": holder, "generation": generation, "kind": "spawn", "target": target}
            self.approve(action, **options)
            self.assertTrue(self.reserve(action, **options)["granted"])
            self.call("action-resolve", action, *self.authority(holder, generation),
                      "--outcome", "applied", "--reference", reference)
            return reference

        def report(action, reference, evidence):
            key = json.dumps(["hos-scoped-pi", self.project, action], separators=(",", ":")).encode()
            report_id = hashlib.sha256(key).hexdigest()[:32]
            self.call("report", "--id", report_id, "--worker", "pi-worker", "--text", f"Report for {action}",
                      "--spawn", action, "--reference", reference, *self.authority(),
                      "--pi-custody", json.dumps(dict(native, evidence=evidence)))

        seed = applied("committed", "t1")
        report("committed", seed, native["evidence"])
        interrupted = applied("interrupted", "t2")
        if committed_interrupted:
            report("interrupted", interrupted, [192, 24, 42, "e" * 64])
        if newer:
            report("newer", applied("newer", "t3"), [192, 24, 42, "e" * 64])
        if same_owner:
            successor, generation = self.holder, 1
        else:
            generation = self.call("transfer", "--to", successor)["generation"]
            self.assertEqual(generation, 2)
        worker = applied("successor", "t4", successor, generation)
        return {
            "action": "successor", "holder": successor, "generation": str(generation),
            "worker-reference": worker, "prior-action": "interrupted", "reference": interrupted,
            "prior-payload-sha256": self.digest, "source-action": "committed", "job": native["job"],
            "session": native["session"], "evidence": json.dumps(native["evidence"]),
        }, target, native

    def call_pi_recovery(self, options, *, expect=0):
        arguments = tuple(arg for key, value in options.items() for arg in ("--" + key, value))
        return self.call("pi-continuation-recovery", *arguments, expect=expect)

    def test_pi_recovery_grants_only_exact_retired_and_current_actions_read_only(self):
        options, target, native = self.pi_recovery_fixture()
        database = self.state / "supervisor.db"
        before = database.read_bytes()
        result = self.call_pi_recovery(options)
        self.assertEqual(result, {"recoverable": True, "project": self.project, "action_id": "successor",
                                  "prior_action_id": "interrupted", "source_action_id": "committed",
                                  "generation": 2, "prior_generation": 1, "target": target,
                                  "reference": options["reference"], "worker_reference": options["worker-reference"],
                                  "payload_sha256": self.digest, **native})
        self.assertEqual(self.call_pi_recovery(options), result)
        for field, value, code in (
                ("generation", "1", 3), ("worker-reference", "a" * 32 + ":t8", 4),
                ("reference", "a" * 32 + ":t9", 4), ("prior-payload-sha256", "e" * 64, 4),
                ("source-action", "interrupted", 2), ("job", "e" * 32, 4),
                ("evidence", '[128,24,42,"' + "e" * 64 + '"]', 4)):
            with self.subTest(field=field):
                self.call_pi_recovery({**options, field: value}, expect=code)
        self.assertEqual(database.read_bytes(), before)

    def test_pi_recovery_refuses_crashed_action_with_committed_report(self):
        options, _, _ = self.pi_recovery_fixture(committed_interrupted=True)
        self.call_pi_recovery(options, expect=4)
        self.assertEqual(len(self.call("inbox")), 2)

    def test_same_owner_pi_recovery_fences_reports_only_after_exact_worker_retirement(self):
        boot = Path("/proc/sys/kernel/random/boot_id")
        if not boot.is_file():
            self.skipTest("same-generation worker identity requires Linux procfs")
        options, target, native = self.pi_recovery_fixture(same_owner=True)
        namespace = Path("/proc/self/ns/pid").stat()
        hc = Path(self.tmp.name) / "hc"
        terminal_path = hc.with_name("terminal.json")
        hc.write_text(f"#!{sys.executable}\n"
                      "import json, sys\n"
                      f"from pathlib import Path\n"
                      f"print(json.dumps({{'core': {{'id': {'a' * 32!r}}}}}) if sys.argv[1] == 'server' "
                      f"else Path({str(terminal_path)!r}).read_text())\n")
        hc.chmod(0o700)
        self.env["HOS_HC"] = str(hc)
        with subprocess.Popen(["sleep", "60"]) as process:
            try:
                status = Path("/proc", str(process.pid), "stat").read_text()
                worker = {"pid": process.pid, "start": status.rsplit(") ", 1)[1].split()[19],
                          "boot_id": boot.read_text().strip(),
                          "pid_namespace": [namespace.st_dev, namespace.st_ino]}
                pin = ("pi-worker-pin", options["prior-action"], *self.authority(),
                       "--reference", options["reference"], "--worker", json.dumps(worker))
                native_row = {"address": "t2", "state": "live", "pid": process.pid, "cwd": self.tmp.name,
                              "labels": {"hos-project": self.project, "hos-action": options["prior-action"],
                                         "hos-worktree": target.rsplit(":", 1)[-1]}}
                terminal_path.write_text(json.dumps({**native_row, "pid": process.pid + 1}))
                self.call(*pin, expect=4)
                terminal_path.write_text(json.dumps(native_row))
                self.assertEqual(self.call(*pin), {"worker": worker})
                self.assertEqual(self.call(*pin), {"worker": worker})
                self.call_pi_recovery(options, expect=4)
                options["prior-worker"] = json.dumps(worker)
                self.call_pi_recovery(options, expect=4)
            finally:
                process.kill()
                process.wait(timeout=5)

        self.call_pi_recovery(options, expect=4)
        terminal_path.write_text(json.dumps({**native_row, "state": "finished"}))
        self.call_pi_recovery({**options, "prior-worker": json.dumps({**worker, "start": "0"})}, expect=4)
        report_id = hashlib.sha256(json.dumps(
            ["hos-scoped-pi", self.project, options["prior-action"]], separators=(",", ":")).encode()).hexdigest()[:32]
        report = ("report", "--id", report_id, "--worker", "pi-worker", "--text", "Late Pi report",
                  "--spawn", options["prior-action"], "--reference", options["reference"],
                  *self.authority(), "--pi-custody", json.dumps(native))

        def result(command):
            return subprocess.run(command, env=self.env, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=10).returncode

        arguments = [arg for key, value in options.items() for arg in ("--" + key, value)]
        prefix = [sys.executable, str(SUP), "--project", self.project]
        with ThreadPoolExecutor(max_workers=2) as pool:
            recovery = pool.submit(result, [*prefix, "pi-continuation-recovery", *arguments])
            publication = pool.submit(result, [*prefix, *report])
            winner = (recovery.result(), publication.result())
        self.assertIn(winner, ((0, 3), (4, 0)))
        if winner == (0, 3):
            self.assertEqual(self.call_pi_recovery(options)["prior_worker"], worker)
            self.call(*report, expect=3)
            self.assertEqual(len(self.call("inbox")), 1)
        else:
            self.call_pi_recovery(options, expect=4)
            self.assertEqual(len(self.call("inbox")), 2)

    def test_pi_recovery_refuses_superseded_source_even_if_crashed_action_has_no_report(self):
        options, _, _ = self.pi_recovery_fixture(newer=True)
        self.call_pi_recovery(options, expect=4)
        self.assertEqual(len(self.call("inbox")), 2)

    def test_native_report_readback_replay_and_generation_fence(self):
        action, report, reference = "request-1", "native-report", "a" * 32 + ":t1"
        body = "Fixture native NPU report"
        target = "worktree:" + "a" * 32 + ":" + "b" * 64
        self.approve(kind="spawn", target=target)
        self.reserve(kind="spawn", target=target)
        command = self.native_report(action, report, reference, body)
        self.call(*command, expect=3)  # A reservation is not an applied spawn.
        self.resolve("applied", action, "--reference", reference)
        self.call(*self.native_report(action, report, "a" * 32 + ":t2"), expect=3)
        self.call(*command, "--pi-custody", "{}", expect=2)
        self.assertEqual(self.call(*command), {"id": report, "duplicate": False})
        self.assertEqual(self.call(*command), {"id": report, "duplicate": True})
        self.call(*self.native_report(action, report, reference, "different report"), expect=4)
        self.call(*self.native_report(action, report, reference, worker="another-worker"), expect=4)

        self.approve("second-spawn", kind="spawn", target=target)
        self.reserve("second-spawn", kind="spawn", target=target)
        self.resolve("applied", "second-spawn", "--reference", "a" * 32 + ":t3")
        self.call(*self.native_report("second-spawn", report, "a" * 32 + ":t3"), expect=4)
        expected = {"project": self.project, "report_id": report, "action_id": action, "reference": reference,
                    "holder": self.holder, "generation": 1, "target": target, "payload_sha256": self.digest,
                    "worker": "npu-explorer", "report_sha256": hashlib.sha256(body.encode()).hexdigest()}
        self.assertEqual(self.call("native-report-source", report), expected)
        self.sup("--project", "other", "native-report-source", report, expect=2)
        self.assertEqual(len(self.call("inbox")), 1)

        self.call("transfer", "--to", "claude")
        self.call("claim", "--holder", "claude")
        self.call(*command, expect=3)
        self.assertEqual(self.call("native-report-source", report), expected)

    def test_native_report_and_source_roll_back_together(self):
        action, report, reference = "request-1", "native-report", "a" * 32 + ":t1"
        self.approve(kind="spawn")
        self.reserve(kind="spawn")
        self.resolve("applied", action, "--reference", reference)
        command = self.native_report(action, report, reference)
        database = self.state / "supervisor.db"
        with closing(sqlite3.connect(database)) as db:
            db.execute("CREATE TRIGGER fail_native_source BEFORE INSERT ON native_report_sources "
                       "BEGIN SELECT RAISE(ABORT, 'fixture native source write failed'); END")
        self.call(*command, expect=1)
        self.assertEqual(self.call("inbox"), [])
        self.call("native-report-source", report, expect=2)
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP TRIGGER fail_native_source")
        self.assertEqual(self.call(*command), {"id": report, "duplicate": False})
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("UPDATE reports SET body=? WHERE project=? AND id=?", ("changed report", self.project, report))
        self.call("native-report-source", report, expect=4)

    def test_native_report_does_not_relabel_historical_unscoped_report(self):
        action, report, reference = "request-1", "old-report", "a" * 32 + ":t1"
        command = self.native_report(action, report, reference)
        legacy = ("report", "--worker", "npu-explorer", "--text", "Fixture native NPU report", "--id", report)
        self.call(*legacy)
        original, = self.call("inbox")
        database = self.state / "supervisor.db"
        with closing(sqlite3.connect(database)) as db:
            db.execute("DROP TABLE native_report_sources")
        self.call("native-report-source", report, expect=2)
        with closing(sqlite3.connect(database)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='native_report_sources'").fetchone())
        self.assertEqual(self.call(*legacy), {"id": report, "duplicate": True})
        self.approve(kind="spawn")
        self.reserve(kind="spawn")
        self.resolve("applied", action, "--reference", reference)
        self.call(*command, expect=4)
        self.call("native-report-source", report, expect=2)
        self.assertEqual(self.call("inbox"), [original])
