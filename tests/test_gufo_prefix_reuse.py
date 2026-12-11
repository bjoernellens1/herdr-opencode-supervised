from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import runpy
import threading
import unittest


FIXTURE = Path(__file__).resolve().parents[1] / "docs" / "bench" / "gufo-prefix-reuse.py"
BENCH = runpy.run_path(str(FIXTURE))
FAIL = BENCH["FAIL"]
MISSING = object()


def stream(cache, prompt, *, terminal=MISSING, cached_usage=None, total=100, done=True, ttft=None):
    observed = {}
    if cache is not None:
        observed["cache_n"] = cache
    if prompt is not None:
        observed["prompt_n"] = prompt
    finish = {"choices": [{"index": 0, "finish_reason": "stop", "delta": {}}]}
    if terminal is not MISSING:
        finish["timings"] = terminal
    usage = {"prompt_tokens": total, "completion_tokens": 2, "total_tokens": total + 2}
    if cached_usage is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": cached_usage}
    if ttft is not None:
        usage["gufo"] = {"ttft_ms": ttft}
    frames = [{"choices": [{"delta": {"content": "private generated text"}}],
               "timings": {"cache_n": 999, "prompt_n": 999}}, finish,
              {"choices": [], "usage": usage, "timings": observed}]
    body = b"".join(b"data: " + json.dumps(frame).encode() + b"\n\n" for frame in frames)
    return body + (b"data: [DONE]\n\n" if done else b"")


class FixtureBackend(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append((self.client_address[0], self.path, raw, self.headers.get("X-Forwarded-For")))
        if self.path == "/v1/chat/completions/input_tokens":
            body = json.dumps({"object": "response.input_tokens", "input_tokens": self.server.count}).encode()
            content_type = "application/json"
        else:
            body = self.server.replies[self.server.generation_calls]
            self.server.generation_calls += 1
            content_type = "text/event-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class PrefixQualification(unittest.TestCase):
    def setUp(self):
        self.backend = ThreadingHTTPServer(("127.0.0.1", 0), FixtureBackend)
        self.backend.requests = []
        self.backend.generation_calls = 0
        self.backend.count = 100
        measurements = [(0, 100), (93, 7), (95, 5), (86, 14), (94, 6), (50, 50),
                        (97, 3), (10, 90), (97, 3), (0, 100), (97, 3), (92, 8)]
        self.backend.replies = [stream(cache, prompt, terminal={"cache_n": cache, "prompt_n": prompt},
                                       cached_usage=cache) for cache, prompt in measurements]
        thread = threading.Thread(target=self.backend.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(self.backend.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.backend.shutdown)

    def qualify(self, expected, *args):
        with redirect_stdout(io.StringIO()) as capture:
            status = BENCH["main"](["--port", str(self.backend.server_port), "--run-id", "fixture-001", *args])
        self.assertEqual(status, expected)
        self.assertNotIn("private generated text", capture.getvalue())
        return json.loads(capture.getvalue())

    def test_exact_replay_and_cross_client_order_with_single_field_variants(self):
        result = self.qualify(0)
        self.assertTrue(all(result["gates"].values()))
        requests = self.backend.requests
        self.assertEqual(len(requests), 12)
        self.assertTrue(all(route == "/v1/chat/completions" and forwarded is None
                            for _, route, _, forwarded in requests))
        self.assertEqual([peer for peer, _, _, _ in requests], ["127.0.0.2"] * 3 + ["127.0.0.3"] + ["127.0.0.2"] * 8)
        self.assertEqual(requests[1][2], requests[2][2])
        cold, prime, _, cross, *variants = [json.loads(raw) for _, _, raw, _ in requests]
        self.assertEqual(cold, {**prime, "cache_prompt": False})
        self.assertEqual(cross["messages"][:-1], prime["messages"][:-1])
        self.assertNotEqual(cross["messages"][-1], prime["messages"][-1])
        self.assertTrue(all(not json.loads(req[2])["cache_persist"] for req in requests))
        for field, before, change in zip(("tools", "response_format", "messages", "reasoning_effort"),
                                         variants[::2], variants[1::2]):
            self.assertEqual(before, prime)
            self.assertEqual({key for key, value in before.items() if change[key] != value}, {field})
        self.assertEqual([row["cache_n_delta"] for row in result["comparisons"]], [95, 86, -44, -87, -97, -5])

    def test_missing_native_counters_are_distinct_from_zero_and_usage(self):
        self.backend.replies[0] = stream(0, None, cached_usage=0)
        result = self.qualify(1)
        self.assertEqual(len(self.backend.requests), 1)
        self.assertEqual(result["cases"][0]["cache_n"], 0)
        self.assertIsNone(result["cases"][0]["prompt_n"])
        self.assertEqual(result["cases"][0]["status"], "missing_timings")
        self.assertIsNone(result["gates"]["cold_bypass"])
        self.assertIsNone(result["comparisons"][0]["cache_n_delta"])

    def test_malformed_and_conflicting_terminal_counters_and_truncation(self):
        parse = BENCH["read_native_timings"]
        for response, code in (
            (stream(77, 23, terminal={"cache_n": 80}), "conflicting_timings"),
            (stream(77, 23, cached_usage=4), "conflicting_timings"),
            (stream(101, 0), "conflicting_timings"),
            (stream(False, 100), "malformed_telemetry"),
            (stream(0, 100, terminal=[]), "malformed_timings"),
            (stream(0, 100, done=False), "truncated_stream"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(FAIL, code):
                parse(response)
        replayed_work = parse(stream(77, 24))
        self.assertEqual((replayed_work["prompt_n"], replayed_work["accounting_delta"]), (24, 1))

    def test_measured_cross_prefix_miss_fails_without_fabricated_reuse(self):
        self.backend.replies[3] = stream(0, 100, cached_usage=0)
        result = self.qualify(1)
        self.assertTrue(result["gates"]["complete_measurements"])
        self.assertFalse(result["gates"]["cross_client_prefix_reuse"])
        self.assertEqual(result["cases"][3]["cache_n"], 0)

    def test_native_count_reuses_exact_body_and_limits_to_core_controls(self):
        self.backend.replies[0] = stream(0, 100, cached_usage=0, ttft=22.3)
        result = self.qualify(0, "--counted", "--core-only")
        count = [body for _, path, body, _ in self.backend.requests if path.endswith("/input_tokens")]
        chat = [body for _, path, body, _ in self.backend.requests if path.endswith("/completions")]
        self.assertEqual(len(chat), 4)
        self.assertEqual(count, [chat[0], chat[1], chat[3]])
        self.assertEqual(chat[1], chat[2])
        self.assertEqual([row["rendered_input_tokens"] for row in result["cases"]], [100] * 4)
        self.assertEqual(result["cases"][0]["native_ttft_ms"], 22.3)
        self.assertIsNone(result["cases"][1]["native_ttft_ms"])

    def test_count_mismatch_stops_before_warm_replay(self):
        self.backend.count = 101
        result = self.qualify(1, "--counted", "--core-only")
        self.assertEqual(self.backend.generation_calls, 1)
        self.assertEqual(result["cases"][0]["status"], "rendered_count_mismatch")
