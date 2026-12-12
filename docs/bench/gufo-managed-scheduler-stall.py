#!/usr/bin/env python3
"""Verify configured scheduler-stall expiry in one reserved managed Gufo process."""

import argparse
from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import signal
import stat
import subprocess
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
BASE = runpy.run_path(str(Path(__file__).with_name("gufo-managed-device-loss.py")))
REPLAY = BASE["REPLAY"]
HELPER = Path(__file__).with_name("gufo-scheduler-stall-helper.cpp")
IMAGE = BASE["IMAGE"]
PIE_SHA256 = "d92fa5fb474d047688f7680b560db9f147679f03a5e35f96cd8e0654ee115d07"
STALL_MS = 60000
MAX_STREAM = 1 << 20
MARKER = re.compile(rb"([1-9][0-9]*) ([1-9][0-9]*) ([1-9][0-9]*) 1e88d02\n")
require = BASE["require"]


def verify_image(metadata):
    require(metadata["Digest"] == BASE["IMAGE_DIGEST"]
            and metadata["Labels"]["org.gufo.engine.revision"] == BASE["REVISION"],
            "installed Gufo image identity differs from the qualification image")
    graph = metadata["GraphDriver"]
    require(graph["Name"] == "overlay", "the pinned Gufo PIE cannot be checked outside overlay storage")
    data = graph["Data"]
    require(data["UpperDir"] and data["LowerDir"], "the installed Gufo layer paths are unavailable")
    relative = BASE["BINARY"].lstrip("/")
    for path in (data["UpperDir"], *data["LowerDir"].split(":")):
        root = Path(path)
        require(root.is_absolute(), "invalid Gufo image layer path")
        binary = root / relative
        if not binary.exists() and not binary.is_symlink():
            continue
        require(binary.resolve(strict=True) == binary and binary.is_file(), "the pinned Gufo PIE is not a regular file")
        with binary.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == PIE_SHA256,
                    "the pinned Gufo PIE checksum changed")
        return
    raise RuntimeError("the Gufo PIE is missing from the installed image layers")


def build_helper(root):
    source = root / HELPER.name
    source.write_bytes(HELPER.read_bytes())
    library = root / "libgufo_scheduler_stall.so"
    compiler = "/usr/bin/g++"
    subprocess.run([compiler, "-std=c++20", "-Wall", "-Wextra", "-Werror", "-O2", "-fPIC", "-shared",
                    str(source), "-o", str(library), "-ldl", "-pthread"], check=True, timeout=30)
    abi = subprocess.check_output(["/usr/bin/nm", "-D", "--defined-only", str(library)], text=True, timeout=5)
    defined = [row.split()[-1] for row in abi.splitlines() if row.split()[-2] == "T"]
    require(defined == ["hipMemcpyAsync"], "stall helper exports an unexpected hook")
    return library, {"source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                     "library_sha256": hashlib.sha256(library.read_bytes()).hexdigest(), "exports": defined}


def marker(path):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and stat.S_IMODE(info.st_mode) == 0o600, "a stall receipt marker is untrusted")
            data = stream.read(129)
    except FileNotFoundError:
        return None
    if not data:
        return None
    match = MARKER.fullmatch(data)
    require(match is not None, "malformed stall marker or wrong native callsite")
    pid, tid, ns = map(int, match.groups())
    require(pid != tid, "stall marker was produced by the main thread")
    return {"pid": pid, "scheduler_tid": tid, "monotonic_ns": ns}


def wait_hold(phase, markers, invocation, hos):
    deadline = time.monotonic() + 10
    path = markers / f"{phase}.held"
    while (observed := marker(path)) is None:
        require(time.monotonic() < deadline, "the native scheduler did not hit the pinned upload")
        time.sleep(.025)
    service = REPLAY["service"](timeout=3)
    require(service["InvocationID"] == invocation and service["ActiveState"] == "active",
            "the managed Gufo invocation changed before observation")
    code, slots = hos["gufo_probe"]("/slots")
    require(code == 200 and hos["gufo_slot_totals"](slots)["processing_slots"] == 1,
            "no native slot was processing the held request")
    return observed


def post(conn, prompt, *, stream):
    body = json.loads(BASE["completion_payload"](prompt, 32, stream=stream))
    if stream:
        body["return_progress"] = True
    data = json.dumps(body).encode()
    conn.request("POST", "/v1/completions", data, {"Content-Type": "application/json"})
    return len(data)


def response_id(response):
    request_id = response.getheader("X-Request-ID")
    require(isinstance(request_id, str) and REPLAY["REQUEST_ID"].fullmatch(request_id),
            "Gufo response did not identify its native request")
    return request_id


def release_control(prompt, invocation, markers, hos):
    with closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=15)) as conn:
        (markers / "control.arm").touch(exist_ok=False)
        body_bytes = post(conn, prompt, stream=False)
        held = wait_hold("control", markers, invocation, hos)
        time.sleep(1)
        (markers / "control.release").touch(exist_ok=False)
        with conn.getresponse() as response:
            request_id = response_id(response)
            raw = response.read(65537)
            require(len(raw) <= 65536 and response.status == 200
                    and json.loads(raw)["usage"]["completion_tokens"] == 32, "released control did not finish")
        released = marker(markers / "control.released")
        require(released is not None and (released["pid"], released["scheduler_tid"]) ==
                (held["pid"], held["scheduler_tid"]) and 0.9 <= (released["monotonic_ns"] - held["monotonic_ns"]) / 1e9 < 10
                and not (markers / "control.expired").exists(), "control upload was not explicitly released on time")
    return {"request_id": request_id, "body_bytes": body_bytes, "held": held, "released": released,
            "completion_tokens": 32}


def wait_exit(invocation, held, hos, floor):
    while True:
        require(time.monotonic_ns() - held["monotonic_ns"] < 105 * 10**9,
                "managed Gufo did not exit within the stall and shutdown window")
        require(hos["mem_available_gib"]() >= floor, "the held Gufo process crossed the configured memory floor")
        current = REPLAY["service"](timeout=3)
        require(current["InvocationID"] in (invocation, "", "0" * 32),
                "a replacement Gufo invocation appeared before stall verification")
        if current["ActiveState"] == "failed":
            require((current["ExecMainCode"], current["ExecMainStatus"], current["MainPID"]) == ("1", "75", "0"),
                    "scheduler stall did not produce an ordinary process exit 75")
            return
        require(current["InvocationID"] == invocation
                and current["ActiveState"] in ("active", "deactivating"), "the owned Gufo invocation was lost")
        time.sleep(.2)


def stream_outcome(response):
    try:
        raw = response.read(MAX_STREAM + 1)
    except http.client.IncompleteRead as incomplete:
        raw = incomplete.partial
    require(len(raw) <= MAX_STREAM, "the stalled response exceeded the private stream limit")
    events = [line[5:].strip() for line in raw.splitlines() if line.startswith(b"data:")]
    for event in events:
        if not event or event == b"[DONE]":
            continue
        choices = json.loads(event).get("choices", [])
        require(not any(choice.get("text") or choice.get("reasoning_content") for choice in choices),
                "the held scheduler emitted model output")
    return {"sse_events": len(events), "stream_sent_done": b"[DONE]" in events}


def native_stall_events(journal, expected, held):
    messages = {}
    for row in journal:
        line = row.get("MESSAGE")
        if isinstance(line, str):
            # Podman and the unit log the same line with different line endings.
            messages.setdefault(line.rstrip("\r\n"), int(row["__MONOTONIC_TIMESTAMP"]))
    posts = [match.groups() for line in messages if (match := BASE["RECEIVED_POST"].search(line))]
    require(len(posts) == len(expected) and all(
        request_id == wanted["request_id"] and path == "/v1/completions"
        and ("body_bytes" not in wanted or int(size) == wanted["body_bytes"])
        for (request_id, path, size), wanted in zip(posts, expected)),
        "the invocation journal did not isolate the warm, release and held requests")
    loss = [line for line in messages if "event=device_lost remedy=" in line]
    shutdown = [line for line in messages if "event=device_lost_shutdown " in line]
    reason = f"scheduler made no progress for {STALL_MS} ms"
    require(len(loss) == len(shutdown) == 1 and loss[0].endswith("reason=" + reason)
            and "exit_status=75 timeout_s=10" in shutdown[0], "the exact native scheduler watchdog event is missing")
    expiry = (messages[loss[0]] * 1000 - held["monotonic_ns"]) / 1e9
    require(59.9 <= expiry <= 91 and 0 <= messages[shutdown[0]] - messages[loss[0]] <= 3_000_000,
            "the native timer did not expire in its configured window")
    return {"reason": reason, "scheduler_expiry_s": round(expiry, 3), "exit_status": 75}


def stalled_request(prompt, invocation, markers, hos, floor, warm, control):
    with closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=8)) as conn:
        (markers / "stall.arm").touch(exist_ok=False)
        body_bytes = post(conn, prompt, stream=True)
        with conn.getresponse() as response:
            require(response.status == 200 and
                    "text/event-stream" in response.getheader("Content-Type", "").lower(),
                    "held request did not open its native progress stream")
            request_id = response_id(response)
            held = wait_hold("stall", markers, invocation, hos)
            require((held["pid"], held["scheduler_tid"]) ==
                    (control["held"]["pid"], control["held"]["scheduler_tid"]), "the scheduler thread changed")
            wait_exit(invocation, held, hos, floor)
            stream = stream_outcome(response)
    require(not any((markers / f"stall.{name}").exists() for name in ("release", "released", "expired")),
            "the blocked HIP upload was released before the service exited")
    journal = subprocess.check_output(["journalctl", "--user", "-u", "hos-gpu.service", "--no-pager", "-o", "json",
                                       "_SYSTEMD_INVOCATION_ID=" + invocation], text=True, timeout=8)
    receipt = {"request_id": request_id, "body_bytes": body_bytes, "held": held, **stream}
    return {**receipt, **native_stall_events([json.loads(line) for line in journal.splitlines()],
                                            (warm, control, receipt), held)}


def run(output):
    hos = runpy.run_path(str(ROOT / "scripts" / "hos"))
    hos["require_exclusive_experiment_fds"]("Gufo scheduler stall qualification")
    require(not os.environ.get("HOS_HOST_ENV"), "use the installed host GPU profile")
    settings = hos["host_env"]()
    require((hos["gpu_quantization"](settings), hos["gpu_speculative"](settings), hos["gpu_context"](settings),
             hos["gpu_sessions"](settings), hos["gpu_vision"](settings)) == ("q4", "mtp", 131072, 1, False),
            "requires the installed Q4/MTP 128K single-slot profile")
    for backend in ("gpu", "npu"):
        hos["assert_off"](backend)
    gpu = subprocess.run(["fuser", "/dev/kfd"], capture_output=True, timeout=5)
    require(gpu.returncode == 1 and not (gpu.stdout or gpu.stderr), "physical GPU has unverifiable holders")
    image = subprocess.check_output(["podman", "image", "inspect", "--format", "{{json .}}", IMAGE],
                                    text=True, timeout=5)
    verify_image(json.loads(image))
    require(output.is_absolute() and REPLAY["PATH"].fullmatch(str(output))
            and output.parent.resolve(strict=True) == output.parent, "use a new absolute receipt directory")
    output.mkdir(mode=0o700)
    markers = output / "markers"
    markers.mkdir(mode=0o700)
    library, helper = build_helper(output)
    settings.update(GUFO_IMAGE=IMAGE, HOS_GPU_THINK="off", HOS_GPU_CACHE_RAM_GIB="0",
                    HOS_GPU_CACHE_RAM_RESERVE_GIB="", HOS_GPU_CACHE_DISK_GIB="0",
                    HOS_GPU_STALL_TIMEOUT_MS=str(STALL_MS), HOS_REPLAY_CACHE=str(output / "cache"))
    source = (ROOT / "scripts" / "gpu-server").read_text()
    floor = hos["mem_floor_gib"](settings)
    suffix = uuid.uuid4().hex[:12]
    first, second = output / "held", output / "replacement"
    first.mkdir(mode=0o700)
    second.mkdir(mode=0o700)
    hos["check_memory"]("gpu", settings)
    with REPLAY["managed"](hos, first, BASE["stage_fault"](source, library, markers), settings,
                           f"hos-gufo-stall-hold-{suffix}") as old:
        warm = BASE["healthy"]("Count from one to a hundred, spelling each number.", require_draft=True)
        require(hos["mem_available_gib"]() >= floor, "the held Gufo setup crossed the configured memory floor")
        control = release_control(f"Describe a lighthouse for the release control. {suffix}", old, markers, hos)
        stopped = stalled_request(f"Describe a mountain for the stall witness. {suffix}", old, markers, hos, floor,
                                  warm, control)
        REPLAY["write_json"](first / "stall-receipt.json", stopped)
    hos["check_memory"]("gpu", settings)
    with REPLAY["managed"](hos, second, source, settings, f"hos-gufo-stall-fresh-{suffix}") as new:
        require(old != new and hos["mem_available_gib"]() >= floor, "fresh service did not start as a separate safe invocation")
        recovered = BASE["healthy"]("Count backwards from one hundred to one, spelling each number.")
        require(REPLAY["service"]()["InvocationID"] == new and hos["mem_available_gib"]() >= floor,
                "fresh managed service changed or crossed the configured memory floor")
    require(all((path / "released").is_file() for path in (first, second)), "managed service release could not be verified")
    report = {"image": IMAGE, "source_revision": BASE["REVISION"], "pie_sha256": PIE_SHA256, "helper": helper,
              "configured_stall_timeout_ms": STALL_MS, "warm": warm, "release_control": control,
              "stall": {"invocation": old, **stopped}, "replacement": {"invocation": new, **recovered},
              "both_private_invocations_released": True}
    REPLAY["write_json"](output / "verification.json", report)
    print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)
    os.umask(0o077)
    run(args.output)


if __name__ == "__main__":
    main()
