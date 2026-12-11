#!/usr/bin/env python3
"""Verify native Q8 queueing with two resident requests and one short waiter."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parents[2]
CONTEXT = 262144
REQUEST_TIMEOUT = 120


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


def native_sampler(hos, invocation, speculative="dflash2", context=CONTEXT):
    hos["require_exclusive_experiment_fds"]()
    settings = hos["host_env"]()
    if (hos["gpu_quantization"](settings) != "q8" or hos["gpu_sessions"](settings) != 2
            or hos["gpu_context"](settings) != context or hos["gpu_speculative"](settings) != speculative
            or hos["gpu_vision"](settings)):
        raise ValueError(f"queue probe requires the managed Q8 {context // 1024}K two-slot {speculative} text profile")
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
        return {"processing": slots["processing_slots"], "pending": pending, "memory": memory}

    return sample


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--invocation", required=True, help="active managed hos-gpu.service InvocationID")
    parser.add_argument("--speculative", choices=("dflash2", "mtp"), default="dflash2", help="managed speculation mode")
    parser.add_argument("--context", type=int, choices=(CONTEXT, 524288), default=CONTEXT, help="expected context per slot")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{32}", args.invocation):
        parser.error("--invocation requires the managed service's 32-digit hexadecimal ID")
    try:
        hos = runpy.run_path(str(ROOT / "scripts" / "hos"))
        report = qualify(native_sampler(hos, args.invocation, args.speculative, args.context))
    except (OSError, ValueError, RuntimeError, http.client.HTTPException, KeyError, IndexError, subprocess.SubprocessError) as exc:
        print(f"queue qualification: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"speculative": args.speculative, "context_per_slot_tokens": args.context, **report}, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
