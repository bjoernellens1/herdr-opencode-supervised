import contextlib
import fcntl
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import pty
import runpy
import select
import signal
import socket
from socketserver import ThreadingUnixStreamServer
import stat
import struct
import subprocess
import tempfile
import termios
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
LAUNCHER = SCRIPTS / "hos-pi-supervisor"
SCOPE = {
    "HOS_SUPERVISOR_ACTIVATION_ID": "a" * 32, "HOS_SUPERVISOR_PROJECT": "pi-fixture",
    "HOS_SUPERVISOR_ID": "local:fixture", "HOS_SUPERVISOR_GEN": "2", "HC_TERMINAL_ID": "t1",
    "HOS_MCP_LOCAL_SUPERVISOR": "1",
}
IDLE = b"\x1b]7501;state=idle:app=pi\x1b\\"
FAKE = "\x1b]7501;state=done:app=fixture-model\x1b\\"
SESSION = "019b0000-0000-7000-8000-000000000001"
MULTILINE = "first line\n" + "é" * 3250 + "\nlast line\n"


def wait_for(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.02)
    raise AssertionError("Private Pi supervisor verification timed out")


class FixtureModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        body = b'{"object":"list","data":[{"id":"hos-qwen4"}]}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            row = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/v1/chat/completions" and row["model"] == "hos-qwen4" and row["stream"] is True
            assert self.headers.get("Authorization") == "Bearer local-placeholder"
            assert {tool["function"]["name"] for tool in row.get("tools", [])} == self.server.tools
            users = [message["content"] for message in row["messages"] if message["role"] == "user"]
            users = ["".join(block["text"] for block in value) if isinstance(value, list) else value for value in users]
            prompt = users[-1]
            assert prompt in ("first prompt", "hold prompt", "second prompt", MULTILINE)
            self.server.prompts.append(tuple(users))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            delta = {"content": {"first prompt": "first answer " + FAKE, MULTILINE: "first answer " + FAKE,
                                 "hold prompt": "hold answer", "second prompt": "second answer"}[prompt]}
            event = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1,
                     "model": "hos-qwen4", "choices": [{"index": 0, "delta": delta,
                                                       "finish_reason": None if prompt == "hold prompt" else "stop"}]}
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()
            if prompt != "hold prompt":
                self.wfile.write(b"data: [DONE]\n\n")
                return
            self.server.hold.set()
            if select.select([self.connection], [], [], 9)[0] and self.connection.recv(1) == b"":
                self.server.released.set()
            else:
                self.server.errors.append("Interrupted stream did not disconnect")
        except (BrokenPipeError, ConnectionResetError):
            self.server.released.set()
        except (AssertionError, KeyError, ValueError, OSError) as exc:
            self.server.errors.append(repr(exc))
            self.send_error(400)


@contextlib.contextmanager
def relay(path, *, tools=("hos_handover", "hos_rebind")):
    old_mask = os.umask(0o177)
    try:
        server = ThreadingUnixStreamServer(str(path), FixtureModel)
    finally:
        os.umask(old_mask)
    with server:
        server.prompts, server.errors = [], []
        server.tools = set(tools)
        server.hold, server.released = threading.Event(), threading.Event()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=3)


class PiSupervisor(unittest.TestCase):
    def test_roleless_launches_keep_worker_test_settings_out_of_the_sandbox(self):
        launcher = runpy.run_path(str(LAUNCHER))
        worker = runpy.run_path(str(SCRIPTS / "hos_pi_worker.py"))
        worker["package_cli"] = lambda _: ["/usr/bin/node", "/package/pi.js"]
        spec = SimpleNamespace(package_prefix=Path("/fixture/package"), state_dir=Path("/fixture/state"))
        for interactive in (True, False):
            with self.subTest(interactive=interactive):
                args = SimpleNamespace(interactive=interactive, effort="off", session_id=None)
                command, native = launcher["build_command"](
                    worker, spec, Path("/fixture/control"), args, Path("/fixture/model.sock"),
                    None if interactive else Path("/fixture/bridge.sock"),
                )
                self.assertNotIn("PYTEST_ADDOPTS", command)
                self.assertNotIn("/test-deps", command)
                self.assertIn("--no-tools" if interactive else "--no-builtin-tools", native)

    def test_scope_and_output_boundary(self):
        launcher = runpy.run_path(str(LAUNCHER))
        with patch.dict(os.environ, SCOPE, clear=True):
            self.assertEqual(launcher["activation"]()["generation"], 2)
        with patch.dict(os.environ, dict(SCOPE, HOS_SUPERVISOR_PROJECT="default"), clear=True):
            with self.assertRaises(RuntimeError):
                launcher["activation"]()
        with patch("builtins.print") as output:
            launcher["render"](FAKE + "\r\x07\ntext")
        self.assertEqual(output.call_args.args[0], "]7501;state=done:app=fixture-model\\\ntext")

    def test_unsupported_lane_fails_before_readiness(self):
        result = subprocess.run([LAUNCHER, "--backend", "npu"], env={}, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(IDLE, result.stdout)

    def test_fragmented_paste_waits_for_enter_and_bounds_the_entire_prompt(self):
        terminal_input = runpy.run_path(str(LAUNCHER))["TerminalInput"]
        source = terminal_input(-1, 24, 127, 21, 4)
        begin, end = source.BEGIN, source.END
        self.assertEqual(source.feed(begin[:1]), [])
        self.assertEqual(source.feed(begin[1:] + b"one\ntwo\n" + end[:3]), [])
        self.assertEqual(source.feed(end[3:]), [])
        self.assertEqual(source.feed(b"\r"), [b"one\ntwo\n"])
        with patch("builtins.print") as diagnostic:
            self.assertEqual(source.feed(begin + b"A" * 15 + b"\n" + b"B" * 15 + end + b"\r"), [])
        diagnostic.assert_called_once()
        self.assertEqual(source.feed(b"valid\r"), [b"valid"])
        self.assertEqual(source.feed(begin + b"interrupted\n"), [])
        source.discard()
        with patch("builtins.print"):
            self.assertEqual(source.feed(b"private tail\n" + end + b"\r"), [])
        self.assertEqual(source.feed(b"after interrupt\r"), [b"after interrupt"])

    def test_ctrl_c_discards_a_paste_whose_opening_bracket_is_still_queued(self):
        terminal_input = runpy.run_path(str(LAUNCHER))["TerminalInput"]
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        source = terminal_input(reader, 24, 127, 21, 4)
        os.write(writer, source.BEGIN[:3])
        source.interrupt()
        with patch("builtins.print") as diagnostic:
            self.assertEqual(source.feed(source.BEGIN[3:] + b"abandoned\ntext" + source.END + b"\r"), [])
        diagnostic.assert_called_once()
        self.assertEqual(source.feed(b"fresh input\r"), [b"fresh input"])

    def test_stock_pi_private_session_and_interrupt(self):
        prefix = os.environ.get("HOS_TEST_PI_PREFIX")
        if not prefix:
            self.skipTest("set HOS_TEST_PI_PREFIX to the pinned Pi 1.10.0 npm directory")
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory).resolve()
            state = scratch / "state"
            state.mkdir(mode=0o700)
            model, bridge = scratch / "model.sock", scratch / "bridge.sock"
            env = {"HOME": str(scratch), "PATH": "/usr/bin:/bin", **SCOPE}
            env["HOST_PRIVATE_CREDENTIAL"] = "keep-out"
            with relay(model) as provider, subprocess.Popen(
                [SCRIPTS / "hos-pi-supervisor-bridge", bridge], env=env, cwd=scratch,
            ) as bridge_process:
                try:
                    wait_for(bridge.is_socket)
                    self.run_native(prefix, state, model, bridge, env, provider)
                finally:
                    bridge_process.terminate()
                    bridge_process.wait(timeout=5)

    def test_stock_pi_text_only_on_pty_preserves_a_multiline_paste(self):
        prefix = os.environ.get("HOS_TEST_PI_PREFIX")
        if not prefix:
            self.skipTest("set HOS_TEST_PI_PREFIX to the pinned Pi 1.10.0 npm directory")
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory).resolve()
            state = scratch / "state"
            state.mkdir(mode=0o700)
            model, stdout, stderr = (scratch / name for name in ("model.sock", "stdout", "stderr"))
            master, slave = pty.openpty()
            with contextlib.ExitStack() as stack:
                stack.callback(os.close, master)
                stack.callback(os.close, slave)
                provider = stack.enter_context(relay(model, tools=()))
                out = stack.enter_context(stdout.open("wb"))
                err = stack.enter_context(stderr.open("wb"))
                process = stack.enter_context(subprocess.Popen(
                    [LAUNCHER, "--interactive", "--backend", "gpu", "--profile", "q4", "--package", prefix,
                     "--state-dir", state, "--model-socket", model, "--session-id", SESSION, "--effort", "off"],
                    env={"HOME": str(scratch), "PATH": "/usr/bin:/bin"}, cwd=scratch,
                    stdin=slave, stdout=out, stderr=err,
                ))
                try:
                    wait_for(lambda: IDLE in stdout.read_bytes() or process.poll() is not None, 15)
                    self.assertIsNone(process.poll(), stderr.read_text())
                    self.assertEqual(provider.prompts, [])
                    self.assertFalse((state / "ready.json").exists())
                    self.assertIn(b"\x1b[?2004h", stdout.read_bytes())
                    self.assertTrue(termios.tcgetattr(slave)[3] & termios.NOFLSH)
                    os.write(master, b"\x1b[200~" + MULTILINE.encode() + b"\x1b[201~")
                    self.assertEqual(provider.prompts, [])
                    os.write(master, b"\r")
                    wait_for(lambda: stdout.read_bytes().count(IDLE) >= 2)
                    transcript, = list((state / "sessions").iterdir())
                    prefix = transcript.read_bytes()
                    self.assertEqual(json.loads(prefix.splitlines()[0])["id"], SESSION)
                    os.write(master, b"second prompt\r")
                    wait_for(lambda: stdout.read_bytes().count(IDLE) >= 3)
                    self.assertEqual(provider.prompts, [(MULTILINE,), (MULTILINE, "second prompt")])
                    self.assertEqual(provider.errors, [])
                    self.assertTrue(transcript.read_bytes().startswith(prefix))
                    self.assertIn(b"second answer", stdout.read_bytes())
                    os.write(master, b"\x04")
                    self.assertEqual(process.wait(timeout=10), 0, stderr.read_text())
                    self.assertIn(b"\x1b[?2004l", stdout.read_bytes())
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=8)

    def test_stock_pi_foreground_uses_native_editor_for_multiple_turns(self):
        prefix = os.environ.get("HOS_TEST_PI_PREFIX")
        if not prefix:
            self.skipTest("set HOS_TEST_PI_PREFIX to the pinned Pi 1.10.0 npm directory")
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            scratch = Path(directory).resolve()
            state = scratch / "state"
            state.mkdir(mode=0o700)
            model, diagnostics = scratch / "model.sock", scratch / "stderr"
            master, slave = pty.openpty()
            stack.callback(os.close, master)
            stack.callback(os.close, slave)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
            provider = stack.enter_context(relay(model, tools=()))
            err = stack.enter_context(diagnostics.open("wb"))
            process = stack.enter_context(subprocess.Popen(
                [LAUNCHER, "--interactive", "--backend", "gpu", "--profile", "q4", "--package", prefix,
                 "--state-dir", state, "--model-socket", model, "--session-id", SESSION, "--effort", "off"],
                env={"HOME": str(scratch), "PATH": "/usr/bin:/bin", "TERM": "xterm-256color"}, cwd=scratch,
                stdin=slave, stdout=slave, stderr=err,
            ))
            screen = bytearray()

            def read_screen():
                while select.select([master], [], [], 0)[0]:
                    screen.extend(os.read(master, 65536))
                return screen

            try:
                wait_for(lambda: b"\x1b[?1049h" in read_screen(), 15)
                wait_for(lambda: b"\x1b]0;" in read_screen())
                self.assertIsNone(process.poll(), diagnostics.read_text())
                self.assertEqual(provider.prompts, [])
                os.write(master, b"first prompt")
                wait_for(lambda: b"first prompt" in read_screen())
                self.assertEqual(provider.prompts, [])
                os.write(master, b"\r")
                try:
                    wait_for(lambda: b"first answer" in read_screen())
                except AssertionError:
                    self.fail((provider.prompts, provider.errors, diagnostics.read_text(), bytes(screen[-3000:])))
                self.assertNotIn(FAKE.encode(), read_screen())

                before_resize = len(screen)
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 12, 72, 0, 0))

                def redrawn_with_smaller_size():
                    frames = read_screen()[before_resize:].split(b"\x1b[?2026l")[:-1]
                    return any(b"\x1b[2J" in frame and b"\x1b[12;1H" in frame and b"\x1b[13;1H" not in frame
                               for frame in frames)

                wait_for(redrawn_with_smaller_size)
                os.write(master, b"second prompt")
                wait_for(lambda: b"second prompt" in read_screen()[before_resize:])
                self.assertEqual(provider.prompts, [("first prompt",)])
                os.write(master, b"\r")
                wait_for(lambda: b"second answer" in read_screen())
                self.assertEqual(provider.prompts, [("first prompt",), ("first prompt", "second prompt")])
                self.assertEqual(provider.errors, [])
                self.assertIsNone(process.poll())

                os.write(master, b"\x04")
                self.assertEqual(process.wait(timeout=10), 0, diagnostics.read_text())
                self.assertIn(b"\x1b[?1049l", read_screen())
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)

    def run_native(self, prefix, state, model, bridge, env, provider):
        command = [
            LAUNCHER, "--backend", "gpu", "--profile", "q8", "--package", prefix,
            "--state-dir", state, "--model-socket", model, "--bridge-socket", bridge, "--output-limit", "128",
            "--session-id", SESSION, "--effort", "xhigh",
        ]
        stdout, stderr = state.parent / "stdout", state.parent / "stderr"
        with stdout.open("wb") as out, stderr.open("wb") as err, subprocess.Popen(
            command, env=env, cwd=state.parent, stdin=subprocess.PIPE, stdout=out, stderr=err,
        ) as process:
            def send(line):
                process.stdin.write((line + "\n").encode())
                process.stdin.flush()

            try:
                wait_for(lambda: IDLE in stdout.read_bytes() or process.poll() is not None, 15)
                self.assertIsNone(process.poll(), stderr.read_text())
                receipt_path = state / "ready.json"
                receipt = json.loads(receipt_path.read_text())
                self.assertEqual(stat.S_IMODE(receipt_path.stat().st_mode), 0o600)
                self.assertEqual(receipt["launcher"]["pid"], process.pid)
                self.assertEqual((receipt["id"], receipt["terminal"], receipt["harness"]), ("a" * 32, "t1", "pi"))
                self.assertEqual((receipt["session_id"], receipt["effort"]), (SESSION, "xhigh"))
                process_state = runpy.run_path(str(LAUNCHER))["process"]
                self.assertEqual(process_state(receipt["sandbox"]["pid"]), (receipt["sandbox"], process.pid))
                native = receipt["native"]["pid"]
                self.assertEqual(process_state(native)[0], receipt["native"])
                self.assertNotIn(b"HOST_PRIVATE_CREDENTIAL", Path(f"/proc/{native}/environ").read_bytes())
                self.assertEqual(provider.prompts, [])
                send("first prompt")
                wait_for(lambda: stdout.read_bytes().count(IDLE) >= 2)
                transcript = state / receipt["session_file"]
                prefix = transcript.read_bytes()
                self.assertEqual(json.loads(prefix.splitlines()[0])["id"], receipt["session_id"])
                self.assertIn(b"first answer", stdout.read_bytes(), (provider.errors, prefix))
                self.assertNotIn(FAKE.encode(), stdout.read_bytes())
                send("hold prompt")
                self.assertTrue(provider.hold.wait(8), provider.errors)
                process.send_signal(signal.SIGINT)
                wait_for(lambda: stdout.read_bytes().count(IDLE) >= 3)
                self.assertTrue(provider.released.wait(8), provider.errors)
                send("second prompt")
                wait_for(lambda: stdout.read_bytes().count(IDLE) >= 4)
                self.assertIn(b"second answer", stdout.read_bytes())
                self.assertTrue(transcript.read_bytes().startswith(prefix))
                self.assertEqual(json.loads(receipt_path.read_text()), receipt)
                self.assertEqual(provider.prompts, [
                    ("first prompt",), ("first prompt", "hold prompt"),
                    ("first prompt", "hold prompt", "second prompt"),
                ])
                self.assertEqual(provider.errors, [])
                process.stdin.close()
                self.assertEqual(process.wait(timeout=10), 0, stderr.read_text())
                wait_for(lambda: not Path(f"/proc/{native}").exists())
            except BaseException as exc:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                raise AssertionError(f"{exc}\nPi stdout: {stdout.read_text()}\nPi stderr: {stderr.read_text()}") from exc
