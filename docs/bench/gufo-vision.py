#!/usr/bin/env python3
"""Score public HOS visual fixtures against a reserved, already-ready managed Gufo service."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
from http.client import HTTPConnection, HTTPException
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import threading
import time


HERE = Path(__file__).resolve().parent
MODEL = "hos-qwen4"
GUFO = ("127.0.0.1", 18080)
ROUTE = "/v1/chat/completions"
PROJECTOR_SHA256 = "db3ccef727493272bd338ca87a3e186caaf5fe442118de1c561f7e07ac15a70e"
IMAGES = {
    "dashboard": ("6cc54d64c4ccd1966bc0162d94bce571e30b319e23244bce727f6c4fdfe458cf", (960, 540)),
    "routing": ("fd16a615113a921c144284ff5fd974c1b2e8826b723388b5a154fa89dab94b1f", (960, 540)),
    "latency": ("89337871e1fc0f739c541108ce916477e29f1f3588a1183ab8d15f578853ce74", (960, 600)),
}
CASES = {
    "text": ((), "For this text-only control set status to the exact string route-ok.", {"status": "route-ok"}),
    "screenshot": (("dashboard",), "Read the exact run receipt as receipt. Give the number of active slots as "
                   "active, the number of queued requests as queued, and the backend status as status.",
                   {"receipt": "HOS-VS-27", "active": 1, "queued": 3, "status": "READY"}),
    "diagram": (("routing",), "Follow the arrows. Give the label immediately after OpenCode as first_hop, the "
                "label whose outgoing arrow directly enters SSD Cache as cache_upstream, and the inactive "
                "lane's label as inactive.", {"first_hop": "Gateway", "cache_upstream": "Gufo", "inactive": "NPU"}),
    "plot": (("latency",), "Read Cold as cold_ms, Warm as warm_ms, and subtract Warm from Cold as savings_ms. "
             "Use integer milliseconds.", {"cold_ms": 900, "warm_ms": 300, "savings_ms": 600}),
    "mixed": (("dashboard", "latency"), "Read the receipt and queued requests from the dashboard as receipt "
              "and queued, and compute Cold minus Mixed from the chart as mixed_savings_ms. The order of the "
              "images can vary.", {"receipt": "HOS-VS-27", "queued": 3, "mixed_savings_ms": 300}),
}
SAMPLING = {"reasoning_effort": "high", "temperature": 1.0, "top_p": 0.95, "top_k": 20,
            "max_completion_tokens": 2048, "stream": False, "response_format": {"type": "json_object"}}


def load_images():
    parts = {}
    for name, (digest, dimensions) in IMAGES.items():
        path = HERE / "vision-fixtures" / (name + ".png")
        with path.open("rb") as stream:
            raw = stream.read((64 << 10) + 1)
        if (len(raw) > 64 << 10 or not raw.startswith(b"\x89PNG\r\n\x1a\n")
                or hashlib.sha256(raw).hexdigest() != digest or struct.unpack(">II", raw[16:24]) != dimensions):
            raise ValueError(f"fixture image failed its digest or dimension check: {name}")
        parts[name] = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(raw).decode()}}
    return parts


def request(name, images, index):
    image_names, question, expected = CASES[name]
    if index % 2:
        image_names = tuple(reversed(image_names))
    prompt = (question + " Only use the provided evidence. Return one JSON object with exactly these keys: "
              + ", ".join(expected) + ". Use label capitalization as shown, integers without units, and null if unknown.")
    content = [{"type": "text", "text": prompt}, *(images[key] for key in image_names)] if image_names else prompt
    return {"model": MODEL, "messages": [{"role": "user", "content": content}], "seed": 41731 + index, **SAMPLING}


def score(text, expected):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate key")
        return result

    try:
        answer = json.loads(text, object_pairs_hook=unique) if isinstance(text, str) and len(text) <= 4096 else None
    except (ValueError, RecursionError):
        answer = None
    valid = isinstance(answer, dict) and answer.keys() == expected.keys()
    checks = {key: bool(valid and type(answer[key]) is type(value) and answer[key] == value)
              for key, value in expected.items()}
    return {"format_valid": valid, "facts": checks, "earned": sum(checks.values()), "possible": len(expected)}


def score_response(name, reply):
    choices = reply.get("choices") if isinstance(reply, dict) and reply.get("error") is None else None
    choice = choices[0] if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict) else {}
    message = choice.get("message")
    answer = message.get("content") if isinstance(message, dict) and choice.get("finish_reason") == "stop" else None
    result = score(answer, CASES[name][2])
    usage = reply.get("usage", {}) if isinstance(reply, dict) else {}
    usage = usage if isinstance(usage, dict) else {}
    for key in ("prompt_tokens", "completion_tokens"):
        value = usage.get(key)
        result[key] = value if type(value) is int and value >= 0 else None
    return result


def load_hos():
    loader = importlib.machinery.SourceFileLoader("hos_vision_bench", str(HERE.parents[1] / "scripts/hos"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def validate_props(props, context, slots, model_path):
    if not isinstance(props, dict):
        raise ValueError("invalid managed Gufo properties")
    settings, modalities = props.get("default_generation_settings"), props.get("modalities")
    if (props.get("model_alias") != MODEL or props.get("model_path") != model_path
            or type(props.get("total_slots")) is not int or props["total_slots"] != slots
            or not isinstance(settings, dict) or type(settings.get("n_ctx")) is not int or settings["n_ctx"] != context
            or not isinstance(modalities, dict) or modalities.get("vision") is not True
            or not re.search(r"\b0\.41\.0\b", str(props.get("build_info", "")))):
        raise ValueError("running Gufo properties do not match the pinned Q8 vision candidate")


def validate_launch(argv, speculative, projector):
    for flag, value in ((b"--speculative", speculative.encode()), (b"--mmproj", projector.encode())):
        if argv.count(flag) != 1 or argv[argv.index(flag) + 1:argv.index(flag) + 2] != [value]:
            raise ValueError("managed GPU command does not match the configured vision and speculation profile")


def verify_candidate(hos, args):
    try:
        hos.require_exclusive_experiment_fds()
    except RuntimeError as exc:
        raise ValueError("live vision requires inherited HOS exclusive experiment leases") from exc
    profile = os.environ.get("HOS_HOST_ENV", "")
    if not Path(profile).is_absolute():
        raise ValueError("live vision requires the absolute HOS_HOST_ENV of the managed candidate")
    runtime = subprocess.check_output(["systemctl", "--user", "show", "hos-gpu.service",
                                       "--property=ActiveState,InvocationID,MainPID"], text=True, timeout=5)
    fields = dict(line.split("=", 1) for line in runtime.splitlines() if "=" in line)
    pid = int(fields.get("MainPID", "0"))
    if fields.get("ActiveState") != "active" or fields.get("InvocationID") != args.invocation or pid <= 0:
        raise ValueError("specified managed GPU service invocation is not active")
    process = Path(f"/proc/{pid}")
    if os.fsencode("HOS_HOST_ENV=" + profile) not in (process / "environ").read_bytes().split(b"\0"):
        raise ValueError("managed GPU invocation was started with a different host profile")
    env = hos.host_env()
    if (hos.gpu_quantization(env), hos.gpu_context(env), hos.gpu_sessions(env), hos.gpu_speculative(env)) != (
            "q8", args.context, args.slots, args.speculative):
        raise ValueError("private HOS profile does not match the requested Q8 arm")
    projector = hos.gpu_vision_projector(env)
    if projector is None or projector.stat().st_size != 902822144:
        raise ValueError("candidate needs the verified Qwen4 BF16 projector")
    with projector.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != PROJECTOR_SHA256:
            raise ValueError("candidate projector SHA-256 does not match the verified Qwen4 BF16 file")
    validate_launch((process / "cmdline").read_bytes().split(b"\0"), args.speculative,
                    "/models/" + env["GUFO_MMPROJ_REL"])
    ready, _ = hos.gufo_probe("/ready")
    status, data = hos.gufo_probe("/props")
    if ready != 200 or status != 200 or data is None:
        raise ValueError("managed Gufo must already be ready on the native loopback route")
    validate_props(json.loads(data), args.context, args.slots, "/models/" + env["GUFO_MODEL_REL"])
    return max(16, hos.mem_floor_gib(env))


def post(payload, timeout=90):
    encoded = json.dumps(payload).encode()
    if len(encoded) > 256 << 10:
        raise ValueError("request exceeds the visual fixture bound")
    with closing(HTTPConnection(*GUFO, timeout=timeout)) as conn:
        conn.connect()
        sock = conn.sock
        expired = threading.Event()

        def abort():
            expired.set()
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        clock = threading.Timer(timeout, abort)
        clock.daemon = True
        clock.start()
        try:
            conn.request("POST", ROUTE, body=encoded, headers={"Content-Type": "application/json"})
            with conn.getresponse() as res:
                body = res.read((256 << 10) + 1) if res.status == 200 else b""
                if expired.is_set():
                    raise TimeoutError("visual request exceeded its deadline")
                if res.status != 200 or len(body) > 256 << 10:
                    return res.status, None
                return res.status, json.loads(body)
        finally:
            clock.cancel()


def run(hos, args, images, floor):
    readings = [hos.mem_available_gib()]
    done = threading.Event()
    sample_failed = threading.Event()

    def sample():
        try:
            while not done.wait(0.25):
                readings.append(hos.mem_available_gib())
        except (OSError, ValueError, RuntimeError):
            sample_failed.set()

    def attempt(name, index):
        if hos.gufo_service_epoch() != ("active", args.invocation) or sample_failed.is_set() or min(readings) < floor:
            raise RuntimeError("candidate or HOS memory floor check failed")
        t0 = time.monotonic()
        try:
            status, reply = post(request(name, images, index))
            error = None if status == 200 and reply is not None else "invalid_http_response"
        except (OSError, HTTPException, ValueError, RecursionError):
            status, reply, error = None, None, "transport_or_decode_error"
        return {"case": name, "round": index + 1, "status": status, "error": error,
                "wall_seconds": round(time.monotonic() - t0, 3), **score_response(name, reply)}

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    try:
        results = []
        for index in range(args.rounds):
            results.extend(attempt(name, index) for name in ("screenshot", "diagram", "plot"))
            if args.slots == 2:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(attempt, name, index) for name in ("text", "mixed")]
                    results.extend(future.result() for future in futures)
            else:
                results.extend(attempt(name, index) for name in ("text", "mixed"))
    finally:
        done.set()
        sampler.join()
    readings.append(hos.mem_available_gib())
    if hos.gufo_service_epoch() != ("active", args.invocation):
        raise RuntimeError("managed GPU service changed during the fixture")
    passed = not sample_failed.is_set() and min(readings) >= floor and all(
        result["error"] is None and result["earned"] == result["possible"] for result in results)
    return {"executed": True, "passed": passed, "invocation": args.invocation, "context": args.context,
            "slots": args.slots, "speculative": args.speculative, "minimum_host_mem_available_gib": min(readings),
            "memory_floor_gib": floor, "memory_sampling_failed": sample_failed.is_set(), "results": results}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="use the already-reserved managed candidate")
    parser.add_argument("--invocation", help="active systemd InvocationID, required for --live")
    parser.add_argument("--context", type=int, choices=(262144, 524288), default=262144)
    parser.add_argument("--slots", type=int, choices=(1, 2), default=1)
    parser.add_argument("--speculative", choices=("dflash2", "mtp"), default="dflash2")
    parser.add_argument("--rounds", type=int, choices=range(1, 5), default=2)
    args = parser.parse_args(argv)
    if args.live != bool(args.invocation) or (args.invocation and not re.fullmatch(r"[a-f0-9]{32}", args.invocation)):
        parser.error("--live requires the already-running managed service --invocation")
    images = load_images()
    if args.live:
        hos = load_hos()
        result = run(hos, args, images, verify_candidate(hos, args))
    else:
        result = {"executed": False, "cases": {name: case[2] for name, case in CASES.items()}}
    print(json.dumps({"images": IMAGES, "sampling": SAMPLING, **result}, indent=2))
    return 0 if result.get("passed", True) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"vision fixture: {exc}", file=sys.stderr)
        raise SystemExit(2)
