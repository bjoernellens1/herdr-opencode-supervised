"""Private HTTP exercise of the automatic gateway recovery orchestration."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
RUNNER = runpy.run_path(str(ROOT / "docs/bench/gufo-gateway-scheduler-recovery.py"))["exercise"].__globals__
GATEWAY = runpy.run_path(str(ROOT / "scripts/hos-gateway"))
HOLD = {"pid": 42, "scheduler_tid": 43, "monotonic_ns": 10_000_000_000}


class GufoFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        data = json.loads(self.rfile.read(length))
        posts = self.server.owner.posts[self.server.epoch]
        request = f"r{len(posts) + 1}"
        posts.append((request, self.path, length))
        self.send_response(200)
        self.send_header("X-Request-ID", request)
        if data["stream"]:
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b": native-progress-heartbeat\n\n")
            self.wfile.flush()
            self.server.release.wait(5)
        else:
            body = json.dumps({"usage": {"completion_tokens": 32}, "timings": {"draft_n": 5}}).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


class FakeUnit:
    def __init__(self, state, *, reason):
        self.hos = GATEWAY["load_hos"]()
        self.hos.STATE = state
        self.hos.METRICS = state / "metrics.jsonl"
        self.hos.PORTS = {"gpu": 0}
        self.hos.ctl, self.hos.stop = self.ctl, self.stop
        self.hos.assert_off = self.assert_off
        self.hos.ready = lambda _backend, _model: None
        self.hos.host_env = lambda: {}
        self.hos.check_memory = lambda _backend, _settings: None
        self.hos.require_local_gpu_model = lambda: None
        self.posts, self.launches = {}, {}
        self.server = None
        self.allowed = False
        self.reason = reason

    def private_lane(self, gateway):
        lane = gateway["Lane"](self.hos, "gpu")
        handler = type("CpuRecoveryGateway", (gateway["Handler"],), {"lane": lane})
        return lane, handler

    def ctl(self, command, suffix):
        assert (command, suffix) == ("start", "hos-gpu.service")
        self.assert_off("gpu")
        phase = "fresh" if self.launches else "fault"
        assert phase == "fault" or self.allowed
        epoch = ("2" if self.allowed else "1") * 32
        self.launches[phase] = {"invocation": epoch}
        self.posts[epoch] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", self.hos.PORTS["gpu"]), GufoFixture)
        self.server.daemon_threads = True
        self.server.epoch, self.server.owner, self.server.release = epoch, self, threading.Event()
        self.hos.PORTS["gpu"] = self.server.server_port
        self.worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        self.worker.start()

    def assert_off(self, _backend):
        assert self.server is None

    def stop(self, _backend):
        if self.server is not None:
            self.server.release.set()
            self.server.shutdown()
            self.server.server_close()
            self.worker.join(timeout=3)
            self.server = None

    def attest(self, phase):
        return self.launches[phase]

    def launch(self, phase):
        return self.launches.get(phase)

    def allow_fresh(self):
        self.assert_off("gpu")
        self.allowed = True

    def journal(self, epoch):
        def line(message, us):
            return {"MESSAGE": message, "__MONOTONIC_TIMESTAMP": str(us)}

        rows = [line(f"request={req} event=received method=POST path={path} body_bytes={size}", 9_000_000)
                for req, path, size in self.posts[epoch]]
        if epoch == "1" * 32:
            rows.extend([line(f"event=device_lost remedy=restart reason={self.reason}", 72_000_000),
                         line("event=device_lost_shutdown exit_status=75 timeout_s=10", 72_100_000)])
        return rows


class GatewaySchedulerRecovery(unittest.TestCase):
    def scripted(self, reason):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            unit = FakeUnit(root / "state", reason=reason)
            self.addCleanup(unit.stop, "gpu")
            scope = SimpleNamespace(mem_available_gib=lambda: 99)
            with patch.dict(RUNNER, {"journal": unit.journal}), patch.dict(RUNNER["STALL"], {
                    "wait_hold": lambda *_args: HOLD, "wait_exit": lambda *_args: unit.stop("gpu")}):
                if reason != "scheduler made no progress for 60000 ms":
                    with self.assertRaisesRegex(RuntimeError, "exact native scheduler watchdog event"):
                        RUNNER["exercise"](unit, GATEWAY, scope, root, 16)
                    self.assertFalse(unit.allowed)
                    self.assertEqual(list(unit.launches), ["fault"])
                    return
                result = RUNNER["exercise"](unit, GATEWAY, scope, root, 16)
            self.assertEqual(list(unit.launches), ["fault", "fresh"])
            self.assertEqual([len(items) for items in unit.posts.values()], [2, 1])
            self.assertEqual(result["native_stall"]["exit_status"], 75)
            self.assertEqual(result["private_reservation"]["upstream_posts_received"], 0)
            self.assertTrue(result["private_reservation"]["same_private_lease"])
            self.assertFalse(result["gateway_replayed_failed_requests"])

    def test_exact_private_http_gateway_replaces_only_the_fresh_request(self):
        self.scripted("scheduler made no progress for 60000 ms")

    def test_unrelated_native_loss_never_authorizes_recovery(self):
        self.scripted("unrelated device loss")


if __name__ == "__main__":
    unittest.main()
