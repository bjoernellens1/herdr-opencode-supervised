#!/usr/bin/env python3
"""Exercise exact managed Stop and continuation with native OpenCode ACP."""

import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import threading
import time

from private_hos_continuation import scripted_stream


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
SCRATCH = Path("/scratch")
WORKER = "a" * 32 + ":t42"
START, NEXT = "Private ACP first hold 746.", "Private ACP next hold 198."
START_REPLY, NEXT_REPLY = "Private ACP first partial.", "Private ACP next completed."
MODEL, SMALL = "fixture-acp-primary", "fixture-acp-title"


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        data = json.dumps({"data": [{"id": model} for model in (MODEL, SMALL)]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if self.path != "/v1/chat/completions" or not 1 <= size <= 128 * 1024:
            return self.send_error(400)
        payload = json.loads(self.rfile.read(size))
        model = payload.get("model")
        users = [json.dumps(msg["content"]) for msg in payload["messages"] if msg["role"] == "user"]
        session = self.headers.get("x-opencode-session-id")
        if model == SMALL:
            self.server.titles.append(session)
            data = scripted_stream(model, {"content": "Private ACP test"}, "stop")
        elif model == MODEL and len(users) == 1 and START in users[0]:
            self.server.primary.append(("first", session))
            data = scripted_stream(model, {"content": START_REPLY}, "stop").split(b"\n\n", 1)[0] + b"\n\n"
        elif model == MODEL and len(users) == 2 and START in users[0] and NEXT in users[1]:
            self.server.primary.append(("next", session))
            data = scripted_stream(model, {"content": NEXT_REPLY}, "stop")
        else:
            self.server.primary.append(("unexpected", session))
            return self.send_error(400)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if model != SMALL and NEXT in users[-1]:
            self.server.next_admitted.set()
            if not self.server.release_next.wait(10):
                return
        try:
            self.wfile.write(data)
            self.wfile.flush()
            if model == MODEL and START in users[-1]:
                self.server.first_admitted.set()
                self.connection.settimeout(14)
                if self.connection.recv(1) == b"":
                    self.server.first_disconnected.set()
        except (BrokenPipeError, ConnectionResetError):
            if model == MODEL and START in users[-1]:
                self.server.first_disconnected.set()
        except TimeoutError:
            pass


def config(port):
    return {"model": "hos-gpu/worker", "small_model": "hos-gpu/title", "default_agent": "hos-light-editor",
            "providers": {"hos-gpu": {"name": "Private ACP scripted HOS provider",
                                      "package": "@opencode/ai/providers/openai-compatible",
                                      "settings": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "fixture"},
                                      "models": {name: {"modelID": model, "name": name,
                                                        "limit": {"context": 4096, "output": 128}}
                                                 for name, model in (("worker", MODEL), ("title", SMALL))}}},
            "agents": {"hos-light-editor": {"mode": "primary", "permissions": [{"action": "*", "resource": "*", "effect": "deny"}]}},
            "policies": [{"action": "provider.use", "resource": "*", "effect": "deny"},
                         {"action": "provider.use", "resource": "hos-gpu", "effect": "allow"}]}


class Control:
    def __init__(self, process, diagnostics):
        self.process, self.diagnostics = process, diagnostics
        self.incoming, self.messages, self.next_id = queue.Queue(), [], 0
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        for raw in self.process.stdout:
            self.incoming.put(json.loads(raw))
        self.incoming.put(None)

    def wait(self, matches, timeout=16):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for i, row in enumerate(self.messages):
                if matches(row):
                    return self.messages.pop(i)
            try:
                row = self.incoming.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            require(row is not None, f"broker closed: {self.diagnostics.read_text()[-500:]}")
            self.messages.append(row)
        raise RuntimeError(f"broker did not produce the expected native event: {self.diagnostics.read_text()[-500:]}")

    def call(self, method, params=None, *, refused=False):
        self.next_id += 1
        self.process.stdin.write(json.dumps({"id": self.next_id, "method": method, "params": params}) + "\n")
        self.process.stdin.flush()
        row = self.wait(lambda msg: msg.get("id") == self.next_id)
        require(("error" in row) is refused, f"unexpected {method} result: {row}")
        return row.get("result")

    def finished(self, execution):
        return self.wait(lambda row: row.get("event") == "execution/finished" and row.get("execution") == execution)


def probe(binary):
    checkout = SCRATCH / "checkout"
    checkout.mkdir()
    sp.run(("git", "init", "-q", str(checkout)), check=True, timeout=5)
    sp.run(("git", "-C", str(checkout), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-qm", "managed fixture"), check=True, timeout=5)
    head = sp.check_output(("git", "-C", str(checkout), "rev-parse", "HEAD"), text=True, timeout=5).strip()
    with ExitStack() as stack:
        provider = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Provider))
        provider.primary, provider.titles = [], []
        provider.first_admitted, provider.first_disconnected = threading.Event(), threading.Event()
        provider.next_admitted, provider.release_next = threading.Event(), threading.Event()
        thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(provider.shutdown)
        stack.callback(provider.release_next.set)
        home = Path.home()
        env = dict(os.environ, HOME=str(home), OPENCODE_CONFIG_CONTENT=json.dumps(config(provider.server_port)))
        for variable in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR"):
            directory = home / variable.lower()
            directory.mkdir(mode=0o700, parents=True)
            env[variable] = str(directory)
        log = SCRATCH / "broker.log"
        stderr = stack.enter_context(log.open("w"))
        process = sp.Popen((sys.executable, "-B", str(SCRIPTS / "hos-managed-acp"), "--opencode", str(binary),
                            "--worktree", str(checkout), "--expect-head", head, "--worker", WORKER,
                            "--model", "hos-gpu/worker", "--agent", "hos-light-editor", "--timeout", "18"),
                           cwd=checkout, env=env, stdin=sp.PIPE, stdout=sp.PIPE, stderr=stderr, text=True)

        def shutdown():
            process.stdin.close()
            try:
                process.wait(timeout=10)
            except sp.TimeoutExpired:
                process.kill()
                process.wait(timeout=4)

        stack.callback(shutdown)
        client = Control(process, log)
        approved = client.call("scope")
        require(approved["worker"] == WORKER and approved["worktree"] == str(checkout) and approved["revision"] == head,
                "broker scope differs from the exact selected worker and checkout")
        scope = {key: approved[key] for key in ("worker", "session", "invocation")}
        a, b = dict(scope, execution="1" * 32), dict(scope, execution="2" * 32)
        client.call("prompt", dict(a, text=START))
        require(provider.first_admitted.wait(10), "first native prompt never reached the private provider")
        client.call("prompt", dict(b, text=NEXT), refused=True)
        client.call("stop", b, refused=True)
        client.call("stop", dict(a, invocation="3" * 32), refused=True)
        stopped = client.call("stop", a)
        require(stopped["stop_sent"] is True and stopped["replay"] is False, "expected one exact native cancellation dispatch")
        require(client.call("stop", a)["replay"] is True, "duplicate Stop did not replay the existing effect")
        first = client.finished(a["execution"])
        require(first["state"] == "finished" and first["stopReason"] == "cancelled" and first["retired"] is True
                and first["native_reply"] is True
                and provider.first_disconnected.wait(4), "first native prompt did not cancel and drain")
        client.call("prompt", dict(a, text=START), refused=True)
        client.call("prompt", dict(b, text=NEXT))
        require(provider.next_admitted.wait(10), "second native prompt never reached the same provider")
        replay = client.call("stop", a)
        require(replay["replay"] is True and replay["request"] == first["request"]
                and client.call("status", b)["state"] == "running", "old Stop reached the new native prompt")
        provider.release_next.set()
        second = client.finished(b["execution"])
        require(second["state"] == "finished" and second["stopReason"] == "end_turn" and second["retired"] is True
                and second["native_reply"] is True
                and second["request"] != first["request"] and second["stop_sent"] is False,
                "next native prompt did not complete independently")
        visible = "".join(row["text"] for row in client.messages if row.get("event") == "execution/text"
                          and row.get("execution") == b["execution"])
        require(visible == NEXT_REPLY and provider.primary == [("first", scope["session"]), ("next", scope["session"])]
                and all(session == scope["session"] for session in provider.titles) and client.call("scope") == approved,
                "native provider routing, session or continuation changed")
        return {"opencode": "2.5.1", "exact_cancelled_reply": True, "cancelled_provider_request_disconnected": True,
                "cancelled_child_retired_before_followup": True, "duplicate_stop_had_no_native_effect": True,
                "stale_stop_preserved_new_execution": True, "same_native_session_and_worker_scope": True,
                "approved_provider_primary_requests": len(provider.primary)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", type=Path, required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        require(args.outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
                and Path.home() == SCRATCH / "fixture-home" and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "fixture requires private loopback, disposable profile, and no accelerator nodes")
        print(json.dumps(probe(args.opencode), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap or not args.opencode.is_absolute():
        parser.error("Bubblewrap and an absolute installed OpenCode 2.5.1 path are required")
    with tempfile.TemporaryDirectory(prefix="hos-native-managed-acp-") as temp:
        passwd = Path(temp, "passwd")
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/fixture-home:/bin/sh\n")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(SCRATCH),
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd", "--ro-bind", str(SCRIPTS.parent), "/hos",
                "--ro-bind", str(args.opencode.resolve(strict=True)), "/opencode", "--setenv", "LANG", "C.UTF-8",
                "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(SCRATCH), "--", "/usr/bin/python3", "-B",
                f"/hos/tests/fixtures/{Path(__file__).name}", "--opencode", "/opencode", "--outside-netns", os.readlink("/proc/self/ns/net")]
        return sp.run(argv, timeout=70).returncode


if __name__ == "__main__":
    sys.exit(main())
