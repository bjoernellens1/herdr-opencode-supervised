"""CPU checks for native Pi FastFlowLM physical evidence scoring."""

from pathlib import Path
import sys
import unittest
from unittest.mock import patch


with patch.object(sys, "path", [str(Path(__file__).parent / "fixtures"), *sys.path]):
    from private_hos_physical_pi_npu import request_progress


def sample(started, completed, context="owned:1"):
    return {"started_ns": started, "ended_ns": started + 5, "completed": {context: completed}}


class PhysicalPiNpuEvidence(unittest.TestCase):
    def test_requires_positive_completions_in_each_exact_interval(self):
        readings = [sample(5, 1), sample(20, 6), sample(30, 11), sample(40, 100)]
        self.assertEqual(request_progress(readings, 15, 35),
                         {"native_xdna_samples_in_request": 2, "native_xdna_completions": 5})
        with self.assertRaisesRegex(RuntimeError, "No verified owned XDNA completions"):
            request_progress(readings, 15, 34)

    def test_refuses_a_counter_regression_or_unrelated_hardware_contexts(self):
        for readings in ([sample(20, 6), sample(30, 2)],
                         [sample(20, 2), sample(30, 9, context="owned:other")]):
            with self.subTest(readings=readings), self.assertRaisesRegex(RuntimeError, "No verified owned XDNA"):
                request_progress(readings, 15, 35)


if __name__ == "__main__":
    unittest.main()
