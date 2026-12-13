#!/usr/bin/env python3
"""Verify the managed Herdr launch and approval path with a private upstream."""

import argparse
from contextlib import ExitStack, closing
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import socket
import subprocess as sp
import sys
import threading
import time
from types import SimpleNamespace

from native_opencode_readiness import fixture_env, is_prompt
from private_hos_continuation import scripted_stream
from private_managed_acp import require

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
ROOT = Path("/scratch")
PROJECT = "managed-chat-fixture"
HOLDER = "codex:operator"
PROMPT = "Private managed Chat production route probe."
LIVE_PROMPT = ("Draft a generic Python CLI setup checklist in Markdown. Start with the checklist itself. "
               "Include ten entries, with a command and two sentences for each. This is a chat draft for review.")
LIVE_NPU_PROMPT = ("Draft a Markdown setup checklist for a generic Python CLI. Start immediately at item 1. "
                   "Write forty numbered entries, each with a command and two sentences explaining the command. "
                   "This is a chat draft for review and needs no tools.")
REPLY = "Private native gateway partial reply."
PI_FOLLOWUP = "Continue in the same private session."
PI_CONTINUED = "Private Pi session continued."
LIVE_PI_STARTED = "HOS_PI_CHAT_PRIMARY_7D36"
LIVE_PI_CONTINUED = "HOS_PI_CHAT_CONTINUED_91C5"
LIVE_PI_PROMPT = (f"Start your answer with the exact line {LIVE_PI_STARTED}. Then write the integers 1 through 400, "
                  "one per line, without skipping any. This is a draft in chat. Do not use any tools.")
LIVE_PI_FOLLOWUP = f"For this turn, reply with only {LIVE_PI_CONTINUED} on one line. Do not use any tools."
MODELS = {"gpu": "hos-qwen4", "npu": "qwen3.5:4b"}
PORTS = {"gpu": 18090, "npu": 18091}
MAX_BODY = 8 * 1024 * 1024


class ScriptedUpstream(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        body = json.dumps({"object": "list", "data": [{"id": self.server.model, "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != "/v1/chat/completions" or not 1 <= size <= 128 * 1024:
            return self.send_error(400)
        payload = json.loads(self.rfile.read(size))
        messages = payload["messages"]
        users = [row["content"] for row in messages if row["role"] == "user"]
        system = " ".join(str(row["content"]) for row in messages if row["role"] == "system").lower()
        session = self.headers.get("x-opencode-session-id") or self.headers.get("x-session-id")
        primary = len(users) == 1 and is_prompt(users[0], PROMPT) and "title generator" not in system
        continuation = (self.server.pi_chat and len(users) == 2 and is_prompt(users[0], PROMPT)
                        and is_prompt(users[1], PI_FOLLOWUP))
        if payload.get("model") != self.server.model or not users or PROMPT not in json.dumps(users):
            self.server.unexpected.append(self.path)
            return self.send_error(400)
        kind = "primary" if primary else "continuation" if continuation else "title"
        self.server.requests.append((kind, session))
        response = REPLY if primary else PI_CONTINUED if continuation else "Private managed Chat"
        data = scripted_stream(self.server.model, {"content": response}, "stop")
        if primary:
            data = data.split(b"\n\n", 1)[0] + b"\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            self.wfile.write(data)
            self.wfile.flush()
            if primary:
                self.server.admitted.set()
                self.connection.settimeout(25)
                if self.connection.recv(1) == b"":
                    self.server.disconnected.set()
        except (BrokenPipeError, ConnectionResetError):
            if primary:
                self.server.disconnected.set()
        except TimeoutError:
            pass


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=30)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(os.fspath(self.path))


def stream_evidence(line):
    """Return whether a Gufo SSE line carries assistant content or a terminal marker."""
    if not line.startswith(b"data:"):
        return False, False
    data = line[5:].strip()
    if data == b"[DONE]":
        return False, True
    event = json.loads(data)
    if not isinstance(event, dict) or not isinstance(event.get("choices"), list):
        return False, False
    content = terminal = False
    for choice in event["choices"]:
        delta = choice.get("delta") or {}
        text = delta.get("content")
        content |= isinstance(text, str) and bool(text)
        terminal |= bool(choice.get("finish_reason"))
    return content, terminal


class LiveUpstream(BaseHTTPRequestHandler):
    """Relay only this fixture's requests to the reserved host model socket."""

    timeout = 15

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/v1/models" or self.headers.get_all("Content-Length", []) not in ([], ["0"]):
            return self.reject(reason="unexpected models route or length")
        if self.headers.get_all("Transfer-Encoding") or self.headers.get_all("Expect"):
            return self.reject(reason="unsupported models headers")
        self.forward()

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.path != "/v1/chat/completions" or self.headers.get_all("Transfer-Encoding")
                or self.headers.get_all("Expect") or len(lengths) != 1
                or not re.fullmatch(r"[1-9][0-9]{0,7}", lengths[0])):
            return self.reject(reason="unexpected completion route or headers")
        length = int(lengths[0])
        if length > MAX_BODY:
            return self.reject(413, "oversized completion body")
        body = self.rfile.read(length)
        try:
            payload = json.loads(body)
            messages = payload["messages"]
            users = [row["content"] for row in messages if row["role"] == "user"]
            system = " ".join(str(row["content"]) for row in messages if row["role"] == "system").lower()
            pi_chat = getattr(self.server, "pi_chat", False)
            session = self.headers.get("x-session-id" if pi_chat else "x-opencode-session-id")
            prompt = self.server.prompt
            primary = len(users) == 1 and is_prompt(users[0], prompt) and "title generator" not in system
            continuation = (pi_chat and len(users) == 2 and is_prompt(users[0], prompt)
                            and is_prompt(users[1], LIVE_PI_FOLLOWUP))
            if len(body) != length or payload.get("model") != self.server.model or payload.get("stream") is not True:
                return self.reject(reason="unexpected completion model, length, or stream mode")
            if pi_chat:
                if not session or not (primary or continuation):
                    return self.reject(reason="completion was not tied to an approved Pi fixture prompt")
            elif (primary and not session) or (not primary and prompt not in json.dumps(users)):
                return self.reject(reason="completion was not tied to the approved fixture prompt")
        except (ValueError, KeyError, TypeError, RecursionError):
            return self.reject(reason="invalid completion body")

        kind = "primary" if primary else "continuation" if continuation else "title"
        with self.server.request_lock:
            if continuation:
                if self.server.requests != [("primary", session)] or not self.server.disconnected.is_set():
                    return self.reject(reason="Pi continuation did not follow Stop on the same session")
                self.server.continuation_started_ns = time.monotonic_ns()
            self.server.requests.append((kind, session))
            if sum(seen == kind for seen, _ in self.server.requests) != 1:
                return self.reject(reason="repeated completion kind")
        if primary or continuation:
            return self.forward(body, primary=primary)
        # OpenCode wraps the same prompt for a background title. Keep this
        # ancillary reply local so only the exact benchmark turn uses the model.
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        try:
            self.wfile.write(scripted_stream(self.server.model, {"content": "Private managed Chat"}, "stop"))
        except (BrokenPipeError, ConnectionResetError):
            pass

    def reject(self, code=400, reason="unexpected request"):
        self.server.unexpected.append(reason)
        self.send_error(code)

    def forward(self, body=None, *, primary=False):
        with closing(UnixHTTPConnection(self.server.unix_upstream)) as connection:
            headers = {key: self.headers[key] for key in ("Content-Type", "Accept", "x-opencode-session-id", "x-session-id")
                       if key in self.headers}
            try:
                connection.request(self.command, self.path, body, headers)
                response = connection.getresponse()
            except (OSError, http.client.HTTPException):
                return self.reject(502, "could not read the upstream response")
            with response:
                content_type = response.getheader("Content-Type") or ""
                if response.status != 200 or (body is not None and "text/event-stream" not in content_type.lower()):
                    return self.reject(502, "unexpected upstream response")
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.end_headers()
                if body is None:
                    data = response.read(MAX_BODY + 1)
                    if len(data) <= MAX_BODY:
                        self.wfile.write(data)
                    else:
                        self.server.unexpected.append("oversized live models response")
                    return
                self.forward_stream(response, primary)

    def forward_stream(self, response, primary):
        terminal = False
        while True:
            try:
                line = response.readline(MAX_BODY + 1)
                if not line:
                    break
                if len(line) > MAX_BODY:
                    raise ValueError("oversized live SSE line")
                content, finished = stream_evidence(line)
            except (OSError, ValueError, AttributeError, http.client.HTTPException):
                self.server.unexpected.append("invalid live SSE stream")
                return
            terminal |= finished
            try:
                self.wfile.write(line)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                if primary and self.server.admitted.is_set() and not terminal:
                    self.server.primary_disconnected_ns = time.monotonic_ns()
                    self.server.disconnected.set()
                return
            if primary and content and not terminal and not self.server.admitted.is_set():
                self.server.primary_started_ns = time.monotonic_ns()
                self.server.admitted.set()
        if not terminal:
            self.server.unexpected.append("incomplete live SSE stream")


def until(observe, description, timeout=24):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := observe():
            return result
        time.sleep(.08)
    raise RuntimeError(description)


def probe(hc, opencode, drive=None, backend="gpu", *, unix_upstream=None, pi_package=None,
          scripts=SCRIPTS, commands=None):
    live = unix_upstream is not None
    live_pi = live and pi_package is not None
    hos_entry = (commands / "hos",) if commands else (sys.executable, "-B", scripts / "hos")
    chat_entry = (commands / "hos-managed-chat",) if commands else (sys.executable, "-B", scripts / "hos-managed-chat")
    with ExitStack() as stack:
        root = ROOT / "operator"
        root.mkdir(mode=0o700)
        upstream = LiveUpstream if live else ScriptedUpstream
        gateway = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), upstream))
        gateway.model = MODELS[backend]
        gateway.pi_chat = pi_package is not None
        gateway.prompt = LIVE_PI_PROMPT if live_pi else {"gpu": LIVE_PROMPT, "npu": LIVE_NPU_PROMPT}[backend] if live else PROMPT
        gateway.unix_upstream = unix_upstream
        gateway.request_lock = threading.Lock()
        gateway.primary_started_ns = gateway.primary_disconnected_ns = None
        gateway.continuation_started_ns = None
        gateway_port = PORTS[backend]
        gateway.requests, gateway.unexpected = [], []
        gateway.admitted, gateway.disconnected = threading.Event(), threading.Event()
        gateway_runtime = runpy.run_path(str(scripts / "hos-gateway"))
        profile = {"valid": True}
        identity = {"unit": ["private-scripted-unit"], "container": ["private-scripted-container"]}

        def pi_profile():
            if not profile["valid"]:
                raise RuntimeError("Private warm Gufo profile mismatch")
            return identity

        fixture_hos = SimpleNamespace(PORTS={backend: gateway.server_port}, MODELS={"gpu": MODELS["gpu"]},
                                      NPU_PROFILES={"light": MODELS["npu"]},
                                      METRICS=root / "gateway-metrics.jsonl", preempt_requested=lambda _: False,
                                      pi_gpu_settings=lambda: None, pi_shared_gpu_profile=pi_profile,
                                      pi_shared_gpu_identity=lambda: identity)
        lane = gateway_runtime["Lane"](fixture_hos, backend)
        lane.owner_running = lambda: True  # The fixture borrows an upstream without acquiring another lease.
        handler = type("PrivateManagedChatGateway", (gateway_runtime["Handler"],),
                       {"lane": lane, "watchdog_config": {"first_output": 8.0, "total": 35.0}})
        routed = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", gateway_port), handler))
        for listener in (gateway, routed):
            server = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": .03}, daemon=True)
            server.start()
            stack.callback(server.join, 2)
            stack.callback(listener.shutdown)
        checkout = root / "checkout"
        checkout.mkdir(mode=0o700)
        env = fixture_env(root, gateway_port)
        env.pop("OPENCODE_CONFIG_CONTENT", None)
        env.update(HOS_HC=str(hc), HOS_SUPERVISOR_STATE_DIR=str(root / "ledger"),
                   HOS_SUPERVISOR_PROJECT=PROJECT, HOS_SUPERVISOR_ID=HOLDER, HOS_SUPERVISOR_GEN="1",
                   HOS_SUPERVISOR_AUTO_FAILOVER="1", HOS_HOST_ENV=str(root / "host.env"))
        (root / "host.env").write_text("HOS_GPU_QUANTIZATION=q4\nGUFO_SPECULATIVE=mtp\n")

        def run(*argv, timeout=9):
            return sp.run(argv, cwd=checkout, env=env, text=True, capture_output=True, timeout=timeout)

        def successful(*argv, timeout=9):
            result = run(*argv, timeout=timeout)
            require(result.returncode == 0, f"private command failed: {result.stderr[:320]}")
            return result.stdout.strip()

        def native(*argv):
            return json.loads(successful(str(hc), *argv, "--json") or "{}")

        def controller(*argv):
            raw = successful(sys.executable, "-B", str(scripts / "hos-supervisor"), "--project", PROJECT, *argv)
            return json.loads(raw) if raw else {}

        successful("git", "init", "-q")
        successful("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
                   "commit", "--allow-empty", "-qm", "Managed Agent Chat fixture")
        controller("init", "--holder", HOLDER)
        native("server", "start")
        stack.callback(native, "server", "stop")
        core = native("server", "status")["core"]["id"]
        runtime = ("--harness", "pi", "--pi-package", str(pi_package)) if pi_package else ("--opencode", str(opencode))
        launched = json.loads(successful(str(hc), "run", "--bg", "--json", "--name", "private-chat-route",
                                          "--no-parent", "--cwd", str(checkout), "--label", f"hos-project={PROJECT}",
                                          "--label", "hos-managed-acp=1", "--",
                                          *hos_entry, "agent", "--managed-chat",
                                          "--backend", backend, "--role", "light-editor", "--name", "private-chat-route",
                                          *(("--npu-profile", "light") if backend == "npu" else ()),
                                          *runtime, str(checkout)))
        address = launched["address"]
        if commands is not None:
            require(native("get", address)["argv"][:1] == [str(hos_entry[0])],
                    "native terminal did not launch the verified installed hos command")
        worker = f"{core}:{address}"
        endpoint = Path(f"/run/user/{os.getuid()}/hos-chat") / worker / "chat.sock"

        def request(op, *, rejected=False, **fields):
            command = json.dumps({"op": op, **fields})
            result = run(*chat_entry, "request",
                         "--worker", worker, "--json", command, timeout=70)
            reply = json.loads(result.stdout)
            require(reply.get("ok") is (not rejected) and (result.returncode == 0) is (not rejected),
                    f"unexpected managed {op} status: {reply}")
            return reply.get("result")

        def connected():
            if endpoint.is_socket():
                return request("status")
            terminal = native("get", address)
            if terminal["state"] == "finished":
                screen = native("read", address, "--lines", "12")
                raise RuntimeError(f"normal HOS launch exited before the private endpoint: {screen}")
            return None

        selected = until(connected, "normal HOS launch did not publish its private endpoint")
        invocation = selected["invocation"]
        require(selected["worker"] == worker and gateway.requests == [], "launch contacted unintended inference")
        if pi_package:
            profile["valid"] = False
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", gateway_port, timeout=4)) as probe:
                    probe.request("POST", gateway_runtime["PI_MANAGED_CHAT_POST"], json.dumps({"model": MODELS["gpu"]}))
                    with probe.getresponse() as refused:
                        require(refused.status == 503 and gateway.requests == [], "Wrong warm Gufo profile reached inference")
            finally:
                profile["valid"] = True
        original_terminal = native("get", address)

        def approve(handle):
            action = request("approval", invocation=invocation, handle=handle)
            require((action["project"], action["holder"], action["generation"]) == (PROJECT, HOLDER, 1),
                    "approval description could not be tied to the exact owner")
            controller("action-approve", action["id"], "--holder", HOLDER, "--generation", "1",
                       "--kind", action["kind"], "--target", action["target"], "--payload-sha256", action["payload_sha256"])

        panel_continue = None
        if drive is not None:
            execution, panel_continue = drive(stack=stack, env=env, checkout=checkout, worker=worker, invocation=invocation,
                                              request=request, approve=approve, gateway=gateway)
        else:
            send = request("prepare", invocation=invocation, kind="send", text=gateway.prompt)
            execution = send["execution"]
            request("execute", invocation=invocation, handle=send["handle"], rejected=True)
            require(gateway.requests == [], "unapproved Send reached the gateway")
            approve(send["handle"])
            request("execute", invocation=invocation, handle=send["handle"])
            require(gateway.admitted.wait(14), "approved native prompt did not reach the private gateway")
            running = until(lambda: (status if (status := request("status", invocation=invocation))["state"] == "running" else None),
                            "native execution did not become visible")
            require(running["execution"] == execution, "status changed the approved execution")
            stop = request("prepare", invocation=invocation, kind="stop", execution=execution)
            approve(stop["handle"])
            request("execute", invocation=invocation, handle=stop["handle"])
        require(gateway.disconnected.wait(4), "exact native Stop did not close the selected gateway stream")
        until(lambda: lane.passthrough_active == 0 and lane.active == 0, "managed gateway retained a request after Stop")
        final = request("status", invocation=invocation)
        terminal = native("get", address)
        primary = [session for kind, session in gateway.requests if kind == "primary"]
        require(len(primary) == 1 and primary[0], "the gateway did not receive exactly one attributed primary request")
        if pi_package:
            binding = endpoint.parent / "worker/pi-acp/native-session"
            require(binding.read_text() == primary[0] + "\n", "Gateway request did not carry the owned Pi session")
        require(not gateway.unexpected, f"the gateway rejected a fixture request or stream: {gateway.unexpected!r}")
        require(final["execution"] == execution and final["stop_reason"] == "cancelled",
                f"the selected execution did not report cancellation (state={final['state']}, reason={final['stop_reason']})")
        require((terminal["pid"], terminal["state"]) == (original_terminal["pid"], "live"),
                "the selected native terminal did not survive Stop")
        if pi_package:
            if live_pi:
                require(final["output"].strip().partition("\n")[0] == LIVE_PI_STARTED,
                        "the interrupted Pi stream did not start with the expected marker")
            followup = LIVE_PI_FOLLOWUP if live_pi else PI_FOLLOWUP
            if panel_continue is None:
                continued = request("prepare", invocation=invocation, kind="send", text=followup)
                approve(continued["handle"])
                request("execute", invocation=invocation, handle=continued["handle"])
            else:
                continued = panel_continue(followup)
            result = until(lambda: (row if (row := request("status", invocation=invocation))["state"] == "finished" else None),
                           "the explicitly approved Pi continuation did not finish")
            require(result["execution"] == continued["execution"] and result["stop_reason"] == "end_turn"
                    and result["output"].strip() == (LIVE_PI_CONTINUED if live_pi else PI_CONTINUED)
                    and gateway.requests == [("primary", primary[0]), ("continuation", primary[0])],
                    f"The Pi continuation did not reuse the approved native session: {result!r}, {gateway.requests!r}")
            require(binding.read_text() == primary[0] + "\n" and native("get", address)["pid"] == original_terminal["pid"],
                    "Pi continuation replaced the native session binding or terminal")
            require(not gateway.unexpected, f"the Pi continuation had relay errors: {gateway.unexpected!r}")
        native("kill", address)
        until(lambda: not endpoint.parent.exists(), "closing the real Herdr terminal left the private socket or worker state")
        evidence = {}
        if live:
            require(gateway.primary_started_ns is not None and gateway.primary_disconnected_ns is not None
                    and gateway.primary_started_ns < gateway.primary_disconnected_ns,
                    "the approved Stop did not interrupt a real partial model response")
            evidence = {"primary_started_ns": gateway.primary_started_ns,
                        "primary_disconnected_ns": gateway.primary_disconnected_ns,
                        "title_requests": sum(kind == "title" for kind, _ in gateway.requests)}
            if live_pi:
                evidence.update(continuation_started_ns=gateway.continuation_started_ns, exact_live_pi_markers=True)
        upstream_name = {"gpu": "Gufo", "npu": "FastFlowLM"}[backend]
        return {"actual_hos_agent_entrypoint": True, "approval_before_gateway_dispatch": True,
                "actual_hos_gateway_drained": True, "managed_panel_used": drive is not None,
                "matched_native_terminal_and_execution": True, "native_stop_disconnected_gateway": True,
                "private_runtime_removed_after_terminal_exit": True, "primary_requests": len(primary),
                "native_session": primary[0],
                "runtime": (f"private gateway with managed {upstream_name} upstream" if live
                            else f"private scripted {backend} route"),
                **({"same_pi_session_continued": True} if pi_package else {}),
                **evidence}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True, type=Path)
    runtimes = parser.add_mutually_exclusive_group(required=True)
    runtimes.add_argument("--opencode", type=Path)
    runtimes.add_argument("--pi-package", type=Path)
    parser.add_argument("--backend", choices=PORTS, default="gpu")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    runtime = args.pi_package or args.opencode
    if args.pi_package and args.backend != "gpu":
        parser.error("The Pi Chat fixture uses the GPU route")
    if args.outside_netns:
        require(args.outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "fixture requires private loopback and no accelerator nodes")
        print(json.dumps(probe(args.hc, args.opencode, backend=args.backend, pi_package=args.pi_package), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap or not args.hc.is_absolute() or not runtime.is_absolute():
        parser.error("Bubblewrap and absolute native runtime paths are required")
    argv = [bwrap, "--unshare-pid", "--unshare-net", "--unshare-ipc", "--die-with-parent", "--new-session",
            "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(ROOT),
            "--tmpfs", "/run", "--perms", "0700", "--dir", f"/run/user/{os.getuid()}",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(SCRIPTS.parent), "/hos",
            "--ro-bind", str(args.hc.resolve(strict=True)), "/hc", "--ro-bind", str(runtime.resolve(strict=True)), "/runtime",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(ROOT),
            "--", "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{Path(__file__).name}",
            "--hc", "/hc", "--pi-package" if args.pi_package else "--opencode", "/runtime", "--backend", args.backend,
            "--outside-netns", os.readlink("/proc/self/ns/net")]
    return sp.run(argv, timeout=110).returncode


if __name__ == "__main__":
    sys.exit(main())
