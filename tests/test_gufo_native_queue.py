import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import runpy
import threading
import unittest
from unittest.mock import Mock, patch


PROBE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/gufo-native-queue.py"))
TRANSPORT = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/gufo-token-count.py"))
IDLE = {"processing": 0, "pending": 0, "memory": 53.0}
PAIR = {name: {"marker": name, "counted_prompt_tokens": 410000} for name in ("north", "south")}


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
            hos["gpu_cache_ram_gib"] = hos["gpu_cache_disk_gib"] = lambda _: 0
            hos["gpu_cache_ram_reserve_gib"] = lambda _: None
            native_high = PROBE["native_sampler"](hos, invocation, "mtp", 262144, high_occupancy=True)
            self.assertEqual(native_high(), {**sample(), "active_prompt_tokens": None, "active_prefilled_tokens": None})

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

            hos["gpu_cache_ram_gib"] = lambda _: 8
            hos["gpu_cache_disk_gib"] = hos["gpu_cache_ram_reserve_gib"] = lambda _: 0
            with self.assertRaisesRegex(ValueError, "checkpoints disabled"):
                PROBE["native_sampler"](hos, invocation, "mtp", 524288, high_occupancy=True)
            hos["gpu_cache_ram_gib"] = lambda _: 0
            native_high = PROBE["native_sampler"](hos, invocation, "mtp", 524288, high_occupancy=True)
            self.assertEqual(native_high(), {**sample(), "active_prompt_tokens": None, "active_prefilled_tokens": None})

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

    def test_native_counts_calibrate_two_distinct_cold_prompts(self):
        posts = []
        counts = iter((370000, 412501, 410003))

        def post(port, route, payload, timeout, *, max_request):
            self.assertEqual((port, route, timeout), (18080, TRANSPORT["COUNT_ROUTE"], 30))
            self.assertLess(len(payload), max_request)
            posts.append(payload)
            return json.dumps({"object": "response.input_tokens", "input_tokens": next(counts)})

        result = PROBE["prepare_high_pair"]({**TRANSPORT, "post": post}, lambda: IDLE)
        self.assertEqual([row["counted_prompt_tokens"] for row in result.values()], [412501, 410003])
        self.assertEqual([row["payload"] for row in result.values()], posts[1:])
        self.assertNotEqual(result["north"]["marker"], result["south"]["marker"])
        for case in result.values():
            request = json.loads(case["payload"])
            self.assertIs(request["cache_prompt"], False)
            self.assertIs(request["cache_persist"], False)
            self.assertIn(case["marker"], request["messages"][0]["content"])

    def test_high_acceptance_distinguishes_occupancy_overlap_marker_and_cache(self):
        cases = (({}, {}, ()), ({"prompt_tokens": 389999}, {}, ("insufficient_or_mismatched_decoder_prompt",)),
                 ({"prompt_tokens": 410001}, {}, ("insufficient_or_mismatched_decoder_prompt",)),
                 ({}, {"processing": 1}, ("no_native_two_slot_overlap",)),
                 ({"marker_exact": False}, {}, ("marker_mismatch_or_incomplete_reply",)),
                 ({"cached_tokens": None}, {}, ("cache_reuse_unverified_or_nonzero",)),
                 ({"cached_tokens": 22}, {}, ("cache_reuse_unverified_or_nonzero",)))
        for change, telemetry, expected in cases:
            with self.subTest(change=change, telemetry=telemetry):
                active, finish, lock = set(), threading.Event(), threading.Lock()
                both_started = threading.Event()
                samples = 0

                def submit(case, _connected):
                    with lock:
                        active.add(case["marker"])
                        if len(active) == 2:
                            both_started.set()
                    self.assertTrue(finish.wait(2))
                    return {"status": 200, "marker_exact": True, "prompt_tokens": 410000, "cached_tokens": 0,
                            **(change if case["marker"] == "north" else {})}

                def sample():
                    nonlocal samples
                    samples += 1
                    if samples != 2:
                        return IDLE
                    self.assertTrue(both_started.wait(2))
                    finish.set()
                    return {"processing": 2, "pending": 0, "memory": 51.0, "active_prompt_tokens": 820000,
                            "active_prefilled_tokens": 611000, **telemetry}

                result = PROBE["qualify_high"](sample, PAIR, submit)
                self.assertEqual(result["failed_checks"], list(expected))
                self.assertEqual(result["passed"], not expected)
                self.assertEqual(result["minimum_available_gib"], 51.0)
                if not telemetry:
                    self.assertEqual(result["peak_active_prefilled_tokens_with_two_processing"], 611000)

    def test_high_pilot_aborts_both_connections_when_sample_crosses_floor(self):
        registered, both_open, unblocked = [], threading.Event(), threading.Event()
        lock = threading.Lock()
        samples = 0

        def submit(case, connected):
            sock = Mock()
            sock.shutdown.side_effect = lambda _: unblocked.set()
            connected(sock)
            with lock:
                registered.append(sock)
                if len(registered) == 2:
                    both_open.set()
            self.assertTrue(unblocked.wait(2))
            return {}

        def sample():
            nonlocal samples
            samples += 1
            if samples == 1:
                return IDLE
            self.assertTrue(both_open.wait(2))
            return {**IDLE, "processing": 2, "memory": 15.9}

        with self.assertRaisesRegex(ValueError, "available-memory floor"):
            PROBE["qualify_high"](sample, PAIR, submit)
        self.assertTrue(all(sock.shutdown.call_count == 1 for sock in registered))

    def test_terminal_sse_accepts_cold_timings_and_rejects_mismatched_markers(self):
        marker = "HOS-OCC-NORTH-82F9"
        for timings, details, cache in (({"cache_n": 0}, {}, 0), ({}, {"cached_tokens": 0}, 0),
                                       ({}, {}, None), ({"cache_n": 0}, {"cached_tokens": 2}, None)):
            with self.subTest(timings=timings, details=details):
                event = {"choices": [{"index": 0, "delta": {"content": marker}, "finish_reason": "stop"}],
                         "timings": timings, "usage": {"prompt_tokens": 412000, "completion_tokens": 9,
                                                       "total_tokens": 412009, "prompt_tokens_details": details}}
                stream = b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n"
                result = PROBE["high_completion"](TRANSPORT, stream, marker)
                self.assertEqual((result["prompt_tokens"], result["cached_tokens"]), (412000, cache))
                self.assertTrue(result["marker_exact"])
                self.assertFalse(PROBE["high_completion"](TRANSPORT, stream, "HOS-OCC-SOUTH-82F9")["marker_exact"])

    def test_one_loopback_pair_sends_the_counted_bodies_and_both_streams(self):
        counted, generated = [], []
        simultaneous, release = threading.Event(), threading.Event()
        lock = threading.Lock()
        prompt = 412034

        class Fixture(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == TRANSPORT["COUNT_ROUTE"]:
                    counted.append(data)
                    content_type = "application/json"
                    body = json.dumps({"object": "response.input_tokens", "input_tokens": prompt}).encode()
                elif self.path == TRANSPORT["CHAT_ROUTE"] and data in counted:
                    with lock:
                        generated.append(data)
                        if len(generated) == 2:
                            simultaneous.set()
                    if not release.wait(3):
                        return self.send_error(504)
                    marker = json.loads(data)["messages"][0]["content"].splitlines()[0].split()[-1]
                    event = {"choices": [{"index": 0, "delta": {"content": marker}, "finish_reason": "stop"}],
                             "usage": {"prompt_tokens": prompt, "completion_tokens": 9, "total_tokens": prompt + 9},
                             "timings": {"cache_n": 0}}
                    content_type = "text/event-stream"
                    body = b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n"
                else:
                    return self.send_error(400)
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            def post(_, route, payload, _timeout, **kwargs):
                return TRANSPORT["post"](server.server_port, route, payload, 3, **kwargs)

            transport = {**TRANSPORT, "post": post}
            try:
                cases = PROBE["prepare_high_pair"](transport, lambda: IDLE)
                force_idle = True

                def sample():
                    nonlocal force_idle
                    if force_idle:
                        force_idle = False
                        return IDLE
                    if not release.is_set() and simultaneous.wait(2):
                        release.set()
                        return {**IDLE, "processing": 2, "active_prompt_tokens": 2 * prompt}
                    return IDLE

                result = PROBE["qualify_high"](sample, cases,
                                               lambda case, connected: PROBE["submit_high"](transport, case, connected))
            finally:
                release.set()
                server.shutdown()
                thread.join()
        self.assertTrue(result["passed"], result)
        self.assertCountEqual(generated, counted)
        self.assertEqual(len(generated), 2)
