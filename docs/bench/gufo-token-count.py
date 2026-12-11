#!/usr/bin/env python3
"""Compare Gufo's rendered Chat input count with terminal streaming usage."""

import argparse
from http.client import HTTPConnection, HTTPException
import json
import math
import socket
import threading


COUNT_ROUTE = "/v1/chat/completions/input_tokens"
CHAT_ROUTE = "/v1/chat/completions"
PROBE_OUTPUT = 16
MAX_REQUEST = 16 * 1024
MAX_RESPONSE = 256 * 1024


class ProbeFailure(Exception):
    def __init__(self, outcome, status=None):
        super().__init__(outcome)
        self.outcome = outcome
        self.status = status


def fixture_cases(model, effort):
    messages = [
        {"role": "system", "content": "Answer briefly. The tools and evidence are synthetic."},
        {"role": "user", "content": "Return the status of the café 東京 fixture."},
    ]
    base = {"model": model, "messages": messages, "reasoning_effort": effort, "temperature": 0,
            "max_completion_tokens": PROBE_OUTPUT, "stream": True, "stream_options": {"include_usage": True}}
    tool = {"type": "function", "function": {"name": "fixture_status", "description": "Read one synthetic fixture.",
            "parameters": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}}}
    tools = {**base, "tools": [tool], "tool_choice": "auto"}
    replay = [*messages, {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_fixture", "type": "function", "function": {"name": "fixture_status",
                                                             "arguments": '{"key":"cafe"}'}}]},
        {"role": "tool", "tool_call_id": "call_fixture", "content": "Synthetic status is ready."}]
    response_format = {"type": "json_schema", "json_schema": {"name": "fixture_status", "schema": {
        "type": "object", "properties": {"status": {"type": "string", "enum": ["ready"]}},
        "required": ["status"], "additionalProperties": False}}}
    return {
        "messages": base, "tools": tools, "tool_history": {**tools, "messages": replay},
        "json_schema": {**base, "response_format": response_format},
    }


def interrupt(sock, expired):
    expired.set()
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def post(port, route, payload, timeout, *, source_address=None, max_request=None, on_connect=None, connect_timeout=None):
    if len(payload) > (MAX_REQUEST if max_request is None else max_request):
        raise ProbeFailure("request_too_large")
    connection = HTTPConnection("127.0.0.1", port, timeout=timeout if connect_timeout is None else connect_timeout,
                                source_address=source_address)
    deadline = None
    expired = threading.Event()
    try:
        connection.connect()
        if connect_timeout is not None:
            connection.sock.settimeout(timeout)
        deadline = threading.Timer(timeout, interrupt, args=(connection.sock, expired))
        deadline.daemon = True
        deadline.start()
        if on_connect is not None:
            on_connect(connection.sock)
        connection.request("POST", route, body=payload, headers={"Content-Type": "application/json"})
        with connection.getresponse() as response:
            if response.status != 200:
                status = response.status
                outcome = "unsupported_count" if (route, status) == (COUNT_ROUTE, 501) else "http_error"
                raise ProbeFailure(outcome, status)
            content_type = response.headers.get_content_type()
            expected = "application/json" if route == COUNT_ROUTE else "text/event-stream"
            if content_type != expected:
                raise ProbeFailure("wrong_content_type")
            declared = response.getheader("Content-Length")
            data = response.read(MAX_RESPONSE + 1)
            if expired.is_set():
                raise ProbeFailure("transport_error")
            if len(data) > MAX_RESPONSE:
                raise ProbeFailure("response_too_large")
            if declared and declared.isdecimal() and len(data) != int(declared):
                raise ProbeFailure("transport_error")
            return data
    except (OSError, HTTPException):
        raise ProbeFailure("transport_error") from None
    finally:
        if deadline is not None:
            deadline.cancel()
        connection.close()


def decode(data):
    def unique(pairs):
        value = dict(pairs)
        if len(pairs) != len(value):
            raise ValueError("duplicate key")
        return value

    try:
        result = json.loads(data, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise ProbeFailure("malformed_telemetry") from None
    if not isinstance(result, dict):
        raise ProbeFailure("malformed_telemetry")
    return result


def token_count(value):
    if type(value) is not int or not 0 <= value < 2**53:
        raise ProbeFailure("malformed_telemetry")
    return value


def rendered_count(data):
    value = decode(data)
    if value.get("object") != "response.input_tokens":
        raise ProbeFailure("malformed_telemetry")
    return token_count(value.get("input_tokens"))


def stream_events(data):
    done = False
    for frame in data.replace(b"\r\n", b"\n").split(b"\n\n"):
        detail = b"\n".join(line[5:].lstrip(b" ") for line in frame.split(b"\n") if line.startswith(b"data:"))
        if not detail:
            continue
        if done:
            raise ProbeFailure("malformed_telemetry")
        if detail == b"[DONE]":
            done = True
            continue
        event = decode(detail)
        if event.get("error") is not None:
            raise ProbeFailure("stream_error")
        yield event
    if not done:
        raise ProbeFailure("truncated_stream")


def completion_usage(data):
    usage = None
    for event in stream_events(data):
        if event.get("usage") is not None:
            if usage is not None or not isinstance(event["usage"], dict):
                raise ProbeFailure("malformed_telemetry")
            usage = event["usage"]
    if usage is None:
        raise ProbeFailure("missing_usage")
    prompt = token_count(usage.get("prompt_tokens"))
    output = token_count(usage.get("completion_tokens"))
    if token_count(usage.get("total_tokens")) != prompt + output or output > PROBE_OUTPUT:
        raise ProbeFailure("malformed_telemetry")
    details = usage.get("prompt_tokens_details", {})
    if not isinstance(details, dict):
        raise ProbeFailure("malformed_telemetry")
    cached = token_count(details["cached_tokens"]) if "cached_tokens" in details else None
    if cached is not None and cached > prompt:
        raise ProbeFailure("malformed_telemetry")
    return {"prompt_tokens": prompt, "completion_tokens": output, "cached_tokens": cached}


def qualify(name, request, port, context, reserve, timeout):
    payload = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
    row = {"case": name, "phase": "count"}
    try:
        count = rendered_count(post(port, COUNT_ROUTE, payload, timeout))
        room = context - count
        row.update(input_tokens=count, remaining_context_tokens=room)
        if room < reserve:
            raise ProbeFailure("insufficient_headroom")
        row["phase"] = "completion"
        row.update(completion_usage(post(port, CHAT_ROUTE, payload, timeout)))
        row["prompt_delta"] = row["prompt_tokens"] - count
        row["status"] = "match" if row["prompt_delta"] == 0 else "count_mismatch"
    except ProbeFailure as exc:
        row["status"] = exc.outcome
        if exc.status is not None:
            row["http_status"] = exc.status
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True, help="already-running qualification backend on 127.0.0.1")
    parser.add_argument("--context", type=int, required=True, help="the loaded session's context limit")
    parser.add_argument("--generation-reserve", type=int, required=True, help="role generation headroom to preserve")
    parser.add_argument("--model", default="hos-qwen4")
    parser.add_argument("--reasoning-effort", choices=("none", "minimal", "low", "medium", "high", "xhigh", "max"),
                        default="medium")
    parser.add_argument("--timeout", type=float, default=20, help="seconds allowed per response")
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535 and PROBE_OUTPUT <= args.generation_reserve <= args.context < 2**53
            and math.isfinite(args.timeout) and 0.1 <= args.timeout <= 60):
        parser.error("require a valid port, context >= generation reserve >= 16, and timeout in [0.1, 60]")
    rows = []
    for name, request in fixture_cases(args.model, args.reasoning_effort).items():
        row = qualify(name, request, args.port, args.context, args.generation_reserve, args.timeout)
        rows.append(row)
        if row["status"] != "match":
            break
    passed = all(row["status"] == "match" for row in rows)
    print(json.dumps({"passed": passed, "context": args.context, "generation_reserve": args.generation_reserve,
                      "probe_output_cap": PROBE_OUTPUT, "cases": rows}, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
