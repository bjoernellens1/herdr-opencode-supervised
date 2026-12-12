import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import runpy
import stat
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_overlap", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)

class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("STATE", "CONFIG", "LOGS", "VALIDATION_DIR"):
            self.addCleanup(setattr, hos, name, getattr(hos, name))
        hos.STATE, hos.CONFIG, hos.LOGS = self.root / "locks", self.root, self.root / "logs"
        hos.VALIDATION_DIR = self.root / "validation"
        self.env = {}
        patcher = patch.object(hos, "host_env", side_effect=lambda: dict(self.env))
        patcher.start()
        self.addCleanup(patcher.stop)

    def worker_args(self, backend):
        (self.root / ".git").write_text("gitdir: fake")
        task = self.root / "task.md"
        task.write_text("t")
        return argparse.Namespace(worktree=str(self.root), task=str(task), backend=backend, role="explorer",
                                  timeout=10, opencode=None, npu_profile=None)

class WorkerRouting(Base):
    def test_gpu_and_npu_workers_hold_only_their_own_lease(self):
        with contextlib.ExitStack() as gpu, contextlib.ExitStack() as npu, contextlib.ExitStack() as third:
            backend, fds = hos.worker_locks(gpu, "gpu", "implementer")
            # its own lease plus its own accelerator's agent slot (one local agent/worker per accelerator), nothing else
            self.assertEqual((backend, len(fds)), ("gpu", 2))
            self.assertEqual((hos.lease_status("npu"), hos.lease_status("agent-npu")), ("free", "free"))
            self.assertEqual(hos.worker_locks(npu, "npu", "explorer")[0], "npu")
            for want in ("gpu", "npu"):
                with self.assertRaises(hos.Busy):
                    hos.worker_locks(third, want, "triage" if want == "npu" else "tester")

    def test_auto_prefers_npu_for_light_roles(self):
        for role in ("explorer", "triage", "documenter", "light-editor"):
            with contextlib.ExitStack() as stack:
                self.assertEqual(hos.worker_locks(stack, "auto", role)[0], "npu")
        for role in ("reviewer", "implementer", "tester"):
            with contextlib.ExitStack() as stack:
                self.assertEqual(hos.worker_locks(stack, "auto", role)[0], "gpu")
        with contextlib.ExitStack() as busy, contextlib.ExitStack() as stack:
            hos.acquire(busy, ["npu"])
            self.assertEqual(hos.worker_locks(stack, "auto", "explorer")[0], "gpu")  # falls back

    def run_worker(self, backend):
        calls = []
        def run(argv, **kw):
            Path(kw["stdout"].name).write_text("")
            return 0
        with patch.object(hos, "git", return_value=str(self.root)), patch.object(hos, "require_opencode_v2", return_value="2.5.0"), \
             patch.object(hos, "require_local_gpu_model"), patch.object(hos, "select_npu_model"), \
             patch.object(hos, "stop", side_effect=lambda b: calls.append("stop-" + b)), \
             patch.object(hos, "assert_off", side_effect=lambda b: calls.append("off-" + b)), \
             patch.object(hos, "ctl"), patch.object(hos, "ready"), patch.object(hos, "run_child", side_effect=run), \
             patch.object(hos, "mem_available_gib", return_value=100.0):
            self.assertEqual(hos.worker(self.worker_args(backend)), 0)
        return calls

    def test_worker_stops_only_its_own_server(self):
        self.assertEqual(self.run_worker("gpu"), ["stop-gpu", "stop-gpu"])
        self.assertEqual(self.run_worker("npu"), ["stop-npu", "stop-npu"])

    def test_cancel_release_uses_only_own_lease(self):
        with contextlib.ExitStack() as npu, patch.object(hos, "stop") as stop:
            hos.acquire(npu, ["npu"])  # a running NPU worker must not block releasing a GPU assignment
            self.assertIn("lease free", hos.release_after_cancel({"backend": "gpu"}))
            stop.assert_called_once_with("gpu")

class MemoryAdmission(Base):
    def test_footprints_and_floor_configurable(self):
        self.assertEqual(hos.footprint_gib("gpu", {}), 34.0)
        self.assertEqual(hos.footprint_gib("quality", {}), 44.0)
        env = {"HOS_GPU_FOOTPRINT_GIB": "40", "HOS_NPU_FOOTPRINT_GIB": "light=5 balanced=18", "HOS_MEM_FLOOR_GIB": "10"}
        self.assertEqual((hos.footprint_gib("gpu", env), hos.footprint_gib("balanced", env), hos.footprint_gib("fast", env),
                          hos.mem_floor_gib(env)), (40.0, 18.0, 21.0, 10.0))

    def test_check_boundaries(self):
        with patch.object(hos, "mem_available_gib", return_value=49.9):
            with self.assertRaisesRegex(RuntimeError, "HOS_MEM_FLOOR_GIB"):
                hos.check_memory("gpu", {})
        with patch.object(hos, "mem_available_gib", return_value=50.0):
            hos.check_memory("gpu", {})

    def test_mem_available_parses_proc(self):
        text = "MemTotal: 1 kB\nMemAvailable:   20971520 kB\n"
        with patch.object(Path, "read_text", return_value=text):
            self.assertEqual(hos.mem_available_gib(), 20.0)

    def test_worker_refused_before_model_start(self):
        with patch.object(hos, "mem_available_gib", return_value=1.0):
            args = self.worker_args("npu")
            with patch.object(hos, "git", return_value=str(self.root)), patch.object(hos, "require_opencode_v2", return_value="2"), \
                 patch.object(hos, "select_npu_model"), patch.object(hos, "stop"), patch.object(hos, "assert_off"), \
                 patch.object(hos, "ctl") as ctl, patch.object(hos, "run_child") as run:
                with self.assertRaisesRegex(RuntimeError, "Memory admission refused"):
                    hos.worker(args)
                ctl.assert_not_called(); run.assert_not_called()
        self.assertEqual(hos.lease_status("npu"), "free")

class Status(Base):
    def test_status_lines_show_workers_per_accelerator(self):
        hos.ASSIGNMENTS = self.root / "assignments"
        hos.ASSIGNMENTS.mkdir()
        now = __import__("time").time()
        for name, backend in (("g1", "gpu"), ("n1", "npu"), ("a1", "auto")):
            rec = {"name": name, "backend": backend, "state": "running", "created": now, "pid": os.getpid(),
                   "start": hos.proc_start(os.getpid())}
            (hos.ASSIGNMENTS / f"{name}.json").write_text(json.dumps(rec))
        with patch.object(hos, "ctl", return_value=subprocess.CompletedProcess([], 0, "active\n", "")), \
             patch.object(hos, "mem_available_gib", return_value=70.0):
            text = "\n".join(hos.status_lines())
        self.assertIn("gpu: server active, lease free, assignments: g1", text)
        self.assertIn("npu: server active, lease free, assignments: n1", text)
        self.assertIn("auto-routed assignments: a1", text)
        self.assertIn("MemAvailable 70.0 GiB", text)
        self.assertIn("local model active", text)

    def test_offload_hint_when_model_active(self):
        self.env["HOS_JOB_OFFLOAD_COMMANDS"] = "sw-cluster-run,ssh rtx4090"
        with patch.object(hos, "ctl", return_value=subprocess.CompletedProcess([], 0, "active\n", "")):
            line = hos.offload_hint()[0]
        self.assertIn("local model active: offload heavy or GPU jobs with: sw-cluster-run, ssh rtx4090", line)
        with patch.object(hos, "ctl", return_value=subprocess.CompletedProcess([], 0, "inactive\n", "")):
            self.assertIn("sw-cluster-run", hos.offload_hint()[0])
            self.assertNotIn("local model active", hos.offload_hint()[0])

class Evaluation(unittest.TestCase):
    TH = {"pairs": 3, "floor": 16.0, "median": 2.0, "worst": 5.0, "max_drop": 15.0}

    def overlap_report(self, slow=(1.0, 1.5, 2.0), **over):
        pairs = [{"alone": {"wall_s": 100.0, "own_s": 50.0}, "with_npu": {"wall_s": 100.0 + s, "own_s": 50.0 * (1 + s / 100)}}
                 for s in slow]
        report = {"status": "completed", "pairs": pairs, "kernel_log_available": True, "kernel_errors": [],
                  "mem": {"min_gib": 30.0}, "npu": {"alone": {"tps": 20.0, "errors": []}, "concurrent": {"tps": 18.0, "errors": []}}}
        report.update(over)
        return report

    def passed(self, checks):
        return all(c["ok"] for c in checks)

    def test_overlap_passes(self):
        self.assertTrue(self.passed(hos.evaluate_overlap(self.overlap_report(), self.TH)))

    def test_overlap_failures(self):
        for label, report in {
            "median": self.overlap_report(slow=(3.0, 3.0, 3.0)),
            "worst": self.overlap_report(slow=(0.0, 0.0, 6.0)),
            "kernel": self.overlap_report(kernel_errors=["amdgpu: ring gfx timeout"]),
            "journal unreadable": self.overlap_report(kernel_log_available=False),
            "memory floor": self.overlap_report(mem={"min_gib": 15.9}),
            "aborted": self.overlap_report(status="aborted"),
            "too few pairs": self.overlap_report(slow=(1.0,)),
            "npu errors": self.overlap_report(npu={"alone": {"errors": []}, "concurrent": {"errors": ["x"]}}),
        }.items():
            with self.subTest(label):
                self.assertFalse(self.passed(hos.evaluate_overlap(report, self.TH)))

    def test_overlap_boundary_is_inclusive(self):
        self.assertTrue(self.passed(hos.evaluate_overlap(self.overlap_report(slow=(2.0, 2.0, 5.0)), self.TH)))

    def worker_report(self, gpu=(100, 90), npu=(20, 18), **over):
        report = {"status": "completed", "kernel_log_available": True, "kernel_errors": [], "mem": {"min_gib": 40.0},
                  "cleanup": {"verified": True, "errors": []},
                  "rounds": [{"gpu_alone": gpu[0], "gpu_both": gpu[1], "npu_alone": npu[0], "npu_both": npu[1],
                              "request_overlap_s": 1.0, "errors": []} for _ in range(3)]}
        report.update(over)
        return report

    def test_worker_overlap_thresholds(self):
        self.assertTrue(self.passed(hos.evaluate_worker_overlap(self.worker_report(), self.TH)))
        self.assertFalse(self.passed(hos.evaluate_worker_overlap(self.worker_report(gpu=(100, 80)), self.TH)))
        self.assertFalse(self.passed(hos.evaluate_worker_overlap(self.worker_report(npu=(20, 16)), self.TH)))
        self.assertFalse(self.passed(hos.evaluate_worker_overlap(self.worker_report(kernel_errors=["x"]), self.TH)))
        self.assertFalse(self.passed(hos.evaluate_worker_overlap(self.worker_report(mem={"min_gib": 1.0}), self.TH)))

    def test_worker_overlap_requires_evidence_in_every_round(self):
        for key in ("gpu_alone", "gpu_both", "npu_alone", "npu_both", "request_overlap_s"):
            for value in (0, None):
                with self.subTest(key=key, value=value):
                    report = self.worker_report()
                    report["rounds"][1][key] = value
                    self.assertFalse(self.passed(hos.evaluate_worker_overlap(report, self.TH)))

    def test_worker_overlap_requires_verified_cleanup(self):
        for cleanup in ({}, {"verified": False}):
            with self.subTest(cleanup=cleanup):
                self.assertFalse(self.passed(hos.evaluate_worker_overlap(self.worker_report(cleanup=cleanup), self.TH)))

    def test_physical_overlap_requires_attributed_progress_in_every_round(self):
        report = self.worker_report(device_progress_required=True)
        self.assertFalse(self.passed(hos.evaluate_worker_overlap(report, self.TH)))
        for row in report["rounds"]:
            row["device_progress"] = {"qualified": True}
        self.assertTrue(self.passed(hos.evaluate_worker_overlap(report, self.TH)))
        report["rounds"][0]["device_progress"]["qualified"] = False
        self.assertFalse(self.passed(hos.evaluate_worker_overlap(report, self.TH)))

    def test_request_overlap_requires_a_positive_intersection(self):
        self.assertEqual(hos.longest_request_overlap([(0, 2), (4, 7)], [(2, 4), (7, 8)]), 0)
        self.assertEqual(hos.longest_request_overlap([(0, 2), (4, 7)], [(1, 5), (5, 8)]), 2)

    def test_parsers(self):
        self.assertEqual(hos.parse_workload_time("a\nElapsed: 12.5 s\nTotal time = 13.25 s\n", hos.DEFAULT_TIME_RE), 13.25)
        self.assertIsNone(hos.parse_workload_time("nothing", hos.DEFAULT_TIME_RE))
        self.assertEqual(hos.parse_workload_time("took 7s", r"took (\d+)s"), 7.0)
        log = ("amdgpu 0000:c5:00.0: amdgpu: ring gfx_0.0.0 timeout\nxdna: amdxdna: command timeout\n"
               "Out of memory: Killed process 1\nusb 1-1: new device\namdgpu: GPU reset begin\n")
        self.assertEqual(len(hos.kernel_errors(log)), 4)

class Validation(Base):
    def setUp(self):
        super().setUp()
        self.events = []
        self.clock = [0.0]
        self.slow = False
        for name, new in {
            "stop": lambda b: self.events.append("stop-" + b),
            "gateway_passthrough": lambda b: 0,
            "ctl": lambda *a, **k: self.events.append("ctl-" + "-".join(a)),
            "ready": lambda *a, **k: None,
            "select_npu_model": lambda t: None,
            "mem_available_gib": lambda: 60.0,
            "kernel_log_since": lambda stamp: (True, []),
            "chat_request": lambda *a, **k: (100, 5.0),
            "run_child": self.fake_child,
        }.items():
            patcher = patch.object(hos, name, side_effect=new)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(hos, "CLOCK", side_effect=lambda: self.clock[0])
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_child(self, argv, **kw):
        self.events.append("workload")
        if getattr(self, "boom", None):
            raise self.boom
        self.clock[0] += 100.0 * (1.01 if self.slow else 1.0)
        kw["stdout"].write("Elapsed: 10.0 s\n")
        kw["stdout"].flush()
        return 0

    def overlap_args(self, **kw):
        base = dict(pairs=3, npu_profile="balanced", out=str(self.root / "rep"), mem_floor_gib=None, gpu_cmd="true",
                    gpu_timeout=10, time_regex=hos.DEFAULT_TIME_RE, npu_seconds=0.05, max_median_slowdown=2.0,
                    max_worst_slowdown=5.0, what="overlap")
        base.update(kw)
        return argparse.Namespace(**base)

    def test_overlap_within_reference_creates_nothing_to_gate(self):
        out = io.StringIO()
        with patch("sys.stdout", out):
            self.assertEqual(hos.validate_overlap(self.overlap_args()), 0)
        self.assertNotIn("touch ", out.getvalue())
        report = json.loads((self.root / "rep").glob("overlap-*.json").__next__().read_text())
        self.assertTrue(report["within_reference"])
        self.assertEqual(len(report["pairs"]), 3)
        self.assertEqual(report["pairs"][1]["order"], ["with_npu", "alone"])  # interleaved
        self.assertEqual(self.events.count("workload"), 7)  # 1 warmup + 3 pairs x 2
        self.assertEqual(self.events[-1], "stop-npu")
        self.assertEqual(hos.lease_status("gpu"), "free")
        self.assertTrue(list((self.root / "rep").glob("*.md")))

    def test_overlap_exceeded_is_reported_not_gated(self):
        with patch.object(hos, "kernel_log_since", return_value=(True, ["amdgpu: ring timeout"])):
            out = io.StringIO()
            with patch("sys.stdout", out):
                self.assertEqual(hos.validate_overlap(self.overlap_args()), 0)
        self.assertIn("EXCEEDED", out.getvalue())
        report = json.loads(next((self.root / "rep").glob("overlap-*.json")).read_text())
        self.assertFalse(report["within_reference"])

    def test_interrupt_cleans_up_and_reports_aborted(self):
        self.boom = KeyboardInterrupt()
        with patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaises(KeyboardInterrupt):
                hos.validate_overlap(self.overlap_args())
        self.assertIn("stop-npu", self.events[2:])  # stopped after the initial stops
        self.assertEqual(hos.lease_status("gpu"), "free")
        self.assertEqual(hos.lease_status("npu"), "free")
        report = json.loads(next((self.root / "rep").glob("overlap-*.json")).read_text())
        self.assertEqual(report["status"], "aborted")
        self.assertFalse(report["within_reference"])

    def test_overlap_refuses_when_memory_too_low(self):
        with patch.object(hos, "mem_available_gib", return_value=20.0), patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaisesRegex(RuntimeError, "Memory admission"):
                hos.validate_overlap(self.overlap_args())
        self.assertNotIn("ctl-start-hos-npu.service", self.events)
        self.assertEqual(hos.lease_status("npu"), "free")

    def test_worker_overlap_pass_and_cleanup(self):
        args = argparse.Namespace(pairs=2, npu_profile="light", out=str(self.root / "w"), mem_floor_gib=None,
                                  load_seconds=0.05, max_tps_drop=15.0, what="worker-overlap")
        selection = hos.STATE / "npu.env"
        selection.parent.mkdir()
        original = b"# existing selection\r\nFLM_MODEL=qwen4:35b-a3b\r\n"
        selection.write_bytes(original)
        selection.chmod(0o640)
        pair = threading.Barrier(2)
        reservations = []
        names = ("gpu", "npu", hos.experiment_lock("gpu"), hos.experiment_lock("npu"))

        def request(backend, model, prompt):
            if prompt.startswith("[0]") and self.events[-1] == "ctl-start-hos-npu.service":
                reservations.append(tuple(hos.lease_status(name) for name in names))
                pair.wait(timeout=1)
            return 100, 5.0

        restore = hos.OverlapNpuSelection.restore

        def verify_restore(owner):
            self.assertEqual(self.events[-2:], ["stop-npu", "stop-gpu"])
            self.assertEqual(tuple(hos.lease_status(name) for name in names), ("held",) * 4)
            self.assertEqual(selection.read_bytes(), hos.npu_selection_bytes(hos.NPU_PROFILES["light"]))
            restore(owner)

        with (patch.object(hos, "require_local_gpu_model"), patch.object(hos, "chat_request", side_effect=request),
              patch.object(hos.OverlapNpuSelection, "restore", verify_restore),
              patch("sys.stdout", new_callable=io.StringIO) as out):
            self.assertEqual(hos.validate(args), 0)
        self.assertNotIn("touch ", out.getvalue())
        report = json.loads(next((self.root / "w").glob("*.json")).read_text())
        self.assertTrue(report["within_reference"])
        self.assertEqual(report["cleanup"], {"verified": True, "errors": []})
        self.assertEqual(len(report["rounds"]), 2)
        self.assertTrue(all(r["request_overlap_s"] > 0 for r in report["rounds"]))
        self.assertEqual(reservations, [("held",) * 4] * 4)
        for name in names:
            self.assertEqual(hos.lease_status(name), "free")
        self.assertEqual(selection.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(selection.stat().st_mode), 0o640)
        self.assertEqual(self.events[-2:], ["stop-npu", "stop-gpu"])
        self.assertIn("ctl-start-hos-gpu.service", self.events)

    def test_physical_overlap_refuses_busy_npu_before_service_drain(self):
        args = argparse.Namespace(pairs=1, npu_profile="light", out=str(self.root / "w"), mem_floor_gib=None,
                                  load_seconds=1, max_tps_drop=15.0, what="worker-overlap", device_progress=True)
        with (patch.object(hos, "require_idle_overlap_npu", side_effect=RuntimeError("visible NPU device holder")),
              patch.object(hos, "validation_session") as session, patch("sys.stdout", new_callable=io.StringIO)):
            with self.assertRaisesRegex(RuntimeError, "visible NPU device holder"):
                hos.validate(args)
            session.assert_not_called()
        report = json.loads(next((self.root / "w").glob("*.json")).read_text())
        self.assertEqual(report["status"], "aborted")
        self.assertFalse(report["within_reference"])

    def test_physical_overlap_checks_gpu_before_selecting_or_starting_npu(self):
        args = argparse.Namespace(pairs=1, npu_profile="light", out=str(self.root / "w"), mem_floor_gib=None,
                                  load_seconds=0.05, max_tps_drop=15.0, what="worker-overlap", device_progress=True)
        with (patch.object(hos, "require_idle_overlap_npu"), patch.object(hos, "require_local_gpu_model"),
              patch.object(hos.OverlapNpuSelection, "select") as select,
              patch.object(hos, "OverlapDeviceProgress") as collector,
              patch("sys.stdout", new_callable=io.StringIO)):
            collector.return_value.confirm_gpu_control.side_effect = RuntimeError("no advancing busy-time counters")
            with self.assertRaisesRegex(RuntimeError, "no advancing busy-time counters"):
                hos.validate(args)
            select.assert_not_called()
        self.assertIn("ctl-start-hos-gpu.service", self.events)
        self.assertNotIn("ctl-start-hos-npu.service", self.events)

    def test_physical_overlap_reports_missing_device_progress_and_exits_nonzero(self):
        args = argparse.Namespace(pairs=1, npu_profile="light", out=str(self.root / "w"), mem_floor_gib=None,
                                  load_seconds=0.05, max_tps_drop=15.0, what="worker-overlap", device_progress=True)
        concurrent = threading.Event()
        pair = threading.Barrier(2, action=concurrent.set)

        def request(_backend, _model, prompt):
            if prompt.startswith("[0]") and self.events[-1] == "ctl-start-hos-npu.service":
                pair.wait(timeout=1)
            return 100, 5.0

        def collect(_ownership, _seconds):
            hos.require_exclusive_experiment_fds("Physical overlap test")
            self.assertTrue(concurrent.wait(timeout=2))
            return []

        with (patch.object(hos, "require_idle_overlap_npu"), patch.object(hos, "require_local_gpu_model"),
              patch.object(hos, "OverlapDeviceProgress") as collector,
              patch.object(hos, "chat_request", side_effect=request), patch("sys.stdout", new_callable=io.StringIO)):
            collector.return_value.collect.side_effect = collect
            collector.return_value.confirm_gpu_control.return_value = 800
            collector.return_value.score.return_value = {"qualified": False, "reason": "no_device_delta"}
            self.assertEqual(hos.validate(args), 1)
        report = json.loads(next((self.root / "w").glob("*.json")).read_text())
        self.assertEqual(report["rounds"][0]["device_progress"],
                         {"qualified": False, "reason": "no_device_delta", "gpu_only_busy_ns": 800})
        self.assertEqual(report["cleanup"], {"verified": True, "errors": []})
        self.assertFalse((hos.STATE / "npu.env").exists())
        self.assertFalse(report["within_reference"])
        for name in ("gpu", "npu", hos.experiment_lock("gpu"), hos.experiment_lock("npu")):
            self.assertEqual(hos.lease_status(name), "free")

    def run_profiled_fixture(self, *, witness=True, cleanup_failure=False):
        args = argparse.Namespace(pairs=1, npu_profile="light", out=str(self.root / "profile"),
                                  mem_floor_gib=None, load_seconds=0.05, max_tps_drop=15.0,
                                  what="worker-overlap", device_progress=True, gpu_progress_source="rocprofiler")
        counters = runpy.run_path(str(Path(hos.__file__).with_name("hos_overlap_measure.py")))
        sampler = iter((0, 1, 2, 3))
        shared = {"gpu": SimpleNamespace(tps=20.0, request_spans=[(100.0, 101.0)], errors=[]),
                  "npu": SimpleNamespace(tps=20.0, request_spans=[(100.0, 101.0)], errors=[])}
        alone = SimpleNamespace(tps=20.0, request_spans=[(100.0, 101.0)], errors=[], is_alive=lambda: False)
        invocation_receipt = SimpleNamespace(service=("gpu-invocation",), pci_address="0000:c4:00.0")

        @contextlib.contextmanager
        def managed(operations, trace, *, start, gpu_model, cleanup):
            phase = trace.parent.name
            operations["require_exclusive_experiment_fds"]("profiler fixture")
            self.events.append(f"open-{phase}")
            start("gpu", gpu_model)
            instance = SimpleNamespace(owner=invocation_receipt, verify=lambda: invocation_receipt,
                                       dispatches=lambda *_: [(100_150_000_000, 100_155_000_000)] if witness else [])
            yield instance
            if cleanup_failure and phase == "paired":
                cleanup["errors"].append({"backend": "gpu", "error": "replacement container"})
                raise RuntimeError("replacement container")
            self.events.append(f"exact-close-{phase}")

        def initialize(collector, env, out, cleanup, *, npu_profile, floor):
            collector.env, collector.out, collector.cleanup = env, out, cleanup
            collector.npu_profile = npu_profile
            collector.capture_clock = lambda _, directory, *, cleanup: self.events.append(
                f"clock-{directory.parent.name}-{directory.name}")
            collector.clock_bounds = lambda *_: (0, 1, [-1, 1])
            collector.count_requests = counters["dispatches_in_requests"]
            collector.measure_dispatches = counters["measure_dispatch_progress"]
            collector.managed_gufo = managed

        def sample(_, ownership, *, drm=True):
            self.assertFalse(drm)
            index = next(sampler)
            stamp = [100.01, 100.10, 100.20, 100.30][index]
            return {"started": stamp, "ended": stamp + 0.01, "npu": {(8, 1): (index, 0)}}

        ownership = (("gpu-invocation",), ("npu-invocation",), ("contained-cid",), ())
        with (patch.object(hos, "require_idle_overlap_npu"), patch.object(hos, "require_local_gpu_model"),
              patch.object(hos.OverlapRocpProgress, "__init__", initialize),
              patch.object(hos.OverlapRocpProgress, "require_idle"),
              patch.object(hos.OverlapRocpProgress, "ownership", return_value=ownership),
              patch.object(hos.OverlapRocpProgress, "sample", sample),
              patch.object(hos, "drive", return_value=alone),
              patch.object(hos, "check_memory"),
              patch.object(hos, "collect_overlap_samples", side_effect=lambda _, read: [read(), read()]),
              patch.object(hos, "drive_worker_pair", side_effect=lambda *a: (shared, a[-1](args.load_seconds))),
              patch("sys.stdout", new_callable=io.StringIO)):
            if cleanup_failure:
                with self.assertRaisesRegex(RuntimeError, "replacement container"):
                    hos.validate(args)
            elif not witness:
                with self.assertRaisesRegex(RuntimeError, "GPU-only control"):
                    hos.validate(args)
            else:
                self.assertEqual(hos.validate(args), 0)
        return json.loads(next(Path(args.out).glob("*.json")).read_text())

    def test_profile_control_precedes_npu_and_reports_calibrated_progress(self):
        report = self.run_profiled_fixture()
        self.assertTrue(report["within_reference"])
        self.assertEqual(report["meta"]["gpu_progress_source"], "rocprofiler")
        evidence = report["rounds"][0]["device_progress"]
        self.assertEqual(evidence["gpu_only_dispatches_by_request"], [1])
        self.assertEqual(evidence["windows"][0]["npu_completions"], 1)
        self.assertLess(self.events.index("clock-solo-after"), self.events.index("ctl-start-hos-npu.service"))
        self.assertLess(self.events.index("exact-close-paired"), self.events.index("clock-paired-after"))
        self.assertEqual(self.events.count("stop-gpu"), 1)  # Initial drain only.

    def test_missing_profiler_solo_evidence_never_starts_npu(self):
        report = self.run_profiled_fixture(witness=False)
        self.assertEqual(report["status"], "aborted")
        self.assertNotIn("ctl-start-hos-npu.service", self.events)
        self.assertEqual(self.events.count("stop-gpu"), 1)

    def test_profiler_cleanup_refusal_is_preserved_without_name_based_gpu_stop(self):
        report = self.run_profiled_fixture(cleanup_failure=True)
        self.assertEqual(report["status"], "aborted")
        self.assertFalse(report["cleanup"]["verified"])
        self.assertEqual(self.events.count("stop-gpu"), 1)
        self.assertFalse((hos.STATE / "npu.env").exists())

    def test_worker_overlap_aborts_when_final_cleanup_fails(self):
        args = argparse.Namespace(pairs=1, npu_profile="light", out=str(self.root / "w"), mem_floor_gib=None,
                                  load_seconds=0.05, max_tps_drop=15.0, what="worker-overlap")

        def stop(backend):
            self.events.append("stop-" + backend)
            if backend == "npu" and self.events.count("stop-npu") == 3:
                raise RuntimeError("could not read NPU state")

        with patch.object(hos, "require_local_gpu_model"), patch.object(hos, "stop", side_effect=stop), \
             patch.object(hos, "longest_request_overlap", return_value=1.0), \
             patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaisesRegex(RuntimeError, "Final GPU/NPU server cleanup could not be verified"):
                hos.validate(args)
        report = json.loads(next((self.root / "w").glob("*.json")).read_text())
        self.assertEqual(report["status"], "aborted")
        self.assertEqual(len(report["rounds"]), 1)
        self.assertFalse(report["within_reference"])
        self.assertEqual([c["name"] for c in report["checks"] if not c["ok"]],
                         ["completed rounds", "managed server cleanup verified"])
        self.assertEqual(report["cleanup"], {"verified": False, "errors": [
            {"backend": "npu", "error": "RuntimeError('could not read NPU state')"},
        ]})
        self.assertIn("could not read NPU state", next((self.root / "w").glob("*.md")).read_text())
        self.assertEqual(self.events[-2:], ["stop-npu", "stop-gpu"])
        self.assertEqual((hos.STATE / "npu.env").read_bytes(),
                         hos.npu_selection_bytes(hos.NPU_PROFILES["light"]))
        self.assertEqual(hos.lease_status("gpu"), "free")
        self.assertEqual(hos.lease_status("npu"), "free")

    def test_worker_overlap_interrupt(self):
        args = argparse.Namespace(pairs=2, npu_profile="light", out=str(self.root / "w"), mem_floor_gib=None,
                                  load_seconds=0.05, max_tps_drop=15.0, what="worker-overlap")
        calls = {"n": 0}
        def request(*a, **k):
            if threading.current_thread() is threading.main_thread():  # the NPU warm-up call is the second one
                calls["n"] += 1
                if calls["n"] == 2:
                    raise KeyboardInterrupt
            return 100, 5.0
        def stop(backend):
            self.events.append("stop-" + backend)
            if backend == "npu" and self.events.count("stop-npu") == 2:
                raise RuntimeError("could not read NPU state")

        with patch.object(hos, "require_local_gpu_model"), patch.object(hos, "chat_request", side_effect=request), \
             patch.object(hos, "stop", side_effect=stop), patch("sys.stdout", new_callable=io.StringIO), \
             patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(KeyboardInterrupt):
                hos.validate(args)
        report = json.loads(next((self.root / "w").glob("*.json")).read_text())
        self.assertEqual(report["error"], "KeyboardInterrupt()")
        self.assertFalse(report["cleanup"]["verified"])
        self.assertEqual(report["cleanup"]["errors"][0]["backend"], "npu")
        self.assertEqual(self.events[-2:], ["stop-npu", "stop-gpu"])
        self.assertEqual(hos.lease_status("gpu"), "free")

    def test_worker_overlap_rolls_back_after_start_failure(self):
        args = argparse.Namespace(pairs=1, npu_profile="light", out=str(self.root / "w"), mem_floor_gib=None,
                                  load_seconds=0.05, max_tps_drop=15.0, what="worker-overlap")
        failure = RuntimeError("NPU startup failed")

        def ready(backend, model):
            if backend == "npu":
                raise failure

        with (patch.object(hos, "require_local_gpu_model"), patch.object(hos, "ready", side_effect=ready),
              patch("sys.stdout", new_callable=io.StringIO)):
            with self.assertRaises(RuntimeError) as raised:
                hos.validate(args)
        self.assertIs(raised.exception, failure)
        self.assertEqual(self.events[-2:], ["stop-npu", "stop-gpu"])
        self.assertFalse((hos.STATE / "npu.env").exists())
        report = json.loads(next((self.root / "w").glob("*.json")).read_text())
        self.assertEqual(report["cleanup"], {"verified": True, "errors": []})

    def test_worker_overlap_rolls_back_when_selector_publication_is_interrupted(self):
        args = argparse.Namespace(pairs=1, npu_profile="light", out=str(self.root / "w"), mem_floor_gib=None,
                                  load_seconds=0.05, max_tps_drop=15.0, what="worker-overlap")
        selection = hos.STATE / "npu.env"
        selection.parent.mkdir()
        original = b"FLM_MODEL=qwen4:35b-a3b\n"
        selection.write_bytes(original)
        failure = KeyboardInterrupt()
        replace = os.replace

        def publish(source, target):
            replace(source, target)
            if target == selection and target.read_bytes() != original:
                raise failure

        with (patch.object(hos, "require_local_gpu_model"), patch.object(hos.os, "replace", side_effect=publish),
              patch("sys.stdout", new_callable=io.StringIO)):
            with self.assertRaises(KeyboardInterrupt) as raised:
                hos.validate(args)
        self.assertIs(raised.exception, failure)
        self.assertEqual(selection.read_bytes(), original)
        self.assertNotIn("ctl-start-hos-npu.service", self.events)
        self.assertEqual(list(hos.STATE.glob(".npu-overlap-*")), [])

    def test_worker_overlap_preserves_external_selector_and_primary_error(self):
        args = argparse.Namespace(pairs=1, npu_profile="light", out=str(self.root / "w"), mem_floor_gib=None,
                                  load_seconds=0.05, max_tps_drop=15.0, what="worker-overlap")
        selection = hos.STATE / "npu.env"
        failure = KeyboardInterrupt()
        external = []

        def ready(backend, model):
            if backend == "npu":
                # Even an identical replacement belongs to its writer, not to this validation.
                replacement = hos.STATE / "external"
                replacement.write_bytes(selection.read_bytes())
                replacement.chmod(0o600)
                replacement.replace(selection)
                external.append(selection.stat().st_ino)
                raise failure

        with (patch.object(hos, "require_local_gpu_model"), patch.object(hos, "ready", side_effect=ready),
              patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO)):
            with self.assertRaises(KeyboardInterrupt) as raised:
                hos.validate(args)
        self.assertIs(raised.exception, failure)
        self.assertEqual(selection.stat().st_ino, external[0])
        report = json.loads(next((self.root / "w").glob("*.json")).read_text())
        self.assertFalse(report["cleanup"]["verified"])
        self.assertIn("changed outside", report["cleanup"]["errors"][0]["error"])


class PhysicalOwnership(Base):
    def test_gpu_control_requires_an_advancing_matched_counter(self):
        progress = object.__new__(hos.OverlapDeviceProgress)
        key = ("0000:c4:00.0", 12, "gfx")
        before = ("owner", {key: 100})
        with patch.object(progress, "gpu_control_snapshot", return_value=("owner", {key: 101})):
            self.assertEqual(progress.confirm_gpu_control(before), 1)
        with patch.object(progress, "gpu_control_snapshot", return_value=("owner", {})):
            with self.assertRaisesRegex(RuntimeError, "did not expose advancing"):
                progress.confirm_gpu_control(before)
        with patch.object(progress, "gpu_control_snapshot", return_value=("replacement", {key: 101})):
            with self.assertRaisesRegex(RuntimeError, "ownership changed"):
                progress.confirm_gpu_control(before)

    def test_podman_accepts_exact_scope_and_nested_managed_payload(self):
        container = "a" * 64
        service = "/app.slice/hos-gpu.service"
        observed = subprocess.CompletedProcess([], 0, stdout=f"{container} 11 true\n")
        with (patch.object(hos.sp, "run", return_value=observed), patch.object(hos, "proc_start", return_value="71"),
              patch.object(hos, "overlap_process_group") as group):
            for path in (f"/app.slice/libpod-{container}.scope/container", f"{service}/libpod-payload-{container}"):
                group.return_value = path
                self.assertEqual(hos.overlap_gpu_container(service), (container, 11, "71", path))
            group.return_value = f"/app.slice/other.service/libpod-payload-{container}"
            with self.assertRaisesRegex(RuntimeError, "does not belong"):
                hos.overlap_gpu_container(service)

    def test_scope_read_rejects_reused_or_outside_pid(self):
        group = "/worker.slice/hos-npu.service"
        cgroup = self.root / group.lstrip("/")
        cgroup.mkdir(parents=True)
        (cgroup / "cgroup.procs").write_text("20\n21\n")
        with (patch.object(hos, "proc_start", side_effect={20: "71", 21: "72"}.get),
              patch.object(hos, "overlap_process_group", return_value=group) as membership):
            self.assertEqual(hos.overlap_scope_pids(group, 20, "71", cgroup_root=self.root), {20: "71", 21: "72"})
            with self.assertRaisesRegex(RuntimeError, "membership changed"):
                hos.overlap_scope_pids(group, 20, "old", cgroup_root=self.root)
            membership.side_effect = (group, "/worker.slice/other.service")
            with self.assertRaisesRegex(RuntimeError, "membership changed"):
                hos.overlap_scope_pids(group, 20, "71", cgroup_root=self.root)

    def test_sample_requires_real_private_leases_and_rejects_foreign_context(self):
        progress = object.__new__(hos.OverlapDeviceProgress)
        ownership = (("gpu-epoch", 10, "1", "/gpu.service"), ("npu-epoch", 20, "2", "/npu.service"),
                     ("container", 11, "3", "/gufo.scope"), ({11: "3"}, {20: "2"}))
        npu_reads = iter(({(20, 1): (8, None)}, {(99, 2): (10, None)}))
        progress.read_npu = lambda _device: next(npu_reads)
        progress.read_gpu = lambda _pids: {("0000:c4:00.0", 12, "gfx"): 800}
        with self.assertRaisesRegex(RuntimeError, "Physical overlap requires inherited"):
            progress.sample(ownership)
        groups = {"/npu.service": {20: "2"}, "/gufo.scope": {11: "3"}}
        leases = ("gpu", "npu", hos.experiment_lock("gpu"), hos.experiment_lock("npu"))
        with (contextlib.ExitStack() as stack,
              patch.object(hos, "overlap_scope_pids", side_effect=lambda group, *_: groups[group])):
            hos.acquire(stack, leases)
            self.assertEqual(progress.sample(ownership)["npu"], {(20, 1): (8, None)})
            with self.assertRaisesRegex(RuntimeError, "Foreign NPU"):
                progress.sample(ownership)

if __name__ == "__main__":
    unittest.main()
