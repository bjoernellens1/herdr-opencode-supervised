#!/usr/bin/env python3
"""Verify a bounded native Q8 queue or a cold two-slot high-occupancy pair."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import re
import runpy
import secrets
import socket
import subprocess
import sys
import threading
import time


ROOT = Path(__file__).resolve().parents[2]
CONTEXT = 262144
REQUEST_TIMEOUT = 120
HIGH_CONTEXT = 524288
HIGH_PROMPT_MIN = 390000
HIGH_PROMPT_MAX = 435000
HIGH_TARGET = 412500
HIGH_COUNT_TIMEOUT = 30
HIGH_REQUEST_TIMEOUT = 900
HIGH_MAX_BODY = 4 << 20
HIGH_MINIMUM_MEMORY = 16.0


def request(name, records):
    marker = f"HOS-QUEUE-{name.upper()}-82F9"
    filler = "".join(f"Record {i}: meadow archive folded canvas slate.\n" for i in range(records))
    body = json.dumps({
        "model": "hos-qwen4", "max_tokens": 32, "reasoning_effort": "none",
        "temperature": 0, "cache_prompt": False, "cache_persist": False,
        "messages": [{"role": "user", "content": (
            f"Verification marker: {marker}\n{filler}\nReturn only the verification marker."
        )}],
    }).encode()
    started = time.monotonic()
    conn = http.client.HTTPConnection("127.0.0.1", 18080, timeout=REQUEST_TIMEOUT)
    try:
        conn.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read(64 * 1024 + 1)
        row = {"status": response.status, "seconds": round(time.monotonic() - started, 3), "marker_exact": False}
        if response.status == 200 and len(raw) <= 64 * 1024:
            payload = json.loads(raw)
            answer = payload["choices"][0]["message"].get("content")
            row["marker_exact"] = isinstance(answer, str) and answer.strip() == marker
            row["prompt_tokens"] = payload["usage"]["prompt_tokens"]
        return row
    finally:
        conn.close()


def qualify(sample, submit=request):
    initial = sample()
    if initial["processing"] != 0 or initial["pending"] != 0:
        raise ValueError("native queue probe requires an idle backend")
    observed_queue = False
    minimum_memory = initial["memory"]
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {name: pool.submit(submit, name, 5400) for name in ("north", "south")}
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not any(job.done() for job in jobs.values()):
            current = sample()
            minimum_memory = min(minimum_memory, current["memory"])
            if current["processing"] == 2:
                jobs["waiter"] = pool.submit(submit, "waiter", 0)
                break
            time.sleep(0.1)
        while not all(job.done() for job in jobs.values()):
            current = sample()
            minimum_memory = min(minimum_memory, current["memory"])
            observed_queue |= current["processing"] == 2 and current["pending"] > 0
            time.sleep(0.1)
        results = {name: job.result() for name, job in jobs.items()}
    final = sample()
    passed = (observed_queue and len(results) == 3 and all(row["marker_exact"] for row in results.values())
              and final["processing"] == final["pending"] == 0)
    return {"passed": passed, "queued_with_two_processing": observed_queue, "results": results,
            "final_processing": final["processing"], "final_pending": final["pending"],
            "minimum_available_gib": min(minimum_memory, final["memory"])}


def high_body(name, marker, records, output):
    words = "meadow archive folded canvas slate" if name == "north" else "harbor ledger copper lantern rope"
    filler = "".join(f"Record {i}: {words}.\n" for i in range(records))
    return json.dumps({"model": "hos-qwen4", "max_completion_tokens": output, "reasoning_effort": "none",
                       "temperature": 0, "cache_prompt": False, "cache_persist": False, "stream": True,
                       "stream_options": {"include_usage": True}, "messages": [{"role": "user", "content": (
                           f"Verification marker: {marker}\n{filler}\nReturn only the verification marker."
                       )}]}, separators=(",", ":")).encode()


def prepare_high_pair(transport, sample):
    requests = {}
    nonce = secrets.token_hex(2).upper()
    for name in ("north", "south"):
        marker, records = f"HOS-OCC-{name.upper()}-{nonce}", 28000
        for _ in range(3):
            idle_sample(sample)
            payload = high_body(name, marker, records, transport["PROBE_OUTPUT"])
            try:
                reply = transport["post"](18080, transport["COUNT_ROUTE"], payload, HIGH_COUNT_TIMEOUT, max_request=HIGH_MAX_BODY)
                counted = transport["rendered_count"](reply)
            except transport["ProbeFailure"] as exc:
                raise ValueError(f"native input count for {name} failed ({exc.outcome})") from exc
            if HIGH_PROMPT_MIN <= counted <= HIGH_PROMPT_MAX:
                requests[name] = {"payload": payload, "marker": marker, "counted_prompt_tokens": counted}
                break
            if not counted:
                raise ValueError(f"native input count for {name} was empty")
            records = max(12000, min(50000, round(records * HIGH_TARGET / counted)))
        else:
            raise ValueError(f"native input count for {name} did not reach {HIGH_PROMPT_MIN}–{HIGH_PROMPT_MAX} tokens")
    return requests


def high_completion(transport, reply, marker):
    usage = transport["completion_usage"](reply)
    reuse = [usage["cached_tokens"]] if usage["cached_tokens"] is not None else []
    visible, finishes = [], []
    malformed_output = False
    for event in transport["stream_events"](reply):
        timings = event.get("timings")
        if isinstance(timings, dict) and "cache_n" in timings:
            reuse.append(transport["token_count"](timings["cache_n"]))
        for choice in event.get("choices", []):
            if not isinstance(choice, dict) or choice.get("index") != 0 or not isinstance(choice.get("delta"), dict):
                raise ValueError("unexpected native completion choice")
            delta = choice["delta"]
            text = delta.get("content")
            if isinstance(text, str):
                visible.append(text)
            malformed_output |= bool(delta.get("reasoning_content") or delta.get("tool_calls"))
            if choice.get("finish_reason") is not None:
                finishes.append(choice["finish_reason"])
    matched_reuse = reuse[0] if reuse and all(count == reuse[0] for count in reuse) else None
    return {**usage, "cached_tokens": matched_reuse,
            "marker_exact": not malformed_output and finishes == ["stop"] and "".join(visible).strip() == marker}


def submit_high(transport, case, on_connect):
    started = time.monotonic()
    try:
        raw = transport["post"](18080, transport["CHAT_ROUTE"], case["payload"], HIGH_REQUEST_TIMEOUT,
                                max_request=HIGH_MAX_BODY, on_connect=on_connect, connect_timeout=3)
        result = {"status": 200, **high_completion(transport, raw, case["marker"])}
    except transport["ProbeFailure"] as exc:
        result = {"status": exc.status, "outcome": exc.outcome}
    except (ValueError, KeyError, TypeError):
        result = {"status": 200, "outcome": "malformed_completion"}
    return {**result, "seconds": round(time.monotonic() - started, 3)}


def high_sample(sample):
    row = sample()
    if not HIGH_MINIMUM_MEMORY <= row["memory"] < float("inf"):
        raise ValueError("high-occupancy sample crossed the available-memory floor")
    return row


def idle_sample(sample):
    row = high_sample(sample)
    if row["processing"] != 0 or row["pending"] != 0:
        raise ValueError("high-occupancy pilot requires an idle backend before submission")
    return row


def qualify_high(sample, requests, submit):
    if set(requests) != {"north", "south"} or requests["north"]["marker"] == requests["south"]["marker"]:
        raise ValueError("high-occupancy pilot requires exactly two independent markers")
    initial = idle_sample(sample)
    memory = initial["memory"]
    observed_overlap = False
    peak_prompt, peak_prefilled = None, None
    guard, barrier = threading.Lock(), threading.Barrier(2)
    connections, cancelled = [], False

    def interrupt(connection):
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def connected(connection):
        with guard:
            if cancelled:
                interrupt(connection)
            else:
                connections.append(connection)

    def start(case):
        barrier.wait(5)
        return submit(case, connected)

    with ThreadPoolExecutor(max_workers=2) as pool:
        deadline = time.monotonic() + HIGH_REQUEST_TIMEOUT + 5
        jobs = {name: pool.submit(start, case) for name, case in requests.items()}
        try:
            while not all(job.done() for job in jobs.values()):
                if time.monotonic() >= deadline:
                    raise ValueError("high-occupancy pair exceeded its overall generation deadline")
                current = high_sample(sample)
                memory = min(memory, current["memory"])
                if current["processing"] == 2:
                    observed_overlap = True
                    if current.get("active_prompt_tokens") is not None:
                        peak_prompt = max(peak_prompt or 0, current["active_prompt_tokens"])
                    if current.get("active_prefilled_tokens") is not None:
                        peak_prefilled = max(peak_prefilled or 0, current["active_prefilled_tokens"])
                time.sleep(0.1)
            results = {name: {**job.result(), "counted_prompt_tokens": requests[name]["counted_prompt_tokens"]}
                       for name, job in jobs.items()}
        except BaseException:
            with guard:
                cancelled = True
                for connection in connections:
                    interrupt(connection)
            raise
    final = high_sample(sample)
    drain_deadline = time.monotonic() + 5
    while (final["processing"] or final["pending"]) and time.monotonic() < drain_deadline:
        memory = min(memory, final["memory"])
        time.sleep(0.1)
        final = high_sample(sample)
    failures = []
    if not observed_overlap:
        failures.append("no_native_two_slot_overlap")
    if any(row.get("prompt_tokens") != row["counted_prompt_tokens"]
           or not HIGH_PROMPT_MIN <= row["counted_prompt_tokens"] <= HIGH_PROMPT_MAX for row in results.values()):
        failures.append("insufficient_or_mismatched_decoder_prompt")
    if any(row.get("marker_exact") is not True for row in results.values()):
        failures.append("marker_mismatch_or_incomplete_reply")
    if any(row.get("cached_tokens") != 0 for row in results.values()):
        failures.append("cache_reuse_unverified_or_nonzero")
    if final["processing"] != 0 or final["pending"] != 0:
        failures.append("backend_not_idle")
    return {"passed": not failures, "failed_checks": failures, "two_processing_observed": observed_overlap,
            "peak_active_prompt_tokens_with_two_processing": peak_prompt,
            "peak_active_prefilled_tokens_with_two_processing": peak_prefilled, "results": results,
            "final_processing": final["processing"], "final_pending": final["pending"],
            "minimum_available_gib": min(memory, final["memory"])}


def native_sampler(hos, invocation, speculative="dflash2", context=CONTEXT, *, high_occupancy=False):
    hos["require_exclusive_experiment_fds"]()
    settings = hos["host_env"]()
    if (hos["gpu_quantization"](settings) != "q8" or hos["gpu_sessions"](settings) != 2
            or hos["gpu_context"](settings) != context or hos["gpu_speculative"](settings) != speculative
            or hos["gpu_vision"](settings)):
        raise ValueError(f"queue probe requires the managed Q8 {context // 1024}K two-slot {speculative} text profile")
    if high_occupancy and (context not in (CONTEXT, HIGH_CONTEXT) or speculative != "mtp"
                           or hos["gpu_cache_ram_gib"](settings) != 0
                           or hos["gpu_cache_disk_gib"](settings) != 0 or hos["gpu_cache_ram_reserve_gib"](settings)):
        raise ValueError("occupancy sampling requires 256K or 512K MTP with RAM and SSD checkpoints disabled")
    fixture = runpy.run_path(str(ROOT / "scripts/hos-bench-compaction"))
    fixture["verify_managed_speculation"](invocation, speculative)
    status, body = hos["gufo_probe"]("/props")
    props = json.loads(body) if status == 200 and body is not None else None
    if not isinstance(props, dict):
        raise ValueError("the loaded model does not match the candidate profile")
    fixture["validate_candidate_props"](props, context=context, sessions=2, model_path=f"/models/{settings['GUFO_MODEL_REL']}")

    def sample():
        if hos["gufo_service_epoch"]() != ("active", invocation):
            raise ValueError("managed GPU service invocation changed")
        snapshot = hos["gpu_telemetry_snapshot"]()
        slots, model = snapshot["slots"], snapshot["model"]
        memory = snapshot["mem_available_gib"]
        if (snapshot["sample_state"] != "ready" or slots["slots"] != 2
                or model["context_per_slot_tokens"] != context
                or memory is None or memory < hos["mem_floor_gib"](settings)):
            raise ValueError("sample is not from a ready two-slot candidate above the memory floor")
        pending = snapshot["gufo"]["queued_requests"]
        if pending is None or slots["processing_slots"] is None:
            raise ValueError("required native queue or slot counter is unavailable")
        return {"processing": slots["processing_slots"], "pending": pending, "memory": memory,
                **({key: slots.get(key) for key in ("active_prompt_tokens", "active_prefilled_tokens")} if high_occupancy else {})}

    return sample


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--invocation", required=True, help="active managed hos-gpu.service InvocationID")
    parser.add_argument("--speculative", choices=("dflash2", "mtp"), help="managed speculation mode")
    parser.add_argument("--context", type=int, choices=(CONTEXT, HIGH_CONTEXT), help="expected context per slot")
    parser.add_argument("--high-occupancy", action="store_true", help="run one cold Q8/MTP 512K pair with no queue waiter")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{32}", args.invocation):
        parser.error("--invocation requires the managed service's 32-digit hexadecimal ID")
    speculative = args.speculative or ("mtp" if args.high_occupancy else "dflash2")
    context = args.context or (HIGH_CONTEXT if args.high_occupancy else CONTEXT)
    if args.high_occupancy and (speculative != "mtp" or context != HIGH_CONTEXT):
        parser.error("--high-occupancy requires MTP and 524288 tokens per slot")
    try:
        hos = runpy.run_path(str(ROOT / "scripts" / "hos"))
        sample = native_sampler(hos, args.invocation, speculative, context, high_occupancy=args.high_occupancy)
        if args.high_occupancy:
            transport = runpy.run_path(str(Path(__file__).with_name("gufo-token-count.py")))
            requests = prepare_high_pair(transport, sample)
            report = qualify_high(sample, requests, lambda case, on_connect: submit_high(transport, case, on_connect))
        else:
            report = qualify(sample)
    except (OSError, ValueError, RuntimeError, http.client.HTTPException, KeyError, IndexError, subprocess.SubprocessError) as exc:
        print(f"queue qualification: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"speculative": speculative, "context_per_slot_tokens": context,
                      **({"high_occupancy": True} if args.high_occupancy else {}), **report}, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
