import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import call, patch


ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("hos_gufo_telemetry", str(ROOT / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)


class GufoTelemetry(unittest.TestCase):
    def setUp(self):
        memory = patch.object(hos, "mem_available_gib", return_value=43.25)
        memory.start()
        self.addCleanup(memory.stop)
        recent = patch.object(hos, "recent_gpu_gateway_usage", return_value={"rows": None})
        recent.start()
        self.addCleanup(recent.stop)

    def test_inactive_or_unidentified_service_skips_all_http(self):
        for state, epoch, sample in (("inactive", None, "not_running"), ("failed", None, "not_running"),
                                     ("unknown", None, "unavailable"), ("active", None, "unavailable")):
            with self.subTest(state), patch.object(hos, "gufo_service_epoch", return_value=(state, epoch)), \
                    patch.object(hos, "gufo_probe") as probe:
                status = hos.gpu_telemetry_snapshot()
                probe.assert_not_called()
                self.assertEqual(status["sample_state"], sample)
                self.assertIsNone(status["health_http"])
                self.assertIsNone(status["gufo"]["generated_tokens_total"])

    def test_readiness_and_epoch_guard(self):
        with patch.object(hos, "gufo_service_epoch", return_value=("activating", "first")), \
             patch.object(hos, "gufo_probe", side_effect=[(200, None), (503, None)]) as probe:
            status = hos.gpu_telemetry_snapshot()
            self.assertEqual(probe.call_args_list, [call("/health"), call("/ready")])
            self.assertEqual((status["sample_state"], status["ready_http"]), ("not_ready", 503))

        with patch.object(hos, "gufo_service_epoch", side_effect=[("active", "first"), ("active", "next")]), \
                patch.object(hos, "gufo_probe", return_value=(200, b"llamacpp:tokens_predicted_total 123")):
            status = hos.gpu_telemetry_snapshot()
            self.assertEqual(status["sample_state"], "service_changed")
            self.assertIsNone(status["ready_http"])
            self.assertIsNone(status["gufo"]["generated_tokens_total"])

    def test_active_snapshot_exposes_only_aggregate_fields(self):
        def encoded(data):
            return 200, json.dumps(data).encode()

        metrics = b"\n".join((
            b"llamacpp:prompt_tokens_total 400",
            b"llamacpp:prompt_tokens_cached_total 100",
            b"llamacpp:tokens_predicted_total 40",
            b"llamacpp:requests_deferred 0",
            b"llamacpp:predicted_tokens_seconds 8.5",
            b"llamacpp:spec_decode_num_draft_tokens_total 20",
            b"llamacpp:spec_decode_num_accepted_tokens_total 8",
            b"gufo_request_queue_seconds_sum 2.4",
            b"gufo_request_queue_seconds_count 3",
            b"gufo_time_to_first_token_seconds_sum 4",
            b"gufo_time_to_first_token_seconds_count 2",
            b"unapproved_metric{source=\"PRIVATE\"} 31",
            b"gufo_device_lost_total 0",
        ))
        props = {"model_alias": "hos-qwen4", "model_path": "/PRIVATE/gguf", "total_slots": 2,
                 "default_generation_settings": {"n_ctx": 262144, "prompt": "PRIVATE"},
                 "modalities": {"vision": False}}
        slots = [{"is_processing": True, "n_prompt_tokens": 17, "n_prompt_tokens_cache": 3,
                  "n_prompt_tokens_processed": 9, "prompt": "PRIVATE", "next_token": [{"PRIVATE": "PRIVATE"}]},
                 {"is_processing": False, "n_prompt_tokens": 999, "id_task": "PRIVATE"}]
        with patch.object(hos, "gufo_service_epoch", return_value=("active", "first")), \
             patch.object(hos, "gufo_probe", side_effect=[(200, None), (200, None), encoded(props),
                                                        encoded(slots), (200, metrics)]) as probe, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            hos.telemetry(argparse.Namespace(json=True))
        self.assertEqual(probe.call_args_list, [call(route) for route in ("/health", "/ready", "/props",
                                                                         "/slots", "/metrics")])
        self.assertNotIn("PRIVATE", out.getvalue())
        status = json.loads(out.getvalue())
        self.assertEqual(status["sample_state"], "ready")
        self.assertEqual(status["mem_available_gib"], 43.25)
        self.assertEqual(status["model"]["context_per_slot_tokens"], 262144)
        self.assertEqual(status["slots"], {"slots": 2, "processing_slots": 1, "active_prompt_tokens": 17,
                                          "active_cached_tokens": 3, "active_prefilled_tokens": 9})
        gufo = status["gufo"]
        self.assertEqual(gufo["queued_requests"], 0)
        self.assertEqual(gufo["device_losses_total"], 0)
        self.assertEqual(gufo["cache_token_reuse_ratio"], .2)
        self.assertEqual(gufo["speculative_acceptance_ratio"], .4)
        self.assertAlmostEqual(gufo["queue_mean_seconds"], .8)
        self.assertEqual(gufo["ttft_mean_seconds"], 2)

    def test_malformed_and_absent_values_stay_unknown(self):
        metrics = hos.gufo_metric_totals(b"\n".join((
            b"llamacpp:prompt_tokens_total 10", b"llamacpp:prompt_tokens_total 20",
            b"llamacpp:predicted_tokens_seconds inf", b"llamacpp:kv_cache_usage_ratio 2",
            b"gufo_time_to_first_token_seconds_sum 0", b"gufo_time_to_first_token_seconds_count 0",
        )))
        for key in ("prefill_tokens_total", "last_decode_tokens_per_second", "context_occupancy_ratio",
                    "ttft_mean_seconds", "queued_requests"):
            self.assertIsNone(metrics[key])
        self.assertEqual(metrics["ttft_samples"], 0)
        self.assertIsNone(hos.gufo_slot_totals(b'[{"is_processing":true}]')["active_prompt_tokens"])
        self.assertIsNone(hos.gufo_slot_totals(b'[{"is_processing":1}]')["processing_slots"])
        self.assertIsNone(hos.gufo_model_info(b'{"model_alias":"anything-else"}')["model"])
        self.assertEqual(hos.gufo_slot_totals(b'[{"is_processing":false}]')["processing_slots"], 0)

    def test_fixed_probe_never_follows_redirects_or_returns_oversized_body(self):
        with patch.object(hos.http.client, "HTTPConnection") as connector, patch.object(hos, "GUFO_PROBE_LIMIT", 4):
            connection = connector.return_value
            response = connection.getresponse.return_value
            response.isclosed.return_value = False
            response.status = 302
            self.assertEqual(hos.gufo_probe("/props"), (302, None))
            connector.assert_called_once_with("127.0.0.1", hos.PORTS["gpu"], timeout=hos.GUFO_PROBE_TIMEOUT)
            connection.request.assert_called_once_with("GET", "/props")
            response.read1.assert_not_called()
            response.status = 200
            response.read1.return_value = b"12345"
            self.assertEqual(hos.gufo_probe("/metrics"), (200, None))

    def test_probe_can_read_a_complete_loopback_response_with_connection_close(self):
        body = b'{"total_slots":1}'

        class FakeGufo(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        with HTTPServer(("127.0.0.1", 0), FakeGufo) as server:
            server.timeout = 1
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            with patch.dict(hos.PORTS, {"gpu": server.server_port}):
                self.assertEqual(hos.gufo_probe("/props"), (200, body))
            thread.join(1)


class GatewayHistory(unittest.TestCase):
    def test_reasoning_usage_uses_only_recent_complete_records(self):
        with tempfile.TemporaryDirectory() as temp:
            log = Path(temp) / "metrics.jsonl"
            rows = [
                {"backend": "gpu", "t": 7200, "reasoning_tokens": 40, "prompt": "PRIVATE"},
                {"backend": "gpu", "t": 7200, "reasoning_tokens": 0},
                {"backend": "gpu", "t": 7200, "watchdog_phase": "idle_output"},
                {"backend": "gpu", "t": 1, "reasoning_tokens": 99},
                {"backend": "npu", "t": 7200, "reasoning_tokens": 101},
            ]
            log.write_text("".join(json.dumps(row) + "\n" for row in rows) + '{"incomplete":')
            with patch.object(hos, "METRICS", log):
                result = hos.recent_gpu_gateway_usage(7200)
                self.assertEqual((result["rows"], result["reasoning_tokens"], result["rows_with_reasoning_usage"],
                                  result["watchdog_timeouts"]), (3, 40, 2, 1))
                self.assertNotIn("PRIVATE", json.dumps(result))
                self.assertIsNone(hos.recent_gpu_gateway_usage(90000)["reasoning_tokens"])
                with patch.object(hos, "GUFO_PROBE_LIMIT", 32):
                    self.assertTrue(hos.recent_gpu_gateway_usage(7200)["tail_truncated"])
