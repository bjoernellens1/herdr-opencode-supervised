#!/usr/bin/env python3
"""Probe installed OpenCode startup through a disposable Herdr-core terminal."""
import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess as sp
import sys
import tempfile
import threading
import time
import uuid


MAX_BODY = 128 * 1024


def marker_ready(row):
    status = row.get("status")
    return (row.get("state") == "live" and row.get("reported") is True and isinstance(status, dict)
            and isinstance(status.get("app"), str) and status["app"].lower() == "opencode"
            and status.get("state") in ("idle", "done"))


def native_status(row):
    return {"state": row.get("state"), "reported": row.get("reported"), "status": row.get("status")}


def dispatch_verified(result):
    sent = result.get("conditional_send", {})
    receipt = sent.get("receipt", {})
    return (result["launch_ready_gate"] and result["startup_provider_posts"] == []
            and sent.get("returncode") == 0 and receipt.get("started") is True
            and type(receipt.get("turn")) is int and receipt["turn"] >= 0
            and sum(row == {"kind": "primary", "matched": True} for row in result.get("provider_posts", [])) == 1
            and len(result.get("provider_posts", [])) <= 2
            and all(row in ({"kind": "primary", "matched": True}, {"kind": "small", "matched": True})
                    for row in result.get("provider_posts", []))
            and result.get("static_reply_visible") is True)


def is_prompt(content, prompt):
    return content == prompt or (isinstance(content, list) and content == [{"type": "text", "text": prompt}])


class StaticProvider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        body = json.dumps({"object": "list", "data": [
            {"id": model, "object": "model"} for model in ("fixture-primary", "fixture-small")
        ]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if self.path != "/v1/chat/completions" or not 0 < length <= MAX_BODY:
            self.server.requests.append({"kind": "unexpected", "matched": False})
            return self.send_error(400)
        payload = json.loads(self.rfile.read(length))
        kind = {"fixture-primary": "primary", "fixture-small": "small"}.get(payload.get("model"), "unexpected")
        users = [row.get("content") for row in payload.get("messages", [])
                 if isinstance(row, dict) and row.get("role") == "user"]
        if kind == "primary":
            matched = any(is_prompt(content, self.server.prompt) for content in users)
        else:
            matched = kind == "small" and any(self.server.prompt in json.dumps(content) for content in users)
        self.server.requests.append({"kind": kind, "matched": matched})
        if not matched:
            return self.send_error(400)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        answer = self.server.answer if kind == "primary" else "Synthetic readiness session"
        for choice in ({"role": "assistant", "content": answer}, {}):
            data = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1,
                    "model": payload["model"], "choices": [{"index": 0, "delta": choice,
                    "finish_reason": None if choice else "stop"}]}
            self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
        self.wfile.write(b'data: [DONE]\n\n')
        self.wfile.flush()


def fixture_config(port):
    return {
        "model": "fixture/worker", "small_model": "fixture/small", "default_agent": "readiness-probe",
        "providers": {"fixture": {"name": "Synthetic readiness provider",
            "package": "@opencode/ai/providers/openai-compatible",
            "settings": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "fixture"},
            "models": {name: {"modelID": model, "name": name, "limit": {"context": 4096, "output": 128}}
                       for name, model in (("worker", "fixture-primary"), ("small", "fixture-small"))}}},
        "agents": {"readiness-probe": {"mode": "primary",
                                       "permissions": [{"action": "*", "resource": "*", "effect": "deny"}]}},
        "policies": [{"action": "provider.use", "resource": "*", "effect": "deny"},
                     {"action": "provider.use", "resource": "fixture", "effect": "allow"}],
    }


def fixture_env(root, port):
    env = {"PATH": "/usr/bin:/bin", "TERM": "xterm-256color", "LANG": "C.UTF-8",
           "HOME": str(root / "home"), "HC_SOCKET": str(root / "core.sock"),
           "HC_SESSION": "hos-readiness-" + uuid.uuid4().hex[:12], "HC_DRAFT_MS": "0",
           "OPENCODE_CONFIG_CONTENT": json.dumps(fixture_config(port))}
    for key in ("CONFIG_HOME", "CACHE_HOME", "DATA_HOME", "STATE_HOME", "RUNTIME_DIR"):
        env[f"XDG_{key}"] = str(root / key.lower())
    for key, path in env.items():
        if key == "HOME" or key.startswith("XDG_"):
            Path(path).mkdir(mode=0o700)
    for feature in ("AUTOUPDATE", "MODELS_FETCH", "FREE_MODELS", "PROJECT_CONFIG", "CLAUDE_CODE"):
        env["OPENCODE_DISABLE_" + feature] = "1"
    return env


def probe(args):
    if (args.outside_netns == os.readlink("/proc/self/ns/net")
            or {name for _, name in socket.if_nameindex()} != {"lo"}
            or Path("/dev/kfd").exists() or Path("/dev/dri").exists()):
        raise ValueError("readiness probe needs private loopback and no accelerator devices")
    with tempfile.TemporaryDirectory(prefix="hos-native-") as temporary, contextlib.ExitStack() as stack:
        root = Path(temporary)
        provider = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), StaticProvider))
        provider.requests = []
        provider.prompt = "HOS-READINESS-INPUT-" + uuid.uuid4().hex[:12]
        provider.answer = "HOS-READINESS-REPLY-" + uuid.uuid4().hex[:12]
        server_thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": .02})
        server_thread.start()
        stack.callback(server_thread.join, 2)
        stack.callback(provider.shutdown)
        env = fixture_env(root, provider.server_port)
        checkout = root / "checkout"
        checkout.mkdir()

        def run(exe, *argv, timeout=8):
            return sp.run([exe, *argv], env=env, cwd=checkout, capture_output=True, text=True, timeout=timeout)

        def native(*argv, timeout=8):
            result = run(args.hc, *argv, timeout=timeout)
            if result.returncode:
                raise RuntimeError(f"isolated hc {argv[0]} failed: {result.stderr.strip()[:400]}")
            return json.loads(result.stdout)

        hc_version = run(args.hc, "-V").stdout.strip()
        opencode_version = run(args.opencode, "--version").stdout.strip()
        if not opencode_version.startswith("opencode v2."):
            raise ValueError("the probe requires the actual installed OpenCode V2 binary")
        native("server", "start", "--json")
        private_socket = Path(env["HC_SOCKET"])
        if not stat.S_ISSOCK(private_socket.lstat().st_mode):
            raise ValueError("Herdr did not bind the explicit fixture socket")
        stack.callback(native, "server", "stop", "--json")
        activation = uuid.uuid4().hex
        command = [args.opencode, "--standalone", str(checkout)]
        launch = native("run", "--json", "--bg", "--no-parent", "--no-notify", "--name", "startup-probe",
                        "--cwd", str(checkout), "--label", f"hos-activation={activation}", "--", *command)
        address = launch["address"]
        observed, ready = [], None
        start = time.monotonic()
        deadline = start + args.startup_seconds
        while time.monotonic() < deadline:
            current = native("get", address, "--json")
            if (current.get("address") != address or current.get("name") != "startup-probe"
                    or current.get("cwd") != str(checkout) or current.get("argv") != command
                    or current.get("labels") != {"hos-activation": activation}):
                raise RuntimeError("native terminal receipt did not match the isolated launch")
            state = native_status(current)
            if state not in observed:
                observed.append(state)
            if marker_ready(current):
                ready = current
                break
            if current.get("state") != "live":
                break
            time.sleep(.15)
        result = {"hc": hc_version, "opencode": opencode_version, "startup_status": observed,
                  "launch_ready_gate": ready is not None, "startup_provider_posts": list(provider.requests),
                  "startup_seconds": round(time.monotonic() - start, 3)}
        if ready is None:
            result["startup_requires_alternative"] = True
            return result
        allowed_state = ready["status"]["state"]
        guard = ("--if", "idle") if allowed_state != "done" else ()
        sent = run(args.hc, "send", "--json", *guard, "--", address, provider.prompt, timeout=15)
        receipt = json.loads(sent.stdout) if sent.returncode == 0 else {}
        result["conditional_send"] = {"returncode": sent.returncode, "receipt": receipt,
                                      "error": sent.stderr.strip()[:400]}
        deadline = time.monotonic() + 6
        for _ in range(60):
            latest = native("get", address, "--json")
            screen = native("read", address, "--json", "--lines", "0").get("text", "")
            if provider.answer in screen or time.monotonic() >= deadline:
                break
            time.sleep(.1)
        result.update(post_startup_status=native_status(latest), provider_posts=list(provider.requests),
                      static_reply_visible=provider.answer in screen)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True, help="absolute installed Herdr-core executable")
    parser.add_argument("--opencode", required=True, help="absolute real OpenCode binary, outside the HOS wrapper")
    parser.add_argument("--startup-seconds", type=int, default=12)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not 2 <= args.startup_seconds <= 30 or not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute executables and a 2..30 second startup observation")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            parser.error("Bubblewrap is required for the private network and device namespace")
        command = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                   "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run/user",
                   "--", sys.executable, str(Path(__file__).resolve()), "--hc", args.hc, "--opencode", args.opencode,
                   "--startup-seconds", str(args.startup_seconds), "--outside-netns", os.readlink("/proc/self/ns/net")]
        return sp.run(command, timeout=75).returncode
    result = probe(args)
    result["verified"] = dispatch_verified(result)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
