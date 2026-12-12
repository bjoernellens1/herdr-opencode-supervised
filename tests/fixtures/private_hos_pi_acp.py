#!/usr/bin/python3 -B
"""Exercise the managed ACP native wire against pinned Pi in a private CPU fixture."""

import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import selectors
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace


PACKAGE = Path("node_modules/@earendil-works/pi-coding-agent")
MODEL = "hos-private-model"
PROVIDER = "fixture"
SEED = "Remember the key HOS-ACP-7."
HOLD = "Begin the interruptible turn."
NEXT = "Return the remembered key."
ANSWER = "HOS-ACP-7"


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def emit(self, text, reason=None):
        data = {"id": "private", "object": "chat.completion.chunk", "created": 1, "model": MODEL,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": reason}]}
        self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def do_POST(self):
        try:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            require(self.path == "/v1/chat/completions" and body.get("model") == MODEL and body.get("stream") is True
                    and not body.get("tools") and self.headers.get("Authorization") in (None, "Bearer local-unused"),
                    "Fixture provider received an unexpected endpoint, tool, or credential")
            users = [row["content"] for row in body["messages"] if row["role"] == "user"]
            require(users and SEED in json.dumps(users[0]), "The original seed is absent from the persisted Pi turn")
            latest = json.dumps(users[-1])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if HOLD in latest:
                self.server.requests.append("hold")
                self.emit("partial")
                self.server.hold_ready.set()
                with selectors.DefaultSelector() as selector:
                    selector.register(self.connection, selectors.EVENT_READ)
                    require(selector.select(timeout=6) and self.connection.recv(1) == b"", "Pi did not close the aborted stream")
                self.server.hold_closed.set()
                return
            if NEXT in latest:
                self.server.requests.append("next")
                self.emit("HOS-")
                self.server.next_ready.set()
                require(self.server.next_released.wait(6), "Fixture did not release the explicit next turn")
                self.emit("ACP-7", "stop")
            else:
                require(SEED in latest, "Unexpected fixture prompt")
                self.server.requests.append("seed")
                self.emit("Saved.", "stop")
            self.wfile.write(b"data: [DONE]\n\n")
        except Exception as exc:
            self.server.errors.append(str(exc))


def exercise(checkout, provider):
    managed = runpy.run_path("/fixture/hos-managed-acp")
    adapter = Path("/fixture/hos-pi-acp")
    for args in (("init", "-q"), ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                   "commit", "--allow-empty", "-qm", "seed")):
        subprocess.run(["git", *args], cwd=checkout, check=True, timeout=5)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, text=True, timeout=5).strip()
    chunks = []

    def collect(params):
        require(params["sessionId"] == sid and params["update"]["sessionUpdate"] == "agent_message_chunk",
                "ACP update did not match the pinned session")
        chunks.append(params["update"]["content"]["text"])

    def rejected(native, request):
        try:
            native.wait(request, 5, handle_update=collect)
        except RuntimeError as exc:
            require(str(exc) == "native ACP request did not return a result", f"Unexpected rejection: {exc}")
        else:
            raise RuntimeError("An unauthorized native request was accepted")

    native = managed["NativeACP"](adapter, checkout)
    try:
        native.send("initialize", {"protocolVersion": 1, "clientCapabilities": {}}, request=0)
        native.wait(0, 8)
        native.send("session/new", {"cwd": str(checkout), "mcpServers": [{"name": "fixture-prohibited"}]}, request=1)
        rejected(native, 1)
    finally:
        require(native.retire(), "The managed ACP transport did not retire the refused endpoint")

    @contextlib.contextmanager
    def open_endpoint(sid=None):
        broker = managed["Broker"](SimpleNamespace(opencode=adapter, worktree=checkout, expect_head=revision,
                                                   harness="pi", model=f"{PROVIDER}/{MODEL}", agent="fixture-text",
                                                   session=sid, worker="a" * 32 + ":t42", timeout=8))
        try:
            native = broker.open()
            scope = broker.describe()
            require(scope["harness"] == "pi" and scope["revision"] == revision
                    and (sid is None or scope["session"] == sid), "Managed ACP changed the pinned harness or session")
            yield native, scope["session"]
        finally:
            broker.close()
            if broker.native is not None:
                require(broker.native.child.poll() is not None, "The managed ACP broker did not retire the private Pi adapter")

    def prompt(native, request, text):
        native.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": text}]}, request=request)

    def refuse_overlapping(native, request):
        prompt(native, request, "This must never reach the provider.")
        rejected(native, request)

    with open_endpoint() as (native, sid):
        prompt(native, 3, SEED)
        require(native.wait(3, 8, handle_update=collect)["stopReason"] == "end_turn" and chunks == ["Saved."],
                "Native seed prompt did not stream and persist")
    transcript, = (Path(os.environ["HOS_PI_ACP_PROFILE"]) / "sessions").iterdir()
    seed = transcript.read_bytes()
    chunks.clear()
    with open_endpoint(sid) as (native, _):
        prompt(native, 6, HOLD)
        require(provider.hold_ready.wait(5), "Interruptible Pi turn never reached the private provider")
        native.send("$/cancel_request", {"requestId": 3})
        refuse_overlapping(native, 7)
        require(not provider.hold_closed.is_set(), "Stale cancellation reached the active Pi operation")
        native.send("$/cancel_request", {"requestId": 6})
        native.send("$/cancel_request", {"requestId": 6})
        require(native.wait(6, 8, handle_update=collect)["stopReason"] == "cancelled"
                and provider.hold_closed.wait(2) and chunks == ["partial"], "Exact Pi cancellation did not drain")
    cancelled = transcript.read_bytes()
    require(len(cancelled) > len(seed) and cancelled.startswith(seed), "Cancellation changed earlier native transcript bytes")
    chunks.clear()
    with open_endpoint(sid) as (native, _):
        prompt(native, 10, NEXT)
        require(provider.next_ready.wait(5), "Explicit next prompt never reached the reopened session")
        native.send("$/cancel_request", {"requestId": 6})
        refuse_overlapping(native, 11)
        provider.next_released.set()
        require(native.wait(10, 8, handle_update=collect)["stopReason"] == "end_turn" and "".join(chunks) == ANSWER,
                "Stale cancellation or session loss affected the exact next turn")
    resumed = transcript.read_bytes()
    require(len(resumed) > len(cancelled) and resumed.startswith(cancelled), "Pi did not append to its exact native transcript")
    require(not provider.errors and provider.requests == ["seed", "hold", "next"],
            f"Unexpected private provider trace: {provider.requests}, {provider.errors}")


def require_namespace(outside_netns):
    require(os.readlink("/proc/self/ns/net") != outside_netns and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path(path).exists() for path in ("/home", "/dev/dri", "/dev/kfd", "/dev/accel")),
            "Private CPU-only namespace was not established")


def probe(outside_netns):
    require_namespace(outside_netns)
    with tempfile.TemporaryDirectory() as temporary, ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
        scratch = Path(temporary)
        checkout, profile = scratch / "checkout", scratch / "pi"
        checkout.mkdir()
        profile.mkdir()
        (profile / "sessions").mkdir()
        os.environ["HOS_PI_ACP_PROFILE"] = str(profile)
        os.environ.update(HOS_PI_ACP_PROVIDER=PROVIDER, HOS_PI_ACP_MODEL=MODEL,
                          HOS_PI_ACP_ALIAS=f"{PROVIDER}/{MODEL}", HOS_PI_ACP_ROLE="fixture-text")
        model = {"id": MODEL, "name": MODEL, "reasoning": False, "input": ["text"], "contextWindow": 8192, "maxTokens": 256}
        (profile / "models.json").write_text(json.dumps({"providers": {PROVIDER: {
            "baseUrl": f"http://127.0.0.1:{provider.server_port}/v1", "apiKey": "local-unused",
            "api": "openai-completions", "models": [model]}}}))
        provider.requests, provider.errors = [], []
        provider.hold_ready, provider.hold_closed = threading.Event(), threading.Event()
        provider.next_ready, provider.next_released = threading.Event(), threading.Event()
        provider.daemon_threads = False
        thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            exercise(checkout, provider)
        finally:
            provider.next_released.set()
            provider.shutdown()
            thread.join(2)
        require(not thread.is_alive(), "Private provider did not retire")
    require(not scratch.exists(), "The private work directory survived teardown")
    return {"verified": True, "pi": "1.10.0", "transport": "hos-managed-acp NativeACP", "provider": "scripted CPU",
            "exact_session_resumed": True, "stale_cancel_ignored": True, "exact_cancel_drained": True,
            "one_continuation": True, "mcp_resources_refused": True, "provider_requests": len(provider.requests),
            "private_teardown": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pi-prefix", type=Path, help="directory containing the pinned npm node_modules tree")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns is not None:
        print(json.dumps(probe(args.outside_netns), indent=2))
        return 0
    if args.pi_prefix is None or not args.pi_prefix.is_absolute():
        parser.error("--pi-prefix requires the absolute path to the installed Pi npm prefix")
    metadata = json.loads((args.pi_prefix / PACKAGE / "package.json").read_text())
    if metadata.get("name") != "@earendil-works/pi-coding-agent" or metadata.get("version") != "1.10.0":
        parser.error("native Pi 1.10.0 is required")
    if not (bwrap := shutil.which("bwrap")):
        parser.error("Bubblewrap is required")
    fixture = Path(__file__).resolve()
    scripts = fixture.parents[2] / "scripts"
    broker = scripts / "hos-managed-acp"
    adapter = scripts / "hos-pi-acp"
    command = [bwrap, "--unshare-all", "--unshare-user", "--disable-userns", "--assert-userns-disabled",
               "--die-with-parent", "--new-session", "--clearenv", "--ro-bind", "/usr", "/usr",
               "--tmpfs", "/usr/local", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
               "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
               "--dir", "/sandbox-home", "--setenv", "HOME", "/sandbox-home", "--setenv", "PATH", "/usr/bin:/bin",
               "--setenv", "LANG", "C.UTF-8", "--setenv", "PI_OFFLINE", "1", "--chdir", "/tmp",
               "--ro-bind", str(args.pi_prefix), "/package", "--ro-bind", str(broker), "/fixture/hos-managed-acp",
               "--ro-bind", str(adapter), "/fixture/hos-pi-acp", "--ro-bind", str(fixture), "/fixture/private_hos_pi_acp.py", "--", "/usr/bin/python3", "-B",
               "/fixture/private_hos_pi_acp.py", "--outside-netns", os.readlink("/proc/self/ns/net")]
    return subprocess.run(command, check=False, timeout=60).returncode


if __name__ == "__main__":
    sys.exit(main())
