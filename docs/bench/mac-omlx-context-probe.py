"""Measure two synthetic high-occupancy turns on a disposable Mac oMLX listener."""

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import runpy
import subprocess
import threading
import time

MIN_PROMPT_TOKENS = 5800
MAX_OUTPUT = 16
ARCHIVE_ROWS = 420
FAILURES = (OSError, ValueError, RuntimeError, subprocess.SubprocessError, http.client.HTTPException)


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def checked_module(path, digest):
    require(path.is_file() and path.resolve(strict=True) == path
            and re.fullmatch(r"[a-f0-9]{64}", digest)
            and hashlib.sha256(path.read_bytes()).hexdigest() == digest,
            "fixture module must be a canonical file with its exact reviewed SHA-256")
    return runpy.run_path(str(path))


def ledger():
    archive = "".join(
        f"Archive {index:04d} | canvas meadow slate folded cedar river.\n"
        for index in range(ARCHIVE_ROWS)
    )
    return (
        "Routing index: fixture HOS-37 uses alias HARBOR. Fixture HOS-73 uses alias ORCHARD. "
        "Only CURRENT entries are authoritative. Retain the index and token table for the next turn.\n"
        f"{archive}"
        "Token table:\n"
        "HARBOR token IVORY, SUPERSEDED.\n"
        "ORCHARD token SILVER, CURRENT.\n"
        "HARBOR token BRONZE, CURRENT.\n"
        "For this turn, reply exactly LOGGED with no other text."
    )


def append_question():
    return (
        "Latest correction: ORCHARD now has current token EMBER. "
        "All other entries remain unchanged. Which current token belongs to fixture HOS-37? "
        "Use the routing index and token table from the first turn. Reply with the token only."
    )



def attest_runtime(fixture, status, pins):
    deadline = time.monotonic() + 4
    while True:
        try:
            return fixture.runtime(status, pins)
        except ValueError as error:
            message = str(error)
            waiting = (
                message.startswith("private adapter status exited 1: Mac GPU service refused: ")
                and message.endswith(("oMLX listener process is not runnable",
                                      "Mac GPU supervisor process is not runnable"))
            )
            if not waiting or time.monotonic() >= deadline:
                raise
            time.sleep(0.2)


def measure_turn(fixture, runtime, pins, status, connection, messages, expected, receipts):
    _, child, _ = runtime
    probe = fixture.probe
    require(attest_runtime(fixture, status, pins) == runtime, "the native runtime changed before a turn")
    require(probe["request"](connection, "GET", "/health").get("pid") == child.pid,
            "the completion endpoint changed its exact listener")
    started = time.monotonic()
    reply = probe["request"](connection, "POST", "/v1/chat/completions", {
        "model": fixture.model, "temperature": 0, "max_tokens": MAX_OUTPUT, "stream": False,
        "chat_template_kwargs": {"enable_thinking": False}, "messages": messages,
    })
    wall = round(time.monotonic() - started, 3)
    usage = reply.get("usage")
    require(isinstance(usage, dict), "the endpoint did not return native usage")
    counts = {key: usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens")}
    require(all(type(value) is int and value > 0 for value in counts.values())
            and counts["total_tokens"] == counts["prompt_tokens"] + counts["completion_tokens"],
            "invalid native completion token accounting")
    choices = reply.get("choices")
    require(isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict),
            "expected one native completion choice")
    choice = choices[0]
    message = choice.get("message", {})
    require(isinstance(message, dict) and message.get("role") == "assistant"
            and isinstance(message.get("content"), str),
            "the native completion omitted its assistant text")
    content = message["content"]
    completion = reply.get("id")
    require(isinstance(completion, str) and re.fullmatch(r"chatcmpl-[A-Za-z0-9_-]{1,80}", completion),
            "the native completion ID is invalid")
    entry = {"completion_id": completion, "usage": counts, "wall_seconds": wall,
             "expected_reply": expected, "response": content[:256], "finish_reason": choice.get("finish_reason")}
    cache = usage.get("prompt_tokens_details")
    cached = cache.get("cached_tokens") if isinstance(cache, dict) else None
    if type(cached) is int and 0 <= cached <= counts["prompt_tokens"]:
        entry["cached_prompt_tokens"] = cached
    receipts.append(entry)
    require(reply.get("model") == fixture.model and reply.get("object") == "chat.completion"
            and entry["finish_reason"] == "stop" and not message.get("tool_calls") and not message.get("function_call"),
            "the endpoint did not return one completed plain-text turn from the pinned model")
    require(counts["prompt_tokens"] >= MIN_PROMPT_TOKENS and counts["completion_tokens"] <= MAX_OUTPUT
            and counts["total_tokens"] <= fixture.context,
            "the native token usage did not reach the high-occupancy window within the approved cap")
    require(content.strip() == expected, "the high-occupancy answer did not match the independently fixed marker")
    require(probe["request"](connection, "GET", "/health").get("pid") == child.pid
            and attest_runtime(fixture, status, pins) == runtime and fixture.loaded(),
            "the exact private supervisor and loaded listener did not survive the turn")
    return {"role": "assistant", "content": content}


def sample_memory():
    output = subprocess.check_output(
        ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level", "vm.swapusage"],
        env={"PATH": "/usr/bin:/bin:/usr/sbin", "LC_ALL": "C"}, stdin=subprocess.DEVNULL,
        text=True, timeout=2,
    ).splitlines()
    require(len(output) == 2, "Mac memory/swap telemetry is unavailable")
    pressure, swap = output
    used = re.search(r"used\s*=\s*([0-9.]+)([MG])", swap)
    require(pressure in {"1", "2", "4"} and used is not None, "Mac memory/swap telemetry is unavailable")
    return {"level": int(pressure), "swap_mib": float(used[1]) * (1024 if used[2] == "G" else 1)}


def exercise(args, lifecycle, adapter, probe, report):
    fixture = lifecycle["Fixture"](args, adapter, probe)
    stop = threading.Event()
    samples = []
    errors = []

    def sample():
        try:
            while not stop.wait(0.5):
                samples.append(sample_memory())
        except FAILURES as error:
            errors.append(str(error))

    monitor = None
    try:
        initial = sample_memory()
        samples.append(initial)
        require(initial["level"] == 1, "the private Mac test requires normal initial memory pressure")
        pins = fixture.prepare()
        status = fixture.cli("start")
        runtime = attest_runtime(fixture, status, pins)
        require(not fixture.loaded(), "the initial context probe must begin with the model unloaded")
        monitor = threading.Thread(target=sample, daemon=True)
        monitor.start()
        connection = http.client.HTTPConnection("127.0.0.1", args.port, timeout=100)
        try:
            messages = [{"role": "user", "content": ledger()}]
            assistant = measure_turn(fixture, runtime, pins, status, connection, messages, "LOGGED", report["turns"])
            continued = messages + [assistant, {"role": "user", "content": append_question()}]
            measure_turn(fixture, runtime, pins, status, connection, continued, "BRONZE", report["turns"])
        finally:
            connection.close()
        first, second = report["turns"]
        require(first["completion_id"] != second["completion_id"]
                and second["usage"]["prompt_tokens"] > first["usage"]["prompt_tokens"],
                "the append turn did not have an independent native receipt and a larger history")
        fixture.cli("stop")
        fixture.resources_gone(runtime)
        report["same_native_listener"] = True
        report["accepted"] = True
    except FAILURES as error:
        report["failure"] = str(error)
    finally:
        stop.set()
        if monitor is not None:
            monitor.join(timeout=3)
        try:
            fixture.rollback()
            samples.append(sample_memory())
            report["cleanup"] = True
        except FAILURES as error:
            report["accepted"] = False
            report["cleanup_error"] = str(error)
        if errors or (monitor is not None and (monitor.is_alive() or len(samples) < 3)):
            report["accepted"] = False
            report["memory_sample_error"] = errors or ["inference pressure samples are unavailable"]
        if samples:
            report["memory"] = {
                "samples": len(samples),
                "maximum_pressure_level": max(snapshot["level"] for snapshot in samples),
                "peak_swap_growth_mib": round(max(snapshot["swap_mib"] for snapshot in samples) - samples[0]["swap_mib"], 3),
            }
            if report["memory"]["maximum_pressure_level"] == 4:
                report["accepted"] = False
                report["memory_sample_error"] = ["critical pressure was observed"]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-private-8k-window", action="store_true", required=True)
    for name in ("adapter", "lifecycle", "probe"):
        parser.add_argument(f"--{name}", type=Path, required=True)
        parser.add_argument(f"--{name}-sha256", required=True)
    for name in ("image", "splash-archive", "model-dir", "draft-dir", "state", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    require(platform.system() == "Darwin" and platform.machine() == "arm64" and os.getuid() != 0,
            "the context fixture requires the logged-in Apple Silicon macOS user")
    require(1024 <= args.port <= 65535 and args.state != args.out,
            "use an unprivileged private loopback port and distinct state and evidence paths")
    lifecycle = checked_module(args.lifecycle, args.lifecycle_sha256)
    lifecycle["fresh_path"](args.state)
    lifecycle["fresh_path"](args.out)
    adapter = checked_module(args.adapter, args.adapter_sha256)
    probe = checked_module(args.probe, args.probe_sha256)
    require(adapter["MODEL"] == probe["MODEL"] and adapter["CONTEXT"] == probe["CONTEXT"] == 8192,
            "expected the pinned Qwen4 8K model and listener proof")
    report = {"accepted": False, "cleanup": False, "turns": [], "context_limit": adapter["CONTEXT"],
              "model": adapter["MODEL"], "adapter_sha256": args.adapter_sha256,
              "minimum_native_prompt_tokens": MIN_PROMPT_TOKENS, "archive_rows": ARCHIVE_ROWS}
    exercise(args, lifecycle, adapter, probe, report)
    with args.out.open("x") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    print(json.dumps(report, indent=2))
    return 0 if report["accepted"] and report["cleanup"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except FAILURES as error:
        raise SystemExit(f"Private Mac oMLX context fixture refused: {error}")
