#!/usr/bin/env python3
"""Verify process-local Gufo loss and clean managed restart inside an exclusive HOS experiment."""

import argparse
from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import signal
import socket
import subprocess
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
REPLAY = runpy.run_path(str(Path(__file__).with_name("gufo-stall-replay.py")))
REVISION = "06aea4c2a05a199eb053e10a14ec6ee4b858673f"
IMAGE_DIGEST = "sha256:d7dd91fb093320dd655deaf8bf8a6c58ae38e383aaf5272c774ccf6a6a0a15c3"
IMAGE = f"ghcr.io/gufo-org/toolboxes/gufo-runtime@{IMAGE_DIGEST}"
LOADER = "/nix/store/pqyiidz5mi73wv5f91d48s9plcqyj5bz-glibc-2.44-57/lib/ld-linux-x86-64.so.2"
BINARY = "/nix/store/0jzn0iq9mylvcgi5293iawli858p9w5w-gufo-0.41.0/bin/.gufo-wrapped"
ROCM = "/nix/store/88jjsz00km321bcl9851aiwwdig79b4l-rocm-runtime-10.1/lib"
MARKERS = "/hos-loss/markers"
PRELOAD = "/hos-loss/libdevice_loss_faults.so"
RECEIVED_POST = re.compile(r"\brequest=(r[1-9][0-9]{0,11}) event=received method=POST path=(\S+) body_bytes=(\d+)\b")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def completion_payload(prompt, tokens, *, stream):
    return json.dumps({"model": "hos-qwen4", "prompt": prompt, "stream": stream, "ignore_eos": True,
                       "temperature": 0, "max_tokens": tokens, "cache_prompt": False}).encode()


def request(prompt, *, tokens=64):
    with closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=15)) as conn:
        conn.request("POST", "/v1/completions", completion_payload(prompt, tokens, stream=False),
                     {"Content-Type": "application/json"})
        with conn.getresponse() as response:
            data = response.read(65537)
            require(len(data) <= 65536, "oversized native completion response")
            return response.status, response.getheader("X-Request-ID"), response.getheader("Retry-After"), json.loads(data)


def healthy(prompt, *, tokens=64, require_draft=False):
    status, request_id, _, body = request(prompt, tokens=tokens)
    require(status == 200 and body["usage"]["completion_tokens"] == tokens, "managed Gufo generation did not finish")
    drafts = body["timings"]["draft_n"]
    require(not require_draft or drafts > 0, "warm request did not exercise the pinned speculation mode")
    return {"request_id": request_id, "completion_tokens": tokens, "draft_tokens": drafts}


def stage_fault(source, copied_library, markers):
    anchor = '  "${mounts[@]}" "$GUFO_IMAGE" "${server[@]}"'
    require(source.count(anchor) == 1, "gpu-server invocation changed")
    extra = ["-v", f"{copied_library}:{PRELOAD}:ro,Z", "-v", f"{markers}:{MARKERS}:rw,Z",
             "--env", f"GUFO_TEST_DEVICE_LOSS_DIR={MARKERS}", "--env", f"LD_LIBRARY_PATH={ROCM}"]
    return source.replace(anchor, '  "${mounts[@]}" ' + shlex.join(extra) + ' "$GUFO_IMAGE" '
                          + shlex.join([LOADER, "--preload", PRELOAD, "--argv0", "/bin/gufo", BINARY])
                          + ' "${server[@]:1}"')


def loss_receipt(invocation, markers, deadline):
    while True:
        current = REPLAY["service"](timeout=3)
        require(current["InvocationID"] in ("", "0" * 32, invocation),
                "managed GPU invocation changed during native fault confirmation")
        if current["ActiveState"] == "failed":
            break
        require(current["InvocationID"] == invocation and time.monotonic() < deadline,
                "faulted managed service did not exit within the native bound")
        time.sleep(.1)
    exited = time.monotonic()
    require((current["ExecMainCode"], current["ExecMainStatus"], current["MainPID"]) == ("1", "75", "0"),
            "native loss did not produce an ordinary process exit 75")
    require((markers / "injected").is_file() and (markers / "probed").is_file()
            and not (markers / "cleanup_attempted").exists(), "upstream fault markers did not prove safe termination")
    journal = subprocess.check_output(["journalctl", "--user", "-u", "hos-gpu.service", "--no-pager", "-o", "cat",
                                       "_SYSTEMD_INVOCATION_ID=" + invocation], text=True, timeout=6)
    lines = list(dict.fromkeys(journal.splitlines()))
    loss = [line for line in lines if "event=device_lost remedy=" in line]
    shutdown = [line for line in lines if "event=device_lost_shutdown " in line]
    require(len(loss) == len(shutdown) == 1, "native loss and shutdown were not each recorded once")
    require("scheduler made no progress" not in loss[0], "the receipt was a scheduler stall rather than the HIP fault")
    return {"invocation": invocation, "exit_status": 75, "native_confirmed_loss": True,
            "dead_context_cleanup_skipped": True}, lines, exited


def buffered_fault(invocation, prompt, markers):
    (markers / "loss").touch(exist_ok=False)
    (markers / "armed").touch(exist_ok=False)
    status, request_id, retry, body = request(prompt, tokens=128)
    require(status == 503 and body["error"]["code"] == "device_lost" and retry is None and isinstance(request_id, str)
            and REPLAY["REQUEST_ID"].fullmatch(request_id), "native fault did not return a correlated 503 device_lost")
    fault, lines, _ = loss_receipt(invocation, markers, time.monotonic() + 13)
    receipts = [line for line in lines if f"request={request_id} event=" in line]
    require(any("event=received" in line for line in receipts) and any("event=completed" in line and "status=503" in line
                                                                   for line in receipts),
            "native journal did not correlate the failed request with the owned managed service")
    return {**fault, "request_id": request_id, "http_status": 503, "error_code": "device_lost"}


def wait_for_writer(invocation, markers):
    deadline = time.monotonic() + 15
    while not (markers / "writer_blocked").is_file():
        require(time.monotonic() < deadline, "the native streaming writer never blocked")
        time.sleep(.02)
    service = REPLAY["service"](timeout=3)
    require(service["InvocationID"] == invocation and service["ActiveState"] == "active",
            "the owned Gufo invocation did not survive until its writer blocked")
    require(not any((markers / name).exists() for name in ("armed", "injected", "probed")),
            "the fault was armed or observed before the writer block")


def blocked_request_id(lines, warm_request_id, fault_bytes):
    requests = [match.groups() for line in lines if (match := RECEIVED_POST.search(line))]
    require(len(requests) == 2 and requests[0][:2] == (warm_request_id, "/v1/completions")
            and requests[1][0] != warm_request_id and requests[1][1:] == ("/v1/completions", str(fault_bytes)),
            "the invocation journal did not isolate one blocked request after the warm request")
    return requests[1][0]


def blocked_writer_fault(invocation, prompt, markers, warm_request_id):
    (markers / "loss").touch(exist_ok=False)
    (markers / "block_writer").touch(exist_ok=False)
    payload = completion_payload(prompt, 128, stream=True)
    headers = ("POST /v1/completions HTTP/1.1\r\nHost: localhost\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n").encode()
    # Keep the original client open through forced exit. The unit-status poll
    # below does not probe Gufo or initiate HTTP shutdown.
    with closing(socket.create_connection(("127.0.0.1", 18080), timeout=5)) as peer:
        peer.sendall(headers + payload)
        wait_for_writer(invocation, markers)
        armed = time.monotonic()
        (markers / "armed").touch(exist_ok=False)
        fault, lines, exited = loss_receipt(invocation, markers, armed + 13)
        duration = exited - armed
        require(9 <= duration <= 13, "native forced exit missed its ten-second watchdog window")
    return {**fault, "request_id": blocked_request_id(lines, warm_request_id, len(payload)),
            "writer_blocked_before_arm": True, "client_held_through_exit": True,
            "shutdown_watchdog_s": round(duration, 3)}


def run(args):
    hos = runpy.run_path(str(ROOT / "scripts" / "hos"))
    hos["require_exclusive_experiment_fds"]("Gufo process-local device-loss qualification")
    settings = hos["host_env"]()
    require((hos["gpu_quantization"](settings), hos["gpu_speculative"](settings), hos["gpu_context"](settings),
             hos["gpu_sessions"](settings), hos["gpu_vision"](settings)) == ("q4", "mtp", 131072, 1, False),
            "requires the installed Q4/MTP 128K single-slot profile")
    for backend in ("gpu", "npu"):
        hos["assert_off"](backend)
    physical = subprocess.run(["fuser", "/dev/kfd"], capture_output=True, timeout=5)
    require(physical.returncode == 1 and not (physical.stdout or physical.stderr), "physical GPU has unverifiable holders")
    image = subprocess.check_output(["podman", "image", "inspect", "--format",
                                     '{{.Digest}} {{index .Labels "org.gufo.engine.revision"}}', IMAGE],
                                    text=True, timeout=5).strip()
    require(image == f"{IMAGE_DIGEST} {REVISION}", "pinned installed Gufo image differs from the qualification image")
    library = args.library
    require(library.is_absolute() and library.resolve(strict=True) == library and library.is_file()
            and library.stat().st_uid == os.geteuid(), "use the verified private absolute fault library")
    with library.open("rb") as stream:
        binary = stream.read((256 << 10) + 1)
    require(hashlib.sha256(binary).hexdigest() == args.sha256 and len(binary) <= (256 << 10),
            "fault library does not match the reviewed helper")
    require(args.output.is_absolute() and REPLAY["PATH"].fullmatch(str(args.output))
            and args.output.parent.resolve(strict=True) == args.output.parent, "use a new absolute receipt directory")
    args.output.mkdir(mode=0o700)
    copied = args.output / "libdevice_loss_faults.so"
    copied.write_bytes(binary)
    markers = args.output / "markers"
    markers.mkdir(mode=0o700)
    source = (ROOT / "scripts" / "gpu-server").read_text()
    floor = hos["mem_floor_gib"](settings)
    settings.update(GUFO_IMAGE=IMAGE, HOS_GPU_THINK="off", HOS_GPU_CACHE_RAM_GIB="0",
                    HOS_GPU_CACHE_RAM_RESERVE_GIB="", HOS_GPU_CACHE_DISK_GIB="0", HOS_GPU_STALL_TIMEOUT_MS="300000",
                    HOS_REPLAY_CACHE=str(args.output / "cache"))
    suffix = uuid.uuid4().hex[:12]
    first, second = args.output / "fault", args.output / "replacement"
    first.mkdir(mode=0o700)
    second.mkdir(mode=0o700)
    hos["check_memory"]("gpu", settings)
    with REPLAY["managed"](hos, first, stage_fault(source, copied, markers), settings, f"hos-gufo-fault-{suffix}") as old:
        warm = healthy("Count from one to a hundred, spelling each number.", require_draft=True)
        require(hos["mem_available_gib"]() >= floor, "the native fault setup crossed the configured memory floor")
        prompt = f"Write a long poem about sea, mountains and stars. {suffix}"
        if args.case == "blocked-writer-watchdog":
            fault = blocked_writer_fault(old, prompt, markers, warm["request_id"])
        else:
            fault = buffered_fault(old, prompt, markers)
        REPLAY["write_json"](first / "fault-receipt.json", fault)
    hos["check_memory"]("gpu", settings)
    with REPLAY["managed"](hos, second, source, settings, f"hos-gufo-fresh-{suffix}") as new:
        require(old != new and hos["mem_available_gib"]() >= floor, "fresh service did not start as a separate safe invocation")
        recovered = healthy("Count backwards from one hundred to one, spelling each number.")
        require(REPLAY["service"]()["InvocationID"] == new and hos["mem_available_gib"]() >= floor,
                "fresh managed service changed or crossed the configured memory floor")
    report = {"source_revision": REVISION, "image": IMAGE, "fault_library_sha256": args.sha256,
              "injection": "process-local upstream HIP test helper", "case": args.case, "warm": warm, "fault": fault,
              "replacement": {"invocation": new, **recovered},
              "both_private_invocations_released": all((path / "released").is_file() for path in (first, second))}
    require(report["both_private_invocations_released"], "managed service release could not be verified")
    REPLAY["write_json"](args.output / "verification.json", report)
    print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=("loss-buffered", "blocked-writer-watchdog"), default="loss-buffered",
                        help="upstream process-local device-loss case (default: loss-buffered)")
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--sha256", required=True, help="reviewed upstream helper build digest")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{64}", args.sha256):
        parser.error("provide a SHA-256 digest")

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)
    os.umask(0o077)
    run(args)


if __name__ == "__main__":
    main()
