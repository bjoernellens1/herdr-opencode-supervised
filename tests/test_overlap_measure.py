import json
import math
import unittest

from scripts.hos_overlap_measure import measure_device_progress, measure_dispatch_progress


GPU = ("0000:c4:00.0", 7, "compute")
OTHER_GPU = ("0000:c4:00.0", 8, "compute")
NPU = (42, 0)
OTHER_NPU = (42, 1)


def sample(started, ended, busy, completions, errors=0):
    return {"started": started, "ended": ended, "gpu": {GPU: busy}, "npu": {NPU: (completions, errors)}}


class DeviceProgress(unittest.TestCase):
    def measure(self, samples, **kwargs):
        return measure_device_progress(samples, [(0, 3)], [(0, 3)], **kwargs)

    def test_exact_counter_deltas_inside_a_successful_request_on_each_lane(self):
        samples = [sample(1, 1.125, 100, 8, 2), sample(1.5, 1.75, 120, 10, 2)]
        result = measure_device_progress(samples, [(1.125, 1.7), (0.25, 2)], [(1, 1.75)])
        self.assertEqual(result, {"qualified": True, "reason": None, "windows": [{
            "started": 1, "ended": 1.75, "duration_s": 0.75,
            "gpu_busy_ns": 20, "npu_completions": 2, "npu_error_counters_checked": 1,
            "gpu_progress": [{"pci": GPU[0], "client_id": GPU[1], "engine": GPU[2], "busy_ns": 20}],
            "npu_progress": [{"pid": NPU[0], "context_id": NPU[1], "completions": 2}],
        }]})
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)

    def test_sequential_device_progress_does_not_qualify(self):
        result = self.measure([sample(0, 0.125, 100, 8), sample(0.25, 0.375, 120, 8),
                               sample(0.5, 0.625, 120, 10)])
        self.assertFalse(result["qualified"])
        self.assertFalse(result["windows"])
        self.assertTrue(result["reason"])

    def test_bracket_includes_both_reads_and_must_fit_one_request_per_lane(self):
        samples = [sample(0, 0.125, 100, 8), sample(0.75, 0.875, 120, 10)]
        self.assertTrue(self.measure(samples, max_interval_s=0.875)["qualified"])
        self.assertFalse(self.measure(samples, max_interval_s=0.75)["qualified"])
        for npu_spans in ([(0.125, 0.875)], [(0, 0.75)], [(0, 0.5), (0.375, 0.875)], []):
            with self.subTest(npu_spans=npu_spans):
                result = measure_device_progress(samples, [(0, 1)], npu_spans)
                self.assertFalse(result["qualified"])

    def test_new_replaced_or_missing_keys_are_not_a_continuous_bracket(self):
        earlier = sample(0, 0.125, 100, 8)
        for change in (lambda s: s["gpu"].update({OTHER_GPU: 900}),
                       lambda s: s["npu"].update({OTHER_NPU: (100, 0)}),
                       lambda s: s.update(gpu={OTHER_GPU: 900}),
                       lambda s: s.update(npu={OTHER_NPU: (100, 0)}),
                       lambda s: s.update(gpu={})):
            later = sample(0.25, 0.375, 120, 10)
            change(later)
            with self.subTest(later=later):
                self.assertFalse(self.measure([earlier, later])["qualified"])
        earlier["npu"][OTHER_NPU] = 100, 0
        self.assertFalse(self.measure([earlier, sample(0.25, 0.375, 120, 10)])["qualified"])

    def test_gpu_rebound_only_qualifies_above_each_keys_high_water(self):
        samples = [sample(0, 0.125, 100, 8), sample(0.25, 0.375, 90, 9),
                   sample(0.5, 0.625, 100, 10), sample(0.75, 0.875, 107, 11)]
        for read, busy in zip(samples, (30, 30, 30, 0)):
            read["gpu"][OTHER_GPU] = busy
        self.assertFalse(self.measure(samples[:3])["qualified"])
        windows = self.measure(samples)["windows"]
        self.assertEqual([(w["started"], w["gpu_busy_ns"]) for w in windows], [(0.5, 7)])

    def test_gpu_high_water_retains_reads_when_the_npu_sample_is_unavailable(self):
        samples = [sample(0, 0.125, 100, 8), sample(0.25, 0.375, 150, 9),
                   sample(0.5, 0.625, 120, 10), sample(0.75, 0.875, 130, 11)]
        samples[1]["npu"] = {}
        self.assertFalse(self.measure(samples)["qualified"])

    def test_known_npu_errors_and_error_counter_availability_changes_disqualify(self):
        for first, last in ((0, 1), (2, 1), (None, 0), (0, None)):
            with self.subTest(first=first, last=last):
                self.assertFalse(self.measure([sample(0, 0.125, 100, 8, first),
                                               sample(0.25, 0.375, 120, 10, last)])["qualified"])
        samples = [sample(0, 0.125, 100, 8, None), sample(0.25, 0.375, 120, 10, None)]
        result = self.measure(samples)
        self.assertTrue(result["qualified"])
        self.assertEqual(result["windows"][0]["npu_error_counters_checked"], 0)
        samples[0]["npu"][OTHER_NPU] = 4, 0
        samples[1]["npu"][OTHER_NPU] = 4, 1
        self.assertFalse(self.measure(samples)["qualified"])

    def test_invalid_or_out_of_order_samples_break_adjacency(self):
        earlier, later = sample(0, 0.125, 100, 8), sample(0.5, 0.625, 120, 10)
        invalid = [None, sample(math.nan, 0.375, 110, 9), sample(0.375, 0.25, 110, 9),
                   sample(0.25, 0.375, True, 9), sample(0.25, 0.375, 110, -1),
                   sample(0, 0.25, 110, 9), sample(0.125, 0.75, 100, 8)]
        for middle in invalid:
            with self.subTest(middle=middle):
                self.assertFalse(self.measure([earlier, middle, later])["qualified"])
        for max_interval_s in (0, -1, math.inf, math.nan, True, "1"):
            with self.subTest(max_interval_s=max_interval_s):
                self.assertFalse(self.measure([earlier, later], max_interval_s=max_interval_s)["qualified"])

    def test_npu_reset_and_rebound_can_neither_qualify_nor_supply_baselines(self):
        samples = [sample(0, 0.125, 100, 8), sample(0.25, 0.375, 110, 2),
                   sample(0.5, 0.625, 120, 7), sample(0.75, 0.875, 130, 9)]
        self.assertFalse(self.measure(samples)["qualified"])
        samples.append(sample(1, 1.125, 140, 10))
        windows = self.measure(samples)["windows"]
        self.assertEqual([(w["started"], w["npu_completions"]) for w in windows], [(0.75, 1)])


class DispatchProgress(unittest.TestCase):
    def npu_read(self, started, ended, completions, errors=0):
        return {"started": started, "ended": ended, "npu": {NPU: (completions, errors)}}

    def measure(self, samples, dispatches, **kwargs):
        return measure_dispatch_progress(samples, dispatches, [(0, 3)], [(0, 3)], **kwargs)

    def test_selects_an_attributed_dispatch_within_the_xdna_bracket(self):
        samples = [self.npu_read(1, 1.125, 8, 2), self.npu_read(1.5, 1.75, 10, 2)]
        result = self.measure(samples, iter([
            (1_500_000_000, 1_750_000_001),
            (1_250_000_000, 1_750_000_000),
            (900_000_000, 1_150_000_000),
            (1_000_000_000, 1_125_000_000),
        ]))
        self.assertEqual(result, {"qualified": True, "reason": None, "windows": [{
            "started": 1, "ended": 1.75, "duration_s": 0.75,
            "gpu_dispatch": {"started_ns": 1_250_000_000, "ended_ns": 1_750_000_000},
            "npu_completions": 2, "npu_error_counters_checked": 1,
            "npu_progress": [{"pid": NPU[0], "context_id": NPU[1], "completions": 2}],
        }]})
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)

    def test_both_dispatch_bounds_are_inward_rounded(self):
        samples = [self.npu_read(0.1, 0.125, 8), self.npu_read(0.25, 0.3, 10)]
        self.assertTrue(self.measure(samples, [(100_000_001, 299_999_999)])["qualified"])
        for dispatch in ((100_000_000, 299_999_999), (100_000_001, 300_000_000)):
            with self.subTest(dispatch=dispatch):
                self.assertFalse(self.measure(samples, [dispatch])["qualified"])

    def test_dispatch_witnesses_advance_with_the_capture_sequence(self):
        samples = [self.npu_read(i / 2, i / 2 + 0.125, 8 + i) for i in range(4)]
        result = self.measure(samples, [(1_200_000_000, 1_300_000_000), (200_000_000, 300_000_000)])
        self.assertEqual([row["started"] for row in result["windows"]], [0, 1])

    def test_a_dispatch_and_request_must_both_fit_the_entire_evidence_window(self):
        samples = [self.npu_read(0, 0.125, 8), self.npu_read(0.75, 0.875, 10)]
        self.assertFalse(self.measure(samples, [(50_000_000, 90_000_000)], max_interval_s=0.75)["qualified"])
        dispatches = [(400_000_000, 450_000_000)]
        for short_spans in ([(0.125, 0.9)], [(0, 0.75)], [(0, 0.5), (0.25, 1)], []):
            with self.subTest(short_spans=short_spans):
                self.assertFalse(measure_dispatch_progress(samples, dispatches, short_spans,
                                                           [(0, 1)])["qualified"])
                self.assertFalse(measure_dispatch_progress(samples, dispatches, [(0, 1)],
                                                           short_spans)["qualified"])

    def test_invalid_dispatch_intervals_fail_closed_even_with_a_valid_witness(self):
        samples = [self.npu_read(0, 0.125, 8), self.npu_read(0.5, 0.625, 10)]
        for invalid in (None, (0,), (0, 0), (42, 41), (-1, 1), (False, 1), (0, 1.25)):
            with self.subTest(invalid=invalid):
                self.assertFalse(self.measure(samples, [(10, 20), invalid])["qualified"])
        self.assertFalse(self.measure(samples, None)["qualified"])
        self.assertFalse(self.measure(samples, {(10, 20): True})["qualified"])

    def test_invalid_request_bounds_fail_closed_even_with_a_valid_span(self):
        samples = [self.npu_read(0, 0.125, 8), self.npu_read(0.5, 0.625, 10)]
        for invalid in (None, (0,), (0, 0), (1, 0), (0, math.inf), (-1, 1)):
            with self.subTest(invalid=invalid):
                result = measure_dispatch_progress(samples, [(10, 20)], [(0, 1), invalid], [(0, 1)])
                self.assertFalse(result["qualified"])

    def test_context_and_error_changes_disqualify(self):
        dispatches = [(100_000_000, 200_000_000)]
        for first, last in ((0, 1), (2, 1), (None, 0), (0, None)):
            with self.subTest(first=first, last=last):
                samples = [self.npu_read(0, 0.125, 8, first), self.npu_read(0.25, 0.375, 10, last)]
                self.assertFalse(self.measure(samples, dispatches)["qualified"])
        samples = [self.npu_read(0, 0.125, 8, None), self.npu_read(0.25, 0.375, 10, None)]
        self.assertEqual(self.measure(samples, dispatches)["windows"][0]["npu_error_counters_checked"], 0)
        samples[1]["npu"][OTHER_NPU] = 4, None
        self.assertFalse(self.measure(samples, dispatches)["qualified"])

    def test_invalid_or_reordered_reads_break_adjacency(self):
        earlier, later = self.npu_read(0, 0.125, 8), self.npu_read(0.5, 0.625, 10)
        dispatches = [(100_000_000, 200_000_000)]
        for middle in (None, self.npu_read(math.nan, 0.375, 9), self.npu_read(0.375, 0.25, 9),
                       self.npu_read(0.25, 0.375, -1), self.npu_read(0, 0.25, 9),
                       self.npu_read(0.125, 0.75, 8)):
            with self.subTest(middle=middle):
                self.assertFalse(self.measure([earlier, middle, later], dispatches)["qualified"])

    def test_npu_reset_cannot_supply_a_later_baseline_below_the_high_water(self):
        samples = [self.npu_read(i / 4, i / 4 + 0.125, count)
                   for i, count in enumerate([8, 2, 7, 9, 10])]
        result = self.measure(samples, [(600_000_000, 700_000_000), (900_000_000, 975_000_000)])
        self.assertEqual([(row["started"], row["npu_completions"]) for row in result["windows"]], [(0.75, 1)])


if __name__ == "__main__":
    unittest.main()
