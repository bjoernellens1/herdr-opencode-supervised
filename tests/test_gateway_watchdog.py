import contextlib
import errno
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.machinery
import importlib.util
import json
import pathlib
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader('hos_gateway_watchdog_fixture', str(ROOT / 'scripts/hos-gateway'))
spec = importlib.util.spec_from_loader(loader.name, loader)
gw = importlib.util.module_from_spec(spec)
loader.exec_module(gw)
DEVICE_LOSS_FIXTURE = pathlib.Path(__file__).with_name("fixtures") / "gateway_device_loss.py"

class Upstream(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def send_frame(self, frame):
        self.wfile.write(b'%x\r\n' % len(frame) + frame + b'\r\n')
        self.wfile.flush()

    def do_POST(self):
        mode = self.rfile.read(int(self.headers['content-length'])).decode()
        with contextlib.suppress(OSError):
            if mode in {"device-lost", "temporarily-unavailable", "large-error"}:
                error = {"code": "busy" if mode == "temporarily-unavailable" else "device_lost"}
                if mode == "large-error":
                    error["message"] = "x" * (gw.GPU_FAULT_MAX_BYTES + 1)
                body = json.dumps({"error": error}).encode()
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("X-Should-Retry", "true")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if mode in {"open-stream", "device-lost-stream", "finished-stream"}:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.send_frame(b'data: {"choices":[{"delta":{"content":"draft"}}]}\n\n')
                if mode == "device-lost-stream":
                    self.send_frame(b'data: {"error":{"code":"device_lost","message":"lost"}}\n\n')
                elif mode == "finished-stream":
                    self.send_frame(b'data: {"choices":[{"finish_reason":"stop"}]}\n\n')
                self.wfile.write(b"0\r\n\r\n")
                return
            if mode == 'quiet':
                time.sleep(.6)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json' if mode == 'nonstream' else 'text/event-stream')
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            if mode == 'nonstream':
                time.sleep(.6)
            if mode == 'progress':
                self.send_frame(b'data: {"choices":[{"delta":{"reasoning_content":"r')
                self.send_frame(b'"}}]}\n\n')
            if mode in {'keepalive', 'progress', 'total'}:
                for _ in range(13):
                    frame = b'data: {"choices":[{"delta":{"content":"w"}}]}\n\n' if mode == 'total' else b': keepalive\n\n'
                    self.send_frame(frame)
                    time.sleep(.04)
            self.wfile.write(b'0\r\n\r\n')
            self.wfile.flush()

class Lane:
    backend = 'gpu'
    def __init__(self, path, port):
        self.hos = SimpleNamespace(METRICS=path, PORTS={'gpu': port})
        self.active = 0
        self.mutex = threading.Lock()
        self.failed_opencode_attempts = set()
        self.opencode_epoch = "e" * 32
    def begin(self, _):
        self.active += 1
        return True
    def end(self, _):
        self.active -= 1

def fixture(mode, deadlines, status, expected_phase):
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / 'metrics.jsonl'
        with ThreadingHTTPServer(('127.0.0.1',0), Upstream) as upstream:
            upstream.daemon_threads = True
            lane = Lane(path, upstream.server_port)
            handler = type('Gateway', (gw.Handler,), {'lane':lane, 'watchdog_config':deadlines})
            with ThreadingHTTPServer(('127.0.0.1',0), handler) as proxy:
                for server in (proxy, upstream):
                    threading.Thread(target=server.serve_forever, kwargs={'poll_interval':.02}, daemon=True).start()
                client=http.client.HTTPConnection('127.0.0.1',proxy.server_port,timeout=2)
                started=time.monotonic()
                try:
                    client.request('POST','/v1/chat/completions',body=mode)
                    response=client.getresponse()
                    assert response.status == status
                    try:
                        data=response.read()
                        assert status==504
                    except http.client.IncompleteRead as exc:
                        data=exc.partial
                        assert status==200
                    if mode != 'nonstream':
                        assert expected_phase.encode() in data, data
                    assert time.monotonic() - started < 1
                    rows = []
                    for _ in range(100):
                        rows = path.read_text().splitlines() if path.exists() else []
                        if lane.active == 0 and rows:
                            break
                        time.sleep(.01)
                    assert lane.active == 0
                    assert len(rows) == 1 and expected_phase in rows[0], rows
                finally:
                    client.close()
                    proxy.shutdown()
                    upstream.shutdown()

@contextlib.contextmanager
def shared_opencode_probe(check, *, upstream_handler=Upstream, gateway_handler=gw.Handler):
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as lifetime:
        upstream = lifetime.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), upstream_handler))
        lane = gw.Lane(SimpleNamespace(METRICS=pathlib.Path(tmp) / "metrics.jsonl",
                                      PORTS={"gpu": upstream.server_port}, preempt_requested=lambda _: False,
                                      shared_opencode_attempt=check), "gpu")
        lane.owner_running = lambda: True  # Private provider standing in for an existing owner.
        admissions = []
        original_begin = lane.begin

        def begin(model):
            admissions.append(model)
            return original_begin(model)

        lane.begin = begin
        handler = type("SharedOpenCodeProbe", (gateway_handler,), {"lane": lane})
        proxy = lifetime.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), handler))
        for server in (proxy, upstream):
            server.daemon_threads = True
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
            thread.start()
            lifetime.callback(thread.join, 2)
            lifetime.callback(server.shutdown)

        def post(client, mode, token, **extra_headers):
            client.request("POST", "/v1/chat/completions", body=mode, headers={
                "X-HOS-OpenCode-Worker": "scoped-worker", "X-HOS-OpenCode-Attempt": token, **extra_headers})
            return client.getresponse()

        def client():
            return contextlib.closing(http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=2))

        yield client, post, admissions


class WatchdogTests(unittest.TestCase):
    def test_request_deadlines(self):
        cases = (
            ('quiet', {'first_output': .16}, 504, 'first_output'),
            ('nonstream', {'first_output': .16}, 200, 'first_output'),
            ('keepalive', {'first_output': .20, 'idle_output': .08}, 200, 'first_output'),
            ('progress', {'first_output': .25, 'idle_output': .10}, 200, 'idle_output'),
            ('total', {'first_output': .25, 'idle_output': .15, 'total': .23}, 200, 'total'),
        )
        for mode, deadlines, status, phase in cases:
            with self.subTest(mode=mode):
                fixture(mode, deadlines, status, phase)

    def test_generation_progress_frames(self):
        parser = gw.SSEProgress()
        self.assertFalse(parser.feed(b': keepalive\n\ndata: {"choices":[{"delta":{"role":"assistant"}}]}\n'))
        self.assertFalse(parser.feed(b'data: {"choices":1}\ndata: {"type":[]}\n'))
        self.assertFalse(parser.feed(b'data: {"choices":[{"delta":{"tool_calls":7}}]}\n'))
        self.assertTrue(parser.feed(b'data: {"choices":[{"delta":{"tool_calls":[{"function":{"arguments":"{"}}]}}]}\n'))
        self.assertTrue(parser.feed(b'data: {"type":"response.output_text.delta","delta":"token"}\n'))
        self.assertFalse(parser.feed(b'data: {"type":"unrecognized","delta":"metadata only"}\n'))

    def test_native_prefill_records_only_new_uncached_work(self):
        parser = gw.SSEProgress(prompt_route="/v1/chat/completions")

        def frame(**changes):
            return b"data: " + json.dumps({"prompt_progress": {
                "total": 4096, "cache": 1024, "processed": 2048, "time_ms": 850, **changes,
            }}).encode() + b"\n\n"

        self.assertFalse(parser.feed(frame(processed=1024, time_ms=0)))
        self.assertEqual(parser.prefill_tokens, 0)
        first = frame()
        self.assertFalse(parser.feed(first[:31]))
        self.assertEqual(parser.prefill_tokens, 0)
        self.assertFalse(parser.feed(first[31:]))
        self.assertEqual(parser.prefill_tokens, 1024)
        for invalid in (
                frame(time_ms=900), frame(processed=1800), frame(processed=4097), frame(processed=True),
                frame(processed=3000, time_ms=800), frame(processed=3000, total=4097),
                frame(processed=3000, cache=512), frame(processed=3000, time_ms="900"),
                frame(processed=3000, total=2**31), b": keepalive\n\n",
                b'data: {"error":{},"prompt_progress":{"total":4096,"cache":1024,"processed":3000,"time_ms":900}}\n\n'):
            with self.subTest(frame=invalid):
                self.assertFalse(parser.feed(invalid))
                self.assertEqual(parser.prefill_tokens, 1024)
        self.assertFalse(parser.feed(frame(processed=3072, time_ms=900)))
        self.assertEqual(parser.prefill_tokens, 2048)
        untracked = gw.SSEProgress()
        untracked.feed(frame())
        self.assertEqual(untracked.prefill_tokens, 0)
        responses = gw.SSEProgress(prompt_route="/v1/responses")
        responses.feed(b'data: {"type":"response.in_progress","response":{}}\n\n')
        self.assertEqual(responses.prefill_tokens, 0)
        responses.feed(frame().replace(b'"prompt_progress"', b'"type":"response.in_progress","prompt_progress"', 1))
        self.assertEqual(responses.prefill_tokens, 1024)

    def test_native_prefill_never_resurrects_timeout_or_extends_total_deadline(self):
        now = [0]
        watchdog = gw.RequestWatchdog(None, "gpu", {"first_output": 5, "idle_output": 2, "total": 13},
                                      clock=lambda: now[0])
        watchdog.set_streaming(True)
        for moment in (4, 8, 12):
            now[0] = moment
            watchdog.mark_prefill()
            self.assertFalse(watchdog.first_seen)
            self.assertIsNone(watchdog._breach(moment))
        now[0] = 13
        watchdog.mark_prefill()
        self.assertEqual(watchdog._breach(now[0]), "total")
        self.assertEqual(watchdog.last_prefill, 12)
        now[0] = 0
        expired = gw.RequestWatchdog(None, "gpu", {"first_output": 5}, clock=lambda: now[0])
        expired.set_streaming(True)
        now[0] = 5
        expired.mark_prefill()
        self.assertEqual(expired._breach(now[0]), "first_output")

    def test_passthrough_timeout_keeps_owner_lease_and_next_request(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as owner:
            hos = gw.load_hos()
            hos.STATE = pathlib.Path(tmp)
            hos.METRICS = hos.STATE / "metrics.jsonl"
            hos.port_open = lambda _backend: True
            hos.ctl = lambda *_args, **_kwargs: SimpleNamespace(stdout="active")
            stops = []
            hos.stop = stops.append
            hos.acquire(owner, ["gpu"])
            with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as upstream:
                hos.PORTS = {"gpu": upstream.server_port}
                lane = gw.Lane(hos, "gpu")
                handler = type("SharedGateway", (gw.Handler,), {
                    "lane": lane, "watchdog_config": {"first_output": .25},
                })
                with ThreadingHTTPServer(("127.0.0.1", 0), handler) as proxy:
                    for server in (proxy, upstream):
                        server.daemon_threads = True
                        threading.Thread(target=server.serve_forever,
                                         kwargs={"poll_interval": .02}, daemon=True).start()
                    client = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=2)
                    try:
                        client.request("POST", "/v1/chat/completions", body="quiet")
                        response = client.getresponse()
                        self.assertEqual(response.status, 504)
                        self.assertEqual(response.getheader("Connection"), "close")
                        response.read()
                        client.request("POST", "/v1/chat/completions", body="immediate")
                        response = client.getresponse()
                        self.assertEqual(response.status, 200)
                        response.read()
                        for _ in range(50):
                            if lane.passthrough_active == 0:
                                break
                            time.sleep(.01)
                        self.assertEqual(lane.passthrough_active, 0)
                        self.assertEqual(hos.lease_status("gpu"), "held")
                        self.assertFalse(lane.held)
                        self.assertEqual(stops, [])
                    finally:
                        client.close()
                        proxy.shutdown()
                        upstream.shutdown()

    def test_deadlines_reject_misconfiguration(self):
        self.assertEqual(gw.watchdog_deadlines({}), {})
        name = "HOS_GATEWAY_WATCHDOG_FIRST_OUTPUT"
        for value in ("0", "-1", "nan", "inf", "bad"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, name):
                gw.watchdog_deadlines({name: value})
        self.assertEqual(gw.watchdog_deadlines({name: "120"}), {"first_output": 120.0})

    def test_interrupted_shared_opencode_attempt_cannot_reenter_admission(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as lifetime:
            upstream = lifetime.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Upstream))
            lane = Lane(pathlib.Path(tmp) / "metrics.jsonl", upstream.server_port)
            failed = {"lost": False, "unfinished": False, "fresh": False}
            admissions = []
            original_begin = lane.begin

            def check(name, token, *, gateway_epoch, bind_gateway=False, mark_failed=False):
                self.assertEqual(name, "scoped-worker")
                self.assertEqual(gateway_epoch, lane.opencode_epoch)
                if mark_failed:
                    failed[token] = True
                return failed[token]

            def begin(model):
                admissions.append(model)
                return original_begin(model)

            lane.hos.shared_opencode_attempt = check
            lane.begin = begin
            handler = type("ScopedOpenCodeGateway", (gw.Handler,), {"lane": lane})
            gateway = lifetime.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), handler))
            for server in (gateway, upstream):
                server.daemon_threads = True
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
                thread.start()
                lifetime.callback(thread.join, 2)
                lifetime.callback(server.shutdown)

            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", gateway.server_port, timeout=2)) as client:
                def post(mode, token):
                    client.request("POST", "/v1/chat/completions", body=mode, headers={
                        "X-HOS-OpenCode-Worker": "scoped-worker", "X-HOS-OpenCode-Attempt": token,
                    })
                    response = client.getresponse()
                    return response.status, response.getheader("X-Should-Retry"), response.read()

                for mode, token in (("device-lost-stream", "lost"), ("open-stream", "unfinished")):
                    with self.subTest(mode=mode):
                        self.assertEqual(post(mode, token)[0], 200)
                        status, retry, body = post(mode, token)
                        self.assertEqual((status, retry), (503, "false"))
                        self.assertEqual(json.loads(body)["error"]["code"], "opencode_attempt_failed")
                self.assertEqual(post("finished-stream", "fresh")[0], 200)
                self.assertEqual(post("finished-stream", "fresh")[0], 200)
                self.assertEqual(failed, {"lost": True, "unfinished": True, "fresh": False})
                self.assertEqual(len(admissions), 4)

    def test_shared_opencode_retry_stays_fenced_when_registry_write_fails(self):
        old, fresh = "a" * 32, "b" * 32
        registered = {old: False}
        failed_writes = []

        def check(name, token, *, gateway_epoch, bind_gateway=False, mark_failed=False):
            self.assertEqual(name, "scoped-worker")
            if mark_failed:
                failed_writes.append(token)
                raise OSError(errno.ENOSPC, "scripted registry write failure")
            return registered[token]

        with shared_opencode_probe(check) as (client, post, admissions):
            delivery = None
            with client() as conn, contextlib.suppress(http.client.RemoteDisconnected):
                response = post(conn, "device-lost", old)
                delivery = response.status, json.loads(response.read())["error"]["code"]
            self.assertTrue(failed_writes)
            self.assertFalse(registered[old])
            with client() as conn:
                retry = post(conn, "finished-stream", old)
                self.assertEqual((retry.status, retry.getheader("X-Should-Retry")), (503, "false"))
                self.assertEqual(json.loads(retry.read())["error"]["code"], "opencode_attempt_failed")
            self.assertEqual(len(admissions), 1)
            registered.clear()
            registered[fresh] = False
            with client() as conn:
                followup = post(conn, "finished-stream", fresh)
                self.assertEqual(followup.status, 200)
                self.assertIn(b"finish_reason", followup.read())
            self.assertEqual(len(admissions), 2)
            self.assertEqual(delivery, (503, "device_lost"))

    def test_shared_opencode_does_not_upload_when_invocation_bind_fails(self):
        requests = []

        class ObservedUpstream(Upstream):
            def do_POST(self):
                requests.append(self.path)
                super().do_POST()

        def check(name, token, *, gateway_epoch, bind_gateway=False, mark_failed=False):
            if bind_gateway:
                raise OSError(errno.ENOSPC, "scripted registry write failure")
            return False

        with shared_opencode_probe(check, upstream_handler=ObservedUpstream) as (client, post, admissions):
            with client() as conn:
                refused = post(conn, "finished-stream", "b" * 32)
                self.assertEqual((refused.status, refused.getheader("X-Should-Retry")), (503, "false"))
                self.assertEqual(json.loads(refused.read())["error"]["code"], "opencode_attempt_unavailable")
            self.assertEqual(len(admissions), 1)
            self.assertEqual(requests, [])

    def test_previous_gateway_attempt_is_refused_before_lane_admission(self):
        bound_epoch = "e" * 32
        checks = []

        def check(name, token, *, gateway_epoch, bind_gateway=False, mark_failed=False):
            checks.append((gateway_epoch, bind_gateway, mark_failed))
            return gateway_epoch != bound_epoch

        with shared_opencode_probe(check) as (client, post, admissions):
            with client() as conn:
                refused = post(conn, "finished-stream", "a" * 32)
                self.assertEqual((refused.status, refused.getheader("X-Should-Retry")), (503, "false"))
                self.assertEqual(json.loads(refused.read())["error"]["code"], "opencode_attempt_failed")
            self.assertEqual(admissions, [])
        self.assertEqual(len(checks), 1)
        epoch, bind_gateway, mark_failed = checks[0]
        self.assertRegex(epoch, r"^[a-f0-9]{32}$")
        self.assertNotEqual(epoch, bound_epoch)
        self.assertFalse(bind_gateway or mark_failed)

    def test_completed_failure_write_still_overrides_a_stale_registry_read(self):
        marked = []

        def check(name, token, *, gateway_epoch, bind_gateway=False, mark_failed=False):
            if mark_failed:
                marked.append(token)
                return True
            return False  # The reader saw the record before the failure write.

        with shared_opencode_probe(check) as (client, post, admissions):
            token = "b" * 32
            with client() as conn:
                lost = post(conn, "device-lost", token)
                self.assertEqual(json.loads(lost.read())["error"]["code"], "device_lost")
            self.assertEqual(marked, [token])
            with client() as conn:
                refused = post(conn, "finished-stream", token)
                self.assertEqual(refused.status, 503)
                self.assertEqual(json.loads(refused.read())["error"]["code"], "opencode_attempt_failed")
            self.assertEqual(len(admissions), 1)

    def test_shared_opencode_done_without_finish_fences_before_http_closes(self):
        token = "c" * 32
        sent_done, release_http = threading.Event(), threading.Event()
        failed = {}

        class HeldHTTP(Upstream):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.send_frame(b"data: [DONE]\n\n")
                sent_done.set()
                if release_http.wait(4):
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()

        def check(name, token, *, gateway_epoch, bind_gateway=False, mark_failed=False):
            if mark_failed:
                failed[name, token] = True
            return failed.get((name, token), False)

        with shared_opencode_probe(check, upstream_handler=HeldHTTP) as (client, post, admissions):
            with client() as first, client() as retry:
                try:
                    interrupted = post(first, "early-done", token)
                    self.assertEqual(interrupted.status, 200)
                    self.assertEqual(interrupted.read(len(b"data: [DONE]\n\n")), b"data: [DONE]\n\n")
                    self.assertTrue(sent_done.wait(1))
                    refused = post(retry, "retry", token)
                    self.assertEqual((refused.status, refused.getheader("X-Should-Retry")), (503, "false"))
                    self.assertEqual(json.loads(refused.read())["error"]["code"], "opencode_attempt_failed")
                    self.assertEqual(len(admissions), 1)
                finally:
                    release_http.set()

    def test_downstream_final_write_error_does_not_retire_shared_opencode_attempt(self):
        token = "d" * 32
        marked = []

        class BreakFinalChunk:
            def __init__(self, stream):
                self.stream = stream

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def write(self, data):
                if data == b"0\r\n\r\n":
                    raise BrokenPipeError("scripted downstream disconnect")
                return self.stream.write(data)

        class DownstreamDisconnect(gw.Handler):
            def do_POST(self):
                if self.headers.get("X-Test-Abandon-Response") == "1":
                    self.wfile = BreakFinalChunk(self.wfile)
                super().do_POST()

        def check(name, token, *, gateway_epoch, bind_gateway=False, mark_failed=False):
            if mark_failed:
                marked.append((name, token))
            return (name, token) in marked

        with shared_opencode_probe(check, gateway_handler=DownstreamDisconnect) as (client, post, admissions):
            with client() as conn:
                disconnected = post(conn, "finished-stream", token, **{"X-Test-Abandon-Response": "1"})
                self.assertEqual(disconnected.status, 200)
                with self.assertRaises(http.client.IncompleteRead) as closed:
                    disconnected.read()
                self.assertIn(b'"finish_reason":"stop"', closed.exception.partial)
            with client() as conn:
                next_request = post(conn, "finished-stream", token)
                self.assertEqual(next_request.status, 200)
                self.assertIn(b"finish_reason", next_request.read())
            self.assertEqual(len(admissions), 2)
            self.assertEqual(marked, [])

    def test_native_device_loss_keeps_shared_lease_and_reports_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as owner:
            hos = gw.load_hos()
            hos.STATE = pathlib.Path(tmp)
            hos.METRICS = hos.STATE / "metrics.jsonl"
            hos.port_open = lambda _backend: True
            service = SimpleNamespace(stdout="active")
            service_calls = []

            def ctl(*args, **_kwargs):
                service_calls.append(args[0])
                return service

            hos.ctl = ctl
            hos.acquire(owner, ["gpu"])
            with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as upstream:
                hos.PORTS = {"gpu": upstream.server_port}
                lane = gw.Lane(hos, "gpu")
                handler = type("DeviceLossGateway", (gw.Handler,), {"lane": lane})
                with ThreadingHTTPServer(("127.0.0.1", 0), handler) as proxy:
                    for server in (proxy, upstream):
                        server.daemon_threads = True
                        threading.Thread(target=server.serve_forever,
                                         kwargs={"poll_interval": .02}, daemon=True).start()
                    client = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=2)
                    try:
                        for mode, retry, code in (
                            ("device-lost", "false", "device_lost"),
                            ("temporarily-unavailable", "true", "busy"),
                            ("large-error", "true", "device_lost"),
                        ):
                            with self.subTest(mode=mode):
                                client.request("POST", "/v1/chat/completions", body=mode)
                                response = client.getresponse()
                                self.assertEqual(response.status, 503)
                                self.assertEqual(response.headers.get_all("X-Should-Retry"), [retry])
                                error = json.loads(response.read())["error"]
                                self.assertEqual(error["code"], code)
                                if mode == "large-error":
                                    self.assertEqual(len(error["message"]), gw.GPU_FAULT_MAX_BYTES + 1)

                        # The native server has exited but its shared owner still holds the lease.
                        service.stdout = "failed"
                        client.request("POST", "/v1/chat/completions", body="immediate")
                        response = client.getresponse()
                        self.assertEqual(response.status, 503)
                        self.assertIn("accelerator reserved", response.read().decode())
                        self.assertEqual(lane.passthrough_active, 0)
                        self.assertEqual(hos.lease_status("gpu"), "held")
                        self.assertFalse(lane.held)
                        self.assertEqual(service_calls, ["show"] * 4)
                    finally:
                        client.close()
                        proxy.shutdown()
                        upstream.shutdown()

    @contextlib.contextmanager
    def private_upstream(self, phase, port=0):
        argv = [sys.executable, "-B", str(DEVICE_LOSS_FIXTURE), phase, str(port)]
        with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
            try:
                self.assertTrue(select.select([process.stdout], [], [], 5)[0], "private backend did not bind")
                yield process, int(process.stdout.readline())
            finally:
                if process.poll() is None:
                    process.kill()
                process.communicate(timeout=5)

    def test_device_loss_streams_drain_and_explicit_replacement_accepts_only_fresh_request(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as owner:
            hos = gw.load_hos()
            hos.STATE = pathlib.Path(tmp)
            hos.METRICS = hos.STATE / "metrics.jsonl"
            active_process = None
            service_commands = []

            def ctl(command, *_args, **_kwargs):
                service_commands.append(command)
                self.assertEqual(command, "show", "gateway attempted native lifecycle control")
                return SimpleNamespace(stdout="active" if active_process.poll() is None else "failed")

            hos.ctl = ctl
            hos.guard_exclusive_start = lambda _backend: self.fail("gateway tried to start a shared model")
            hos.acquire(owner, ["gpu"])
            with self.private_upstream("initial") as (initial, port):
                active_process = initial
                hos.PORTS = {"gpu": port}
                lane = gw.Lane(hos, "gpu")
                handler = type("RecoveryGateway", (gw.Handler,), {"lane": lane})
                with ThreadingHTTPServer(("127.0.0.1", 0), handler) as proxy, contextlib.ExitStack() as clients:
                    server = threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
                    server.start()
                    clients.callback(server.join, 5)
                    clients.callback(proxy.shutdown)

                    def post(marker):
                        client = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
                        clients.callback(client.close)
                        client.request("POST", "/v1/chat/completions", body=marker)
                        return client.getresponse()

                    peer = post("peer")
                    self.assertEqual(peer.status, 200)
                    self.assertIn(b"peer-start", peer.readline())
                    self.assertEqual(lane.status()["passthrough_active"], 1)

                    lost = post("loss")
                    self.assertEqual(lost.status, 200)
                    terminal = lost.read().strip().removeprefix(b"data: ")
                    self.assertEqual(json.loads(terminal)["error"]["code"], "device_lost")
                    self.assertEqual(initial.wait(timeout=5), 75)
                    self.assertEqual(initial.stdout.read().splitlines(), ["peer", "loss"])
                    with self.assertRaises(http.client.IncompleteRead) as interrupted:
                        peer.read()
                    self.assertNotIn(b"[DONE]", interrupted.exception.partial)
                    deadline = time.monotonic() + 2
                    while lane.status()["passthrough_active"] and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertEqual(lane.status()["passthrough_active"], 0)
                    self.assertFalse(hos.port_open("gpu"))
                    self.assertEqual(hos.lease_status("gpu"), "held")
                    self.assertFalse(lane.held)
                    blocked = post("during-loss")
                    self.assertEqual(blocked.status, 503)
                    self.assertIn(b"accelerator reserved", blocked.read())

                    owner.close()
                    self.assertEqual(hos.lease_status("gpu"), "free")
                    with contextlib.ExitStack() as replacement_owner:
                        hos.acquire(replacement_owner, ["gpu"])
                        with self.private_upstream("replacement", port) as (replacement, replacement_port):
                            active_process = replacement
                            self.assertEqual(replacement_port, port)
                            self.assertNotEqual(replacement.pid, initial.pid)
                            fresh = post("fresh")
                            self.assertEqual(fresh.status, 200)
                            self.assertEqual(fresh.read(),
                                             b'data: {"choices":[{"delta":{"content":"replacement"}}]}\n\ndata: [DONE]\n\n')
                            self.assertEqual(hos.lease_status("gpu"), "held")
                            self.assertFalse(lane.held)
                            replacement.terminate()
                            self.assertEqual(replacement.wait(timeout=5), -signal.SIGTERM)
                            self.assertEqual(replacement.stdout.read().splitlines(), ["fresh"])
                    self.assertEqual(hos.lease_status("gpu"), "free")
                    self.assertEqual(set(service_commands), {"show"})


    def test_device_loss_restarts_gateway_owned_lane_without_replay(self):
        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as resources:
            hos = gw.load_hos()
            hos.STATE = pathlib.Path(tmp)
            hos.METRICS = hos.STATE / "metrics.jsonl"
            services = []
            stops = []
            memory_checks = []
            cleanup_complete = False
            shared_registered = False

            def start(command, unit):
                self.assertEqual((command, unit), ("start", "hos-gpu.service"))
                if services:
                    phase, port = "replacement", hos.PORTS["gpu"]
                else:
                    phase, port = "initial", 0
                process, bound_port = resources.enter_context(self.private_upstream(phase, port))
                if port:
                    self.assertEqual(bound_port, port)
                hos.PORTS = {"gpu": bound_port}
                services.append(process)

            def assert_off(backend):
                self.assertEqual(backend, "gpu")
                self.assertEqual(services[-1].poll(), 75)
                self.assertFalse(hos.port_open(backend))
                if not cleanup_complete:
                    raise RuntimeError("container cleanup unverified")

            hos.ctl = start
            hos.stop = stops.append
            hos.assert_off = assert_off
            hos.ready = lambda backend, _model: self.assertTrue(hos.port_open(backend))
            hos.host_env = lambda: {}
            hos.check_memory = lambda profile, _env: memory_checks.append(profile)
            hos.require_local_gpu_model = lambda: None
            hos.shared_names = lambda _backend: ["registered-worker"] if shared_registered else []
            lane = gw.Lane(hos, "gpu")

            handler = type("OwnedRecoveryGateway", (gw.Handler,), {"lane": lane})
            proxy = resources.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), handler))
            server = threading.Thread(target=proxy.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
            server.start()
            resources.callback(server.join, 5)
            resources.callback(proxy.shutdown)

            def post(marker):
                client = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
                resources.callback(client.close)
                client.request("POST", "/v1/chat/completions", body=marker)
                return client.getresponse()

            peer = post("peer")
            self.assertIn(b"peer-start", peer.readline())
            original_stack = lane.stack
            resources.callback(original_stack.close)
            shared_registered = True
            lost = post("loss")
            self.assertIn(b"device_lost", lost.read())
            initial = services[0]
            self.assertEqual(initial.wait(timeout=5), 75)
            self.assertEqual(initial.stdout.read().splitlines(), ["peer", "loss"])
            with self.assertRaises(http.client.IncompleteRead):
                peer.read()
            deadline = time.monotonic() + 2
            while lane.status()["active"] and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(lane.status()["active"], 0)

            blocked = post("during-cleanup")
            self.assertEqual(blocked.status, 503)
            self.assertIn(b"container cleanup unverified", blocked.read())
            cleanup_complete = True
            with contextlib.ExitStack() as reservation:
                hos.acquire(reservation, [hos.experiment_lock("gpu")])
                reserved = post("during-reservation")
                self.assertEqual(reserved.status, 503)
                self.assertIn(b"reserved for an experiment", reserved.read())
            self.assertEqual(memory_checks, ["gpu"])
            self.assertEqual(len(services), 1)

            fresh = post("fresh")
            self.assertEqual(fresh.status, 200)
            self.assertIn(b"replacement", fresh.read())
            self.assertEqual(memory_checks, ["gpu", "gpu"])
            self.assertIs(lane.stack, original_stack)
            self.assertEqual(hos.lease_status("gpu"), "held")
            self.assertEqual(stops, ["gpu"])
            self.assertEqual(len(services), 2)
            replacement = services[1]
            replacement.terminate()
            self.assertEqual(replacement.wait(timeout=5), -signal.SIGTERM)
            self.assertEqual(replacement.stdout.read().splitlines(), ["fresh"])
