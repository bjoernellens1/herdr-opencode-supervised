#!/usr/bin/env python3
"""Verify an automatic Gufo replacement through a private, exact HOS gateway."""

import argparse
from contextlib import ExitStack, closing, contextmanager
import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import threading
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
SCOPE = runpy.run_path(str(HERE / "gufo-gateway-fixture.py"))
STALL = runpy.run_path(str(HERE / "gufo-managed-scheduler-stall.py"))
BASE = STALL["BASE"]
REPLAY = STALL["REPLAY"]
require = SCOPE["require"]


@contextmanager
def private_http(lane, handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.daemon_threads = True
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join(timeout=3)
            require(not worker.is_alive(), "private gateway listener did not stop")
            with lane.mutex:
                if lane.held and lane.active == lane.passthrough_active == 0:
                    require(lane._release(), "the private gateway lane did not unload")


def buffered(port, prompt, *, warm=False):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=100)) as client:
        body_bytes = STALL["post"](client, prompt, stream=False)
        with client.getresponse() as response:
            raw = response.read(65537)
            require(len(raw) <= 65536, "oversized private gateway response")
            body = json.loads(raw)
            require(response.status == 200 and body["usage"]["completion_tokens"] == 32,
                    "the gateway-owned Gufo request did not complete")
            draft = body["timings"]["draft_n"]
            require(not warm or draft > 0, "pre-fault generation did not exercise MTP")
            return {"request_id": STALL["response_id"](response), "body_bytes": body_bytes,
                    "completion_tokens": 32, "draft_tokens": draft}


def journal(invocation):
    raw = subprocess.check_output(["journalctl", "--user", "-u", SCOPE["UNIT"], "--no-pager", "-o", "json",
                                   "_SYSTEMD_INVOCATION_ID=" + invocation], text=True, timeout=8)
    return [json.loads(line) for line in raw.splitlines()]


def held_stream(port, lane, markers, old, warm, real_hos, floor, suffix):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=120)) as client:
        (markers / "stall.arm").touch(exist_ok=False)
        size = STALL["post"](client, "Describe a mountain for the private gateway stall. " + suffix, stream=True)
        with client.getresponse() as response:
            require(response.status == 200 and
                    "text/event-stream" in response.getheader("Content-Type", "").lower(),
                    "the held Gufo request did not reach the gateway as a native stream")
            request_id = STALL["response_id"](response)
            held = STALL["wait_hold"]("stall", markers, old["invocation"], vars(real_hos))
            state = lane.status()
            require(state["held"] and state["active"] == 1 and state["passthrough_active"] == 0,
                    "the private gateway did not own the active held request")
            STALL["wait_exit"](old["invocation"], held, vars(real_hos), floor)
            stream = STALL["stream_outcome"](response)
    require(not any((markers / f"stall.{name}").exists() for name in ("release", "released", "expired")),
            "the held upload was released before the original Gufo exited")
    receipt = {"request_id": request_id, "body_bytes": size, "held": held, **stream}
    return {**receipt, **STALL["native_stall_events"](journal(old["invocation"]), (warm, receipt), held)}


def require_drained(lane, previous_stack):
    deadline = time.monotonic() + 5
    while True:
        state = lane.status()
        require(state["held"] and lane.stack is previous_stack and state["passthrough_active"] == 0,
                "recovery did not preserve the gateway's original private lease")
        if state["active"] == 0:
            return
        require(time.monotonic() < deadline, "the failed gateway request did not drain")
        time.sleep(.025)


def reservation_control(port, lane, unit):
    with ExitStack() as reserve:
        lane.hos.acquire(reserve, [lane.hos.experiment_lock("gpu")])
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as client:
            STALL["post"](client, "Private reservation refusal control.", stream=False)
            with client.getresponse() as response:
                body = response.read(4097)
                require(len(body) <= 4096 and response.status == 503
                        and "reserved for an experiment" in json.loads(body)["error"]["message"],
                        "the exact private gateway did not enforce its experiment reservation")
        require(unit.launch("fresh") is None, "a live private reservation started a replacement")
    return {"http_status": 503, "new_invocation_created": False}


def fresh_request_only(rows, fresh):
    lines = dict.fromkeys(row["MESSAGE"].rstrip("\r\n") for row in rows
                          if isinstance(row.get("MESSAGE"), str))
    posts = [match.groups() for line in lines if (match := BASE["RECEIVED_POST"].search(line))]
    require(posts == [(fresh["request_id"], "/v1/completions", str(fresh["body_bytes"]))],
            "the replacement did not receive exactly one fresh request")


def exercise(unit, gateway, real_hos, markers, floor):
    lane, handler = unit.private_lane(gateway)
    suffix = uuid.uuid4().hex[:12]
    with private_http(lane, handler) as port:
        warm = buffered(port, "Count from one to a hundred, spelling each number. " + suffix, warm=True)
        old = unit.attest("fault")
        previous_stack = lane.stack
        require(previous_stack is not None, "the faulted invocation did not start through private Lane ownership")
        fault = held_stream(port, lane, markers, old, warm, real_hos, floor, suffix)
        require_drained(lane, previous_stack)
        require(unit.launch("fresh") is None, "replacement started without a fresh request")
        unit.allow_fresh()
        refusal = reservation_control(port, lane, unit)
        require_drained(lane, previous_stack)
        STALL["native_stall_events"](journal(old["invocation"]), (warm, fault), fault["held"])
        refusal.update(upstream_posts_received=0, same_private_lease=True)
        fresh = buffered(port, "Count backwards from one hundred to one. " + suffix)
        new = unit.attest("fresh")
        require_drained(lane, previous_stack)
        require(real_hos.mem_available_gib() >= floor, "the replacement crossed the physical memory floor")
        fresh_request_only(journal(new["invocation"]), fresh)
        return {"old": old, "warm": warm, "native_stall": fault, "private_reservation": refusal,
                "fresh": {**new, **fresh}, "gateway_retained_private_lease": True,
                "gateway_replayed_failed_requests": False}


def run(output):
    gateway = runpy.run_path(str(ROOT / "scripts" / "hos-gateway"))
    hos = gateway["load_hos"]()
    hos.require_exclusive_experiment_fds("Gufo automatic gateway recovery qualification")
    require(not os.environ.get("HOS_HOST_ENV"), "use the installed host GPU profile")
    settings = hos.host_env()
    require((hos.gpu_quantization(settings), hos.gpu_speculative(settings), hos.gpu_context(settings),
             hos.gpu_sessions(settings), hos.gpu_vision(settings)) == ("q4", "mtp", 131072, 1, False),
            "requires the installed Q4/MTP 128K single-slot profile")
    for backend in ("gpu", "npu"):
        hos.assert_off(backend)
    gpu = subprocess.run(["fuser", "/dev/kfd"], capture_output=True, timeout=5)
    require(gpu.returncode == 1 and not (gpu.stdout or gpu.stderr), "physical GPU has unverifiable holders")
    image = json.loads(subprocess.check_output(["podman", "image", "inspect", "--format", "{{json .}}", STALL["IMAGE"]],
                                               text=True, timeout=5))
    STALL["verify_image"](image)
    require(output.is_absolute() and REPLAY["PATH"].fullmatch(str(output))
            and output.parent.resolve(strict=True) == output.parent, "use a new absolute receipt directory")
    output.mkdir(mode=0o700)
    markers = output / "markers"
    markers.mkdir(mode=0o700)
    library, helper = STALL["build_helper"](output)
    settings.update(GUFO_IMAGE=STALL["IMAGE"], HOS_GPU_THINK="off", HOS_GPU_CACHE_RAM_GIB="0",
                    HOS_GPU_CACHE_RAM_RESERVE_GIB="", HOS_GPU_CACHE_DISK_GIB="0",
                    HOS_GPU_STALL_TIMEOUT_MS=str(STALL["STALL_MS"]), HOS_REPLAY_CACHE=str(output / "cache"))
    source = (ROOT / "scripts" / "gpu-server").read_text()
    floor = hos.mem_floor_gib(settings)
    unit = SCOPE["GatewayUnit"](output / "unit", Path(os.environ["XDG_RUNTIME_DIR"]), SCOPE["Systemd"](hos), image["Id"])
    with unit.stage(source, BASE["stage_fault"](source, library, markers), settings):
        recovery = exercise(unit, gateway, hos, markers, floor)
    hos.require_exclusive_experiment_fds("Gufo automatic gateway recovery cleanup")
    require((unit.root / "released").is_file(), "the guarded managed Gufo unit did not release")
    report = {"image": STALL["IMAGE"], "helper": helper, "pie_sha256": STALL["PIE_SHA256"],
              "transport": "private HOS gateway with real managed Gufo and outer exclusive leases",
              "both_private_invocations_released": True, **recovery}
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
