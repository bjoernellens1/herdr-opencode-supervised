"""Measure high-occupancy continuation or tool use on a disposable Mac oMLX listener."""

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

CONTEXT_8K = 8192
CONTEXT_16K = 16384
QWEN4_GGUF = "Qwen4-35B-A3B-UD-IQ2_XXS"
WINDOWS = {
    CONTEXT_8K: {"archive_rows": 420, "minimum_native_prompt_tokens": 5800},
    CONTEXT_16K: {"archive_rows": 800, "minimum_native_prompt_tokens": 12000},
}
MAX_OUTPUT = 16
MAX_TOOL_OUTPUT = 96
FAILURES = (OSError, ValueError, RuntimeError, subprocess.SubprocessError, http.client.HTTPException)
MEMORY_16K = "the private 16K test requires normal memory pressure and no sampled swap growth"
TOOL_NAME = "lookup_alias"
TOOL_ARGUMENTS = {"alias": "HARBOR"}
TOOL_RECEIPT = "MINT-482"
TOOLS = [{"type": "function", "function": {
    "name": TOOL_NAME,
    "description": "Retrieve the receipt for an exact alias.",
    "parameters": {"type": "object", "properties": {"alias": {"type": "string"}},
                   "required": ["alias"], "additionalProperties": False},
}}]


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def checked_module(path, digest):
    require(path.is_file() and path.resolve(strict=True) == path
            and re.fullmatch(r"[a-f0-9]{64}", digest)
            and hashlib.sha256(path.read_bytes()).hexdigest() == digest,
            "fixture module must be a canonical file with its exact reviewed SHA-256")
    return runpy.run_path(str(path))


def ledger(archive_rows=WINDOWS[CONTEXT_8K]["archive_rows"]):
    archive = "".join(
        f"Archive {index:04d} | canvas meadow slate folded cedar river.\n"
        for index in range(archive_rows)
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


def tool_question():
    return (
        "Latest correction: ORCHARD now has current token EMBER. All other entries remain unchanged. "
        "Call lookup_alias once with the exact alias for fixture HOS-37 from the original routing index. "
        "After the tool replies, return the original ledger's current token for HOS-37 and the receipt value "
        "from the tool, in that order, separated by one space. Output only those two values."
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


def measure_turn(fixture, runtime, pins, status, connection, messages, expected, receipts, *,
                 allow_tool=False, memory_guard=None):
    _, child, _ = runtime
    probe = fixture.probe
    require(attest_runtime(fixture, status, pins) == runtime, "the native runtime changed before a turn")
    require(probe["request"](connection, "GET", "/health").get("pid") == child.pid,
            "the completion endpoint changed its exact listener")
    expect_tool = isinstance(expected, dict)
    budget = MAX_TOOL_OUTPUT if expect_tool else MAX_OUTPUT
    payload = {
        "model": fixture.model, "temperature": 0, "max_tokens": budget, "stream": False,
        "chat_template_kwargs": {"enable_thinking": False}, "messages": messages,
    }
    if allow_tool:
        payload.update(tools=TOOLS, tool_choice="auto")
    if memory_guard is not None:
        memory_guard()
    started = time.monotonic()
    reply = probe["request"](connection, "POST", "/v1/chat/completions", payload)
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
    require(isinstance(message, dict) and message.get("role") == "assistant",
            "the native completion omitted its assistant message")
    content = message.get("content")
    require(content is None or isinstance(content, str), "the native completion returned invalid assistant text")
    completion = reply.get("id")
    require(isinstance(completion, str) and re.fullmatch(r"chatcmpl-[A-Za-z0-9_-]{1,80}", completion),
            "the native completion ID is invalid")
    entry = {"completion_id": completion, "usage": counts, "wall_seconds": wall,
             "expected_reply": expected, "response": content[:256] if content is not None else None,
             "finish_reason": choice.get("finish_reason")}
    cache = usage.get("prompt_tokens_details")
    cached = cache.get("cached_tokens") if isinstance(cache, dict) else None
    if type(cached) is int and 0 <= cached <= counts["prompt_tokens"]:
        entry["cached_prompt_tokens"] = cached
    receipts.append(entry)
    require(reply.get("model") == fixture.model and reply.get("object") == "chat.completion",
            "the completion was not from the pinned chat model")
    require(counts["prompt_tokens"] >= WINDOWS[fixture.context]["minimum_native_prompt_tokens"]
            and counts["completion_tokens"] <= budget
            and counts["total_tokens"] <= fixture.context,
            "the native token usage did not reach the high-occupancy window within the approved cap")
    calls = message.get("tool_calls")
    if expect_tool:
        require(entry["finish_reason"] == "tool_calls" and not (content or "").strip()
                and message.get("function_call") is None and isinstance(calls, list) and len(calls) == 1
                and isinstance(calls[0], dict), "the endpoint did not return exactly one native tool call")
        call = calls[0]
        identity, function = call.get("id"), call.get("function")
        require(isinstance(identity, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identity)
                and call.get("type") == "function" and isinstance(function, dict)
                and function.get("name") == TOOL_NAME and isinstance(function.get("arguments"), str),
                "the native tool call identity or shape was invalid")
        raw_arguments = function["arguments"]
        entry["tool_call"] = {"id": identity, "name": TOOL_NAME, "arguments_json": raw_arguments}
        # Preserve duplicate keys until checking that there is exactly one approved argument.
        fields = json.loads(raw_arguments, object_pairs_hook=tuple)
        require(fields == tuple(expected.items()), "the native tool arguments did not match the archived routing index")
        assistant = message
    else:
        require(entry["finish_reason"] == "stop" and calls in (None, []) and message.get("function_call") is None
                and content is not None, "the endpoint did not return one completed plain-text turn")
        require(content.strip() == expected, "the high-occupancy answer did not match the independently fixed marker")
        assistant = {"role": "assistant", "content": content}
    require(probe["request"](connection, "GET", "/health").get("pid") == child.pid
            and attest_runtime(fixture, status, pins) == runtime and fixture.loaded(),
            "the exact private supervisor and loaded listener did not survive the turn")
    return assistant


def measure_history(fixture, runtime, pins, status, connection, report, *, tool_round_trip, memory_guard=None):
    turns = report["turns"]
    messages = [{"role": "user", "content": ledger(WINDOWS[fixture.context]["archive_rows"])}]
    with_seed = messages + [measure_turn(fixture, runtime, pins, status, connection, messages, "LOGGED", turns,
                                         memory_guard=memory_guard)]
    if tool_round_trip:
        requested = with_seed + [{"role": "user", "content": tool_question()}]
        assistant = measure_turn(fixture, runtime, pins, status, connection, requested, TOOL_ARGUMENTS, turns,
                                 allow_tool=True, memory_guard=memory_guard)
        receipt = {"role": "tool", "tool_call_id": assistant["tool_calls"][0]["id"], "name": TOOL_NAME,
                   "content": json.dumps({"receipt": TOOL_RECEIPT}, separators=(",", ":"))}
        report["tool_receipt"] = receipt
        measure_turn(fixture, runtime, pins, status, connection, requested + [assistant, receipt],
                     f"BRONZE {TOOL_RECEIPT}", turns, allow_tool=True, memory_guard=memory_guard)
    else:
        continued = with_seed + [{"role": "user", "content": append_question()}]
        measure_turn(fixture, runtime, pins, status, connection, continued, "BRONZE", turns, memory_guard=memory_guard)
    require(len({turn["completion_id"] for turn in turns}) == len(turns)
            and all(current["usage"]["prompt_tokens"] > previous["usage"]["prompt_tokens"]
                    for previous, current in zip(turns, turns[1:])),
            "the appended turns did not have independent native receipts and larger histories")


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


def stable_memory(samples):
    return all(row["level"] == 1 and row["swap_mib"] <= samples[0]["swap_mib"] for row in samples)


def exercise(args, lifecycle, adapter, probe, report):
    fixture = lifecycle["Fixture"](args, adapter, probe)
    larger_window = args.context_limit == CONTEXT_16K
    stop = threading.Event()
    samples = []
    errors = []

    def sample():
        try:
            while not stop.wait(0.5):
                samples.append(sample_memory())
        except FAILURES as error:
            errors.append(str(error))

    def guard_memory():
        require(not errors, "private 16K pressure monitoring failed")
        samples.append(sample_memory())
        require(stable_memory(samples), MEMORY_16K)

    monitor = None
    try:
        initial = sample_memory()
        samples.append(initial)
        require(initial["level"] == 1, "the private Mac test requires normal initial memory pressure")
        if larger_window:
            monitor = threading.Thread(target=sample, daemon=True)
            monitor.start()
        pins = fixture.prepare()
        status = fixture.cli("start")
        runtime = attest_runtime(fixture, status, pins)
        require(not fixture.loaded(), "the initial context probe must begin with the model unloaded")
        if monitor is None:
            monitor = threading.Thread(target=sample, daemon=True)
            monitor.start()
        connection = http.client.HTTPConnection("127.0.0.1", args.port, timeout=100)
        try:
            measure_history(fixture, runtime, pins, status, connection, report,
                            tool_round_trip=args.tool_round_trip or larger_window,
                            memory_guard=guard_memory if larger_window else None)
        finally:
            connection.close()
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
            elif larger_window and not stable_memory(samples):
                report["accepted"] = False
                report["memory_sample_error"] = [MEMORY_16K]
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    windows = parser.add_mutually_exclusive_group(required=True)
    windows.add_argument("--approved-private-8k-window", dest="context_limit", action="store_const", const=CONTEXT_8K)
    windows.add_argument("--approved-private-16k-window", dest="context_limit", action="store_const", const=CONTEXT_16K,
                         help="require a native tool exchange with at least 12,000 prompt tokens and normal memory")
    parser.add_argument("--tool-round-trip", action="store_true", help="run a native tool call and receipt after the ledger")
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
    require(adapter["MODEL"] == probe["MODEL"]
            and adapter["CONTEXT"] == probe["CONTEXT"] == args.context_limit,
            f"expected the pinned Qwen4 model and listener proof for the {args.context_limit}-token cap")
    if args.context_limit == CONTEXT_16K:
        require(adapter["MODEL"] == QWEN4_GGUF and all(type(module["CONTEXT"]) is int for module in (adapter, probe)),
                "the private 16K proof requires the exact pinned Qwen4 GGUF and integer caps")
    report = {"accepted": False, "cleanup": False, "turns": [], "context_limit": adapter["CONTEXT"],
              "model": adapter["MODEL"], "adapter_sha256": args.adapter_sha256, **WINDOWS[args.context_limit]}
    if args.tool_round_trip or args.context_limit == CONTEXT_16K:
        report["tool_round_trip"] = True
    if args.context_limit == CONTEXT_16K:
        report.update(lifecycle_sha256=args.lifecycle_sha256, probe_sha256=args.probe_sha256)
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
