#!/usr/bin/env python3
"""Qualify two persistent native OpenCode sessions on a reserved Q8/MTP profile."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import runpy
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
VISION = runpy.run_path(str(HERE / "gufo-vision.py"))
QUEUE = runpy.run_path(str(HERE / "gufo-native-queue.py"))
WIRE = VISION["WIRE"]
MODEL, ROUTE = VISION["MODEL"], VISION["ROUTE"]
CONTEXTS, CAP = (QUEUE["CONTEXT"], QUEUE["HIGH_CONTEXT"]), 64
PROMPT_MIN, PROMPT_MAX = 100000, 160000
MAX_BODY, NATIVE_TIMEOUT = 512 << 10, 240
OPENCODE_BUILD = "opencode v2.5.1"


def cases(label, nonce):
    marker, update = f"HOS-{label}-{nonce[:8]}", f"UPD-{label}-{nonce[8:]}"
    records = " note" * 52000
    return (
        (f"Read the marker in the archive and keep it for later.\n"
         f"[archive]{records}\nArchive marker: {marker}\n{records}\n[/archive]\n"
         "Acknowledge this instruction with the single word STORED.", "STORED"),
        (f"Save this new revision code: {update}\nKeep the archive marker unchanged. "
         "Reply with the original archive marker alone. Do not output the revision code yet.", marker),
        ("Retrieve the original archive marker and the last revision code. "
         "Reply with both exact values separated by one space, marker first. No additional text.", f"{marker} {update}"),
    )


def request(cases_so_far):
    history = [{"role": role, "content": text} for prompt, answer in cases_so_far
               for role, text in (("user", prompt), ("assistant", answer))]
    return {"model": MODEL, "reasoning_effort": "none", "temperature": 0,
            "max_completion_tokens": CAP, "cache_prompt": False, "cache_persist": False,
            "messages": history[:-1]}


def validate_history(body, expected):
    VISION["validate_chat"](body, expected)
    if body.get("cache_prompt") is not False or body.get("cache_persist") is not False:
        raise ValueError("unexpected cache settings")
    history = [row for row in body["messages"] if row["role"] in ("user", "assistant")]
    if [row["role"] for row in history] != [row["role"] for row in expected["messages"]]:
        raise ValueError("the persisted session history was shortened or reordered")
    for observed, wanted in zip(history, expected["messages"], strict=True):
        parts, images = VISION["user_parts"](observed["content"])
        if images or parts != [wanted["content"]]:
            raise ValueError("the persisted session history differs")


def native_receipt(data, counted, expected):
    receipt = {"completion_tokens": None, "finish_reason": None, "counted_prompt_tokens": counted}
    reply_sha = VISION["native_terminal"](data, CAP, receipt)
    cache_counts = []
    for event in WIRE.stream_events(data):
        usage = event.get("usage", {})
        details = usage.get("prompt_tokens_details", {}) if usage is not None else {}
        timings = event.get("timings", {})
        for fields, key in ((details, "cached_tokens"), (timings, "cache_n")):
            if key in fields:
                cache_counts.append(WIRE.token_count(fields[key]))
    if not cache_counts or any(cache_counts):
        raise ValueError("native cache reuse is nonzero or unmeasured")
    if receipt["finish_reason"] != "stop":
        raise ValueError(f"native finish reason {receipt['finish_reason']!r} after {receipt['completion_tokens']} generated tokens")
    if receipt["prompt_tokens"] != counted:
        raise ValueError(f"native prompt usage {receipt['prompt_tokens']} differs from count {counted}")
    if reply_sha != hashlib.sha256(expected.encode()).hexdigest():
        raise ValueError("native reply differs from the exact expected reply")
    return {**receipt, "cached_tokens": 0, "reply_exact": True}


class Relay(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        state = self.server
        with state.lock:
            state.attempts += 1
            if state.attempts != 1:
                return self.send_error(400)
        started = time.monotonic()
        try:
            if self.path != ROUTE:
                raise ValueError("unexpected OpenCode route")
            self.connection.settimeout(10)
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError("request body exceeds fixture bound")
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("incomplete OpenCode request")
            validate_history(WIRE.decode(body), state.expected)
            counted = WIRE.rendered_count(WIRE.post(state.upstream, WIRE.COUNT_ROUTE, body, 20, max_request=MAX_BODY))
            if not PROMPT_MIN <= counted <= PROMPT_MAX:
                raise ValueError("native count outside the 100,000–160,000 token working window")
            data = WIRE.post(state.upstream, ROUTE, body, NATIVE_TIMEOUT, max_request=MAX_BODY,
                             on_connect=state.track, connect_timeout=3)
            state.receipt = {**native_receipt(data, counted, state.answer), "request_bytes": length,
                             "seconds": round(time.monotonic() - started, 3)}
        except (OSError, ValueError, TypeError, KeyError, AttributeError, WIRE.ProbeFailure) as exc:
            state.error = exc.outcome if isinstance(exc, WIRE.ProbeFailure) else str(exc)
            return self.send_error(400)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class TurnRelay(ThreadingHTTPServer):
    def __init__(self, port, expected, answer):
        self.upstream, self.expected, self.answer = port, expected, answer
        self.attempts, self.receipt, self.error = 0, None, None
        self.lock, self.connection, self.cancelled = threading.Lock(), None, False
        super().__init__(("127.0.0.1", 0), Relay)

    def track(self, connection):
        with self.lock:
            if self.cancelled:
                connection.shutdown(socket.SHUT_RDWR)
            else:
                self.connection = connection

    def abort(self):
        with self.lock:
            self.cancelled = True
            if self.connection is not None:
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def client_turn(client, relay, prompt):
    config = {"model": "hos-gpu/worker", "small_model": "hos-gpu/worker", "default_agent": "text-check",
              "providers": {"hos-gpu": {"package": "@opencode/ai/providers/openai-compatible", "name": "Private HOS Gufo",
                  "settings": {"baseURL": f"http://127.0.0.1:{relay.server_port}/v1", "apiKey": "local-unused",
                               "headerTimeout": (NATIVE_TIMEOUT + 25) * 1000},
                  "models": {"worker": {"modelID": MODEL, "name": "Private HOS text qualification",
                      "capabilities": {"input": ["text"], "output": ["text"], "tools": False},
                      "limit": {"context": client.context, "output": CAP},
                      "body": {**{key: relay.expected[key] for key in ("reasoning_effort", "temperature",
                                "max_completion_tokens", "cache_prompt", "cache_persist")},
                               "stream_options": {"include_usage": True}}}}}},
              "agents": {"text-check": {"mode": "primary", "steps": 2,
                                        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}]}},
              "policies": [{"action": "provider.use", "resource": "*", "effect": "deny"},
                           {"action": "provider.use", "resource": "hos-gpu", "effect": "allow"}]}
    args = [str(client.path), "run", "--standalone", "--format", "json", "--archived", "--title", "HOS Text Qualification"]
    if client.session is not None:
        args += ["--session", client.session]
    result = subprocess.run([*args, "--"], input=prompt.encode(), cwd=client.root, capture_output=True,
                            timeout=NATIVE_TIMEOUT + 35, env={**client.env, "OPENCODE_CONFIG_CONTENT": json.dumps(config)})
    if result.returncode or relay.error or relay.attempts != 1 or not relay.receipt:
        raise ValueError(f"private OpenCode request failed ({relay.error or 'incomplete or duplicate turn'})")
    session, reply = VISION["opencode_receipt"](result.stdout, client.session)
    choice = reply["choices"][0]
    prompt_tokens = reply["usage"]["prompt_tokens"]
    if (choice["finish_reason"] != "stop" or choice["message"]["content"].strip() != relay.answer
            or prompt_tokens != relay.receipt["prompt_tokens"]):
        raise ValueError("OpenCode did not return the exact native reply and prompt receipt")
    client.session = session
    return {**relay.receipt, "opencode_prompt_tokens": prompt_tokens}


def qualify(opencode, work, upstream, sample, *, context=CONTEXTS[-1]):
    started = time.monotonic()
    clients = {}
    local_filesystem_free = shutil.disk_usage(work).free
    for label in ("A", "B"):
        root = work / label
        root.mkdir(mode=0o700)
        clients[label] = VISION["OpenCodeSession"](opencode, root, upstream, context)
    version = subprocess.check_output([opencode, "--version"], env=clients["A"].env, text=True, timeout=5).strip()
    if version != OPENCODE_BUILD:
        raise ValueError(f"qualification requires {OPENCODE_BUILD}")
    trials = {label: cases(label, secrets.token_hex(8).upper()) for label in clients}
    minimum_memory = QUEUE["idle_sample"](sample)["memory"]
    rows = []
    for index in range(3):
        with ExitStack() as stack, ThreadPoolExecutor(max_workers=2) as pool:
            relays = {}
            for label, sequence in trials.items():
                relay = stack.enter_context(TurnRelay(upstream, request(sequence[:index + 1]), sequence[index][1]))
                server = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": .02})
                server.start()
                stack.callback(server.join)
                stack.callback(relay.shutdown)
                relays[label] = relay
            jobs = {label: pool.submit(client_turn, client, relays[label], trials[label][index][0])
                    for label, client in clients.items()}
            overlap_samples, peak_pending, peak_active, peak_prefilled = 0, 0, None, None
            try:
                while not all(job.done() for job in jobs.values()):
                    for label, relay in relays.items():
                        if relay.error is not None:
                            raise ValueError(f"private OpenCode {label} turn failed ({relay.error})")
                    current = QUEUE["high_sample"](sample)
                    minimum_memory = min(minimum_memory, current["memory"])
                    peak_pending = max(peak_pending, current["pending"])
                    if current["processing"] == 2:
                        overlap_samples += 1
                        prompt = current.get("active_prompt_tokens")
                        prefilled = current.get("active_prefilled_tokens")
                        if prompt is not None:
                            peak_active = max(peak_active or 0, prompt)
                        if prefilled is not None:
                            peak_prefilled = max(peak_prefilled or 0, prefilled)
                    time.sleep(.1)
                receipts = {label: job.result() for label, job in jobs.items()}
            except BaseException:
                for relay in relays.values():
                    relay.abort()
                raise
        deadline = time.monotonic() + 5
        final = QUEUE["high_sample"](sample)
        while (final["processing"] or final["pending"]) and time.monotonic() < deadline:
            minimum_memory = min(minimum_memory, final["memory"])
            time.sleep(.1)
            final = QUEUE["high_sample"](sample)
        minimum_memory = min(minimum_memory, final["memory"])
        rows.append({"turn": index + 1, "sessions": receipts, "overlap_samples": overlap_samples,
                     "peak_pending": peak_pending, "peak_active_prompt_tokens": peak_active,
                     "peak_prefilled_tokens": peak_prefilled,
                     "final_processing": final["processing"], "final_pending": final["pending"]})
        if clients["A"].session == clients["B"].session:
            raise ValueError("native OpenCode sessions did not remain independent")
        if not overlap_samples or final["processing"] or final["pending"]:
            break
    sizes = {label: sum(path.stat().st_size for path in Path(client.env["XDG_DATA_HOME"]).rglob("*") if path.is_file())
             for label, client in clients.items()}
    return {"passed": len(rows) == 3 and all(sizes.values()) and all(
                row["overlap_samples"] and not row["final_processing"] and not row["final_pending"] for row in rows),
            "opencode": version, "context_per_slot_tokens": context, "turns": rows,
            "prompt_token_range": [PROMPT_MIN, PROMPT_MAX], "seconds": round(time.monotonic() - started, 3),
            "session_sha256": {label: hashlib.sha256(client.session.encode()).hexdigest() for label, client in clients.items()},
            "minimum_available_gib": minimum_memory, "opencode_data_bytes": sizes,
            "temporary_filesystem_free_bytes_before": local_filesystem_free,
            "temporary_filesystem_free_bytes_after": shutil.disk_usage(work).free}


def validate_cache_launch(argv):
    if (argv.count("--cache-ram-bytes") != 1 or argv[argv.index("--cache-ram-bytes") + 1:][:1] != ["off"]
            or {"--cache-ram-reserve-bytes", "--cache-disk", "--cache-disk-bytes"} & set(argv)):
        raise ValueError("managed launch must disable RAM and SSD checkpoints")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--invocation", required=True, help="active managed hos-gpu.service InvocationID")
    parser.add_argument("--opencode", type=Path, required=True, help="absolute real OpenCode executable")
    parser.add_argument("--context", type=int, choices=CONTEXTS, default=CONTEXTS[-1],
                        help="managed context per slot in tokens (default: %(default)s)")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-f0-9]{32}", args.invocation) or not args.opencode.is_absolute():
        parser.error("requires the actual managed invocation ID and an absolute OpenCode path")
    try:
        hos = runpy.run_path(str(ROOT / "scripts/hos"))
        sample = QUEUE["native_sampler"](hos, args.invocation, "mtp", args.context, high_occupancy=True)
        unit = subprocess.check_output(["systemctl", "--user", "show", "hos-gpu.service",
                                        "--property=InvocationID,MainPID"], timeout=5, text=True)
        properties = dict(line.split("=", 1) for line in unit.splitlines())
        pid = properties.get("MainPID", "0")
        if properties.get("InvocationID") != args.invocation or not pid.isdecimal() or int(pid) <= 0:
            raise ValueError("managed GPU invocation changed before cache attestation")
        validate_cache_launch(Path(f"/proc/{pid}/cmdline").read_text().split("\0"))
        with tempfile.TemporaryDirectory(prefix="hos-sustained-text-") as temp:
            report = qualify(args.opencode, Path(temp), hos["PORTS"]["gpu"], sample, context=args.context)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"sustained text qualification: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({"provider": "managed_gufo", "invocation": args.invocation,
                      "ram_checkpoint_cache": "off", "ssd_checkpoint_cache": "off", **report}, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
