"""Concurrent CPU-only tests of production gateway request and lease ownership."""
from concurrent.futures import ThreadPoolExecutor
import contextlib
from hashlib import sha256
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import queue
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_gateway_watchdog import gw


PROMPTS = {name: f"HOS synthetic lifecycle client {name}." for name in ("slow", "survivor", "probe")}
PI_TEST_PACKAGE = os.environ.get("HOS_TEST_PI_PACKAGE")
PI_SESSION = "019b0000-00ab-7000-8000-0123456789ab"


def event(delta):
    return b"data: " + json.dumps({"choices": [{"delta": delta}]}).encode() + b"\n\n"


TERMINAL = b'data: {"choices":[{"index":0,"finish_reason":"stop","delta":{}}]}\n\n'
USAGE = b'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":9,"total_tokens":21}}\n\n'
DONE = b"data: [DONE]\n\n"


class ModelFixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompt = next(row["content"] for row in reversed(request["messages"]) if row["role"] == "user")
        if isinstance(prompt, list):
            prompt = "".join(part["text"] for part in prompt if part["type"] == "text")
        script = self.server.scripts[prompt]
        with self.server.receipts_lock:
            self.server.receipts.append(prompt)
            self.server.request_headers[prompt] = dict(self.headers.items())
        script.received.set()
        chunked = True
        try:
            while True:
                command = script.steps.get(timeout=5)
                if command == "drop":
                    self.close_connection = True
                    return
                if command == "await_peer_close":
                    self.connection.settimeout(4)
                    if self.rfile.read(1) == b"":
                        script.peer_closed.set()
                    self.close_connection = True
                    return
                if command == "headers":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    continue
                if command == "close-delimited-headers":
                    chunked = False
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    continue
                if isinstance(command, int):
                    chunked = False
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(command))
                    self.end_headers()
                    continue
                if command == "finish":
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    return
                if isinstance(command, tuple):
                    raw, = command
                    self.wfile.write(raw)
                    self.wfile.flush()
                    self.close_connection = True
                    return
                self.wfile.write(b"%x\r\n" % len(command) + command + b"\r\n" if chunked else command)
                self.wfile.flush()
        except (OSError, queue.Empty):
            self.close_connection = True
        finally:
            script.done.set()


class Script:
    def __init__(self):
        self.steps = queue.Queue()
        self.received = threading.Event()
        self.done = threading.Event()
        self.peer_closed = threading.Event()

    def feed(self, *steps):
        for step in steps:
            self.steps.put(step)


@contextlib.contextmanager
def running_server(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=2)


def reservation_command(root):
    """A harmless foreground child records the actual inherited lock descriptors."""
    script = """import json, os, sys
from pathlib import Path

root = Path(sys.argv[1])
inherited = []
for fd in Path("/proc/self/fd").iterdir():
    try:
        target = Path(os.readlink(fd))
    except FileNotFoundError:
        continue
    if target.parent == root and target.suffix == ".lock":
        inherited.append(target.stem)
(root / "child-locks.json").write_text(json.dumps(sorted(inherited)))
"""
    return ["--", sys.executable, "-B", "-c", script, str(root)]


class LifecycleFixture:
    def __init__(self, stack, root, watchdog_enabled=True):
        self.hos = gw.load_hos()
        self.hos.STATE = root / "runtime"
        self.hos.CONFIG = root / "config"
        self.hos.METRICS = root / "metrics.jsonl"
        self.hos.host_env = lambda: {}
        self.hos.mem_available_gib = lambda: 100.0
        self.hos.require_local_gpu_model = lambda: None
        self.service_state = "inactive"
        self.service_actions = []
        self.hos.ctl = self.control
        self.hos.stop = self.stop
        self.hos.ready = self.ready
        self.hos.port_open = lambda backend: backend == "gpu" and self.service_state == "active"
        self.elapsed = 0.0
        self.awaiting_readiness = threading.Event()
        self.allow_ready = threading.Event()
        self.scripts = {name: Script() for name in PROMPTS}
        upstream = stack.enter_context(running_server(ModelFixture))
        upstream.scripts = {PROMPTS[name]: script for name, script in self.scripts.items()}
        upstream.receipts = self.receipts = []
        upstream.request_headers = self.request_headers = {}
        upstream.receipts_lock = threading.Lock()
        self.hos.PORTS = {"gpu": upstream.server_port}
        self.lane = gw.Lane(self.hos, "gpu", clock=lambda: self.elapsed)
        deadlines = {"first_output": 5.0, "idle_output": 4.0, "total": 30.0} if watchdog_enabled else None
        handler = type("SharedGatewayFixture", (gw.Handler,), {"lane": self.lane, "watchdog_config": deadlines})
        watchdog = gw.RequestWatchdog
        stack.enter_context(patch.object(gw, "RequestWatchdog", side_effect=lambda *args: watchdog(
            *args, clock=lambda: self.elapsed, poll=0.01,
        )))
        self.proxy = stack.enter_context(running_server(handler))
        self.hos.GATEWAY_PORTS = {"gpu": self.proxy.server_port}
        stack.callback(self.close_scripts)

    def control(self, command, *_args, **_kwargs):
        if command == "start":
            self.service_actions.append("start")
            self.service_state = "activating"
        if command not in ("show", "start"):
            raise AssertionError(f"unexpected model control call: {command}")
        return SimpleNamespace(stdout=self.service_state)

    def stop(self, backend):
        self.service_actions.append(("stop", backend))
        if backend == "gpu":
            self.service_state = "inactive"

    def ready(self, backend, _model=None):
        if backend != "gpu":
            raise AssertionError("unexpected backend readiness")
        self.awaiting_readiness.set()
        if not self.allow_ready.wait(timeout=5):
            raise RuntimeError("fixture readiness gate did not open")
        self.service_state = "active"

    def close_scripts(self):
        self.allow_ready.set()
        for script in self.scripts.values():
            script.feed("drop")
        for script in self.scripts.values():
            if script.received.is_set():
                script.done.wait(timeout=2)
        with self.lane.mutex:
            if self.lane.held:
                self.lane._release()

    def request(self, stack, name, *, path="/v1/chat/completions", headers=None, **options):
        connection = stack.enter_context(contextlib.closing(
            http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=4),
        ))
        body = json.dumps({"model": "hos-qwen4", "stream": True, **options,
                           "messages": [{"role": "user", "content": PROMPTS[name]}]})
        connection.request("POST", path, body=body, headers={"Content-Type": "application/json", **(headers or {})})
        return connection

    def metrics(self):
        path = self.hos.METRICS
        return [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []


class SharedLifecycle(unittest.TestCase):
    @contextlib.contextmanager
    def fixture(self, watchdog_enabled=True):
        with tempfile.TemporaryDirectory() as root, contextlib.ExitStack() as stack:
            yield LifecycleFixture(stack, Path(root), watchdog_enabled), stack

    def wait_for(self, condition, message):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail(message)

    def read_frame(self, response):
        first = response.readline()
        while first == b"\n":
            first = response.readline()
        self.assertTrue(first.startswith(b"data: "), first)
        return json.loads(first[6:])

    def register_pi(self, fixture, stack, checkout=None, *, context=None):
        hos = fixture.hos
        invocation = {"unit": ["a" * 32, os.getpid(), hos.proc_start(os.getpid()), "/private/hos-gpu.service"],
                      "gufo": ["b" * 64, os.getpid(), hos.proc_start(os.getpid()), "/private/gufo"]}
        hos.pi_shared_gpu_profile = lambda: invocation
        hos.pi_shared_gpu_identity = lambda: invocation
        fixture.allow_ready.set()
        fixture.lane.end(fixture.lane.begin(hos.MODELS["gpu"]))
        owner = hos.pi_shared_owner()
        self.assertEqual(owner, {"lease": fixture.lane.pi_epoch, **invocation})
        checkout = checkout or hos.STATE.parent
        info = checkout.stat()
        token = "d" * 32
        pin = {"owner": owner, "token": token, "worktree": str(checkout), "checkout": [info.st_dev, info.st_ino]}
        if context is not None:
            pin["context"] = context
        name = hos.shared_attach("gpu", SimpleNamespace(name="pi"), hos.MODELS["gpu"], pi_pin=pin)
        stack.callback(hos.shared_unregister, name, token=token)
        return dict(zip(gw.PI_SHARED_HEADERS, (name, token)))

    def test_scoped_pi_q8_requires_a_matching_registration_context(self):
        for context in (None, 262144):
            with self.subTest(context=context), self.fixture() as (fixture, stack):
                fixture.hos.host_env = lambda: {"HOS_GPU_CONTEXT": "262144"}
                headers = self.register_pi(fixture, stack, context=context)
                if context is not None:
                    fixture.scripts["slow"].feed("headers", TERMINAL + USAGE + DONE, "finish")
                with fixture.request(stack, "slow", path=gw.PI_SHARED_CHAT, headers=headers).getresponse() as response:
                    self.assertEqual(response.status, 200 if context is not None else 503)
                    if context is None:
                        self.assertIn(b"registered context changed", response.read())
                    else:
                        self.assertEqual(response.read(), TERMINAL + USAGE + DONE)
                self.assertEqual(fixture.receipts, [] if context is None else [PROMPTS["slow"]])

    def test_scoped_pi_never_starts_a_cold_or_external_owner_lane(self):
        with self.fixture() as (fixture, stack), contextlib.ExitStack() as owner:
            for external in (False, True):
                with self.subTest(external=external):
                    if external:
                        fixture.hos.acquire(owner, ["gpu", "agent-gpu"])
                        fixture.service_state = "active"
                    with fixture.request(stack, "probe", path=gw.PI_SHARED_CHAT,
                                         headers=dict(zip(gw.PI_SHARED_HEADERS, ("pi", "d" * 32)))).getresponse() as refused:
                        self.assertEqual(refused.status, 503)
                        refused.read()
                    self.assertFalse(fixture.lane.held)
                    self.assertEqual(fixture.receipts, [])
                    self.assertEqual(fixture.service_actions, [])

    def test_scoped_pi_refuses_stale_registration_and_changed_connected_invocation(self):
        with self.fixture() as (fixture, stack):
            headers = self.register_pi(fixture, stack)
            baseline = fixture.service_actions.copy()
            original = fixture.hos.pi_shared_gpu_identity()
            for key, identity in (("unit", "c" * 32), ("gufo", "c" * 64)):
                with self.subTest(changed=key):
                    changed = dict(original, **{key: [identity, *original[key][1:]]})
                    fixture.hos.pi_shared_gpu_identity = lambda: changed
                    with fixture.request(stack, "probe", path=gw.PI_SHARED_CHAT, headers=headers).getresponse() as refused:
                        self.assertEqual(refused.status, 503)
                        self.assertIn(b"owner changed before request forwarding", refused.read())
            fixture.hos.shared_unregister("pi", token="d" * 32)
            with fixture.request(stack, "probe", path=gw.PI_SHARED_CHAT, headers=headers).getresponse() as stale:
                self.assertEqual(stale.status, 503)
                self.assertIn(b"registration is absent or stale", stale.read())
            self.assertEqual(fixture.service_actions, baseline)
            self.assertEqual(fixture.receipts, [])

    def test_scoped_pi_close_delimited_stream_requires_complete_done_event(self):
        with self.fixture(watchdog_enabled=False) as (fixture, stack):
            headers = self.register_pi(fixture, stack)
            baseline = fixture.service_actions.copy()
            slow = fixture.scripts["slow"]
            terminal = b'\xef\xbb\xbfdata: {"choices":[\ndata: {"finish_reason":"stop"}]}\n\n'
            slow.feed("close-delimited-headers", event({"content": "partial turn"}))
            with fixture.request(stack, "slow", path=gw.PI_SHARED_CHAT, headers=headers).getresponse() as interrupted:
                self.assertEqual(interrupted.status, 200)
                self.assertEqual(interrupted.read(len(event({"content": "partial turn"}))), event({"content": "partial turn"}))
                slow.feed(terminal, b"data: [DONE]\n", "drop")
                with self.assertRaises(http.client.IncompleteRead) as failure:
                    interrupted.read()
                self.assertNotIn(b"finish_reason", failure.exception.partial)
            self.wait_for(lambda: fixture.lane.status()["active"] == 0, "interrupted Pi stream did not drain")
            self.assertTrue(fixture.lane.held)
            self.assertFalse(fixture.hos.METRICS.exists())
            self.assertEqual(fixture.receipts, [PROMPTS["slow"]])

            survivor = fixture.scripts["survivor"]
            survivor.feed("close-delimited-headers", event({"content": "new turn"}), terminal,
                          b"data: [DO", b"NE]\r\n", b"\r\n", "drop")
            with fixture.request(stack, "survivor", path=gw.PI_SHARED_CHAT, headers=headers).getresponse() as completed:
                self.assertEqual(completed.status, 200)
                data = completed.read()
                self.assertIn(terminal, data)
                self.assertIn(b"[DONE]", data)
            self.wait_for(lambda: fixture.lane.status()["active"] == 0, "completed Pi stream did not drain")
            self.assertEqual(fixture.service_actions, baseline)
            self.assertEqual(fixture.receipts, [PROMPTS["slow"], PROMPTS["survivor"]])

    def test_scoped_pi_completion_filter_bounds_unclassified_and_terminal_events(self):
        stream = gw.PiSSEStream()
        stream.MAX_EVENT = 128
        with self.assertRaisesRegex(http.client.HTTPException, "oversized Pi SSE event"):
            stream.feed(b"data: " + b"x" * 128)

        stream = gw.PiSSEStream()
        with self.assertRaisesRegex(http.client.HTTPException, "invalid Pi SSE event"):
            stream.feed(b"data: []\n\n")

        stream = gw.PiSSEStream()
        stream.MAX_EVENT = 128
        self.assertEqual(stream.feed(b'data: {"choices":[{"finish_reason":"stop"}]}\n\n'), b"")
        with self.assertRaisesRegex(http.client.HTTPException, "oversized Pi SSE finish"):
            stream.feed(b": " + b"a" * 90 + b"\n\n")

        for reason in (b"stop", b"length", b"tool_calls", b"content_filter"):
            with self.subTest(reason=reason):
                stream = gw.PiSSEStream()
                terminal = TERMINAL.replace(b"stop", reason) + USAGE + DONE
                self.assertEqual(stream.feed(terminal), b"")
                self.assertEqual(stream.take_finish(), terminal)
                self.assertIsNone(stream.take_finish())

    def test_pi_terminal_events_wait_for_the_whole_upstream_body(self):
        delta = event({"content": "positive-looking answer " * 1000})
        terminal = TERMINAL + USAGE + DONE
        for path in (gw.PI_SHARED_CHAT, gw.PI_MANAGED_CHAT_POST):
            for framing in ("content-length", "chunked"):
                for complete in (False, True):
                    with (self.subTest(path=path, framing=framing, complete=complete),
                          self.fixture(watchdog_enabled=False) as (fixture, stack)):
                        headers = self.register_pi(fixture, stack)
                        headers["X-Session-Id"] = PI_SESSION
                        fixture.hos.pi_chat_gpu_profile = lambda _: ("approved-q4", 131072)
                        fixture.hos.attest_pi_gpu_profile = lambda *_: fixture.hos.pi_shared_gpu_identity()
                        script = fixture.scripts["slow"]
                        length = len(delta) + len(terminal) + (0 if complete else 1)
                        script.feed("headers" if framing == "chunked" else length, delta)
                        with fixture.request(stack, "slow", path=path, headers=headers).getresponse() as response:
                            self.assertEqual(response.status, 200)
                            self.assertEqual(response.read(len(delta)), delta)
                            tail = "finish" if framing == "chunked" and complete else "drop"
                            script.feed(terminal, tail)
                            if complete:
                                self.assertEqual(response.read(), terminal)
                            else:
                                with self.assertRaises(http.client.IncompleteRead) as interrupted:
                                    response.read()
                                self.assertEqual(interrupted.exception.partial, b"")
                        self.wait_for(lambda: fixture.lane.status()["active"] == 0, "Pi gateway request did not drain")
                        self.assertEqual(fixture.receipts, [PROMPTS["slow"]])
                        metrics = fixture.metrics()
                        if complete:
                            row, = metrics
                            self.assertEqual((row["prompt_tokens"], row["completion_tokens"]), (12, 9))
                            self.assertEqual(row["reported_pi_session_sha256"], sha256(PI_SESSION.encode("ascii")).hexdigest())
                            self.assertNotIn("reported_opencode_session_sha256", row)
                            raw = fixture.hos.METRICS.read_text()
                            self.assertNotIn(PI_SESSION, raw)
                            self.assertNotIn(PROMPTS["slow"], raw)
                        else:
                            self.assertEqual(metrics, [])

    def test_pi_session_header_does_not_change_admission_or_ordinary_usage(self):
        with self.fixture(watchdog_enabled=False) as (fixture, stack):
            ignored = {"X-Session-Id": PI_SESSION}
            for path, code in ((gw.PI_SHARED_CHAT, 400), (gw.PI_MANAGED_CHAT_POST + "?near=pi", 404)):
                with self.subTest(path=path):
                    with fixture.request(stack, "probe", path=path, headers=ignored).getresponse() as response:
                        self.assertEqual(response.status, code)
                        response.read()
            self.assertEqual(fixture.metrics(), [])
            self.assertEqual(fixture.receipts, [])
            fixture.allow_ready.set()
            fixture.scripts["slow"].feed("headers", TERMINAL + USAGE + DONE, "finish")
            with fixture.request(stack, "slow", headers=ignored).getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), TERMINAL + USAGE + DONE)
            self.wait_for(lambda: fixture.lane.status()["active"] == 0, "ordinary GPU request did not drain")
            ordinary, = fixture.metrics()
            self.assertEqual((ordinary["prompt_tokens"], ordinary["completion_tokens"]), (12, 9))
            self.assertNotIn("reported_pi_session_sha256", ordinary)
            self.assertNotIn(PI_SESSION, fixture.hos.METRICS.read_text())

    def test_pi_chat_requires_the_pinned_context_before_admission(self):
        with self.fixture(watchdog_enabled=False) as (fixture, stack):
            self.register_pi(fixture, stack)
            fixture.hos.pi_chat_gpu_profile = lambda _: ("approved-q8", 262144)
            attestations = []

            def attest(relative, context):
                attestations.append((relative, context))
                return fixture.hos.pi_shared_gpu_identity()

            fixture.hos.attest_pi_gpu_profile = attest
            with fixture.request(stack, "slow", path=gw.PI_MANAGED_CHAT_POST,
                                 headers={"X-HOS-Pi-Context": "131072"}).getresponse() as response:
                self.assertEqual(response.status, 503)
                self.assertIn(b"context does not match", response.read())
            self.assertEqual(fixture.receipts, [])
            self.assertEqual(attestations, [])
            self.assertEqual(fixture.lane.status()["active"], 0)
            fixture.scripts["slow"].feed("headers", TERMINAL + USAGE + DONE, "finish")
            with fixture.request(stack, "slow", path=gw.PI_MANAGED_CHAT_POST,
                                 headers={"X-HOS-Pi-Context": "262144"}).getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), TERMINAL + USAGE + DONE)
            self.assertEqual(attestations, [("approved-q8", 262144)])
            self.assertEqual(fixture.receipts, [PROMPTS["slow"]])

    def test_scoped_pi_rejects_missing_malformed_and_repeated_terminal_events(self):
        for tail in (DONE, TERMINAL.replace(b'"stop"', b'""') + DONE,
                     TERMINAL.replace(b'"stop"', b"7") + DONE, TERMINAL + DONE + DONE):
            with self.subTest(tail=tail), self.fixture() as (fixture, stack):
                headers = self.register_pi(fixture, stack)
                script = fixture.scripts["slow"]
                script.feed("headers", event({"content": "partial"}))
                with fixture.request(stack, "slow", path=gw.PI_SHARED_CHAT, headers=headers).getresponse() as response:
                    self.assertIn(b"partial", response.read(len(event({"content": "partial"}))))
                    script.feed(tail, "finish")
                    with self.assertRaises(http.client.IncompleteRead) as interrupted:
                        response.read()
                    self.assertEqual(interrupted.exception.partial, b"")
                self.wait_for(lambda: fixture.lane.status()["active"] == 0, "invalid Pi stream did not drain")
                self.assertEqual(fixture.metrics(), [])

    def test_scoped_pi_terminal_requires_complete_chunk_end_and_trailers(self):
        delta = event({"content": "partial"})
        terminal = TERMINAL + USAGE + DONE
        for ending, valid in ((b"\r\n0\r\n\r\n", True), (b"\r\n00;marker=yes\r\nX-Trailer: ok\r\n\r\n", True),
                              (b"\r\n0", False), (b"\r\n0\r\n", False), (b"\r\n0\r\nX-Trailer: partial\r\n", False),
                              (b"\r\n0\n\n", False), (b"\r\n0\r\n\n", False), (b"AB0\r\n\r\n", False)):
            with self.subTest(ending=ending), self.fixture() as (fixture, stack):
                headers = self.register_pi(fixture, stack)
                script = fixture.scripts["slow"]
                script.feed("headers", delta)
                with fixture.request(stack, "slow", path=gw.PI_SHARED_CHAT, headers=headers).getresponse() as response:
                    self.assertEqual(response.read(len(delta)), delta)
                    script.feed((b"%x\r\n" % len(terminal) + terminal + ending,))
                    if valid:
                        self.assertEqual(response.read(), terminal)
                    else:
                        with self.assertRaises(http.client.IncompleteRead) as interrupted:
                            response.read()
                        self.assertEqual(interrupted.exception.partial, b"")
                self.wait_for(lambda: fixture.lane.status()["active"] == 0, "framing test did not drain")
                self.assertEqual(len(fixture.metrics()), int(valid))

    def test_scoped_pi_terminal_events_wait_for_watchdog_and_preserve_upstream_error(self):
        delta = event({"content": "partial"})
        error = b'data: {"error":{"message":"upstream model failure"}}\n\n'
        for expires in (True, False):
            with self.subTest(expires=expires), self.fixture() as (fixture, stack):
                headers = self.register_pi(fixture, stack)
                script = fixture.scripts["slow"]
                script.feed("headers", delta)
                terminal_seen = threading.Event()
                feed = gw.PiSSEStream.feed

                def observed(stream, chunk):
                    result = feed(stream, chunk)
                    if stream.completed:
                        terminal_seen.set()
                    return result

                with (patch.object(gw.PiSSEStream, "feed", observed),
                      fixture.request(stack, "slow", path=gw.PI_SHARED_CHAT, headers=headers).getresponse() as response):
                    self.assertEqual(response.read(len(delta)), delta)
                    if expires:
                        script.feed(TERMINAL + USAGE + DONE)
                        self.assertTrue(terminal_seen.wait(2))
                        fixture.elapsed = 40.0
                    else:
                        script.feed(TERMINAL + USAGE + error + DONE, "finish")
                    with self.assertRaises(http.client.IncompleteRead) as interrupted:
                        response.read()
                    if expires:
                        self.assertIn(b'"phase": "total"', interrupted.exception.partial)
                        self.assertNotIn(DONE, interrupted.exception.partial)
                        self.assertNotIn(TERMINAL, interrupted.exception.partial)
                    else:
                        self.assertEqual(interrupted.exception.partial, error)
                self.wait_for(lambda: fixture.lane.status()["active"] == 0, "failed Pi stream did not drain")
                if expires:
                    self.wait_for(lambda: fixture.metrics(), "Pi watchdog did not record its timeout")
                self.assertEqual([row.get("watchdog_phase") for row in fixture.metrics()], ["total"] if expires else [])

    @unittest.skipUnless(PI_TEST_PACKAGE, "set HOS_TEST_PI_PACKAGE to exercise the pinned local Pi")
    def test_native_pi_refuses_truncated_terminal_and_resumes_through_the_private_gateway(self):
        with patch.object(sys, "path", [str(Path(__file__).parents[1] / "scripts"), *sys.path]):
            import hos_pi_worker as pi

        def packet(delta, reason=None):
            row = {"id": "private-pi", "object": "chat.completion.chunk", "created": 1, "model": pi.MODEL,
                   "choices": [{"index": 0, "finish_reason": reason, "delta": delta}]}
            return f"data: {json.dumps(row)}\n\n".encode()

        with self.fixture(watchdog_enabled=False) as (fixture, stack):
            root = fixture.hos.STATE.parent
            fixture.hos.STATE = root / "runtime/hos"
            stack.enter_context(patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(fixture.hos.STATE.parent)}))
            worktree = root / "worktree"
            worktree.mkdir()
            env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
            git = ("git", "-c", "user.name=HOS fixture", "-c", "user.email=pi@example.invalid")
            subprocess.run([*git, "init", "-q"], cwd=worktree, env=env, check=True, timeout=5)
            subprocess.run([*git, "commit", "--allow-empty", "-qm", "private fixture"],
                           cwd=worktree, env=env, check=True, timeout=5)
            headers = self.register_pi(fixture, stack, worktree)
            leases = fixture.hos.worktree_lock(stack, worktree)
            spec = pi.PiWorkerSpec(worktree, root / "pi-state", Path(PI_TEST_PACKAGE), "explorer",
                                   131072, "off", 256, 4, shared=True)
            registration = tuple(headers[name] for name in gw.PI_SHARED_HEADERS)
            endpoint = (fixture.proxy.server_port, gw.PI_SHARED_CHAT, headers)
            ended = packet({}, "stop") + DONE
            truncated = packet({"content": "truncated answer"}) + ended
            fixture.scripts["slow"].feed(len(truncated) + 1, truncated, "drop")
            reply = packet({"content": "verified private recall"}) + ended
            fixture.scripts["survivor"].feed("headers", reply, "finish")
            with patch.object(pi, "shared_route", return_value=endpoint), tempfile.TemporaryFile() as diagnostics:
                failure = pi.run(spec, PROMPTS["slow"], io.StringIO(), diagnostics, timeout=12,
                                 lease_fds=leases, shared_registration=registration)
                self.assertEqual(failure.status, 1)
                self.assertIsNotNone(failure.session_id)
                original = pi.native_session(spec.state_dir / "sessions", failure.session_id).read_bytes()
                assistants = [row["message"] for row in map(json.loads, original.splitlines())
                              if row.get("type") == "message" and row.get("message", {}).get("role") == "assistant"]
                self.assertEqual([message.get("stopReason") for message in assistants], ["error"])
                output = io.StringIO()
                success = pi.run(spec, PROMPTS["survivor"], output, diagnostics, session_id=failure.session_id,
                                 timeout=12, lease_fds=leases, shared_registration=registration)
            self.assertEqual((success.status, success.session_id), (0, failure.session_id))
            self.assertIn("verified private recall", output.getvalue())
            self.assertEqual(fixture.receipts, [PROMPTS["slow"], PROMPTS["survivor"]])
            self.wait_for(lambda: fixture.lane.status()["active"] == 0, "native Pi relay did not drain")
            completed, = fixture.metrics()
            self.assertEqual(completed["reported_pi_session_sha256"], sha256(success.session_id.encode("ascii")).hexdigest())
            self.assertNotIn(success.session_id, fixture.hos.METRICS.read_text())

    def test_scoped_pi_admitted_stream_drains_before_queued_experiment_without_next_request(self):
        with self.fixture() as (fixture, stack), contextlib.ExitStack() as experiment:
            headers = self.register_pi(fixture, stack)
            baseline = fixture.service_actions.copy()
            slow = fixture.scripts["slow"]
            slow.feed("headers", event({"content": "in flight"}))
            request = fixture.request(stack, "slow", path=gw.PI_SHARED_CHAT, headers=headers)
            self.assertTrue(slow.received.wait(2))
            self.assertTrue(set(fixture.request_headers[PROMPTS["slow"]]).isdisjoint(gw.PI_SHARED_HEADERS))
            fixture.hos.acquire(experiment, ["experiment-gpu"])
            with fixture.request(stack, "probe", path=gw.PI_SHARED_CHAT, headers=headers).getresponse() as blocked:
                self.assertEqual(blocked.status, 503)
                self.assertIn(b"reserved for an experiment", blocked.read())
            self.assertFalse(fixture.lane.reap())
            self.assertEqual(fixture.lane.status()["active"], 1)
            slow.feed(event({"content": "drained"}), TERMINAL, DONE, "finish")
            with request.getresponse() as completed:
                self.assertEqual(completed.status, 200)
                self.assertIn(b"drained", completed.read())
            self.wait_for(lambda: fixture.lane.status()["active"] == 0, "shared Pi stream did not drain")
            self.assertEqual(fixture.service_actions, baseline)
            self.assertEqual(fixture.receipts, [PROMPTS["slow"]])

    def test_prefill_watchdog_cancels_only_its_client_and_reservation_rejects_new_work(self):
        with self.fixture() as (fixture, stack), contextlib.ExitStack() as owner:
            fixture.hos.acquire(owner, ["gpu", "agent-gpu"])
            fixture.service_state = "active"
            stalled_client = fixture.request(stack, "slow")
            other_client = fixture.request(stack, "survivor")
            slow, survivor = (fixture.scripts[name] for name in ("slow", "survivor"))
            self.assertTrue(slow.received.wait(2))
            self.assertTrue(survivor.received.wait(2))
            self.assertEqual(fixture.lane.status()["passthrough_active"], 2)
            slow.feed("headers", b": keepalive during prefill\n\n")
            survivor.feed("headers", b": separate long prefill\n\n")
            stalled = stack.enter_context(stalled_client.getresponse())
            response = stack.enter_context(other_client.getresponse())
            self.assertEqual((stalled.status, response.status), (200, 200))
            self.assertIn(b"keepalive", stalled.readline())
            self.assertIn(b"prefill", response.readline())
            fixture.elapsed = 4.0
            survivor.feed(event({"reasoning_content": "reasoning begins"}))
            self.assertEqual(self.read_frame(response)["choices"][0]["delta"]["reasoning_content"], "reasoning begins")
            fixture.elapsed = 5.5
            with self.assertRaises(http.client.IncompleteRead) as interrupted:
                stalled.read()
            self.assertIn(b'"phase": "first_output"', interrupted.exception.partial)
            self.wait_for(lambda: fixture.lane.status()["passthrough_active"] == 1, "stalled request did not detach")
            self.assertEqual(fixture.hos.gateway_passthrough("gpu"), 1)
            with contextlib.ExitStack() as reservation:
                fixture.hos.acquire(reservation, ["experiment-gpu"])
                probe = fixture.request(stack, "probe").getresponse()
                with probe:
                    self.assertEqual((probe.status, probe.getheader("Retry-After")), (503, "30"))
                    self.assertIn("reserved for an experiment", json.loads(probe.read())["error"]["message"])
                self.assertFalse(fixture.scripts["probe"].received.is_set())
                fixture.elapsed = 7.0
                survivor.feed(event({"tool_calls": [{"function": {"arguments": "{}"}}]}))
                self.assertIn("tool_calls", self.read_frame(response)["choices"][0]["delta"])
                fixture.elapsed = 9.0
                survivor.feed(event({"content": "surviving answer"}), b"data: [DONE]\n\n", "finish")
                self.assertEqual(self.read_frame(response)["choices"][0]["delta"]["content"], "surviving answer")
                self.assertIn(b"[DONE]", response.read())
            self.wait_for(lambda: fixture.lane.status()["passthrough_active"] == 0, "survivor did not finish")
            self.assertCountEqual(fixture.receipts, [PROMPTS["slow"], PROMPTS["survivor"]])
            self.assertEqual(fixture.hos.lease_status("gpu"), "held")
            self.assertFalse(fixture.lane.held)
            self.assertEqual(fixture.service_actions, [])
            self.assertEqual(sum(row.get("watchdog_phase") == "first_output" for row in fixture.metrics()), 1)

    def test_cold_readiness_is_separate_from_request_progress_and_owner_is_retained(self):
        with self.fixture() as (fixture, stack):
            client = fixture.request(stack, "survivor")
            self.assertTrue(fixture.awaiting_readiness.wait(2))
            self.assertEqual(fixture.hos.lease_status("gpu"), "held")
            fixture.elapsed = 10.0
            self.assertEqual(fixture.receipts, [])
            fixture.allow_ready.set()
            survivor = fixture.scripts["survivor"]
            self.assertTrue(survivor.received.wait(2))
            survivor.feed("headers", b": prefill\n\n")
            with client.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertIn(b"prefill", response.readline())
                fixture.elapsed = 14.0
                survivor.feed(event({"content": "cold start completed"}), b"data: [DONE]\n\n", "finish")
                self.assertEqual(self.read_frame(response)["choices"][0]["delta"]["content"], "cold start completed")
                self.assertIn(b"[DONE]", response.read())
            self.wait_for(lambda: fixture.lane.status()["active"] == 0, "gateway-owned request did not finish")
            self.assertTrue(fixture.lane.held)
            self.assertEqual(fixture.service_actions, [("stop", "gpu"), "start"])
            self.assertFalse(any(row.get("watchdog_phase") for row in fixture.metrics()))
            # This fixture created the fake gateway-owned model, so it can
            # reap it after its synthetic idle TTL without an external owner.
            fixture.elapsed = 150.0
            self.assertTrue(fixture.lane.reap())
            self.assertEqual(fixture.hos.lease_status("gpu"), "free")

    def test_native_prefill_extends_opted_in_request_until_first_output(self):
        with self.fixture() as (fixture, stack), contextlib.ExitStack() as owner:
            fixture.hos.acquire(owner, ["gpu", "agent-gpu"])
            fixture.service_state = "active"
            enabled = fixture.request(stack, "survivor", return_progress=True)
            disabled = fixture.request(stack, "slow")
            slow, survivor = (fixture.scripts[name] for name in ("slow", "survivor"))
            self.assertTrue(slow.received.wait(2))
            self.assertTrue(survivor.received.wait(2))
            slow.feed("headers")
            survivor.feed("headers")
            opted = stack.enter_context(enabled.getresponse())
            ordinary = stack.enter_context(disabled.getresponse())

            def progress(script, response, processed, ms):
                wire = {"prompt_progress": {"total": 128, "cache": 32, "processed": processed, "time_ms": ms}}
                script.feed(b"data: " + json.dumps(wire).encode() + b"\n\n")
                self.assertEqual(self.read_frame(response), wire)

            fixture.elapsed = 4.0
            progress(slow, ordinary, 64, 4000)
            progress(survivor, opted, 64, 4000)
            fixture.elapsed = 5.5
            with self.assertRaises(http.client.IncompleteRead) as interrupted:
                ordinary.read()
            self.assertIn(b'"phase": "first_output"', interrupted.exception.partial)
            fixture.elapsed = 7.0
            progress(survivor, opted, 64, 7000)  # duplicate prefill passes through as data
            fixture.elapsed = 8.0
            survivor.feed(event({"reasoning_content": "generation began"}))
            self.assertIn("reasoning_content", self.read_frame(opted)["choices"][0]["delta"])
            fixture.elapsed = 11.0
            progress(survivor, opted, 96, 11000)  # late prefill cannot reset decode idle
            fixture.elapsed = 12.5
            with self.assertRaises(http.client.IncompleteRead) as interrupted:
                opted.read()
            self.assertIn(b'"phase": "idle_output"', interrupted.exception.partial)
            self.wait_for(lambda: fixture.lane.status()["passthrough_active"] == 0, "requests did not detach")
            self.assertEqual(fixture.hos.lease_status("gpu"), "held")
            self.assertEqual(fixture.service_actions, [])

    def test_downstream_cancel_does_not_interrupt_the_other_stream(self):
        with self.fixture() as (fixture, stack), contextlib.ExitStack() as owner:
            fixture.hos.acquire(owner, ["gpu"])
            fixture.service_state = "active"
            cancelled = fixture.request(stack, "slow")
            other = fixture.request(stack, "survivor")
            slow, survivor = (fixture.scripts[name] for name in ("slow", "survivor"))
            self.assertTrue(slow.received.wait(2))
            self.assertTrue(survivor.received.wait(2))
            slow.feed("headers", event({"content": "first client progress"}))
            survivor.feed("headers", event({"content": "second client progress"}))
            discarded = stack.enter_context(cancelled.getresponse())
            response = stack.enter_context(other.getresponse())
            self.assertIn(b"first client", discarded.readline())
            self.assertIn(b"second client", response.readline())
            cancelled.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            discarded.close()
            cancelled.close()
            slow.feed(event({"content": "late chunk after downstream disconnect"}))
            self.wait_for(lambda: fixture.lane.status()["passthrough_active"] == 1, "disconnected request did not detach")
            survivor.feed(event({"content": "surviving answer"}), b"data: [DONE]\n\n", "finish")
            self.assertEqual(self.read_frame(response)["choices"][0]["delta"]["content"], "surviving answer")
            self.assertIn(b"[DONE]", response.read())
            self.wait_for(lambda: fixture.lane.status()["passthrough_active"] == 0, "survivor did not finish")
            self.assertEqual(fixture.hos.lease_status("gpu"), "held")
            self.assertEqual(fixture.service_actions, [])
            self.assertCountEqual(fixture.receipts, [PROMPTS["slow"], PROMPTS["survivor"]])

    def test_downstream_reset_before_headers_closes_only_its_upstream_request(self):
        for watchdog_enabled in (False, True):
            with (
                self.subTest(watchdog_enabled=watchdog_enabled),
                self.fixture(watchdog_enabled) as (fixture, stack),
                contextlib.ExitStack() as owner,
            ):
                fixture.hos.acquire(owner, ["gpu"])
                fixture.service_state = "active"
                cancelled = fixture.request(stack, "slow", stream=False)
                other = fixture.request(stack, "survivor")
                slow, survivor = (fixture.scripts[name] for name in ("slow", "survivor"))
                self.assertTrue(slow.received.wait(2))
                self.assertTrue(survivor.received.wait(2))
                slow.feed("await_peer_close")
                survivor.feed("headers", event({"content": "second client progress"}))
                response = stack.enter_context(other.getresponse())
                self.assertEqual(self.read_frame(response)["choices"][0]["delta"]["content"], "second client progress")

                other.sock.shutdown(socket.SHUT_WR)  # Can still receive an HTTP response after a TCP half-close.
                cancelled.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                cancelled.close()
                self.assertTrue(slow.peer_closed.wait(2), "queued request retained its upstream socket")
                self.wait_for(lambda: fixture.lane.status()["passthrough_active"] == 1, "queued request did not detach")
                self.assertFalse(survivor.done.is_set())
                survivor.feed(event({"content": "surviving answer"}), b"data: [DONE]\n\n", "finish")
                self.assertEqual(self.read_frame(response)["choices"][0]["delta"]["content"], "surviving answer")
                self.assertIn(b"[DONE]", response.read())
                self.wait_for(lambda: fixture.lane.status()["passthrough_active"] == 0, "survivor did not finish")
                self.assertEqual(fixture.hos.lease_status("gpu"), "held")
                self.assertEqual(fixture.service_actions, [])
                self.assertCountEqual(fixture.receipts, [PROMPTS["slow"], PROMPTS["survivor"]])
                self.assertEqual([row["status"] for row in fixture.metrics()], [200])

    def test_shared_owner_departure_returns_503_until_its_lease_is_released(self):
        with self.fixture() as (fixture, stack), contextlib.ExitStack() as owner:
            fixture.hos.acquire(owner, ["gpu", "agent-gpu"])
            fixture.service_state = "active"
            client = fixture.request(stack, "slow")
            self.assertTrue(fixture.scripts["slow"].received.wait(2))
            fixture.service_state = "failed"
            fixture.scripts["slow"].feed("drop")
            with client.getresponse() as failed:
                self.assertEqual(failed.status, 503)
                self.assertIn("no longer running", json.loads(failed.read())["error"]["message"])
            with fixture.request(stack, "probe").getresponse() as blocked:
                self.assertEqual(blocked.status, 503)
                self.assertIn("accelerator reserved", json.loads(blocked.read())["error"]["message"])
            self.assertEqual(fixture.service_actions, [])
            self.assertFalse(fixture.lane.held)
            self.assertEqual(fixture.receipts, [PROMPTS["slow"]])
            self.assertEqual(fixture.hos.lease_status("gpu"), "held")
            owner.close()
            fixture.allow_ready.set()
            survivor = fixture.scripts["survivor"]
            survivor.feed("headers", event({"content": "new independent request"}), b"data: [DONE]\n\n", "finish")
            with fixture.request(stack, "survivor").getresponse() as resumed:
                self.assertEqual(resumed.status, 200)
                self.assertIn(b"new independent request", resumed.read())
            self.assertEqual(fixture.receipts, [PROMPTS["slow"], PROMPTS["survivor"]])
            self.assertEqual(fixture.service_actions, [("stop", "gpu"), "start"])
            self.wait_for(lambda: fixture.lane.status()["active"] == 0, "new owner request did not finish")
            fixture.elapsed = 150.0
            self.assertTrue(fixture.lane.reap())

    def test_experiment_waits_for_owner_and_admitted_stream_before_launch(self):
        for exclusive in (False, True):
            with self.subTest(exclusive=exclusive), self.fixture() as (fixture, stack), \
                    ThreadPoolExecutor(max_workers=1) as worker, \
                    contextlib.ExitStack() as owner, contextlib.ExitStack() as npu_owner:
                hos = fixture.hos
                hos.host_env = lambda: {"HOS_EXPERIMENT_DRAIN_SECS": "3"}
                npu = type("IdleNpuGateway", (gw.Handler,), {"lane": gw.Lane(hos, "npu")})
                hos.GATEWAY_PORTS["npu"] = stack.enter_context(running_server(npu)).server_port
                hos.acquire(owner, ["gpu", "agent-gpu"])
                hos.acquire(npu_owner, ["npu", "agent-npu"])
                fixture.service_state = "active"
                client = fixture.request(stack, "survivor")
                survivor = fixture.scripts["survivor"]
                self.assertTrue(survivor.received.wait(2))
                survivor.feed("headers", event({"content": "admitted before reservation"}))
                response = stack.enter_context(client.getresponse())
                self.assertIn("content", self.read_frame(response)["choices"][0]["delta"])

                saw_drain = threading.Event()
                read_status = hos.gateway_passthrough

                def observe_drain(backend, *args, **kwargs):
                    count = read_status(backend, *args, **kwargs)
                    if backend == "gpu" and count == 1:
                        saw_drain.set()
                    return count

                hos.gateway_passthrough = observe_drain
                command = reservation_command(hos.STATE)
                result = worker.submit(hos.experiment, SimpleNamespace(command=command, exclusive=exclusive))
                self.wait_for(lambda: hos.preempt_requested("gpu") and hos.lease_status("admission") == "held",
                              "experiment did not reserve before waiting for the owner")
                self.assertEqual(hos.preempt_requested("npu"), exclusive)
                with fixture.request(stack, "probe").getresponse() as blocked:
                    self.assertEqual((blocked.status, blocked.getheader("Retry-After")), (503, "30"))
                    self.assertIn("reserved for an experiment", blocked.read().decode())
                self.assertFalse(saw_drain.is_set())
                owner.close()
                self.assertTrue(saw_drain.wait(2))
                self.assertEqual(fixture.service_actions, [])
                self.assertFalse(result.done())
                survivor.feed(b"data: [DONE]\n\n", "finish")
                self.assertIn(b"[DONE]", response.read())
                if exclusive:
                    self.wait_for(lambda: fixture.service_actions == [("stop", "gpu")],
                                  "exclusive experiment did not drain GPU before waiting for NPU")
                    self.assertFalse(result.done())
                    npu_owner.close()
                self.assertEqual(result.result(timeout=4), 0)
                if not exclusive:
                    self.assertEqual(hos.lease_status("npu"), "held")
                    self.assertEqual(hos.lease_status("agent-npu"), "held")
                    npu_owner.close()

                lanes = ["gpu", "npu"] if exclusive else ["gpu"]
                locks = [name for lane in lanes for name in (lane, hos.experiment_lock(lane))]
                self.assertEqual(fixture.service_actions, [("stop", lane) for lane in lanes])
                self.assertEqual(fixture.receipts, [PROMPTS["survivor"]])
                self.assertEqual(json.loads((hos.STATE / "child-locks.json").read_text()), sorted(locks))
                for lock in (*locks, "admission", "agent-gpu", "npu", "agent-npu"):
                    self.assertEqual(hos.lease_status(lock), "free", lock)

    def test_pending_stop_keeps_lease_and_fences_requests_until_cleanup(self):
        with self.fixture() as (fixture, _):
            lane, hos = fixture.lane, fixture.hos
            fixture.allow_ready.set()
            self.assertFalse(lane.begin("hos-qwen4"))
            lane.end()
            original_epoch = lane.pi_epoch
            fixture.elapsed = 121

            with patch.object(hos, "stop", side_effect=RuntimeError("cleanup unverified")):
                with self.assertRaisesRegex(RuntimeError, "cleanup unverified"):
                    lane.reap()
                self.assertEqual(hos.lease_status("gpu"), "held")
                self.assertEqual(lane.pi_epoch, original_epoch)
                self.assertTrue(lane.status()["retiring"])
                with self.assertRaisesRegex(RuntimeError, "cleanup is pending"):
                    hos.managed_gpu_status()
                with self.assertRaisesRegex(gw.Unavailable, "cleanup is pending"):
                    lane.begin("hos-qwen4")
                with self.assertRaisesRegex(gw.Unavailable, "cleanup is pending"):
                    lane.pi_owner()

            with patch.object(hos, "shared_active", return_value=True):
                # A stale registration cannot resume or hold up a retirement already underway.
                self.assertTrue(lane.reap())
            self.assertFalse(lane.held)
            self.assertFalse(lane.status()["retiring"])
            self.assertEqual(hos.lease_status("gpu"), "free")
            self.assertIsNone(lane.pi_epoch)
            self.assertFalse(lane.begin("hos-qwen4"))
            self.assertNotEqual(lane.pi_epoch, original_epoch)
            lane.end()

    def test_experiment_prunes_stale_registry_and_fails_closed_when_status_unknown(self):
        with self.fixture() as (fixture, _):
            hos = fixture.hos
            hos.STATE.mkdir(mode=0o700)
            for name, start in (("current", hos.proc_start(os.getpid())), ("stale", "0")):
                row = {"backend": "gpu", "pid": os.getpid(), "start": start, "name": name}
                (hos.STATE / f"shared-{name}.json").write_text(json.dumps(row))
            args = SimpleNamespace(command=reservation_command(hos.STATE), exclusive=False)

            def verify_unloaded(backend):
                if fixture.service_state == "active":
                    raise RuntimeError(f"{backend} fixture is still listening")

            fixture.service_state = "active"
            with patch.object(fixture.lane, "status", return_value={"backend": "gpu", "passthrough_active": False}), \
                    patch.object(hos, "assert_off", side_effect=verify_unloaded) as verify:
                with self.assertRaisesRegex(RuntimeError, r"status unknown.*still registered on gpu \(current\)"):
                    hos.experiment(args)
                verify.assert_not_called()
                self.assertFalse((hos.STATE / "shared-stale.json").exists())
                self.assertEqual(hos.shared_names("gpu"), ["current"])
                hos.shared_unregister("current")
                with self.assertRaisesRegex(RuntimeError, "status unknown.*unload unverified"):
                    hos.experiment(args)
                self.assertEqual(fixture.service_actions, [])
                self.assertFalse((hos.STATE / "child-locks.json").exists())
                for lock in ("gpu", "experiment-gpu", "admission"):
                    self.assertEqual(hos.lease_status(lock), "free")
                fixture.service_state = "inactive"
                self.assertEqual(hos.experiment(args), 0)
                self.assertEqual(fixture.service_actions, [("stop", "gpu")])
