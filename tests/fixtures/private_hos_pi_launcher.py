#!/usr/bin/python3 -B
"""Exercise the installed-layout Pi assignment launcher in a private Herdr environment."""

import argparse
import contextlib
import fcntl
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import re
import runpy
import select
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid


HOS = "/candidate/lib/hos"
STANDALONE_HOS = "/candidate/lib/hos-under-test"
ACP = "/candidate/lib/hos-acp"
GATEWAY = "/candidate/lib/hos-gateway"
SUPERVISOR = "/candidate/lib/hos-supervisor"
REAL_SUPERVISOR = "/fixture/hos-supervisor"
MCP = "/candidate/lib/hos-mcp"
HC = "/fixture/hc"
SELF = "/fixture/private_hos_pi_launcher.py"
MODEL = "hos-qwen4"
MODEL_REL = "fixture/qwen4-35b-a3b-ud-q4_k_xl-00001-of-00002.gguf"
NAME = "pi-launcher"
SEED = "Remember the key HOS-LAUNCHER-7."
UPDATE = "Return the remembered key."
ANSWER = "HOS-LAUNCHER-7"
SCOPED_SEED_NAME = "scope-pi-seed"
PHYSICAL_SOCKET = "/physical-gufo.sock"
PHYSICAL_TASK = f"Reply with only {ANSWER}. Do not use any tools or inspect any files."
WORKER_SCOPE = "Do not launch GPU/NPU jobs or background processes (accelerators are hidden from your shell).\n\n"
INITIAL_LEAD = "Execute the bounded task below; return a short evidence report. "
RESUME_LEAD = ("Continue your previous session. The supervisor sends this update; it supersedes conflicting "
               "earlier instructions. Return a short evidence report.\n\n")
PHYSICAL_PROMPT = INITIAL_LEAD + WORKER_SCOPE + PHYSICAL_TASK
RECOVERY_KEY = "HOS-PARENT-RECOVERY-29"
RECOVERY_STARTED = "HOS-PARENT-SEED-STARTED"
RECOVERY_TASK = (f"Remember the exact key {RECOVERY_KEY}. Start your reply with the exact line {RECOVERY_STARTED}. "
                 "Then write 96 numbered lines, each in the form '1. retained private note'. "
                 "Continue through 96. Do not inspect files or use tools.")
RECOVERY_UPDATE = "Reply with only the exact key from my previous turn. Do not inspect files or use tools."
RECOVERY_PROMPTS = (INITIAL_LEAD + WORKER_SCOPE + RECOVERY_TASK, RESUME_LEAD + WORKER_SCOPE + RECOVERY_UPDATE)
CANCEL_HOLD = "Begin a synthetic draft without changing the remembered key."
CANCEL_PARTIAL = "Synthetic partial draft."
RUNTIME_ASSETS = {
    "hos": "scripts/hos",
    "hos-gateway": "scripts/hos-gateway",
    "hos-supervisor": "scripts/hos-supervisor",
    "hos-mcp": "scripts/hos-mcp",
    "hos_pi_worker.py": "scripts/hos_pi_worker.py",
    "hos-numbered-read.mjs": "pi-extensions/hos-numbered-read.mjs",
    "context/managed-chat-opencode.json": "config/opencode.json",
}


def message_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(part.get("type") == "text" for part in content):
        return "".join(part["text"] for part in content)
    return None


def recovery_turn(messages):
    users = [message_text(row["content"]) for row in messages if row["role"] == "user"]
    assistants = [message_text(row["content"]) for row in messages if row["role"] == "assistant"]
    if users == list(RECOVERY_PROMPTS[:1]) and not assistants:
        return 0
    require(users == list(RECOVERY_PROMPTS) and len(assistants) == 1 and isinstance(assistants[0], str)
            and assistants[0].lstrip().startswith(RECOVERY_STARTED), "unexpected exact Pi recovery history")
    return 1


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def installed_assets(library, repo):
    from private_hos_headless_resume import installed_command

    installed_command(library)
    digests = {}
    for name, source in RUNTIME_ASSETS.items():
        path = library / name
        require(path.is_file() and path.resolve(strict=True) == path, f"invalid installed asset: {name}")
        data = path.read_bytes()
        require(data == (repo / source).read_bytes(), f"installed asset differs from the reviewed checkout: {name}")
        digests[name] = hashlib.sha256(data).hexdigest()
    return digests


def verify_mounted_installed_assets(expected):
    require(expected.keys() == RUNTIME_ASSETS.keys(), "installed runtime pin is incomplete")
    verified = {}
    for name, digest in expected.items():
        path = Path(REAL_SUPERVISOR if name == "hos-supervisor" else f"/candidate/lib/{name}")
        require(os.statvfs(path).f_flag & os.ST_RDONLY,
                f"installed asset mount must be read-only: {name}")
        verified[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        require(verified[name] == digest, f"mounted installed asset changed: {name}")
    return verified


def run(*argv, cwd=None, check=True, env=None, data=None, timeout=12):
    result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env, input=data)
    if check and result.returncode:
        raise RuntimeError(f"{Path(argv[0]).name} {argv[1:3]} failed: {result.stderr.strip()[-1000:]}")
    return result


def wait_for(predicate, detail, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(.025)
    raise RuntimeError(detail)


def physical_rpc(path, *, method="GET"):
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=8)) as connection:
        connection.request(method, path)
        with connection.getresponse() as response:
            require(response.status == 200, "physical Gufo attestation failed")
            return json.load(response)


def physical_identity(path):
    identity = physical_rpc(path)
    require(set(identity) == {"unit", "gufo"} and all(len(identity[key]) == 4 for key in identity),
            "unexpected physical Gufo identity")
    return identity


@contextlib.contextmanager
def physical_backend(host):
    require(Path(PHYSICAL_SOCKET).is_socket(), "private physical Gufo socket is missing")
    process = subprocess.Popen(["/usr/bin/socat", "TCP4-LISTEN:18080,bind=127.0.0.1,reuseaddr,fork",
                                f"UNIX-CONNECT:{PHYSICAL_SOCKET}"], stdin=subprocess.DEVNULL)
    try:
        def listening():
            require(process.poll() is None, "private Gufo transport exited")
            with socket.socket() as test:
                test.settimeout(.1)
                return test.connect_ex(("127.0.0.1", 18080)) == 0

        wait_for(listening, "private Gufo transport did not listen", timeout=3)
        yield
        require(not any(host.held(lease) for lease in (*host.lease_names, "agent-gpu")),
                "private shared lane retained a worker or gateway lease")
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


class GufoFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        bodies = {"/ready": {"status": "ok"}, "/v1/models": {"data": [{"id": MODEL}]}, "/props": {
            "model_alias": MODEL, "model_path": "/models/" + self.server.fixture.props_model, "modalities": {"vision": False},
            "default_generation_settings": {"n_ctx": 131072}, "total_slots": 1,
        }}
        if self.path not in bodies:
            return self.send_error(404)
        body = json.dumps(bodies[self.path]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def emit(self, text, reason=None):
        data = {"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": MODEL,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": reason}]}
        self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def cancel_turn(self, fixture, messages, session):
        order = ("seed", "recovery", "held") if fixture.public_acp else ("seed", "held", "recovery")
        index = len(fixture.requests)
        require(index < len(order) and all(previous[1] == session for previous in fixture.requests),
                "unexpected cancellation provider retry or native UUID")
        users = [message_text(row["content"]) for row in messages if row["role"] == "user"]
        assistants = [message_text(row["content"]) for row in messages if row["role"] == "assistant"]
        seed, hold, recall = (INITIAL_LEAD + WORKER_SCOPE + SEED, RESUME_LEAD + WORKER_SCOPE + CANCEL_HOLD,
                              RESUME_LEAD + WORKER_SCOPE + UPDATE)
        if fixture.public_acp:
            expected = (([seed],), ([seed, recall],), ([seed, recall, hold],))
            replies = (([],), (["Saved."],), (["Saved.", ANSWER],))
        else:
            expected = (([seed],), ([seed, hold],), ([seed, recall], [seed, hold, recall]))
            prior = (["Saved."], ["Saved.", CANCEL_PARTIAL])
            replies = (([],), prior, prior)
        require(users in expected[index] and all(row["role"] in {"system", "user", "assistant"}
                and not row.get("tool_calls") for row in messages)
                and assistants in replies[index],
                f"unexpected provider history for {order[index]}")
        fixture.requests.append((order[index], session))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if order[index] != "held":
            self.emit("Saved." if index == 0 else ANSWER, "stop")
            self.wfile.write(b"data: [DONE]\n\n")
            return
        self.emit(CANCEL_PARTIAL)
        fixture.cancel_held.set()
        readable, _, _ = select.select([self.connection], [], [], 8)
        require(readable, "cancelled Pi provider connection did not close")
        try:
            require(self.connection.recv(1, socket.MSG_PEEK) == b"", "unexpected bytes after held Pi request")
        except ConnectionResetError:
            pass
        fixture.cancel_closed.set()

    def do_POST(self):
        fixture = self.server.fixture
        try:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            sid = self.headers["X-Session-Id"]
            if fixture.provider_reply is not None:
                lease_states = {name: fixture.held(name) for name in fixture.lease_names}
                require(self.path == "/v1/chat/completions" and self.headers.get("Authorization") in (None, "Bearer local-unused")
                        and all(lease_states.values()) and not fixture.held("agent-gpu"),
                        f"private provider scope changed: route={self.path}, credentials={self.headers.get('Authorization') is not None}, "
                        f"lease_states={lease_states}, agent_slot={fixture.held('agent-gpu')}")
                return fixture.provider_reply(self, body, sid)
            require(self.path == "/v1/chat/completions" and body.get("model") == MODEL and body.get("stream") is True
                    and body.get("reasoning_effort") == fixture.effort and self.headers.get("Authorization") is None,
                    "Unexpected provider route, role, or credential")
            require(all(fixture.held(name) for name in fixture.lease_names), "Native request lacked its HOS leases")
            if fixture.shared:
                require(not fixture.held("agent-gpu") and self.headers.get("X-HOS-Shared-Registration") is None
                        and self.headers.get("X-HOS-Shared-Worker") is None, "Shared worker borrowed or leaked authority")
            if fixture.native_scope:
                return fixture.native_scope.pi_reply(self, body, sid)
            require(not fixture.held("npu") and not fixture.held("agent-npu"), "GPU launch acquired an unrelated NPU lease")
            if fixture.cancel_recovery:
                return self.cancel_turn(fixture, body["messages"], sid)
            turn = recovery_turn(body["messages"]) if fixture.parent_recovery else None
            users = [json.dumps(row["content"]) for row in body["messages"] if row["role"] == "user"]
            require(fixture.parent_recovery or users and SEED in users[0], "Original user turn missing from native session")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if fixture.parent_recovery:
                require(len(fixture.requests) == turn and (not turn or fixture.requests[0][1] == sid),
                        "unexpected scripted recovery request or session")
                fixture.requests.append(("seed" if turn == 0 else "continuation", sid))
                if turn == 0:
                    self.emit(RECOVERY_STARTED + "\n")
                    fixture.recovery_active.set()
                    require(fixture.recovery_release.wait(10), "private parent boundary was not reached")
                    self.emit("Synthetic seed finished.", "stop")
                else:
                    self.emit(RECOVERY_KEY, "stop")
            elif len(users) == 1:
                if fixture.capture_authority:
                    fixture.scoped_authority = fixture.capture_authority()
                fixture.requests.append(("seed", sid))
                self.emit("Saved.", "stop")
            else:
                require(len(users) == 2 and UPDATE in users[1], "Unexpected continuation prompt")
                fixture.requests.append(("continuation", sid))
                self.emit("HOS-")
                fixture.continuation_active.set()
                require(fixture.continue_reply.wait(8), "The fixture did not release its continuation")
                self.emit("LAUNCHER-7", "stop")
            self.wfile.write(b"data: [DONE]\n\n")
        except Exception as exc:
            fixture.errors.append(str(exc))


def check_scoped_physical_request(body, prompt, effort, output):
    messages = body["messages"]
    require(body["model"] == MODEL and body["stream"] is True and body["reasoning_effort"] == effort
            and type(body.get("max_tokens")) is int and body["max_tokens"] == output
            and body.get("stream_options") == {"include_usage": True}
            and not body.keys() - {"model", "messages", "tools", "stream", "tool_choice",
                                   "parallel_tool_calls", "reasoning_effort", "max_tokens", "stream_options"}
            and [row["role"] for row in messages] == ["system", "user"]
            and not any(row.get("tool_calls") for row in messages)
            and messages[1]["content"] in (prompt, [{"type": "text", "text": prompt}]),
            "physical Pi request changed its bounded one-turn body")


class PhysicalGufoBridge(BaseHTTPRequestHandler):
    timeout = 8

    def log_message(self, *_):
        pass

    def reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        try:
            if self.path == "/fixture/profile":
                return self.reply(self.server.attest(profile=True))
            if self.path == "/fixture/identity":
                return self.reply(self.server.attest())
            if self.path == "/ready":
                self.server.attest()
                require(self.server.ready(), "physical Gufo is not ready")
                return self.reply({"status": "ok"})
            if self.path == "/v1/models":
                self.server.attest(profile=True)
                return self.reply({"data": [{"id": MODEL}]})
            if self.path == "/fixture/recovery-progress" and self.server.parent_recovery:
                seen = bool(self.server.seed_outputs)
                active = seen and not self.server.seed_finished and self.server.gpu_processing()
                return self.reply({"seed_visible": seen, "physical_slot_active": bool(active)})
            return self.send_error(404)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            self.server.errors.append(str(error))
            return self.send_error(503)

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.path != "/v1/chat/completions" or self.headers.get_all("Expect") or self.headers.get_all("Transfer-Encoding")
                or len(lengths) != 1 or not re.fullmatch(r"[1-9][0-9]{0,5}", lengths[0])):
            return self.send_error(400)
        data = self.rfile.read(int(lengths[0]))
        try:
            body = json.loads(data)
            messages = body["messages"]
            users = [row["content"] for row in messages if row["role"] == "user"]
            sessions = self.headers.get_all("X-Session-Id", [])
            session = sessions[0] if len(sessions) == 1 else ""
            recovery = getattr(self.server, "parent_recovery", False)
            prompt = getattr(self.server, "approved_prompt", PHYSICAL_PROMPT)
            effort = getattr(self.server, "approved_effort", "none")
            turn = recovery_turn(messages) if recovery else 0
            roles = {"system", "user", "assistant"} if recovery else {"system", "user"}
            require(len(data) == int(lengths[0]) and body["model"] == MODEL and body["stream"] is True
                    and body["reasoning_effort"] == effort
                    and all(row["role"] in roles and not row.get("tool_calls") for row in messages)
                    and (recovery or users in ([prompt], [[{"type": "text", "text": prompt}]]))
                    and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", session)
                    and not any(key in self.headers for key in ("Authorization", "Cookie", "X-Api-Key",
                                                               "X-HOS-Shared-Registration", "X-HOS-Shared-Worker")),
                    "physical relay refused a request outside the exact approved assignment")
            output = getattr(self.server, "approved_output", None)
            if output is not None:
                check_scoped_physical_request(body, prompt, effort, output)
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError) as error:
            self.server.errors.append(str(error))
            return self.send_error(400)
        with self.server.guard:
            if len(self.server.sessions) != turn or (turn and self.server.sessions[0] != session):
                self.server.errors.append("physical relay refused a repeated or unrelated generation request")
                return self.send_error(409)
            self.server.sessions.append(session)
        try:
            self.server.attest()
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=22)) as upstream:
                upstream.connect()
                self.server.attest()
                upstream.request("POST", self.path, data, {"Content-Type": "application/json", "X-Session-Id": session})
                with upstream.getresponse() as response:
                    kind = response.getheader("Content-Type", "")
                    require(response.status == 200 and "text/event-stream" in kind, "physical Gufo did not return SSE")
                    self.send_response(200)
                    self.send_header("Content-Type", kind)
                    self.end_headers()
                    if recovery and turn == 0:
                        self.recovery_seed(response)
                    elif output is not None:
                        self.finish_scoped_turn(response, session)
                    else:
                        while chunk := response.read1(8192):
                            self.wfile.write(chunk)
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError,
                http.client.HTTPException, subprocess.SubprocessError) as error:
            self.server.errors.append(str(error))

    def finish_scoped_turn(self, response, session):
        complete, content, stopped = False, False, False
        while line := response.readline(8192):
            if line.startswith(b"data:"):
                data = line[5:].strip()
                if data == b"[DONE]":
                    complete = True
                else:
                    for row in json.loads(data).get("choices", []):
                        content |= bool(row.get("delta", {}).get("content"))
                        stopped |= row.get("finish_reason") == "stop"
            self.wfile.write(line)
        require(complete and content and stopped, "scoped physical Gufo did not finish one text response")
        self.server.completed.append(session)

    def recovery_seed(self, response):
        while line := response.readline(8192):
            if line.startswith(b"data:"):
                data = line[5:].strip()
                if data == b"[DONE]":
                    self.server.seed_finished = True
                elif any(row.get("delta", {}).get("content") for row in json.loads(data).get("choices", [])):
                    self.server.seed_outputs.append(time.monotonic_ns())
            self.wfile.write(line)
        require(self.server.seed_finished, "recovery seed did not finish its physical SSE stream")


def hardware_shared(command, *, scoped_turn=None, physical_handoff=False):
    from private_hos_managed_chat_panel import gpu_drained, gpu_progress, reserved_gufo

    recovery = "--parent-recovery" in command
    require(not (recovery and scoped_turn), "choose a single scoped physical turn or the parent-loss replay")
    bridge_handler = PhysicalGufoBridge
    if physical_handoff:
        from private_hos_pi_inflight_handback import PhysicalHandoffBridge, verify_physical_handoff

        bridge_handler = PhysicalHandoffBridge
    with reserved_gufo() as (hos, epoch, floor), tempfile.TemporaryDirectory(prefix="hos-physical-pi-shared-") as temporary:
        expected = hos["pi_shared_gpu_profile"]()
        require(expected["unit"][0] == epoch and gpu_drained(hos), "physical Gufo owner did not start idle")

        def attest(*, profile=False):
            require(hos["mem_available_gib"]() >= floor, "physical GPU memory crossed the safety floor")
            observed = hos["pi_shared_gpu_profile" if profile else "pi_shared_gpu_identity"]()
            require(observed == expected, "physical Gufo unit or container changed")
            return observed

        class Bridge(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

        path = Path(temporary) / "gufo.sock"
        with Bridge(str(path), bridge_handler) as bridge, contextlib.ExitStack() as cleanup:
            bridge.attest, bridge.ready = attest, lambda: hos["gufo_probe"]("/ready")[0] == 200
            bridge.port, bridge.errors, bridge.sessions, bridge.guard = hos["PORTS"]["gpu"], [], [], threading.Lock()
            bridge.parent_recovery = recovery
            if scoped_turn is not None:
                bridge.approved_prompt, bridge.approved_effort, bridge.approved_output = scoped_turn
                bridge.completed = []
            bridge.seed_outputs, bridge.seed_finished, bridge.gpu_processing = [], False, lambda: gpu_progress(hos)
            if physical_handoff:
                bridge_handler.configure(bridge)
                # The child may fail while its private relay is holding the terminal event.
                cleanup.callback(bridge.handoff_release.set)
            server = threading.Thread(target=bridge.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
            server.start()
            cleanup.callback(server.join, 2)
            cleanup.callback(bridge.shutdown)
            index = command.index("--")
            argv = [*command[:index], "--ro-bind", str(path), PHYSICAL_SOCKET, *command[index:]]
            with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as child:
                readings, deadline = [], time.monotonic() + (90 if physical_handoff else 80 if recovery or scoped_turn is not None else 55)
                try:
                    while child.poll() is None:
                        require(time.monotonic() < deadline, "private shared Pi physical assignment timed out")
                        available = hos["mem_available_gib"]()
                        readings.append(available)
                        require(available >= floor and hos["gufo_service_epoch"]() == ("active", epoch),
                                "physical Gufo owner changed or available memory crossed the floor")
                        time.sleep(.15)
                finally:
                    if child.poll() is None:
                        child.terminate()
                        try:
                            child.wait(timeout=4)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait(timeout=4)
                stdout = child.communicate(timeout=3)[0]
            require(child.returncode == 0, f"private shared Pi assignment failed: {bridge.errors!r}")
            result = json.loads(stdout)
            count = 2 if recovery else 1
            if physical_handoff:
                result.update(verify_physical_handoff(bridge, epoch, result))
                count, session = 3, result["native_session"]
            elif scoped_turn is not None:
                require(result.get("native_pi_report_read_and_acknowledged") is True
                        and result.get("same_native_session") is True and result.get("pi_requests") == 1
                        and bridge.completed == [result["pi_session"]],
                        "no completed physical Pi response was acknowledged by the attested native Claude session")
                session = result["pi_session"]
            else:
                require(result.get("verified") is True, "private shared Pi verification failed")
                session = result["session"]
            require(bridge.sessions == [session] * count and not bridge.errors,
                    f"unexpected approved physical generation count, session or relay error: {bridge.errors!r}")
            if recovery:
                boundary = result["parent_lost_monotonic_ns"]
                require(result["physical_slot_active_after_parent_loss"] and bridge.seed_finished
                        and bridge.seed_outputs[0] < boundary < bridge.seed_outputs[-1],
                        "no physical first-turn output straddled the exact parent-loss boundary")
                result.update(physical_output_continued_after_parent_loss=True,
                              physical_output_after_parent_loss_s=(bridge.seed_outputs[-1] - boundary) / 1e9)
            elif not physical_handoff:
                result["one_exact_physical_request"] = True
            wait_for(lambda: gpu_drained(hos), "physical Gufo slot or queue did not drain")
            attest(profile=True)
        result.update(physical_gufo=True, exact_physical_requests=1 if physical_handoff else count, same_physical_invocation=True,
                      physical_slot_and_queue_drained=True, min_available_gib=min(readings), memory_floor_gib=floor)
    result["managed_gpu_released"] = True
    return result


class GpuUnitFixture(socketserver.StreamRequestHandler):
    def handle(self):
        fixture = self.server.fixture
        argv = json.loads(self.rfile.readline())
        expected = ["--user", "show", "-p", "ActiveState", "--value", "hos-gpu.service"]
        try:
            if argv == expected:
                if fixture.physical:
                    physical_identity("/fixture/identity")
                answer = "active\n" if fixture.gpu or fixture.physical else "inactive\n"
            elif argv == ["--fixture-container"]:
                require(fixture.container_process is not None, "No private container witness")
                answer = json.dumps([fixture.container_id, fixture.container_process.pid])
            elif argv in (expected[:4] + ["-p", "InvocationID", "hos-gpu.service"],
                          expected[:4] + ["-p", "InvocationID", "-p", "MainPID", "-p", "ControlGroup", "hos-gpu.service"]):
                active = fixture.unit_process is not None and fixture.unit_process.poll() is None
                answer = f"ActiveState={'active' if active else 'inactive'}\nInvocationID={fixture.invocation}\n"
                if "MainPID" in argv:
                    answer += f"MainPID={fixture.unit_process.pid if active else 0}\nControlGroup=/fixture/hos-gpu.service\n"
            else:
                require(not fixture.physical, "private worker cannot manage the physical Gufo unit")
                require(argv in (["--user", "start", "hos-gpu.service"], ["--user", "stop", "hos-gpu.service"]),
                        f"Unexpected fixture systemd request: {argv}")
                fixture.transitions.append(argv[1])
                if argv[1] == "start":
                    require(fixture.gpu is None, "GPU fixture was started twice")
                    fixture.start_witnesses()
                    fixture.gpu = ThreadingHTTPServer(("127.0.0.1", 18080), GufoFixture)
                    fixture.gpu.fixture = fixture
                    fixture.gpu_thread = threading.Thread(target=fixture.gpu.serve_forever, kwargs={"poll_interval": .02})
                    fixture.gpu_thread.start()
                else:
                    fixture.stop_gpu()
                answer = ""
            reply = {"status": 0, "stdout": answer}
        except Exception as exc:
            fixture.errors.append(str(exc))
            reply = {"status": 1, "stdout": ""}
        self.wfile.write(json.dumps(reply).encode() + b"\n")


class HostFixture:
    def __init__(self, path, shared=False, physical=False, parent_recovery=False, cancel_recovery=False, public_acp=False):
        self.shared = shared
        self.physical = physical
        self.parent_recovery = parent_recovery
        self.cancel_recovery = cancel_recovery or public_acp
        self.public_acp = public_acp
        self.effort = "medium" if public_acp else "none"
        self.capture_authority = None
        self.native_scope = None
        self.provider_reply = None
        self.gpu = None
        self.props_model = MODEL_REL
        self.argv_model = MODEL_REL if shared else "./" + MODEL_REL.replace("/", "//")
        self.argv_sessions = "1" if shared else "01"
        self.unit_process = self.container_process = None
        self.invocation = self.container_id = ""
        self.requests, self.transitions, self.errors = [], [], []
        self.continuation_active, self.continue_reply = threading.Event(), threading.Event()
        self.recovery_active, self.recovery_release = threading.Event(), threading.Event()
        self.cancel_held, self.cancel_closed = threading.Event(), threading.Event()
        self.runtime = path / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.address = path / "systemd.sock"

    def held(self, name):
        path = self.runtime / "hos" / f"{name}.lock"
        if not path.is_file():
            return False
        with path.open("rb") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def stop_gpu(self):
        if self.gpu is not None:
            self.gpu.shutdown()
            self.gpu.server_close()
            self.gpu_thread.join(2)
            self.gpu = None
        for process in (self.unit_process, self.container_process):
            if process is not None:
                process.terminate()
                process.wait(timeout=2)
        self.unit_process = self.container_process = None

    def start_witnesses(self):
        self.invocation = uuid.uuid4().hex
        self.unit_process = subprocess.Popen([
            "/usr/bin/python3", "-c", "import time; time.sleep(120)", "--speculative", "mtp",
            "--context", "131072", "--sessions", self.argv_sessions, "--served-model-name", MODEL,
            "--model", "/models/" + self.argv_model,
        ])
        self.replace_container()

    def replace_container(self):
        if self.container_process is not None:
            self.container_process.terminate()
            self.container_process.wait(timeout=2)
        self.container_process = subprocess.Popen(["/usr/bin/sleep", "120"])
        self.container_id = uuid.uuid4().hex + uuid.uuid4().hex

    @contextlib.contextmanager
    def service(self):
        with socketserver.UnixStreamServer(str(self.address), GpuUnitFixture) as server:
            server.fixture = self
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            worker.start()
            try:
                yield
            finally:
                self.continue_reply.set()
                self.recovery_release.set()
                server.shutdown()
                worker.join(2)
                self.stop_gpu()
            require(not worker.is_alive(), "Private service shim did not exit")


def unit_reply(argv):
    with socket.socket(socket.AF_UNIX) as control:
        control.connect(os.environ["FIXTURE_SYSTEMD_SOCKET"])
        control.sendall(json.dumps(argv).encode() + b"\n")
        with control.makefile("rb") as incoming:
            return json.loads(incoming.readline())


def unit_shim(argv):
    reply = unit_reply(argv)
    print(reply["stdout"], end="")
    return reply["status"]


def standalone_globals():
    hos = runpy.run_path(STANDALONE_HOS)["main"].__globals__

    def container_witness(service_group, *, timeout):
        require(service_group == "/fixture/hos-gpu.service" and 0 < timeout <= 2, "Unexpected fixture container probe")
        reply = unit_reply(["--fixture-container"])
        require(reply["status"] == 0, "Private container witness is unavailable")
        identity, pid = json.loads(reply["stdout"])
        start = hos["proc_start"](pid)
        require(start is not None, "Private container witness disappeared")
        return identity, pid, start, f"/fixture/libpod-{identity}.scope"

    # Podman/cgroups are outside this namespace. Keep the candidate's systemd,
    # /proc argv, HTTP /props, identity comparison and lock paths intact.
    hos.update(__file__=HOS, overlap_gpu_container=container_witness)
    return hos


@contextlib.contextmanager
def private_gateway(host, physical=False, *, observe_request=None):
    gateway = runpy.run_path(GATEWAY)
    hos = gateway["load_hos"]()
    lane = gateway["Lane"](hos, "gpu")
    original_verify = lane.verify_pi_connection

    def container_witness(service_group, *, timeout):
        require(service_group == "/fixture/hos-gpu.service" and 0 < timeout <= 2, "Unexpected fixture container probe")
        pid = host.container_process.pid
        start = hos.proc_start(pid)
        require(start is not None, "Private Gufo container witness is not running")
        return host.container_id, pid, start, f"/fixture/libpod-{host.container_id}.scope"

    def verify_after_connect(registration, owner):
        if host.replace_before_post:
            host.replace_before_post = False
            host.replace_container()
        return original_verify(registration, owner)

    host.replace_before_post = False
    if physical:
        # The host owns the physical device under the exclusive experiment.
        # The private lane owns the registration and may never manage that unit.
        hos.pi_shared_gpu_profile = lambda: physical_identity("/fixture/profile")
        hos.pi_shared_gpu_identity = lambda: physical_identity("/fixture/identity")
        hos.stop = lambda backend: physical_identity("/fixture/identity")
        lane._start_model = lambda profile: physical_identity("/fixture/profile")
    else:
        hos.overlap_gpu_container = container_witness
        lane.verify_pi_connection = verify_after_connect
    attributes = {"lane": lane}
    if observe_request is not None:
        def proxy(handler, data, *args, **kwargs):
            observe_request(handler, data)
            return gateway["Handler"].proxy(handler, data, *args, **kwargs)

        attributes["proxy"] = proxy
    handler = type("PrivateSharedWorker", (gateway["Handler"],), attributes)
    with ThreadingHTTPServer(("127.0.0.1", 18090), handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            yield hos, lane
        finally:
            server.shutdown()
            thread.join(2)
            with lane.mutex:
                if lane.held:
                    lane._release()
            require(not thread.is_alive() and not lane.held and not host.held("gpu"),
                    "Private gateway did not release its owner lease")


def gateway_call(route, *, method="GET", headers=None):
    body = None if method == "GET" else json.dumps({"model": MODEL, "stream": True, "messages": [
        {"role": "user", "content": "An unauthorized fixture request must never reach Gufo."},
    ]})
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", 18090, timeout=10)) as connection:
        connection.request(method, route, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()


def registration_headers(hos, name, token):
    return dict(zip(hos.PI_SHARED_HEADERS, (name, token)))


def check_stale_owner(hos, host, checkout):
    owner = hos.pi_shared_owner()
    token = "9" * 32
    stat = checkout.stat()
    name = hos.shared_attach("gpu", SimpleNamespace(name="fixture-stale-owner"), MODEL, pi_pin={
        "owner": owner, "token": token, "worktree": str(checkout), "checkout": [stat.st_dev, stat.st_ino],
    })
    try:
        wrapper = host.unit_process.pid
        host.replace_before_post = True
        status, response = gateway_call(hos.PI_SHARED_CHAT, method="POST", headers=registration_headers(hos, name, token))
        require(status == 503 and b"owner changed before request forwarding" in response
                and not host.replace_before_post and host.unit_process.pid == wrapper
                and len(host.requests) == 2,
                "A changed Gufo container reached upstream under the unchanged wrapper")
    finally:
        hos.shared_unregister(name, token=token)


def scoped_trial(hos, host, repo, checkout, *, inflight_handback=False, inflight_worker_death=False,
                 same_owner_worker_death=False, report_commit_reply_loss=False, physical_handoff=False):
    from private_hos_spawn_transport import spawn_fault

    project, cloud, local = "native-pi-fixture", "codex:pi-fixture", "local-supervisor"
    role = "explorer" if physical_handoff else "documenter"
    host.effort = "medium"
    host.capture_authority = lambda: hos.shared_registry()[0]["pi"]["authority"]
    core = json.loads(run(HC, "server", "status", "--json").stdout)["core"]["id"]
    head = run("git", "-C", checkout, "rev-parse", "HEAD").stdout.strip()
    common = run("git", "-C", checkout, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    target = f"worktree:{core}:{hashlib.sha256(os.fsencode(checkout)).hexdigest()}"
    env = dict(os.environ, HOS_SUPERVISOR_POLICY="auto-failover", HOS_MCP_PROJECT_ROOT=str(repo),
               HOS_MCP_DELEGATION_WORKTREE=str(checkout), HOS_MCP_PI_PACKAGE="/package", HOS_SUPERVISOR_PROJECT=project)
    cloud_env = dict(env, HOS_SUPERVISOR_ID=cloud, HOS_SUPERVISOR_GEN="1")

    def controller(*args, check=True, data=None):
        result = run(sys.executable, "-B", SUPERVISOR, "--project", project, *args, check=check, env=env, data=data)
        return json.loads(result.stdout) if check else result

    def arguments(action, name, task, **options):
        return dict(action_id=action, name=name, role=role, task=task, expected_head=head,
                    harness="pi", **options)

    def authorize(args, authority, *, legacy=False):
        payload = {key: args[key] for key in ("expected_head", "name", "role", "task")}
        payload.update(cwd=str(checkout), git_common_dir=common)
        if not legacy:
            payload.update(mode="shared-gpu-q4-pi", pi={"package": "/package",
                           "writable_files": args.get("writable_files", []),
                           "resume_action_id": args.get("resume_action_id"), "session_id": args.get("session_id")})
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return controller("action-approve", args["action_id"], "--holder", authority["HOS_SUPERVISOR_ID"],
                          "--generation", authority["HOS_SUPERVISOR_GEN"], "--kind", "spawn", "--target", target,
                          "--payload-sha256", digest)

    def spawn(args, authority, *, expect_error=False, interrupt=False):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "hos_spawn", "arguments": args}}
        response = run(MCP, env=authority, data=json.dumps(request) + "\n", check=not interrupt)
        if interrupt:
            require(response.returncode == -signal.SIGKILL and not response.stdout,
                    "The private MCP adapter did not die after its native dispatch")
            return
        reply = json.loads(response.stdout)["result"]
        require(bool(reply.get("isError")) == expect_error, f"Unexpected managed spawn response: {reply}")
        return reply["content"][0]["text"] if expect_error else json.loads(reply["content"][0]["text"])

    def finished(action, *, succeeds=True):
        address = action["reference"].split(":")[1]

        def terminal():
            native = json.loads(run(HC, "get", address, "--json").stdout)
            return native if native["state"] == "finished" else None

        row = wait_for(terminal, "Scoped Pi native terminal did not finish")
        if succeeds is not None and (row["exit_code"] == 0) != succeeds:
            screen = run(HC, "read", address, check=False)
            raise RuntimeError(f"Unexpected managed Pi exit: {row['exit_code']} {screen.stdout[-1500:]}")
        return row

    def requests():
        return physical_rpc("/fixture/pi-handback")["requests"] if physical_handoff else host.requests

    controller("init", "--holder", cloud)
    legacy = arguments("legacy-open-code-approval", "old-worker", SEED)
    authorize(legacy, cloud_env, legacy=True)
    require("another owner generation, target or payload" in spawn(legacy, cloud_env, expect_error=True)
            and not requests(), "A legacy approval authorized Pi without a candidate review")
    seed = arguments("pi-seed", SCOPED_SEED_NAME, SEED)
    approved = authorize(seed, cloud_env)
    endpoint = Path.home() / "pi-dispatch.sock"
    record = Path.home() / ".pi-dispatch-before-reply.json"
    fault_env = dict(cloud_env, HC_SOCKET=str(endpoint))
    with spawn_fault(endpoint, cloud_env["HC_SOCKET"], record, seed["action_id"]):
        spawn(seed, fault_env, interrupt=True)
        checkpoint = json.loads(record.read_text())
        address = checkpoint["receipt"]["address"]
        reference = f"{core}:{address}"
        held = controller("action-status", seed["action_id"])
        native = json.loads(run(HC, "get", address, "--json").stdout)
        expected_labels = {"hos-project": project, "hos-action": seed["action_id"], "hos-worktree": target.split(":")[2]}
        require(held["state"] == "reserved" and held["reference"] is None
                and held["payload_sha256"] == approved["payload_sha256"]
                and native["address"] == address and native["name"] == seed["name"] and native["cwd"] == str(checkout)
                and native["state"] == "live" and native["labels"] == expected_labels
                and checkpoint["forwarded"] and native["argv"] == checkpoint["params"]["argv"]
                and json.loads(run(HC, "server", "status", "--json").stdout)["core"]["id"] == core,
                "The pending approval did not match exactly one live native Pi dispatch")
        wait_for(lambda: host.held(host.lease_names[-1]), "The live Pi worker did not acquire its private worktree lock")
        require(spawn(seed, fault_env) == held
                and controller("transfer", "--to", "codex:successor", check=False).returncode == 4
                and not requests() and not hos.shared_registry() and not controller("inbox")
                and controller("pi-custody", seed["action_id"], check=False).returncode == 2,
                "An uncommitted Pi dispatch ran inference, published evidence, or allowed transfer")
        pin = ("--holder", cloud, "--generation", "1")
        resolution = ("action-resolve", seed["action_id"], *pin, "--outcome", "applied", "--reference", reference)
        first = controller(*resolution)
        require(first["state"] == "applied" and controller(*resolution) == first,
                "Exact Pi dispatch reconciliation did not commit exactly once")
        recovered = finished(first)
    terminals = json.loads(run(HC, "ls", "--all", "--label", f"hos-action={seed['action_id']}", "--json").stdout)
    require(spawn(seed, cloud_env) == first and recovered["pid"] == native["pid"]
            and [row["address"] for row in terminals["terminals"]] == [address],
            "Reconciliation, restart or retry duplicated the native Pi worker")
    dispatch_events = [row["event"] for row in controller("journal") if row["event"].startswith("action_")
                       and json.loads(row["detail"]).get("id") == seed["action_id"]]
    require(dispatch_events == ["action_approved", "action_reserved", "action_applied"],
            "The original Pi dispatch journal contains duplicate effects")
    first_report, = controller("inbox")
    receipt = controller("pi-custody", seed["action_id"])
    fault = Path.home() / ".lost-pi-report-reply.json"
    replies = [json.loads(line) for line in fault.read_text().splitlines()]
    require(replies == [{"id": first_report["id"], "duplicate": False}, {"id": first_report["id"], "duplicate": True}],
            "The committed report reply was not lost and retried idempotently")
    sid = receipt["session"]
    session_dir = hos.ASSIGNMENTS / ".pi" / receipt["job"] / "sessions"
    transcript, = session_dir.iterdir()
    original = transcript.read_bytes()
    require(first_report["generation"] == 1 and sid in first_report["body"]
            and receipt["reference"] == first["reference"], "First durable report did not bind the exact native session")

    if same_owner_worker_death:
        from private_hos_pi_inflight_handback import same_owner_trial

        return same_owner_trial(hos=hos, host=host, checkout=checkout, controller=controller, authorize=authorize,
                                arguments=arguments, finished=finished, owner_env=cloud_env, seed=seed,
                                report=first_report, custody=receipt, transcript=transcript, original=original)

    exhaustion = controller("signal", "--source", "codex", "--kind", "quota_exhausted")
    lane = json.dumps({"npu": {"state": "ready", "profile": "light", "qualified": True}})
    attempt = controller("activation-reserve", "--source", "codex", "--cloud-holder", cloud, "--generation", "1",
                         "--local-holder", local, "--lanes", lane, "--signal-id", str(exhaustion["id"]))["attempt"]
    parent = json.loads(run(HC, "run", "--json", "--bg", "--name", attempt["launch_name"], "--cwd", repo,
                           "--no-parent", "--label", "hos-activation=" + attempt["id"], "--", "/usr/bin/sleep", "90").stdout)
    proof = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
    proof.update(outcome="ready", terminal=parent["address"])
    active = controller("activation-finalize", "--receipt", json.dumps(proof))
    require(active["state"] == "active" and active["backend"] == "npu" and active["generation"] == 2,
            "The isolated NPU supervisor activation did not advance ownership")
    local_env = dict(env, HOS_SUPERVISOR_ID=local, HOS_SUPERVISOR_GEN="2", HOS_MCP_LOCAL_SUPERVISOR="1",
                     HOS_SUPERVISOR_ACTIVATION_ID=attempt["id"], HC_TERMINAL_ID=parent["address"])

    follow = arguments("pi-continuation", "scope-pi-cont", UPDATE, resume_action_id=seed["action_id"], session_id=sid)
    if inflight_handback:
        from private_hos_pi_inflight_handback import trial

        return trial(hos=hos, host=host, repo=repo, checkout=checkout, controller=controller, authorize=authorize,
                     arguments=arguments, finished=finished, cloud_env=cloud_env, local_env=local_env,
                     attempt=attempt, parent=parent, seed=seed, follow=follow, report=first_report,
                     custody=receipt, transcript=transcript, original=original, worker_death=inflight_worker_death,
                     report_commit_reply_loss=report_commit_reply_loss, physical_handoff=physical_handoff)
    authorize(follow, local_env)
    require("FENCED" in spawn(follow, cloud_env, expect_error=True), "Old cloud generation retained Pi dispatch authority")
    require(controller("report", "--worker", seed["name"], "--text", "unexpected", "--id", "stale-report",
                       "--spawn", seed["action_id"], "--reference", first["reference"], "--holder", cloud,
                       "--generation", "1", check=False).returncode != 0, "A stale generation published a report")
    host.continue_reply.set()
    resumed = spawn(follow, local_env)
    row = finished(resumed)
    require(row["parent"] == parent["address"] and spawn(follow, local_env) == resumed,
            "The NPU supervisor's approved dispatch did not retain the exact native parent and replay receipt")
    reports = controller("inbox")
    second = controller("pi-custody", follow["action_id"])
    require(len(reports) == 2 and reports[-1]["generation"] == 2 and ANSWER in reports[-1]["body"]
            and second["session"] == sid and second["job"] == receipt["job"] and list(session_dir.iterdir()) == [transcript]
            and transcript.read_bytes().startswith(original) and transcript.stat().st_size > len(original),
            "Scoped continuation changed the private native session or lost the durable report")

    stale = arguments("pi-superseded", "scope-pi-stale", UPDATE, resume_action_id=seed["action_id"], session_id=sid)
    authorize(stale, local_env)
    finished(spawn(stale, local_env), succeeds=False)
    token = "7" * 32
    info = checkout.stat()
    registration = hos.shared_attach("gpu", SimpleNamespace(name="fixture-stale-generation"), MODEL, pi_pin={
        "owner": hos.pi_shared_owner(), "token": token, "worktree": str(checkout),
        "checkout": [info.st_dev, info.st_ino], "authority": host.scoped_authority,
    })
    try:
        status, response = gateway_call(hos.PI_SHARED_CHAT, method="POST",
                                        headers=registration_headers(hos, registration, token))
        require(status == 503 and b"registration is absent or stale" in response,
                "The old generation's formerly live authority reached Gufo after activation")
    finally:
        hos.shared_unregister(registration, token=token)
    require(controller("inbox") == reports and host.requests == [("seed", sid), ("continuation", sid)]
            and not hos.shared_registry() and not run("git", "status", "--porcelain", cwd=checkout).stdout,
            "A superseded action reached Gufo, left a lease or published a report")
    return {"scoped_pi": True, "cloud_to_npu_supervisor": True, "legacy_and_stale_approval_refused": True,
            "durable_reports": 2, "same_native_session": True, "provider_requests": 2,
            "stale_gateway_generation_fenced": True, "lost_committed_reply_recovered": True,
            "adapter_died_after_dispatch": True, "requests_before_dispatch_reconciled": 0}


def lose_parent(host, hos, lane, parent, checkout, assignment):
    def visible():
        if host.physical:
            return physical_rpc("/fixture/recovery-progress")["seed_visible"]
        return host.recovery_active.is_set()

    def native(address):
        return json.loads(run(HC, "get", address, "--json").stdout)

    wait_for(visible, "the first Pi seed did not emit output", timeout=22 if host.physical else 8)
    record = assignment()
    child = native(record["pi_terminal"])
    require(child["state"] == "live" and child["parent"] == parent and child["cwd"] == str(checkout)
            and child["pid"] == record["pi_native_pid"] and hos.proc_start(child["pid"]) == record["pi_native_start"],
            "the exact Pi worker was not live under the disposable parent")
    registration, = hos.shared_registry()
    require(registration["name"] == NAME and registration["pid"] == child["pid"] and lane.status()["active"] == 1,
            "the disposable Pi child did not own the active private shared registration")
    run(HC, "kill", parent, "--json")
    wait_for(lambda: native(parent)["state"] == "finished", "the disposable native parent did not exit", timeout=4)
    boundary = time.monotonic_ns()
    after = native(record["pi_terminal"])
    require(after["state"] == "live" and after["address"] == child["address"] and after["pid"] == child["pid"]
            and hos.proc_start(after["pid"]) == record["pi_native_start"] and hos.shared_registry() == [registration]
            and lane.status()["active"] == 1, "the exact Pi child or registration did not survive parent loss")
    evidence = {"parent_loss": True, "exact_live_child_survived": True}
    if host.physical:
        require(physical_rpc("/fixture/recovery-progress")["physical_slot_active"],
                "the physical Gufo slot was not active after native parent loss")
        evidence.update(parent_lost_monotonic_ns=boundary, physical_slot_active_after_parent_loss=True)
    else:
        host.recovery_release.set()
    return evidence


def recovery_result(hos, lane, checkout, first, sessions, transcript, seed_bytes, finished, physical):
    require(run(HOS, "logs", NAME).stdout.splitlines().count(RECOVERY_STARTED) == 1,
            "the original Pi seed did not finish and persist the expected marker")
    run(HOS, "steer", NAME, RECOVERY_UPDATE)
    resumed = wait_for(finished, "the Pi recovery continuation did not finish", timeout=35 if physical else 12)
    native = json.loads(run(HC, "get", resumed["pi_terminal"], "--json").stdout)
    require(all(resumed[key] == first[key] for key in ("name", "created", "worktree", "pi_job_id", "pi_core", "session", "log"))
            and resumed["pi_terminal"] != first["pi_terminal"] and resumed["pi_turn"] != first["pi_turn"]
            and resumed["steers"] == 1 and native["cwd"] == str(checkout) and not native.get("parent")
            and run(HOS, "logs", NAME).stdout.splitlines().count(RECOVERY_KEY) == 1,
            "explicit Pi steer did not reuse the original owned session in a new scoped terminal")
    final = transcript.read_bytes()
    require(list(sessions.iterdir()) == [transcript] and final.startswith(seed_bytes) and len(final) > len(seed_bytes)
            and not run("git", "status", "--porcelain", cwd=checkout).stdout
            and hos.shared_registry() == [] and lane.status()["active"] == 0 and hos.pi_shared_owner().get("unit"),
            "Pi recovery replaced its native transcript or left a changed checkout or active registration")
    return {"same_native_session_after_parent_loss": True, "same_assignment_and_checkout": True,
            "new_exact_terminal_on_steer": True, "prior_transcript_preserved": True,
            "exact_recovered_answer": True, "explicit_steers": 1}


def cancel_recovery_result(host, checkout, first, transcript, seed_bytes, assignment, finished):
    def native(address):
        return json.loads(run(HC, "get", address, "--json").stdout)

    proc_start = runpy.run_path(STANDALONE_HOS)["proc_start"]
    require(first["harness"] == "pi" and first["pi_options"]["package_prefix"] == "/package" and not first.get("share"),
            "the original standalone assignment did not use the installed Pi default")
    sibling = json.loads(run(HC, "run", "--json", "--bg", "--name", "unrelated-private-sibling", "--no-parent",
                              "--cwd", str(checkout), "--", "/usr/bin/sleep", "60").stdout)["address"]
    sibling_pid = native(sibling)["pid"]
    sibling_start = proc_start(sibling_pid)
    require(sibling_start and native(sibling)["state"] == "live", "private sibling identity was unavailable")

    run(HOS, "steer", NAME, CANCEL_HOLD)
    require(host.cancel_held.wait(8), "the held native Pi request did not reach the CPU provider")
    active = assignment()
    terminal = native(active["pi_terminal"])
    require(active["state"] == "running" and active["session"] == first["session"] and active["steers"] == 1
            and terminal["address"] == active["pi_terminal"] != first["pi_terminal"] and terminal["state"] == "live"
            and terminal["pid"] == active["pi_native_pid"] and proc_start(terminal["pid"]) == active["pi_native_start"]
            and terminal["labels"]["hos-pi-turn"] == active["pi_turn"] and all(host.held(lease) for lease in host.lease_names)
            and host.gpu is not None and not host.cancel_closed.is_set(), "the exact interrupted Pi turn did not own its leases")

    run(HOS, "cancel", NAME)
    stopped = assignment()
    require(host.cancel_closed.wait(4) and stopped["state"] == "cancelled" and stopped["pi_turn"] == active["pi_turn"]
            and stopped["session"] == first["session"] and native(active["pi_terminal"])["state"] == "finished"
            and proc_start(terminal["pid"]) != active["pi_native_start"]
            and native(sibling)["state"] == "live" and native(sibling)["pid"] == sibling_pid
            and proc_start(sibling_pid) == sibling_start and host.gpu is None
            and not any(host.held(lease) for lease in host.lease_names), "cancel did not retire only its exact Pi turn and leases")
    stopped_prefix = transcript.read_bytes()
    require(stopped_prefix.startswith(seed_bytes), "cancellation replaced the original Pi transcript prefix")

    run(HOS, "steer", NAME, UPDATE)
    resumed = wait_for(finished, "the explicitly resumed Pi assignment did not finish")
    require(all(resumed[key] == first[key] for key in ("name", "created", "worktree", "pi_job_id", "pi_core",
                                                     "pi_options", "session", "log"))
            and resumed["steers"] == 2 and resumed["pi_terminal"] not in (first["pi_terminal"], active["pi_terminal"])
            and resumed["pi_turn"] not in (first["pi_turn"], active["pi_turn"])
            and run(HOS, "logs", NAME).stdout.splitlines().count(ANSWER) == 1
            and native(sibling)["state"] == "live" and proc_start(sibling_pid) == sibling_start,
            "explicit resume did not preserve the canceled assignment, exact answer and unrelated terminal")
    final = transcript.read_bytes()
    require(list(transcript.parent.iterdir()) == [transcript] and final.startswith(stopped_prefix)
            and len(final) > len(stopped_prefix) and not run("git", "status", "--porcelain", cwd=checkout).stdout
            and host.requests == [(phase, first["session"]) for phase in ("seed", "held", "recovery")]
            and host.transitions.count("start") == 3 and not host.errors and host.gpu is None
            and not any(host.held(lease) for lease in host.lease_names), "unexpected provider requests, transcript or cleanup")
    return {"verified": True, "operator_default_selected": True, "pi": "1.10.0", "provider": "scripted CPU",
            "provider_requests": len(host.requests), "exact_in_flight_cancel": True, "provider_closed_before_terminal_frame": True,
            "unrelated_private_terminal_survived": True, "leased_service_released_after_cancel": True,
            "same_native_session_after_cancel": True, "new_exact_terminal_on_resume": True,
            "prior_transcript_preserved": True, "exact_recovered_answer": True, "exact_leases_released": True}


def public_acp_child():
    acp = runpy.run_path(ACP)

    def candidate(path):
        require(path == HOS, "ACP loaded an unexpected HOS command")
        return standalone_globals()

    # Keep the real ACP and HOS lifecycle, with only the same private service
    # witness as the standalone fixture's command shim.
    acp["Agent"].__init__.__globals__["runpy"] = SimpleNamespace(run_path=candidate)
    return acp["main"]()


def public_acp_trial(host, checkout, home):
    proc_start = runpy.run_path(STANDALONE_HOS)["proc_start"]
    assignments = home / ".local/state/hos/assignments"
    responses = queue.Queue()

    def native(address):
        return json.loads(run(HC, "get", address, "--json").stdout)

    def assignment():
        record, = assignments.glob("*.json")
        return json.loads(record.read_text())

    def read_replies(stream):
        try:
            for line in stream:
                responses.put(json.loads(line))
        except ValueError as exc:
            responses.put(exc)
        finally:
            responses.put(None)

    def send(mid, method, params):
        process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}) + "\n")
        process.stdin.flush()

    def receive(*ids):
        results, updates = {}, []
        deadline = time.monotonic() + 15
        while results.keys() != set(ids):
            try:
                reply = responses.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty as exc:
                raise RuntimeError(f"Timed out waiting for ACP response {ids}: {host.errors}") from exc
            require(isinstance(reply, dict) and reply.get("jsonrpc") == "2.0", f"Invalid ACP frame: {reply}")
            if reply.get("method") == "session/update":
                updates.append(reply["params"])
            else:
                mid = reply.get("id")
                require(mid in ids and mid not in results and "result" in reply,
                        f"Unexpected ACP response: {reply}; provider errors: {host.errors}")
                results[mid] = reply["result"]
        return results, updates

    def prompt(mid, text):
        send(mid, "session/prompt", scope | {"prompt": [{"type": "text", "text": text}]})

    def expect_text(mid, text):
        expected = scope | {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}
        require(receive(mid) == ({mid: {"stopReason": "end_turn"}}, [expected]), "ACP returned unexpected turn text")

    process = subprocess.Popen(["/usr/bin/python3", "-B", SELF, "--public-acp-child"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True, bufsize=1)
    reader = threading.Thread(target=read_replies, args=(process.stdout,), daemon=True)
    reader.start()
    try:
        send(1, "initialize", {"protocolVersion": 1})
        init, updates = receive(1)
        require(not updates and init[1]["agentInfo"]["name"] == "hos-acp-pi"
                and init[1]["agentCapabilities"]["loadSession"] is False, "ACP did not select Pi-only capabilities")
        send(2, "session/new", {"cwd": str(checkout), "_meta": {"role": "explorer"}, "mcpServers": []})
        created, updates = receive(2)
        scope = created[2]
        require(not updates and re.fullmatch(r"acp-pi-[0-9a-f]{32}", scope["sessionId"]), "Invalid native ACP session")
        prompt(3, SEED)
        expect_text(3, "Saved.")
        first = assignment()
        require(first["state"] == "done" and first["harness"] == "pi" and first["backend"] == "gpu"
                and first["role"] == "explorer" and first["worktree"] == str(checkout) and not first.get("share")
                and first["pi_options"]["writable_files"] == [] and first["pi_options"]["package_prefix"] == "/package",
                "ACP did not use one ordinary standalone read-only GPU assignment")
        transcript, = (assignments / ".pi" / first["pi_job_id"] / "sessions").iterdir()
        seed = transcript.read_bytes()
        pinned = ("name", "worktree", "pi_job_id", "pi_core", "session", "pi_options", "backend")
        require(json.loads(seed.splitlines()[0])["id"] == first["session"], "ACP seed transcript has a different native UUID")

        prompt(4, UPDATE)
        expect_text(4, ANSWER)
        resumed = assignment()
        continued = transcript.read_bytes()
        require(all(resumed[key] == first[key] for key in pinned) and resumed["state"] == "done"
                and resumed["pi_terminal"] != first["pi_terminal"] and resumed["pi_turn"] != first["pi_turn"]
                and resumed["steers"] == 1 and len(continued) > len(seed) and continued.startswith(seed),
                "ACP continuation replaced its assignment or native transcript")

        sibling = json.loads(run(HC, "run", "--json", "--bg", "--name", "unrelated-acp-sibling", "--no-parent",
                                 "--cwd", str(checkout), "--", "/usr/bin/sleep", "60").stdout)["address"]
        sibling_pid = native(sibling)["pid"]
        sibling_start = proc_start(sibling_pid)
        require(sibling_start and native(sibling)["state"] == "live", "ACP sibling identity was unavailable")
        prompt(5, CANCEL_HOLD)
        require(host.cancel_held.wait(8), f"ACP Pi turn did not reach the held provider request: {host.errors}")
        active = assignment()
        terminal = native(active["pi_terminal"])
        require(all(active[key] == first[key] for key in pinned) and active["state"] == "running"
                and active["pi_terminal"] != resumed["pi_terminal"] and active["pi_turn"] != resumed["pi_turn"]
                and terminal["address"] == active["pi_terminal"] and terminal["state"] == "live"
                and terminal["pid"] == active["pi_native_pid"] and proc_start(terminal["pid"]) == active["pi_native_start"]
                and terminal["labels"]["hos-pi-turn"] == active["pi_turn"] and all(host.held(lease) for lease in host.lease_names),
                "ACP cancellation did not target the exact live leased Pi turn")
        send(6, "session/cancel", scope)
        require(receive(5, 6) == ({5: {"stopReason": "cancelled"}, 6: None}, []),
                "ACP cancellation returned the partial draft or an unexpected result")
        stopped = assignment()
        require(host.cancel_closed.wait(4) and stopped["state"] == "cancelled" and stopped["pi_turn"] == active["pi_turn"]
                and stopped["session"] == first["session"] and native(active["pi_terminal"])["state"] == "finished"
                and proc_start(terminal["pid"]) != active["pi_native_start"] and native(sibling)["state"] == "live"
                and native(sibling)["pid"] == sibling_pid and proc_start(sibling_pid) == sibling_start,
                "ACP cancellation did not stop only its own native turn")
        require(list(transcript.parent.iterdir()) == [transcript] and transcript.read_bytes().startswith(continued)
                and host.requests == [(phase, first["session"]) for phase in ("seed", "recovery", "held")]
                and host.transitions.count("start") == 3 and not host.errors and host.gpu is None
                and not any(host.held(lease) for lease in (*host.lease_names, "npu", "agent-npu"))
                and not run("git", "status", "--porcelain", cwd=checkout).stdout, "ACP provider or cleanup evidence differs")
        process.stdin.close()
        require(process.wait(timeout=5) == 0, "ACP stdio adapter did not exit cleanly")
        reader.join(timeout=2)
        require(not reader.is_alive() and responses.get_nowait() is None, "ACP emitted unexpected trailing output")
        return {"verified": True, "pi": "1.10.0", "provider": "scripted CPU", "route": "standalone GPU",
                "provider_requests": len(host.requests), "exact_agent_text": True, "same_native_session": True,
                "exact_in_flight_cancel": True, "unrelated_private_terminal_survived": True, "exact_leases_released": True}
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        process.stdin.close()
        reader.join(timeout=2)
        process.stdout.close()


def check_pi_handover(repo, record, transcript, scratch):
    task, project = "native-pi-capture", "private-pi-handover"
    plan = f"- [~] Verify Pi capture {{#{task}}}\n  by: {NAME}\n".encode()
    (repo / "PLAN.md").write_bytes(plan)
    artifacts = scratch / "handover-evidence"
    artifacts.mkdir(mode=0o700)
    state = Path.home() / ".local/state/hos"
    capture = ("/candidate/lib/hos-handover-capture", "--project", project, "--task", task,
               "--repo", str(repo), "--hos-state", str(state), "--artifact-root", str(artifacts))
    native = transcript.read_bytes()
    digest = hashlib.sha256(native).hexdigest()
    revision = run("git", "rev-parse", "HEAD", cwd=record["worktree"]).stdout.strip()
    require(record["pi_transcript"]["evidence"][3] == digest and record["pi_transcript"]["revision"] == revision,
            "completed Pi assignment lacks the exact native revision and transcript")
    projection = json.loads(run(*capture).stdout)
    reference = projection["evidence"]
    raw = (artifacts / reference["path"]).read_bytes()
    require(projection["assistant_events"] == 2 and projection["assignment"]["source"] == "pi"
            and reference["session"] == record["session"]
            and json.loads(raw.splitlines()[0])["source_sha256"] == digest
            and ANSWER.encode() not in raw and transcript.read_bytes() == native,
            "Pi projection scope or content differs from the native assignment")
    env = dict(os.environ, HOS_SUPERVISOR_STATE_DIR=str(scratch / "handover-store"),
               HOS_SUPERVISOR_POLICY="auto-failover", HOS_SUPERVISOR_AUTO_FAILOVER="1")
    checkpoint = {
        "repository": "fixture/hos", "revision": revision,
        "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan).hexdigest()},
        "tasks": [{"id": task, "title": "Verify Pi capture", "state": "active", "acceptance": ["Verify exact metadata."]}],
        "assignments": [projection["assignment"]], "pending_decisions": [], "evidence": [reference],
    }
    ctl = (SUPERVISOR, "--project", project)
    run(*ctl, "init", "--holder", "codex", env=env)
    run(*ctl, "handover-save", "--holder", "codex", "--generation", "1", "--expect-sequence", "0",
        data=json.dumps(checkpoint), env=env)
    context = json.loads(run(*ctl, "handover-context", "--artifact-root", str(artifacts), env=env).stdout)
    require(context["verification"]["evidence"][reference["id"]]["status"] == "verified",
            "the real controller could not verify the Pi transcript projection")
    replacement = transcript.with_suffix(".replacement")
    replacement.touch(mode=0o600)
    replacement.write_bytes(native)
    replacement.replace(transcript)
    require(run(*capture, check=False).returncode == 2 and list(artifacts.iterdir()) == [artifacts / reference["path"]],
            "Pi capture accepted a replacement inode with identical bytes")


def probe(outside_netns, shared, operator_default, scoped, physical=False, parent_recovery=False, cancel_recovery=False,
          handover_capture=False, native_scoped=False, inflight_handback=False, inflight_worker_death=False,
          same_owner_worker_death=False, report_commit_reply_loss=False, installed_pin=None, physical_handoff=False,
          public_acp=False, linux_scope_pidns=None):
    require(os.readlink("/proc/self/ns/net") != outside_netns and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path(path).exists() for path in ("/home", "/dev/dri", "/dev/kfd", "/dev/accel"))
            and (os.readlink("/proc/self/ns/pid") == linux_scope_pidns if linux_scope_pidns is not None
                 else not Path("/run/user").exists()),
            "Private CPU-only namespace was not established")
    if installed_pin is not None:
        verify_mounted_installed_assets(installed_pin)
    with tempfile.TemporaryDirectory(prefix="pi-launcher-") as temporary:
        scratch = Path(temporary)
        host = HostFixture(scratch, shared=shared, physical=physical, parent_recovery=parent_recovery,
                           cancel_recovery=cancel_recovery, public_acp=public_acp)
        home, bin_dir, repo, checkout = (scratch / part for part in ("home", "bin", "repo", "checkout"))
        for path in (home, bin_dir, repo):
            path.mkdir(mode=0o700)
        env = scratch / "host.env"
        gpu_settings = (f"HOS_MEM_FLOOR_GIB=0\nGUFO_MODEL_REL={host.argv_model}\n"
                        f"HOS_GPU_SESSIONS={host.argv_sessions}\n")
        if operator_default:
            gpu_settings += "HOS_GPU_WORKER_HARNESS=pi\nHOS_PI_PACKAGE=/package\n"
        elif public_acp:
            gpu_settings += "HOS_WORKER_HARNESS_POLICY=pi-only\nHOS_PI_PACKAGE=/package\n"
        env.write_text(gpu_settings)
        os.environ.update(HOME=str(home), PATH=f"{bin_dir}:/usr/bin:/bin", XDG_RUNTIME_DIR=str(host.runtime),
                          XDG_CONFIG_HOME=str(home / ".config"), XDG_STATE_HOME=str(home / ".local/state"),
                          XDG_DATA_HOME=str(home / ".local/share"), HOS_HOST_ENV=str(env), HOS_HC=HC,
                          HC_SOCKET=str(scratch / "herdr.sock"), FIXTURE_SYSTEMD_SOCKET=str(host.address))
        if linux_scope_pidns is not None:
            os.environ["HOS_SUPERVISOR_STATE_DIR"] = str(scratch / "supervisor")
        for name, mode in (("systemctl", "--unit-shim"), ("podman", "--podman-shim")):
            shim = bin_dir / name
            shim.write_text(f'#!/bin/sh\nexec /usr/bin/python3 -B {SELF} {mode} "$@"\n')
            shim.chmod(0o700)
        run("git", "init", "-q", cwd=repo)
        run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "seed", cwd=repo)
        run("git", "worktree", "add", "--detach", str(checkout), cwd=repo)
        digest = hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]
        worktree_lease = "wt-" + digest
        host.lease_names = ("gpu", worktree_lease) if shared else ("gpu", "agent-gpu", worktree_lease)
        task = scratch / "task.txt"
        task.write_text(RECOVERY_TASK if parent_recovery else PHYSICAL_TASK if physical else SEED)
        record = home / ".local/state/hos/assignments" / f"{NAME}.json"

        def assignment():
            return json.loads(record.read_text())

        def finished():
            current = assignment()
            if current["state"] in {"failed", "busy"}:
                log = Path(current["log"])
                raise RuntimeError(f"Pi assignment did not succeed: {current.get('error')} {log.read_text()[-1200:] if log.exists() else ''}")
            if current["state"] == "done" and json.loads(run(HC, "get", current["pi_terminal"], "--json").stdout)["state"] == "finished":
                return current

        gateway_context = private_gateway(host, physical=physical) if shared else contextlib.nullcontext()
        backend_context = physical_backend(host) if physical else contextlib.nullcontext()
        with host.service(), backend_context, gateway_context as gateway:
            if shared:
                hos, lane = gateway
                status, _ = gateway_call(hos.PI_SHARED_CHAT, method="POST",
                                         headers=registration_headers(hos, NAME, "8" * 32))
                require(status == 503 and not host.transitions and not host.requests,
                        "Unowned shared request started a GPU service")
                require(gateway_call("/ready")[0] == 200 and host.held("gpu"),
                        "Ordinary gateway readiness did not establish the owned lane")
                status, _ = gateway_call(hos.PI_SHARED_CHAT, method="POST")
                require(status == 400 and not host.requests, "Missing authority was sent to the warm GPU provider")
                if physical:
                    status, reply = gateway_call(hos.PI_SHARED_CHAT, method="POST",
                                                 headers=registration_headers(hos, NAME, "8" * 32))
                    require(status == 503 and b"registration is absent or stale" in reply,
                            "An unknown registration was admitted by the warm physical route")
            run(HC, "server", "start", "--json")
            if linux_scope_pidns is not None:
                from private_hos_pi_linux_scope import trial

                try:
                    return trial(hos, host, repo, checkout)
                finally:
                    run(HC, "server", "stop", "--json")
            if public_acp:
                try:
                    return public_acp_trial(host, checkout, home)
                finally:
                    run(HC, "server", "stop", "--json")
            if native_scoped:
                from private_hos_pi_native_supervisor import trial

                try:
                    result = trial(hos, host, repo, checkout)
                finally:
                    run(HC, "server", "stop", "--json")
                parent_lease = "wt-" + hashlib.sha1(os.fsencode(scratch / "parent")).hexdigest()[:16]
                wait_for(lambda: not (host.held("agent-npu") or host.held(parent_lease)),
                         "private native supervisor leases survived teardown", timeout=5)
                return {**result, "supervisor_leases_released": True}
            if scoped:
                try:
                    original_owner = lane.pi_owner() if installed_pin is not None else None
                    result = scoped_trial(hos, host, repo, checkout, inflight_handback=inflight_handback,
                                          inflight_worker_death=inflight_worker_death,
                                          same_owner_worker_death=same_owner_worker_death,
                                          report_commit_reply_loss=report_commit_reply_loss,
                                          physical_handoff=physical_handoff)
                    if installed_pin is not None:
                        require(lane.pi_owner() == original_owner and lane.status()["active"] == 0
                                and not hos.shared_registry()
                                and not any(host.held(lease) for lease in (worktree_lease, "agent-gpu", "agent-npu", "npu")),
                                "installed handback did not drain on the original gateway lease")
                        result.update(installed_assets_sha256=verify_mounted_installed_assets(installed_pin),
                                      unchanged_private_gateway_owner=True, private_gateway_drained=True)
                    return result
                finally:
                    run(HC, "server", "stop", "--json")
            try:
                runtime = (("explorer", "--effort", "off") if operator_default
                           else ("light-editor", "--harness", "pi", "--pi-package", "/package"))
                parent = None
                if parent_recovery:
                    parent = json.loads(run(HC, "run", "--json", "--bg", "--name", "disposable-pi-parent", "--no-parent",
                                            "--cwd", str(checkout), "--", "/usr/bin/sleep", "90").stdout)["address"]
                brief = ("--task-text", task.read_text()) if operator_default else ("--task", str(task))
                run(HOS, "assign", *runtime, "--name", NAME,
                    "--worktree", str(checkout), *brief, "--timeout", "30" if physical else "25",
                    *(("--share",) if shared else ()), env=dict(os.environ, HC_TERMINAL_ID=parent) if parent else None)
                recovery = lose_parent(host, hos, lane, parent, checkout, assignment) if parent else {}
                first = wait_for(finished, "First native HOS Pi assignment did not finish", timeout=35 if physical else 12)
                require(first["harness"] == "pi" and first["session"] and host.held("gpu") == shared
                        and not host.held(worktree_lease) and not host.held("agent-gpu"),
                        "First assignment failed to persist session identity or release its leases")
                sessions = record.parent / ".pi" / first["pi_job_id"] / "sessions"
                transcript, = sessions.iterdir()
                seed_bytes = transcript.read_bytes()
                require(json.loads(seed_bytes.splitlines()[0])["id"] == first["session"],
                        "First HOS receipt did not match the Pi native transcript header")
                if cancel_recovery:
                    return cancel_recovery_result(host, checkout, first, transcript, seed_bytes, assignment, finished)
                if parent:
                    recovery.update(recovery_result(hos, lane, checkout, first, sessions, transcript, seed_bytes, finished, physical))
                    require(not host.held(worktree_lease) and not host.held("agent-gpu") and not host.errors
                            and (physical or host.requests == [("seed", first["session"]), ("continuation", first["session"])])
                            and (not physical or not host.transitions), "unexpected provider requests or private recovery leases")
                    return {"verified": True, "pi": "1.10.0", "session": first["session"], "shared_gateway": True,
                            "registration_released": True, **recovery}
                if physical:
                    require(run(HOS, "logs", NAME).stdout.splitlines().count(ANSWER) == 1
                            and hos.shared_registry() == [] and not run("git", "status", "--porcelain", cwd=checkout).stdout
                            and lane.status()["active"] == 0 and hos.pi_shared_owner().get("unit")
                            and not host.errors and not host.transitions,
                            "physical shared turn failed its answer, registration, checkout or owner check")
                    session = first["session"]
                    return {"verified": True, "pi": "1.10.0", "session": session, "shared_gateway": True,
                            "native_assignment_and_answer": True, "unknown_and_missing_registrations_refused": True,
                            "shared_worker_did_not_take_agent_lease": True, "registration_released": True,
                            "operator_default_selected": operator_default}
                if operator_default:
                    require(first["pi_options"]["package_prefix"] == "/package",
                            "Omitted harness did not persist the operator-pinned Pi package")
                    env.write_text(gpu_settings + "HOS_GPU_WORKER_HARNESS=opencode\n")
                run(HOS, "steer", NAME, UPDATE)
                require(host.continuation_active.wait(8), "The exact native Pi continuation never reached the private provider")
                active = assignment()
                stale = run(HOS, "_lease-hold", "--name", NAME, "--pi-turn", first["pi_turn"], check=False)
                require(stale.returncode != 0 and "no longer owns" in stale.stderr and assignment() == active,
                        "The previous native turn was able to mutate the active continuation")
                if shared:
                    (registration,) = hos.shared_registry()
                    token = registration["pi"]["token"]
                    status, response = gateway_call(hos.PI_SHARED_CHAT, method="POST",
                                                    headers=registration_headers(hos, NAME, "0" * 32))
                    require(status == 503 and b"registration is absent or stale" in response,
                            "A wrong registration token reached the provider")
                    with contextlib.ExitStack() as experiment:
                        hos.acquire(experiment, ["experiment-gpu"])
                        status, response = gateway_call(hos.PI_SHARED_CHAT, method="POST",
                                                        headers=registration_headers(hos, NAME, token))
                        require(status == 503 and b"reserved for an experiment" in response and not lane.reap(),
                                "The queued experiment neither fenced new work nor let its admitted turn drain")
                        host.continue_reply.set()
                        wait_for(finished, "Native Pi continuation did not drain before its queued experiment")
                host.continue_reply.set()
                next_turn = wait_for(finished, "Native Pi continuation did not finish")
                require(next_turn["session"] == first["session"] and next_turn["pi_job_id"] == first["pi_job_id"]
                        and next_turn["worktree"] == first["worktree"] == str(checkout)
                        and next_turn["pi_core"] == first["pi_core"] and next_turn["pi_terminal"] != first["pi_terminal"]
                        and next_turn["pi_turn"] != first["pi_turn"] and next_turn["steers"] == 1
                        and run(HOS, "logs", NAME).stdout.splitlines().count(ANSWER) == 1,
                        "The launcher did not preserve the exact Pi session with one continuation")
                resumed = transcript.read_bytes()
                require(list(sessions.iterdir()) == [transcript] and resumed.startswith(seed_bytes)
                        and len(resumed) > len(seed_bytes) and not run("git", "status", "--porcelain", cwd=checkout).stdout,
                        "Pi replaced its preceding session or modified the read-only worktree")
                if handover_capture:
                    check_pi_handover(repo, next_turn, transcript, scratch)
                if shared:
                    require(hos.shared_registry() == [], "A completed shared turn retained its registration")
                    check_stale_owner(hos, host, checkout)
                if operator_default:
                    env.write_text(gpu_settings + "HOS_GPU_WORKER_HARNESS=pi\nHOS_PI_PACKAGE=/package\n")
                    host.props_model = "unapproved.gguf"
                    denied_name = "unattested-pi"
                    run(HOS, "assign", *runtime, "--name", denied_name, "--worktree", str(checkout),
                        "--task", str(task), "--timeout", "25")
                    denied_path = record.with_name(f"{denied_name}.json")

                    def refused():
                        refused_record = json.loads(denied_path.read_text())
                        if refused_record["state"] == "failed":
                            require(refused_record["harness"] == "pi" and refused_record["session"] is None
                                    and "does not match the approved Pi profile" in refused_record["error"],
                                    "Unapproved runtime failed on an unrelated guard")
                            return json.loads(run(HC, "get", refused_record["pi_terminal"], "--json").stdout)["state"] == "finished"

                    wait_for(refused, "Unapproved Gufo properties did not stop the native assignment")
                expected_transitions = ["stop", "start"] if shared else ["stop", "start", "stop"] * (3 if operator_default else 2)
                require(not host.errors and (host.gpu is not None) == shared and host.held("gpu") == shared
                        and not host.held("agent-gpu") and not host.held(worktree_lease)
                        and host.transitions == expected_transitions
                        and host.requests == [("seed", first["session"]), ("continuation", first["session"])],
                        f"Unexpected private requests or cleanup: {host.errors}, {host.transitions}, {host.requests}")
            finally:
                host.continue_reply.set()
                host.recovery_release.set()
                run(HC, "server", "stop", "--json")
        require(host.gpu is None and not any(host.held(lease) for lease in ("gpu", "agent-gpu", worktree_lease))
                and (not shared or host.transitions == ["stop", "start", "stop"]),
                "Private service or leases survived shutdown")
    require(not scratch.exists(), "Private launcher scratch directory survived teardown")
    return {"verified": True, "pi": "1.10.0", "provider": "scripted CPU", "real_private_herdr": True,
            "installed_layout": True, "same_native_session": True, "stale_native_turn_refused": True,
            "provider_requests": len(host.requests), "exact_leases_released": True, "private_teardown": True,
            **({"pi_handover_verified": True, "replaced_native_inode_refused": True} if handover_capture else {}),
            **({"operator_default_selected": True, "resume_survived_policy_rollback": True,
                "mismatched_runtime_refused_before_model_request": True} if operator_default else {}),
            **({"shared_gateway": True, "queued_experiment_refused": True, "changed_container_refused": True} if shared else {})}


def drop_committed_continuation_reply(command, barrier):
    result = subprocess.run(command, capture_output=True, timeout=5)
    committed = barrier / "committed.json"
    if not committed.exists():
        require(result.returncode == 0, "The continuation report failed before the barrier could observe its commit")
        staged = barrier / "commit.tmp"
        staged.write_bytes(result.stdout)
        staged.replace(committed)
        wait_for((barrier / "release").exists, "The committed Pi reply was never released", timeout=7)
        return 79
    with (barrier / "retry.json").open("x") as record:
        json.dump({"code": result.returncode, "empty_reply": not result.stdout}, record)
    sys.stdout.buffer.write(result.stdout)
    sys.stderr.buffer.write(result.stderr)
    return result.returncode


def main():
    if sys.argv[0] == HOS:
        return standalone_globals()["main"]()
    if sys.argv[0] == SUPERVISOR:
        args = sys.argv[1:]
        command = [REAL_SUPERVISOR, *args]
        barrier = Path.home() / ".pi-report-handback"
        if (barrier.is_dir() and args[2:3] == ["report"] and "--pi-custody" in args
                and args[args.index("--spawn") + 1] == "pi-continuation"):
            return drop_committed_continuation_reply(command, barrier)
        if args[2:3] == ["report"] and "--pi-custody" in args and args[args.index("--spawn") + 1] == "pi-seed":
            result = subprocess.run(command, capture_output=True, timeout=10)
            if result.returncode == 0:
                marker = Path.home() / ".lost-pi-report-reply.json"
                try:
                    with marker.open("xb") as stream:
                        stream.write(result.stdout)
                except FileExistsError:
                    with marker.open("ab") as stream:
                        stream.write(result.stdout)
                else:
                    return 79  # SQLite committed, but the worker never receives the reply.
            sys.stdout.buffer.write(result.stdout)
            sys.stderr.buffer.write(result.stderr)
            return result.returncode
        os.execv(REAL_SUPERVISOR, command)
    if sys.argv[1:2] == ["--unit-shim"]:
        return unit_shim(sys.argv[2:])
    if sys.argv[1:] == ["--public-acp-child"]:
        return public_acp_child()
    if sys.argv[1:2] == ["--podman-shim"]:
        require(sys.argv[2:] == ["container", "exists", "hos-gufo"], "Unexpected private Podman call")
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pi-prefix", type=Path)
    parser.add_argument("--hc", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--shared", action="store_true", help="exercise the real candidate shared gateway handler")
    modes.add_argument("--scoped", action="store_true", help="exercise supervisor-approved shared Pi delegation")
    modes.add_argument("--live-shared", action="store_true", help="exercise one shared Pi turn on exclusively leased physical Gufo")
    modes.add_argument("--native-scoped", action="store_true", help="verify delegation from a native NPU supervisor on CPU")
    modes.add_argument("--public-acp", action="store_true", help="replay Pi-only ACP over stdio with a scripted CPU provider")
    modes.add_argument("--linux-worker-scope", action="store_true",
                       help="replay one real Linux scope around private Pi dispatch and scripted inference")
    parser.add_argument("--operator-default", action="store_true", help="exercise implicit Pi selection in standalone or live shared mode")
    parser.add_argument("--opencode", type=Path, help="absolute OpenCode 2.5.1 binary for --native-scoped")
    parser.add_argument("--parent-recovery", action="store_true", help="verify a private shared Pi worker outlives its native parent")
    parser.add_argument("--cancel-recovery", action="store_true", help="cancel a live standalone default Pi turn and resume its session")
    parser.add_argument("--handover-capture", action="store_true", help="verify the completed Pi session as handover evidence")
    parser.add_argument("--inflight-handback", action="store_true", help="diagnose scoped Pi custody across active handback")
    parser.add_argument("--live-handback", action="store_true",
                        help="run only the retired handback continuation on exclusively leased physical Gufo")
    parser.add_argument("--inflight-worker-death", action="store_true", help="kill the retired private worker after its native append")
    parser.add_argument("--same-owner-worker-death", action="store_true", help="recover an interrupted native Pi turn without handback")
    parser.add_argument("--report-commit-reply-loss", action="store_true",
                        help="transfer ownership between a Pi continuation report commit and its lost reply")
    parser.add_argument("--installed-lib", type=Path,
                        help="run the private scoped in-flight handback with verified installed HOS assets")
    parser.add_argument("--installed-pin", type=json.loads, help=argparse.SUPPRESS)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--scope-pidns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.operator_default and (args.shared or args.scoped or args.native_scoped or args.public_acp or args.linux_worker_scope or (
        args.live_shared and (args.cancel_recovery or args.handover_capture or args.parent_recovery)
    )):
        parser.error("--operator-default supports the standalone replay or one --live-shared turn")
    if args.parent_recovery and not (args.shared or args.live_shared):
        parser.error("--parent-recovery requires --shared or --live-shared")
    if args.cancel_recovery and not args.operator_default:
        parser.error("--cancel-recovery requires --operator-default")
    if args.handover_capture and (not args.operator_default or args.cancel_recovery):
        parser.error("--handover-capture requires the normal --operator-default two-turn replay")
    if args.inflight_handback and not args.scoped:
        parser.error("--inflight-handback requires --scoped")
    if args.inflight_worker_death and not args.inflight_handback:
        parser.error("--inflight-worker-death requires --inflight-handback")
    if args.same_owner_worker_death and (not args.scoped or args.inflight_handback):
        parser.error("--same-owner-worker-death requires --scoped and excludes --inflight-handback")
    if args.report_commit_reply_loss and (not args.inflight_handback or args.inflight_worker_death):
        parser.error("--report-commit-reply-loss requires --inflight-handback and excludes --inflight-worker-death")
    if (args.installed_lib is not None or args.installed_pin is not None) and (
        not args.inflight_handback or args.inflight_worker_death or args.report_commit_reply_loss
    ):
        parser.error("--installed-lib requires the standard --scoped --inflight-handback replay")
    if args.installed_lib is not None and (not args.installed_lib.is_absolute() or args.outside_netns is not None):
        parser.error("--installed-lib requires an absolute host path")
    if args.installed_pin is not None and (args.outside_netns is None or not isinstance(args.installed_pin, dict)):
        parser.error("invalid private installed runtime pin")
    if args.live_handback and (not args.inflight_handback or not (args.installed_lib or args.installed_pin)):
        parser.error("--live-handback requires --scoped --inflight-handback and --installed-lib")
    if bool(args.scope_pidns) != bool(args.outside_netns and args.linux_worker_scope):
        parser.error("Linux scope fixture requires the private network namespace and original PID namespace")
    if args.outside_netns:
        shared = args.shared or args.scoped or args.live_shared or args.native_scoped or args.linux_worker_scope
        print(json.dumps(probe(args.outside_netns, shared,
                               args.operator_default, args.scoped, physical=args.live_shared or args.live_handback,
                               parent_recovery=args.parent_recovery, cancel_recovery=args.cancel_recovery,
                               handover_capture=args.handover_capture, native_scoped=args.native_scoped,
                               inflight_handback=args.inflight_handback,
                               inflight_worker_death=args.inflight_worker_death,
                               same_owner_worker_death=args.same_owner_worker_death,
                               report_commit_reply_loss=args.report_commit_reply_loss, installed_pin=args.installed_pin,
                               physical_handoff=args.live_handback, public_acp=args.public_acp,
                               linux_scope_pidns=args.scope_pidns), indent=2))
        return 0
    if not args.pi_prefix or not args.pi_prefix.is_absolute() or not args.hc or not args.hc.is_absolute():
        parser.error("--pi-prefix and --hc require absolute installed paths")
    if not (bwrap := shutil.which("bwrap")):
        parser.error("Bubblewrap is required")
    self = Path(__file__).resolve()
    repo = self.parents[2]
    files = {SELF: self, HC: args.hc.resolve(strict=True), "/package": args.pi_prefix.resolve(strict=True)}
    installed_pin = installed_assets(args.installed_lib, repo) if args.installed_lib is not None else None
    files.update({f"/candidate/lib/{name}": args.installed_lib / name if installed_pin else repo / source
                  for name, source in RUNTIME_ASSETS.items()})
    if args.handover_capture:
        for name in ("hos-handover-capture", "hos-plan-attribution"):
            files[f"/candidate/lib/{name}"] = repo / "scripts" / name
    if args.public_acp:
        files[ACP] = repo / "scripts/hos-acp"
    if not (args.shared or args.scoped or args.live_shared or args.native_scoped or args.linux_worker_scope):
        files[STANDALONE_HOS] = files[HOS]
        files[HOS] = self
    if args.scoped:
        files[REAL_SUPERVISOR] = files[SUPERVISOR]
        files[SUPERVISOR] = self
        path = self.with_name("private_hos_spawn_transport.py")
        files[f"/fixture/{path.name}"] = path
    if args.inflight_handback or args.same_owner_worker_death:
        path = self.with_name("private_hos_pi_inflight_handback.py")
        files[f"/fixture/{path.name}"] = path
    if args.native_scoped:
        if not args.opencode or not args.opencode.is_absolute():
            parser.error("--native-scoped requires an absolute --opencode")
        files.update({"/fixture/opencode": args.opencode.resolve(strict=True),
                      "/candidate/lib/hos-activate": repo / "scripts/hos-activate",
                      "/fixture/private_hos_pi_native_supervisor.py": self.with_name("private_hos_pi_native_supervisor.py")})
        for name in ("native_opencode_readiness", "private_hos_continuation", "private_hos_activation",
                     "private_hos_handback", "private_hos_recovery"):
            files[f"/support/tests/fixtures/{name}.py"] = self.with_name(f"{name}.py")
    command = [bwrap, "--unshare-net", "--unshare-ipc", "--die-with-parent", "--new-session",
               "--clearenv", "--ro-bind", "/usr", "/usr", "--tmpfs", "/usr/local", "--symlink", "usr/bin", "/bin",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
               "--tmpfs", "/tmp", "--chdir", "/tmp", "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin"]
    if args.linux_worker_scope:
        runtime = Path("/run/user") / str(os.getuid())
        command.extend(("--ro-bind", "/sys/fs/cgroup", "/sys/fs/cgroup", "--tmpfs", "/run", "--dir", str(runtime)))
        for path in (runtime / "bus", runtime / "systemd/private"):
            require(path.is_socket(), f"systemd user manager socket is unavailable: {path}")
            command.extend(("--ro-bind", str(path), str(path)))
        for name in ("hos-activate", "hos-remote-scope"):
            files[f"/candidate/lib/{name}"] = repo / "scripts" / name
        helper = self.with_name("private_hos_pi_linux_scope.py")
        files[f"/fixture/{helper.name}"] = helper
    else:
        command.insert(1, "--unshare-pid")
    for target, source in files.items():
        command.extend(("--ro-bind", str(source), target))
    if args.native_scoped:
        command.extend(("--setenv", "PYTHONPATH", "/support/tests/fixtures"))
    command += ["--", "/usr/bin/python3", "-B", SELF, "--outside-netns", os.readlink("/proc/self/ns/net")]
    if args.linux_worker_scope:
        command.extend(("--linux-worker-scope", "--scope-pidns", os.readlink("/proc/self/ns/pid")))
    if args.shared:
        command.append("--shared")
    if args.scoped:
        command.append("--scoped")
    if args.inflight_handback:
        command.append("--inflight-handback")
    if installed_pin is not None:
        command.extend(("--installed-pin", json.dumps(installed_pin)))
    if args.inflight_worker_death:
        command.append("--inflight-worker-death")
    if args.same_owner_worker_death:
        command.append("--same-owner-worker-death")
    if args.report_commit_reply_loss:
        command.append("--report-commit-reply-loss")
    if args.native_scoped:
        command.append("--native-scoped")
    if args.public_acp:
        command.append("--public-acp")
    if args.operator_default:
        command.append("--operator-default")
    if args.handover_capture:
        command.append("--handover-capture")
    if args.parent_recovery:
        command.append("--parent-recovery")
    if args.cancel_recovery:
        command.append("--cancel-recovery")
    if args.live_shared or args.live_handback:
        require(shutil.which("socat"), "socat is required for the private physical Gufo relay")
        command.append("--live-handback" if args.live_handback else "--live-shared")

        def interrupted(_signum, _frame):
            raise KeyboardInterrupt

        previous = signal.signal(signal.SIGTERM, interrupted)
        try:
            print(json.dumps(hardware_shared(command, physical_handoff=args.live_handback), indent=2))
        finally:
            signal.signal(signal.SIGTERM, previous)
        return 0
    return subprocess.run(command, check=False, timeout=90).returncode


if __name__ == "__main__":
    sys.exit(main())
