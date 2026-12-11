#!/usr/bin/env python3
"""Compare Gufo prefix reuse for pinned synthetic conversations."""

import argparse
import copy
import hashlib
import json
import math
from pathlib import Path
import re
import runpy
import time


WIRE = runpy.run_path(str(Path(__file__).with_name("gufo-token-count.py")))
FAIL = WIRE["ProbeFailure"]
CLIENTS = {"a": "127.0.0.2", "b": "127.0.0.3"}
TIMINGS = ("cache_n", "prompt_n")
VARIANTS = ("tool", "schema", "system", "reasoning_effort")
FIXTURE = "hos-prefix-v1"


def fixture_cases(model, run_id):
    corpus = "\n".join(f"Item {i:03d} records a cedar landmark and a copper key." for i in range(180))
    system = f"{FIXTURE} [{run_id}] baseline. Use a short JSON answer.\n{corpus}"
    tool = {"type": "function", "function": {"name": "lookup_fixture",
            "description": "Locate one item in this synthetic catalog.",
            "parameters": {"type": "object", "properties": {"item": {"type": "integer"}}, "required": ["item"]}}}
    schema = {"type": "object", "properties": {"status": {"type": "string", "enum": ["ready"]}},
              "required": ["status"], "additionalProperties": False}
    baseline = {
        "model": model, "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": "The catalog is complete."},
            {"role": "assistant", "content": "Received."},
            {"role": "user", "content": "Confirm the fixture status for client Alpha."},
        ],
        "tools": [tool], "tool_choice": "auto",
        "response_format": {"type": "json_schema", "json_schema": {"name": "fixture",
                                                                  "strict": True, "schema": schema}},
        "reasoning_effort": "medium", "temperature": 0, "max_completion_tokens": WIRE["PROBE_OUTPUT"],
        "stream": True, "stream_options": {"include_usage": True}, "cache_prompt": True, "cache_persist": False,
    }
    cross = copy.deepcopy(baseline)
    cross["messages"][-1]["content"] = "Read the fixture status for client Beta."
    yield "cold_bypass", "a", {**baseline, "cache_prompt": False}
    yield "same_session_prime", "a", baseline
    yield "same_session_replay", "a", baseline
    yield "cross_client_prefix", "b", cross
    for name in VARIANTS:
        changed = copy.deepcopy(baseline)
        if name == "tool":
            changed["tools"][0]["function"]["description"] = "Find one entry in this synthetic catalog."
        elif name == "schema":
            changed["response_format"]["json_schema"]["schema"]["properties"]["status"]["enum"] = ["review"]
        elif name == "system":
            changed["messages"][0]["content"] = system.replace("] baseline.", "] revised.", 1)
        else:
            changed["reasoning_effort"] = "high"
        yield f"before_{name}", "a", baseline
        yield f"change_{name}", "a", changed


def read_native_timings(data, *, cache_details=False):
    usage = WIRE["completion_usage"](data)
    timings = dict.fromkeys(TIMINGS)
    finish = None
    native_ttft = None
    evidence = {}
    for event in WIRE["stream_events"](data):
        choices = event.get("choices", [])
        if not isinstance(choices, list):
            raise FAIL("malformed_telemetry")
        reasons = [choice["finish_reason"] for choice in choices
                   if isinstance(choice, dict) and choice.get("finish_reason") is not None]
        if reasons:
            if finish is not None or len(reasons) != 1 or reasons[0] not in ("stop", "length", "tool_calls"):
                raise FAIL("malformed_telemetry")
            finish = reasons[0]
        details = event.get("usage")
        gufo = details.get("gufo") if isinstance(details, dict) else None
        reported_ttft = gufo.get("ttft_ms") if isinstance(gufo, dict) else None
        if type(reported_ttft) in (int, float) and math.isfinite(reported_ttft) and reported_ttft >= 0:
            native_ttft = reported_ttft
        if cache_details and isinstance(gufo, dict):
            for key, expected_type in (("cache_restore_bytes", int), ("cache_disk_hit", bool)):
                value = gufo.get(key)
                if type(value) is expected_type and (expected_type is bool or value >= 0):
                    if key in evidence and evidence[key] != value:
                        raise FAIL("conflicting_timings")
                    evidence[key] = value
        terminal = details is not None or bool(reasons)
        if not terminal or "timings" not in event:
            continue
        value = event["timings"]
        if not isinstance(value, dict):
            raise FAIL("malformed_timings")
        for key in TIMINGS:
            if key not in value:
                continue
            count = WIRE["token_count"](value[key])
            if timings[key] is not None and timings[key] != count:
                raise FAIL("conflicting_timings")
            timings[key] = count
    if finish is None:
        raise FAIL("missing_finish")
    cached, processed = timings["cache_n"], timings["prompt_n"]
    total = usage["prompt_tokens"]
    if cached is not None and (cached > total or (
            usage["cached_tokens"] is not None and cached != usage["cached_tokens"])):
        raise FAIL("conflicting_timings")
    delta = cached + processed - total if cached is not None and processed is not None else None
    return {**timings, "prompt_tokens": total, "accounting_delta": delta, "native_ttft_ms": native_ttft, **evidence}


def wire(body):
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()


def measure(port, timeout, name, client, body, counts=None, *, cache_details=False):
    raw = wire(body)
    peer = CLIENTS[client]
    row = {"case": name, "client": client, "source_address": peer,
           "request_sha256": hashlib.sha256(raw).hexdigest(),
           **dict.fromkeys((*TIMINGS, "prompt_tokens", "accounting_delta"))}
    try:
        if counts is not None:
            if raw not in counts:
                count_data = WIRE["post"](port, WIRE["COUNT_ROUTE"], raw, timeout, source_address=(peer, 0))
                counts[raw] = WIRE["rendered_count"](count_data)
            row["rendered_input_tokens"] = counts[raw]
        started = time.monotonic()
        data = WIRE["post"](port, WIRE["CHAT_ROUTE"], raw, timeout, source_address=(peer, 0))
        row["elapsed_s"] = round(time.monotonic() - started, 3)
        row.update(read_native_timings(data, cache_details=cache_details))
        if counts is not None and row["prompt_tokens"] != counts[raw]:
            row["status"] = "rendered_count_mismatch"
        else:
            row["status"] = "measured" if all(row[key] is not None for key in TIMINGS) else "missing_timings"
    except FAIL as exc:
        row["status"] = exc.outcome
        if exc.status is not None:
            row["http_status"] = exc.status
    return row


def compare(rows):
    by_name = {row["case"]: row for row in rows}
    pairs = [("cold_bypass", "same_session_replay"), ("cold_bypass", "cross_client_prefix")]
    pairs.extend((f"before_{variant}", f"change_{variant}") for variant in VARIANTS)
    comparisons = []
    for baseline, candidate in pairs:
        before, after = by_name.get(baseline, {}), by_name.get(candidate, {})
        changes = {}
        for key in TIMINGS:
            first, second = before.get(key), after.get(key)
            changes[f"{key}_delta"] = second - first if first is not None and second is not None else None
        comparisons.append({"baseline": baseline, "candidate": candidate, **changes})
    return comparisons


def run_cases(port, timeout, model, run_id, *, counted=False, core_only=False, before_request=None):
    cases = tuple(fixture_cases(model, run_id))
    if core_only:
        cases = cases[:4]
    rows = []
    counts = {} if counted else None
    for name, client, body in cases:
        if before_request is not None:
            before_request()
        row = measure(port, timeout, name, client, body, counts)
        rows.append(row)
        if row["status"] != "measured":
            break
    by_name = {row["case"]: row for row in rows}
    complete = len(rows) == len(cases) and all(row["status"] == "measured" for row in rows)
    gates = {"complete_measurements": complete, "cold_bypass": None,
             "same_session_reuse": None, "cross_client_prefix_reuse": None}
    for key, name, expected in (("cold_bypass", "cold_bypass", False),
                                ("same_session_reuse", "same_session_replay", True),
                                ("cross_client_prefix_reuse", "cross_client_prefix", True)):
        row = by_name.get(name)
        if row is not None and row["status"] == "measured":
            gates[key] = (row["cache_n"] > 0) == expected
            if key == "cross_client_prefix_reuse":
                gates[key] = gates[key] and row["prompt_n"] > 0
    passed = all(value is True for value in gates.values())
    return {"fixture": FIXTURE, "run_id": run_id, "passed": passed, "gates": gates,
            "cases": rows, "comparisons": compare(rows)[:2] if core_only else compare(rows)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True, help="already-running qualification backend on 127.0.0.1")
    parser.add_argument("--run-id", required=True, help="unique synthetic fixture ID within the loaded server")
    parser.add_argument("--model", default="hos-qwen4")
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--counted", action="store_true", help="verify the native rendered token count for each unique body")
    parser.add_argument("--core-only", action="store_true", help="limit to bypass, exact replay and shared-prefix controls")
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535 and math.isfinite(args.timeout) and 0.1 <= args.timeout <= 60
            and re.fullmatch(r"[a-zA-Z0-9-]{1,48}", args.run_id)):
        parser.error("require a valid port, timeout in [0.1, 60], and alphanumeric/hyphen run ID (1..48)")
    report = run_cases(args.port, args.timeout, args.model, args.run_id, counted=args.counted, core_only=args.core_only)
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
