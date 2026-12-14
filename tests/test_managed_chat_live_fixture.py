"""CPU controls for hardware-backed Agent Chat fixture stream evidence."""

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import runpy
import socketserver
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


with patch.object(sys, "path", [str(Path(__file__).parent / "fixtures"), *sys.path]):
    import private_hos_managed_chat_panel as panel
    from private_hos_managed_chat import LIVE_PROMPT, LiveUpstream
    from private_hos_managed_chat_panel import matching_stop_scope, score_npu_stop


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


class InstalledPiPanelEvidence(unittest.TestCase):
    def test_explicit_mode_routes_installed_commands_through_private_q4_relay(self):
        args = SimpleNamespace(hc=Path("/hc"), opencode=None, pi_package=Path("/pi"), installed_lib=Path("/lib/hos"),
                               live_q4=False, live_npu=False, live_installed_pi_q4=True)
        commands = Path("/bin")
        installed = {"installed_assets_sha256": {"hos": "hash"}, "installed_command_paths": ["/bin/hos"]}
        with patch.object(panel, "LIVE_SOCKET") as relay, patch.object(panel, "panel_driver") as driver, \
                patch.object(panel, "installed_evidence", return_value=(commands, installed)) as verify, \
                patch.object(panel, "probe", return_value={"same_pi_session_continued": True}) as probe:
            relay.is_socket.return_value = True
            observed = panel.probe_panel(args)
        verify.assert_called_once_with(args.installed_lib)
        probe.assert_called_once_with(args.hc, None, drive=driver.return_value, pi_package=args.pi_package,
                                      backend="gpu", unix_upstream=relay, scripts=args.installed_lib, commands=commands)
        self.assertEqual(observed, {"same_pi_session_continued": True, **installed, "installed_mod_matches_builder": True})

    def test_explicit_mode_rejects_missing_assets_and_opencode(self):
        common = ["panel", "--hc", "/hc", "--herdr-app", "/app", "--mod", "/mod",
                  "--display-tools", "/display", "--output-dir", "/proof"]
        installed = ["--installed-lib", "/lib/hos", "--installed-mod", "/installed-mod"]
        for options, message in (
            (["--live-installed-pi-q4", "--pi-package", "/pi"], "requires --pi-package, --installed-lib"),
            (["--live-installed-pi-q4", "--opencode", "/oc", *installed], "requires --pi-package, --installed-lib"),
            (["--live-q4", "--pi-package", "/pi", *installed], "use --live-installed-pi-q4"),
            (["--live-npu", "--opencode", "/oc", *installed], "use --live-installed-pi-q4"),
        ):
            with self.subTest(options=options), patch.object(sys, "argv", [*common, *options]), \
                    patch.object(sys, "stderr", new_callable=io.StringIO) as stderr:
                with self.assertRaises(SystemExit) as failure:
                    panel.main()
                self.assertEqual(failure.exception.code, 2)
                self.assertIn(message, stderr.getvalue())

    def test_hardware_receipt_requires_same_installed_assets_commands_and_mod(self):
        installed = {"installed_assets_sha256": {"hos": "hash"}, "installed_command_paths": ["/bin/hos"]}
        result = {**installed, "installed_mod_matches_builder": True}
        runtime = {"agent-chat.js": "runtime", "lib": None, "lib/widget.js": "widget"}
        editor = {"jsconfig.json": "editor"}
        manifest = {**runtime, **editor}
        with tempfile.TemporaryDirectory() as output:
            output = Path(output)
            mod = output / "installed-mod-sha256.json"
            mod.write_text(json.dumps({"runtime": runtime, "generated_editor": editor}))
            panel.verify_installed_panel_receipt(result, output, installed, manifest)
            for key, changed in (("installed_assets_sha256", {}), ("installed_command_paths", ["/hos/scripts/hos"])):
                with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, "exact verified installed HOS"):
                    panel.verify_installed_panel_receipt({**result, key: changed}, output, installed, manifest)
            with self.assertRaisesRegex(RuntimeError, "exact verified installed Agent Chat"):
                panel.verify_installed_panel_receipt(installed, output, installed, manifest)
            for modified in ({"runtime": editor, "generated_editor": runtime},
                             {"runtime": runtime, "generated_editor": {}},
                             {"runtime": {**runtime, "agent-chat.js": "changed"}, "generated_editor": editor}):
                mod.write_text(json.dumps(modified))
                with self.assertRaisesRegex(RuntimeError, "exact verified installed Agent Chat"):
                    panel.verify_installed_panel_receipt(result, output, installed, manifest)


class NpuStopEvidence(unittest.TestCase):
    def samples(self, *, post_stop=10, after_ns=0):
        readings = [(1_200_000_000, 1), (1_500_000_000, 3), (2_000_000_000, 8),
                    (2_400_000_000, 9), (3_600_000_000, 10)]
        readings.extend((timestamp, post_stop if timestamp >= after_ns else 10)
                        for timestamp in range(3_900_000_000, 7_800_000_000, 300_000_000))
        return [{"started_ns": stamp, "ended_ns": stamp + 1_000_000, "completed": {"9001:4": count}}
                for stamp, count in readings]

    def test_quiet_after_partial_stream_and_bounded_tail(self):
        self.assertEqual(score_npu_stop(self.samples(), 1_000_000_000, 2_500_000_000), 8)

    def test_continued_hardware_work_fails_even_if_eventually_idle(self):
        with self.assertRaisesRegex(RuntimeError, "counters kept advancing"):
            score_npu_stop(self.samples(post_stop=15, after_ns=5_100_000_000), 1_000_000_000, 2_500_000_000)

    def test_missing_window_and_unattributed_activity_fail(self):
        with self.assertRaisesRegex(RuntimeError, "window was incomplete"):
            score_npu_stop(self.samples()[:-3], 1_000_000_000, 2_500_000_000)
        with self.assertRaisesRegex(RuntimeError, "no attributed XDNA completions"):
            score_npu_stop(self.samples(), 2_399_000_000, 2_500_000_000)

    def test_actions_bind_the_same_real_native_session(self):
        identity = runpy.run_path(str(Path(__file__).parents[1] / "scripts/hos-managed-acp-parent.py"))["action_identity"]
        scope = {"worker": "worker", "invocation": "1" * 32, "execution": "2" * 32, "session": "ses_native"}
        send, stop = identity("send", scope, "prompt"), identity("interrupt", scope)
        self.assertTrue(matching_stop_scope(send["target"], stop["target"], *scope.values()))
        scope["session"] = "ses_other"
        self.assertFalse(matching_stop_scope(send["target"], stop["target"], *scope.values()))


if __name__ == "__main__":
    unittest.main()
