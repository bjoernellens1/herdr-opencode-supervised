#!/usr/bin/python3 -B
"""Exercise the managed ACP native wire against pinned Pi in a private CPU fixture."""

import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import runpy
import selectors
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import uuid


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


def read_lines(stream, output):
    try:
        with stream:
            for line in stream:
                output.put(json.loads(line))
    finally:
        output.put(None)


def send(stream, row):
    stream.write(json.dumps(row, separators=(",", ":")) + "\n")
    stream.flush()


class PiACP:
    """The broker's native ACP methods only. This endpoint advertises no tools or consent delegation."""

    def __init__(self):
        require_namespace(os.environ["FIXTURE_OUTSIDE_NETNS"])
        self.checkout = Path.cwd()
        self.profile = Path(os.environ["FIXTURE_PI_PROFILE"])
        self.incoming, self.events = queue.Queue(), queue.Queue()
        self.child = None
        self.active = None
        self.session = None
        self.seen = set()
        self.initialized = False

    def reply(self, request, *, result=None, error=None):
        if error is not None:
            send(sys.stdout, {"jsonrpc": "2.0", "id": request, "error": {"code": -32602, "message": error}})
        else:
            send(sys.stdout, {"jsonrpc": "2.0", "id": request, "result": result})

    def open(self, requested):
        sessions = self.profile / "sessions"
        entries = list(sessions.iterdir())
        cli = ["/usr/bin/node", str(Path("/package") / PACKAGE / "dist/bundle/cli.js"),
               "--mode", "rpc", "--provider", PROVIDER, "--model", MODEL, "--thinking", "off",
               "--agent-dir", str(self.profile), "--session-dir", str(sessions), "--no-tools",
               "--offline", "--no-approve", "--no-extensions", "--no-skills", "--no-mcp",
               "--no-prompt-templates", "--no-context-files"]
        if requested is None:
            require(not entries, "A new fixture session requires empty private state")
        else:
            require(str(uuid.UUID(requested)) == requested and len(entries) == 1, "Invalid Pi resume identity")
            path, = entries
            require(path.is_file() and not path.is_symlink() and path.name.endswith(f"_{requested}.jsonl"),
                    "Resume did not resolve to the private native transcript")
            with path.open() as stream:
                header = json.loads(stream.readline())
            require((header.get("type"), header.get("id"), header.get("cwd")) == ("session", requested, str(self.checkout)),
                    "Pi native transcript header did not match the requested session")
            cli += ["--session", str(path)]
        self.child = subprocess.Popen(cli, cwd=self.checkout, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        threading.Thread(target=read_lines, args=(self.child.stdout, self.events), daemon=True).start()
        send(self.child.stdin, {"type": "get_state", "id": "open"})
        state = self.events.get(timeout=8)
        require(state and state.get("id") == "open" and state.get("success") is True, "Pi did not attest its open session")
        data = state["data"]
        sid = data["sessionId"]
        require(str(uuid.UUID(sid)) == sid and Path(data["sessionFile"]).parent == sessions
                and (data["model"]["provider"], data["model"]["id"]) == (PROVIDER, MODEL)
                and (requested is None or (sid, Path(data["sessionFile"])) == (requested, entries[0])),
                "Pi selected a different native session or provider")
        self.session = sid
        return {"sessionId": sid, "configOptions": [
            {"id": "model", "currentValue": f"{PROVIDER}/{MODEL}"}, {"id": "mode", "currentValue": "fixture-text"}]}

    def receive(self, row):
        request, method, params = row.get("id"), row.get("method"), row.get("params")
        if row.get("jsonrpc") != "2.0" or not isinstance(params, dict):
            return
        if request is None and method == "$/cancel_request":
            active = self.active
            if (active and type(params.get("requestId")) is int and params == {"requestId": active["request"]}
                    and not active["abort"] and active["settled"] is None):
                active["abort"] = True
                send(self.child.stdin, {"type": "abort", "id": f"abort-{active['request']}"})
            return
        if type(request) is not int or request in self.seen:
            if type(request) is int:
                self.reply(request, error="Repeated ACP request ID")
            return
        self.seen.add(request)
        if method == "initialize" and params.get("protocolVersion") == 1 and not self.initialized:
            self.initialized = True
            self.reply(request, result={"protocolVersion": 1, "agentInfo": {"name": "Pi", "version": "1.10.0"},
                                        "agentCapabilities": {"loadSession": True}})
        elif method in {"session/new", "session/resume", "session/load"} and self.initialized and self.child is None:
            resume = method != "session/new"
            expected = {"cwd", "mcpServers", "sessionId"} if resume else {"cwd", "mcpServers"}
            if params.keys() != expected or params["cwd"] != str(self.checkout) or params["mcpServers"] != []:
                self.reply(request, error="Unsupported checkout or MCP resources")
                return
            try:
                result = self.open(params["sessionId"] if resume else None)
            except (ValueError, RuntimeError, OSError, KeyError) as exc:
                self.reply(request, error=str(exc))
                return
            self.reply(request, result=result)
        elif method == "session/prompt" and self.session is not None and not self.active:
            parts = params.get("prompt")
            if (params.get("sessionId") != self.session or not isinstance(parts, list) or len(parts) != 1
                    or not isinstance(parts[0], dict) or parts[0].keys() != {"type", "text"}
                    or parts[0]["type"] != "text" or not isinstance(parts[0]["text"], str)
                    or not parts[0]["text"].strip() or parts[0]["text"].lstrip().startswith("/")
                    or "\0" in parts[0]["text"] or len(parts[0]["text"].encode()) > 24000):
                self.reply(request, error="Prompt is outside the pinned text session")
                return
            self.active = dict(request=request, abort=False, abort_received=False, accepted=False, settled=None, error=False)
            send(self.child.stdin, {"type": "prompt", "id": f"prompt-{request}", "message": parts[0]["text"]})
        else:
            self.reply(request, error="Unsupported or busy ACP method")

    def native_event(self, row):
        require(row is not None, "Pi closed the RPC stream before adapter shutdown")
        active = self.active
        if not active:
            return
        request = active["request"]
        kind = row["type"]
        if kind == "response":
            if row.get("id") == f"prompt-{request}" and row.get("success") is True:
                active["accepted"] = True
            elif row.get("id") == f"abort-{request}" and active["abort"] and row.get("success") is True:
                active["abort_received"] = True
            else:
                self.reply(request, error="Pi refused the pinned native operation")
                self.active = None
                return
        elif kind == "message_update":
            delta = row.get("assistantMessageEvent", {})
            if delta.get("type") == "text_delta":
                send(sys.stdout, {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": self.session,
                                  "update": {"sessionUpdate": "agent_message_chunk",
                                             "content": {"type": "text", "text": delta["delta"]}}}})
        elif kind == "message_end":
            message = row.get("message", {})
            active["error"] |= message.get("role") == "assistant" and message.get("stopReason") == "error"
        elif kind == "agent_settled":
            active["settled"] = row["aborted"]
        if active["accepted"] and active["settled"] is not None and (not active["abort"] or active["abort_received"]):
            if active["error"] or active["settled"] != active["abort"]:
                self.reply(request, error="Pi terminal event did not match the requested operation")
            else:
                self.reply(request, result={"stopReason": "cancelled" if active["abort"] else "end_turn"})
            self.active = None

    def run(self):
        threading.Thread(target=read_lines, args=(sys.stdin, self.incoming), daemon=True).start()
        try:
            while True:
                try:
                    row = self.incoming.get(timeout=.01)
                except queue.Empty:
                    pass
                else:
                    if row is None:
                        return
                    self.receive(row)
                while not self.events.empty():
                    self.native_event(self.events.get_nowait())
        finally:
            if self.child is not None:
                self.child.stdin.close()
                try:
                    self.child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                    self.child.wait(timeout=2)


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
    transport = runpy.run_path("/fixture/hos-managed-acp")["NativeACP"]
    adapter = Path("/fixture/private_hos_pi_acp.py")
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

    @contextlib.contextmanager
    def open_endpoint(init, opened, sid=None):
        native = transport(adapter, checkout)
        try:
            native.send("initialize", {"protocolVersion": 1, "clientCapabilities": {}}, request=init)
            result = native.wait(init, 8)
            require(result["protocolVersion"] == 1 and result["agentInfo"] == {"name": "Pi", "version": "1.10.0"},
                    "ACP endpoint did not identify the pinned Pi build")
            params = {"cwd": str(checkout), "mcpServers": []}
            if sid is not None:
                params["sessionId"] = sid
            else:
                native.send("session/new", dict(params, mcpServers=[{"name": "fixture-prohibited"}]), request=0)
                rejected(native, 0)
            native.send("session/resume" if sid is not None else "session/new", params, request=opened)
            result = native.wait(opened, 8)
            require(sid is None or result["sessionId"] == sid, "ACP reopen changed the native Pi session")
            yield native, result["sessionId"]
        finally:
            require(native.retire(), "The managed ACP transport did not retire the private Pi adapter")

    def prompt(native, request, text):
        native.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": text}]}, request=request)

    def refuse_overlapping(native, request):
        prompt(native, request, "This must never reach the provider.")
        rejected(native, request)

    with open_endpoint(1, 2) as (native, sid):
        prompt(native, 3, SEED)
        require(native.wait(3, 8, handle_update=collect)["stopReason"] == "end_turn" and chunks == ["Saved."],
                "Native seed prompt did not stream and persist")
    transcript, = (Path(os.environ["FIXTURE_PI_PROFILE"]) / "sessions").iterdir()
    seed = transcript.read_bytes()
    chunks.clear()
    with open_endpoint(4, 5, sid) as (native, _):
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
    with open_endpoint(8, 9, sid) as (native, _):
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
        os.environ["FIXTURE_PI_PROFILE"] = str(profile)
        os.environ["FIXTURE_OUTSIDE_NETNS"] = outside_netns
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
    if sys.argv[1:] == ["acp"]:
        PiACP().run()
        return 0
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
    broker = fixture.parents[2] / "scripts/hos-managed-acp"
    command = [bwrap, "--unshare-all", "--unshare-user", "--disable-userns", "--assert-userns-disabled",
               "--die-with-parent", "--new-session", "--clearenv", "--ro-bind", "/usr", "/usr",
               "--tmpfs", "/usr/local", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
               "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
               "--dir", "/sandbox-home", "--setenv", "HOME", "/sandbox-home", "--setenv", "PATH", "/usr/bin:/bin",
               "--setenv", "LANG", "C.UTF-8", "--setenv", "PI_OFFLINE", "1", "--chdir", "/tmp",
               "--ro-bind", str(args.pi_prefix), "/package", "--ro-bind", str(broker), "/fixture/hos-managed-acp",
               "--ro-bind", str(fixture), "/fixture/private_hos_pi_acp.py", "--", "/usr/bin/python3", "-B",
               "/fixture/private_hos_pi_acp.py", "--outside-netns", os.readlink("/proc/self/ns/net")]
    return subprocess.run(command, check=False, timeout=60).returncode


if __name__ == "__main__":
    sys.exit(main())
