#!/usr/bin/env python3
"""Prepare or score one exclusive fixed versus dynamic Gufo RAM-cache pair."""

import argparse
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import threading
import time


HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts"
PREFIX = runpy.run_path(str(HERE / "gufo-prefix-reuse.py"))
MODEL = "hos-qwen4"
BUILD = "0.41.0 (06aea4c)"
ARMS = ("fixed", "dynamic")
FIXED_GIB = 8
CONTEXT = 262144


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def read_json(path):
    return json.loads(path.read_bytes())


def write_json(path, value):
    with path.open("x") as output:
        print(json.dumps(value, indent=2, allow_nan=False), file=output)


def planned_inputs(run_id):
    return [{"case": name, "client": peer, "request_sha256": sha(PREFIX["wire"](body))}
            for name, peer, body in list(PREFIX["fixture_cases"](MODEL, run_id))[:4]]


def prepare(hos, campaign, root, run_id, floor, speculative):
    source = runpy.run_path(str(HERE / "gufo-speculation-pair.py"))
    source_profiles = source["profiles"](campaign)
    profile_name = "q8-mtp.env" if speculative == "mtp" else "q8.env"
    common = dict(source_profiles[campaign / "profiles" / profile_name])
    common.pop("HOS_GPU_CACHE_RAM_GIB")
    common["HOS_MEM_FLOOR_GIB"] = str(floor)
    manifest = {"run_id": run_id, "fixture": PREFIX["FIXTURE"], "memory_floor_gib": floor,
                "speculative": common["GUFO_SPECULATIVE"],
                "input_plan": planned_inputs(run_id), "profiles": {}}
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    for arm, setting in zip(ARMS, ("HOS_GPU_CACHE_RAM_GIB", "HOS_GPU_CACHE_RAM_RESERVE_GIB"), strict=True):
        value = FIXED_GIB if arm == "fixed" else floor
        profile = dict(common, **{setting: str(value)})
        raw = "".join(f"{key}={value}\n" for key, value in profile.items()).encode()
        (root / f"{arm}.env").write_bytes(raw)
        manifest["profiles"][arm] = {"sha256": sha(raw), "setting": setting, "gib": value,
                                     "minimum_start_available_gib": hos["footprint_gib"]("gpu", profile) + floor}
    write_json(root / "pair.json", manifest)
    return manifest


def identities(report):
    return [{key: row.get(key) for key in ("case", "client", "request_sha256")} for row in report["cases"]]


def compare(root):
    manifest = read_json(root / "pair.json")
    inputs, floor = manifest["input_plan"], manifest["memory_floor_gib"]
    records = {arm: read_json(root / f"{arm}.json") for arm in ARMS}
    samples = {}
    for arm, result in records.items():
        profile, probe = manifest["profiles"][arm], result["probe"]
        memory = result["memory"]
        if (result["arm"] != arm or result["profile_sha256"] != profile["sha256"] or result["build"] != BUILD
                or not result["cleanup_verified"] or memory["minimum_required_start_gib"] < profile["minimum_start_available_gib"]
                or memory["start_gib"] < memory["minimum_required_start_gib"]
                or any(memory[key] < floor for key in ("minimum_gib", "ready_gib", "after_unload_gib"))
                or memory["samples"] < 2 or memory["error"]):
            raise ValueError(f"{arm} lacks matching admitted and cleaned-up memory evidence")
        if (probe["run_id"] != manifest["run_id"] or probe["fixture"] != manifest["fixture"] or identities(probe) != inputs
                or any(row["status"] != "measured" or type(row.get("rendered_input_tokens")) is not int
                       or row["rendered_input_tokens"] <= 0 or row["rendered_input_tokens"] != row.get("prompt_tokens")
                       for row in probe["cases"])):
            raise ValueError(f"{arm} lacks all exact rendered-count and native timing controls")
        if probe["cases"][0]["cache_n"] != 0:
            raise ValueError(f"{arm} cold bypass unexpectedly reused cached prompt tokens")
        samples[arm] = probe["cases"]
    deltas = []
    for fixed, dynamic in zip(samples["fixed"], samples["dynamic"], strict=True):
        if fixed["rendered_input_tokens"] != dynamic["rendered_input_tokens"]:
            raise ValueError("Rendered input size differs across identical requests")
        fixed_ttft, dynamic_ttft = fixed.get("native_ttft_ms"), dynamic.get("native_ttft_ms")
        deltas.append({"case": fixed["case"], "rendered_input_tokens": fixed["rendered_input_tokens"],
                       "fixed_cache_tokens": fixed["cache_n"], "dynamic_cache_tokens": dynamic["cache_n"],
                       "dynamic_minus_fixed_prefill_tokens": dynamic["prompt_n"] - fixed["prompt_n"],
                       "dynamic_minus_fixed_wall_s": round(dynamic["elapsed_s"] - fixed["elapsed_s"], 3),
                       "dynamic_minus_fixed_native_ttft_ms": (round(dynamic_ttft - fixed_ttft, 3)
                           if fixed_ttft is not None and dynamic_ttft is not None else None)})
    return {"run_id": manifest["run_id"], "memory_floor_gib": floor, "speculative": manifest["speculative"], "cases": deltas,
            "arms": {arm: {"gates": result["probe"]["gates"], "memory": result["memory"]}
                     for arm, result in records.items()}}


def lease_fds(hos):
    paths = {str(hos["STATE"] / (name + ".lock")) for backend in ("gpu", "npu")
             for name in (backend, hos["experiment_lock"](backend))}
    matched = {}
    for fd in Path("/proc/self/fd").iterdir():
        with suppress(OSError):
            target = os.readlink(fd)
            if target in paths:
                matched[target] = int(fd.name)
    if matched.keys() != paths:
        raise ValueError("Cannot forward the inherited HOS reservation to the foreground server")
    return tuple(matched.values())


def verify_props(hos, expected_model):
    status, raw = hos["gufo_probe"]("/props")
    props = json.loads(raw) if status == 200 and raw else {}
    if (props.get("build_info") != BUILD or props.get("model_alias") != MODEL
            or props.get("model_path") != f"/models/{expected_model}" or props.get("total_slots") != 1
            or props.get("default_generation_settings", {}).get("n_ctx") != CONTEXT
            or props.get("modalities", {}).get("vision") is not False):
        raise ValueError("Gufo build, model, context, slot count or vision state differs from the frozen pair")


def run_arm(hos, root, arm):
    hos["require_exclusive_experiment_fds"]()
    manifest = read_json(root / "pair.json")
    profile_path = root / f"{arm}.env"
    profile, floor = manifest["profiles"][arm], manifest["memory_floor_gib"]
    raw = profile_path.read_bytes()
    if sha(raw) != profile["sha256"]:
        raise ValueError("The staged profile changed after pair preparation")
    env = dict(line.split("=", 1) for line in raw.decode().splitlines())
    if env.get("GUFO_SPECULATIVE") != manifest["speculative"]:
        raise ValueError("The staged speculation mode differs from the frozen pair")
    host_settings = hos["host_env"]()
    if floor < max(16, hos["mem_floor_gib"](host_settings)):
        raise ValueError("Reprepare the pair with the current HOS memory floor")
    footprint = host_settings.get("HOS_GPU_FOOTPRINT_GIB")
    if footprint:
        env["HOS_GPU_FOOTPRINT_GIB"] = footprint
    for backend in ("gpu", "npu"):
        hos["assert_off"](backend)
    if hos["shared_registry"]():
        raise ValueError("Qualification requires that all shared sessions have exited")
    if arm == "fixed":
        hos["check_memory"]("gpu", env)
    minimum_start = hos["footprint_gib"]("gpu", env) + floor
    start = hos["mem_available_gib"]()
    if start < minimum_start:
        raise ValueError("The fixed model and cache plan, or dynamic model and reserve, do not fit")
    if (root / f"{arm}.json").exists():
        raise ValueError("Use a new pair directory to repeat a completed arm")
    mem = {"start_gib": start, "minimum_required_start_gib": minimum_start,
           "minimum_gib": start, "samples": 1, "error": None}
    done = threading.Event()
    command = [str(SCRIPTS / "gpu-server"), *(["--dynamic-cache-experiment"] if arm == "dynamic" else [])]
    launch_env = {key: value for key, value in os.environ.items() if not key.startswith(("HOS_GPU_", "GUFO_"))}
    launch_env["HOS_HOST_ENV"] = str(profile_path)
    if footprint:
        launch_env["HOS_GPU_FOOTPRINT_GIB"] = footprint
    with (root / f"{arm}-server.log").open("x") as log:
        server = subprocess.Popen(command, env=launch_env,
                                  stdout=log, stderr=subprocess.STDOUT, pass_fds=lease_fds(hos))

        def watch_memory():
            while not done.is_set():
                try:
                    available = hos["mem_available_gib"]()
                    mem["minimum_gib"] = min(mem["minimum_gib"], available)
                    mem["samples"] += 1
                    if available < floor:
                        raise ValueError("HOS memory floor crossed")
                except (OSError, RuntimeError, ValueError):
                    mem["error"] = "memory_floor_or_sampling_failure"
                    with suppress(ProcessLookupError):
                        server.terminate()
                    return
                done.wait(0.25)

        def still_ready():
            if mem["error"] or server.poll() is not None:
                raise RuntimeError("The owned Gufo process exited or crossed the qualification memory floor")

        watcher = threading.Thread(target=watch_memory)
        watcher.start()
        try:
            deadline = time.monotonic() + 180
            while hos["gufo_probe"]("/ready")[0] != 200:
                still_ready()
                if time.monotonic() >= deadline:
                    raise RuntimeError("Foreground Gufo did not become ready")
                time.sleep(0.25)
            still_ready()
            mem["ready_gib"] = hos["mem_available_gib"]()
            if mem["ready_gib"] < floor:
                raise RuntimeError("The ready Gufo backend crossed the qualification memory floor")
            verify_props(hos, env["GUFO_MODEL_REL"])
            probe = PREFIX["run_cases"](hos["PORTS"]["gpu"], 20, MODEL, manifest["run_id"],
                                        counted=True, core_only=True, before_request=still_ready)
            still_ready()
        finally:
            try:
                if server.poll() is None:
                    with suppress(ProcessLookupError):
                        server.terminate()
                server.wait(timeout=45)
                hos["assert_off"]("gpu")
            finally:
                done.set()
                watcher.join()
    mem["after_unload_gib"] = hos["mem_available_gib"]()
    mem["minimum_gib"] = min(mem["minimum_gib"], mem["after_unload_gib"])
    result = {"arm": arm, "build": BUILD, "profile_sha256": sha(raw), "memory": mem, "probe": probe,
              "cleanup_verified": True}
    write_json(root / f"{arm}.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run-arm", "compare"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--campaign", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--floor-gib", type=int, default=16)
    parser.add_argument("--arm", choices=ARMS)
    parser.add_argument("--speculative", choices=("mtp", "dflash2"), default="mtp", help="frozen Q8 input profile for prepare")
    args = parser.parse_args()
    root = args.root.resolve()
    if args.action == "compare":
        result = compare(root)
    else:
        hos = runpy.run_path(str(SCRIPTS / "hos"))
        if args.action == "prepare":
            if not (args.campaign and args.run_id and re.fullmatch(r"[A-Za-z0-9-]{1,48}", args.run_id)
                    and 16 <= args.floor_gib <= 1024):
                parser.error("prepare requires a frozen campaign, a synthetic run ID and a floor from 16 to 1024 GiB")
            campaign = args.campaign.resolve(strict=True)
            if root.is_relative_to(campaign) or campaign.is_relative_to(root):
                parser.error("Use a private pair directory separate from the frozen campaign")
            result = prepare(hos, campaign, root, args.run_id, args.floor_gib, args.speculative)
        else:
            if args.arm is None:
                parser.error("run-arm requires --arm")
            result = run_arm(hos, root, args.arm)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    os.umask(0o077)
    main()
