#!/usr/bin/env python3
"""Use one reserved private Q8 invocation for a native supervisor and shared tester."""

import argparse
from contextlib import ExitStack, closing, contextmanager
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

from native_opencode_readiness import is_prompt
from private_hos_continuation import scripted_stream
from private_hos_managed_chat import UnixHTTPConnection
from private_hos_managed_q8_gateway import CONTEXT, MODEL, Q8_SHARD, native_trial, owns_gpu_lock, require
from private_hos_native_worker_reports import capsule_command
from private_hos_physical_native_chain import MAX_BODY, MAX_REPLY, ROUTE, json_object, model_request
from private_hos_physical_native_chain_host import Host, file_pin
from private_hos_physical_native_worker_report import native_stream_tool
from private_hos_scoped_q8_worker import PARENT_REPLY, SPAWN_TOOL, done_report, json_bytes, spawn_prompt


SOCKET = Path("/private-shared-q8.sock")
ACTIVE = Path("/scratch/gpu-active")
MODEL_REL = f"fixture/{Q8_SHARD}"
STATUS = {"/ready", "/v1/models", "/props", "/slots"}
START = "/fixture/start"
ARGS = {"action_id", "role", "name", "task", "expected_head"}


@contextmanager
def serve(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(3)
            require(not thread.is_alive(), "private HTTP service did not release")


def primary(payload, request):
    require(payload.get("model") == MODEL and payload.get("stream") is True
            and isinstance(payload.get("messages"), list), "unexpected shared Q8 request shape")
    tools = {row["function"]["name"] for row in payload.get("tools") or []}
    if not tools:
        return "auxiliary", None
    users = [row["content"] for row in payload["messages"] if row["role"] == "user"]
    results = [row["content"] for row in payload["messages"] if row["role"] == "tool"]
    require(len(users) == 1 and len(results) <= 1, "expected one bounded native prompt and at most one tool result")
    if SPAWN_TOOL in tools:
        if request is None:
            text = users[0] if isinstance(users[0], str) else "".join(part["text"] for part in users[0])
            request = json_object(text.rstrip().rsplit("\n", 1)[1])
        prompt = spawn_prompt(request)
        require(request.keys() == ARGS and request["role"] == "tester"
                and any(is_prompt(users[0], expected) for expected in (prompt, prompt + " ")),
                "native supervisor prompt does not seal the exact tester arguments")
        return "spawn-result" if results else "spawn", request
    user = users[0] if isinstance(users[0], str) else "".join(part["text"] for part in users[0])
    require(request is not None and "shell" in tools and user.rstrip().endswith(request["task"]),
            "shared tester did not receive the exact approved task")
    require(not results or request["expected_head"] in json.dumps(results), "native shell did not return the pinned revision")
    return "checkout-result" if results else "checkout", request


def scripted_reply(stage, request):
    if stage in {"spawn", "checkout"}:
        tool, arguments = (SPAWN_TOOL, request) if stage == "spawn" else ("shell", {
            "command": "git rev-parse HEAD", "description": "Check assigned revision",
        })
        delta = {"tool_calls": [{"index": 0, "id": f"native-{stage}", "type": "function",
                                 "function": {"name": tool, "arguments": json.dumps(arguments)}}]}
        return scripted_stream(MODEL, delta, "tool_calls")
    if stage == "checkout-result":
        head = request["expected_head"]
        report = request["task"].rsplit("\nDONE\n", 1)[1]
        marker, = [line.removeprefix("Marker: ") for line in report.splitlines() if line.startswith("Marker: ")]
        text = done_report(head, marker)
    else:
        text = PARENT_REPLY if stage == "spawn-result" else "Native shared tester"
    return scripted_stream(MODEL, {"content": text}, "stop")


class SharedModel:
    def __init__(self, ownership, *, host=None):
        self.ownership, self.host = ownership, host
        self.owned = None
        self.started = False
        self.serial = threading.Lock()
        self.records, self.errors = [], []
        self.request = None
        self.processing = False

    def start(self):
        with self.serial:
            require(not self.started, "private Q8 start was requested more than once")
            self.started = True
            if self.host is not None:
                self.owned = self.ownership.enter_context(self.host.owned("gpu"))
        return json_bytes({"started": True})

    def status(self, route):
        require(self.started and (self.host is None or self.owned is not None),
                "private Q8 status was requested before gateway admission")
        if self.host:
            with closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=5)) as connection:
                connection.request("GET", route)
                with connection.getresponse() as response:
                    body = response.read(64 * 1024 + 1)
                    require(response.status == 200 and len(body) <= 64 * 1024, "reserved Q8 status is unavailable")
                    return body
        return json_bytes({
            "/ready": {"status": "ok"}, "/v1/models": {"data": [{"id": MODEL}]},
            "/props": {"model_path": "/models/" + MODEL_REL, "model_alias": MODEL, "total_slots": 1,
                       "modalities": {"vision": False}, "default_generation_settings": {"n_ctx": CONTEXT}},
            "/slots": [{"id": 0, "is_processing": self.processing}],
        }[route])

    def generate(self, raw):
        with self.serial:
            require(self.started and (self.host is None or self.owned is not None),
                    "private Q8 generation was requested before gateway admission")
            stage, request = primary(json_object(raw), self.request)
            seen = [record["stage"] for record in self.records]
            require(len(seen) < 6 and (stage == "auxiliary" and seen.count(stage) < 2 or stage not in seen)
                    and (stage != "checkout" or "spawn" in seen)
                    and (not stage.endswith("-result") or stage.removesuffix("-result") in seen),
                    "unexpected repeat or ordering in the serial Q8 requests")
            if request is not None:
                self.request = request
            self.processing = True
            try:
                if self.host:
                    reply, evidence = model_request(self.host, "gpu", raw, owned=self.owned)
                else:
                    started = time.monotonic_ns()
                    time.sleep(.16)
                    reply = scripted_reply(stage, self.request)
                    evidence = {"wire_interval_ns": [started, time.monotonic_ns()],
                                "response_sha256": hashlib.sha256(reply).hexdigest(),
                                "scripted": True}
                if stage in {"spawn", "checkout"}:
                    _, arguments = native_stream_tool(reply, SPAWN_TOOL if stage == "spawn" else "shell")
                    require((stage == "spawn" and json_bytes(arguments) == json_bytes(request))
                            or (stage == "checkout" and arguments.get("command") == "git rev-parse HEAD"
                                and arguments.get("background", False) is False),
                            "Q8 emitted a tool invocation outside the approved task")
                self.records.append({"stage": stage, "request_sha256": hashlib.sha256(raw).hexdigest(), **evidence})
                return reply
            finally:
                self.processing = False


class RelayRequest(BaseHTTPRequestHandler):
    timeout = 20

    def log_message(self, *_):
        pass

    def respond(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path not in STATUS and self.path != START:
            return self.send_error(404)
        try:
            model = self.server.model
            body = model.start() if self.path == START else model.status(self.path)
            self.respond(body, "application/json")
        except (OSError, ValueError, RuntimeError, http.client.HTTPException, subprocess.SubprocessError) as error:
            self.server.model.errors.append(str(error))
            self.send_error(503)

    def do_POST(self):
        try:
            lengths = self.headers.get_all("Content-Length", [])
            require(self.path == ROUTE and len(lengths) == 1 and lengths[0].isdigit() and 0 < int(lengths[0]) <= MAX_BODY
                    and not any(self.headers.get_all(key) for key in ("Transfer-Encoding", "Content-Encoding",
                                                                   "Authorization", "X-Api-Key", "Cookie", "Expect")),
                    "private Q8 relay refused the HTTP framing or credentials")
            data = self.rfile.read(int(lengths[0]))
            require(len(data) == int(lengths[0]), "private Q8 relay received incomplete input")
            self.respond(self.server.model.generate(data), "text/event-stream")
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, http.client.HTTPException,
                subprocess.SubprocessError) as error:
            self.server.model.errors.append(str(error))
            self.send_error(503)


class CapsuleUpstream(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def forward(self):
        if self.path not in (STATUS if self.command == "GET" else {ROUTE}):
            return self.send_error(404)
        length = int(self.headers.get("Content-Length") or 0)
        require(0 <= length <= MAX_BODY, "private route received too much data")
        data = self.rfile.read(length) if length else None
        with closing(UnixHTTPConnection(SOCKET)) as relay:
            relay.timeout = 185
            relay.request(self.command, self.path, data, {"Content-Type": "application/json"})
            with relay.getresponse() as response:
                body = response.read(MAX_REPLY + 1)
                require(len(body) <= MAX_REPLY, "private route received an oversized reply")
                self.send_response(response.status)
                for key in ("Content-Type", "Content-Length"):
                    if value := response.getheader(key):
                        self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)


class CapsuleLane:
    def __init__(self):
        self.runtime = Path("/scratch/runtime")
        self.runtime.mkdir(mode=0o700)
        os.environ["XDG_RUNTIME_DIR"] = str(self.runtime)
        gateway = runpy.run_path("/hos/scripts/hos-gateway")
        self.core = gateway["load_hos"]()
        self.hos = vars(self.core)
        relative = os.environ.get("HOS_FIXTURE_Q8_REL") or MODEL_REL
        self.settings = {"HOS_GPU_QUANTIZATION": "q8", "GUFO_SPECULATIVE": "mtp", "HOS_GPU_CONTEXT": str(CONTEXT),
                         "HOS_GPU_SESSIONS": "1", "GUFO_MODEL_REL": relative,
                         "HOS_FAILOVER_GPU_QUALIFIED": "1", "HOS_MEM_FLOOR_GIB": "1"}
        self.epoch, self.gateway = None, "private-scoped-gateway"
        self.upstream = ExitStack()
        self.lane = gateway["Lane"](self.core, "gpu")
        self.lane._start_model = self.start
        self.core.stop = self.stop
        self.core.host_env = lambda: self.settings
        handler = type("PrivateSharedGpuGateway", (gateway["Handler"],),
                       {"lane": self.lane, "log_message": lambda *_: None})
        self.server = ThreadingHTTPServer(("127.0.0.1", 18090), handler)
        self.starts = 0

    def start(self, profile):
        require(profile is None and self.starts == 0, "private gateway tried to start a second invocation")
        # Charge a cold load once, after native activation checks available RAM.
        with closing(UnixHTTPConnection(SOCKET)) as relay:
            relay.timeout = 155
            relay.request("GET", START)
            with relay.getresponse() as response:
                require(response.status == 200 and response.read(64) == json_bytes({"started": True}),
                        "reserved Q8 startup did not complete")
        self.upstream.enter_context(serve(ThreadingHTTPServer(("127.0.0.1", 18080), CapsuleUpstream)))
        ACTIVE.touch(mode=0o600)
        self.starts += 1

    def stop(self, backend):
        require(backend == "gpu", "private gateway tried to manage another accelerator")
        self.upstream.close()
        ACTIVE.unlink(missing_ok=True)

    def cold(self, agent_slot="free"):
        require(not self.lane.held and not self.core.port_open("gpu")
                and self.core.lease_status("gpu") == "free" and self.core.lease_status("agent-gpu") == agent_slot,
                "private native activation did not start cold")

    def verify_running(self):
        if not self.lane.held:
            return False
        self.epoch = self.lane.opencode_epoch
        require(self.starts == 1 and self.core.port_open("gpu") and owns_gpu_lock(self.core.STATE, os.getpid()),
                "private gateway lost its original Q8 invocation or lease")
        return True

    def verify_single_slot(self):
        status, body = self.core.gufo_probe("/props")
        require(status == 200 and self.core.gufo_model_info(body) == {
            "model": MODEL, "configured_slots": 1, "context_per_slot_tokens": CONTEXT, "vision": False,
        }, "shared tester did not use the single approved Q8 slot")
        status, body = self.core.gufo_probe("/slots")
        slots = self.core.gufo_slot_totals(body)
        require(status == 200 and slots["slots"] == 1 and slots["processing_slots"] in (0, 1),
                "shared tester observed a missing or unexpected Q8 inference slot")

    def close(self):
        with self.lane.mutex:
            require(not self.lane.active and (not self.lane.held or self.lane._release()),
                    "private native requests or registrations did not drain")
        self.cold()


def capsule(outside):
    require(outside != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))
            and SOCKET.is_socket(), "native fixture requires a private credential-free runtime")
    lane = CapsuleLane()
    args = SimpleNamespace(hc=Path("/hc"), opencode=Path("/opencode"), native_parent=True,
                           scoped_worker=False, handback=False, turn_seconds=180)
    with serve(lane.server):
        try:
            proof = native_trial(args, lane)
        finally:
            lane.close()
    return {**proof, "private_gateway_invocation": lane.epoch, "private_gpu_and_agent_leases_released": True}


def trial(args, scratch, *, host=None):
    socket_path = scratch / "serial-q8.sock"
    capsule_root = scratch / "capsule"
    capsule_root.mkdir(mode=0o700)
    shim = scratch / "systemctl"
    shim.write_text('#!/bin/sh\n'
                    'if [ "$*" = "--user show -p ActiveState --value hos-gpu.service" ]; then\n'
                    '  if [ -f /scratch/gpu-active ]; then echo active; else echo inactive; fi\n'
                    'else exit 1; fi\n')
    shim.chmod(0o700)
    with ExitStack() as ownership, socketserver.ThreadingUnixStreamServer(str(socket_path), RelayRequest) as server, serve(server):
        socket_path.chmod(0o600)
        model = SharedModel(ownership, host=host)
        server.model = model
        command = capsule_command(args.hc, args.opencode, str(capsule_root), Path(__file__).name)
        boundary = command.index("--")
        mounts = ["--ro-bind", str(socket_path), str(SOCKET), "--ro-bind", str(shim), "/usr/bin/systemctl"]
        if host is not None:
            mounts.extend(("--setenv", "HOS_FIXTURE_Q8_REL", host.gpu["GUFO_MODEL_REL"]))
        result = subprocess.run([*command[:boundary], *mounts, *command[boundary:]], capture_output=True,
                                text=True, timeout=365 if host is not None else 225)
    require(result.returncode == 0 and not model.errors,
            f"private native shared Q8 failed: {model.errors[:1] or result.stderr[-1100:]}")
    proof = json.loads(result.stdout)
    stages = [row["stage"] for row in model.records]
    require(proof["scoped_worker"]["native_supervisor_spawn_verified"]
            and sorted(stage for stage in stages if stage != "auxiliary") ==
            ["checkout", "checkout-result", "spawn", "spawn-result"]
            and proof["successful_gpu_gateway_posts"] == len(stages)
            and all(left["wire_interval_ns"][1] <= right["wire_interval_ns"][0]
                    for left, right in zip(model.records, model.records[1:])),
            "native spawn and tester requests were not both completed serially on the shared invocation")
    if host is not None:
        require(model.owned is not None and all(row["identity"] == model.owned[0] for row in model.records)
                and len({row["request_id"] for row in model.records}) == len(stages),
                "the physical GPU requests did not share one verified Q8 invocation")
    return {**proof, "serial_single_invocation_verified": True, "scripted_provider": host is None, "requests": model.records}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true")
    mode.add_argument("--approved-private-q8-window", action="store_true")
    mode.add_argument("--outside-netns", help=argparse.SUPPRESS)
    for name in ("hc", "opencode", "gpu-profile", "output"):
        parser.add_argument(f"--{name}", type=Path)
    args = parser.parse_args()
    if args.outside_netns:
        print(json.dumps(capsule(args.outside_netns)))
        return
    require(all(path and path.is_absolute() for path in (args.hc, args.opencode)), "supply absolute native CLI paths")
    stopped = threading.Event()

    def interrupt(_signum, _frame):
        stopped.set()
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)
    with tempfile.TemporaryDirectory(prefix="hos-q8-native-spawn-") as directory:
        scratch = Path(directory)
        host = None
        if args.approved_private_q8_window:
            require(args.gpu_profile and args.gpu_profile.is_absolute() and args.output and args.output.is_absolute()
                    and args.output.parent.is_dir() and not args.output.exists(), "supply an approved Q8 profile and fresh receipt")
            pin = file_pin(args.gpu_profile)
            host = Host(scratch, args.gpu_profile, Path.home() / ".local/lib/fastflowlm-1.0.15/flm", stopped)
        proof = trial(args, scratch, host=host)
        if host is not None:
            host.check_cold()
            require(file_pin(args.gpu_profile) == pin, "private Q8 profile changed during the reserved trial")
            proof.update(minimum_available_gib=host.minimum, private_q8_process_released=True)
            with os.fdopen(os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
                json.dump(proof, stream, indent=2)
    print(json.dumps(proof, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, IndexError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
