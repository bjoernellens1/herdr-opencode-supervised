from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import runpy
import threading
import time
import unittest


FIXTURE = Path(__file__).resolve().parents[1] / "docs" / "bench" / "gufo-token-count.py"
BENCH = runpy.run_path(str(FIXTURE))
COUNT = BENCH["COUNT_ROUTE"]
CHAT = BENCH["CHAT_ROUTE"]


def json_reply(data):
    return 200, "application/json", json.dumps(data).encode()


def count_reply(tokens):
    return json_reply({"object": "response.input_tokens", "input_tokens": tokens})


def stream_reply(prompt=123, output=2, cached=0, done=True, usage=True, **extra):
    counts = {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output,
              "prompt_tokens_details": {"cached_tokens": cached}, **extra}
    complete = b'data: {"choices":[{"delta":{"content":"ready"}}]}\n\n'
    if usage:
        complete += b"data: " + json.dumps({"choices": [], "usage": counts}).encode() + b"\n\n"
    if done:
        complete += b"data: [DONE]\n\n"
    return 200, "text/event-stream", complete


class FixtureBackend(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests.append((self.path, body))
        status, content_type, response = self.server.replies[self.path]
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        if self.server.body_delay:
            time.sleep(self.server.body_delay)
        try:
            self.wfile.write(response)
        except BrokenPipeError:
            pass


class RenderedCount(unittest.TestCase):
    def setUp(self):
        self.backend = ThreadingHTTPServer(("127.0.0.1", 0), FixtureBackend)
        self.backend.requests = []
        self.backend.replies = {COUNT: count_reply(123), CHAT: stream_reply(cached=117)}
        self.backend.body_delay = 0
        thread = threading.Thread(target=self.backend.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(self.backend.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.backend.shutdown)

    def pair(self, context=200, reserve=32):
        payload = BENCH["fixture_cases"]("fixture-model", "medium")["tool_history"]
        return BENCH["qualify"]("tool_history", payload, self.backend.server_port, context, reserve, 2)

    def test_identical_rendered_requests_including_tools_and_history(self):
        with redirect_stdout(io.StringIO()) as capture:
            result = BENCH["main"](["--port", str(self.backend.server_port), "--context", "200",
                                    "--generation-reserve", "32"])
        self.assertEqual(result, 0)
        data = json.loads(capture.getvalue())
        self.assertTrue(data["passed"])
        requests = self.backend.requests
        self.assertEqual(len(requests), 8)
        for (count_path, count_body), (chat_path, chat_body) in zip(requests[::2], requests[1::2]):
            self.assertEqual((count_path, chat_path), (COUNT, CHAT))
            self.assertEqual(count_body, chat_body)
        payloads = [json.loads(body) for _, body in requests[::2]]
        self.assertEqual(payloads[0]["messages"], payloads[1]["messages"])
        self.assertTrue(payloads[1]["tools"])
        self.assertEqual(payloads[2]["messages"][-1]["role"], "tool")
        self.assertTrue(payloads[2]["messages"][-2]["tool_calls"])
        self.assertEqual(payloads[3]["response_format"]["type"], "json_schema")
        self.assertTrue(all(row["input_tokens"] == row["prompt_tokens"] == 123 and row["cached_tokens"] == 117
                            for row in data["cases"]))

    def test_count_route_http_errors_never_generate_or_expose_error_body(self):
        for status in (400, 404, 413, 429, 501, 503):
            with self.subTest(status=status):
                self.backend.requests.clear()
                self.backend.replies[COUNT] = (status, "application/json", b'{"error":"private body"}')
                row = self.pair()
                self.assertEqual(row["status"], "unsupported_count" if status == 501 else "http_error")
                self.assertEqual(row["http_status"], status)
                self.assertNotIn("private", json.dumps(row))
                self.assertEqual([path for path, _ in self.backend.requests], [COUNT])

    def test_malformed_count_never_generates(self):
        responses = [
            count_reply(True), count_reply(-1), count_reply(3.0),
            json_reply({"object": "wrong", "input_tokens": 12}),
            (200, "application/json", b'{"object":"response.input_tokens","input_tokens":123,"input_tokens":999}'),
        ]
        for response in responses:
            with self.subTest(response=response):
                self.backend.requests.clear()
                self.backend.replies[COUNT] = response
                self.assertEqual(self.pair()["status"], "malformed_telemetry")
                self.assertEqual(len(self.backend.requests), 1)

    def test_count_mismatch_uses_total_prompt_usage_not_cache_delta(self):
        self.backend.replies[CHAT] = stream_reply(prompt=124, cached=1)
        row = self.pair()
        self.assertEqual((row["status"], row["prompt_delta"], row["prompt_tokens"]), ("count_mismatch", 1, 124))

    def test_context_headroom_prevents_generation_and_accepts_exact_boundary(self):
        over = self.pair(context=154, reserve=32)
        self.assertEqual(over["status"], "insufficient_headroom")
        self.assertEqual(over["remaining_context_tokens"], 31)
        self.assertEqual(len(self.backend.requests), 1)
        outside = self.pair(context=120, reserve=32)
        self.assertEqual(outside["status"], "insufficient_headroom")
        self.assertEqual(outside["remaining_context_tokens"], -3)
        self.assertEqual(len(self.backend.requests), 2)
        edge = self.pair(context=155, reserve=32)
        self.assertEqual(edge["status"], "match")
        self.assertEqual(edge["remaining_context_tokens"], 32)

    def test_response_boundary_never_accepts_incomplete_or_invalid_usage(self):
        responses = [
            (stream_reply(done=False), "truncated_stream"),
            (stream_reply(usage=False), "missing_usage"),
            (stream_reply(cached=124), "malformed_telemetry"),
            (stream_reply(total_tokens=921), "malformed_telemetry"),
            (stream_reply(output=17), "malformed_telemetry"),
            ((200, "text/event-stream", b'data: {"error":{"message":"private"}}\n\n'), "stream_error"),
            ((200, "application/json", b'{}'), "wrong_content_type"),
        ]
        for response, expected in responses:
            with self.subTest(expected=expected):
                self.backend.replies[CHAT] = response
                row = self.pair()
                self.assertEqual(row["status"], expected)
                self.assertNotIn("private", json.dumps(row))

    def test_response_and_request_budgets_are_bounded(self):
        self.backend.replies[COUNT] = (200, "application/json", b"x" * (BENCH["MAX_RESPONSE"] + 1))
        self.assertEqual(self.pair()["status"], "response_too_large")
        with self.assertRaisesRegex(BENCH["ProbeFailure"], "request_too_large"):
            BENCH["post"](self.backend.server_port, COUNT, b"x" * (BENCH["MAX_REQUEST"] + 1), 2)
        self.assertEqual([path for path, _ in self.backend.requests], [COUNT])

    def test_slow_response_is_bounded(self):
        self.backend.body_delay = 0.5
        started = time.monotonic()
        with self.assertRaisesRegex(BENCH["ProbeFailure"], "transport_error"):
            BENCH["post"](self.backend.server_port, COUNT, b"{}", 0.1)
        self.assertLess(time.monotonic() - started, 1)
