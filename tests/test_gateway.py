import base64
import hashlib
import importlib.machinery, importlib.util, json, tempfile, threading, time, unittest, types
from contextlib import closing
from email.message import Message
from http.client import HTTPConnection, HTTPResponse, IncompleteRead
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import socket
import struct
import zlib
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
loader = importlib.machinery.SourceFileLoader("hos_gateway", str(SCRIPTS / "hos-gateway"))
spec = importlib.util.spec_from_loader("hos_gateway", loader); gw = importlib.util.module_from_spec(spec); loader.exec_module(gw)

class Clock:
    now = 0.0
    def __call__(self):
        return self.now

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.hos = gw.load_hos()
        self.hos.STATE = Path(self.tmp.name)
        self.hos.CONFIG = Path(self.tmp.name)
        self.hos.METRICS = Path(self.tmp.name) / "metrics.jsonl"
        self.events = []
        for name, fn in (("stop", lambda b: self.events.append(("stop", b))),
                         ("ctl", lambda *a, **k: self.events.append(("ctl",) + a)),
                         ("ready", lambda *a, **k: self.events.append(("ready",) + a)),
                         ("port_open", lambda _backend: True),
                         ("check_memory", lambda *a, **k: None), ("require_local_gpu_model", lambda: None),
                         ("select_npu_model", lambda tag: self.events.append(("select", tag))),
                         ("host_env", lambda: {})):
            setattr(self.hos, name, fn)
        self.clock = Clock()

    def lane(self, backend="gpu", ttl=60):
        return gw.Lane(self.hos, backend, ttl, self.clock)

class LaneTests(Base):

    def test_idle_lane_holds_nothing(self):
        lane = self.lane()
        self.assertEqual(self.hos.lease_status("gpu"), "free")
        self.assertFalse(lane.held)

    def test_first_request_leases_and_ttl_releases(self):
        lane = self.lane()
        lane.begin("hos-qwen4"); lane.end()
        self.assertEqual(self.hos.lease_status("gpu"), "held")
        self.assertIn(("ctl", "start", "hos-gpu.service"), self.events)
        self.clock.now = 30; self.assertFalse(lane.reap())   # warm
        self.assertEqual(self.hos.lease_status("gpu"), "held")
        self.clock.now = 61; self.assertTrue(lane.reap())    # idle past TTL
        self.assertEqual(self.hos.lease_status("gpu"), "free")
        self.assertEqual(self.events[-1], ("stop", "gpu"))

    def test_active_request_blocks_unload(self):
        lane = self.lane()
        lane.begin(None)
        self.clock.now = 1000
        self.assertFalse(lane.reap())
        lane.end()
        self.assertFalse(lane.reap())  # TTL counts from the last request
        self.clock.now = 1061
        self.assertTrue(lane.reap())

    def test_owned_gpu_waits_for_active_requests_before_recovery(self):
        lane = self.lane()
        lane.begin(None)
        self.hos.port_open = lambda _backend: False
        with patch.object(self.hos, "assert_off") as assert_off:
            with self.assertRaisesRegex(gw.Unavailable, "are draining"):
                lane.begin(None)
            assert_off.assert_not_called()
        self.assertEqual(lane.active, 1)
        self.assertEqual(self.hos.lease_status("gpu"), "held")
        lane.end()
        lane.stack.close()

    def test_preempt_flag_unloads_idle_model_at_once(self):
        lane = self.lane()
        lane.begin(None); lane.end()
        lane.preempt_flag().touch()
        self.assertTrue(lane.reap())
        self.assertEqual(self.hos.lease_status("gpu"), "free")
        self.assertTrue(lane.preempt_flag().exists())

    def test_live_reservation_survives_gateway_reap(self):
        import contextlib
        lane = self.lane()
        lane.begin(None)
        lane.end()
        with contextlib.ExitStack() as reservation:
            self.hos.acquire(reservation, [self.hos.experiment_lock("gpu")])
            self.assertTrue(lane.reap())
            self.assertFalse(lane.held)
            self.assertTrue(self.hos.preempt_requested("gpu"))
            with self.assertRaises(gw.Unavailable):
                lane.begin(None)
        self.assertFalse(self.hos.preempt_requested("gpu"))

    def test_preempt_during_owner_probe_refuses_passthrough(self):
        import contextlib
        lane = self.lane()
        with contextlib.ExitStack() as reservation:
            def owner():
                self.hos.acquire(reservation, [self.hos.experiment_lock("gpu")])
                return True
            with patch.object(lane, "owner_running", side_effect=owner):
                with self.assertRaisesRegex(gw.Unavailable, "reserved"):
                    lane.begin(None)
            self.assertEqual(lane.status()["passthrough_active"], 0)

    def test_status_waits_for_request_being_admitted(self):
        lane = self.lane()
        probing, release, querying = threading.Event(), threading.Event(), threading.Event()
        snapshots = []

        def owner():
            probing.set()
            return release.wait(5)

        def status():
            querying.set()
            snapshots.append(lane.status())

        with patch.object(lane, "owner_running", side_effect=owner):
            request_thread = threading.Thread(target=lane.begin, daemon=True)
            status_thread = threading.Thread(target=status, daemon=True)
            request_thread.start()
            try:
                self.assertTrue(probing.wait(5))
                status_thread.start()
                self.assertTrue(querying.wait(5))
                status_thread.join(.05)
                self.assertTrue(status_thread.is_alive())
            finally:
                release.set()
                request_thread.join(5)
                if status_thread.ident is not None:
                    status_thread.join(5)
            self.assertFalse(request_thread.is_alive())
            self.assertFalse(status_thread.is_alive())
            self.assertEqual(snapshots[0]["passthrough_active"], 1)
            lane.end(passthrough=True)

    def test_requests_refused_while_experiment_holds_lease(self):
        import contextlib
        lane = self.lane()
        with contextlib.ExitStack() as exp:
            self.hos.acquire(exp, ["gpu"])
            with self.assertRaises(gw.Unavailable):
                lane.begin(None)
        self.assertFalse(lane.held)
        self.assertEqual(self.hos.lease_status("admission"), "free")

    def test_preempt_flag_refuses_new_load(self):
        lane = self.lane()
        lane.preempt_flag().touch()
        with self.assertRaises(gw.Unavailable):
            lane.begin(None)

    def test_npu_profile_follows_requested_model(self):
        lane = self.lane("npu")
        lane.begin(self.hos.NPU_PROFILES["balanced"]); lane.end()
        self.assertEqual(lane.profile, "balanced")
        lane.begin(self.hos.NPU_PROFILES["fast"]); lane.end()  # idle -> switch profile
        self.assertEqual(lane.profile, "fast")
        self.assertIn(("select", self.hos.NPU_PROFILES["fast"]), self.events)

    def test_npu_profile_switch_refused_while_active(self):
        lane = self.lane("npu")
        lane.begin(self.hos.NPU_PROFILES["balanced"])
        with self.assertRaises(gw.Unavailable):
            lane.begin(self.hos.NPU_PROFILES["fast"])

    def test_failed_start_releases_lease(self):
        def boom(*a, **k): raise RuntimeError("no model")
        self.hos.ready = boom
        lane = self.lane()
        with self.assertRaises(gw.Unavailable):
            lane.begin(None)
        self.assertEqual(self.hos.lease_status("gpu"), "free")
        self.assertEqual(self.hos.lease_status("model-start"), "free")

class ObserverTests(Base):
    def test_disabled_wrong_model_and_paused(self):
        import contextlib
        lane = self.lane("npu")
        with contextlib.ExitStack() as stack:
            with self.assertRaises(gw.Unavailable):
                lane.reserve_observer(stack, "wrong")
            lane.observer_profile = "balanced"
            with self.assertRaises(ValueError):
                lane.reserve_observer(stack, "wrong")
            (self.hos.CONFIG / "context-observer.paused").touch()
            with self.assertRaises(gw.Unavailable):
                lane.reserve_observer(stack, lane.observer_model())
        self.assertFalse(lane.held)
        self.assertEqual(self.hos.lease_status("agent-npu"), "free")

    def test_agent_has_priority_and_observer_releases_slot(self):
        import contextlib
        lane = self.lane("npu"); lane.observer_profile = "balanced"
        with contextlib.ExitStack() as active:
            self.hos.acquire(active, ["agent-npu"])
            with contextlib.ExitStack() as observer:
                with self.assertRaises(gw.Unavailable):
                    lane.reserve_observer(observer, lane.observer_model())
        with contextlib.ExitStack() as observer:
            lane.reserve_observer(observer, lane.observer_model())
            self.assertEqual(self.hos.lease_status("agent-npu"), "held")
        self.assertEqual(self.hos.lease_status("agent-npu"), "free")

    def test_warm_preempt_refuses_request(self):
        lane = self.lane("npu")
        lane.begin(self.hos.NPU_PROFILES["balanced"]); lane.end()
        lane.preempt_flag().touch()
        with self.assertRaises(gw.Unavailable):
            lane.begin(self.hos.NPU_PROFILES["balanced"])
        self.assertTrue(lane.reap())

    def test_http_observer_endpoint(self):
        up = HTTPServer(("127.0.0.1", 0), Upstream)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)
        self.hos.PORTS = {"gpu":1, "npu":up.server_address[1]}
        lane = self.lane("npu"); lane.observer_profile = "balanced"
        server = gw.ThreadingHTTPServer(("127.0.0.1", 0), type("Observer", (gw.Handler,), {"lane":lane}))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        c = HTTPConnection("127.0.0.1", server.server_address[1], timeout=2)
        self.addCleanup(c.close)
        c.request("GET", "/observer/v1/models")
        response = c.getresponse()
        self.assertEqual(response.status, 200)
        tag = json.loads(response.read())["data"][0]["id"]
        self.assertFalse(lane.held)
        payload = json.dumps({"model":tag, "messages":[{"role":"user","content":"synthetic fixture"}]})
        import contextlib
        with contextlib.ExitStack() as active:
            self.hos.acquire(active, ["agent-npu"])
            c.request("POST", "/observer/v1/chat/completions", payload, {"Content-Type":"application/json"})
            response = c.getresponse()
            self.assertEqual(response.status, 503)
            self.assertIn("Retry-After", dict(response.getheaders()))
            response.read()
        self.assertFalse(lane.held)
        c.request("POST", "/observer/v1/chat/completions", json.dumps({"model":"wrong", "messages":[]}), {"Content-Type":"application/json"})
        response = c.getresponse()
        self.assertEqual(response.status, 400)
        response.read()
        self.assertFalse(lane.held)
        c.request("POST", "/observer/v1/chat/completions", payload, {"Content-Type":"application/json"})
        response = c.getresponse()
        self.assertEqual(response.status, 200)
        body = json.loads(response.read())
        self.assertEqual(body["echo"]["model"], tag)
        for _ in range(100):
            if self.hos.lease_status("agent-npu") == "free": break
            time.sleep(.02)
        self.assertEqual(self.hos.lease_status("agent-npu"), "free")
        self.assertEqual(json.loads(self.hos.METRICS.read_text().splitlines()[-1])["source"], "observer")
        # Send only headers to prove the observer refuses the declared excess before reading it.
        c.putrequest("POST", "/observer/v1/chat/completions")
        c.putheader("Content-Length", str(524288 + 1))
        c.endheaders()
        with c.getresponse() as response:
            self.assertEqual(response.status, 413)
            self.assertEqual(response.getheader("Connection"), "close")
            self.assertLess(len(response.read()), 512)
        self.assertEqual(self.hos.lease_status("agent-npu"), "free")

class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(n)
        out = json.dumps({"echo": json.loads(body), "usage": {"prompt_tokens": 7, "completion_tokens": 3,
                                                         "prompt_tokens_details": {"cached_tokens": 5}}}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)

class ProxyTests(Base):
    def test_native_session_attribution_requires_one_agreeing_value_per_header(self):
        native = "ses_0123456789ABCDEFGHIJKLMNop"
        aliases = ("X-Opencode-Session", "X-Opencode-Session-Id", "X-Session-Affinity", "X-Session-Id")

        def capture(values):
            headers = Message()
            for name, value in values:
                headers[name] = value
            return gw.reported_opencode_session_sha256(headers)

        valid = [(name, native) for name in aliases]
        self.assertEqual(capture(valid), hashlib.sha256(native.encode("ascii")).hexdigest())
        invalid_ids = ("thread_123456789012", "ses_123", "ses_" + "X" * 65,
                       native + "\t", native + "," + native, native + "Ç")
        bad = ([], valid[:-1], [*valid, (aliases[0], native)], [*valid[:-1], (aliases[-1], native + "X")],
               *([(name, value) for name in aliases] for value in invalid_ids))
        for index, headers in enumerate(bad):
            with self.subTest(case=index):
                self.assertIsNone(capture(headers))

    def test_native_pi_session_digest_requires_one_canonical_uuid7(self):
        session = "019b0000-00ab-7000-8000-0123456789ab"
        headers = Message()
        headers["x-session-id"] = session
        self.assertEqual(gw.reported_pi_session_sha256(headers), hashlib.sha256(session.encode("ascii")).hexdigest())
        headers["X-Session-Id"] = session
        self.assertIsNone(gw.reported_pi_session_sha256(headers))
        invalid = (
            "", session.upper(), session.replace("-7000-", "-4000-"), session.replace("-8000-", "-c000-"),
            session.replace("-", ""), session.replace("00ab-", "00ab-ffff-"), session + " ", session + "," + session,
            "ses_0123456789ABCDEFGHIJKLMNop",
        )
        self.assertIsNone(gw.reported_pi_session_sha256(Message()))
        for value in invalid:
            with self.subTest(value=value):
                headers = Message()
                headers["X-Session-Id"] = value
                self.assertIsNone(gw.reported_pi_session_sha256(headers))

    def test_gpu_request_limit_preserves_exact_boundary_and_npu_forwarding(self):
        class DigestUpstream(Upstream):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                result = json.dumps({"size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)

        def listen(server):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
            return server.server_port

        limit = 8 * 1024 * 1024
        upstream = listen(HTTPServer(("127.0.0.1", 0), DigestUpstream))
        self.hos.PORTS = {"gpu": upstream, "npu": upstream}
        gpu = self.lane("gpu")
        gpu_handler = type("GpuCapGateway", (gw.Handler,), {"lane": gpu})
        gpu_port = listen(gw.ThreadingHTTPServer(("127.0.0.1", 0), gpu_handler))
        with patch.object(gpu, "begin", wraps=gpu.begin) as admission, closing(
                HTTPConnection("127.0.0.1", gpu_port, timeout=2)) as client:
            client.putrequest("POST", "/v1/chat/completions")
            client.putheader("Content-Length", str(limit + 1))
            client.endheaders()
            with client.getresponse() as response:
                self.assertEqual(response.status, 413)
                self.assertEqual(response.getheader("Connection"), "close")
                self.assertIn("8 MiB", json.loads(response.read())["error"]["message"])
            admission.assert_not_called()
            self.assertFalse(gpu.held)

        def png_chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        width, height = 1920, 1024
        pixels = (b"\0" + b"\x10\x40\x70" * width) * height
        png = (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
               + png_chunk(b"IDAT", zlib.compress(pixels, level=0)) + png_chunk(b"IEND", b""))
        image = "data:image/png;base64," + base64.b64encode(png).decode()
        payload = json.dumps({"model": "hos-qwen4", "messages": [{"role": "user", "content": [
            {"type": "text", "text": "Describe the fixture image."}, {"type": "image_url", "image_url": {"url": image}},
        ]}]}).encode()
        self.assertGreater(len(payload), 7 << 20)
        self.assertLess(len(payload), limit)
        payload = payload.ljust(limit)
        npu_handler = type("NpuGateway", (gw.Handler,), {"lane": self.lane("npu")})
        npu_port = listen(gw.ThreadingHTTPServer(("127.0.0.1", 0), npu_handler))
        for backend, port, body in (("gpu", gpu_port, payload), ("npu", npu_port, b"{}".ljust(limit + 1))):
            with self.subTest(backend=backend), closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
                with client.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read()), {"size": len(body), "sha256": hashlib.sha256(body).hexdigest()})

    def test_http_framing_keeps_long_vision_and_preserves_partial_failure(self):
        frame = b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'

        class FramedUpstream(Upstream):
            def do_POST(self):
                if self.path != "/v1/completions":
                    return super().do_POST()
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(frame) + 32))
                self.end_headers()
                self.wfile.write(frame)

        def listen(server):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
            return server.server_port

        upstream = listen(HTTPServer(("127.0.0.1", 0), FramedUpstream))
        self.hos.PORTS = {"gpu": upstream}
        lane = self.lane()
        handler = type("FramingGateway", (gw.Handler,), {"lane": lane})
        proxy = listen(gw.ThreadingHTTPServer(("127.0.0.1", 0), handler))
        address = ("127.0.0.1", proxy)

        with self.subTest(case="truncated request"), closing(socket.create_connection(address, timeout=2)) as sock:
            sock.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\nContent-Length: 15\r\n\r\n{}")
            sock.shutdown(socket.SHUT_WR)
            with HTTPResponse(sock) as response:
                response.begin()
                self.assertEqual(response.status, 400)
                self.assertEqual(response.getheader("Connection"), "close")
                self.assertLess(len(response.read()), 512)
            self.assertEqual(self.events, [])

        with self.subTest(case="truncated upstream"), closing(HTTPConnection(*address, timeout=2)) as client:
            client.request("POST", "/v1/completions", body=b"{}")
            with client.getresponse() as response:
                self.assertEqual(response.status, 200)
                with self.assertRaises(IncompleteRead) as truncated:
                    response.read()
                self.assertEqual(truncated.exception.partial, frame)
            self.assertFalse(self.hos.METRICS.exists())

        with self.subTest(case="long vision request"), closing(HTTPConnection(*address, timeout=2)) as client:
            image = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
                     "AAAADUlEQVR4nGNgYGD4DwABBAEAX+XDSwAAAABJRU5ErkJggg==")
            payload = {"model": "hos-qwen4", "messages": [{"role": "user", "content": [
                {"type": "text", "text": " note" * 110000}, {"type": "image_url", "image_url": {"url": image}},
            ]}]}
            client.request("POST", "/v1/chat/completions", body=json.dumps(payload),
                           headers={"Content-Type": "application/json"})
            with client.getresponse() as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["echo"], payload)

    def test_proxy_forwards_and_503s_when_reserved(self):
        up = HTTPServer(("127.0.0.1", 0), Upstream); threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.shutdown)
        self.hos.PORTS = {"gpu": up.server_address[1], "npu": 1}
        self.hos.METRICS = Path(self.tmp.name) / "metrics.jsonl"
        lane = self.lane()
        server = gw.ThreadingHTTPServer(("127.0.0.1", 0), type("H", (gw.Handler,), {"lane": lane}))
        threading.Thread(target=server.serve_forever, daemon=True).start(); self.addCleanup(server.shutdown)
        c = HTTPConnection("127.0.0.1", server.server_address[1])
        c.request("POST", "/v1/chat/completions", json.dumps({"model": "hos-qwen4"}), {"Content-Type": "application/json"})
        r = c.getresponse(); self.assertEqual(r.status, 200); self.assertEqual(json.loads(r.read())["echo"]["model"], "hos-qwen4")
        for _ in range(100):  # the handler thread finishes its bookkeeping just after the client sees the body
            if lane.active == 0:
                break
            time.sleep(0.02)
        self.assertEqual(lane.active, 0); self.assertTrue(lane.held)
        row = json.loads(self.hos.METRICS.read_text().splitlines()[0])
        self.assertEqual((row["backend"], row["prompt_tokens"], row["completion_tokens"], row["cached_tokens"], row["status"]),
                         ("gpu", 7, 3, 5, 200))
        import argparse, io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.hos.stats(argparse.Namespace(json=True))
        self.assertEqual(json.loads(buf.getvalue())["gpu"]["completion_tokens"], 3)
        lane.preempt_flag().touch(); lane.reap()
        lane.preempt_flag().touch()
        c = HTTPConnection("127.0.0.1", server.server_address[1])
        c.request("POST", "/v1/chat/completions", json.dumps({"model": "hos-qwen4"}), {"Content-Type": "application/json"})
        r = c.getresponse(); self.assertEqual(r.status, 503); self.assertIn("Retry-After", dict(r.getheaders()))

    def test_gufo_cache_timing_may_arrive_separately_from_usage(self):
        usage = b'data: {"usage":{"prompt_tokens":9,"completion_tokens":2,"prompt_tokens_details":{"cached_tokens":5}}}\n\n'
        timing = b'data: {"timings":{"cache_n":7}}\n\n'
        self.assertEqual(gw.extract_usage(usage + timing)["cached_tokens"], 7)
        self.assertEqual(gw.extract_usage(timing), {"cached_tokens": 7})
        self.assertEqual(gw.extract_usage(b'{"timings":{"cache_n":0}}'), {"cached_tokens": 0})
        self.assertEqual(gw.extract_usage(b'{"timings":{"cache_n":false}}'), {})
        self.assertEqual(gw.extract_usage(usage + b'data: {"timings":{"cache_n":-1}}\n\n')["cached_tokens"], 5)

    def test_extract_usage_from_sse_stream(self):
        body = b'data: {"choices":[]}\n\ndata: {"usage":{"prompt_tokens":4,"completion_tokens":2}}\n\ndata: [DONE]\n\n'
        self.assertEqual(gw.extract_usage(body), {"prompt_tokens": 4, "completion_tokens": 2, "reasoning_tokens": None})
        self.assertEqual(gw.extract_usage(body, strict=True), {"prompt_tokens": 4, "completion_tokens": 2})
        self.assertEqual(gw.extract_usage(b"not json"), {})

    def test_models_listed_without_loading(self):
        lane = self.lane()
        server = gw.ThreadingHTTPServer(("127.0.0.1", 0), type("H", (gw.Handler,), {"lane": lane}))
        threading.Thread(target=server.serve_forever, daemon=True).start(); self.addCleanup(server.shutdown)
        c = HTTPConnection("127.0.0.1", server.server_address[1]); c.request("GET", "/v1/models")
        r = c.getresponse(); self.assertEqual(json.loads(r.read())["data"][0]["id"], "hos-qwen4")
        self.assertFalse(lane.held)

class SlowUpstream(BaseHTTPRequestHandler):
    delay = 0.4
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); self.rfile.read(n)
        time.sleep(self.delay)
        out = json.dumps({"ok": True}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)

class PassthroughTests(Base):
    """Shared mode: the lease (and the model server) belongs to another process; the gateway only
    forwards requests to it, tracks them, and never runs the lifecycle of this lane."""

    def _owner_up(self):
        """Another process holds this lane's lease and its model server answers."""
        self.hos.port_open = lambda b: True
        def fake_ctl(*a, **k):
            self.events.append(("ctl",) + a)
            return types.SimpleNamespace(stdout="active\n")
        self.hos.ctl = fake_ctl

    def _server(self, lane):
        server = gw.ThreadingHTTPServer(("127.0.0.1", 0), type("H", (gw.Handler,), {"lane": lane}))
        threading.Thread(target=server.serve_forever, daemon=True).start(); self.addCleanup(server.shutdown)
        return server

    def test_begin_passthroughs_when_owner_holds_lease(self):
        import contextlib
        lane = self.lane()
        self._owner_up()
        with contextlib.ExitStack() as owner:
            self.hos.acquire(owner, ["gpu"])
            self.assertTrue(lane.begin("hos-qwen4"))  # True = served by passthrough
            self.assertEqual((lane.passthrough_active, lane.active, lane.held), (1, 0, False))
            lane.end(passthrough=True)
        self.assertEqual(lane.passthrough_active, 0)
        self.assertFalse(lane.held)
        self.assertEqual(self.hos.lease_status("gpu"), "free")  # passthrough never touches the lease
        self.assertNotIn(("ctl", "start", "hos-gpu.service"), self.events)  # and no lifecycle at all
        self.assertNotIn(("stop", "gpu"), self.events)

    def test_owner_probe_failure_never_passthroughs(self):
        import contextlib
        lane = self.lane()
        self.hos.port_open = lambda b: True
        # Base's ctl returns None: the owner probe raises inside owner_running() and must read as "not verifiable"
        with contextlib.ExitStack() as owner:
            self.hos.acquire(owner, ["gpu"])
            with self.assertRaises(gw.Unavailable):  # lease held elsewhere, owner unconfirmed -> no passthrough
                lane.begin(None)
        self.assertEqual(lane.passthrough_active, 0)
        self.assertFalse(lane.held)
        self.assertNotIn(("ctl", "start", "hos-gpu.service"), self.events)  # an unverified owner never triggers a start

    def test_stale_preempt_flag_of_dead_owner_is_ignored(self):
        import subprocess
        proc = subprocess.Popen(["true"]); proc.wait()
        lane = self.lane()
        self._owner_up()
        lane.preempt_flag().write_text(str(proc.pid))
        lane.begin(None)  # dead owner: flag ignored, request served
        lane.end()
        self.assertTrue(lane.preempt_flag().exists())

    def test_preempt_flag_refuses_passthrough_too(self):
        import contextlib
        lane = self.lane()
        self._owner_up()
        lane.preempt_flag().touch()
        with contextlib.ExitStack() as owner:
            self.hos.acquire(owner, ["gpu"])
            with self.assertRaises(gw.Unavailable):  # an experiment draining this lane refuses passthrough as well
                lane.begin(None)
        self.assertEqual(lane.passthrough_active, 0)

    def test_http_passthrough_forwards_without_lifecycle(self):
        import contextlib
        up = HTTPServer(("127.0.0.1", 0), Upstream); threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.shutdown)
        self.hos.PORTS = {"gpu": up.server_address[1], "npu": 1}
        self._owner_up()
        lane = self.lane()
        server = self._server(lane)
        c = HTTPConnection("127.0.0.1", server.server_address[1]); self.addCleanup(c.close)
        with contextlib.ExitStack() as owner:
            self.hos.acquire(owner, ["gpu"])
            c.request("POST", "/v1/chat/completions", json.dumps({"model": "hos-qwen4"}), {"Content-Type": "application/json"})
            r = c.getresponse()
            self.assertEqual(r.status, 200)
            self.assertEqual(json.loads(r.read())["echo"]["model"], "hos-qwen4")
        for _ in range(100):  # the handler thread finishes its bookkeeping just after the client sees the body
            if lane.passthrough_active == 0:
                break
            time.sleep(0.02)
        self.assertEqual((lane.passthrough_active, lane.active, lane.held), (0, 0, False))
        self.assertNotIn(("ctl", "start", "hos-gpu.service"), self.events)
        self.assertNotIn(("stop", "gpu"), self.events)

    def test_http_dead_owner_server_gets_clean_503(self):
        import contextlib
        self._owner_up()
        self.hos.PORTS = {"gpu": 1, "npu": 1}  # the owner's server died: nothing listens anymore
        lane = self.lane()
        server = self._server(lane)
        c = HTTPConnection("127.0.0.1", server.server_address[1]); self.addCleanup(c.close)
        with contextlib.ExitStack() as owner:
            self.hos.acquire(owner, ["gpu"])
            c.request("POST", "/v1/chat/completions", json.dumps({"model": "hos-qwen4"}), {"Content-Type": "application/json"})
            r = c.getresponse()
            self.assertEqual(r.status, 503)
            self.assertIn("no longer running", json.loads(r.read())["error"]["message"])
            self.assertEqual(dict(r.getheaders()).get("Retry-After"), "5")  # retryable, not a permanent failure
        for _ in range(100):
            if lane.passthrough_active == 0:
                break
            time.sleep(0.02)
        self.assertEqual(lane.passthrough_active, 0)  # the counter always comes back down
        self.assertFalse(lane.held)
        self.assertEqual(self.hos.lease_status("gpu"), "free")
        self.assertNotIn(("stop", "gpu"), self.events)

    def test_status_reports_passthrough_fields_and_inflight(self):
        import contextlib
        up = HTTPServer(("127.0.0.1", 0), SlowUpstream); threading.Thread(target=up.serve_forever, daemon=True).start()
        self.addCleanup(up.shutdown)
        self.hos.PORTS = {"gpu": up.server_address[1], "npu": 1}
        self._owner_up()
        lane = self.lane()
        server = self._server(lane)
        def get_status():
            conn = HTTPConnection("127.0.0.1", server.server_address[1])
            try:
                conn.request("GET", "/hos/status")
                return json.loads(conn.getresponse().read())
            finally:
                conn.close()
        with contextlib.ExitStack() as owner:
            self.hos.acquire(owner, ["gpu"])
            st = get_status()
            self.assertEqual((st["backend"], st["held"], st["active"], st["passthrough_active"], st["passthrough"]),
                             ("gpu", False, 0, 0, False))
            done = threading.Event()
            def fire():
                conn = HTTPConnection("127.0.0.1", server.server_address[1])
                try:
                    conn.request("POST", "/v1/chat/completions", json.dumps({"model": "hos-qwen4"}),
                                 {"Content-Type": "application/json"})
                    conn.getresponse().read()
                finally:
                    conn.close(); done.set()
            t = threading.Thread(target=fire); t.start()
            seen = False
            for _ in range(200):
                if get_status()["passthrough_active"] == 1:
                    seen = True
                    break
                time.sleep(0.02)
            self.assertTrue(seen, "in-flight passthrough never showed up in /hos/status")
            st = get_status()
            self.assertTrue(st["passthrough"])
            self.assertEqual(st["active"], 0)  # passthrough is not counted as activity on this lane
            self.assertTrue(done.wait(10)); t.join(10)
            for _ in range(100):
                if get_status()["passthrough_active"] == 0:
                    break
                time.sleep(0.02)
            self.assertEqual(get_status()["passthrough_active"], 0)
        self.assertFalse(lane.held)
        self.assertNotIn(("ctl", "start", "hos-gpu.service"), self.events)

if __name__ == "__main__":
    unittest.main()
