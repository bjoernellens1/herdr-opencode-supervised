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
from private_hos_continuation import (APPROVED_TASK_ID, HANDOVER_TOOL, ContinuationGateway, Trial, prompt_for, receipt_for,
                                      scripted_stream)


ROOT = Path(__file__).resolve().parents[2]
SOCKET = Path("/tmp/hos-takeover-relay/relay.sock")
HEADER = struct.Struct("!BI")
REQUEST_LIMIT = 128 * 1024
REPLY_LIMIT = 2 * 1024 * 1024
UPSTREAM_SECONDS = 90
MODEL, CONTEXT = "hos-qwen4", 262144
STAGES = ("handover_requested", "checkpoint_consumed")
KNOWN_TOOLS = {HANDOVER_TOOL, "read", "glob", "grep", "invalid"}
KNOWN_FINISHES = {"tool_calls", "stop", "length", "content_filter"}


class RelayDiagnostic(ValueError):
    """A fixed failure code and static explanation, with no wire content."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def wire_tool():
    loader = SourceFileLoader("native_takeover_wire", str(ROOT / "docs/bench/gufo-token-count.py"))
    spec = spec_from_loader(loader.name, loader)
    wire = module_from_spec(spec)
    loader.exec_module(wire)
    wire.MAX_REQUEST, wire.MAX_RESPONSE = REQUEST_LIMIT, REPLY_LIMIT
    return wire


WIRE = wire_tool()


def read_frame(stream, limit):
    header = stream.read(HEADER.size)
    if len(header) != HEADER.size:
        raise RelayDiagnostic("frame_header_truncated", "truncated private relay frame header")
    mode, size = HEADER.unpack(header)
    if not 0 < size <= limit:
        raise RelayDiagnostic("frame_size_invalid", "bad private relay frame size")
    body = stream.read(size)
    if len(body) != size:
        raise RelayDiagnostic("frame_body_truncated", "truncated private relay frame body")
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


def check_request(stage, raw, marker, evidence=None):
    evidence = {} if evidence is None else evidence
    try:
        payload = WIRE.decode(raw)
    except WIRE.ProbeFailure:
        raise RelayDiagnostic("request_json_malformed", "private request must be a JSON object") from None
    messages, tools = payload.get("messages"), payload.get("tools")
    evidence.update(model_matches=payload.get("model") == MODEL, stream_enabled=payload.get("stream") is True)
    if not isinstance(messages, list) or not all(isinstance(row, dict) for row in messages):
        raise RelayDiagnostic("request_messages_malformed", "private messages must be objects in an array")
    if not isinstance(tools, list) or any(not isinstance(tool, dict) or not isinstance(tool.get("function"), dict)
            or not isinstance(tool["function"].get("name"), str) for tool in tools):
        raise RelayDiagnostic("request_tools_malformed", "private tool declarations must contain function names")
    users = [row.get("content") for row in messages if row.get("role") == "user"]
    results = [row.get("content") for row in messages if row.get("role") == "tool"]
    offered = {entry["function"]["name"] for entry in tools}
    prompt = prompt_for(marker)
    evidence.update(message_count=len(messages), user_messages=len(users), tool_results=len(results),
                    offered_tools=len(offered), unknown_tools=len(offered - KNOWN_TOOLS),
                    handover_tool_offered=HANDOVER_TOOL in offered,
                    exact_user=(len(users) == 1 and any(is_prompt(users[0], text) for text in (prompt, prompt + " "))),
                    marker_present=marker.encode() in raw,
                    marker_in_tool_result=any(marker in json.dumps(result) for result in results))
    for message in messages:
        content = message.get("content")
        if message.get("role") not in {"system", "developer", "user", "assistant", "tool"}:
            raise RelayDiagnostic("request_role_mismatch", "unexpected message role")
        if content is not None and not isinstance(content, str) and not (
                isinstance(content, list) and all(isinstance(part, dict) and part.get("type") == "text"
                                                 and isinstance(part.get("text"), str) for part in content)):
            raise RelayDiagnostic("request_content_not_text", "private relay accepts text only")
    if (not evidence["model_matches"] or not evidence["stream_enabled"] or not evidence["handover_tool_offered"]
            or evidence["unknown_tools"] or not evidence["exact_user"]):
        raise RelayDiagnostic("request_scope_mismatch", "primary request does not match the fixed private takeover")
    if (len(results) != stage or (stage == 0 and evidence["marker_present"])
            or (stage == 1 and not evidence["marker_in_tool_result"])):
        raise RelayDiagnostic("request_checkpoint_mismatch", "private checkpoint arrived outside the second primary request")
    return payload


def tool_choice_setting(payload):
    if "tool_choice" not in payload:
        return "omitted"
    value = payload["tool_choice"]
    if value is None:
        return "null"
    if isinstance(value, str) and value in {"auto", "none", "required"}:
        return value
    return "named" if isinstance(value, dict) else "other"


def forward_body(stage, raw, payload, terminal_tool_choice_none):
    apply = stage == 1 and terminal_tool_choice_none and payload.get("tool_choice") != "none"
    forwarded = (json.dumps({**payload, "tool_choice": "none"}, ensure_ascii=False,
                            separators=(",", ":"), allow_nan=False).encode() if apply else raw)
    if len(forwarded) > REQUEST_LIMIT:
        raise RelayDiagnostic("forwarded_body_too_large", "controlled body exceeds the private request limit")
    source_choice = tool_choice_setting(payload)
    return forwarded, {"source_request_sha256": hashlib.sha256(raw).hexdigest(),
                       "forwarded_request_sha256": hashlib.sha256(forwarded).hexdigest(),
                       "request_control": {"changed_fields": ["tool_choice"] if apply else [],
                                           "source_tool_choice": source_choice,
                                           "forwarded_tool_choice": "none" if apply else source_choice}}


def reply_shape(text):
    if not text:
        return "empty"
    if text.startswith("```"):
        return "markdown_fence"
    if not text.startswith(("{", "[")):
        return "text"
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        return "malformed_json"
    return "json_object" if isinstance(parsed, dict) else "json_array"


def response_receipt(stage, raw, marker, evidence=None):
    evidence = {} if evidence is None else evidence
    tool, arguments, content, reasoning = [], [], [], []
    finish, output_tokens, prompt_tokens = None, None, None
    evidence.update(frames=0, choice_chunks=0, tool_chunks=0, usage="missing")
    try:
        for event in WIRE.stream_events(raw):
            evidence["frames"] += 1
            usage = event.get("usage")
            if usage is not None:
                evidence["usage"] = "invalid"
                if not isinstance(usage, dict) or "completion_tokens" not in usage:
                    raise RelayDiagnostic("response_usage_malformed", "native usage lacks a completion token count")
                try:
                    output_tokens = WIRE.token_count(usage["completion_tokens"])
                except WIRE.ProbeFailure:
                    raise RelayDiagnostic("response_usage_malformed", "native completion token count is invalid") from None
                prompt = usage.get("prompt_tokens")
                if type(prompt) is int and 0 <= prompt < 2**53:
                    prompt_tokens = prompt
                evidence["usage"] = "reported"
            choices = event.get("choices", [])
            if not isinstance(choices, list) or not all(isinstance(choice, dict) for choice in choices):
                raise RelayDiagnostic("response_choices_malformed", "native choices must be objects in an array")
            for choice in choices:
                evidence["choice_chunks"] += 1
                if choice.get("index") != 0:
                    raise RelayDiagnostic("response_choice_index_mismatch", "unexpected completion index")
                delta = choice.get("delta", {})
                if not isinstance(delta, dict):
                    raise RelayDiagnostic("response_delta_malformed", "native delta must be an object")
                for name, pieces in (("content", content), ("reasoning_content", reasoning), ("reasoning", reasoning)):
                    text = delta.get(name)
                    if text is not None and not isinstance(text, str):
                        raise RelayDiagnostic("response_" + ("content" if name == "content" else "reasoning") + "_malformed",
                                              "native completion text has an unexpected structure")
                    if text:
                        pieces.append(text)
                calls = delta.get("tool_calls")
                if calls is not None and (not isinstance(calls, list) or not all(isinstance(call, dict) for call in calls)):
                    raise RelayDiagnostic("response_tools_malformed", "native tool calls must be objects in an array")
                for call in calls or []:
                    evidence["tool_chunks"] += 1
                    if call.get("index") != 0:
                        raise RelayDiagnostic("response_tool_index_mismatch", "unexpected additional provider tool call")
                    fn = call.get("function")
                    if fn is None:
                        continue
                    if not isinstance(fn, dict) or any(fn.get(key) is not None and not isinstance(fn[key], str)
                                                       for key in ("name", "arguments")):
                        raise RelayDiagnostic("response_function_malformed", "native function name or arguments have an unexpected structure")
                    tool.append(fn.get("name") or "")
                    arguments.append(fn.get("arguments") or "")
                if choice.get("finish_reason") is not None:
                    if finish is not None:
                        raise RelayDiagnostic("response_finish_repeated", "unexpected repeated terminal choice")
                    candidate = choice["finish_reason"]
                    finish = candidate if isinstance(candidate, str) and candidate in KNOWN_FINISHES else "other"
    except WIRE.ProbeFailure as exc:
        raise RelayDiagnostic("response_" + exc.outcome, "invalid native SSE response") from None
    finally:
        visible, thoughts = "".join(content).strip(), "".join(reasoning)
        expected = receipt_for(marker)
        evidence.update(finish=finish, prompt_tokens=prompt_tokens, completion_tokens=output_tokens, visible_chars=len(visible),
                        reasoning_chars=len(thoughts), visible_shape=reply_shape(visible),
                        marker_in_visible=marker in visible, marker_in_reasoning=marker in thoughts,
                        exact_visible_receipt=visible == expected, extra_visible_text=expected in visible and visible != expected,
                        exact_tool_name="".join(tool) == HANDOVER_TOOL)
    if stage == 0:
        if finish != "tool_calls" or not evidence["exact_tool_name"]:
            raise RelayDiagnostic("response_tool_selection_mismatch", "provider did not select the single verified handover tool")
        try:
            decoded = WIRE.decode("".join(arguments))
        except WIRE.ProbeFailure:
            raise RelayDiagnostic("response_tool_arguments_malformed", "provider tool arguments are not a JSON object") from None
        if decoded.keys() != {"verify"} or decoded["verify"] is not True:
            raise RelayDiagnostic("response_tool_arguments_mismatch", "provider tool arguments do not match the required verification")
    else:
        if evidence["tool_chunks"]:
            raise RelayDiagnostic("response_unexpected_followup_tool", "provider selected another tool instead of the terminal reply")
        if finish != "stop":
            raise RelayDiagnostic("response_finish_mismatch", "provider did not finish the approved reply with stop")
        if not evidence["exact_visible_receipt"]:
            raise RelayDiagnostic("response_receipt_mismatch", "provider did not return the exact approved acceptance reply")
    return {"finish": finish, "completion_tokens": output_tokens, "response_sha256": hashlib.sha256(raw).hexdigest()}


class Relay(socketserver.StreamRequestHandler):
    def setup(self):
        self.request.settimeout(UPSTREAM_SECONDS + 4)
        super().setup()

    def handle(self):
        attempt = {"stage": None, "phase": "frame", "status": "pending"}
        try:
            stage, raw = read_frame(self.rfile, REQUEST_LIMIT)
            attempt.update(stage=STAGES[stage] if stage < len(STAGES) else None, stage_index=stage,
                           request_bytes=len(raw), phase="request", request={})
            if stage != self.server.next_stage or stage >= len(STAGES):
                raise RelayDiagnostic("request_stage_mismatch", "unexpected, replayed or extra private request")
            payload = check_request(stage, raw, self.server.marker, attempt["request"])
            terminal_control = getattr(self.server, "terminal_tool_choice_none", False)
            if stage == 1 and terminal_control and not (
                    len(self.server.attempts) == 1 and self.server.attempts[0]["status"] == "accepted"):
                raise RelayDiagnostic("request_handover_unaccepted", "controlled terminal reply requires an accepted first handover call")
            # The private OpenCode fixture verifies the exact MCP receipt before sending stage 1.
            forwarded, provenance = forward_body(stage, raw, payload, terminal_control)
            attempt.update(provenance)
            self.server.next_stage += 1  # Each stage has a single attempt, including if upstream fails.
            attempt["phase"] = "upstream"
            reply = self.server.upstream(stage, forwarded)
            attempt.update(phase="response", response_bytes=len(reply), response={})
            receipt = response_receipt(stage, reply, self.server.marker, attempt["response"])
            self.server.records.append({"stage": STAGES[stage], "request_sha256": provenance["source_request_sha256"],
                                        **provenance, **receipt})
            attempt["phase"] = "delivery"
            self.wfile.write(frame(0, reply))
            attempt["status"] = "accepted"
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, struct.error, WIRE.ProbeFailure) as exc:
            if isinstance(exc, RelayDiagnostic):
                code = exc.code
            elif isinstance(exc, WIRE.ProbeFailure):
                code = "upstream_" + exc.outcome
                if type(exc.status) is int:
                    attempt["upstream_http_status"] = exc.status
            else:
                code = attempt["phase"] + "_" + type(exc).__name__
            attempt.update(status="refused", error_code=code)
            with suppress(OSError):
                self.wfile.write(frame(1, b"refused"))
        finally:
            self.server.attempts.append(attempt)


def cpu_upstream(marker, terminal_tool_choice_none=False):
    def reply(stage, raw):
        if stage == 0:
            delta = {"tool_calls": [{"index": 0, "id": "call_hos_relay_fixture", "type": "function",
                      "function": {"name": HANDOVER_TOOL, "arguments": '{"verify":true}'}}]}
            return scripted_stream(MODEL, delta, "tool_calls")
        if terminal_tool_choice_none and WIRE.decode(raw).get("tool_choice") != "none":
            raise ValueError("controlled CPU relay did not forward tool_choice=none")
        return scripted_stream(MODEL, {"content": receipt_for(marker)}, "stop")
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
    after_activation = trial.continue_and_handback if args.handback else trial.continue_once
    return probe(args, after_activation, before_activation=trial.setup, gateway_handler=RelayGateway,
                 evidence_key="continuation", expect_model_turn=True)


COMPARISON_ERRORS = {"response_tool_index_mismatch", "response_unexpected_followup_tool", "response_finish_mismatch",
                     "response_receipt_mismatch", "response_usage_malformed", "response_truncated_stream",
                     "response_malformed_telemetry", "response_stream_error", "request_checkpoint_mismatch"}


def compare_arms(baseline, candidate):
    approved_task_trial = candidate.get("receipt_contract") == "approved_task_id"
    baseline_terminal_control = candidate["terminal_tool_choice_none"] if approved_task_trial else False
    if (not isinstance(baseline, dict) or baseline.get("provider") != candidate["provider"]
            or baseline.get("receipt_contract", "legacy_marker") != "legacy_marker"
            or baseline.get("terminal_tool_choice_none", False) is not baseline_terminal_control):
        raise ValueError("the baseline must use the legacy fixture and matching provider mode and comparison settings")

    def terminal(report, required=False):
        rows = report.get("relay_attempts", [])
        if not isinstance(rows, list):
            rows = []
        row = next((entry for entry in rows if isinstance(entry, dict) and entry.get("stage") == STAGES[1]), None)
        if row is None:
            if required:
                raise ValueError("the baseline must include a terminal-stage attempt")
            return None
        response = row.get("response")
        response = response if isinstance(response, dict) else {}
        code = row.get("error_code")
        status = row.get("status")
        finish = response.get("finish")
        return {"status": status if status in ("accepted", "refused") else "unknown",
                "error_code": code if code is None or (isinstance(code, str) and code in COMPARISON_ERRORS) else "other",
                "finish": finish if finish in ("tool_calls", "stop", "length", "content_filter") else None,
                **{key: response[key] if type(response.get(key)) is bool else None for key in
                   ("marker_in_visible", "marker_in_reasoning", "exact_visible_receipt")},
                **{key: response[key] if type(response.get(key)) is int and response[key] >= 0 else None for key in
                   ("tool_chunks", "completion_tokens")}}

    return {"compared_factor": "receipt_contract" if approved_task_trial else "terminal_tool_choice",
            "unchanged_baseline_passed": baseline.get("passed") is True,
            "controlled_passed": candidate.get("passed") is True,
            "unchanged_baseline_terminal": terminal(baseline, required=True),
            "controlled_terminal": terminal(candidate)}


def outer(args):
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError("Bubblewrap is required")
    if args.approved_task_id:
        marker = f"HOS-{100000 + uuid.uuid4().int % 900000}"
        receipt_contract = "approved_task_id"
    else:
        marker = "PRIVATE-TAKEOVER-" + uuid.uuid4().hex[:12]
        receipt_contract = "legacy_marker"
    provider = "private_cpu_relay_sse" if args.cpu_only else "managed_gufo_q8_mtp_relay"
    trial_config = {"provider": provider, "receipt_contract": receipt_contract, "handback_requested": args.handback,
                    "terminal_tool_choice_none": args.terminal_tool_choice_none}
    baseline = None
    if args.baseline_result is not None:
        with args.baseline_result.open("rb") as stream:
            baseline_bytes = stream.read(REQUEST_LIMIT + 1)
        if len(baseline_bytes) > REQUEST_LIMIT:
            raise ValueError("baseline report exceeds the diagnostic size limit")
        baseline = WIRE.decode(baseline_bytes)
        compare_arms(baseline, trial_config)
    upstream = cpu_upstream(marker, args.terminal_tool_choice_none) if args.cpu_only else managed_upstream(args.invocation)
    with tempfile.TemporaryDirectory(prefix="hos-private-takeover-relay-") as temp:
        path = Path(temp)
        with socketserver.UnixStreamServer(str(path / "relay.sock"), Relay) as server:
            server.marker, server.upstream = marker, upstream
            server.records, server.next_stage, server.attempts = [], 0, []
            server.terminal_tool_choice_none = args.terminal_tool_choice_none
            (path / "relay.sock").chmod(0o600)
            command = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                       "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run/user",
                       "--ro-bind", temp, str(SOCKET.parent), "--", sys.executable, str(Path(__file__).resolve()),
                       "--hc", args.hc, "--opencode", args.opencode, "--outside-netns", os.readlink("/proc/self/ns/net"),
                       "--marker", marker, "--provider", provider]
            if args.handback:
                command.append("--handback")
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            exit_code, native, native_error = None, None, None
            try:
                child = sp.run(command, capture_output=True, text=True, timeout=2 * UPSTREAM_SECONDS + 55)
                exit_code = child.returncode
                if exit_code:
                    native_error = "private_native_exit"
                else:
                    native = json.loads(child.stdout)
                    if not isinstance(native, dict):
                        native, native_error = None, "private_native_report_malformed"
            except sp.TimeoutExpired:
                native_error = "private_native_timeout"
            except (ValueError, RecursionError):
                native_error = "private_native_report_malformed"
            finally:
                server.shutdown()
                thread.join()
            passed = (native is not None and native.get("verified") is True and len(server.records) == len(STAGES)
                      and len(server.attempts) == len(STAGES) and all(row["status"] == "accepted" for row in server.attempts))
            if passed and args.handback:
                closure = native.get("continuation", {}).get("handback", {})
                passed = closure.get("cloud_ack_committed") is True
            result = {"passed": passed, **trial_config, "production_gateway_admission_verified": False,
                      "managed_invocation": args.invocation, "relay_requests": server.records,
                      "relay_attempts": server.attempts, "native_child_exit_code": exit_code,
                      "native_error_code": native_error, "native": native}
            if baseline is not None:
                result["comparison"] = {"baseline_report_sha256": hashlib.sha256(baseline_bytes).hexdigest(),
                                        **compare_arms(baseline, result)}
            return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--cpu-only", action="store_true", help="exercise the complete relay using scripted SSE")
    parser.add_argument("--invocation", help="existing managed systemd invocation ID, under the same exclusive HOS lease")
    parser.add_argument("--terminal-tool-choice-none", action="store_true",
                        help="set only the second Gufo request's tool_choice to none after the verified handover")
    parser.add_argument("--approved-task-id", action="store_true",
                        help="ask for a synthetic issue ID from the active checkpoint task")
    parser.add_argument("--baseline-result", type=Path, help="compare against a saved legacy fixture report")
    parser.add_argument("--handback", action="store_true",
                        help="continue the private native turn through simulated recovery and explicit cloud handback")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--marker", help=argparse.SUPPRESS)
    parser.add_argument("--provider", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute installed executable paths")
    if args.baseline_result is not None and not (args.terminal_tool_choice_none or args.approved_task_id):
        parser.error("--baseline-result requires a controlled terminal tool choice or approved task ID")
    if args.outside_netns:
        if not (args.marker and (re.fullmatch(r"PRIVATE-TAKEOVER-[0-9a-f]{12}", args.marker)
                                 or APPROVED_TASK_ID.fullmatch(args.marker))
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
