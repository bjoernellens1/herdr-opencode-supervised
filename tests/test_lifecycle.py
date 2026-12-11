import argparse
import contextlib
import importlib.machinery
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_lifecycle", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)

class Lifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.addCleanup(setattr, hos, "STATE", hos.STATE)
        self.addCleanup(setattr, hos, "CONFIG", hos.CONFIG)
        self.addCleanup(setattr, hos, "LOGS", hos.LOGS)
        hos.STATE = self.root / "locks"
        hos.CONFIG = self.root
        hos.LOGS = self.root / "logs"
        for key, value in (("mem_available_gib", 100.0), ("gateway_passthrough", 0)):
            patcher = patch.object(hos, key, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_strict_experiment_stops_services_before_launch(self):
        events = []
        def stop(backend):
            events.append("stop-" + backend)
        def run(command, **kwargs):
            events.append("run")
            self.assertEqual(len(kwargs["fds"]), 4)  # two accelerator leases and two reservations
            self.assertTrue(hos.preempt_requested("gpu"))
            self.assertTrue(hos.preempt_requested("npu"))
            with contextlib.ExitStack() as worker:
                with self.assertRaises(hos.Busy):
                    hos.worker_locks(worker, "auto", "explorer")
            return 7
        with patch.object(hos, "stop", side_effect=stop), patch.object(hos, "run_child", side_effect=run):
            self.assertEqual(hos.experiment(argparse.Namespace(command=["--","echo","hello"],allow_npu=False,exclusive=True)), 7)
        self.assertEqual(events, ["stop-gpu","stop-npu","run"])
        self.assertEqual(hos.lease_status("gpu"), "free")

    def test_default_experiment_leaves_npu_available(self):
        events = []
        def run(command, **kwargs):
            events.append("run")
            self.assertEqual(len(kwargs["fds"]), 2)  # one accelerator lease and one reservation
            self.assertTrue(hos.preempt_requested("gpu"))
            self.assertFalse(hos.preempt_requested("npu"))
            with contextlib.ExitStack() as worker:
                self.assertEqual(hos.worker_locks(worker, "auto", "explorer")[0], "npu")
                with self.assertRaises(hos.Busy):
                    hos.worker_locks(worker, "gpu", "implementer")
            return 0
        with patch.object(hos, "stop", side_effect=lambda b: events.append("stop-" + b)), patch.object(hos, "run_child", side_effect=run):
            self.assertEqual(hos.experiment(argparse.Namespace(command=["--","true"],allow_npu=False,exclusive=False)), 0)
        self.assertEqual(events, ["stop-gpu","run"])
        self.assertEqual(hos.lease_status("gpu"), "free")

    def test_failed_release_prevents_experiment(self):
        with patch.object(hos, "stop", side_effect=RuntimeError("not released")), patch.object(hos, "run_child") as run:
            with self.assertRaises(RuntimeError):
                hos.experiment(argparse.Namespace(command=["--","true"],allow_npu=False))
            run.assert_not_called()
        self.assertEqual(hos.lease_status("gpu"), "free")

    def test_opencode_version_gate(self):
        with patch.object(hos.sp, "check_output", return_value="1.18.29"):
            with self.assertRaises(RuntimeError):
                hos.require_opencode_v2("opencode")
        with patch.object(hos.sp, "check_output", return_value="2.0.0"):
            self.assertEqual(hos.require_opencode_v2("opencode"), "2.0.0")

    def test_worker_stops_server_if_readiness_fails(self):
        (self.root / ".git").write_text("gitdir: fake")
        task = self.root / "task.md"
        task.write_text("test")
        args = argparse.Namespace(worktree=str(self.root),task=str(task),backend="gpu",role="implementer",timeout=10,opencode=None)
        with patch.object(hos,"git",return_value=str(self.root)), patch.object(hos,"require_opencode_v2",return_value="2.0.0"), patch.object(hos,"stop") as stop, patch.object(hos,"ctl"), patch.object(hos,"ready",side_effect=RuntimeError("bad model")), patch.object(hos,"run_child") as run:
            with self.assertRaises(RuntimeError):
                hos.worker(args)
            self.assertEqual([x.args[0] for x in stop.call_args_list],["gpu","gpu"])
            run.assert_not_called()
        self.assertEqual(hos.lease_status("gpu"),"free")

if __name__ == "__main__":
    unittest.main()
