"""Provider-free checks for the installed Gufo fault boundary."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import signal
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch


BENCH = Path(__file__).resolve().parents[1] / "docs/bench"


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, BENCH / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RESTART = load("gufo_worker_restart", "gufo-managed-worker-restart.py")
SHARING = load("gufo_sharing_for_restart", "gufo-managed-q4-sharing.py")


class NativePiReply(unittest.TestCase):
    SESSION = "019bcac0-c0a0-7bee-8101-abcd12345678"
    FOREIGN = "019bcac0-c0a0-7bee-8101-abcd12345679"

    def event(self, kind, *, session=None, **fields):
        return json.dumps({"type": kind, "sessionID": session or self.SESSION, **fields}).encode() + b"\n"

    def test_extracts_the_turn_from_driver_events_and_merged_plain_diagnostics(self):
        log = (b"[pi] runtime diagnostic\n" + self.event("pi_session") + b"provider stderr notice\n"
               + self.event("text", part={"text": "HOS-"}) + b"\n"
               + self.event("text", part={"text": "RESTART-KEY"}) + b"worker cleanup notice\n")
        self.assertEqual(RESTART.native_pi_reply(log, self.SESSION), "HOS-RESTART-KEY")
        interrupted = self.event("pi_session") + b"Pi worker refused: fixture connection closed\n"
        self.assertEqual(RESTART.native_pi_reply(interrupted, self.SESSION), "")

    def test_rejects_missing_duplicate_foreign_or_malformed_native_evidence(self):
        marker = self.event("pi_session")
        text = self.event("text", part={"text": "HOS-RESTART-KEY"})
        for log in (
                b"HOS-RESTART-KEY\n", text, text + marker, marker + marker + text,
                self.event("pi_session", session=self.FOREIGN) + text,
                marker + self.event("text", session=self.FOREIGN, part={"text": "HOS-RESTART-KEY"}),
                marker + self.event("text", part={"text": ["invalid"]}),
                marker + b'{"type":"text"\n' + text,
                marker + text.replace(b'"type": "text"', b'"type": "text", "type": "text"')):
            with self.subTest(log=log), self.assertRaises(RuntimeError):
                RESTART.native_pi_reply(log, self.SESSION)


class OpenCodeManagedFaultCLI(unittest.TestCase):
    def test_selects_only_the_open_code_fault_mode(self):
        hc, executable = Path("/native/hc"), Path("/native/opencode")
        argv = ["probe", "--approved-managed-window", "--process-loss-opencode",
                "--hc", str(hc), "--opencode", str(executable)]
        with (patch.object(SHARING, "live_probe", return_value={"passed": True}) as live,
              patch.object(SHARING.os, "pidfd_open", create=True),
              patch.object(SHARING.signal, "pidfd_send_signal", create=True),
              patch.object(SHARING.sys, "argv", argv), patch.object(SHARING.signal, "signal"), redirect_stdout(io.StringIO())):
            self.assertEqual(SHARING.main(), 0)
        live.assert_called_once_with(None, False, False, process_loss=None, shared_pi=None,
                                     operator_default=False, opencode_loss=(hc, executable))

    def test_refuses_unapproved_or_mixed_fault_runs_before_admission(self):
        opencode = ["--process-loss-opencode", "--opencode", "/native/opencode"]
        flags = (
            ([*opencode, "--hc", "/native/hc"], "requires an approved managed window"),
            (["--approved-managed-window", *opencode], "absolute"),
            (["--approved-managed-window", *opencode, "--hc", "relative-hc"], "absolute"),
            (["--approved-managed-window", *opencode, "--hc", "/native/hc", "--process-loss"], "not allowed"),
            (["--approved-managed-window", *opencode, "--hc", "/native/hc", "--verify-overflow"], "--process-loss-opencode"),
        )
        for args, reason in flags:
            with (self.subTest(args=args), patch.object(SHARING, "live_probe") as live,
                  patch.object(SHARING.sys, "argv", ["probe", *args]), redirect_stderr(io.StringIO()) as errors,
                  self.assertRaises(SystemExit) as failure):
                SHARING.main()
            self.assertEqual(failure.exception.code, 2)
            self.assertIn(reason, errors.getvalue())
            live.assert_not_called()


class HealthySharedPi(unittest.TestCase):
    def test_requires_an_approved_window_and_rejects_mixed_fault_mode(self):
        common = ["--hc", "/native/hc", "--pi-prefix", "/native/pi"]
        for flags, reason in ((["--shared-pi"], "requires an approved managed window"),
                              (["--approved-managed-window", "--shared-pi", "--process-loss"], "not allowed"),
                              (["--approved-managed-window", "--process-loss", "--operator-default"],
                               "requires --shared-pi")):
            with (self.subTest(flags=flags), patch.object(SHARING, "live_probe") as live,
                  patch.object(SHARING.sys, "argv", ["probe", *flags, *common]), redirect_stderr(io.StringIO()) as errors,
                  self.assertRaises(SystemExit) as failure):
                SHARING.main()
            self.assertEqual(failure.exception.code, 2)
            self.assertIn(reason, errors.getvalue())
            live.assert_not_called()

    def test_healthy_cli_selects_only_the_nonfault_arm(self):
        hc, package = Path("/native/hc"), Path("/native/pi")
        argv = ["probe", "--approved-managed-window", "--shared-pi", "--hc", str(hc), "--pi-prefix", str(package)]
        for default in (False, True):
            flags = ["--operator-default"] if default else []
            with (self.subTest(default=default), patch.object(SHARING, "live_probe", return_value={"passed": True}) as live,
                  patch.object(SHARING.sys, "argv", [*argv, *flags]), patch.object(SHARING.signal, "signal"),
                  redirect_stdout(io.StringIO())):
                self.assertEqual(SHARING.main(), 0)
            live.assert_called_once_with(None, False, False, process_loss=None, shared_pi=(hc, package),
                                         operator_default=default)

    def test_healthy_turns_keep_original_owner_and_never_request_process_loss(self):
        for changed in (False, True):
            with self.subTest(changed_owner=changed), tempfile.TemporaryDirectory() as temporary:
                self.exercise(Path(temporary), changed=changed)
        with tempfile.TemporaryDirectory() as temporary:
            self.exercise(Path(temporary), operator_default=True)

    def test_healthy_turn_rejects_nonclean_or_malformed_native_exits(self):
        cases = ((0, {"reason": "killed", "exit_code": 0}), (1, {"reason": "exited", "exit_code": 1}),
                 (0, {"reason": "exited", "exit_code": False}), (1, {"reason": "exited", "exit_code": "0"}),
                 (1, {"exit_code": 0}))
        for turn, exit_fields in cases:
            with self.subTest(turn=turn, exit_fields=exit_fields), tempfile.TemporaryDirectory() as temporary:
                self.exercise(Path(temporary), bad_exit=(turn, exit_fields))

    def test_healthy_recall_requires_completed_marker_on_same_appended_inode(self):
        for append in ("unchanged", "replaced", "user-marker-only", "not-completed", "wrong-marker"):
            with self.subTest(append=append), tempfile.TemporaryDirectory() as temporary:
                self.exercise(Path(temporary), bad_append=append)

    def exercise(self, root, *, changed=False, bad_exit=None, bad_append=None, operator_default=False):
        core, invocation, job = "a" * 32, "b" * 32, "c" * 32
        owner = {"unit": [invocation], "gufo": ["d" * 64], "lease": "e" * 32}
        marker, session, name = "HOS-RESTART-FIXTURE", NativePiReply.SESSION, "restart-fixture"
        checkout = root / "checkout"
        checkout.mkdir()
        assignments = root / "home/.local/state/hos/assignments"
        sessions = assignments / ".pi" / job / "sessions"
        sessions.mkdir(parents=True)
        log, record = root / "worker.log", assignments / (name + ".json")
        transcript = sessions / f"seed_{session}.jsonl"
        transcript.touch(mode=0o600)
        header = {"type": "session", "version": 3, "id": session, "cwd": "/work"}
        transcript.write_text(json.dumps(header) + "\n")
        turns = []
        data = {}

        def fake_run(*args):
            if args[0] == "git":
                return ""
            operation = args[3]
            self.assertEqual(operation, "assign" if not turns else "steer")
            if not turns:
                if operator_default:
                    self.assertNotIn("--harness", args)
                else:
                    self.assertEqual(args[args.index("--harness") + 1], "pi")
                self.assertIn("--share", args)
                self.assertIn(marker, args[-1].read_text())
            else:
                self.assertNotIn(marker, args[-1])
            number = len(turns)
            turns.append(operation)
            data.update(harness="pi", share=True, worktree=str(checkout), pi_core=core, pi_job_id=job, session=session,
                        pi_terminal=f"t{number + 1}", pi_native_pid=9000 + number, pi_turn=f"turn-{number}",
                        pi_native_start=str(500 + number), state="running", steers=number, log=str(log))
            record.write_text(json.dumps(data))
            return ""

        def fake_native(*args):
            if args == ("server", "status"):
                return {"core": {"id": core}}
            self.assertEqual(args, ("get", data["pi_terminal"]))
            row = dict(address=data["pi_terminal"], pid=data["pi_native_pid"], name=name, cwd=str(checkout),
                       labels={"hos-pi-turn": data["pi_turn"]}, state="live" if data["state"] == "running" else "finished")
            if row["state"] == "finished":
                fields = bad_exit[1] if bad_exit and bad_exit[0] == data["steers"] else {"reason": "exited", "exit_code": 0}
                row.update(fields)
            return row

        def fake_registry():
            if data.get("state") != "running":
                return []
            info = checkout.stat()
            return [{"name": name, "backend": "gpu", "pid": data["pi_native_pid"], "start": data["pi_native_start"],
                     "pi": {"owner": owner, "worktree": str(checkout), "checkout": [info.st_dev, info.st_ino]}}]

        def fake_sample():
            active = int(data.get("state") == "running")
            if active:
                data["state"] = "done"
                record.write_text(json.dumps(data))
                with log.open("a") as output:
                    for row in ({"type": "pi_session", "sessionID": session},
                                {"type": "text", "sessionID": session, "part": {"text": marker}}):
                        print(json.dumps(row), file=output)
                mode = bad_append if data["steers"] == 1 else None
                if mode == "replaced":
                    replacement = sessions / "replacement"
                    replacement.touch(mode=0o600)
                    replacement.write_bytes(transcript.read_bytes())
                    replacement.replace(transcript)
                if mode != "unchanged":
                    message = {"role": "user" if mode == "user-marker-only" else "assistant",
                               "stopReason": "length" if mode == "not-completed" else "stop",
                               "content": [{"type": "text", "text": "unexpected" if mode == "wrong-marker" else marker}]}
                    with transcript.open("a") as output:
                        print(json.dumps({"type": "message", "message": message}), file=output)
            return {"active": active, "processing": active, "pending": 0, "memory": 80.0 - active}

        def fake_owner():
            if changed and data.get("state") == "done":
                return owner | {"lease": "f" * 32}
            return owner

        def check_posts(actual, count):
            self.assertEqual(actual, invocation)
            self.assertEqual(count, len(turns))
            return ["r8", "r9"][:count]

        @contextmanager
        def fixture(*_):
            yield root, checkout, core, fake_native, fake_run

        hos = {"pi_shared_owner": fake_owner, "shared_registry": fake_registry,
               "shared_active": lambda _: bool(fake_registry()),
               "lease_status": lambda _: "held" if fake_registry() else "free"}
        with (patch.object(RESTART, "worker_scope", fixture), patch.object(RESTART, "request_ids", side_effect=check_posts),
              patch.object(RESTART, "no_unrelated_hip_holders"), patch.object(RESTART, "pinned_process_loss") as loss):
            options = dict(hos=hos, installed=root, hc=None, package=root, profile=None, runtime=None,
                           old_invocation=invocation, nonce="FIXTURE", keep_owner=Mock(), status=Mock(), sample=fake_sample,
                           healthy=True, operator_default=operator_default)
            error = ("owner changed" if changed else "did not exit cleanly" if bad_exit else {
                "unchanged": "did not append", "replaced": "did not append", "user-marker-only": "completed assistant reply",
                "not-completed": "completed assistant reply", "wrong-marker": "exact assistant marker",
            }.get(bad_append))
            if error:
                with self.assertRaisesRegex(RuntimeError, error):
                    RESTART.exercise(**options)
                expected_turns = ["assign"] if changed or (bad_exit and bad_exit[0] == 0) else ["assign", "steer"]
                self.assertEqual(turns, expected_turns)
            else:
                receipt = RESTART.exercise(**options)
                self.assertEqual(turns, ["assign", "steer"])
                self.assertEqual(receipt["native_session"], session)
                self.assertEqual(receipt["request_ids"], ["r8", "r9"])
                self.assertEqual(receipt["operator_default_selected"], operator_default)
                self.assertTrue(receipt["native_slot_observed_on_both_turns"] and receipt["queue_drained"])
            loss.assert_not_called()


class PinnedGufoLoss(unittest.TestCase):
    def setUp(self):
        self.before = {
            "unit": ["a" * 32, 436, "300", "/hos-gpu.service"],
            "gufo": ["b" * 64, 884, "401", "/hos-gpu.service/gufo"],
            "lease": "c" * 32,
        }
        self.posts = ["r8", "r9"]
        self.hos = {}
        self.ops = Mock()
        self.ops.open.return_value = 17
        self.ops.attest.return_value = self.before
        self.ops.in_flight.return_value = True
        self.ops.requests.return_value = self.posts

    @contextmanager
    def guard(self):
        with patch.multiple(
            RESTART, os=SimpleNamespace(pidfd_open=self.ops.open, close=self.ops.close),
            signal=SimpleNamespace(pidfd_send_signal=self.ops.send, SIGKILL=signal.SIGKILL),
            request_ids=self.ops.requests, no_unrelated_hip_holders=self.ops.holders,
        ):
            yield lambda: RESTART.pinned_process_loss(
                self.before, self.ops.attest, self.ops.in_flight, self.hos, self.posts,
            )

    def assert_refused_and_closed(self):
        self.ops.send.assert_not_called()
        self.ops.close.assert_called_once_with(17)

    def test_exact_pin_rechecks_requests_and_holders_before_only_signaling_descriptor(self):
        with self.guard() as attempt:
            attempt()
        self.assertEqual(self.ops.mock_calls, [
            call.open(884), call.attest(), call.in_flight(), call.requests("a" * 32, 2),
            call.holders(self.hos, self.before["gufo"]), call.in_flight(), call.attest(),
            call.send(17, signal.SIGKILL), call.close(17),
        ])

    def test_foreign_moved_or_reused_process_cannot_be_signaled(self):
        for index, replacement in ((0, "d" * 64), (2, "402"), (3, "/another.scope")):
            with self.subTest(index=index):
                self.ops.reset_mock(side_effect=True, return_value=False)
                changed = list(self.before["gufo"])
                changed[index] = replacement
                self.ops.attest.side_effect = [self.before, {**self.before, "gufo": changed}]
                with self.guard() as attempt, self.assertRaisesRegex(RuntimeError, "changed at the cut"):
                    attempt()
                self.assert_refused_and_closed()

    def test_identity_change_at_pidfd_open_prevents_reading_other_scope(self):
        self.ops.attest.return_value = {**self.before, "lease": "d" * 32}
        with self.guard() as attempt, self.assertRaisesRegex(RuntimeError, "ownership or worker activity changed"):
            attempt()
        self.ops.requests.assert_not_called()
        self.ops.holders.assert_not_called()
        self.assert_refused_and_closed()

    def test_inactive_or_changed_worker_cannot_be_signaled(self):
        for later in (False, RuntimeError("registered worker changed")):
            with self.subTest(later=later):
                self.ops.reset_mock(side_effect=True, return_value=False)
                self.ops.in_flight.side_effect = [True, later]
                with self.guard() as attempt, self.assertRaises(RuntimeError):
                    attempt()
                self.assert_refused_and_closed()

    def test_changed_request_receipts_or_hip_holders_block_loss(self):
        self.ops.requests.return_value = ["r8", "r10"]
        with self.guard() as attempt, self.assertRaisesRegex(RuntimeError, "request identity changed"):
            attempt()
        self.ops.holders.assert_not_called()
        self.assert_refused_and_closed()
        self.ops.reset_mock(side_effect=True, return_value=False)
        self.ops.requests.return_value = self.posts
        self.ops.holders.side_effect = RuntimeError("unrelated HIP holder")
        with self.guard() as attempt, self.assertRaisesRegex(RuntimeError, "unrelated HIP holder"):
            attempt()
        self.assert_refused_and_closed()

    def test_hip_holders_must_be_only_verified_cgroup_members(self):
        members = Mock(return_value={884: "401"})
        for status, output in ((0, b"884"), (0, b"884 997"), (1, b""), (0, b"unknown")):
            with self.subTest(status=status, output=output), patch.object(
                RESTART.subprocess, "run", return_value=subprocess.CompletedProcess([], status, stdout=output)
            ) as fuser:
                if output == b"884":
                    RESTART.no_unrelated_hip_holders({"overlap_scope_pids": members}, self.before["gufo"])
                else:
                    with self.assertRaisesRegex(RuntimeError, "unrelated or unverifiable HIP holder"):
                        RESTART.no_unrelated_hip_holders({"overlap_scope_pids": members}, self.before["gufo"])
                members.assert_called_with("/hos-gpu.service/gufo", 884, "401")
                fuser.assert_called_once_with(["/usr/bin/fuser", "/dev/kfd"], capture_output=True, timeout=5)

    def test_ungated_cli_refuses_before_contacting_installed_gateway(self):
        with patch.object(SHARING, "live_probe") as live, patch.object(
            SHARING.sys, "argv",
            ["probe", "--process-loss", "--hc", "/native/hc", "--pi-prefix", "/native/pi"],
        ), redirect_stderr(io.StringIO()) as errors:
            with self.assertRaises(SystemExit) as failure:
                SHARING.main()
        self.assertEqual(failure.exception.code, 2)
        self.assertIn("requires an approved managed window", errors.getvalue())
        live.assert_not_called()
