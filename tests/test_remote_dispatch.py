"""Verify approved remote dispatch with deterministic controller and native replies."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import base64
import hashlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


HOS = Path(__file__).resolve().parents[1] / "scripts" / "hos"
PROJECT, ACTION, HOLDER = "private-project", "approved-spawn", "codex:holder"
SOURCE, DESTINATION = "a" * 32, "b" * 32
CHECKOUT = "/private/checkout"
WORKTREE = hashlib.sha256(CHECKOUT.encode()).hexdigest()
REFERENCE = f"{DESTINATION}:t2"
HOLDER_ARGS = ("--holder", HOLDER, "--generation", "1")
LABELS = {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": WORKTREE}


class RemoteDispatch(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.pin = {"source_core": SOURCE, "peer": "peer", "core": DESTINATION, "route": ["strict-ssh", True, "private"],
                    "parent": "t1", "cwd": CHECKOUT, "name": "worker", "argv": ["/usr/bin/printf", "%s", "literal text"]}
        self.pin_path = Path(private.name) / "spawn.json"
        self.pin_path.write_text(json.dumps(self.pin))
        digest = hashlib.sha256(json.dumps(self.pin, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.approval = {"project": PROJECT, "id": ACTION, "holder": HOLDER, "generation": 1, "kind": "spawn",
                         "target": f"worktree:{DESTINATION}:{WORKTREE}", "payload_sha256": digest}
        self.record = dict(self.approval, state="approved", reference=None)
        self.owner = {"managed": True, "ok": True, "holder": HOLDER, "generation": 1, "state": "active"}
        self.source = SOURCE
        self.machine = {"name": "peer", "id": DESTINATION, "state": "connected",
                        "target": "strict-ssh", "via": True, "session": "private"}
        self.parent = {"address": "t1", "state": "live", "pid": 1100, "created_ms": 1797180727620, "parent": None}
        self.worker = {"address": "peer/t2", "state": "live", "pid": 1200, "created_ms": 1797180727720,
                       "parent": "t1", "name": self.pin["name"], "cwd": CHECKOUT, "argv": self.pin["argv"], "labels": LABELS}
        self.native_reply = {"address": "peer/t2"}
        self.native_error = None
        self.checkout_error = False
        self.duplicate_worker = False
        self.route_lost = False
        self.change_after_grant = None
        self.already_reserved = False
        self.events = []
        self.run_params = []
        self.main = runpy.run_path(str(HOS))["main"]
        namespace = self.main.__globals__
        self.enterContext(patch.dict(namespace, managed_controller=self.controller,
                                     authenticated_herdr_connection=self.connection, herdr_status_call=self.native))
        self.enterContext(patch("os.umask"))
        self.enterContext(patch("signal.signal"))

    @contextmanager
    def connection(self, _timeout):
        yield object(), 1

    def controller(self, request, command, *args):
        self.assertEqual(request["project"], PROJECT)
        self.events.append((command, args))
        if command == "check":
            self.assertEqual(args, HOLDER_ARGS)
            return self.owner.copy()
        if command == "action-status":
            self.assertEqual(args, (ACTION,))
            return self.record.copy()
        if command == "action-reserve":
            self.assertEqual(args, (ACTION, *HOLDER_ARGS, "--kind", "spawn", "--target", self.approval["target"],
                                    "--payload-sha256", self.approval["payload_sha256"]))
            self.assertEqual(self.record["state"], "approved")
            self.record["state"] = "reserved"
            return {"granted": not self.already_reserved, "action": self.record.copy()}
        self.assertEqual(command, "action-resolve")
        self.assertEqual(args[:5], (ACTION, *HOLDER_ARGS))
        self.assertEqual(args[5], "--outcome")
        outcome = args[6]
        if outcome == "applied":
            self.assertIn(self.record["state"], {"reserved", "uncertain"})
            self.assertEqual(args[7:], ("--reference", REFERENCE))
            self.record.update(state="applied", reference=REFERENCE)
        else:
            self.assertEqual(self.record["state"], "reserved")
            self.assertIn(outcome, {"absent", "unknown"})
            self.assertEqual(len(args), 7)
            self.record["state"] = "uncertain" if outcome == "unknown" else outcome
        return self.record.copy()

    def native(self, connection, method, params, _deadline, **_options):
        self.events.append((method, self.record["state"]))
        if method == "server.status":
            self.assertEqual(params, {})
            return {"core": {"id": self.source}}
        if method == "terminal.list":
            self.assertEqual(params, {"all": True})
            self.last_inventory_connection = connection
            machines = [{**self.machine, "state": "unreachable"}] if self.route_lost else [self.machine]
            rows = [self.parent, {**self.parent, "address": "peer/t1"}]
            if self.record["state"] == "reserved":
                if self.change_after_grant == "route":
                    machines = [{**self.machine, "target": "changed-route"}]
                if self.change_after_grant == "parent":
                    rows = [{**self.parent, "state": "finished"}, rows[1]]
                if self.change_after_grant == "worker":
                    rows.append(self.worker)
            if self.run_params:
                rows.append(self.worker)
                if self.duplicate_worker:
                    rows.append({**self.worker, "labels": {}})
            return {"machines": machines, "terminals": rows}
        if method == "machine.exec":
            self.assertEqual(self.record["state"], "reserved")
            self.assertIs(connection, self.last_inventory_connection)
            self.assertEqual(params["on"], DESTINATION)
            self.assertEqual(base64.b64decode(params["input"]), b"sealed source")
            self.assertIn(CHECKOUT, params["argv"])
            if self.checkout_error:
                return {"code": 1, "stderr": base64.b64encode(b"Remote Python cannot import pytest.").decode()}
            return {"code": 0, "timed_out": False, "truncated": False,
                    "stdout": base64.b64encode(b"2" * 40 + b"\n").decode()}
        self.assertEqual(method, "terminal.run")
        self.assertEqual(self.record["state"], "reserved")
        self.assertIs(connection, self.last_inventory_connection)
        self.run_params.append(params)
        if self.native_error is not None:
            raise self.native_error
        return self.native_reply

    def invoke(self, *, expect=0, command="dispatch-remote-spawn", replacement_source=None, source=None):
        argv = ["hos", command, PROJECT, ACTION, *HOLDER_ARGS, "--pin-file", str(self.pin_path)]
        if replacement_source is not None:
            argv.extend(("--replacement-source-core", replacement_source))
        if source is not None:
            argv.extend(("--source-worktree", source))
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", argv), redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(self.main(), expect, stderr.getvalue())
        if expect:
            self.assertEqual(stdout.getvalue(), "")
            return stderr.getvalue()
        else:
            return json.loads(stdout.getvalue())

    def outcomes(self):
        return [args[6] for method, args in self.events if method == "action-resolve"]

    def test_exact_approval_dispatches_once_and_applied_retry_is_idempotent(self):
        result = self.invoke()
        self.assertEqual(result, dict(self.approval, state="applied", reference=REFERENCE))
        self.assertEqual(self.invoke(), result)
        self.assertEqual(self.run_params, [{"on": DESTINATION, "caller": "t1", "name": self.pin["name"], "cwd": CHECKOUT,
                                            "argv": self.pin["argv"], "labels": LABELS, "no_notify": True}])
        self.assertEqual(self.outcomes(), ["applied"])
        reserve = next(i for i, event in enumerate(self.events) if event[0] == "action-reserve")
        launch = self.events.index(("terminal.run", "reserved"))
        self.assertIn(("terminal.list", "approved"), self.events[:reserve])
        self.assertIn(("terminal.list", "reserved"), self.events[reserve + 1:launch])
        self.assertIn(("terminal.list", "reserved"), self.events[launch + 1:])
        self.assertEqual(sum(event[0] == "action-reserve" for event in self.events), 1)

    def test_pinned_source_transfer_precedes_spawn(self):
        self.pin["checkout"] = {"head": "2" * 40, "require_pytest": True}
        canonical = json.dumps(self.pin, sort_keys=True, separators=(",", ":")).encode()
        self.pin_path.write_bytes(canonical)
        self.approval["payload_sha256"] = hashlib.sha256(canonical).hexdigest()
        self.record = dict(self.approval, state="approved", reference=None)
        namespace = self.main.__globals__
        with patch.dict(namespace, pack_remote_checkout=lambda *_: b"sealed source"):
            self.checkout_error = True
            self.assertIn("cannot import pytest", self.invoke(source="/source", expect=1))
            self.assertEqual(self.outcomes(), ["absent"])
            self.assertFalse(self.run_params)
            self.record = dict(self.approval, state="approved", reference=None)
            self.checkout_error = False
            self.events.clear()
            self.invoke(source="/source")
        self.assertLess(self.events.index(("machine.exec", "reserved")),
                        self.events.index(("terminal.run", "reserved")))

    def test_transfer_preserves_exact_head_without_untracked_files_or_history(self):
        namespace = self.main.__globals__
        root = self.pin_path.parent
        repository, source, destination = (root / name for name in ("repo", "source", "remote/checkout"))
        repository.mkdir()

        def git(path, *args):
            return subprocess.check_output(["git", "-C", str(path), *args], stderr=subprocess.PIPE).decode().strip()

        git(repository, "init", "-q")
        evidence = repository / "evidence.txt"
        for value in ("history only\n", "approved snapshot\n"):
            evidence.write_text(value)
            git(repository, "add", "evidence.txt")
            git(repository, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "seed")
        head = git(repository, "rev-parse", "HEAD")
        git(repository, "worktree", "add", "--detach", str(source), head)
        untracked = source / "local-only.txt"
        untracked.write_text("private")
        with self.assertRaisesRegex(ValueError, "clean checkout"):
            namespace["pack_remote_checkout"](source, head)
        untracked.unlink()
        packed = namespace["pack_remote_checkout"](source, head)
        command = [sys.executable, "-c", namespace["REMOTE_CHECKOUT_STAGE"], str(destination), head,
                   hashlib.sha256(packed).hexdigest(), "0"]
        for _ in range(2):
            result = subprocess.run(command, input=packed, capture_output=True, timeout=15)
            self.assertEqual((result.returncode, result.stdout), (0, head.encode() + b"\n"), result.stderr)
        self.assertEqual(git(destination, "rev-parse", "HEAD"), head)
        self.assertEqual(git(destination, "rev-list", "--count", "HEAD"), "1")
        self.assertTrue((destination / ".git").is_file())
        self.assertEqual((destination / "evidence.txt").read_text(), "approved snapshot\n")
        (destination / "evidence.txt").write_text("remote change\n")
        result = subprocess.run(command, input=packed, capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((destination / "evidence.txt").read_text(), "remote change\n")

    def test_stale_mismatched_pending_and_initial_route_failure_never_dispatch(self):
        self.owner["generation"] = 2
        self.invoke(expect=1)
        self.owner["generation"] = 1
        for overrides in ({"payload_sha256": "0" * 64}, {"target": "worktree:other"}, {"state": "reserved"},
                          {"state": "uncertain"}, {"state": "applied", "reference": f"{SOURCE}:t2"}):
            with self.subTest(overrides=overrides):
                self.record = {**self.approval, "state": "approved", "reference": None, **overrides}
                self.invoke(expect=1)
        self.record = dict(self.approval, state="approved", reference=None)
        self.route_lost = True
        self.invoke(expect=1)
        self.assertEqual(self.record["state"], "approved")
        self.assertEqual(self.run_params, [])
        self.assertEqual(self.outcomes(), [])
        self.assertFalse(any(event[0] == "action-reserve" for event in self.events))

    def test_reservation_lost_to_another_caller_does_not_dispatch_or_settle(self):
        self.already_reserved = True
        self.invoke(expect=1)
        self.assertEqual(self.record["state"], "reserved")
        self.assertEqual(self.run_params, [])
        self.assertEqual(self.outcomes(), [])

    def test_lost_route_or_parent_after_grant_settles_absent_without_delivery(self):
        for failure in ("route", "parent"):
            with self.subTest(failure=failure):
                self.record = dict(self.approval, state="approved", reference=None)
                self.events.clear()
                self.change_after_grant = failure
                self.invoke(expect=1)
                self.assertEqual(self.record["state"], "absent")
                self.assertEqual(self.outcomes(), ["absent"])
                self.assertEqual(self.run_params, [])

    def test_worker_first_seen_after_grant_leaves_exact_reconcilable_reservation(self):
        self.change_after_grant = "worker"
        self.invoke(expect=1)
        self.assertEqual(self.record["state"], "reserved")
        self.assertEqual(self.outcomes(), [])
        result = self.invoke(command="reconcile-remote-spawn")
        self.assertEqual(result, dict(self.approval, state="applied", reference=REFERENCE))
        self.assertEqual(self.run_params, [])

    def test_ambiguous_submission_preserves_uncertainty_without_replaying(self):
        cases = {
            "missing reply": (None, None, False),
            "wire error after submission": (None, OSError("scripted reply loss"), False),
            "different reply address": ({"address": "peer/t9"}, None, False),
            "duplicate observed address": ({"address": "peer/t2"}, None, True),
        }
        for name, (reply, error, duplicate) in cases.items():
            with self.subTest(name=name):
                self.record = dict(self.approval, state="approved", reference=None)
                self.events.clear()
                self.run_params.clear()
                self.native_reply, self.native_error, self.duplicate_worker = reply, error, duplicate
                self.invoke(expect=1)
                self.assertEqual((self.record["state"], self.record["reference"]), ("uncertain", None))
                self.invoke(expect=1)
                self.assertEqual(self.outcomes(), ["unknown"])
                self.assertEqual(len(self.run_params), 1)

    def test_replacement_source_refuses_even_exact_looking_original_parent_on_finished_worker(self):
        self.native_reply = None
        self.invoke(expect=1)
        self.assertEqual((self.record["state"], self.record["reference"]), ("uncertain", None))
        replacement = "c" * 32
        self.source = replacement
        self.worker.update(state="finished", reason="exited", exit_code=0)

        for parent in (None, "t1", "old-source/t1", f"{replacement}/t1", f"{SOURCE}/t1"):
            with self.subTest(parent=parent):
                self.worker["parent"] = parent
                before = len(self.events)
                error = self.invoke(expect=1, command="reconcile-remote-spawn", replacement_source=replacement)
                self.assertIn("requires native launch-time parent evidence", error)
                self.assertEqual([method for method, _ in self.events[before:]], ["check", "action-status"])
                self.assertEqual((self.record["state"], self.record["reference"]), ("uncertain", None))
                self.assertEqual(self.outcomes(), ["unknown"])
                self.assertEqual(len(self.run_params), 1)

        self.invoke(expect=1, command="reconcile-remote-spawn")
        self.source = SOURCE
        self.worker["parent"] = "t1"
        result = self.invoke(command="reconcile-remote-spawn")
        self.assertEqual(result, dict(self.approval, state="applied", reference=REFERENCE))
        self.source = replacement
        before = len(self.events)
        self.assertEqual(self.invoke(command="reconcile-remote-spawn", replacement_source=replacement), result)
        self.assertEqual([method for method, _ in self.events[before:]], ["check", "action-status"])
        self.assertEqual(self.outcomes(), ["unknown", "applied"])
        self.assertEqual(len(self.run_params), 1)


if __name__ == "__main__":
    unittest.main()
