"""Shared-accelerator override (HOS_SHARE / --share): a worker can run alongside the accelerator's
current lease holder (e.g. hos chat) without taking the agent slot or the lease, reusing the running
model server instead of stopping/starting it. The lease holder keeps owning the server."""
import argparse
import contextlib
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_share", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)

class ShareBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("STATE", "CONFIG", "LOGS", "ASSIGNMENTS"):
            self.addCleanup(setattr, hos, name, getattr(hos, name))
        hos.STATE, hos.CONFIG, hos.LOGS = self.root / "locks", self.root, self.root / "logs"
        hos.ASSIGNMENTS = self.root / "assignments"
        patcher = patch.object(hos, "host_env", side_effect=lambda: {})
        patcher.start()
        self.addCleanup(patcher.stop)

    def worktree(self):
        (self.root / ".git").write_text("gitdir: fake")
        task = self.root / "task.md"
        task.write_text("bounded task")
        return task

class ShareMode(ShareBase):
    def test_shared_worker_runs_while_accelerator_is_fully_held(self):
        with contextlib.ExitStack() as owner:
            hos.acquire(owner, ["gpu", "agent-gpu"])  # e.g. hos chat holds lease + slot
            self.assertEqual(hos.lease_status("gpu"), "held")
            with patch.dict(os.environ, {"HOS_SHARE": "gpu"}):
                backend, fds = hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")
            self.assertEqual((backend, fds), ("gpu", []))  # no slot, no lease: runs alongside the owner
            with self.assertRaises(hos.Busy):  # without the opt-in it is still exclusive
                hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")
            self.assertEqual(hos.lease_status("gpu"), "held")  # the shared worker disturbed nothing

    def test_share_is_scoped_to_its_backend(self):
        with contextlib.ExitStack() as owner:
            hos.acquire(owner, ["gpu", "agent-gpu"])
            with patch.dict(os.environ, {"HOS_SHARE": "npu"}):
                with self.assertRaises(hos.Busy):  # sharing npu does not unlock gpu
                    hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")
            with patch.dict(os.environ, {"HOS_SHARE": "all"}):
                self.assertEqual(hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")[1], [])

    def test_auto_preferred_backend_is_shared_first(self):
        with contextlib.ExitStack() as owner:
            hos.acquire(owner, ["npu", "agent-npu"])
            with patch.dict(os.environ, {"HOS_SHARE": "all"}):
                backend, fds = hos.worker_locks(contextlib.ExitStack(), "auto", "triage")  # triage is NPU-eligible
            self.assertEqual((backend, fds), ("npu", []))  # auto resolves to npu and shares it

    def test_invalid_share_value(self):
        with patch.dict(os.environ, {"HOS_SHARE": "maybe"}):
            with self.assertRaises(ValueError):
                hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")

class SharedWorker(ShareBase):
    def _args(self, task):
        return argparse.Namespace(worktree=str(self.root), task=str(task), backend="gpu", role="implementer",
                                  timeout=10, opencode=None, npu_profile=None)

    def test_shared_worker_reuses_server_and_never_stops_it(self):
        task = self.worktree()
        events = []
        ctl_calls = []
        ctl_active = types.SimpleNamespace(stdout="active\n")
        def run(argv, **kw):
            events.append("run")
            self.assertFalse(kw["fds"])  # the shared worker holds no lease fds
            Path(kw["stdout"].name).write_text("")
            return 0
        def fake_ctl(*args, **kw):
            ctl_calls.append(args[0])
            return ctl_active
        with contextlib.ExitStack() as owner, \
             patch.object(hos, "git", return_value=str(self.root)), \
             patch.object(hos, "require_opencode_v2", return_value="2.5.0"), \
             patch.object(hos, "require_local_gpu_model"), \
             patch.object(hos, "stop", side_effect=lambda b: events.append("stop")), \
             patch.object(hos, "assert_off"), \
             patch.object(hos, "ctl", side_effect=fake_ctl), \
             patch.object(hos, "port_open", return_value=True), \
             patch.object(hos, "ready", side_effect=lambda *a: events.append("ready")), \
             patch.object(hos, "check_memory", side_effect=lambda *a: events.append("check_memory")), \
             patch.object(hos, "run_child", side_effect=run), \
             patch.dict(os.environ, {"HOS_SHARE": "gpu"}):
            hos.acquire(owner, ["gpu", "agent-gpu"])  # the owner (chat) keeps lease + slot for the whole turn
            self.assertEqual(hos.worker(self._args(task)), 0)
            self.assertEqual(hos.lease_status("gpu"), "held")  # ownership never moved to the worker
        self.assertEqual(events, ["ready", "run"])  # no stop, no check_memory, no second ready
        self.assertNotIn("start", ctl_calls)  # the shared worker never starts the server

    def test_shared_worker_fails_when_server_not_running(self):
        task = self.worktree()
        ctl_inactive = types.SimpleNamespace(stdout="inactive\n")
        with patch.object(hos, "git", return_value=str(self.root)), \
             patch.object(hos, "require_opencode_v2", return_value="2.5.0"), \
             patch.object(hos, "ctl", return_value=ctl_inactive), \
             patch.object(hos, "port_open", return_value=False), \
             patch.object(hos, "run_child") as run, \
             patch.dict(os.environ, {"HOS_SHARE": "gpu"}):
            with self.assertRaisesRegex(RuntimeError, "HOS_SHARE"):
                hos.worker(self._args(task))
            run.assert_not_called()

class AssignShare(ShareBase):
    def test_assign_share_flag_is_recorded_and_lease_hold_exports_it(self):
        task = self.worktree()
        launched = []
        with patch.object(hos, "git", return_value=str(self.root)), \
             patch.object(hos, "launch", side_effect=launched.append):
            hos.assign(argparse.Namespace(role="implementer", worktree=str(self.root), task=str(task),
                                          name="share-test", backend="gpu", timeout=10, opencode=None,
                                          npu_profile=None, effort=None, share=True))
        self.assertTrue(launched[0]["share"])
        self.assertTrue(hos.load_record("share-test")["share"])
        seen = {}
        def fake_worker(ns, track):
            seen["share_env"] = os.environ.get("HOS_SHARE")
            Path(hos.load_record("share-test")["log"]).write_text("")
            return 0
        old = os.environ.get("HOS_SHARE")
        self.addCleanup(lambda: os.environ.__setitem__("HOS_SHARE", old) if old is not None else os.environ.pop("HOS_SHARE", None))
        os.environ.pop("HOS_SHARE", None)
        with patch.object(hos, "worker", side_effect=fake_worker):
            self.assertEqual(hos.lease_hold(argparse.Namespace(name="share-test")), 0)
        self.assertEqual(seen["share_env"], "1")  # every turn of a shared assignment runs shared (steer included)

if __name__ == "__main__":
    unittest.main()