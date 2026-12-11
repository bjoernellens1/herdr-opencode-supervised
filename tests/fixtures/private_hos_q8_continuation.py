#!/usr/bin/env python3
"""Join a private first-turn HOS takeover to an exclusively reserved Gufo model."""

import argparse
from contextlib import suppress
import hashlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import socket
import socketserver
import struct
import subprocess as sp
import sys
import tempfile
import threading
import uuid

from native_opencode_readiness import is_prompt
from private_hos_activation import probe
from private_hos_continuation import HANDOVER_TOOL, PROMPT, ContinuationGateway, Trial, scripted_stream


ROOT = Path(__file__).resolve().parents[2]
SOCKET = Path("/tmp/hos-takeover-relay/relay.sock")
HEADER = struct.Struct("!BI")
REQUEST_LIMIT = 128 * 1024
REPLY_LIMIT = 2 * 1024 * 1024
UPSTREAM_SECONDS = 90
MODEL, CONTEXT = "hos-qwen4", 262144
STAGES = ("handover_requested", "checkpoint_consumed")
KNOWN_TOOLS = {HANDOVER_TOOL, "read", "glob", "grep", "invalid"}


def wire_tool():
    loader = SourceFileLoader("native_takeover_wire", str(ROOT / "docs/bench/gufo-token-count.py"))
    spec = spec_from_loader(loader.name, loader)
    wire = module_from_spec(spec)
    loader.exec_module(wire)
    wire.MAX_REQUEST, wire.MAX_RESPONSE = REQUEST_LIMIT, REPLY_LIMIT
    return wire


WIRE = wire_tool()


def read_frame(stream, limit):
    mode, size = HEADER.unpack(stream.read(HEADER.size))
    if not 0 < size <= limit:
        raise ValueError("bad private relay frame size")
    body = stream.read(size)
    if len(body) != size:
        raise ValueError("truncated private relay frame")
    return mode, body


def frame(mode, body):
    return HEADER.pack(mode, len(body)) + body


class RelayGateway(ContinuationGateway):
    def response(self, stage, raw, model, delta, finish):
        if stage == "auxiliary_title":
            return super().response(stage, raw, model, delta, finish)
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(UPSTREAM_SECONDS + 6)
            connection.connect(str(SOCKET))
            connection.sendall(frame(STAGES.index(stage), raw))
            with connection.makefile("rb") as stream:
                status, result = read_frame(stream, REPLY_LIMIT)
        if status != 0:
            raise RuntimeError("Private relay refused the primary request")
        return result


def check_request(stage, raw, marker):
    payload = WIRE.decode(raw)
    messages = payload["messages"]
    users = [row.get("content") for row in messages if row.get("role") == "user"]
    results = [row.get("content") for row in messages if row.get("role") == "tool"]
    offered = {entry["function"]["name"] for entry in payload["tools"]}
    for message in messages:
        content = message.get("content")
        if message.get("role") not in {"system", "developer", "user", "assistant", "tool"}:
            raise ValueError("unexpected message role")
        if content is not None and not isinstance(content, str) and not (
                isinstance(content, list) and all(isinstance(part, dict) and part.get("type") == "text"
                                                 and isinstance(part.get("text"), str) for part in content)):
            raise ValueError("private relay accepts text only")
    if (payload.get("model") != MODEL or payload.get("stream") is not True or HANDOVER_TOOL not in offered
            or offered - KNOWN_TOOLS or len(users) != 1
            or not any(is_prompt(users[0], prompt) for prompt in (PROMPT, PROMPT + " "))):
        raise ValueError("primary request does not match the fixed private takeover")
    if (len(results) != stage or (stage == 0 and marker.encode() in raw)
            or (stage == 1 and marker not in json.dumps(results[0]))):
        raise ValueError("private checkpoint arrived outside the second primary request")


def response_receipt(stage, raw, marker):
    tool, arguments, content = [], [], []
    finish, output_tokens = None, None
    for event in WIRE.stream_events(raw):
        usage = event.get("usage")
        if isinstance(usage, dict):
            output_tokens = WIRE.token_count(usage["completion_tokens"])
        for choice in event.get("choices", []):
            if choice.get("index") != 0:
                raise ValueError("unexpected completion index")
            delta = choice.get("delta", {})
            content.append(delta.get("content") or "")
            for call in delta.get("tool_calls") or []:
                if call.get("index") != 0:
                    raise ValueError("unexpected additional provider tool call")
                fn = call.get("function") or {}
                tool.append(fn.get("name") or "")
                arguments.append(fn.get("arguments") or "")
            if choice.get("finish_reason") is not None:
                if finish is not None:
                    raise ValueError("unexpected repeated terminal choice")
                finish = choice["finish_reason"]
    if stage == 0:
        if (finish != "tool_calls" or "".join(tool) != HANDOVER_TOOL
                or json.loads("".join(arguments)) != {"verify": True}):
            raise ValueError("provider did not select the single verified handover tool")
    elif tool or finish != "stop" or "".join(content).strip() != "HOS accepted " + marker:
        raise ValueError("provider did not return the exact approved acceptance reply")
    return {"finish": finish, "completion_tokens": output_tokens, "response_sha256": hashlib.sha256(raw).hexdigest()}


class Relay(socketserver.StreamRequestHandler):
    def setup(self):
        self.request.settimeout(UPSTREAM_SECONDS + 4)
        super().setup()

    def handle(self):
        try:
            stage, raw = read_frame(self.rfile, REQUEST_LIMIT)
            if stage != self.server.next_stage or stage >= len(STAGES):
                raise ValueError("unexpected, replayed or extra private request")
            check_request(stage, raw, self.server.marker)
            self.server.next_stage += 1  # Each stage has a single attempt, including if upstream fails.
            reply = self.server.upstream(stage, raw)
            receipt = response_receipt(stage, reply, self.server.marker)
            self.server.records.append({"stage": STAGES[stage], "request_sha256": hashlib.sha256(raw).hexdigest(), **receipt})
            self.wfile.write(frame(0, reply))
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, struct.error, WIRE.ProbeFailure) as exc:
            self.server.errors.append(exc.outcome if isinstance(exc, WIRE.ProbeFailure) else type(exc).__name__)
            with suppress(OSError):
                self.wfile.write(frame(1, b"refused"))


def cpu_upstream(marker):
    def reply(stage, _raw):
        if stage == 0:
            delta = {"tool_calls": [{"index": 0, "id": "call_hos_relay_fixture", "type": "function",
                      "function": {"name": HANDOVER_TOOL, "arguments": '{"verify":true}'}}]}
            return scripted_stream(MODEL, delta, "tool_calls")
        return scripted_stream(MODEL, {"content": "HOS accepted " + marker}, "stop")
    return reply


def managed_upstream(invocation):
    hos = runpy.run_path(str(ROOT / "scripts/hos"))
    hos["require_exclusive_experiment_fds"]()
    budget = runpy.run_path(str(ROOT / "docs/bench/gufo-prefix-budget.py"))
    replay = runpy.run_path(str(ROOT / "docs/bench/gufo-stall-replay.py"))
    profile = Path(os.environ.get("HOS_HOST_ENV", ""))
    if not profile.is_absolute() or profile.resolve(strict=True) != profile:
        raise ValueError("Use the absolute HOS_HOST_ENV of the already-owned managed invocation")
    settings = hos["host_env"]()
    if (hos["gpu_quantization"](settings), hos["gpu_context"](settings), hos["gpu_sessions"](settings),
            hos["gpu_speculative"](settings), hos["gpu_vision"](settings)) != ("q8", CONTEXT, 1, "mtp", False):
        raise ValueError("The controlled takeover requires the qualified text-only Q8/MTP 256K one-slot profile")
    floor = max(16, hos["mem_floor_gib"](settings))

    def verify():
        service = replay["service"]()
        pid = int(service.get("MainPID", "0"))
        if service.get("ActiveState") != "active" or service.get("InvocationID") != invocation or pid <= 0:
            raise RuntimeError("The existing managed Gufo invocation changed")
        process = Path(f"/proc/{pid}")
        if os.fsencode("HOS_HOST_ENV=" + str(profile)) not in (process / "environ").read_bytes().split(b"\0"):
            raise RuntimeError("The active service was launched with a different host profile")
        argv = (process / "cmdline").read_bytes().split(b"\0")
        if argv.count(b"--speculative") != 1 or argv[argv.index(b"--speculative") + 1:argv.index(b"--speculative") + 2] != [b"mtp"]:
            raise RuntimeError("The active service is not the pinned MTP candidate")
        if hos["mem_available_gib"]() < floor:
            raise RuntimeError("Managed candidate is below the HOS memory floor")
        budget["verify_props"](hos, settings["GUFO_MODEL_REL"])
        if hos["gufo_service_epoch"]() != ("active", invocation):
            raise RuntimeError("Managed invocation changed during verification")

    def reply(_stage, raw):
        verify()
        result = WIRE.post(18080, WIRE.CHAT_ROUTE, raw, UPSTREAM_SECONDS)
        verify()
        return result

    verify()
    return reply


def inner(args):
    trial = Trial(marker=args.marker, turn_seconds=2 * UPSTREAM_SECONDS + 15,
                  provider_name=args.provider, context=CONTEXT)
    args.scoped = False
    return probe(args, trial.continue_once, before_activation=trial.setup, gateway_handler=RelayGateway,
                 evidence_key="continuation", expect_model_turn=True)


def outer(args):
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError("Bubblewrap is required")
    marker = "PRIVATE-TAKEOVER-" + uuid.uuid4().hex[:12]
    upstream = cpu_upstream(marker) if args.cpu_only else managed_upstream(args.invocation)
    provider = "private_cpu_relay_sse" if args.cpu_only else "managed_gufo_q8_mtp_relay"
    with tempfile.TemporaryDirectory(prefix="hos-private-takeover-relay-") as temp:
        path = Path(temp)
        with socketserver.UnixStreamServer(str(path / "relay.sock"), Relay) as server:
            server.marker, server.upstream = marker, upstream
            server.records, server.next_stage, server.errors = [], 0, []
            (path / "relay.sock").chmod(0o600)
            command = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                       "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run/user",
                       "--ro-bind", temp, str(SOCKET.parent), "--", sys.executable, str(Path(__file__).resolve()),
                       "--hc", args.hc, "--opencode", args.opencode, "--outside-netns", os.readlink("/proc/self/ns/net"),
                       "--marker", marker, "--provider", provider]
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            try:
                child = sp.run(command, capture_output=True, text=True, timeout=2 * UPSTREAM_SECONDS + 55)
            finally:
                server.shutdown()
                thread.join()
            if child.returncode:
                raise RuntimeError(f"private native continuation failed (exit {child.returncode}); observed relay stages: "
                                   f"{[row['stage'] for row in server.records]}; relay errors: {server.errors}")
            native = json.loads(child.stdout)
            return {"passed": native.get("verified") is True and not server.errors and len(server.records) == len(STAGES),
                    "provider": provider, "production_gateway_admission_verified": False,
                    "managed_invocation": args.invocation, "relay_requests": server.records, "native": native}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--cpu-only", action="store_true", help="exercise the complete relay using scripted SSE")
    parser.add_argument("--invocation", help="existing managed systemd invocation ID, under the same exclusive HOS lease")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--marker", help=argparse.SUPPRESS)
    parser.add_argument("--provider", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute installed executable paths")
    if args.outside_netns:
        if not (args.marker and re.fullmatch(r"PRIVATE-TAKEOVER-[0-9a-f]{12}", args.marker)
                and args.provider in {"private_cpu_relay_sse", "managed_gufo_q8_mtp_relay"}):
            parser.error("invalid private child relay arguments")
        result = inner(args)
    else:
        if args.cpu_only == bool(args.invocation) or (args.invocation and not re.fullmatch(r"[0-9a-f]{32}", args.invocation)):
            parser.error("choose --cpu-only or one existing --invocation")
        result = outer(args)
    print(json.dumps(result, indent=2))
    return 0 if result.get("passed", result.get("verified", False)) else 1


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
