import contextlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


_MODULE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "hos_rocp_lifecycle.py"))
_MANAGED = _MODULE["managed_gufo"]
_GLOBALS = _MANAGED.__wrapped__.__globals__
_CID = "ab" * 32
_OTHER = "ef" * 32
_GPU = ("0000:c4:00.0", 128, (1, 2, 3))


class GufoLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        self.trace_dir = Path(self.dir)
        self.cid = _CID
        self.running = False
        self.exists = False
        self.wait_code = 143
        self.digest = _MODULE["_PROFILER_DIGEST"]
        self.override_failure = False
        self.events = []
        self.cleanup = {"verified": False, "errors": []}
        self.device = _GPU
        self.members = {22: "100", 23: "101"}
        self.service = ("a" * 32, 21, "98", "/user/hos-gpu.service")
        self.container = (_CID, 22, "100", f"/user/libpod-{_CID}.scope")
        self.process = SimpleNamespace(trace_pid=2)
        self.received_trace = None
        self.hos = {
            "require_exclusive_experiment_fds": lambda purpose: self.events.append(("leased", purpose)),
            "overlap_systemd_invocation": lambda backend: self.service,
            "overlap_gpu_container": lambda group: self.container,
            "overlap_scope_pids": lambda *args: self.members.copy(),
            "assert_off": self.assert_off,
            "ctl": None,
            "proc_start": lambda pid: "98",
        }
        self.enterContext(patch.dict(_GLOBALS, {"_device_receipt": lambda: self.device, "_podman": self.podman}))
        self.enterContext(patch.object(_GLOBALS["time"], "time_ns", return_value=1))
        self.enterContext(patch.object(_GLOBALS["os"], "readlink", side_effect=lambda path: f"{path}:[1]"))
        self.enterContext(patch.object(_GLOBALS["runpy"], "run_path", side_effect=self.load))

    def load(self, path):
        return {
            "hos_rocp_session.py": {"attest_rocp_process": lambda *args, **kwargs: self.process},
            "hos_rocp_activity.py": {"read_rocp_activity": self.read_trace},
            "hos_rocp_unit.py": {"profiler_unit": self.override, "ProfilerUnitCleanupError": LookupError},
        }[Path(path).name]

    def read_trace(self, trace, **kwargs):
        self.received_trace = trace, kwargs
        return [(10, 20)]

    @contextlib.contextmanager
    def override(self, root, guard, *, ctl, assert_off):
        self.assertEqual(root, self.trace_dir)
        self.assertTrue((root / ".owner").is_file())
        self.events.append(("override", "enter"))
        try:
            yield
        finally:
            self.events.append(("override", "exit"))
            if self.override_failure:
                raise RuntimeError("unit reconciliation failed")

    def assert_off(self, backend):
        self.assertEqual(backend, "gpu")
        self.assertFalse(self.running)
        self.assertFalse(self.exists)
        self.events.append(("released", "gpu"))

    def start(self, backend, model):
        self.assertEqual((backend, model), ("gpu", "test-model"))
        self.events.append(("start", backend))
        (self.trace_dir / "cid").write_text(self.cid + "\n")
        self.running = self.exists = True

    def podman(self, *args, **kwargs):
        self.events.append(args)
        action, cid = args[:-1], args[-1]
        self.assertEqual(cid, self.cid)
        if action == ("container", "inspect"):
            record = {
                "Name": "hos-gufo",
                "Id": self.cid,
                "ImageDigest": self.digest,
                "Mounts": [{"Destination": "/trace", "Type": "bind", "Source": str(self.trace_dir / "output")}],
                "Config": {"Hostname": self.cid[:12], "Labels": {"io.hos.overlap-profile": "1"}},
                "State": {"Pid": 22 if self.running else 0, "Running": self.running, "ExitCode": self.wait_code},
            }
            return subprocess.CompletedProcess(args, 0, json.dumps([record]))
        if action == ("kill", "--signal", "TERM"):
            return subprocess.CompletedProcess(args, 0)
        if action == ("wait",):
            if self.wait_code is None:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            self.running = False
            return subprocess.CompletedProcess(args, 0, str(self.wait_code))
        if action == ("stop", "-t", "3"):
            self.running = False
            return subprocess.CompletedProcess(args, 0)
        if action == ("rm",):
            self.assertFalse(self.running)
            self.exists = False
            return subprocess.CompletedProcess(args, 0)
        if action == ("container", "exists"):
            return subprocess.CompletedProcess(args, int(not self.exists))
        self.fail(f"Unknown Podman request: {args}")

    def write_trace(self):
        trace = self.trace_dir / "output" / self.cid[:12]
        trace.mkdir(parents=True)
        for kind in ("agent_info", "kernel_trace"):
            (trace / f"2_{kind}.csv").write_text("test data\n")

    def managed(self, start=None):
        return _MANAGED(self.hos, self.trace_dir, start=start or self.start, gpu_model="test-model",
                        cleanup=self.cleanup)

    def test_exact_cid_shutdown_and_device_scoped_dispatches(self):
        with self.managed() as profiler:
            self.assertIs(profiler.verify(), profiler.owner)
            self.assertEqual(profiler.owner.members, ((22, "100"), (23, "101")))
            with self.assertRaisesRegex(RuntimeError, "No verified"):
                profiler.dispatches(10, 3)
            self.write_trace()
        self.assertLess(self.events.index(("kill", "--signal", "TERM", _CID)), self.events.index(("rm", _CID)))
        self.assertLess(self.events.index(("released", "gpu")), self.events.index(("override", "exit")))
        self.assertEqual(profiler.dispatches(10, 3), [(10, 20)])
        self.assertEqual(self.received_trace, (self.trace_dir / "output", {
            "trace_subdir": _CID[:12], "trace_pid": 2, "pci_address": _GPU[0], "render_minor": _GPU[1],
            "created_after_ns": 1, "clock_offset_ns": 10, "clock_uncertainty_ns": 3,
        }))
        self.assertEqual(self.cleanup["errors"], [])
        path = self.trace_dir / "output" / _CID[:12] / "2_kernel_trace.csv"
        path.write_text("changed\n")
        with self.assertRaisesRegex(RuntimeError, "unchanged"):
            profiler.dispatches(10, 3)

    def test_timeout_cleans_exact_cid_but_fails_qualification(self):
        self.wait_code = None
        with self.assertRaises(subprocess.TimeoutExpired):
            with self.managed():
                self.write_trace()
        self.assertIn(("stop", "-t", "3", _CID), self.events)
        self.assertIn(("rm", _CID), self.events)
        self.assertEqual(self.cleanup["errors"], [])

    def test_unrelated_replacement_is_never_signalled_or_removed(self):
        with self.assertRaisesRegex(RuntimeError, "another container"):
            with self.managed():
                self.container = (_OTHER, 44, "200", f"/user/libpod-{_OTHER}.scope")
        self.assertFalse(any(action[0] in {"kill", "stop", "rm"} for action in self.events))
        self.assertEqual(len(self.cleanup["errors"]), 1)

    def test_body_failure_kept_with_unit_cleanup_note(self):
        self.override_failure = True
        with self.assertRaisesRegex(ValueError, "primary request failed") as raised:
            with self.managed():
                raise ValueError("primary request failed")
        self.assertIn(("rm", _CID), self.events)
        self.assertRegex(" ".join(raised.exception.__notes__), "unit reconciliation failed")
        self.assertEqual(len(self.cleanup["errors"]), 1)

    def test_startup_error_without_cid_checks_stopped_state(self):
        def start(backend, model):
            raise RuntimeError("service refused launch")

        with self.assertRaisesRegex(RuntimeError, "service refused launch"):
            with self.managed(start):
                self.fail("Startup must not yield")
        self.assertIn(("released", "gpu"), self.events)
        self.assertFalse(any(action[0] in {"kill", "stop", "rm"} for action in self.events))
        self.assertEqual(self.cleanup["errors"], [])

    def test_missing_trace_fails_without_claiming_unreleased_resources(self):
        with self.assertRaises(FileNotFoundError):
            with self.managed():
                pass
        self.assertIn(("released", "gpu"), self.events)
        self.assertEqual(self.cleanup["errors"], [])

    def test_digest_mismatch_refuses_shutdown(self):
        with self.assertRaisesRegex(RuntimeError, "outside the guarded Gufo profiler scope"):
            with self.managed():
                self.digest = "sha256:" + "0" * 64
        self.assertFalse(any(action[0] in {"kill", "stop", "rm"} for action in self.events))
        self.assertEqual(len(self.cleanup["errors"]), 1)

    def test_refuses_a_trace_directory_with_prior_contents(self):
        (self.trace_dir / "output").mkdir()
        with self.assertRaisesRegex(RuntimeError, "empty, private, owned"):
            with self.managed():
                self.fail("An existing output cannot be adopted")
        self.assertFalse((self.trace_dir / ".owner").exists())
