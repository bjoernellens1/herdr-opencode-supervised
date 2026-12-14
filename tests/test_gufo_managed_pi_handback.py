"""CPU checks for the installed Pi handback acceptance boundary."""

import os
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


BENCH = Path(__file__).resolve().parents[1] / "docs/bench"
HANDOFF = runpy.run_path(str(BENCH / "gufo-managed-pi-handback.py"))
SHARING = runpy.run_path(str(BENCH / "gufo-managed-q4-sharing.py"))


class PhysicalHandbackGate(unittest.TestCase):
    def test_requires_wrapper_before_gateway_access(self):
        run = SHARING["live_probe"]
        with patch.dict(os.environ, {"HOS_MANAGED_GATEWAY_EXPERIMENT_FD": ""}):
            del os.environ["HOS_MANAGED_GATEWAY_EXPERIMENT_FD"]
            with self.assertRaisesRegex(RuntimeError, "requires hos experiment --managed-gateway"):
                run(None, inflight_pi=(Path("/hc"), Path("/pi")))

    def test_requires_native_processing_and_a_valid_task(self):
        active = HANDOFF["active_task"]
        self.assertIsNone(active({"active": 1, "processing": 0, "pending": 0, "task_id": 7}))
        self.assertEqual(active({"active": 1, "processing": 1, "pending": 0, "task_id": 7}), 7)
        for row in ({"active": 2, "processing": 1, "pending": 0, "task_id": 7},
                    {"active": 1, "processing": 1, "pending": 1, "task_id": 7},
                    {"active": 1, "processing": 1, "pending": 0},
                    {"active": 1, "processing": 1, "pending": 0, "task_id": True}):
            with self.subTest(row=row), self.assertRaises(RuntimeError):
                active(row)

    def test_claim_requires_same_native_task_and_registration_on_both_sides(self):
        claim = HANDOFF["claim_in_flight"]
        original = (7, {"name": "retired", "pid": 42, "start": "123"})
        replies = ({"owner": {"state": "managed_handback_pending"}},
                   {"owner": {"holder": "cloud", "generation": 3, "state": "active"}})
        changed_task = (8, original[1])
        changed_pid = (7, dict(original[1], pid=43))
        for observed, expected_calls in (((None, original), 1), ((changed_task, original), 1),
                                         ((original, None), 2), ((original, changed_task), 2),
                                         ((original, changed_pid), 2)):
            with self.subTest(observed=observed):
                controller = Mock(side_effect=replies)
                with self.assertRaisesRegex(RuntimeError, "same .*Pi request"):
                    claim(controller, Mock(side_effect=observed), original, ("--approve",), 1, "local", "cloud")
                self.assertEqual(controller.call_count, expected_calls)
        controller = Mock(side_effect=replies)
        times = claim(controller, Mock(side_effect=(original, original)), original, ("--approve",), 1, "local", "cloud")
        self.assertLessEqual(*times)
        self.assertEqual([call.args[:2] for call in controller.call_args_list],
                         [("handback-stage", "--approve"), ("handback-claim", "--approve")])
