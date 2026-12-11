#!/usr/bin/env python3
"""Stage a small managed Q8/MTP SSD64 checkpoint restart qualification."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import runpy
import shutil
import stat
import subprocess
import time


HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts"
REPLAY = runpy.run_path(str(HERE / "gufo-stall-replay.py"))
BUDGET = runpy.run_path(str(HERE / "gufo-prefix-budget.py"))
PREFIX = BUDGET["PREFIX"]
WIRE = PREFIX["WIRE"]
MODEL = BUDGET["MODEL"]
BUILD = BUDGET["BUILD"]
GIB = 1 << 30
DISK_GIB = 64
PHASES = ("prime", "restore")
PROFILE = {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CONTEXT": "262144", "HOS_GPU_SESSIONS": "1",
           "HOS_GPU_VISION": "0", "HOS_GPU_THINK": "auto", "GUFO_SPECULATIVE": "mtp",
           "HOS_GPU_CACHE_RAM_GIB": "8", "HOS_GPU_CACHE_RAM_RESERVE_GIB": "",
           "HOS_GPU_CACHE_DISK_GIB": str(DISK_GIB), "HOS_GPU_STALL_TIMEOUT_MS": "0"}


def request(run_id):
    body = next(body for name, _, body in PREFIX["fixture_cases"](MODEL, run_id) if name == "same_session_prime")
    return PREFIX["wire"](dict(body, cache_persist=True, tool_choice="none", reasoning_effort="none", seed=309))


def model_identity(settings):
    root = Path(settings["GUFO_MODEL_DIR"])
    rel = settings["GUFO_MODEL_REL"]
    if not re.fullmatch(r"(?:[A-Za-z0-9][A-Za-z0-9_.-]*/)*[A-Za-z0-9][A-Za-z0-9_.-]*UD-Q8_K_XL-00001-of-00002\.gguf", rel):
        raise ValueError("The staged Q8 candidate must use the first pinned two-part Q8 shard")
    result = {}
    for name in (rel, rel.replace("00001-of", "00002-of")):
        path = root / name
        metadata = path.stat(follow_symlinks=False)
        if path.resolve(strict=True) != path or not stat.S_ISREG(metadata.st_mode) or metadata.st_size <= 0:
            raise ValueError("Both original Q8 shards must be local nonempty regular files")
        result[name] = [metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns]
    return result


def prepare(hos, campaign, root, run_id, floor):
    profiles = runpy.run_path(str(HERE / "gufo-speculation-pair.py"))["profiles"](campaign)
    settings = dict(profiles[campaign / "profiles/q8-mtp.env"])
    model_dir = settings["GUFO_MODEL_DIR"]
    if model_dir == '"$HOME/.local/share/hos/models"':
        model_dir = str(Path.home() / ".local/share/hos/models")
    models = Path(model_dir).resolve(strict=True)
    if (not REPLAY["PATH"].fullmatch(str(root)) or not REPLAY["PATH"].fullmatch(str(models))
            or root.is_relative_to(models) or models.is_relative_to(root)
            or not REPLAY["IMAGE"].fullmatch(settings["GUFO_IMAGE"])):
        raise ValueError("Use separate private output and model directories and a pinned Gufo image digest")
    settings.update(GUFO_MODEL_DIR=str(models), HOS_GPU_CACHE_RAM_GIB="8", HOS_GPU_CACHE_RAM_RESERVE_GIB="",
                    HOS_GPU_CACHE_DISK_GIB=str(DISK_GIB), HOS_GPU_STALL_TIMEOUT_MS="0", HOS_MEM_FLOOR_GIB=str(floor),
                    HOS_REPLAY_CACHE=str(root / "cache"))
    source = (SCRIPTS / "gpu-server").read_bytes()
    REPLAY["stage_launcher"](source.decode(), "hos-gufo-ssd-preflight")
    plan = {"run_id": run_id, "cache_cap_gib": DISK_GIB, "settings": settings,
            "launcher_sha256": BUDGET["sha"](source), "request_sha256": BUDGET["sha"](request(run_id)),
            "model_identity": model_identity(settings), "minimum_start_gib": hos["footprint_gib"]("gpu", settings) + floor}
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    BUDGET["write_json"](root / "plan.json", plan)
    return plan


def live_identity(hos, invocation, container, settings):
    service = REPLAY["service"]()
    pid = int(service.get("MainPID", "0"))
    if service.get("ActiveState") != "active" or service.get("InvocationID") != invocation or pid <= 0:
        raise RuntimeError("The expected private managed Gufo invocation changed")
    args = [os.fsdecode(arg) for arg in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")]
    required = {"--name": container, "--model": "/models/" + settings["GUFO_MODEL_REL"], "--speculative": "mtp",
                "--cache-ram-bytes": str(8 * GIB), "--cache-disk": "/cache", "--cache-disk-bytes": str(DISK_GIB * GIB)}
    if any(args.count(flag) != 1 or args[args.index(flag) + 1:args.index(flag) + 2] != [value]
           for flag, value in required.items()) or {"--cache-ram-reserve-bytes", "--mmproj"}.intersection(args):
        raise RuntimeError("The running Gufo cache flags differ from the frozen SSD64 profile")
    cache = settings["HOS_REPLAY_CACHE"]
    mounts = [re.fullmatch(re.escape(cache) + r"/([a-f0-9]{24}):/cache:Z", arg) for arg in args]
    namespaces = [match[1] for match in mounts if match]
    if len(namespaces) != 1:
        raise RuntimeError("The private SSD namespace is unverified")
    BUDGET["verify_props"](hos, settings["GUFO_MODEL_REL"])
    return namespaces[0]


def measure(port, raw, expected_prompt=None):
    peer = (PREFIX["CLIENTS"]["a"], 0)
    counted = WIRE["rendered_count"](WIRE["post"](port, WIRE["COUNT_ROUTE"], raw, 20, source_address=peer))
    if expected_prompt is not None and counted != expected_prompt:
        raise RuntimeError("Rendered input count changed after managed restart")
    started = time.monotonic()
    data = WIRE["post"](port, WIRE["CHAT_ROUTE"], raw, 30, source_address=peer)
    elapsed = round(time.monotonic() - started, 3)
    timing = PREFIX["read_native_timings"](data)
    output, usage, finish = [], None, None
    for event in WIRE["stream_events"](data):
        if isinstance(event.get("usage"), dict):
            usage = event["usage"].get("gufo")
        for choice in event.get("choices", []):
            if choice.get("finish_reason") is not None:
                finish = choice["finish_reason"]
            delta = choice.get("delta", {})
            if isinstance(delta.get("content"), str):
                output.append(delta["content"])
    answer = "".join(output)
    try:
        correct = finish == "stop" and json.loads(answer) == {"status": "ready"}
    except (ValueError, RecursionError):
        correct = False
    native = usage if isinstance(usage, dict) else {}
    hit = native.get("cache_disk_hit")
    return {**timing, "request_sha256": BUDGET["sha"](raw), "rendered_input_tokens": counted,
            "elapsed_s": elapsed, "answer_sha256": BUDGET["sha"](answer.encode()), "accepted": correct,
            "cache_disk_hit": hit if type(hit) is bool else None,
            **{key: native[key] for key in ("cache_disk_queued_bytes", "cache_restore_bytes", "cache_restore_ms")
               if type(native.get(key)) in (int, float) and math.isfinite(native[key]) and native[key] >= 0}}


def disk_usage(cache):
    files = logical = allocated = 0
    seen = set()
    for root, dirs, names in os.walk(cache):
        for name in dirs + names:
            path = Path(root) / name
            info = path.stat(follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                files += 1
                logical += info.st_size
                inode = info.st_dev, info.st_ino
                if inode not in seen:
                    allocated += info.st_blocks * 512
                    seen.add(inode)
            elif not stat.S_ISDIR(info.st_mode):
                raise RuntimeError("Unexpected object in the private SSD cache tree")
    return {"files": files, "logical_bytes": logical, "allocated_bytes": allocated, "free_bytes": shutil.disk_usage(cache).free}


def budget_events(lines):
    events = {"budget_evictions": 0, "admission_evictions": 0, "over_budget_warnings": 0,
              "published": 0, "disk_restores": 0, "persistence_incomplete": 0}
    for line in lines.splitlines():
        if "schema=component-cache-v1 " not in line:
            continue
        words = set(line.split())
        events["budget_evictions"] += {"event=disk_evicted", "reason=budget"} <= words
        events["admission_evictions"] += {"event=disk_entry_evicted", "reason=admission"} <= words
        events["over_budget_warnings"] += "event=disk_over_budget" in words
        events["published"] += "event=published" in words
        events["disk_restores"] += "event=disk_restore" in words
        events["persistence_incomplete"] += "event=persistence_incomplete" in words
    return events


def native_events(invocation):
    try:
        trace = subprocess.check_output(["journalctl", "--user", "--no-pager", "-o", "cat", "-n", "256",
                                         "_SYSTEMD_INVOCATION_ID=" + invocation], text=True, timeout=10,
                                        stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return budget_events(trace) if trace.strip() else None


def score(rows, plan, floor):
    cold, warm = rows
    first, replay = cold["probe"], warm["probe"]
    prompt_tokens = first["rendered_input_tokens"]
    controls = {"distinct_service_invocations": cold["invocation"] != warm["invocation"],
                "same_private_namespace": cold["namespace"] == warm["namespace"],
                "same_counted_request": first["request_sha256"] == replay["request_sha256"] == plan["request_sha256"]
                and type(prompt_tokens) is int and prompt_tokens > 0
                and prompt_tokens == first["prompt_tokens"] == replay["rendered_input_tokens"] == replay["prompt_tokens"],
                "cold_uncached": first["cache_n"] == 0 and first["cache_disk_hit"] is not True,
                "published_payload": cold["disk_after_stop"]["files"] > 0 and cold["disk_after_stop"]["allocated_bytes"] > 0,
                "native_disk_restore": replay["cache_disk_hit"] is True and type(replay["cache_n"]) is int and replay["cache_n"] > 0,
                "answers_accepted": first["accepted"] is True and replay["accepted"] is True,
                "memory_floor_and_cleanup": all(row["released"] and row["memory"]["samples"] > 0
                    and row["memory"]["min_gib"] is not None and row["memory"]["min_gib"] >= floor for row in rows)}
    counters = [row["cache_journal"] for row in rows if row["cache_journal"] is not None]
    observed_eviction = any(row["budget_evictions"] or row["admission_evictions"] for row in counters)
    capacity = ("investigate_evicted_checkpoint_before_comparing_128_gib" if observed_eviction
                else "no_budget_eviction_observed" if len(counters) == len(rows) else "budget_eviction_unknown")
    return {"passed": all(controls.values()), "controls": controls, "cache_cap_gib": DISK_GIB,
            "memory_floor_gib": floor, "capacity_evidence": capacity, "phases": rows}


def live(hos, root):
    hos["require_exclusive_experiment_fds"]()
    plan = BUDGET["read_json"](root / "plan.json")
    source = (SCRIPTS / "gpu-server").read_bytes()
    settings, raw = plan["settings"], request(plan["run_id"])
    cache = root / "cache"
    if (BUDGET["sha"](source) != plan["launcher_sha256"] or BUDGET["sha"](raw) != plan["request_sha256"]
            or model_identity(settings) != plan["model_identity"] or settings["HOS_REPLAY_CACHE"] != str(cache)
            or not REPLAY["IMAGE"].fullmatch(settings["GUFO_IMAGE"])
            or any(settings.get(key) != value for key, value in PROFILE.items())):
        raise ValueError("The prepared profile, launcher, request or model identity changed")
    floor = hos["mem_floor_gib"](settings)
    site = hos["host_env"]()
    if floor < max(16, hos["mem_floor_gib"](site)):
        raise ValueError("Reprepare the SSD probe with the current HOS memory floor")
    if site.get("HOS_GPU_FOOTPRINT_GIB"):
        settings["HOS_GPU_FOOTPRINT_GIB"] = site["HOS_GPU_FOOTPRINT_GIB"]
    hos["assert_off"]("npu")
    if hos["shared_registry"]():
        raise RuntimeError("Qualification requires that all shared sessions have exited")
    cache.mkdir(mode=0o700, exist_ok=False)
    rows = []
    for phase in PHASES:
        scratch = root / phase
        scratch.mkdir(mode=0o700, exist_ok=False)
        container = "hos-gufo-ssd-" + BUDGET["sha"](os.fsencode(root))[:12] + "-" + phase
        hos["check_memory"]("gpu", settings)
        sampler = hos["MemSampler"](interval=0.25)
        sampler.start()
        try:
            with REPLAY["managed"](hos, scratch, source.decode(), settings, container) as invocation:
                namespace = live_identity(hos, invocation, container, settings)
                if phase == "restore" and (invocation == rows[0]["invocation"] or namespace != rows[0]["namespace"]):
                    raise RuntimeError("The restore must use the same private namespace and a new invocation")
                if hos["mem_available_gib"]() < floor:
                    raise RuntimeError("Host memory fell below the HOS floor before the SSD request")
                expected = rows[0]["probe"]["rendered_input_tokens"] if rows else None
                probe = measure(hos["PORTS"]["gpu"], raw, expected)
                if live_identity(hos, invocation, container, settings) != namespace:
                    raise RuntimeError("The private SSD namespace changed during inference")
        finally:
            memory = sampler.finish()
        final_available = hos["mem_available_gib"]()
        memory["after_stop_gib"] = final_available
        if memory["min_gib"] is not None:
            memory["min_gib"] = min(memory["min_gib"], final_available)
        row = {"phase": phase, "invocation": invocation, "namespace": namespace, "probe": probe, "memory": memory,
               "disk_after_stop": disk_usage(cache), "cache_journal": native_events(invocation),
               "released": (scratch / "released").is_file()}
        BUDGET["write_json"](root / f"{phase}.json", row)
        rows.append(row)
        if not row["released"] or memory["min_gib"] is None or memory["min_gib"] < floor:
            raise RuntimeError("The owned SSD trial did not hold the memory floor or verify cleanup")
        if phase == "prime" and not (probe["accepted"] and probe["cache_n"] == 0
                and probe["rendered_input_tokens"] == probe["prompt_tokens"]
                and row["disk_after_stop"]["allocated_bytes"] > 0):
            report = {"passed": False, "outcome": "cold_prime_or_publication_failed", "cache_cap_gib": DISK_GIB,
                      "memory_floor_gib": floor, "phases": rows}
            BUDGET["write_json"](root / "report.json", report)
            return report
    report = score(rows, plan, floor)
    BUDGET["write_json"](root / "report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--campaign", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--floor-gib", type=int, default=16)
    args = parser.parse_args()
    root = args.root.resolve()
    hos = runpy.run_path(str(SCRIPTS / "hos"))
    if args.action == "prepare":
        if (args.campaign is None or not args.run_id or not re.fullmatch(r"[A-Za-z0-9-]{1,48}", args.run_id)
                or args.floor_gib < 16):
            parser.error("prepare needs the frozen campaign, a synthetic run ID and a floor of at least 16 GiB")
        campaign = args.campaign.resolve(strict=True)
        if campaign.is_relative_to(root) or root.is_relative_to(campaign):
            parser.error("Use a private SSD run directory separate from the frozen campaign")
        result = prepare(hos, campaign, root, args.run_id, args.floor_gib)
    else:
        result = live(hos, root)
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if result.get("passed", True) else 1


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
