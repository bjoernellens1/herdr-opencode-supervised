import importlib.machinery, importlib.util, json, tempfile, threading, time, unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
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

    def test_preempt_flag_unloads_idle_model_at_once(self):
        lane = self.lane()
        lane.begin(None); lane.end()
        lane.preempt_flag().touch()
        self.assertTrue(lane.reap())
        self.assertEqual(self.hos.lease_status("gpu"), "free")
        self.assertFalse(lane.preempt_flag().exists())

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
        self.addCleanup(up.shutdown)
        self.hos.PORTS = {"gpu":1, "npu":up.server_address[1]}
        lane = self.lane("npu"); lane.observer_profile = "balanced"
        server = gw.ThreadingHTTPServer(("127.0.0.1", 0), type("Observer", (gw.Handler,), {"lane":lane}))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        c = HTTPConnection("127.0.0.1", server.server_address[1])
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

class Upstream(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); body = self.rfile.read(n)
        out = json.dumps({"echo": json.loads(body), "usage": {"prompt_tokens": 7, "completion_tokens": 3,
                                                         "prompt_tokens_details": {"cached_tokens": 5}}}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)

class ProxyTests(Base):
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

    def test_extract_usage_from_sse_stream(self):
        body = b'data: {"choices":[]}\n\ndata: {"usage":{"prompt_tokens":4,"completion_tokens":2}}\n\ndata: [DONE]\n\n'
        self.assertEqual(gw.extract_usage(body), {"prompt_tokens": 4, "completion_tokens": 2, "cached_tokens": 0, "reasoning_tokens": None})
        self.assertEqual(gw.extract_usage(body, strict=True), {"prompt_tokens": 4, "completion_tokens": 2})
        self.assertEqual(gw.extract_usage(b"not json"), {})

    def test_models_listed_without_loading(self):
        lane = self.lane()
        server = gw.ThreadingHTTPServer(("127.0.0.1", 0), type("H", (gw.Handler,), {"lane": lane}))
        threading.Thread(target=server.serve_forever, daemon=True).start(); self.addCleanup(server.shutdown)
        c = HTTPConnection("127.0.0.1", server.server_address[1]); c.request("GET", "/v1/models")
        r = c.getresponse(); self.assertEqual(json.loads(r.read())["data"][0]["id"], "hos-qwen4")
        self.assertFalse(lane.held)

if __name__ == "__main__":
    unittest.main()
