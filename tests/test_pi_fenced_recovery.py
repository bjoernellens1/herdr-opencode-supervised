import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
loader = importlib.machinery.SourceFileLoader("hos_fenced_pi_test", str(SCRIPTS / "hos"))
module = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(module)
loader.exec_module(hos)
pi = hos.pi_driver()
REAL_CONTROLLER = hos.managed_controller
SESSION = "01a269c6-84cd-72b8-9ab1-b3063dae8a02"
ACTION = "3" * 32
WORKER = {"pid": 42, "start": "1234", "boot_id": "00000000-0000-0000-0000-000000000001",
          "pid_namespace": [4, 25]}


class NativeArchiveTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        work, package, state = (self.root / name for name in ("work", "package", "4" * 32))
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
        self.pending = state / pi.CONTINUATION_INTENT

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

    def intents(self):
        core = "a" * 32
        retired = {"version": 1, "project": "fixture", "action_id": "crashed", "generation": 2,
                   "target": f"worktree:{core}:{hashlib.sha256(os.fsencode(self.spec.worktree)).hexdigest()}",
                   "reference": f"{core}:t2", "payload_sha256": "b" * 64, "source_action_id": "seed",
                   "session": SESSION, "job": self.spec.state_dir.name, "evidence": list(self.committed)}
        current = dict(retired, action_id="fresh", generation=3, reference=f"{core}:t3")
        self.pending.write_bytes(pi.continuation_bytes(retired))
        self.pending.chmod(0o600)
        return retired, current

    def begin(self, current, proof, custody=None):
        pi.begin_managed_continuation(self.spec, current, custody or {}, lambda _: ACTION, proof)

    def test_exact_older_proof_restores_same_inode_and_persists_the_next_intent(self):
        retired, current = self.intents()

        def proof(old):
            self.assertEqual(old, retired)
            self.assertEqual(self.session.read_bytes(), self.seed + self.retired)
            with self.assertRaisesRegex(RuntimeError, "another Pi turn"):
                with pi.assignment(self.spec):
                    self.fail("recovery released its assignment lock")

        self.begin(current, proof)
        self.assertEqual(pi.transcript_prefix(self.session), self.committed)
        self.assertEqual(self.audit.read_bytes(), self.seed + self.retired)
        self.assertEqual(self.pending.read_bytes(), pi.continuation_bytes(current))
        self.assertEqual(stat.S_IMODE(self.pending.stat().st_mode), 0o600)
        pi.end_managed_continuation(self.spec, current)
        self.assertFalse(self.pending.exists())

    def test_unavailable_proof_or_wrong_generation_preserves_the_pending_bytes(self):
        retired, current = self.intents()
        proof = Mock(side_effect=RuntimeError("controller unavailable"))
        with self.assertRaisesRegex(RuntimeError, "controller unavailable"):
            self.begin(current, proof)
        self.assertEqual(self.pending.read_bytes(), pi.continuation_bytes(retired))
        self.assertEqual(self.session.read_bytes(), self.seed + self.retired)
        self.assertFalse(self.audit.exists())
        proof.reset_mock()
        with self.assertRaisesRegex(ValueError, "older fenced custody"):
            self.begin(dict(current, generation=2), proof)
        proof.assert_not_called()
        self.assertEqual(self.session.read_bytes(), self.seed + self.retired)

    def test_equal_generation_recovery_requires_v2_death_proof_and_pins_the_next_worker_under_lock(self):
        retired, current = self.intents()
        retired.update(version=2, worker=WORKER)
        current.update(version=2, worker=dict(WORKER, pid=43, start="1235"), generation=retired["generation"])
        self.pending.write_bytes(pi.continuation_bytes(retired))
        proof = Mock(side_effect=RuntimeError("Herdr has not certified death"))
        with self.assertRaisesRegex(RuntimeError, "has not certified death"):
            self.begin(current, proof)
        self.assertEqual(self.session.read_bytes(), self.seed + self.retired)
        self.assertEqual(self.pending.read_bytes(), pi.continuation_bytes(retired))

        def exact_pin():
            self.assertEqual(pi.transcript_prefix(self.session), self.committed)
            self.assertFalse(self.pending.exists())
            with self.assertRaisesRegex(RuntimeError, "another Pi turn"):
                with pi.assignment(self.spec):
                    self.fail("worker pin released its assignment lock")

        proof.side_effect = None
        pi.begin_managed_continuation(self.spec, current, {}, lambda _: ACTION, proof, pin_current=exact_pin)
        self.assertEqual(self.pending.read_bytes(), pi.continuation_bytes(current))
        self.assertEqual(self.audit.read_bytes(), self.seed + self.retired)

    def test_failed_pin_creates_no_v2_intent(self):
        _, current = self.intents()
        current.update(version=2, worker=WORKER)
        self.pending.unlink()
        self.session.write_bytes(self.seed)
        with self.assertRaisesRegex(RuntimeError, "pin failed"):
            pi.begin_managed_continuation(self.spec, current, {}, lambda _: ACTION, Mock(),
                                          pin_current=Mock(side_effect=RuntimeError("pin failed")))
        self.assertFalse(self.pending.exists())
        self.assertEqual(pi.transcript_prefix(self.session), self.committed)

    def test_restarts_after_audit_publication_and_after_truncation(self):
        retired, current = self.intents()
        proof = Mock()
        with patch.object(pi.os, "ftruncate", side_effect=OSError("interrupted before trim")):
            with self.assertRaisesRegex(OSError, "before trim"):
                self.begin(current, proof)
        self.assertEqual(self.session.read_bytes(), self.seed + self.retired)
        original_audit = self.audit.stat().st_ino
        self.assertEqual(self.audit.read_bytes(), self.seed + self.retired)
        self.assertEqual(self.pending.read_bytes(), pi.continuation_bytes(retired))
        with patch.object(pi, "clear_continuation", side_effect=OSError("interrupted after trim")):
            with self.assertRaisesRegex(OSError, "after trim"):
                self.begin(current, proof)
        self.assertEqual(pi.transcript_prefix(self.session), self.committed)
        self.assertEqual(self.pending.read_bytes(), pi.continuation_bytes(retired))
        self.begin(current, proof)
        self.assertEqual(self.audit.stat().st_ino, original_audit)
        self.assertEqual(self.audit.read_bytes(), self.seed + self.retired)
        self.assertEqual(self.pending.read_bytes(), pi.continuation_bytes(current))
        self.assertEqual(proof.call_count, 3)

    def test_restarts_between_archive_link_and_temporary_name_removal(self):
        _, current = self.intents()
        self.audit.write_bytes(self.seed + self.retired)
        self.audit.chmod(0o600)
        alias = self.audit.with_name(f".{self.audit.name}.{'3' * 32}.tmp")
        os.link(self.audit, alias)
        self.begin(current, Mock())
        self.assertFalse(alias.exists())
        self.assertEqual(self.audit.stat().st_nlink, 1)
        self.assertEqual(pi.transcript_prefix(self.session), self.committed)

    def test_corrupt_archive_never_discards_uncommitted_or_previously_audited_data(self):
        retired, current = self.intents()
        corrupt = self.seed + self.retired.replace(b"retired", b"spoiled")
        self.audit.write_bytes(corrupt)
        self.audit.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "audit differs"):
            self.begin(current, Mock())
        self.assertEqual(self.session.read_bytes(), self.seed + self.retired)
        self.assertEqual(self.audit.read_bytes(), corrupt)
        self.audit.unlink()
        with patch.object(pi, "clear_continuation", side_effect=OSError("interrupted after trim")):
            with self.assertRaises(OSError):
                self.begin(current, Mock())
        self.audit.write_bytes(corrupt)
        with self.assertRaisesRegex(ValueError, "audit seal does not match"):
            self.begin(current, Mock())
        self.assertEqual(pi.transcript_prefix(self.session), self.committed)
        self.assertEqual(self.pending.read_bytes(), pi.continuation_bytes(retired))

    def test_crash_before_append_can_recover_without_a_retired_transcript(self):
        _, current = self.intents()
        self.session.write_bytes(self.seed)
        self.begin(current, Mock())
        self.assertEqual(pi.transcript_prefix(self.session), self.committed)
        self.assertFalse(self.audit.exists())
        self.assertEqual(self.pending.read_bytes(), pi.continuation_bytes(current))

    def test_committed_stale_intent_is_cleared_against_exact_source_without_trim(self):
        retired, current = self.intents()
        committed = pi.transcript_prefix(self.session)
        current.update(source_action_id=retired["action_id"], evidence=list(committed))
        custody = {key: retired[key] for key in ("generation", "reference")}
        proof = Mock()
        with self.assertRaisesRegex(ValueError, "does not match the committed source"):
            self.begin(current, proof, dict(custody, reference=current["reference"]))
        self.begin(current, proof, custody)
        proof.assert_not_called()
        self.assertEqual(pi.transcript_prefix(self.session), committed)
        self.assertFalse(self.audit.exists())
        self.assertEqual(self.pending.read_bytes(), pi.continuation_bytes(current))

    def test_native_driver_denies_mismatched_pin_and_dirty_prefix_before_the_model(self):
        retired, _ = self.intents()
        with patch.object(pi, "check_leases"), patch.object(pi, "check_mounts"), patch.object(pi, "shared_route"), \
                patch.object(pi, "package_cli"), patch.object(pi, "configure") as configure:
            for pin in (None, "0" * 64, pi.continuation_digest(retired)):
                with self.subTest(pin=pin), self.assertRaisesRegex(ValueError, "cannot append"):
                    pi.run(self.spec, "Scripted input", io.StringIO(), io.StringIO(), session_id=SESSION,
                           shared_registration=("fixture", "token"), managed_continuation=pin)
            configure.assert_not_called()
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

    def finish(self, intent=committed):
        hos.finish_managed_pi(self.request, self.root, self.spec, "scripted result", intent)

    def assert_restored(self):
        action = hos.managed_pi_action_id(self.request["project"], self.request["action_id"])
        self.driver.end_managed_continuation.assert_called_once_with(self.spec, self.committed, fenced_action=action)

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
        self.driver.end_managed_continuation.assert_not_called()

    def test_generic_verification_error_and_fenced_first_turn_leave_transcript_untouched(self):
        self.verify.side_effect = RuntimeError("controller unavailable")
        with self.assertRaisesRegex(RuntimeError, "controller unavailable"):
            self.finish()
        self.verify.side_effect = hos.ManagedWorkerOwnerFenced("first turn fenced")
        with self.assertRaisesRegex(hos.ManagedWorkerOwnerFenced, "first turn fenced"):
            self.finish(intent=None)
        self.controller.assert_not_called()
        self.driver.end_managed_continuation.assert_not_called()

    def test_only_exact_controller_fence_codes_get_the_specialized_error(self):
        for command, args, code, error in (("check", (), 3, hos.ManagedWorkerOwnerFenced),
                                           ("report", ("--pi-custody", "{}"), 3, hos.ManagedWorkerOwnerFenced),
                                           ("report", ("--pi-custody", "{}"), 1, RuntimeError),
                                           ("pi-custody", (), 3, RuntimeError)):
            with self.subTest(command=command, code=code), patch.object(hos.sp, "run", return_value=subprocess.CompletedProcess([], code, "", "")):
                with self.assertRaises(error) as caught:
                    REAL_CONTROLLER(self.request, command, *args)
                self.assertIs(type(caught.exception), error)


class NativeWorkerDeathTests(unittest.TestCase):
    core = "a" * 32
    target = f"worktree:{core}:" + "b" * 64
    project = "fixture"
    root = Path("/private/approved")

    def herdr(self, pid, **overrides):
        labels = {"hos-project": self.project, "hos-action": "crashed", "hos-worktree": "b" * 64}
        row = dict(address="t2", state="finished", pid=pid, cwd=str(self.root), labels=labels)
        row.update(overrides)
        return [Mock(stdout=json.dumps({"core": {"id": self.core}})), Mock(stdout=json.dumps(row))]

    def previous(self, worker):
        return {"project": self.project, "target": self.target, "reference": f"{self.core}:t2", "action_id": "crashed",
                "generation": 2, "payload_sha256": "c" * 64, "worker": worker}

    def test_exact_tombstone_does_not_override_a_live_pinned_linux_process(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
        try:
            worker = {"pid": child.pid, "start": hos.managed_pi_process(child.pid)[1],
                      **hos.managed_pi_process_context()}
            previous = self.previous(worker)
            with patch.object(hos, "hc", side_effect=self.herdr(child.pid)):
                with self.assertRaisesRegex(RuntimeError, "still live"):
                    hos.verify_managed_pi_worker_death(previous, self.root)
        finally:
            child.terminate()
            child.wait(timeout=5)
        with patch.object(hos, "hc", side_effect=self.herdr(child.pid)):
            hos.verify_managed_pi_worker_death(previous, self.root)

    def test_no_tombstone_or_changed_namespace_does_not_prove_death(self):
        with patch.object(hos, "hc", side_effect=self.herdr(WORKER["pid"], labels={})):
            with self.assertRaisesRegex(RuntimeError, "did not confirm"):
                hos.verify_managed_pi_worker_death(self.previous(WORKER), self.root)
        with patch.object(hos, "hc", side_effect=self.herdr(WORKER["pid"])), \
                patch.object(hos, "managed_pi_process_context", return_value={"boot_id": "different", "pid_namespace": [4, 25]}):
            with self.assertRaisesRegex(RuntimeError, "outside the current Linux boot or PID namespace"):
                hos.verify_managed_pi_worker_death(self.previous(WORKER), self.root)

    def test_same_generation_ledger_proof_binds_exact_native_worker(self):
        previous = self.previous(WORKER)
        current = {"project": self.project, "action_id": "fresh", "source_action_id": "seed", "generation": 2,
                   "target": self.target, "session": SESSION, "job": ACTION, "evidence": [8, 1, 2, "d" * 64],
                   "reference": f"{self.core}:t3"}
        request = {"cwd": str(self.root), "project": self.project, "holder": "fixture-owner"}
        with patch.object(hos, "verify_managed_pi_worker_death") as death, \
                patch.object(hos, "managed_controller") as controller:
            controller.return_value = dict({key: value for key, value in current.items() if key != "reference"},
                                           recoverable=True, prior_action_id="crashed", prior_generation=2,
                                           reference=previous["reference"], worker_reference=current["reference"],
                                           payload_sha256=previous["payload_sha256"], prior_worker=WORKER)
            hos.prove_abandoned_pi(request, current, previous)
            death.assert_called_once_with(previous, self.root)
            self.assertEqual(controller.call_args.args[1], "pi-continuation-recovery")
            self.assertEqual(controller.call_args.args[-2], "--prior-worker")
            self.assertEqual(json.loads(controller.call_args.args[-1]), WORKER)
            controller.return_value["prior_worker"] = dict(WORKER, pid=999)
            with self.assertRaisesRegex(RuntimeError, "requires exact proof"):
                hos.prove_abandoned_pi(request, current, previous)

    def test_gateway_refuses_retired_authority_while_accepting_legacy_ledgers(self):
        with tempfile.TemporaryDirectory() as state:
            path = Path(state) / "supervisor.db"
            authority = {"project": self.project, "holder": "fixture-owner", "generation": 2, "action_id": "crashed",
                         "core": self.core, "terminal": "t2", "database": str(path)}
            target = f"worktree:{self.core}:{hashlib.sha256(os.fsencode(self.root)).hexdigest()}"
            with sqlite3.connect(path) as db:
                path.chmod(0o600)
                info = path.stat()
                authority["inode"] = [info.st_dev, info.st_ino]
                db.execute("CREATE TABLE owner(holder, generation, project, state)")
                db.execute("CREATE TABLE supervisor_actions(project, holder, generation, id, target, reference, kind, state)")
                db.execute("INSERT INTO owner VALUES (?, ?, ?, 'active')", ("fixture-owner", 2, self.project))
                db.execute("INSERT INTO supervisor_actions VALUES (?, ?, ?, ?, ?, ?, 'spawn', 'applied')",
                           (self.project, "fixture-owner", 2, "crashed", target, f"{self.core}:t2"))
                db.commit()
                hos.verify_managed_pi_registration(authority, self.root)
                db.execute("CREATE TABLE pi_worker_retirements(project, action_id)")
                db.execute("INSERT INTO pi_worker_retirements VALUES (?, ?)", ("different-project", "crashed"))
                db.commit()
                hos.verify_managed_pi_registration(authority, self.root)
                db.execute("INSERT INTO pi_worker_retirements VALUES (?, ?)", (self.project, "crashed"))
                db.commit()
                with self.assertRaisesRegex(RuntimeError, "no longer current"):
                    hos.verify_managed_pi_registration(authority, self.root)
            db.close()
