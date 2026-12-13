#!/usr/bin/env python3
"""Verify that the installed HOS gateway code recovers from native HIP loss."""

import argparse
from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import uuid


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SCHEDULER = runpy.run_path(str(HERE / "gufo-gateway-scheduler-recovery.py"))
NATIVE = runpy.run_path(str(HERE / "gufo-managed-device-loss.py"))
FIXTURE = SCHEDULER["SCOPE"]
require = FIXTURE["require"]


def arm_fault(markers):
    (markers / "loss").touch(exist_ok=False)
    (markers / "armed").touch(exist_ok=False)


def send_fault_request(port, markers, nonce):
    arm_fault(markers)
    fault_prompt = f"Count backwards from one hundred. Private HIP loss probe {nonce}."
    raw = NATIVE["completion_payload"](fault_prompt, 64, stream=False)
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=30)) as client:
        client.request("POST", "/v1/completions", raw, {"Content-Type": "application/json"})
        with client.getresponse() as response:
            data = response.read(65537)
            require(len(data) <= 65536, "oversized HIP loss response")
            status, body = response.status, json.loads(data)
            request_id = response.getheader("X-Request-ID")
            require(status == 503 and body["error"]["code"] == "device_lost"
                    and response.getheader("Retry-After") is None
                    and isinstance(request_id, str) and NATIVE["REPLAY"]["REQUEST_ID"].fullmatch(request_id),
                    "gateway did not deliver the exact native HIP loss receipt")
    return request_id, len(raw)


def exercise(unit, gateway, hos, markers, floor):
    lane, handler = unit.private_lane(gateway)
    nonce = uuid.uuid4().hex[:12]
    with SCHEDULER["private_http"](lane, handler) as port:
        warm = SCHEDULER["buffered"](port, f"Spell numbers from one to a hundred. {nonce}", warm=True)
        old = unit.attest("fault")
        previous_stack = lane.stack
        require(previous_stack is not None, "the native HIP invocation did not start through the gateway")
        require(hos.mem_available_gib() >= floor, "the native HIP setup crossed the memory floor")
        request_id, size = send_fault_request(port, markers, nonce)
        fault = NATIVE["loss_receipt"](old["invocation"], request_id, markers)
        SCHEDULER["require_drained"](lane, previous_stack)
        require(unit.launch("fresh") is None, "the gateway replaced the model without a fresh request")
        unit.allow_fresh()
        refusal = SCHEDULER["reservation_control"](port, lane, unit)
        SCHEDULER["require_drained"](lane, previous_stack)
        messages = dict.fromkeys(row["MESSAGE"].rstrip("\r\n") for row in SCHEDULER["journal"](old["invocation"])
                                 if isinstance(row.get("MESSAGE"), str))
        old_posts = [match.groups() for message in messages
                     if (match := NATIVE["RECEIVED_POST"].search(message))]
        expected = [(warm["request_id"], "/v1/completions", str(warm["body_bytes"])),
                    (request_id, "/v1/completions", str(size))]
        require(old_posts == expected, "the faulted invocation received unexpected POSTs or a replay")
        fresh = SCHEDULER["buffered"](port, f"Spell the first hundred numbers backwards. {nonce}")
        new = unit.attest("fresh")
        SCHEDULER["require_drained"](lane, previous_stack)
        SCHEDULER["fresh_request_only"](SCHEDULER["journal"](new["invocation"]), fresh)
        require(hos.mem_available_gib() >= floor, "the replacement crossed the physical memory floor")
    return {"warm": warm, "fault": fault, "private_reservation": refusal,
            "replacement": {**new, **fresh}, "gateway_retained_private_lease": True,
            "gateway_replayed_failed_requests": False}


def run(args, *, probe=exercise):
    installed = Path.home() / ".local/lib/herdr-opencode-supervised"
    for name in ("hos", "hos-gateway", "gpu-server"):
        require((installed / name).read_bytes() == (ROOT / "scripts" / name).read_bytes(),
                f"installed {name} differs from the reviewed checkout")
    gateway = runpy.run_path(str(installed / "hos-gateway"))
    hos = gateway["load_hos"]()
    hos.require_exclusive_experiment_fds("Gufo native HIP gateway qualification")
    require(not os.environ.get("HOS_HOST_ENV"), "use the installed host GPU profile")
    settings = hos.host_env()
    require((hos.gpu_quantization(settings), hos.gpu_speculative(settings), hos.gpu_context(settings),
             hos.gpu_sessions(settings), hos.gpu_vision(settings)) == ("q4", "mtp", 131072, 1, False),
            "requires the installed Q4/MTP 128K single-slot text profile")
    for backend in ("gpu", "npu"):
        hos.assert_off(backend)
    physical = subprocess.run(["fuser", "/dev/kfd"], capture_output=True, timeout=5)
    require(physical.returncode == 1 and not (physical.stdout or physical.stderr),
            "physical GPU has unverifiable holders")
    image = json.loads(subprocess.check_output(
        ["podman", "image", "inspect", "--format", "{{json .}}", NATIVE["IMAGE"]], text=True, timeout=5))
    SCHEDULER["STALL"]["verify_image"](image)
    lib = args.library
    require(lib.is_absolute() and lib.resolve(strict=True) == lib and lib.is_file()
            and lib.stat().st_uid == os.geteuid(), "use the verified private absolute fault library")
    with lib.open("rb") as stream:
        binary = stream.read((256 << 10) + 1)
    require(len(binary) <= 256 << 10 and hashlib.sha256(binary).hexdigest() == args.sha256,
            "fault library does not match the reviewed helper")
    output = args.output
    require(output.is_absolute() and NATIVE["REPLAY"]["PATH"].fullmatch(str(output))
            and output.parent.resolve(strict=True) == output.parent, "use a new absolute receipt directory")
    output.mkdir(mode=0o700)
    markers = output / "markers"
    markers.mkdir(mode=0o700)
    copied = output / lib.name
    copied.write_bytes(binary)
    source = (installed / "gpu-server").read_text()
    floor = hos.mem_floor_gib(settings)
    settings.update(GUFO_IMAGE=NATIVE["IMAGE"], HOS_GPU_THINK="off", HOS_GPU_CACHE_RAM_GIB="0",
                    HOS_GPU_CACHE_RAM_RESERVE_GIB="", HOS_GPU_CACHE_DISK_GIB="0",
                    HOS_GPU_STALL_TIMEOUT_MS="300000", HOS_REPLAY_CACHE=str(output / "cache"))
    unit = FIXTURE["GatewayUnit"](output / "unit", Path(os.environ["XDG_RUNTIME_DIR"]),
                                 FIXTURE["Systemd"](hos), image["Id"])
    with unit.stage(source, NATIVE["stage_fault"](source, copied, markers), settings):
        recovery = probe(unit, gateway, hos, markers, floor)
    hos.require_exclusive_experiment_fds("Gufo native HIP gateway cleanup")
    require((unit.root / "released").is_file(), "the guarded managed Gufo unit did not release")
    report = {"image": NATIVE["IMAGE"], "fault_library_sha256": args.sha256,
              "transport": "installed HOS gateway code in a private lane with real Gufo",
              "both_private_invocations_released": True, **recovery}
    NATIVE["REPLAY"]["write_json"](output / "verification.json", report)
    print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    for event in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(event, interrupt)
    os.umask(0o077)
    run(parser.parse_args())


if __name__ == "__main__":
    main()
