import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "docs/bench/gufo-speculation-pair.py"
SPEC = importlib.util.spec_from_file_location("gufo_speculation_pair", PATH)
PROBE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBE)


class SpeculationProbeTests(unittest.TestCase):
    def test_short_schedule_counterbalances_both_tasks(self):
        orders = {}
        for _, arm, task in PROBE.SCHEDULE:
            orders.setdefault(task, []).append(arm)
        self.assertEqual(orders, {"E1": ["q8-mtp", "q8"], "I3": ["q8", "q8-mtp"]})

    def test_provider_phase_deltas_use_existing_sanitized_parser(self):
        parser = PROBE.load_script("speculation_test_hos", ROOT / "scripts/hos")
        parser.GUFO_MEASUREMENTS.update(PROBE.PHASES)
        raw_start = b"""llamacpp:prompt_seconds_total 12
llamacpp:tokens_predicted_seconds_total 20
llamacpp:prompt_tokens_total 2200
llamacpp:tokens_predicted_total 600
llamacpp:spec_decode_num_draft_tokens_total 400
llamacpp:spec_decode_num_accepted_tokens_total 280
gufo_request_queue_seconds_count 10
gufo_request_queue_seconds_sum 5
gufo_time_to_first_token_seconds_count 9
gufo_time_to_first_token_seconds_sum 13
"""
        raw_stop = b"""llamacpp:prompt_seconds_total 14
llamacpp:tokens_predicted_seconds_total 30
llamacpp:prompt_tokens_total 3200
llamacpp:tokens_predicted_total 1400
llamacpp:spec_decode_num_draft_tokens_total 900
llamacpp:spec_decode_num_accepted_tokens_total 580
gufo_request_queue_seconds_count 12
gufo_request_queue_seconds_sum 6
gufo_time_to_first_token_seconds_count 11
gufo_time_to_first_token_seconds_sum 21
private_canary 9
"""
        host = SimpleNamespace(gufo_metric_totals=parser.gufo_metric_totals,
                               gufo_service_epoch=Mock(return_value=("active", "epoch")),
                               gufo_probe=Mock(side_effect=[(200, raw_start), (200, raw_stop)]))
        result = PROBE.timing(PROBE.measurement(host), PROBE.measurement(host))
        values = result["provider_counters"]
        self.assertTrue(result["same_provider_epoch"])
        self.assertEqual(values["prefill_tokens_per_second"], 500)
        self.assertEqual(values["decode_tokens_per_second"], 80)
        self.assertEqual(values["queue_mean_seconds"], .5)
        self.assertEqual(values["ttft_mean_seconds"], 4)
        self.assertEqual(values["draft_acceptance"], .6)
        self.assertIsNone(values["device_losses_total"])
        self.assertNotIn("private_canary", values)

    def test_epoch_changes_or_counter_resets_are_unknown(self):
        previous = {"queue_seconds_sum": 4, "queue_samples": 2}
        next_values = {"queue_seconds_sum": 1, "queue_samples": 3}
        changed = PROBE.timing(("a", previous), ("b", next_values))
        self.assertFalse(changed["same_provider_epoch"])
        self.assertTrue(all(value is None for value in changed["provider_counters"].values()))
        reset = PROBE.timing(("a", previous), ("a", next_values))
        self.assertIsNone(reset["provider_counters"]["queue_mean_seconds"])

    def test_preparation_refuses_nested_target_or_changed_profile(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "campaign"
            source.mkdir()
            with self.assertRaisesRegex(ValueError, "must be separate"):
                PROBE.prepare(source, source / "probe", ROOT / "scripts/hos")
            profile_dir = source / "profiles"
            profile_dir.mkdir()
            for arm, mode in (("q8-mtp", "mtp"), ("q8", "dflash2")):
                (profile_dir / (arm + ".env")).write_text("\n".join(f"{key}={value}" for key, value in
                    dict(PROBE.PROFILE, GUFO_SPECULATIVE=mode, GUFO_MODEL_REL=arm,
                         GUFO_MODEL_DIR='"$HOME/.local/share/hos/models"', GUFO_DRAFT_REL="fixture",
                         GUFO_IMAGE="fixture").items()))
            with self.assertRaisesRegex(ValueError, "differ beyond speculation"):
                PROBE.profiles(source)


def control_frames(prompt_tokens, *, content="def select_route(index, route):", generated=256,
                   finish="length", reasoning=None):
    choice = {"index": 0, "delta": {"content": content, "reasoning_content": reasoning}, "finish_reason": finish}
    event = {"choices": [choice], "timings": {"predicted_ms": 2560, "predicted_n": generated, "unused": 123},
             "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": generated,
                       "total_tokens": prompt_tokens + generated, "prompt_tokens_details": {"cached_tokens": 0}}}
    return b"data: " + json.dumps(event).encode() + b"\n\ndata: [DONE]\n\n"


def artificial_render_count(body):
    user_content = json.loads(body)["messages"][1]["content"]
    return 64 + 16 * user_content.count('"route_')


class GreedyControlTests(unittest.TestCase):
    def test_control_reuses_exact_request_and_refuses_render_count_drift(self):
        with tempfile.TemporaryDirectory() as temp:
            frozen_path = Path(temp) / "greedy-input.json"
            first, identity = PROBE.greedy_request(frozen_path, artificial_render_count)
            second, repeated = PROBE.greedy_request(frozen_path, artificial_render_count)
            self.assertEqual((second, repeated), (first, identity))
            self.assertTrue(PROBE.GREEDY_RANGE[0] <= identity["rendered_prompt_tokens"] <= PROBE.GREEDY_RANGE[1])
            self.assertEqual(identity["request_sha256"], hashlib.sha256(first).hexdigest())
            request = json.loads(first)
            self.assertEqual((request["temperature"], request["reasoning_effort"], request["seed"],
                              request["max_completion_tokens"]), (0, "none", 309, 256))
            with self.assertRaisesRegex(ValueError, "rendered size differs"):
                PROBE.greedy_request(frozen_path, lambda body: artificial_render_count(body) + 1)

    def test_completion_requires_exact_token_cap_prompt_size_and_thinking_off(self):
        transport = PROBE.load_script("control_test_transport", ROOT / "docs/bench/gufo-token-count.py")
        transport.PROBE_OUTPUT = PROBE.GREEDY_LIMIT
        for label, kwargs, expected_prompt in (
                ("wrong_render", {}, 8191), ("early_stop", {"generated": 247, "finish": "stop"}, 8192),
                ("thinking", {"reasoning": "unexpected"}, 8192)):
            with self.subTest(case=label):
                result = PROBE.greedy_stream(transport, control_frames(8192, **kwargs), expected_prompt)
                self.assertFalse(result["passed_completion"])
        with self.assertRaisesRegex(transport.ProbeFailure, "truncated_stream"):
            PROBE.greedy_stream(transport, control_frames(8192).removesuffix(b"data: [DONE]\n\n"), 8192)

    def test_actual_loopback_count_and_generation_keep_the_shared_control(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.path, body))
                rendered = artificial_render_count(body)
                if self.path.endswith("/input_tokens"):
                    response = json.dumps({"object": "response.input_tokens", "input_tokens": rendered}).encode()
                    content_type = "application/json"
                else:
                    self.assert_route()
                    response = control_frames(rendered)
                    content_type = "text/event-stream"
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def assert_route(self):
                if self.path != "/v1/chat/completions":
                    raise AssertionError(self.path)

        with tempfile.TemporaryDirectory() as temp, HTTPServer(("127.0.0.1", 0), Handler) as server:
            root = Path(temp)
            (root / "gufo-token-count.py").write_bytes((ROOT / "docs/bench/gufo-token-count.py").read_bytes())
            host = SimpleNamespace(PORTS={"gpu": server.server_port}, gufo_service_epoch=lambda: ("active", "epoch"),
                                   gufo_probe=lambda path: (404, None))
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            try:
                refused = PROBE.run_greedy(root, host, "old-epoch")
                self.assertEqual(refused, {"passed_completion": False, "error": "agent_provider_epoch_changed"})
                self.assertFalse(seen)
                rows = (PROBE.run_greedy(root, host, "epoch"), PROBE.run_greedy(root, host, "epoch"))
            finally:
                server.shutdown()
                thread.join()
        generations = [body for path, body in seen if path == "/v1/chat/completions"]
        self.assertEqual(len(generations), 2)
        self.assertEqual(generations[0], generations[1])
        self.assertTrue(all(row["passed_completion"] for row in rows))
        self.assertEqual(rows[0]["output_sha256"], rows[1]["output_sha256"])
        self.assertEqual(rows[0]["native_timings"], {"predicted_ms": 2560, "predicted_n": 256})
