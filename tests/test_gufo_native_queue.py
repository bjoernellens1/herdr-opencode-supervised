import json
from pathlib import Path
import runpy
import threading
import unittest
from unittest.mock import Mock, patch


PROBE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/gufo-native-queue.py"))


class NativeQueueProbe(unittest.TestCase):
    def test_native_sampling_binds_mtp_profile_to_reserved_invocation_and_props(self):
        invocation = "a" * 32
        model = "UD-Q8_K_XL/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf"
        props = {"model_alias": "hos-qwen4", "model_path": f"/models/{model}", "total_slots": 2,
                 "default_generation_settings": {"n_ctx": 262144}, "modalities": {"vision": False},
                 "build_info": "gufo 0.41.0"}
        hos = {
            "require_exclusive_experiment_fds": Mock(), "host_env": lambda: {"GUFO_MODEL_REL": model},
            "gpu_quantization": lambda _: "q8", "gpu_sessions": lambda _: 2, "gpu_context": lambda _: 262144,
            "gpu_speculative": lambda _: "mtp", "gpu_vision": lambda _: False,
            "gufo_probe": Mock(return_value=(200, json.dumps(props))),
            "gufo_service_epoch": lambda: ("active", invocation),
            "gpu_telemetry_snapshot": lambda: {"sample_state": "ready", "slots": {"slots": 2, "processing_slots": 0},
                                               "model": {"context_per_slot_tokens": 262144},
                                               "mem_available_gib": 50.0, "gufo": {"queued_requests": 0}},
            "mem_floor_gib": lambda _: 16.0,
        }
        fixture = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/hos-bench-compaction"))
        with patch.object(runpy, "run_path", return_value={**fixture, "verify_managed_speculation": Mock()}) as load:
            with self.assertRaisesRegex(ValueError, "two-slot dflash2"):
                PROBE["native_sampler"](hos, invocation)
            load.assert_not_called()
            hos["gufo_probe"].assert_not_called()
            sample = PROBE["native_sampler"](hos, invocation, "mtp")
            load.return_value["verify_managed_speculation"].assert_called_once_with(invocation, "mtp")
            self.assertEqual(sample(), {"processing": 0, "pending": 0, "memory": 50.0})
            hos["gufo_probe"].return_value = (200, json.dumps({**props, "modalities": {"vision": True}}))
            with self.assertRaisesRegex(ValueError, "pinned Q8 256K"):
                PROBE["native_sampler"](hos, invocation, "mtp")
            with self.assertRaisesRegex(ValueError, "Q8 512K two-slot"):
                PROBE["native_sampler"](hos, invocation, "mtp", 524288)

            hos["gpu_context"] = lambda _: 524288
            hos["gufo_probe"].return_value = (200, json.dumps({
                **props, "default_generation_settings": {"n_ctx": 524288},
            }))
            sample = PROBE["native_sampler"](hos, invocation, "mtp", 524288)
            with self.assertRaisesRegex(ValueError, "ready two-slot candidate"):
                sample()
            sample_256k = hos["gpu_telemetry_snapshot"]
            hos["gpu_telemetry_snapshot"] = lambda: {
                **sample_256k(), "model": {"context_per_slot_tokens": 524288},
            }
            self.assertEqual(sample(), {"processing": 0, "pending": 0, "memory": 50.0})

    def test_completion_without_native_queue_evidence_cannot_pass(self):
        for expected in (True, False):
            with self.subTest(queue_observed=expected):
                finish = threading.Event()
                waiter_started = threading.Event()
                active = set()
                lock = threading.Lock()

                def submit(name, records):
                    with lock:
                        active.add(name)
                        if name == "waiter":
                            self.assertEqual(records, 0)
                            waiter_started.set()
                    self.assertTrue(finish.wait(5))
                    with lock:
                        active.remove(name)
                    return {"status": 200, "marker_exact": True}

                def sample():
                    with lock:
                        if waiter_started.is_set() and not finish.is_set():
                            finish.set()
                            return {"processing": 2, "pending": int(expected), "memory": 55.0}
                        return {"processing": len(active), "pending": 0, "memory": 57.0}

                result = PROBE["qualify"](sample, submit)
                self.assertIs(result["passed"], expected)
                self.assertEqual(set(result["results"]), {"north", "south", "waiter"})
                self.assertEqual(result["minimum_available_gib"], 55.0)
