"""Use the real action ledger with a private read-only native RPC boundary."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
NATIVE_HERDR = os.environ.get("HOS_TEST_HC")
PROJECT, SPAWN, STOP = "private-project", "approved-spawn", "approved-stop"
OLD, HOLDER = "codex:private-first", "codex:private-successor"
SOURCE, DESTINATION = "a" * 32, "b" * 32
REFERENCE = f"{DESTINATION}:t2"
CHECKOUT = "/private/checkout"
WORKTREE = hashlib.sha256(CHECKOUT.encode()).hexdigest()
PID, CREATED = 1957, 1797180727620


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class NativeRemoteStopReconcile(unittest.TestCase):
    @unittest.skipUnless(NATIVE_HERDR, "set HOS_TEST_HC to the pinned Herdr-core 0.1.23 executable")
    def test_same_source_crash_preserves_the_original_remote_stop(self):
        receipt = self.run_native("--remote-stop-reconcile", "--same-source-crash")
        for field in ("same_core_restarted_after_exact_source_process_exit", "original_holder_and_parent_restored",
                      "remote_stop_settled_by_operator_cli", "pending_stop_fenced_retry_and_transfer"):
            self.assertIs(receipt[field], True, field)

    @unittest.skipUnless(NATIVE_HERDR, "set HOS_TEST_HC to the pinned Herdr-core 0.1.23 executable")
    def test_explicit_replacement_reconciles_the_original_remote_stop(self):
        receipt = self.run_native("--source-restart-after-stop")
        for field in ("source_core_replaced_while_stop_unresolved", "remote_stop_settled_by_replacement_operator_cli",
                      "same_destination_stop_reconciled_without_redelivery", "original_source_ledger_and_report_preserved",
                      "replacement_source_parent_address_isolated"):
            self.assertIs(receipt[field], True, field)

    def run_native(self, *options):
        fixture = Path(__file__).with_name("fixtures") / "private_hc_authenticated_partition.py"
        result = subprocess.run([sys.executable, "-B", fixture, "--hc", NATIVE_HERDR, "--local", "--dispatch-remote-spawn",
                                 *options], capture_output=True, text=True, timeout=110)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt.get("remote_stop_native_deliveries", receipt.get("stop_native_deliveries")), 1)
        self.assertEqual(receipt["durable_reports"], 1)
        for field in ("verified", "private_teardown_complete"):
            self.assertIs(receipt[field], True, field)
        return receipt


class RemoteStopReconcile(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        root = Path(private.name)
        self.enterContext(patch.dict(os.environ, {"HOS_SUPERVISOR_STATE_DIR": str(root / "ledger"),
                                                 "HOS_SUPERVISOR_POLICY": "cloud-only"}))
        self.pin = {"source_core": SOURCE, "peer": "peer", "core": DESTINATION, "route": ["strict-ssh", True, "private"],
                    "parent": "t1", "cwd": CHECKOUT, "name": "worker", "argv": ["/usr/bin/true"]}
        self.pin_path = root / "spawn.json"
        self.pin_path.write_text(json.dumps(self.pin))
        self.source = SOURCE
        self.machine = {"name": "peer", "id": DESTINATION, "state": "connected",
                        "target": "strict-ssh", "via": True, "session": "private"}
        self.row = {"address": "peer/t2", "state": "finished", "reason": "killed", "name": "worker",
                    "pid": PID, "created_ms": CREATED, "parent": "t1", "cwd": CHECKOUT, "argv": ["/usr/bin/true"],
                    "labels": {"hos-project": PROJECT, "hos-action": SPAWN, "hos-worktree": WORKTREE}}
        self.requests = []
        self.main = runpy.run_path(str(SCRIPTS / "hos"))["main"]
        self.enterContext(patch.dict(self.main.__globals__, authenticated_herdr_connection=self.connection,
                                     herdr_status_call=self.native, hc=self.no_hc))
        self.enterContext(patch("os.umask"))
        self.enterContext(patch("signal.signal"))
        self.controller("init", "--holder", OLD)
        old = ("--holder", OLD, "--generation", "1")
        spawn = (SPAWN, *old, "--kind", "spawn", "--target", f"worktree:{DESTINATION}:{WORKTREE}",
                 "--payload-sha256", digest(self.pin))
        self.controller("action-approve", *spawn)
        self.assertTrue(self.controller("action-reserve", *spawn)["granted"])
        self.applied_spawn = self.controller("action-resolve", SPAWN, *old, "--outcome", "applied", "--reference", REFERENCE)
        self.controller("transfer", "--from", OLD, "--to", HOLDER)

    @contextmanager
    def connection(self, _timeout):
        yield object(), 1

    def no_hc(self, *_args, **_kwargs):
        self.fail("Stop reconciliation must not invoke hc")

    def native(self, _connection, method, params, _deadline, **_options):
        self.requests.append((method, params))
        if method == "server.status":
            return {"core": {"id": self.source}}
        self.assertEqual((method, params), ("terminal.list", {"all": True}))
        return {"machines": self.machines, "terminals": self.rows}

    def controller(self, *args):
        result = subprocess.run([sys.executable, "-B", SCRIPTS / "hos-supervisor", "--project", PROJECT, *args],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def approve(self, *, reserve=True, payload=None):
        if payload is None:
            payload = {"version": 2, "spawn_action_id": SPAWN, "reference": REFERENCE,
                       "spawn_pin_sha256": digest(self.pin), "worker_pid": PID, "worker_created_ms": CREATED}
        approval = (STOP, "--holder", HOLDER, "--generation", "2", "--kind", "cancel", "--target", f"terminal:{REFERENCE}",
                    "--payload-sha256", digest(payload))
        approved = self.controller("action-approve", *approval)
        if not reserve:
            return approved
        reserved = self.controller("action-reserve", *approval)
        self.assertTrue(reserved["granted"])
        return reserved["action"]

    def invoke(self, *, command="reconcile-remote-stop", expect=0, holder=HOLDER, generation="2", pid=PID, created=CREATED,
               replacement=None):
        args = ["hos", command, PROJECT, STOP, "--spawn-action-id", SPAWN, "--holder", holder,
                "--generation", generation, "--spawn-pin", str(self.pin_path), "--worker-pid", str(pid),
                "--worker-created-ms", str(created)]
        if replacement is not None:
            args.extend(("--replacement-source-core", replacement))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", args), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(self.main(), expect, stderr.getvalue())
        if expect:
            self.assertEqual(stdout.getvalue(), "")
            return stderr.getvalue()
        return json.loads(stdout.getvalue())

    def test_prepared_approval_binds_the_exact_process_and_spawn_pin_without_writes(self):
        journal = self.controller("journal")
        expected = digest({"version": 2, "spawn_action_id": SPAWN, "reference": REFERENCE,
                           "spawn_pin_sha256": digest(self.pin), "worker_pid": PID, "worker_created_ms": CREATED})
        self.assertEqual(self.invoke(command="remote-stop-approval"),
                         {"version": 2, "project": PROJECT, "id": STOP, "holder": HOLDER, "generation": 2,
                          "kind": "cancel", "target": f"terminal:{REFERENCE}", "payload_sha256": expected})
        self.assertNotEqual(self.invoke(command="remote-stop-approval", pid=PID + 10)["payload_sha256"], expected)
        self.assertNotEqual(self.invoke(command="remote-stop-approval", created=CREATED + 10)["payload_sha256"], expected)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.controller("journal"), journal)

    def test_exact_tombstone_reconciles_once_under_successor(self):
        self.approve()
        self.controller("action-resolve", STOP, "--holder", HOLDER, "--generation", "2", "--outcome", "unknown")
        self.machines, self.rows = [self.machine], [self.row, {**self.row, "address": "t2"}]
        receipt = self.invoke()
        self.assertEqual((receipt["state"], receipt["reference"], receipt["holder"], receipt["generation"]),
                         ("applied", REFERENCE, HOLDER, 2))
        self.assertEqual(self.invoke(), receipt)
        self.assertEqual(self.requests, [("server.status", {}), ("terminal.list", {"all": True})] * 2)
        self.assertEqual(self.controller("action-status", SPAWN), self.applied_spawn)
        settled = [entry for entry in self.controller("journal") if entry["event"] == "action_applied"
                   and json.loads(entry["detail"])["id"] == STOP]
        self.assertEqual(len(settled), 1)
        self.source = "e" * 32
        self.assertIn("original Herdr source core", self.invoke(expect=1))
        self.assertEqual(self.controller("action-status", STOP), receipt)
        self.source = SOURCE

        def native_with_transfer(connection, method, params, deadline, **options):
            if method == "terminal.list":
                self.controller("transfer", "--from", HOLDER, "--to", "codex:private-next")
            return self.native(connection, method, params, deadline, **options)

        with patch.dict(self.main.__globals__, herdr_status_call=native_with_transfer):
            self.assertIn("fenced", self.invoke(expect=1))
        self.assertEqual(self.controller("action-status", STOP), receipt)

    def test_live_foreign_ambiguous_or_replaced_records_leave_action_pending(self):
        pending = self.approve()
        cases = {
            "live": ("stopped native worker record", [{"state": "live"}]),
            "natural exit": ("stopped native worker record", [{"reason": "exited", "exit_code": 0}]),
            "reused PID": ("stopped native worker record", [{"pid": PID + 1}]),
            "same PID different birth": ("stopped native worker record", [{"created_ms": CREATED + 1}]),
            "wrong exact address": ("stopped native worker record", [{"address": "peer/t3"}]),
            "other parent": ("matching native terminal", [{"parent": "t3"}]),
            "different checkout": ("matching native terminal", [{"cwd": "/different"}]),
            "changed command": ("matching native terminal", [{"argv": ["/usr/bin/false"]}]),
            "duplicate qualified address": ("ambiguous", [{}, {"state": "live", "labels": {}}]),
        }
        self.machines = [self.machine]
        for label, (error, rows) in cases.items():
            with self.subTest(label=label):
                self.rows = [{**self.row, **row} for row in rows]
                self.assertIn(error, self.invoke(expect=1))
        self.rows = [self.row]
        for machine in ({**self.machine, "target": "other"}, {**self.machine, "state": "unreachable"},
                        {**self.machine, "id": "d" * 32}):
            self.machines = [machine]
            self.assertIn("route is unavailable or changed", self.invoke(expect=1))
        self.machines = [self.machine]
        self.assertIn("approved worker, holder and process identity", self.invoke(expect=1, pid=PID + 10))
        self.assertIn("approved worker, holder and process identity", self.invoke(expect=1, created=CREATED + 10))
        self.requests.clear()
        self.source = "e" * 32
        self.assertIn("original Herdr source core", self.invoke(expect=1))
        self.assertEqual(self.requests, [("server.status", {})])
        self.assertEqual(self.controller("action-status", STOP), pending)
        self.assertTrue(all(method in {"server.status", "terminal.list"} for method, _ in self.requests))

    def test_stale_holder_or_unspent_stop_refused_before_any_native_request(self):
        approved = self.approve(reserve=False)
        self.assertIn("fenced", self.invoke(expect=1, holder=OLD, generation="1"))
        self.assertIn("pending reserved or uncertain", self.invoke(expect=1))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.controller("action-status", STOP), approved)

    def test_replacement_source_requires_exact_old_parent_and_original_process(self):
        pending = self.approve()
        replacement = "e" * 32
        self.source = replacement
        self.machines, self.rows = [self.machine], [self.row]
        for value in ("alias", SOURCE, DESTINATION):
            with self.subTest(value=value):
                self.assertIn("distinct from the original source and destination", self.invoke(replacement=value, expect=1))
        self.assertEqual(self.requests, [])
        self.assertIn("original Herdr source core", self.invoke(expect=1))
        self.assertIn("explicitly selected replacement", self.invoke(replacement="d" * 32, expect=1))
        for bad_parent in ("t1", "old-host/t1", f"{replacement}/t1", f"{SOURCE}/t2"):
            self.rows = [{**self.row, "parent": bad_parent}]
            self.assertIn("matching native terminal", self.invoke(replacement=replacement, expect=1))
        self.rows = [{**self.row, "parent": f"{SOURCE}/t1", "created_ms": CREATED + 10}]
        self.assertIn("stopped native worker record", self.invoke(replacement=replacement, expect=1))
        self.rows = [{**self.row, "parent": f"{SOURCE}/t1"}]
        self.machines = [{**self.machine, "target": "changed"}]
        self.assertIn("route is unavailable or changed", self.invoke(replacement=replacement, expect=1))
        self.assertEqual(self.controller("action-status", STOP), pending)
        self.machines = [self.machine]
        receipt = self.invoke(replacement=replacement)
        self.assertEqual((receipt["state"], receipt["reference"]), ("applied", REFERENCE))
        self.assertEqual(self.invoke(replacement=replacement), receipt)
        self.assertEqual(self.controller("action-status", SPAWN), self.applied_spawn)
        settled = [entry for entry in self.controller("journal") if entry["event"] == "action_applied"
                   and json.loads(entry["detail"])["id"] == STOP]
        self.assertEqual(len(settled), 1)

    def test_changed_spawn_pin_or_cancel_payload_never_reads_native_inventory(self):
        pending = self.approve(payload={"spawn_action_id": "different", "reference": REFERENCE})
        self.assertIn("recorded Stop does not match", self.invoke(expect=1))
        self.pin_path.write_text(json.dumps({**self.pin, "parent": "t999"}))
        self.assertIn("does not match the recorded applied spawn", self.invoke(expect=1))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.controller("action-status", STOP), pending)

    def test_unresolved_legacy_stop_refuses_replacement_identity_without_native_reads(self):
        pending = self.approve(payload={"spawn_action_id": SPAWN, "reference": REFERENCE})
        self.machines = [self.machine]
        self.rows = [{**self.row, "pid": PID + 10, "created_ms": CREATED + 10}]
        self.assertIn("legacy Stop approval lacks an exact process identity",
                      self.invoke(expect=1, pid=PID + 10, created=CREATED + 10))
        self.assertEqual(self.controller("action-status", STOP), pending)
        uncertain = self.controller("action-resolve", STOP, "--holder", HOLDER, "--generation", "2", "--outcome", "unknown")
        self.assertIn("legacy Stop approval lacks an exact process identity",
                      self.invoke(expect=1, pid=PID + 10, created=CREATED + 10))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.controller("action-status", STOP), uncertain)

    def test_process_bound_stop_refuses_when_arguments_and_tombstone_are_swapped_together(self):
        pending = self.approve()
        self.machines = [self.machine]
        self.rows = [{**self.row, "pid": PID + 10, "created_ms": CREATED + 10}]
        self.assertIn("approved worker, holder and process identity", self.invoke(expect=1, pid=PID + 10, created=CREATED + 10))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.controller("action-status", STOP), pending)
        self.rows = [self.row]
        self.assertEqual(self.invoke()["state"], "applied")

    def test_applied_legacy_receipt_replays_without_rewriting_history(self):
        self.approve(payload={"spawn_action_id": SPAWN, "reference": REFERENCE})
        receipt = self.controller("action-resolve", STOP, "--holder", HOLDER, "--generation", "2", "--outcome", "applied",
                                  "--reference", REFERENCE)
        journal = self.controller("journal")
        self.machines, self.rows = [self.machine], [self.row]
        self.assertIn("legacy Stop approval lacks an exact process identity", self.invoke(replacement="e" * 32, expect=1))
        self.assertEqual(self.invoke(), receipt)
        self.assertEqual(self.controller("action-status", STOP), receipt)
        self.assertEqual(self.controller("journal"), journal)


if __name__ == "__main__":
    unittest.main()
