#!/usr/bin/env python3
"""Prepare synthetic Gufo replay inputs from the recorded stall's request sizes."""

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time


LOG = Path(__file__).with_name("stall-f3a-gufo.log")
CHAT = "/v1/chat/completions"
VERSION = "hos-q4-stall-v1"
MAX_COLD_BYTES = 2 * 1024 * 1024
MAX_STREAM_LINE = 128 * 1024
TARGET = "r11"
ARMS = {
    "baseline": (524288, "mtp", 64, 0),
    "disk-off": (524288, "mtp", 0, 0),
    "mtp-off": (524288, "off", 64, 0),
    "128k": (131072, "mtp", 64, 0),
    "watchdog": (524288, "mtp", 64, 300000),
    "watchdog-disk-off": (524288, "mtp", 0, 300000),
    "watchdog-mtp-off": (524288, "off", 64, 300000),
    "progress-control": (524288, "mtp", 64, 60000),
}
CACHE_FIELDS = {
    "acquire": ("reuse", "selected_tokens", "restored_bytes"),
    "cost_estimate": ("from", "to", "prefill_ms", "restore_ms"),
    "retention": ("tokens", "ledger_bytes"),
    "persistence_refused": ("reason", "tokens", "checkpoint_id"),
    "published": ("tokens", "checkpoint_id", "payload_bytes"),
}
COMPLETION_FIELDS = ("status", "prompt_tokens", "prefill_tokens", "cached_tokens", "generated_tokens",
                     "duration_ms", "ttft_ms", "cache_snapshot_bytes", "cache_disk_queued_bytes")


def value(raw):
    if raw.isdecimal():
        return int(raw)
    if re.fullmatch(r"[0-9]+\.[0-9]+", raw):
        return float(raw)
    return raw


def only(fields, names):
    return {key: value(fields[key]) for key in names if key in fields}


def historical_evidence():
    requests, adjacent = {}, []
    for lineno, line in enumerate(LOG.read_text().splitlines(), 1):
        fields = dict(re.findall(r"(?<![\w-])([a-z_]+)=([\w./-]+)", line))
        request, event = fields.get("request"), fields.get("event")
        if (event == "received" and request is not None and re.fullmatch(r"r(?:[3-9]|10|11)", request)
                and fields.get("method") == "POST" and fields.get("path") == CHAT):
            requests[request] = {"request": request, "line": lineno, "timestamp_as_logged": line[:19],
                                 "body_bytes": int(fields["body_bytes"]), "completion": None}
        elif request in requests and event == "completed":
            requests[request]["completion"] = {"line": lineno, **only(fields, COMPLETION_FIELDS)}
        elif TARGET in requests and "[cache]" in line and event in CACHE_FIELDS:
            adjacent.append({"line": lineno, "event": event, **only(fields, CACHE_FIELDS[event])})
    if tuple(requests) != tuple(f"r{i}" for i in range(3, 12)):
        raise ValueError("checked-in evidence does not contain the expected Chat request sequence")
    return {"requests": list(requests.values()), "adjacent_unattributed_cache_events": adjacent}


def wire(body):
    return json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode()


def filler(size, turn):
    rows = (f"Synthetic catalog {turn} item {i:04d} records a cedar checkpoint and copper audit tag. "
            for i in range(509))
    block = "".join(rows)
    return (block * (size // len(block) + 1))[:size]


def padded(body, message, target, turn):
    gap = target - len(wire(body))
    if gap < 0:
        raise ValueError("fixture metadata exceeds the recorded body size")
    message["content"] += filler(gap, turn)
    return body


def fixture_settings():
    tool = {"type": "function", "function": {"name": "fixture_record", "parameters": {
        "type": "object", "properties": {"item": {"type": "string"}}, "required": ["item"]}}}
    return {"model": "hos-qwen4", "tools": [tool], "tool_choice": "none", "reasoning_effort": "medium",
            "temperature": 0, "seed": 0, "max_completion_tokens": 512, "stream": True,
            "stream_options": {"include_usage": True}, "return_progress": True,
            "cache_prompt": True, "cache_persist": True}


def cold_progress_request(run_id, cold_bytes):
    cold = {"role": "user", "content": f"Cold progress control {VERSION} {run_id}. "}
    return padded({**fixture_settings(), "messages": [cold], "cache_prompt": False,
                   "cache_persist": False, "max_completion_tokens": 16}, cold, cold_bytes, "cold")


def synthetic_requests(run_id, cold_bytes, control):
    observed = historical_evidence()
    history = [{"role": "system", "content": f"{VERSION} {run_id}. Synthetic scope only. Reply briefly."}]
    settings = fixture_settings()
    for row in observed["requests"]:
        turn = row["request"]
        if turn == "r3":
            item = {"role": "user", "content": "Inspect this synthetic fixture evidence. "}
            history.append(item)
        else:
            tool_id = f"call_fixture_{turn}"
            item = {"role": "tool", "tool_call_id": tool_id, "content": f"Synthetic evidence {turn}. "}
            history += [
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": tool_id, "type": "function",
                     "function": {"name": "fixture_record", "arguments": wire({"item": turn}).decode()}}]},
                item,
                {"role": "user", "content": f"Report the synthetic status for {turn}."},
            ]
        body = padded({**settings, "messages": history}, item, row["body_bytes"], turn)
        if control == "no-persist":
            body = {**body, "cache_persist": False}
        elif control == "no-reuse":
            body = {**body, "cache_prompt": False}
        yield turn, copy.deepcopy(body)

    yield "cold-progress", cold_progress_request(run_id, cold_bytes)


def validate_runtime(arm, model_rel, argv, props):
    context, speculative, disk, stall = ARMS[arm]
    required = {"--model": "/models/" + model_rel, "--served-model-name": "hos-qwen4",
                "--context": str(context), "--sessions": "1", "--think": "off",
                "--speculative": speculative, "--cache-ram-bytes": str(12 << 30)}
    if "ud-q4_k_xl-" not in model_rel.lower():
        raise ValueError("the managed runtime must use the recorded Q4 quantization")
    if disk:
        required.update({"--cache-disk": "/cache", "--cache-disk-bytes": str(disk << 30)})
    if stall:
        required["--stall-timeout-ms"] = str(stall)
    forbidden = {"--mmproj", "--cache-ram-reserve-bytes"}
    if not disk:
        forbidden.update(("--cache-disk", "--cache-disk-bytes"))
    if not stall:
        forbidden.add("--stall-timeout-ms")
    for flag, expected in required.items():
        if argv.count(flag) != 1 or argv[argv.index(flag) + 1:argv.index(flag) + 2] != [expected]:
            raise ValueError(f"managed GPU launch differs from replay arm at {flag}")
    if forbidden.intersection(argv):
        raise ValueError("managed GPU launch has an incompatible control")
    settings = props.get("default_generation_settings")
    modalities = props.get("modalities")
    if (props.get("model_alias") != "hos-qwen4" or props.get("model_path") != required["--model"]
            or type(props.get("total_slots")) is not int or props["total_slots"] != 1
            or not isinstance(settings, dict) or settings.get("n_ctx") != context
            or not isinstance(modalities, dict) or modalities.get("vision") is not False
            or not re.search(r"\b0\.41\.0\b", str(props.get("build_info", "")))):
        raise ValueError("Gufo /props does not match the pinned replay arm")


def verify_arm(arm, invocation):
    hos = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "hos"))
    try:
        hos["require_exclusive_experiment_fds"]()
    except RuntimeError as exc:
        raise ValueError("stall replay requires inherited hos experiment --exclusive leases") from exc
    profile = os.environ.get("HOS_HOST_ENV", "")
    if not Path(profile).is_absolute():
        raise ValueError("HOS_HOST_ENV must identify the absolute candidate profile")
    cmd = ["systemctl", "--user", "show", "hos-gpu.service", "--property=ActiveState,InvocationID,MainPID"]
    reply = subprocess.check_output(cmd, text=True, timeout=5)
    fields = dict(line.split("=", 1) for line in reply.splitlines() if "=" in line)
    pid = int(fields.get("MainPID", "0"))
    if fields.get("ActiveState") != "active" or fields.get("InvocationID") != invocation or pid <= 0:
        raise ValueError("the expected managed GPU invocation is not active")
    process = Path(f"/proc/{pid}")
    if os.fsencode("HOS_HOST_ENV=" + profile) not in (process / "environ").read_bytes().split(b"\0"):
        raise ValueError("managed GPU invocation was started with a different host profile")
    env = hos["host_env"]()
    ready, _ = hos["gufo_probe"]("/ready")
    status, data = hos["gufo_probe"]("/props")
    if ready != 200 or status != 200 or data is None:
        raise ValueError("managed Gufo must already be ready")
    props = json.loads(data)
    if not isinstance(props, dict):
        raise ValueError("managed Gufo /props is malformed")
    argv = [os.fsdecode(arg) for arg in (process / "cmdline").read_bytes().split(b"\0")]
    validate_runtime(arm, env["GUFO_MODEL_REL"], argv, props)
    if hos["mem_available_gib"]() < max(16, hos["mem_floor_gib"](env)):
        raise ValueError("the running replay candidate is below the HOS memory floor")
    if hos["gufo_service_epoch"]() != ("active", invocation):
        raise ValueError("managed GPU service changed during preflight")


def record_native_prefill(row, progress):
    total, cache, processed, elapsed = (progress.get(key) for key in ("total", "cache", "processed", "time_ms"))
    if (any(type(value) is not int for value in (total, cache, processed, elapsed))
            or not (0 <= cache < processed <= total <= 524288) or not 0 <= elapsed < 2**53):
        return
    previous = row["native_prefill"]
    if previous and (total != previous["total"] or cache != previous["cache"]
                     or processed <= previous["processed"] or elapsed < previous["last_ms"]):
        return
    row["native_prefill"] = {"total": total, "cache": cache, "processed": processed,
                             "first_ms": previous.get("first_ms", elapsed),
                             "last_ms": elapsed, "updates": previous.get("updates", 0) + 1}


def summarize_stream(stream, clock=time.monotonic):
    started = clock()
    row = {"complete": False, "heartbeats": 0, "prefill_updates": 0, "last_prefill_tokens": None,
           "last_progress_s": None, "first_output_s": None, "error_code": None, "timings": {}, "native_prefill": {}}
    for raw in iter(lambda: stream.readline(MAX_STREAM_LINE + 1), b""):
        if len(raw) > MAX_STREAM_LINE:
            row["error_code"] = "oversized_stream_line"
            break
        line = raw.strip()
        if not line:
            continue
        if line.startswith(b":"):
            row["heartbeats"] += 1
            continue
        if line.startswith(b"data:"):
            line = line[5:].lstrip()
        if line == b"[DONE]":
            row["complete"] = True
            break
        if not line.startswith(b"{"):
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        elapsed = round(clock() - started, 3)
        progress = event.get("prompt_progress")
        if isinstance(progress, dict):
            if row["first_output_s"] is None and event.get("error") is None:
                record_native_prefill(row, progress)
            processed = progress.get("processed")
            previous = row["last_prefill_tokens"]
            if type(processed) is int and processed >= 0 and (previous is None or processed > previous):
                row.update(last_prefill_tokens=processed, last_progress_s=elapsed)
                row["prefill_updates"] += 1
        choices = event.get("choices")
        for choice in choices if isinstance(choices, list) else ():
            delta = choice.get("delta") if isinstance(choice, dict) else None
            if isinstance(delta, dict) and any(delta.get(key) for key in ("content", "reasoning_content", "tool_calls")):
                if row["first_output_s"] is None:
                    row["first_output_s"] = elapsed
                row["last_progress_s"] = elapsed
        timings = event.get("timings")
        if isinstance(timings, dict):
            row["timings"].update({key: timings[key] for key in ("cache_n", "prompt_n", "predicted_n")
                                   if type(timings.get(key)) is int and timings[key] >= 0})
        error = event.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            row["error_code"] = code if code in ("device_lost", "context_length_exceeded", "timeout") else "other"
    row["elapsed_s"] = round(clock() - started, 3)
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out", type=Path, help="new directory for offline fixture inputs")
    mode.add_argument("--verify-arm", choices=ARMS, help="read-only preflight for an existing managed service")
    mode.add_argument("--summarize-stream", action="store_true", help="summarize native SSE from stdin")
    parser.add_argument("--invocation", help="expected active systemd invocation for --verify-arm")
    parser.add_argument("--run-id", help="same synthetic identifier across matched arms")
    parser.add_argument("--cold-bytes", type=int, default=1200000)
    parser.add_argument("--request-control", choices=("baseline", "no-persist", "no-reuse"), default="baseline")
    args = parser.parse_args(argv)
    if args.verify_arm:
        if not args.invocation or not re.fullmatch(r"[a-f0-9]{32}", args.invocation):
            parser.error("--verify-arm requires the active --invocation ID")
        try:
            verify_arm(args.verify_arm, args.invocation)
        except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            parser.exit(2, f"stall replay preflight failed: {exc}\n")
        return 0
    if args.summarize_stream:
        measurement = summarize_stream(sys.stdin.buffer)
        print(json.dumps(measurement))
        return 0 if measurement["complete"] and measurement["error_code"] is None else 1
    if not args.run_id or not re.fullmatch(r"[a-zA-Z0-9-]{1,48}", args.run_id) or not 100000 <= args.cold_bytes <= MAX_COLD_BYTES:
        parser.error("require an alphanumeric or hyphen run ID and 100000..2097152 cold request bytes")
    files = []
    args.out.mkdir(mode=0o700)
    for case, body in synthetic_requests(args.run_id, args.cold_bytes, args.request_control):
        payload = wire(body)
        filename = case + ".json"
        (args.out / filename).write_bytes(payload)
        files.append({"case": case, "path": filename, "bytes": len(payload),
                      "sha256": hashlib.sha256(payload).hexdigest()})
    report = {"fixture": VERSION, "run_id": args.run_id, "request_control": args.request_control,
              "observed": historical_evidence(), "files": files}
    (args.out / "manifest.json").write_text(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
