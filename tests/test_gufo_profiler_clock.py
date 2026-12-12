import csv
import json
from pathlib import Path
import runpy
import tempfile
import unittest

PROBE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/gufo-profiler-clock.py"))


class ClockCalibrationTests(unittest.TestCase):
    def write_witness(self, root, *, shift_last=0):
        brackets = []
        rows = []
        for index in range(PROBE["SAMPLES"] + 1):
            start = 10_000 * (index + 1)
            brackets.append((start - 4, start + 10))
            if index == PROBE["SAMPLES"]:
                start += shift_last
            rows.append(("KERNEL_DISPATCH", "Agent 1", 1, index * 2 + 1, PROBE["NAME"], start, start + 4))
            rows.append(("KERNEL_DISPATCH", "Agent 1", 1, index * 2 + 2, "__amd_rocclr_copyBuffer", start + 20,
                         start + 24))
        output = root / "capture.json"
        output.write_text(json.dumps({"pid": 2, "time_namespace": "time:[1]", "gpu_request_brackets_ns": brackets}))
        trace = root / "2_kernel_trace.csv"
        with trace.open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(("Kind", "Agent_Id", "Queue_Id", "Dispatch_Id", "Kernel_Name", "Start_Timestamp",
                             "End_Timestamp"))
            writer.writerows(reversed(rows))
        return output, trace

    def test_extracts_only_the_synchronous_witness(self):
        with tempfile.TemporaryDirectory() as folder:
            result = PROBE["score"](*self.write_witness(Path(folder)))
        self.assertEqual((result["min_offset_ns"], result["max_offset_ns"]), (-4, 6))
        self.assertEqual(result["samples"], PROBE["SAMPLES"])

    def test_rejects_a_dispatch_clock_shift_in_one_witness(self):
        with tempfile.TemporaryDirectory() as folder:
            files = self.write_witness(Path(folder), shift_last=20)
            with self.assertRaisesRegex(RuntimeError, "insufficient bounds"):
                PROBE["score"](*files)
