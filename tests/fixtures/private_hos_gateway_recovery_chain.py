#!/usr/bin/env python3
"""Exercise a watchdog failure, gateway process restart and native worker handback."""

import argparse
from contextlib import ExitStack, closing, suppress
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import patch

from native_opencode_readiness import is_prompt, marker_ready
import private_hos_activation as activation
from private_hos_continuation import SMALL_MODEL, scripted_stream
from private_hos_recovery import fail_unless
import private_hos_running_worker_handback as handback


ROOT = activation.SCRIPTS.parent
ROUTE = "/v1/chat/completions"
MODEL = "hos-qwen4"
STALL = "Exercise the private stalled inference turn."
RECOVER = "Check the private restarted inference route."
REPLY = "Verified the private restarted inference route."


class ScriptedGufo(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if self.path != ROUTE or not 1 <= size <= 128 * 1024:
            return self.send_error(400)
        body = json.loads(self.rfile.read(size))
        model = body.get("model")
        users = [row["content"] for row in body["messages"] if row["role"] == "user"]
        if model == SMALL_MODEL and "title" not in self.server.posts:
            self.server.posts.append("title")
            return self.answer(model, "Private recovery chain")
        if model != MODEL or not users:
            self.server.posts.append("unexpected")
            return self.send_error(400)

        def exact(text):
            return any(is_prompt(users[-1], value) for value in (text, text + " "))

        if exact(STALL):
            if "stall" in self.server.posts:
                self.server.posts.append("client_retry")
                return self.send_error(400, "Private duplicate request rejected")
            self.server.posts.append("stall")
            return self.stall(model)
        if exact(RECOVER) and "recovered" not in self.server.posts:
            self.server.posts.append("recovered")
            return self.answer(model, REPLY)
        self.server.posts.append("unexpected")
        return self.send_error(400)

    def answer(self, model, text):
        body = scripted_stream(model, {"content": text}, "stop")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def stall(self, model):
        role = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1, "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}
        frame = b"data: " + json.dumps(role).encode() + b"\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.write(b"%x\r\n" % len(frame) + frame + b"\r\n")
        self.wfile.flush()
        self.connection.settimeout(4)
        with suppress(OSError):
            if self.connection.recv(1) == b"":
                self.server.cut.set()
        self.close_connection = True


def run_gateway(port, upstream, metrics, outside_netns):
    if (outside_netns == os.readlink("/proc/self/ns/net") or {name for _, name in socket.if_nameindex()} != {"lo"}
            or any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))):
        raise ValueError("private gateway needs loopback-only networking and no accelerator nodes")
    gateway = runpy.run_path(str(ROOT / "scripts/hos-gateway"))
    hos = SimpleNamespace(PORTS={"gpu": upstream}, MODELS={"gpu": MODEL}, METRICS=metrics,
                          preempt_requested=lambda _: False)
    lane = gateway["Lane"](hos, "gpu")
    lane.owner_running = lambda: True  # Private loopback provider, with no accelerator acquisition or service manager.
    handler = type("PrivateRecoveryGateway", (gateway["Handler"],), {
        "lane": lane, "watchdog_config": {"first_output": 0.35, "total": 3.0}})
    with ThreadingHTTPServer(("127.0.0.1", port), handler) as server:
        server.serve_forever(poll_interval=.02)


class GatewayProcess:
    """Use the activation helper's listener contract but run the gateway in a separate process."""

    def __init__(self, address, _handler):
        self.server_port = address[1]
        self.stack = ExitStack()
        self.finished = threading.Event()
        self.process = None

    def __enter__(self):
        return self

    def __exit__(self, *error):
        return self.stack.__exit__(*error)

    def serve_forever(self, poll_interval):
        self.finished.wait()

    def shutdown(self):
        self.stop()
        self.finished.set()

    def configure(self, root, env, outside_netns):
        self.root, self.env = root, env
        self.outside_netns = outside_netns
        self.metrics = root / "gateway-metrics.jsonl"
        self.upstream = self.stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), ScriptedGufo))
        self.upstream.posts, self.upstream.cut = self.posts, threading.Event()
        thread = threading.Thread(target=self.upstream.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        self.stack.callback(thread.join, 2)
        self.stack.callback(self.upstream.shutdown)
        self.start()

    def start(self):
        if self.process is not None:
            raise RuntimeError("private gateway already running")
        self.process = subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), "--gateway",
                                         str(self.server_port), str(self.upstream.server_port), str(self.metrics), self.outside_netns],
                                        cwd=self.root, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        handback.wait_for(self.status, "private watchdog gateway did not become ready")

    def stop(self):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
            self.process = None

    def status(self):
        with suppress(OSError), closing(HTTPConnection("127.0.0.1", self.server_port, timeout=.5)) as client:
            client.request("GET", "/hos/status")
            with client.getresponse() as response:
                if response.status == 200 and self.process.poll() is None:
                    return json.loads(response.read(4096))
        return None

    def read_metrics(self):
        if self.metrics.exists():
            return [json.loads(row) for row in self.metrics.read_bytes().split(b"\n")[:-1]]
        return []


class Trial:
    def __init__(self, outside_netns):
        self.outside_netns = outside_netns

    def setup(self, root, checkout, env, gateway, controller):
        self.gateway = gateway
        handback.setup(root, checkout, env, gateway, controller)
        self.systemctl_attempted = root / "unexpected-systemctl"
        systemctl = root / "bin/systemctl"
        systemctl.write_text(f"#!/bin/sh\ntouch '{self.systemctl_attempted}'\nexit 1\n")
        systemctl.chmod(0o700)
        config = json.loads((ROOT / "config/opencode.json").read_bytes())
        config["small_model"] = "hos-gpu/recovery-small"
        config["providers"]["hos-gpu"]["models"]["recovery-small"] = {
            "modelID": SMALL_MODEL, "name": "Private title fixture", "limit": {"context": 4096, "output": 128}}
        config_dir = Path(env["XDG_CONFIG_HOME"]) / "opencode"
        config_dir.mkdir(mode=0o700)
        (config_dir / "opencode.json").write_text(json.dumps(config))
        gateway.configure(root, env, self.outside_netns)

    def restart(self, native, terminal):
        def row():
            return native("get", terminal, "--json")

        def screen():
            return native("read", terminal, "--json", "--lines", "40")["text"]

        def send(prompt, turn):
            sent = native("send", "--json", "--if", "idle", "--", terminal, prompt)
            fail_unless(sent.get("started") is True and sent.get("turn") == turn, "private native turn identity changed")

        def failed():
            return [item for item in self.gateway.read_metrics()
                    if item.get("status") == 504 and item.get("watchdog_phase") == "first_output"]

        original_terminal = row()
        send(STALL, 0)
        handback.wait_for(failed, "native pre-output stall did not trigger the real gateway watchdog")
        fail_unless(self.gateway.upstream.cut.wait(2), "stalled upstream socket survived the watchdog")
        handback.wait_for(lambda: self.gateway.status().get("passthrough_active") == 0, "stalled request still holds a lane use")
        handback.wait_for(lambda: row().get("status", {}).get("state") in {"idle", "done", "error"},
                          "OpenCode did not settle after the private watchdog error")
        retries = self.gateway.posts.count("client_retry")
        fail_unless(len(failed()) == 1 and self.gateway.posts.count("stall") == 1 and retries <= 1
                    and "unexpected" not in self.gateway.posts,
                    f"the private fault did not have one exact watchdog receipt and bounded client retry: {self.gateway.posts}")
        stopped = self.gateway.process
        self.gateway.stop()
        fail_unless(stopped.poll() is not None, "old private gateway process did not stop")
        metric_boundary = len(self.gateway.read_metrics())
        self.gateway.start()
        fail_unless(self.gateway.process.pid != stopped.pid and self.gateway.status()["passthrough_active"] == 0,
                    "gateway process restart did not establish a fresh idle invocation")
        send(RECOVER, 1)
        handback.wait_for(lambda: marker_ready(row()) and REPLY in screen(), "native supervisor did not recover after gateway restart")
        handback.wait_for(lambda: self.gateway.status().get("passthrough_active") == 0, "recovered request still holds a lane use")
        recovered_terminal = row()
        fail_unless(all(original_terminal[key] == recovered_terminal[key] for key in ("state", "address", "pid", "argv", "labels", "cwd"))
                    and [receipt["status"] for receipt in self.gateway.read_metrics()[metric_boundary:]] == [200],
                    "gateway restart did not preserve the exact native supervisor and one successful request")
        fail_unless([post for post in self.gateway.posts if post != "title"] == ["stall", *(["client_retry"] * retries), "recovered"],
                    "the private gateway trace contains an unexpected inference request")
        return {"watchdog_phase": "first_output", "stalled_upstream_closed": True, "failed_requests": 1,
                "harness_retries_rejected": retries, "gateway_pid_changed": True,
                "recovery_turn": 1, "same_native_supervisor": True, "visible_recovery_reply": True}

    def complete(self, root, worker, env, native, controller, attempt):
        restart = None

        def with_restart(command, *args, **kwargs):
            nonlocal restart
            if command == "handback-stage" and not kwargs.get("expect"):
                spawn = controller("action-status", handback.SPAWN)
                _, address = spawn["reference"].split(":")
                before = native("get", address, "--json")
                owner, inbox = controller("owner"), controller("inbox", "--unacked")
                fail_unless(before["state"] == "live" and len(inbox) == 1 and spawn["state"] == "applied",
                            "the live approved worker and report did not precede the fault")
                restart = self.restart(native, attempt["terminal"])
                after = native("get", address, "--json")
                fail_unless(all(before[key] == after[key] for key in ("state", "address", "pid", "argv", "labels", "cwd"))
                            and controller("action-status", handback.SPAWN) == spawn and controller("owner") == owner
                            and controller("inbox", "--unacked") == inbox, "the failure or restart changed worker, authority or durable report")
                restart["exact_worker_action_and_report_preserved"] = True
            return controller(command, *args, **kwargs)

        result = handback.verify_running(root, worker, env, native, with_restart, attempt)
        fail_unless(restart is not None and not self.systemctl_attempted.exists(),
                    "private restart evidence is missing or a service manager was invoked")
        return {"gateway_recovery": restart, "running_worker_handback": result, "provider": "private_scripted_sse",
                "systemctl_attempted": False}


def main():
    if sys.argv[1:2] == ["--gateway"]:
        run_gateway(int(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4]), sys.argv[5])
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.scoped = True
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute installed hc and OpenCode executable paths")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return subprocess.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run/user",
                               "--", sys.executable, "-B", str(Path(__file__).resolve()), "--hc", args.hc, "--opencode", args.opencode,
                               "--outside-netns", os.readlink("/proc/self/ns/net")], timeout=65).returncode
    trial = Trial(args.outside_netns)
    with patch.object(activation, "ThreadingHTTPServer", GatewayProcess):
        result = activation.probe(args, trial.complete, before_activation=trial.setup,
                                  evidence_key="gateway_recovery_chain", expect_model_turn=True)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] and "gateway_recovery_chain" in result else 1


if __name__ == "__main__":
    sys.exit(main())
