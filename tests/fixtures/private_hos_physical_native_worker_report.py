#!/usr/bin/env python3
"""Qualify one approved native FastFlowLM tool call and its durable worker report."""

import argparse
from contextlib import closing, ExitStack
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import signal
import socketserver
import subprocess as sp
import sys
import tempfile
import threading
import time

from native_opencode_readiness import is_prompt
from private_hos_continuation import scripted_stream
from private_hos_managed_chat import UnixHTTPConnection
from private_hos_managed_chat_panel import interrupted
from private_hos_native_npu_delegation import MAX_STREAM, RELAY, physical
from private_hos_native_worker_reports import MODEL, MESSAGE, RETRY, ROOT, ScriptedGateway, capsule, capsule_command, require
from private_hos_running_worker_handback import json_bytes, sha


COMMAND = f'hos report --id {RETRY} "{MESSAGE}"'
PROMPT = f"Call the shell tool once with this exact command: {COMMAND}. Do not use any other tool or answer in prose."
ACK = "The synthetic worker report is confirmed."
ATTEMPT = ROOT / "physical-attempt.json"


def distinct_fields(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs), "duplicate field in the native tool arguments")
    return value


def native_stream_tool(stream, name):
    frames = [line[5:].strip() for line in stream.splitlines() if line.startswith(b"data:")]
    require(len(stream) <= MAX_STREAM and frames and frames[-1] == b"[DONE]", "incomplete native tool stream")
    identifiers, finishes, names, fragments = set(), [], [], []
    for frame in frames[:-1]:
        for choice in json.loads(frame).get("choices", []):
            require(choice.get("index") == 0, "unexpected native completion index")
            if choice.get("finish_reason") is not None:
                finishes.append(choice["finish_reason"])
            for call in choice.get("delta", {}).get("tool_calls") or []:
                require(call.get("index") == 0 and call.get("type", "function") == "function",
                        "unexpected additional native tool call")
                if call.get("id"):
                    identifiers.add(call["id"])
                function = call.get("function") or {}
                names.append(function.get("name") or "")
                fragments.append(function.get("arguments") or "")
    require(len(identifiers) == 1 and "".join(names) == name and finishes == ["tool_calls"],
            "provider did not select the single expected native tool")
    identifier, = identifiers
    require(isinstance(identifier, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,192}", identifier),
            "invalid native tool identity")
    return identifier, json.loads("".join(fragments), object_pairs_hook=distinct_fields)


def matched_tool_call(stream, worktree=ROOT / "worker"):
    identifier, arguments = native_stream_tool(stream, "shell")
    require(isinstance(arguments, dict) and arguments.get("command") == COMMAND
            and arguments.keys() <= {"command", "description", "workdir", "background", "timeout"}
            and arguments.get("workdir", str(worktree)) == str(worktree)
            and arguments.get("background", False) is False,
            "FastFlowLM shell arguments differ from the approved report command")
    timeout = arguments.get("timeout", 10000)
    require(type(timeout) is int and 0 < timeout <= 120000, "invalid timeout for the synthetic report tool")
    return identifier


def wire_attempt(started, status, stage, *, ended=None):
    receipt = {"request_started_ns": started, "response_http_status": status, "attempt_stage": stage}
    if ended is not None:
        receipt["request_interval_ns"] = [started, ended]
    pending = ATTEMPT.with_suffix(".tmp")
    with os.fdopen(os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        json.dump(receipt, stream)
    os.replace(pending, ATTEMPT)
    return receipt


class OneToolGateway(ScriptedGateway):
    prompt = PROMPT

    def report_turn(self, request):
        state = self.server
        tools = [row for row in request["tools"] if row["function"]["name"] == "shell"]
        results = [row for row in request["messages"] if row["role"] == "tool"]
        require(len(tools) == 1 and state.turn < 2 and len(results) == state.turn, "unexpected native report turn")
        state.turn += 1
        if results:
            (result,) = results
            require(result.get("tool_call_id") == state.tool_id, "the worker returned a different tool result")
            (state.report_id,) = re.findall(r"stored report ([a-f0-9]{32})", json.dumps(result["content"]))
            return scripted_stream(MODEL, {"content": ACK}, "stop")
        request.pop("reasoning_effort", None)
        users = [row["content"] for row in request["messages"] if row["role"] == "user"]
        require(len(users) == 1 and is_prompt(users[0], PROMPT), "the approved physical report prompt changed")
        request.update(tools=tools, chat_template_kwargs={"enable_thinking": False}, max_tokens=256, temperature=0)
        started = time.monotonic_ns()
        wire_attempt(started, None, "provider-request-in-flight")
        status = None
        stage = "transport-failure"
        try:
            with closing(UnixHTTPConnection(RELAY)) as relay:
                relay.timeout = 28
                relay.request("POST", self.path, json_bytes(request), {"Content-Type": "application/json"})
                with relay.getresponse() as response:
                    status = response.status
                    if status != 200:
                        stage = "provider-http-refusal"
                        error_body = response.read(4096)
                        if status in (400, 422) and re.search(rb"\b(tool|tools|tool_choice|function)\b", error_body.lower()):
                            stage = "provider-tool-schema-http-refusal"
                        raise RuntimeError(f"FastFlowLM {stage} (HTTP {status})")
                    stage = "provider-stream-failure"
                    require("text/event-stream" in response.getheader("Content-Type", ""),
                            "FastFlowLM did not open an SSE stream")
                    stream = response.read(MAX_STREAM + 1)
        except (HTTPException, OSError) as error:
            wire_attempt(started, status, stage, ended=time.monotonic_ns())
            raise RuntimeError("could not read the reserved FastFlowLM tool stream") from error
        except RuntimeError:
            wire_attempt(started, status, stage, ended=time.monotonic_ns())
            raise
        ended = time.monotonic_ns()
        try:
            state.tool_id = matched_tool_call(stream)
        except (TypeError, AttributeError, KeyError, ValueError, RuntimeError) as error:
            wire_attempt(started, status, "provider-tool-response-mismatch", ended=ended)
            raise RuntimeError(f"native FastFlowLM tool response failed validation: {error}") from error
        state.attempt = wire_attempt(started, status, "native-tool-matched", ended=ended)
        state.response_sha256 = sha(stream)
        return stream

    @staticmethod
    def evidence(gateway, terminal, transcript):
        require(terminal.get("reason") == "exited" and terminal.get("exit_code") == 0 and gateway.turn == 2
                and f"stored report {gateway.report_id}" in transcript and ACK in transcript,
                f"the report tool or final scripted acknowledgement was missing: {transcript[-1800:]}")
        return {**gateway.attempt, "native_shell_receipts": 1, "relayed_tool_requests": 1,
                "scripted_final_acknowledgement": True, "upstream_stream_sha256": gateway.response_sha256,
                "upstream_tool_call_id": gateway.tool_id}


class ReplayProvider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        require(self.path == "/v1/chat/completions" and self.server.requests == 0 and data["model"] == MODEL
                and self.headers.get("Authorization") is None and data["max_tokens"] == 256
                and [row["function"]["name"] for row in data["tools"]] == ["shell"], "invalid one-tool replay request")
        self.server.requests += 1
        args = {"command": COMMAND, "description": "Publish fixture output"}
        delta = {"tool_calls": [{"index": 0, "id": "fixture-tool", "type": "function",
                                "function": {"name": "shell", "arguments": json.dumps(args)}}]}
        stream = scripted_stream(MODEL, delta, "tool_calls")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(stream)))
        self.end_headers()
        self.wfile.write(stream)


def replay(command):
    with tempfile.TemporaryDirectory(prefix="hos-native-tool-replay-") as temporary, ExitStack() as cleanup:
        relay = Path(temporary) / RELAY.name
        server = cleanup.enter_context(socketserver.UnixStreamServer(str(relay), ReplayProvider))
        server.requests = 0
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .03})
        thread.start()
        cleanup.callback(thread.join, 2)
        cleanup.callback(server.shutdown)
        boundary = command.index("--")
        argv = [*command[:boundary], "--ro-bind", str(relay), str(RELAY), *command[boundary:]]
        result = json.loads(sp.check_output(argv, timeout=70, text=True))
        require(server.requests == 1, "scripted replay did not receive exactly one tool request")
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", type=Path)
    parser.add_argument("--opencode", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true", help="script one FastFlowLM-shaped tool response over Unix")
    mode.add_argument("--live", action="store_true", help="requires hos experiment --exclusive")
    args = parser.parse_args()
    if args.outside_netns:
        try:
            print(json.dumps(capsule(args.outside_netns, OneToolGateway)))
        except (OSError, ValueError, RuntimeError) as error:
            print(f"private native report fixture: {error}", file=sys.stderr)
            return 1
        return 0
    require(all(path and path.is_absolute() for path in (args.hc, args.opencode, args.output)),
            "supply absolute native Herdr, OpenCode, and new private receipt paths")
    require(not args.output.exists(), "receipt path already exists")
    with tempfile.TemporaryDirectory(prefix="hos-physical-native-report-") as temporary:
        command = capsule_command(args.hc, args.opencode, temporary, Path(__file__).name)
        if args.live:
            handlers = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGHUP, signal.SIGTERM)}
            try:
                result = physical(command, attempt_path=Path(temporary) / ATTEMPT.name)
            finally:
                for sig, handler in handlers.items():
                    signal.signal(sig, handler)
            result["request_source"] = "FastFlowLM light"
        else:
            result = replay([*command, "--replay"])
            result["request_source"] = "scripted Unix provider"
    with os.fdopen(os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        stream.write(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    return 0 if result.get("accepted", True) else 1


if __name__ == "__main__":
    sys.exit(main())
