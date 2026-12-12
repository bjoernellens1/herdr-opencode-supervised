"""CPU controls for hardware-backed Agent Chat fixture stream evidence."""

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


with patch.object(sys, "path", [str(Path(__file__).parent / "fixtures"), *sys.path]):
    from private_hos_managed_chat import LIVE_PROMPT, LiveUpstream


DELTA = b'data: {"choices":[{"delta":{"content":"1"},"finish_reason":null}]}\n\n'
FINISH = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
DONE = b"data: [DONE]\n\n"


class FixtureStreamEvidence(unittest.TestCase):
    def relay_lines(self, body, break_at):
        state = SimpleNamespace(admitted=threading.Event(), disconnected=threading.Event(),
                                primary_started_ns=None, primary_disconnected_ns=None, unexpected=[])
        sent = []

        def write(line):
            if len(sent) == break_at:
                raise BrokenPipeError
            sent.append(line)

        handler = object.__new__(LiveUpstream)
        handler.server = state
        handler.wfile = SimpleNamespace(write=write, flush=lambda: None)
        handler.forward_stream(io.BytesIO(body), primary=True)
        return state

    def test_partial_content_then_disconnect(self):
        result = self.relay_lines(DELTA * 2, break_at=2)
        self.assertTrue(result.admitted.is_set())
        self.assertTrue(result.disconnected.is_set())
        self.assertLess(result.primary_started_ns, result.primary_disconnected_ns)
        self.assertEqual(result.unexpected, [])

    def test_natural_completion_is_never_an_interrupt(self):
        for break_at in (2, None):
            with self.subTest(break_at=break_at):
                result = self.relay_lines(DELTA + FINISH + DONE, break_at)
                self.assertTrue(result.admitted.is_set())
                self.assertFalse(result.disconnected.is_set())
                self.assertIsNone(result.primary_disconnected_ns)

    def test_break_before_output_is_not_admitted(self):
        result = self.relay_lines(DELTA, break_at=0)
        self.assertFalse(result.admitted.is_set())
        self.assertFalse(result.disconnected.is_set())

    def start_server(self, server):
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .03}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)

    def test_unix_route_only_forwards_exact_payload_without_authorization(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = str(Path(temporary.name) / "host.sock")
        observed = []

        class FakeGufo(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                observed.append((self.path, self.headers.get("Authorization"),
                                 self.headers.get("x-opencode-session-id"),
                                 json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(DELTA + FINISH + DONE)

        self.start_server(socketserver.UnixStreamServer(path, FakeGufo))
        server = ThreadingHTTPServer(("127.0.0.1", 0), LiveUpstream)
        server.model = "hos-qwen4"
        server.prompt = LIVE_PROMPT
        server.unix_upstream = path
        server.request_lock = threading.Lock()
        server.requests, server.unexpected = [], []
        server.admitted, server.disconnected = threading.Event(), threading.Event()
        self.start_server(server)

        payload = {"model": server.model, "stream": True, "messages": [{"role": "user", "content": LIVE_PROMPT}]}
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        self.addCleanup(connection.close)
        headers = {"Authorization": "Bearer fixture-only", "X-Opencode-Session-Id": "ses_test",
                   "Content-Type": "application/json"}
        title = dict(payload, messages=[{"role": "user", "content": f"Make a title for this prompt: {LIVE_PROMPT}"}])
        connection.request("POST", "/v1/chat/completions", json.dumps(title), headers)
        with connection.getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertIn(b"Private managed Chat", response.read())
        self.assertEqual(observed, [])
        self.assertFalse(server.admitted.is_set())
        connection.request("POST", "/v1/chat/completions", json.dumps(payload), headers)
        with connection.getresponse() as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), DELTA + FINISH + DONE)
        self.assertEqual(observed, [("/v1/chat/completions", None, "ses_test", payload)])
        self.assertEqual(server.requests, [("title", "ses_test"), ("primary", "ses_test")])
        self.assertTrue(server.admitted.is_set())
        self.assertFalse(server.disconnected.is_set())
        payload["model"] = "other"
        connection.request("POST", "/v1/chat/completions", json.dumps(payload), headers)
        with connection.getresponse() as response:
            self.assertEqual(response.status, 400)
            response.read()
        self.assertEqual(len(observed), 1)


if __name__ == "__main__":
    unittest.main()
