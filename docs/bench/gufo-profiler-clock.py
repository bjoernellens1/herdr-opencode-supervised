#!/usr/bin/env python3
"""Compare ROCprofiler CSV time to a host-monotonic synchronous HIP launch."""

import argparse
import csv
import ctypes as ct
import json
import math
import os
from pathlib import Path
import runpy
import time

NAME = "hos_clock_witness"
KERNEL = b'extern "C" __global__ void hos_clock_witness(unsigned int *dst, unsigned int tag) { *dst = tag; }'
SAMPLES = 12


def bind(library, name, *types):
    function = getattr(library, name)
    function.argtypes = types
    function.restype = ct.c_int

    def checked(*arguments):
        status = function(*arguments)
        if status:
            raise RuntimeError(f"{name} returned HIP status {status}")

    return checked


def hip_library(filename):
    paths = list(Path("/nix/store").glob(f"*-clr-10.1/lib/{filename}"))
    if len(paths) != 1:
        raise RuntimeError(f"Expected one ROCm 10.1 {filename} in the pinned profiler image")
    return ct.CDLL(str(paths[0]))


def compile_kernel(runtime):
    program = ct.c_void_p()
    pointer = ct.POINTER(ct.c_void_p)
    bind(runtime, "hiprtcCreateProgram", pointer, ct.c_char_p, ct.c_char_p, ct.c_int, ct.c_void_p, ct.c_void_p)(
        ct.byref(program), KERNEL, b"hos-clock-witness.hip", 0, None, None)
    try:
        options = (ct.c_char_p * 1)(b"--offload-arch=gfx1151")
        try:
            bind(runtime, "hiprtcCompileProgram", ct.c_void_p, ct.c_int, ct.POINTER(ct.c_char_p))(
                program, len(options), options)
        except RuntimeError as exc:
            length = ct.c_size_t()
            bind(runtime, "hiprtcGetProgramLogSize", ct.c_void_p, ct.POINTER(ct.c_size_t))(program, ct.byref(length))
            log = ct.create_string_buffer(length.value)
            bind(runtime, "hiprtcGetProgramLog", ct.c_void_p, ct.c_void_p)(program, log)
            raise RuntimeError(log.value.decode(errors="replace")) from exc
        size = ct.c_size_t()
        bind(runtime, "hiprtcGetCodeSize", ct.c_void_p, ct.POINTER(ct.c_size_t))(program, ct.byref(size))
        code = ct.create_string_buffer(size.value)
        bind(runtime, "hiprtcGetCode", ct.c_void_p, ct.c_void_p)(program, code)
        return code
    finally:
        bind(runtime, "hiprtcDestroyProgram", pointer)(ct.byref(program))


def capture_brackets(hip, kernel, device):
    launch = bind(hip, "hipModuleLaunchKernel", ct.c_void_p, *([ct.c_uint] * 7),
                  ct.c_void_p, ct.c_void_p, ct.c_void_p)
    synchronize = bind(hip, "hipDeviceSynchronize")
    read_back = bind(hip, "hipMemcpy", ct.c_void_p, ct.c_void_p, ct.c_size_t, ct.c_int)
    brackets = []
    for serial in range(SAMPLES + 1):
        value = ct.c_uint(serial + 1)
        result = ct.c_uint()
        arguments = (ct.c_void_p * 2)(ct.addressof(device), ct.addressof(value))
        begin = time.monotonic_ns()
        launch(kernel, 1, 1, 1, 1, 1, 1, 0, None, arguments, None)
        synchronize()
        end = time.monotonic_ns()
        read_back(ct.byref(result), device, ct.sizeof(result), 2)
        if result.value != value.value:
            raise RuntimeError("The HIP kernel did not write the expected result")
        brackets.append((begin, end))
    return brackets


def capture():
    if Path("/dev/accel").exists() or not Path("/dev/dri/renderD128").exists():
        raise RuntimeError("The clock witness requires the private GPU-only benchmark container")
    hip = hip_library("libamdhip64.so")
    bind(hip, "hipInit", ct.c_uint)(0)
    count = ct.c_int()
    bind(hip, "hipGetDeviceCount", ct.POINTER(ct.c_int))(ct.byref(count))
    if count.value != 1:
        raise RuntimeError("The clock witness requires exactly one visible HIP device")
    code = compile_kernel(hip_library("libhiprtc.so"))
    module, kernel, device = ct.c_void_p(), ct.c_void_p(), ct.c_void_p()
    pointer = ct.POINTER(ct.c_void_p)
    bind(hip, "hipModuleLoadData", pointer, ct.c_void_p)(ct.byref(module), code)
    try:
        bind(hip, "hipModuleGetFunction", pointer, ct.c_void_p, ct.c_char_p)(
            ct.byref(kernel), module, NAME.encode("ascii"))
        bind(hip, "hipMalloc", pointer, ct.c_size_t)(ct.byref(device), ct.sizeof(ct.c_uint))
        try:
            brackets = capture_brackets(hip, kernel, device)
        finally:
            bind(hip, "hipFree", ct.c_void_p)(device)
    finally:
        bind(hip, "hipModuleUnload", ct.c_void_p)(module)
    print(json.dumps({"pid": os.getpid(), "time_namespace": os.readlink("/proc/self/ns/time"),
                      "gpu_request_brackets_ns": brackets}))


def score(stdout, trace):
    receipt = json.loads(stdout.read_text())
    with trace.open(newline="") as stream:
        if os.fstat(stream.fileno()).st_size > 128 * 1024:
            raise RuntimeError("Unexpected calibration CSV size")
        rows = list(csv.DictReader(stream))
    if (trace.name != f"{receipt['pid']}_kernel_trace.csv"
            or any(row["Kind"] != "KERNEL_DISPATCH"
                   or row["Kernel_Name"] not in {NAME, "__amd_rocclr_copyBuffer"} for row in rows)
            or len({(row["Agent_Id"], row["Queue_Id"]) for row in rows}) != 1):
        raise RuntimeError("Unexpected kernel, process or device in the calibration CSV")
    rows.sort(key=lambda row: int(row["Dispatch_Id"]))
    if len({int(row["Dispatch_Id"]) for row in rows}) != len(rows):
        raise RuntimeError("Duplicate GPU dispatch identity in calibration CSV")
    # The independent readback can use a separate HIP runtime kernel.
    witnesses = [row for row in rows if row["Kernel_Name"] == NAME]
    brackets = receipt["gpu_request_brackets_ns"]
    if len(brackets) != len(witnesses) or len(witnesses) != SAMPLES + 1:
        raise RuntimeError("HIP dispatches and host clock brackets have different lengths")
    previous_end = 0
    for begin, end in brackets:
        if type(begin) is not int or type(end) is not int or not previous_end < begin < end:
            raise RuntimeError("Calibration launches do not have ordered host brackets")
        previous_end = end
    bounds = []
    for (begin, end), row in zip(brackets[1:], witnesses[1:], strict=True):
        started = int(row["Start_Timestamp"])
        ended = int(row["End_Timestamp"])
        if not (0 < started < ended and 0 < begin < end and end - begin <= 10_000_000):
            raise RuntimeError("Invalid HIP dispatch or host clock bracket")
        # A synchronized launch bounds the entire GPU interval in host monotonic time.
        bounds.append((begin - started, end - ended))
    lower, upper = max(pair[0] for pair in bounds), min(pair[1] for pair in bounds)
    if lower > upper or upper - lower > 2_000_000:
        raise RuntimeError(f"GPU and host clock calibration has insufficient bounds [{lower}, {upper}]")
    return {"samples": len(bounds), "min_offset_ns": lower, "max_offset_ns": upper,
            "started_ns": brackets[0][0], "ended_ns": brackets[-1][1],
            "time_namespace": receipt["time_namespace"]}


def calibration(root):
    results = []
    for arm in ("before", "after"):
        directory = root / arm
        trace, = (directory / "trace").glob("*/*_kernel_trace.csv")
        results.append(score(directory / "capture.json", trace))
    before, after = results
    expected_namespace = (root / "host-time-namespace").read_text().strip()
    if not expected_namespace or any(item["time_namespace"] != expected_namespace for item in results):
        raise RuntimeError("The calibration launches used different time namespaces")
    if max(item["min_offset_ns"] for item in results) > min(item["max_offset_ns"] for item in results):
        raise RuntimeError("GPU clock correction bounds disagree before and after the benchmark")
    # Keep the full range of the two measurements when replaying the intervening trace.
    lower = min(item["min_offset_ns"] for item in results)
    upper = max(item["max_offset_ns"] for item in results)
    if upper - lower > 2_000_000:
        raise RuntimeError("Combined GPU and host clock uncertainty exceeds the replay limit")
    return before["ended_ns"], after["started_ns"], lower, upper


def replay(args):
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    before, after, lower, upper = calibration(args.campaign)
    recorded = json.loads((args.gufo / "trace-result.json").read_text())
    if (recorded["status"] != "requests_completed" or recorded["exit_code"] != 143
            or recorded.get("forced_shutdown") or recorded["container_removed"] is not True
            or recorded["shares_host_time_namespace"] is not True):
        raise RuntimeError("Gufo replay requires a completed, same-clock trace and verified SIGTERM exit receipt")
    spans = [(row["host_monotonic_start_ns"], row["host_monotonic_end_ns"])
             for row in recorded["inference_requests"] if row["completion_tokens"] > 0]
    if not spans or any(not before <= first < last <= after for first, last in spans):
        raise RuntimeError("Successful Gufo request timing falls outside the calibration envelope")
    reader = runpy.run_path(str(scripts / "hos_rocp_activity.py"))["read_rocp_activity"]
    offset = (lower + upper) // 2
    uncertainty = max(offset - lower, upper - offset)
    dispatches = reader(args.gufo / "trace", trace_subdir=args.trace_subdir, trace_pid=args.trace_pid,
                        pci_address=args.pci, render_minor=args.render_minor,
                        created_after_ns=args.created_after_ns, clock_offset_ns=offset,
                        clock_uncertainty_ns=uncertainty)
    counts = [sum(first <= start and end <= last for start, end in dispatches) for first, last in spans]
    if not all(counts):
        raise RuntimeError("At least one successful Gufo request has no wholly contained GPU dispatch")
    result = {"scope": "offline evidence replay", "clock_offset_bounds_ns": [lower, upper],
              "clock_uncertainty_ns": uncertainty, "dispatch_count": len(dispatches),
              "dispatches_within_each_gufo_request": counts}
    if args.npu_evidence:
        evidence = json.loads(args.npu_evidence.read_text())
        samples = []
        for item in evidence["samples"]:
            contexts = {(pid, context): (completed, errors)
                        for pid, context, completed, errors in item["contexts"]}
            if len(contexts) != len(item["contexts"]):
                raise ValueError("Duplicate XDNA context in offline evidence")
            samples.append({"started": item["started"], "ended": item["ended"], "npu": contexts})
        measure = runpy.run_path(str(scripts / "hos_overlap_measure.py"))["measure_dispatch_progress"]
        gpu_spans = [(math.nextafter(first / 1e9, math.inf), math.nextafter(last / 1e9, -math.inf))
                     for first, last in spans]
        replayed = measure(samples, dispatches, gpu_spans, evidence["request_spans_s"])
        result["shared_window_candidates"] = replayed["windows"]
        result["shared_window_reason"] = replayed["reason"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)
    subcommands.add_parser("capture")
    scorer = subcommands.add_parser("score")
    scorer.add_argument("stdout", type=Path)
    scorer.add_argument("trace", type=Path)
    review = subcommands.add_parser("replay", help="review existing calibration and trace receipts")
    review.add_argument("campaign", type=Path)
    review.add_argument("gufo", type=Path)
    review.add_argument("--trace-subdir", required=True)
    review.add_argument("--trace-pid", type=int, required=True)
    review.add_argument("--pci", required=True)
    review.add_argument("--render-minor", type=int, required=True)
    review.add_argument("--created-after-ns", type=int, required=True)
    review.add_argument("--npu-evidence", type=Path)
    args = parser.parse_args()
    if args.action == "capture":
        capture()
    elif args.action == "score":
        print(json.dumps(score(args.stdout, args.trace), indent=2))
    else:
        print(json.dumps(replay(args), indent=2))


if __name__ == "__main__":
    main()
