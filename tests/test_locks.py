import contextlib
import importlib.machinery
import importlib.util
from pathlib import Path
import tempfile
import unittest

loader = importlib.machinery.SourceFileLoader("hos", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)

class Locks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.original = hos.STATE
        hos.STATE = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(setattr, hos, "STATE", self.original)

    def test_strict_experiment_blocks_both(self):
        with contextlib.ExitStack() as lease, contextlib.ExitStack() as worker:
            hos.acquire(lease, ["gpu", "npu"])
            with self.assertRaises(hos.Busy):
                hos.worker_locks(worker, "auto", "explorer")

    def test_overlap_only_light_role(self):
        with contextlib.ExitStack() as lease, contextlib.ExitStack() as worker:
            hos.acquire(lease, ["gpu"])
            with self.assertRaises(hos.Busy):
                hos.worker_locks(worker, "auto", "implementer")
            backend, _ = hos.worker_locks(worker, "auto", "light-editor")
            self.assertEqual(backend, "npu")

    def test_gpu_and_npu_workers_run_side_by_side(self):
        with contextlib.ExitStack() as first, contextlib.ExitStack() as second:
            self.assertEqual(hos.worker_locks(first, "gpu", "tester")[0], "gpu")
            self.assertEqual(hos.worker_locks(second, "npu", "triage")[0], "npu")
        with contextlib.ExitStack() as next_worker:
            self.assertEqual(hos.worker_locks(next_worker, "npu", "triage")[0], "npu")

    def test_admission_blocks_workers(self):
        with contextlib.ExitStack() as drain, contextlib.ExitStack() as worker:
            hos.acquire(drain, ["admission"])
            with self.assertRaises(hos.Busy):
                hos.worker_locks(worker, "auto", "explorer")

    def test_npu_role_restricted(self):
        with contextlib.ExitStack() as worker:
            with self.assertRaises(ValueError):
                hos.worker_locks(worker, "npu", "implementer")

    def test_worktree_has_single_writer(self):
        with contextlib.ExitStack() as first, contextlib.ExitStack() as second:
            hos.worktree_lock(first, "/tmp/wt-a")
            with self.assertRaises(hos.Busy):
                hos.worktree_lock(second, "/tmp/wt-a")
            hos.worktree_lock(second, "/tmp/wt-b")  # other worktrees are independent

    def test_start_admission_serializes_model_starts(self):
        with contextlib.ExitStack() as outer:
            gate = hos.start_admission(outer)
            with self.assertRaises(hos.Busy):
                hos.lock("model-start")  # a second starter must wait while the first loads
            gate.close()
            gate.close()  # idempotent
            hos.os.close(hos.lock("model-start"))

if __name__ == "__main__":
    unittest.main()
