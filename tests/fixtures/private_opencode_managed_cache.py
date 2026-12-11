#!/usr/bin/env python3
"""Check two private native OpenCode sessions against managed gateway cache receipts."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import uuid

from native_opencode_readiness import fixture_env
from private_hos_managed_q8_gateway import metric_boundary, require
from private_opencode_prefill import listen
from private_opencode_session_wire import DIGEST_FIELD, MODEL, ROUTE, turn


ROOT = Path(__file__).resolve().parents[2]
BUILD = "opencode v2.5.1"
ORDER = ("A", "B", "A", "B")
Q8_ORDER = ("A", "B") * 8
Q8_CONTEXT = 262144
Q8_PROMPT_MIN = 32000
Q8_PROMPT_MAX = 65000
SESSION_HEADERS = ("x-opencode-session", "x-opencode-session-id", "x-session-affinity", "x-session-id")
WARM = "Return only the private session marker from the first user message."


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


def receipt_rows(path, boundary):
    expected, offset = boundary
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        require(expected is None, "gateway metric file disappeared")
        return []
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        current = (info.st_dev, info.st_ino)
        require(stat.S_ISREG(info.st_mode) and expected in (None, current)
                and 0 <= info.st_size - offset <= 65536, "gateway receipt boundary changed or exceeds its private window")
        stream.seek(offset)
        raw = stream.read(info.st_size - offset)
    result = []
    for line in raw.split(b"\n")[:-1]:
        row = json.loads(line)
        require(isinstance(row, dict), "malformed gateway metric receipt")
        if row.get("backend") == "gpu" and row.get("source") == "agent":
            result.append({key: row.get(key) for key in (DIGEST_FIELD, "status", "prompt_tokens", "cached_tokens")})
    return result


def inspect_receipts(receipts, turns, native=None):
    q8 = native is not None
    expected_order = Q8_ORDER if q8 else ORDER
    require(len(receipts) == len(turns) == len(expected_order),
            "expected exactly sixteen private GPU agent metric receipts" if q8
            else "expected exactly four private GPU agent metric receipts")
    if q8:
        require(len(native) == len(turns), "expected one native stream per OpenCode turn")
    summaries = []
    for ordinal, (row, (label, session, read)) in enumerate(zip(receipts, turns, strict=True)):
        require(row.get(DIGEST_FIELD) == digest(session.encode("ascii")) and row.get("status") == 200,
                "installed gateway receipt does not match the exact native session and success status")
        cached, prompt = row.get("cached_tokens"), row.get("prompt_tokens")
        require(type(prompt) is int and prompt > 0 and type(read) is int and read >= 0
                and (cached is None or (type(cached) is int and 0 <= cached <= prompt)), "invalid private cache token receipt")
        require(read == 0 or read == cached or (q8 and cached is None),
                "positive OpenCode cache count disagrees with the gateway receipt")
        summary = {"session": label, "turn": 1 + ordinal // 2, "reply_exact": True,
                   "prompt_tokens": prompt, "cached_tokens": cached,
                   "cache_receipt": "missing" if cached is None else "measured",
                   "native_cache_read": read}
        if q8:
            stream = native[ordinal]
            require(label == expected_order[ordinal] and stream[DIGEST_FIELD] == row[DIGEST_FIELD]
                    and stream["prompt_tokens"] == prompt and Q8_PROMPT_MIN <= prompt <= Q8_PROMPT_MAX,
                    "native stream identity or measured prompt depth differs")
            native_cache = stream["gufo_cache_tokens"]
            require(native_cache is None or cached is None or native_cache == cached,
                    "Gufo cache count disagrees with the gateway receipt")
            progress = stream["prefill"]
            if progress is not None:
                require(progress["prompt_tokens"] == prompt and (cached is None or progress["cached_tokens"] == cached),
                        "native prefill counts disagree with terminal usage")
            cache_ok = (cached is not None and cached == native_cache == read
                        and (cached == 0 if ordinal < 2 else cached * 100 >= 95 * prompt))
            prefill_ok = ordinal >= 2 or (progress is not None and progress["advances"] >= 2)
            summary.update(gufo_cache_tokens=native_cache, prefill=progress, cache_passed=cache_ok, prefill_passed=prefill_ok)
        summaries.append(summary)
    warm = [row["cached_tokens"] for row in summaries[2:]]
    outcome = ("warm_reuse_measured" if any(value is not None and value > 0 for value in warm)
               else "warm_receipt_missing" if None in warm else "warm_reuse_zero")
    result = {"attribution_passed": True, "cache_use_outcome": outcome, "turns": summaries}
    if q8:
        result["sustained_passed"] = all(row["cache_passed"] and row["prefill_passed"] for row in summaries)
    return result


def measure(opencode, root, port, metrics, sample, nonce, *, native=None):
    q8 = native is not None
    env = fixture_env(root, port)
    config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    config["model"], config["small_model"] = "hos-gpu/worker", "hos-gpu/worker"
    provider = config["providers"].pop("fixture")
    config["providers"]["hos-gpu"] = provider
    provider["models"] = {"worker": {**provider["models"]["worker"], "modelID": MODEL,
                                    "limit": {"context": Q8_CONTEXT if q8 else 131072, "output": 128},
                                    "body": {"reasoning_effort": "none", "temperature": 0, "max_completion_tokens": 32,
                                             "cache_prompt": True, "cache_persist": False}}}
    if q8:
        provider["models"]["worker"]["body"]["return_progress"] = True
    config["policies"][-1]["resource"] = "hos-gpu"
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
    checkout = root / "checkout"
    checkout.mkdir(mode=0o700)
    version = subprocess.check_output([opencode, "--version"], env=env, text=True, timeout=5).strip()
    require(version == BUILD, "requires installed OpenCode 2.5.1")
    boundary = metric_boundary(metrics)
    sessions, result = {}, []

    def available():
        row = sample()
        if q8:
            require(row.get("active", 0) <= 1 and row.get("pending", 0) == 0 and row.get("processing", 0) <= 1,
                    "unexpected shared traffic during the serialized Q8 benchmark")
        value = row["memory"]
        require(16 <= value < float("inf"), "sampled available memory fell below the 16 GiB pilot floor")
        return value

    minimum_memory = available()
    order = Q8_ORDER if q8 else ORDER
    deadline = time.monotonic() + 180
    for label in order:
        marker = f"HOS-CACHE-{label}-{nonce}"
        prior = sessions.get(label)
        prompt = WARM
        if prior is None:
            records = f" {label.lower()} ! 9" * 12500 if q8 else "\n".join(
                f"Record {i}: meadow archive folded canvas slate." for i in range(230))
            prompt = f"Remember this session marker {marker}.\n{records}\nReturn only the exact session marker."
        try:
            if q8:
                remaining = deadline - time.monotonic()
                require(remaining > 0, "Q8 turn batch exceeded the 180-second generation budget")
                with ThreadPoolExecutor(max_workers=1) as pool:
                    job = pool.submit(turn, opencode, checkout, env, prior, prompt=prompt, reply=marker,
                                      timeout=min(remaining, 55))
                    while not job.done():
                        minimum_memory = min(minimum_memory, available())
                        time.sleep(.25)
                    identity, cache = job.result()
            else:
                identity, cache = turn(opencode, checkout, env, prior, prompt=prompt, reply=marker, timeout=35)
        except subprocess.SubprocessError as exc:
            raise RuntimeError(f"private OpenCode {label} turn did not complete") from exc
        require(re.fullmatch(r"ses_[0-9A-Za-z]{12,64}", identity) is not None
                and (identity == prior if prior else identity not in sessions.values()), "native OpenCode session identity changed")
        sessions[label] = identity
        result.append((label, identity, cache))
        minimum_memory = min(minimum_memory, available())
    deadline = time.monotonic() + 3
    rows = receipt_rows(metrics, boundary)
    while len(rows) < len(result) and time.monotonic() < deadline:
        time.sleep(0.05)
        rows = receipt_rows(metrics, boundary)
    return {"opencode": version, "minimum_sampled_available_gib": minimum_memory, **inspect_receipts(rows, result, native)}


class NativeStreamRelay(BaseHTTPRequestHandler):
    """Forward one bounded private turn at a time and retain only numeric stream evidence."""

    def log_message(self, *_):
        pass

    def do_POST(self):
        size = self.headers.get("Content-Length", "")
        aliases = [self.headers.get_all(key) for key in SESSION_HEADERS]
        if (self.path != ROUTE or not re.fullmatch(r"[0-9]{1,6}", size) or not 1 <= int(size) <= 256 * 1024
                or not aliases[0] or len(aliases[0]) != 1
                or not re.fullmatch(r"ses_[0-9A-Za-z]{12,64}", aliases[0][0]) or any(item != aliases[0] for item in aliases)):
            self.send_error(400)
            return
        self.connection.settimeout(55)
        body = self.rfile.read(int(size))
        request = json.loads(body)
        if (request.get("model") != MODEL or request.get("return_progress") is not True
                or request.get("stream") is not True or request.get("cache_prompt") is not True
                or request.get("cache_persist") is not False):
            self.send_error(400)
            return
        with self.server.turn_guard:
            if self.server.attempts != len(self.server.observations) or self.server.attempts >= len(Q8_ORDER):
                self.send_error(409)
                return
            self.server.attempts += 1
        headers = {"Content-Type": "application/json", **dict.fromkeys(SESSION_HEADERS, aliases[0][0])}
        parser = self.server.progress(prompt_route=ROUTE)
        deadline = time.monotonic() + 52
        total, advances, prompt, cached, terminal, generated = 0, 0, None, None, False, False
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.upstream, timeout=52)) as conn:
            conn.request("POST", ROUTE, body=body, headers=headers)
            response = conn.getresponse()
            if response.status != 200 or "text/event-stream" not in response.getheader("Content-Type", ""):
                self.send_error(502)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            while line := response.readline(32769):
                total += len(line)
                require(len(line) <= 32768 and total <= 256 * 1024 and time.monotonic() <= deadline,
                        "native evidence stream exceeded its bounds")
                if line.startswith(b"data:"):
                    raw = line[5:].strip()
                    require(not terminal, "data after the native stream terminator")
                    if raw == b"[DONE]":
                        terminal = True
                        prefill = None
                        if parser.prompt_identity is not None:
                            tokens, prefix = parser.prompt_identity
                            prefill = {"prompt_tokens": tokens, "cached_tokens": prefix, "advances": advances,
                                       "uncached_tokens": parser.prefill_tokens}
                        with self.server.turn_guard:
                            self.server.observations.append({DIGEST_FIELD: digest(aliases[0][0].encode("ascii")),
                                                             "prompt_tokens": prompt, "gufo_cache_tokens": cached, "prefill": prefill})
                    else:
                        event = json.loads(raw)
                        if not generated:
                            previous = parser.prefill_tokens
                            generated = parser.feed(line)
                            advances += parser.prefill_tokens > previous
                        if isinstance(event.get("usage"), dict):
                            require(prompt is None, "duplicate native prompt count")
                            prompt = event["usage"].get("prompt_tokens")
                        if isinstance(event.get("timings"), dict) and "cache_n" in event["timings"]:
                            value = event["timings"]["cache_n"]
                            require(type(value) is int and value >= 0 and cached in (None, value), "invalid native cache count")
                            cached = value
                self.wfile.write(line)
                self.wfile.flush()


def observe_native(stack, gateway_port):
    server = stack.enter_context(listen(NativeStreamRelay))
    server.upstream = gateway_port
    gateway = runpy.run_path(str(ROOT / "scripts/hos-gateway"))
    server.progress = gateway["SSEProgress"]
    server.observations = []
    server.attempts = 0
    server.turn_guard = threading.Lock()
    return server.server_port, server.observations


def live(opencode, profile, checksum, *, q8=False):
    require(digest(profile.read_bytes()) == checksum, "candidate profile hash differs")
    guard = runpy.run_path(str(ROOT / "docs/bench/gufo-managed-q4-sharing.py"))
    hos = runpy.run_path(str(ROOT / "scripts/hos"))
    with patch.dict(os.environ, HOS_HOST_ENV=str(profile)):
        config = hos["host_env"]()
    budget = hos["gpu_cache_ram_gib"](config)
    require(type(budget) is int and (budget == 8 if q8 else 1 <= budget <= 8) and not hos["gpu_cache_disk_gib"](config)
            and hos["gpu_cache_ram_reserve_gib"](config) is None and hos["mem_floor_gib"](config) >= 16,
            "requires fixed 8 GiB RAM for Q8 or fixed 1–8 GiB RAM for Q4, SSD checkpoints off and a 16 GiB floor")

    profile_contract, verify_gpu_process = guard["profile_contract"], guard["verify_gpu_process"]

    def pinned_profile(*args):
        selected = profile_contract(*args)
        require(digest(selected[0].read_bytes()) == checksum, "installed candidate profile changed before the trial")
        require(not q8 or selected[2] is not None, "Q8 needs an explicitly selected candidate profile")
        return selected

    def pinned_cache(gpu, invocation, process_env, argv, home, override, relative, *, context):
        verify_gpu_process(gpu, invocation, process_env, argv, home, override, relative, context=context)
        actual = [value for flag, value in zip(argv, argv[1:]) if flag == "--cache-ram-bytes"]
        require(actual == [str(budget << 30)] and not {"--cache-ram-reserve-bytes", "--cache-disk", "--cache-disk-bytes"} & set(argv),
                "running Gufo cache flags differ from the selected private trial profile")

    def private_trial(sample, _submit, nonce):
        with tempfile.TemporaryDirectory(prefix="hos-managed-cache-") as temp, ExitStack() as stack:
            port = hos["GATEWAY_PORTS"]["gpu"]
            port, native = observe_native(stack, port) if q8 else (port, None)
            return measure(opencode, Path(temp), port, hos["METRICS"], sample, nonce, native=native)

    # Keep the existing demand-start, shared-registration and idle-release checks around this private workload.
    with patch.dict(guard["live_probe"].__globals__, measure_pair=private_trial,
                    profile_contract=pinned_profile, verify_gpu_process=pinned_cache):
        result = guard["live_probe"](profile, q8_cache=q8)
    require(result["profile_sha256"] == checksum and result["gpu_released"], "verified profile or cleanup receipt differs")
    return {**result, "provider": "installed_managed_gufo", "ram_cache_gib": budget,
            "passed": result["sustained_passed"] if q8 else
            result["attribution_passed"] and result["cache_use_outcome"] == "warm_reuse_measured"}


class ScriptedGufo(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        q8 = self.server.q8
        order = Q8_ORDER if q8 else ORDER
        if self.path != ROUTE or not 1 <= length <= 128 * 1024 or self.server.turns >= len(order):
            return self.send_error(400)
        request = json.loads(self.rfile.read(length))
        users = [row["content"] for row in request["messages"] if row["role"] == "user"]
        marker = re.search(r"HOS-CACHE-[AB]-[A-F0-9]{8}", json.dumps(users[0]))
        ordinal = self.server.turns
        if (request.get("model") != MODEL or request.get("cache_prompt") is not True or request.get("cache_persist") is not False
                or marker is None or order[ordinal] != marker[0].split("-")[2]
                or len(users) != 1 + ordinal // 2 or (ordinal >= 2 and WARM not in json.dumps(users[-1]))
                or q8 and (request.get("return_progress") is not True or len(json.dumps(users[0])) < 75000)):
            return self.send_error(400)
        self.server.turns += 1
        prompt = 50000 + ordinal * 12 if q8 else 3900
        usage = {"prompt_tokens": prompt, "completion_tokens": 9, "total_tokens": prompt + 9}
        cached = (0 if ordinal < 2 else prompt - 100) if q8 else (0, 0, 3200, None)[ordinal]
        if cached is not None:
            usage["prompt_tokens_details"] = {"cached_tokens": cached}
        events = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": marker[0]}, "finish_reason": None}]},
                  {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}, {"choices": [], "usage": usage}]
        if q8:
            events[-1]["timings"] = {"cache_n": cached}
            if ordinal < 2:
                events[:0] = [{"choices": [], "prompt_progress": {"total": prompt, "cache": cached,
                               "processed": count, "time_ms": elapsed}} for elapsed, count in ((10, 1024), (20, 2048))]
        base = {"id": "chatcmpl-cache-smoke", "object": "chat.completion.chunk", "created": 1, "model": MODEL}
        body = b"".join(b"data: " + json.dumps({**base, **event}).encode() + b"\n\n" for event in events) + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def scripted(opencode, *, q8=False):
    with tempfile.TemporaryDirectory(prefix="hos-private-cache-smoke-") as temp, ExitStack() as stack:
        root = Path(temp)
        gateway = runpy.run_path(str(ROOT / "scripts/hos-gateway"))
        upstream = stack.enter_context(listen(ScriptedGufo))
        upstream.turns, upstream.q8 = 0, q8
        hos = SimpleNamespace(PORTS={"gpu": upstream.server_port}, METRICS=root / "metrics.jsonl",
                              MODELS={"gpu": MODEL}, preempt_requested=lambda _: False)
        lane = gateway["Lane"](hos, "gpu")
        lane.owner_running = lambda: True
        proxy = stack.enter_context(listen(type("PrivateGateway", (gateway["Handler"],), {"lane": lane})))
        port, native = observe_native(stack, proxy.server_port) if q8 else (proxy.server_port, None)
        result = measure(opencode, root, port, hos.METRICS, lambda: {"memory": 48.0}, uuid.uuid4().hex[:8].upper(), native=native)
        if q8:
            require(upstream.turns == 16 and result["sustained_passed"] and result["turns"][-1]["prefill"] is None,
                    "the sustained private CPU fixture failed")
        else:
            require(upstream.turns == 4 and result["cache_use_outcome"] == "warm_reuse_measured"
                    and result["turns"][-1]["cache_receipt"] == "missing", "the private CPU controls did not both pass")
        return {**result, "provider": "private_scripted_sse", "passed": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--profile-sha256")
    parser.add_argument("--q8-sustained", action="store_true", help="sixteen interleaved turns on managed Q8/MTP 256K")
    parser.add_argument("--scripted", action="store_true", help="private CPU loopback proof")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not Path(args.opencode).is_absolute():
        parser.error("use the absolute installed OpenCode executable")
    if args.scripted and not args.outside_netns:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return subprocess.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run/user",
                               "--", sys.executable, "-B", str(Path(__file__).resolve()), "--opencode", args.opencode,
                               "--scripted", "--outside-netns", os.readlink("/proc/self/ns/net"),
                               *(["--q8-sustained"] if args.q8_sustained else [])],
                              timeout=200 if args.q8_sustained else 35).returncode
    if args.scripted:
        if (args.outside_netns == os.readlink("/proc/self/ns/net") or {name for _, name in socket.if_nameindex()} != {"lo"}
                or any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))):
            parser.error("the scripted proof requires private loopback and no accelerator nodes")
        result = scripted(args.opencode, q8=args.q8_sustained)
    else:
        if args.profile is None or not args.profile.is_absolute() or not re.fullmatch(r"[a-f0-9]{64}", args.profile_sha256 or ""):
            parser.error("the managed trial needs an absolute selected --profile and exact --profile-sha256")
        try:
            result = live(args.opencode, args.profile.resolve(strict=True), args.profile_sha256, q8=args.q8_sustained)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            print(f"managed cache observation failed: {exc}", file=sys.stderr)
            return 2
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
