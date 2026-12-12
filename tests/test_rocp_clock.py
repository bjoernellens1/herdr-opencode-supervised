import csv
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
FUNCTIONS = runpy.run_path(str(ROOT / "scripts" / "hos_rocp_clock.py"))
CAPTURE = FUNCTIONS["capture_clock"]
BOUNDS = FUNCTIONS["clock_bounds"]
CID = "a" * 64


class WitnessPodman:
    def __init__(self, *, timeout=None, foreign=False, namespace=None):
        self.timeout = timeout
        self.foreign = foreign
        self.namespace = namespace if namespace is not None else os.readlink("/proc/self/ns/time")
        self.present = False
        self.running = False
        self.calls = []
        self.removed = []

    def __call__(self, *args, **kwargs):
        self.calls.append(args)
        result = SimpleNamespace(returncode=0, stdout="")
        if args[0] == "create":
            self.present = True
            self.name = args[args.index("--name") + 1]
            self.label = args[args.index("--label") + 1].split("=", 1)[1]
            receipt = Path(args[args.index("--cidfile") + 1])
            receipt.write_text(CID)
            self.directory = receipt.parent
            if self.timeout == "create":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"] if "timeout" in kwargs else 10)
            result.stdout = CID + "\n"
        elif args[:2] == ("container", "inspect"):
            if args[2] != CID:
                raise AssertionError("inspect requires the owned CID")
            result.stdout = json.dumps([{"Id": CID, "Name": self.name, "ImageDigest": FUNCTIONS["_DIGEST"],
                                         "Config": {"Labels": {FUNCTIONS["_LABEL"]: (
                                             "replacement" if self.foreign else self.label)}},
                                         "State": {"Status": "running" if self.running else "exited",
                                                   "Running": self.running, "ExitCode": 0}}])
        elif args == ("start", "--attach", CID):
            if self.timeout == "start":
                self.running = True
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            self._write_witness(kwargs["stdout"])
        elif args[:2] == ("container", "exists"):
            result.returncode = 0 if self.present else 1
        elif args[0] == "rm" and args[-1] == CID:
            self.removed.append(args)
            self.present = False
            self.running = False
        else:
            raise AssertionError(f"Unexpected Podman command {args}")
        return result

    def _write_witness(self, stdout):
        brackets = []
        trace = self.directory / "trace" / "fixture"
        trace.mkdir()
        with (trace / "2_kernel_trace.csv").open("w", newline="") as stream:
            fields = ["Kind", "Kernel_Name", "Agent_Id", "Queue_Id", "Dispatch_Id", "Start_Timestamp",
                      "End_Timestamp"]
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            for dispatch in range(13):
                begin = 1100 + 100 * dispatch
                end = begin + 20
                brackets.append([begin, end])
                writer.writerow(dict(zip(fields, ["KERNEL_DISPATCH", "hos_clock_witness", "0", "0",
                                                   dispatch, begin - 100, end - 100], strict=True)))
        json.dump({"pid": 2, "time_namespace": self.namespace, "gpu_request_brackets_ns": brackets}, stdout)


class ClockTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name) / "before"
        self.events = []
        self.hos = {"require_exclusive_experiment_fds": lambda name: self.events.append(("leases", name)),
                    "assert_off": lambda backend: self.events.append(("off", backend)),
                    "ctl": lambda *args: SimpleNamespace(stdout=""),
                    "unit": lambda backend: f"hos-{backend}.service"}

    def capture(self, podman, cleanup=None):
        bounds = iter((1000, 2500))
        with patch.dict(CAPTURE.__globals__, _podman=podman, time=SimpleNamespace(monotonic_ns=bounds.__next__)):
            return CAPTURE(self.hos, self.directory, cleanup=cleanup)

    def test_isolated_witness_and_verified_removal(self):
        fake = WitnessPodman()
        result = self.capture(fake)
        self.assertEqual(self.events, [("leases", "ROCprofiler clock calibration"), ("off", "gpu"),
                                       ("off", "gpu")])
        self.assertEqual((result["min_offset_ns"], result["max_offset_ns"]), (100, 100))
        self.assertEqual(json.loads((self.directory / "calibration.json").read_text()), result)
        self.assertEqual(fake.removed, [("rm", CID)])
        create = fake.calls[0]
        self.assertIn("--init", create)
        self.assertIn("--pull=never", create)
        self.assertIn("--network=none", create)
        self.assertIn("--read-only", create)
        self.assertEqual([arg for arg in create if arg.startswith("--device=")],
                         ["--device=/dev/kfd", "--device=/dev/dri/renderD128"])
        self.assertNotIn("-p", create)
        self.assertTrue(any(arg.endswith("/gufo-profiler-clock.py:/probe.py:ro") for arg in create))

    def test_unheld_leases_refuse_without_creating_intermediates(self):
        fake = WitnessPodman()

        def refused(_purpose):
            raise RuntimeError("leases missing")

        self.hos["require_exclusive_experiment_fds"] = refused
        with self.assertRaisesRegex(RuntimeError, "leases missing"):
            self.capture(fake)
        self.assertFalse(self.directory.exists())
        self.assertFalse(fake.calls)

    def test_start_timeout_forces_removal_by_verified_cid(self):
        fake = WitnessPodman(timeout="start")
        with self.assertRaises(subprocess.TimeoutExpired):
            self.capture(fake)
        self.assertEqual(fake.removed, [("rm", "--force", "--time", "2", CID)])
        self.assertFalse((self.directory / "calibration.json").exists())

    def test_create_timeout_uses_file_ownership_receipt(self):
        fake = WitnessPodman(timeout="create")
        with self.assertRaises(subprocess.TimeoutExpired):
            self.capture(fake)
        self.assertEqual(fake.removed, [("rm", CID)])

    def test_foreign_container_is_never_started_or_removed(self):
        fake = WitnessPodman(foreign=True)
        cleanup = {"errors": []}
        with self.assertRaisesRegex(RuntimeError, "container identity changed"):
            self.capture(fake, cleanup)
        self.assertFalse(fake.removed)
        self.assertFalse(any(args[0] == "start" for args in fake.calls))
        self.assertIn("Clock witness cleanup", cleanup["errors"][0]["error"])

    def test_clock_namespace_mismatch_refuses_after_cleanup(self):
        fake = WitnessPodman(namespace="time:[unexpected]")
        with self.assertRaisesRegex(RuntimeError, "time namespace"):
            self.capture(fake)
        self.assertEqual(fake.removed, [("rm", CID)])
        self.assertFalse((self.directory / "calibration.json").exists())

    def test_request_spans_and_combined_clock_range(self):
        namespace = os.readlink("/proc/self/ns/time")
        before = {"started_ns": 10_000_000_000, "ended_ns": 11_000_000_000,
                  "min_offset_ns": -900, "max_offset_ns": 300, "time_namespace": namespace}
        after = dict(before, started_ns=14_000_000_000, ended_ns=15_000_000_000,
                     min_offset_ns=-850, max_offset_ns=305)
        self.assertEqual(BOUNDS(before, after, [(11, 12), (13, 14)]), (-298, 603, [-900, 305]))
        with self.assertRaisesRegex(RuntimeError, "outside the calibration envelope"):
            BOUNDS(before, after, [(10.5, 12)])
        with self.assertRaisesRegex(RuntimeError, "disagree"):
            BOUNDS(before, dict(after, min_offset_ns=301), [(11, 12)])
        with self.assertRaisesRegex(RuntimeError, "at least one successful Gufo request"):
            BOUNDS(before, after, [])


if __name__ == "__main__":
    unittest.main()
