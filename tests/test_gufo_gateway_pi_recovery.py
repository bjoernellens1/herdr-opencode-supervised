import hashlib
import io
import runpy
import unittest
from pathlib import Path
from unittest.mock import Mock


RUNNER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/gufo-gateway-pi-recovery.py"))
NativeBackend = RUNNER["NativeBackend"]
LOSS_EVENTS = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/gufo-managed-device-loss.py"))["loss_events"]
HTTP_RESPONSE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/hos-gateway"))["PiHTTPResponse"]


class NativeStopTests(unittest.TestCase):
    def setUp(self):
        self.unit = Mock()
        hooks = {"STALL": {}, "SCOPE": {"OFF": ("inactive", "failed"), "UNIT": "hos-gpu.service"}}
        self.backend = NativeBackend(hooks, self.unit, Mock(), None, 16)
        self.backend.off = Mock(return_value={"off": True})
        self.backend.identity = Mock(return_value={"unit": ["owned-invocation", 81, "start", "/owned"],
                                                   "gufo": ["owned-container", 91, "start", "/owned-container"]})

    def state(self, name="active", invocation="owned-invocation", pid="81"):
        self.unit.effects.service.return_value = {"ActiveState": name, "InvocationID": invocation, "MainPID": pid}

    def test_exact_native_scope_and_container_are_checked_before_stop(self):
        self.state()
        self.backend.identity.side_effect = lambda: {
            "unit": ["owned-invocation", 81, "start", "/owned"], "gufo": ["owned-container", 91, "start", "/owned-container"],
        } if not self.unit.ctl.called else self.fail("unit stopped before exact owner check")
        self.assertEqual(self.backend.transition("/fixture/stop"), {"off": True})
        self.unit.staged.assert_called_once_with()
        self.backend.identity.assert_called_once_with()
        self.unit.ctl.assert_called_once_with("stop", "hos-gpu.service")
        self.backend.off.assert_called_once_with()

    def test_foreign_invocation_pid_and_container_are_refused(self):
        for invocation, pid in (("foreign", "81"), ("owned-invocation", "99")):
            with self.subTest(invocation=invocation, pid=pid):
                self.state(invocation=invocation, pid=pid)
                with self.assertRaisesRegex(RuntimeError, "owner changed"):
                    self.backend.transition("/fixture/stop")
        self.state()
        self.backend.identity.side_effect = RuntimeError("container changed")
        with self.assertRaisesRegex(RuntimeError, "container changed"):
            self.backend.transition("/fixture/stop")
        self.unit.ctl.assert_not_called()
        self.backend.off.assert_not_called()

    def test_already_off_only_checks_cleanup(self):
        for state in ("inactive", "failed"):
            with self.subTest(state=state):
                self.state(name=state)
                self.assertEqual(self.backend.transition("/fixture/stop"), {"off": True})
        self.backend.identity.assert_not_called()
        self.unit.ctl.assert_not_called()

    def test_replacement_refuses_without_verified_native_failure(self):
        self.backend.owners = [{"unit": ["owned-invocation"]}]
        self.backend.requests = [{}, {}]
        self.backend.guard = Mock()
        with self.assertRaisesRegex(RuntimeError, "drained native backend failure"):
            self.backend.transition("/fixture/start")
        self.unit.ctl.assert_not_called()

    def test_model_inventory_is_available_only_for_the_attested_profile(self):
        self.assertEqual(self.backend.control("/v1/models"), {"data": [{"id": RUNNER["MODEL"]}]})
        self.backend.identity.assert_called_once_with(profile=True)
        self.backend.identity.side_effect = RuntimeError("model profile changed")
        with self.assertRaisesRegex(RuntimeError, "model profile changed"):
            self.backend.control("/v1/models")



class PiHipIngressTests(unittest.TestCase):
    def test_only_the_named_registered_pi_route_contributes_ingress_evidence(self):
        scope = Mock(hos=Mock(PI_SHARED_CHAT="/observer/pi-shared/v1/chat/completions"), ingress=[])
        handler = Mock(command="POST", path=scope.hos.PI_SHARED_CHAT,
                       headers={"X-HOS-Shared-Worker": RUNNER["NAME"], "X-HOS-Shared-Registration": "fixture-token"})
        RUNNER["Worker"].observe_request(scope, handler, b"{}")
        self.assertEqual(scope.ingress, [hashlib.sha256(b"{}").hexdigest()])
        for name in ("X-HOS-Shared-Worker", "X-HOS-Shared-Registration"):
            with self.subTest(header=name):
                headers = handler.headers.copy()
                del headers[name]
                with self.assertRaisesRegex(RuntimeError, "registered Pi HIP lane"):
                    RUNNER["Worker"].observe_request(scope, Mock(command="POST", path=handler.path, headers=headers), b"{}")
        RUNNER["Worker"].observe_request(scope, Mock(command="GET", path="/ready"), None)
        self.assertEqual(len(scope.ingress), 1)


class NativeHipResponseTests(unittest.TestCase):
    def test_pi_hip_stream_requires_typed_error_and_complete_terminal_framing(self):
        classify = RUNNER["require_hip_loss_stream"]
        stream = b'data: {"error":{"code":"device_lost"}}\n\ndata: [DONE]\n\n'
        classify(stream, {"truncated": False, "sse_done": True})
        for framing in ({"truncated": True, "sse_done": True}, {"truncated": False, "sse_done": False}):
            with self.subTest(framing=framing), self.assertRaisesRegex(RuntimeError, "incomplete"):
                classify(stream, framing)
        with self.assertRaisesRegex(RuntimeError, "did not contain device_lost"):
            classify(stream.replace(b"device_lost", b"overloaded"), {"truncated": False, "sse_done": True})

    def test_only_a_complete_typed_native_503_qualifies(self):
        classify = RUNNER["require_typed_hip_loss"]
        typed = b'{"error":{"code":"device_lost"}}'
        classify(503, "application/json; charset=utf-8", typed, False)
        refused = (
            (200, "text/event-stream", typed, False),
            (503, "text/html", typed, False),
            (503, "application/json", typed, True),
            (503, "application/json", b'{"error":{"code":"overloaded"}}', False),
            (503, "application/json", b'{"error":"device_lost"}', False),
        )
        for response in refused:
            with self.subTest(response=response), self.assertRaisesRegex(RuntimeError, "device_lost"):
                classify(*response)

    def test_typed_failure_still_checks_exact_journal_and_native_exit(self):
        checks = {"STALL": {}, "journal": Mock(return_value=[{"MESSAGE": "fault"}])}
        witness = Mock(return_value={"exit_status": 75, "native_confirmed_loss": True})
        backend = NativeBackend(checks, Mock(), Mock(), Path("/private/markers"), 16,
                                opencode=True, deliver_fault=True, hip_loss={"NATIVE": {"loss_receipt": witness}})
        backend.owners = [{"unit": ["held-invocation"]}]
        backend.requests = [{"request_id": "r1"}, {"request_id": "r2"}]
        backend.fault_http = {"status": 503}
        backend.verify_posts = Mock()
        self.assertEqual(backend.verify_old(None, "r2"), witness.return_value)
        witness.assert_called_once_with("held-invocation", "r2", Path("/private/markers"),
                                        route="/v1/chat/completions", status=503)
        checks["journal"].assert_called_once_with("held-invocation")
        backend.verify_posts.assert_called_once_with([{"MESSAGE": "fault"}], backend.requests)

    def test_native_sse_correlation_requires_exact_status_route_request_and_stream_error(self):
        chat = "/v1/chat/completions"
        received = f"request=r20 event=received method=POST path={chat} body_bytes=7290"
        finished = (f"request=r20 event=completed method=POST path={chat} status=200 duration_ms=12.0 "
                    "outcome=stream_error  error_code=device_lost")
        loss = "event=device_lost remedy=restart reason=Qwen4 prefill: unspecified launch failure"
        shutdown = "event=device_lost_shutdown exit_status=75 timeout_s=10"
        self.assertEqual(LOSS_EVENTS("\n".join((received, finished, loss, shutdown, finished)), "r20", chat, 200),
                         ("Qwen4 prefill: unspecified launch failure", "stream_error"))
        for changed in (finished.replace("r20", "r21"), finished.replace("status=200", "status=503"),
                        finished.replace(chat, "/v1/completions"), finished.replace("stream_error", "completed"),
                        finished.replace("error_code=device_lost", "error_code=overloaded")):
            with self.subTest(changed=changed), self.assertRaisesRegex(RuntimeError, "correlate"):
                LOSS_EVENTS("\n".join((received, changed, loss, shutdown)), "r20", chat, 200)

    def test_http_and_sse_completeness_are_recorded_independently(self):
        error = b'data: {"error":{"code":"device_lost"}}\n\n'
        chunk = b"%x\r\n" % len(error) + error + b"\r\n"
        cases = (
            (b"Transfer-Encoding: chunked", chunk + b"0\r\n\r\n", "chunked", False, error),
            (b"Transfer-Encoding: chunked", chunk, "chunked", True, error),
            (b"Transfer-Encoding: chunked", chunk[:-5], "chunked", True, error[:-3]),
            (b"Content-Length: 100", error, "content-length", True, error),
            (b"Connection: close", error, "close-delimited", False, error),
        )
        for header, wire, framing, truncated, expected in cases:
            with self.subTest(header=header, truncated=truncated, length=len(expected)):
                raw = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n" + header + b"\r\n\r\n" + wire
                response = HTTP_RESPONSE(Mock(makefile=Mock(return_value=io.BytesIO(raw))), method="POST")
                response.begin()
                body, receipt = RUNNER["read_hip_response"](response, "text/event-stream")
                self.assertEqual(body, expected)
                self.assertEqual(receipt["body_sha256"], hashlib.sha256(expected).hexdigest())
                self.assertEqual((receipt["http_framing"], receipt["truncated"], receipt["sse_done"]),
                                 (framing, truncated, False))

    def test_bridge_preserves_native_status_payload_and_terminal_chunk_only_if_present(self):
        body = b'data: {"error":{"code":"device_lost"}}\n\ndata: [DONE]\n\n'
        for truncated in (False, True):
            with self.subTest(truncated=truncated):
                bridge = Mock(wfile=io.BytesIO())
                RUNNER["Bridge"].respond_hip_fault(bridge, (200, "text/event-stream", body),
                                                   {"http_framing": "chunked", "truncated": truncated})
                bridge.send_response.assert_called_once_with(200)
                bridge.send_header.assert_any_call("Transfer-Encoding", "chunked")
                wire = bridge.wfile.getvalue()
                self.assertEqual(wire, b"%x\r\n" % len(body) + body + b"\r\n" + (b"" if truncated else b"0\r\n\r\n"))
