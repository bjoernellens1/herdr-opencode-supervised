#!/usr/bin/env python3
"""Measure the Q8 BF16 projector's host overhead under the managed HOS leases."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import runpy
import signal
import statistics
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import uuid


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
REPLAY = runpy.run_path(str(HERE / "gufo-stall-replay.py"))
VISION = runpy.run_path(str(HERE / "gufo-vision.py"))
IMAGE = ("ghcr.io/gufo-org/toolboxes/gufo-runtime@"
         "sha256:d7dd91fb093320dd655deaf8bf8a6c58ae38e383aaf5272c774ccf6a6a0a15c3")
REVISION = "06aea4c2a05a199eb053e10a14ec6ee4b858673f"
BUILD = "0.41.0 (06aea4c)"
MODEL = "UD-Q8_K_XL/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf"
PROJECTOR = "qwen4-vision/mmproj-BF16.gguf"
CONTEXT = 262144
ORDER = ((False, (0, 1)), (True, (0, 1, 2, 3)), (False, (2, 3)))
COUNTERS = ("ttft_samples", "ttft_seconds_sum", "cached_prompt_tokens_total")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def private_profile(models, cache, vision, host, floor):
    return {
        "GUFO_IMAGE": IMAGE, "GUFO_MODEL_DIR": str(models), "GUFO_MODEL_REL": MODEL,
        "HOS_GPU_QUANTIZATION": "q8", "GUFO_SPECULATIVE": "mtp",
        "HOS_GPU_CONTEXT": str(CONTEXT), "HOS_GPU_SESSIONS": "1", "HOS_GPU_THINK": "auto",
        "HOS_GPU_VISION": str(int(vision)), "GUFO_MMPROJ_REL": PROJECTOR if vision else "",
        "HOS_GPU_CACHE_RAM_GIB": "0", "HOS_GPU_CACHE_RAM_RESERVE_GIB": "",
        "HOS_GPU_CACHE_DISK_GIB": "0", "HOS_GPU_STALL_TIMEOUT_MS": "300000",
        "HOS_MEM_FLOOR_GIB": str(floor), "HOS_GPU_FOOTPRINT_GIB": host.get("HOS_GPU_FOOTPRINT_GIB", ""),
        "HOS_REPLAY_CACHE": str(cache),
    }


def validate_candidate(props, command, vision):
    require(props.get("model_alias") == VISION["MODEL"] and props.get("model_path") == "/models/" + MODEL
            and props.get("build_info") == BUILD and type(props.get("total_slots")) is int
            and props["total_slots"] == 1 and props.get("default_generation_settings", {}).get("n_ctx") == CONTEXT
            and props.get("modalities", {}).get("vision") is vision, "unexpected managed Gufo properties")
    flags = {"--context": str(CONTEXT), "--sessions": "1", "--think": "auto",
             "--speculative": "mtp", "--cache-ram-bytes": "off"}
    if vision:
        flags["--mmproj"] = "/models/" + PROJECTOR
    require(all(command.count(flag) == 1 and command[command.index(flag) + 1:][:1] == [value]
                for flag, value in flags.items()), "unexpected managed Gufo launch arguments")
    forbidden = {"--cache-ram-reserve-bytes", "--cache-disk", "--cache-disk-bytes"}
    if not vision:
        forbidden.add("--mmproj")
    require(not forbidden.intersection(command), "unexpected projector or retained cache")


def sample_memory(hos, floor, readings):
    available = hos["mem_available_gib"]()
    require(available >= floor, "host memory crossed the configured HOS floor")
    readings.append(available)
    return available


@contextmanager
def watch_memory(hos, floor):
    readings = []
    finished = threading.Event()
    failures = []

    def monitor():
        while not finished.wait(.25):
            try:
                sample_memory(hos, floor, readings)
            except (OSError, ValueError, RuntimeError) as exc:
                failures.append(exc)
                return

    sample_memory(hos, floor, readings)
    worker = threading.Thread(target=monitor, daemon=True)
    worker.start()
    try:
        yield readings
        if failures:
            raise RuntimeError("HOS memory monitoring failed") from failures[0]
        sample_memory(hos, floor, readings)
    finally:
        finished.set()
        worker.join(timeout=2)


def metric_sample(hos, invocation):
    before = hos["gufo_service_epoch"]()
    status, body = hos["gufo_probe"]("/metrics")
    after = hos["gufo_service_epoch"]()
    require(before == after == ("active", invocation) and status == 200 and body,
            "native metrics unavailable on the owned Gufo invocation")
    values = hos["gufo_metric_totals"](body)
    require(all(values.get(key) is not None for key in COUNTERS), "native TTFT or cache metrics missing")
    return values


def text_case(images, index):
    payload = VISION["request"]("text", images, index)
    # Distinct text within each load prevents accidental reuse of the whole warm prompt.
    payload["messages"][0]["content"] = f"Control {index}. " + payload["messages"][0]["content"]
    return {**payload, "reasoning_effort": "none", "temperature": 0.0, "max_completion_tokens": 128}


def run_case(hos, invocation, name, payload, floor):
    before = metric_sample(hos, invocation)
    with watch_memory(hos, floor) as readings:
        started = time.monotonic()
        body = {**payload, "cache_prompt": False, "cache_persist": False}
        status, reply = VISION["post"](body, timeout=30)
        elapsed = time.monotonic() - started
    after = metric_sample(hos, invocation)
    score = VISION["score_response"](name, reply)
    require(status == 200 and score["format_valid"] and score["earned"] == score["possible"]
            and score["prompt_tokens"] and score["completion_tokens"], f"{name} failed its exact output gate")
    timings = reply.get("timings", {})
    phase = {key: timings.get(key) for key in ("prompt_ms", "predicted_ms")}
    require(all(type(value) in (float, int) and math.isfinite(value) and value >= 0 for value in phase.values()),
            "native prefill or decode timing missing")
    require(timings.get("cache_n") == 0 and after["cached_prompt_tokens_total"] == before["cached_prompt_tokens_total"],
            "request reused cached prompt state")
    ttft = after["ttft_seconds_sum"] - before["ttft_seconds_sum"]
    require(after["ttft_samples"] - before["ttft_samples"] == 1 and ttft > 0,
            "native TTFT could not be attributed to exactly one request")
    return {"case": name, "seed": payload["seed"], "wall_seconds": elapsed, "native_ttft_seconds": ttft,
            "min_available_gib": min(readings), **phase, **score}


def summarize(loads):
    off = {row["seed"]: row for load in loads if not load["vision"] for row in load["matched_text"]}
    on = {row["seed"]: row for load in loads if load["vision"] for row in load["matched_text"]}
    fields = ("wall_seconds", "native_ttft_seconds", "prompt_ms", "predicted_ms")
    require(off.keys() == on.keys() and len(off) == 4, "incomplete matched text results")
    for seed, row in on.items():
        require(all(row[key] == off[seed][key] for key in ("prompt_tokens", "completion_tokens")),
                "matched text token counts differ between arms")
    return {
        "matched_text_pairs": len(off),
        "matched_text_median": {key: {
            "off": statistics.median(row[key] for row in off.values()),
            "on": statistics.median(row[key] for row in on.values()),
            "paired_delta_on_minus_off": statistics.median(on[seed][key] - off[seed][key] for seed in off),
        } for key in fields},
        "ready_startup_pressure_delta_gib": loads[1]["startup_pressure_gib"] - statistics.mean(
            loads[index]["startup_pressure_gib"] for index in (0, 2)),
        "matched_text_min_available_gib": {
            "off": min(row["min_available_gib"] for row in off.values()),
            "on": min(row["min_available_gib"] for row in on.values()),
        },
    }


def host_identity(hos):
    profile = hos["CONFIG"] / "host.env"
    services = REPLAY["control"]("show", "hos-gpu.service", "hos-npu.service",
                                 "--property=Id,ActiveState,MainPID,DropInPaths")
    npu = subprocess.run(["fuser", "/dev/accel/accel0"], capture_output=True, timeout=5)
    require(npu.returncode in (0, 1) and not (npu.returncode == 1 and (npu.stdout or npu.stderr)),
            "physical NPU holders could not be enumerated")
    return {"host_profile_sha256": hashlib.sha256(profile.read_bytes()).hexdigest() if profile.is_file() else None,
            "service_state": services.splitlines(), "npu_holders": sorted(int(pid) for pid in npu.stdout.split())}


def run(output):
    hos = runpy.run_path(str(ROOT / "scripts" / "hos"))
    hos["require_exclusive_experiment_fds"]("Q8 projector overhead")
    require(not os.environ.get("HOS_HOST_ENV"), "use the installed host profile outside private benchmark arms")
    require(output.is_absolute() and REPLAY["PATH"].fullmatch(str(output))
            and output.parent.resolve(strict=True) == output.parent, "use a new absolute receipt directory")
    for backend in ("gpu", "npu"):
        hos["assert_off"](backend)
        require(not hos["shared_active"](backend), "active HOS shared session")
    physical = subprocess.run(["fuser", "/dev/kfd"], capture_output=True, timeout=5)
    require(physical.returncode == 1 and not (physical.stdout or physical.stderr), "physical GPU has unverifiable holders")
    image = subprocess.check_output(["podman", "image", "inspect", "--format",
                                     '{{.Digest}} {{index .Labels "org.gufo.engine.revision"}}', IMAGE],
                                    text=True, timeout=5).strip()
    require(image == f"{IMAGE.split('@', 1)[1]} {REVISION}", "pinned installed Gufo image differs from the benchmark")
    source = (ROOT / "scripts" / "gpu-server").read_text()
    host = hos["host_env"]()
    floor = max(16, hos["mem_floor_gib"](host))
    models = hos["model_roots"](host)[0]["gufo"].resolve(strict=True)
    for shard in (MODEL, MODEL.replace("00001-of", "00002-of")):
        path = models / shard
        require(path.resolve(strict=True) == path and path.is_file(), "both pinned local Q8 shards are required")
    with (models / PROJECTOR).open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == VISION["PROJECTOR_SHA256"],
                "BF16 projector SHA-256 does not match the reviewed file")
    images = VISION["load_images"]()
    output.mkdir(mode=0o700)
    baseline = host_identity(hos)
    REPLAY["write_json"](output / "host-before.json", baseline)
    hos_module = SimpleNamespace(gufo_probe=hos["gufo_probe"], gufo_slot_totals=hos["gufo_slot_totals"],
                                 gufo_metric_totals=hos["gufo_metric_totals"])
    suffix = uuid.uuid4().hex[:12]
    loads = []
    for block, (vision, indices) in enumerate(ORDER):
        arm = output / f"load-{block}"
        arm.mkdir(mode=0o700)
        cache = arm / "cache"
        cache.mkdir(mode=0o700)
        settings = private_profile(models, cache, vision, host, floor)
        hos["check_memory"]("gpu", settings)
        container = f"hos-gufo-projector-{suffix}-{block}"
        available = hos["mem_available_gib"]()
        started = time.monotonic()
        with watch_memory(hos, floor) as startup_readings:
            with REPLAY["managed"](hos, arm, source, settings, container) as invocation:
                ready_elapsed = time.monotonic() - started
                ready_available = sample_memory(hos, floor, startup_readings)
                ready_minimum = min(startup_readings)
                status, props = hos["gufo_probe"]("/props")
                require(status == 200 and props, "native Gufo readiness properties missing")
                command = json.loads(subprocess.check_output(
                    ["podman", "inspect", "--format", "{{json .Config.Cmd}}", container], text=True, timeout=5))
                validate_candidate(json.loads(props), command, vision)
                require(VISION["working_slot_counts"](hos_module, 1) == {"processing": 0, "queued": 0},
                        "managed slot was not idle before qualification")
                warmup = run_case(hos, invocation, "text", text_case(images, 100), floor)
                text = [run_case(hos, invocation, "text", text_case(images, index), floor) for index in indices]
                mixed = run_case(hos, invocation, "mixed", VISION["request"]("mixed", images, 0), floor) if vision else None
                require(VISION["working_slot_counts"](hos_module, 1) == {"processing": 0, "queued": 0},
                        "managed slot did not drain before cleanup")
        require((arm / "released").is_file(), "owned service release was not verified")
        entry = {"vision": vision, "invocation": invocation, "seconds_to_ready": ready_elapsed,
                 "prelaunch_available_gib": available, "ready_available_gib": ready_available,
                 "startup_min_available_gib": ready_minimum, "startup_pressure_gib": available - ready_available,
                 "warmup": warmup, "matched_text": text, "mixed_positive_check": mixed}
        REPLAY["write_json"](arm / "receipt.json", entry)
        print(f"load {block} vision={int(vision)} completed and released", flush=True)
        loads.append(entry)
    after = host_identity(hos)
    REPLAY["write_json"](output / "host-after.json", after)
    require(baseline == after, "managed services, host profile or physical NPU holders changed")
    report = {"image": IMAGE, "build": BUILD, "context": CONTEXT, "slots": 1, "speculation": "mtp",
              "projector_sha256": VISION["PROJECTOR_SHA256"], "memory_floor_gib": floor, "loads": loads,
              "all_private_invocations_released": True, "host_identity_restored": True, **summarize(loads)}
    REPLAY["write_json"](output / "verification.json", report)
    print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    signal.signal(signal.SIGTERM, REPLAY["interrupt"])
    try:
        run(args.output)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"projector overhead: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
