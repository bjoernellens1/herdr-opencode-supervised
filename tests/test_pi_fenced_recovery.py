import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
loader = importlib.machinery.SourceFileLoader("hos_fenced_pi_test", str(SCRIPTS / "hos"))
module = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(module)
loader.exec_module(hos)
pi = hos.pi_driver()
REAL_CONTROLLER = hos.managed_controller
SESSION = "01a269c6-84cd-72b8-9ab1-b3063dae8a02"
ACTION = "3" * 32


class NativeArchiveTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        work, package, state = (self.root / name for name in ("work", "package", "state"))
        for path in (work, package, state, state / "sessions"):
            path.mkdir(mode=0o700)
        self.spec = pi.PiWorkerSpec(work, state, package, "explorer", 131072, "medium", 8192, 100, shared=True)
        pi.write_json(state / "owner.json", {"identity": pi.validate(self.spec), "session_id": SESSION})
        self.session = state / "sessions" / f"seed_{SESSION}.jsonl"
        header = {"type": "session", "version": 3, "id": SESSION, "cwd": "/work"}
        self.seed = (json.dumps(header) + '\n{"type":"message","synthetic":"committed"}\n').encode()
        self.retired = b'{"type":"message","synthetic":"retired"}\n'
        self.session.write_bytes(self.seed)
        self.session.chmod(0o600)
        self.committed = pi.transcript_prefix(self.session)
        with self.session.open("ab") as stream:
            stream.write(self.retired)
        self.audit = state / f"retired-{ACTION}.jsonl"

    def restore(self):
        pi.archive_fenced_continuation(self.spec, SESSION, self.committed, ACTION)

    def test_audit_file_and_name_are_synced_before_same_inode_truncation(self):
        events = []
        fsync, truncate = os.fsync, os.ftruncate

        def sync(descriptor):
            events.append("directory sync" if stat.S_ISDIR(os.fstat(descriptor).st_mode) else "file sync")
            fsync(descriptor)

        def trim(descriptor, length):
            events.append("truncate")
            self.assertEqual(self.audit.read_bytes(), self.seed + self.retired)
            truncate(descriptor, length)

        with patch.object(pi.os, "fsync", side_effect=sync), patch.object(pi.os, "ftruncate", side_effect=trim):
            self.restore()
        self.assertEqual(events, ["file sync", "directory sync", "truncate", "file sync"])
        self.assertEqual(pi.transcript_prefix(self.session), self.committed)
        self.assertEqual(self.session.read_bytes(), self.seed)
        self.assertEqual(stat.S_IMODE(self.audit.stat().st_mode), 0o600)
        self.assertEqual(self.audit.stat().st_nlink, 1)

    def test_existing_audit_is_not_replaced_or_session_truncated(self):
        self.audit.write_bytes(b"an earlier audit")
        with self.assertRaises(FileExistsError):
            self.restore()
        self.assertEqual(self.session.read_bytes(), self.seed + self.retired)
        self.assertEqual(self.audit.read_bytes(), b"an earlier audit")
        self.assertEqual(list(self.spec.state_dir.glob(".retired-*.tmp")), [])

    def test_changed_prefix_or_inode_cannot_be_truncated(self):
        changed = (self.seed + self.retired).replace(b'"committed"', b'"different"')
        self.session.write_bytes(changed)
        with self.assertRaisesRegex(ValueError, "prefix digest changed"):
            self.restore()
        self.assertEqual(self.session.read_bytes(), changed)
        self.assertFalse(self.audit.exists())
        substitute = self.root / "substitute"
        substitute.write_bytes(self.seed + self.retired)
        substitute.chmod(0o600)
        os.replace(substitute, self.session)
        with self.assertRaisesRegex(ValueError, "committed inode"):
            self.restore()
        self.assertEqual(self.session.read_bytes(), self.seed + self.retired)
        self.assertFalse(self.audit.exists())

    def test_directory_sync_failure_leaves_the_original_intact(self):
        fsync = os.fsync

        def sync(descriptor):
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise OSError("audit directory sync failed")
            fsync(descriptor)

        with patch.object(pi.os, "fsync", side_effect=sync), self.assertRaisesRegex(OSError, "audit directory sync failed"):
            self.restore()
        self.assertEqual(self.session.read_bytes(), self.seed + self.retired)


class PublicationFenceTests(unittest.TestCase):
    request = {"project": "fixture", "action_id": "retry", "holder": "npu-fixture", "generation": 2,
               "core": "a" * 32, "name": "worker", "pi": {"session_id": SESSION}}
    committed = (8, 1, 2, "b" * 64)

    def setUp(self):
        self.driver = self.enterContext(patch.object(hos, "pi_driver")).return_value
        self.verify = self.enterContext(patch.object(hos, "verify_managed_worker"))
        self.controller = self.enterContext(patch.object(hos, "managed_controller"))
        self.enterContext(patch.object(hos, "managed_pi_evidence", return_value=(SESSION, list(self.committed))))
        self.enterContext(patch.dict(os.environ, {"HC_TERMINAL_ID": "t2"}))
        self.root = Path("/private/fixture")
        self.spec = type("Spec", (), {"state_dir": self.root / ACTION, "worktree": self.root})()

    def finish(self, committed=committed):
        hos.finish_managed_pi(self.request, self.root, self.spec, "scripted result", committed)

    def assert_restored(self):
        action = hos.managed_pi_action_id(self.request["project"], self.request["action_id"])
        self.driver.archive_fenced_continuation.assert_called_once_with(self.spec, SESSION, self.committed, action)

    def test_precise_pre_publication_fence_restores_without_attempting_report(self):
        self.verify.side_effect = hos.ManagedWorkerOwnerFenced("before publication")
        with self.assertRaisesRegex(hos.ManagedWorkerOwnerFenced, "before publication"):
            self.finish()
        self.controller.assert_not_called()
        self.assert_restored()

    def test_first_explicit_report_fence_restores_without_retry(self):
        self.controller.side_effect = hos.ManagedWorkerOwnerFenced("first report rejected")
        with self.assertRaisesRegex(hos.ManagedWorkerOwnerFenced, "first report rejected"):
            self.finish()
        self.assertEqual([call.args[1] for call in self.controller.call_args_list], ["report"])
        self.assert_restored()

    def test_retry_fence_after_uncertain_publish_does_not_restore(self):
        self.controller.side_effect = [OSError("lost first report reply"), hos.ManagedWorkerOwnerFenced("retry rejected"),
                                       RuntimeError("no custody receipt")]
        with self.assertRaisesRegex(RuntimeError, "no custody receipt"):
            self.finish()
        self.assertEqual([call.args[1] for call in self.controller.call_args_list], ["report", "report", "pi-custody"])
        self.driver.archive_fenced_continuation.assert_not_called()

    def test_generic_verification_error_and_fenced_first_turn_leave_transcript_untouched(self):
        self.verify.side_effect = RuntimeError("controller unavailable")
        with self.assertRaisesRegex(RuntimeError, "controller unavailable"):
            self.finish()
        self.verify.side_effect = hos.ManagedWorkerOwnerFenced("first turn fenced")
        with self.assertRaisesRegex(hos.ManagedWorkerOwnerFenced, "first turn fenced"):
            self.finish(committed=None)
        self.controller.assert_not_called()
        self.driver.archive_fenced_continuation.assert_not_called()

    def test_only_exact_controller_fence_codes_get_the_specialized_error(self):
        for command, args, code, error in (("check", (), 3, hos.ManagedWorkerOwnerFenced),
                                           ("report", ("--pi-custody", "{}"), 3, hos.ManagedWorkerOwnerFenced),
                                           ("report", ("--pi-custody", "{}"), 1, RuntimeError),
                                           ("pi-custody", (), 3, RuntimeError)):
            with self.subTest(command=command, code=code), patch.object(hos.sp, "run", return_value=subprocess.CompletedProcess([], code, "", "")):
                with self.assertRaises(error) as caught:
                    REAL_CONTROLLER(self.request, command, *args)
                self.assertIs(type(caught.exception), error)
