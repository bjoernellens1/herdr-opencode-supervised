import argparse
import contextlib
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys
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
            self.assertNotIn(hos.MANAGED_GATEWAY_EXPERIMENT_FD, kwargs["env"])
            self.assertTrue(hos.preempt_requested("gpu"))
            self.assertTrue(hos.preempt_requested("npu"))
            with contextlib.ExitStack() as worker:
                with self.assertRaises(hos.Busy):
                    hos.worker_locks(worker, "auto", "explorer")
            return 7
        with patch.dict(os.environ, {hos.MANAGED_GATEWAY_EXPERIMENT_FD: "42"}), \
                patch.object(hos, "stop", side_effect=stop), patch.object(hos, "run_child", side_effect=run):
            self.assertEqual(hos.experiment(argparse.Namespace(command=["--","echo","hello"],allow_npu=False,exclusive=True)), 7)
        self.assertEqual(events, ["stop-gpu","stop-npu","run"])
        self.assertEqual(hos.lease_status("gpu"), "free")

    def test_managed_gateway_experiment_transfers_only_agent_slot_to_child(self):
        program = """
import os
from pathlib import Path
import runpy
import subprocess
import sys

hos = runpy.run_path(sys.argv[1])
validate = hos['require_managed_gateway_experiment_fd']
validate.__globals__['STATE'] = Path(sys.argv[2])
fd = validate(os.environ.pop(hos['MANAGED_GATEWAY_EXPERIMENT_FD']))
assert not os.get_inheritable(fd)
subprocess.run([sys.executable, '-B', '-c',
                'import os, sys; assert not os.path.exists("/proc/self/fd/" + sys.argv[1])', str(fd)],
               close_fds=False, check=True)
os.close(fd)
assert hos['lease_status']('agent-gpu') == 'held'
assert hos['lease_status']('gpu') == 'held'
"""
        args = argparse.Namespace(command=["--", sys.executable, "-B", "-c", program, hos.__file__, str(hos.STATE)],
                                  managed_gateway=True)
        with contextlib.ExitStack() as gateway, \
                patch.object(hos, "experiment_drain_secs", side_effect=AssertionError("unexpected drain")), \
                patch.object(hos, "stop", side_effect=AssertionError("unexpected service shutdown")), \
                patch.dict(os.environ, {hos.MANAGED_GATEWAY_EXPERIMENT_FD: "42"}):
            hos.acquire(gateway, ["gpu"])
            self.assertEqual(hos.experiment(args), 0)
            self.assertEqual(hos.lease_status("gpu"), "held")
        self.assertCountEqual([path.name for path in hos.STATE.iterdir()], ["agent-gpu.lock", "gpu.lock"])
        self.assertEqual(hos.lease_status("agent-gpu"), "free")

    def test_managed_gateway_experiment_refuses_mixed_modes_and_busy_slot(self):
        args = {"command": ["--", "true"], "managed_gateway": True}
        with patch.object(hos, "run_child") as run:
            for other in ("allow_npu", "exclusive"):
                with self.subTest(other=other), self.assertRaisesRegex(ValueError, "cannot be combined"):
                    hos.experiment(argparse.Namespace(**args, **{other: True}))
            with contextlib.ExitStack() as owner:
                hos.acquire(owner, ["agent-gpu"])
                with self.assertRaises(hos.Busy):
                    hos.experiment(argparse.Namespace(**args))
            run.assert_not_called()

    def test_managed_gateway_handoff_requires_exact_locked_runtime_inode(self):
        validate = hos.require_managed_gateway_experiment_fd
        error = "Expected the inherited agent-gpu lease"
        with contextlib.ExitStack() as owner:
            agent, other = hos.acquire(owner, ["agent-gpu", "gpu"])
            path = hos.STATE / "agent-gpu.lock"
            with path.open("rb") as unlocked:
                for bad_value in ("", "2", "garbage", "999999999", str(other), str(unlocked.fileno())):
                    with self.subTest(bad_value=bad_value), self.assertRaisesRegex(RuntimeError, error):
                        validate(bad_value)
            os.set_inheritable(agent, True)
            self.assertEqual(validate(str(agent)), agent)
            self.assertFalse(os.get_inheritable(agent))
            path.rename(path.with_suffix(".old"))
            path.touch()
            with self.assertRaisesRegex(RuntimeError, error):
                validate(str(agent))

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
