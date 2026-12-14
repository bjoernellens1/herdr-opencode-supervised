#!/usr/bin/env python3
"""Exercise native process-local HIP loss through the ordinary installed HOS gateway."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import signal
import stat
import subprocess as sp
import time
import uuid


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
HIP = runpy.run_path(str(HERE / "gufo-gateway-hip-recovery.py"))
BENCH = runpy.run_path(str(HERE / "gufo-managed-q4-sharing.py"))
NATIVE, SCHEDULER, require = HIP["NATIVE"], HIP["SCHEDULER"], HIP["require"]
SERVICE = "hos-gpu.service"


def write_private(path, data, mode=0o600):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode), "wb") as stream:
        stream.write(data)


def unit_fields(hos, unit, *fields):
    return BENCH["environment"](hos["ctl"]("show", unit, *(f"--property={field}" for field in fields)).stdout.splitlines())


def gateway_epoch(hos):
    unit = unit_fields(hos, "hos-gateway.service", "ActiveState", "InvocationID", "MainPID")
    require(unit["ActiveState"] == "active" and int(unit["MainPID"]) > 1, "installed gateway is unavailable")
    return unit["InvocationID"], int(unit["MainPID"])


def launcher_script(stock, faulted, once, pid, start):
    stock, faulted, once = map(os.fspath, (stock, faulted, once))
    # The temporary drop-in must become inert if the probe dies or after its first start.
    return f'''#!/usr/bin/bash
set -euo pipefail
if read -r stat < /proc/{pid}/stat 2>/dev/null; then
  read -ra fields <<< "${{stat##*) }}"
  if [[ ${{fields[0]:-}} != Z && ${{fields[19]:-}} == {start} ]] && rm -- {shlex.quote(once)} 2>/dev/null; then
    exec {shlex.quote(faulted)}
  fi
fi
exec {shlex.quote(stock)}
'''


def fault_profile(source, ram_cache_gib=0):
    load = 'source "${HOS_HOST_ENV:-$HOME/.config/hos/host.env}"\n'
    require(source.count(load) == 1, "the installed launcher profile load changed")
    require(type(ram_cache_gib) is int and ram_cache_gib in (0, 1), "select the bounded RAM cache control")
    return source.replace(load, load + f'HOS_GPU_THINK=off\nHOS_GPU_CACHE_RAM_GIB={ram_cache_gib}\n'
                          'HOS_GPU_CACHE_RAM_RESERVE_GIB=\nHOS_GPU_CACHE_DISK_GIB=0\n')


def cache_capacity(journal, ram_cache_gib):
    marker = "[cache] schema=component-cache-v1 event=configured "
    configured = set()
    for row in journal:
        message = row.get("MESSAGE")
        if isinstance(message, str) and marker in message:
            fields = dict(re.findall(r"\b([a-z_]+)=([0-9]+)\b", message.split(marker, 1)[1]))
            configured.add((fields.get("capacity_bytes"), fields.get("disk_capacity_bytes")))
    expected = ram_cache_gib * (1 << 30)
    require(configured == {(str(expected), "0")}, "Gufo did not attest the selected isolated cache capacity")
    return {"ram_bytes": expected, "disk_bytes": 0}


@contextmanager
def stage_once(hos, runtime, output, launcher):
    directory = runtime / "systemd/user" / (SERVICE + ".d")
    parent = directory.parent
    parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    directory.mkdir(mode=0o700, exist_ok=True)
    require(directory.resolve(strict=True) == directory and directory.stat().st_uid == os.getuid()
            and not directory.stat().st_mode & 0o022, "runtime unit override path is unsafe")
    dropin = directory / ("98-hos-native-hip-" + uuid.uuid4().hex[:12] + ".conf")
    original = unit_fields(hos, SERVICE, "ExecStart", "DropInPaths")
    data = f"[Service]\nExecStart=\nExecStart={launcher}\n".encode()
    require(NATIVE["REPLAY"]["PATH"].fullmatch(os.fspath(launcher)), "unsafe path for runtime start override")
    write_private(dropin, data)
    try:
        hos["ctl"]("daemon-reload")
        effective = unit_fields(hos, SERVICE, "ExecStart", "DropInPaths")
        require(str(dropin) in shlex.split(effective["DropInPaths"]) and f"path={launcher} " in effective["ExecStart"],
                "the guarded one-shot runtime override was not selected")
        yield
    finally:
        (output / "first-start").unlink(missing_ok=True)
        require(dropin.read_bytes() == data, "runtime override changed during the test")
        dropin.unlink()
        hos["ctl"]("daemon-reload")
        restored = unit_fields(hos, SERVICE, "ExecStart", "DropInPaths")
        require(restored["DropInPaths"] == original["DropInPaths"]
                and restored["ExecStart"].split("ignore_errors=", 1)[0] == original["ExecStart"].split("ignore_errors=", 1)[0],
                "ordinary managed GPU startup did not restore")


def request_ids(epoch):
    # journald may record the same message via both unit and container transports.
    lines = dict.fromkeys(row["MESSAGE"].rstrip("\r\n") for row in SCHEDULER["journal"](epoch)
                         if isinstance(row.get("MESSAGE"), str))
    return [match.groups() for row in lines if (match := NATIVE["RECEIVED_POST"].search(row))]


def physical(args):
    installed = Path.home() / ".local/lib/herdr-opencode-supervised"
    for name in ("hos", "hos-gateway", "gpu-server"):
        require((installed / name).read_bytes() == (ROOT / "scripts" / name).read_bytes(),
                f"installed {name} differs from the reviewed checkout")
    hos = runpy.run_path(str(installed / "hos"))
    hos["require_managed_gateway_experiment_fd"](os.environ.get(hos["MANAGED_GATEWAY_EXPERIMENT_FD"], ""))
    port = hos["GATEWAY_PORTS"]["gpu"]
    runtime = hos["STATE"].parent
    settings = hos["host_env"]()
    require((hos["gpu_quantization"](settings), hos["gpu_speculative"](settings), hos["gpu_context"](settings),
             hos["gpu_sessions"](settings), hos["gpu_vision"](settings), settings.get("GUFO_IMAGE")) ==
            ("q4", "mtp", 131072, 1, False, NATIVE["IMAGE"]), "the standard pinned Q4/MTP lane is required")
    initial = gateway_epoch(hos)
    gateway_env = BENCH["process_environment"](initial[1])
    profile, _, override = BENCH["profile_contract"](
        None, gateway_env, unit_fields(hos, "hos-gateway.service", "EnvironmentFiles"),
        unit_fields(hos, SERVICE, "Environment", "EnvironmentFiles", "PassEnvironment", "UnsetEnvironment"),
        BENCH["environment"](hos["ctl"]("show-environment").stdout.splitlines()),
    )
    require(override is None and not os.environ.get("HOS_HOST_ENV"), "use the ordinary installed host profile")
    profile_sha = hashlib.sha256(profile.read_bytes()).hexdigest()
    stock = installed / "gpu-server"
    require(f"path={stock} ; argv[]={stock} " in unit_fields(hos, SERVICE, "ExecStart")["ExecStart"],
            "ordinary managed GPU unit does not start its installed launcher")
    require((Path(f"/proc/{initial[1]}/cmdline").read_bytes().split(b"\0").count(os.fsencode(installed / "hos-gateway"))) == 1,
            "ordinary managed gateway does not use its installed entry point")
    source = stock.read_text()
    lib = args.library
    require(lib.is_absolute() and lib.resolve(strict=True) == lib and lib.stat().st_uid == os.getuid()
            and stat.S_ISREG(lib.stat().st_mode) and not lib.stat().st_mode & 0o022,
            "use the verified private absolute fault library")
    with lib.open("rb") as stream:
        binary = stream.read((256 << 10) + 1)
    require(len(binary) <= 256 << 10 and hashlib.sha256(binary).hexdigest() == args.sha256,
            "fault library differs from the reviewed helper")
    image = json.loads(sp.check_output(["podman", "image", "inspect", "--format", "{{json .}}", NATIVE["IMAGE"]],
                                       text=True, timeout=5))
    SCHEDULER["STALL"]["verify_image"](image)
    output = args.output
    require(output.is_absolute() and NATIVE["REPLAY"]["PATH"].fullmatch(str(output))
            and output.parent.resolve(strict=True) == output.parent, "use a new absolute receipt directory")
    output.mkdir(mode=0o700)
    copied, markers, once = output / "fault.so", output / "markers", output / "first-start"
    markers.mkdir(mode=0o700)
    write_private(copied, binary)
    write_private(once, b"")
    faulted, launcher = output / "faulted", output / "launch-once"
    write_private(faulted, NATIVE["stage_fault"](fault_profile(source, args.ram_cache_gib), copied, markers).encode(), 0o700)
    pid = os.getpid()
    start = hos["proc_start"](pid, live=True)
    require(start is not None and start.isdecimal(), "probe process has no pinned start time")
    write_private(launcher, launcher_script(stock, faulted, once, pid, start).encode(), 0o700)

    def status():
        return BENCH["checked_status"](BENCH["request"](port, "/hos/status"))

    def quiet():
        return not hos["preempt_requested"]("gpu") and not hos["shared_active"]("gpu")

    def idle(*, held):
        row = status()
        require((row["active"], row["held"], row["passthrough_active"]) == (0, held, 0) and quiet()
                and gateway_epoch(hos) == initial, "ordinary gateway was not idle and unreserved as expected")

    idle(held=False)
    hos["assert_off"]("gpu")
    fuser = sp.run(["/usr/bin/fuser", "/dev/kfd"], capture_output=True, timeout=5)
    require(fuser.returncode == 1 and not (fuser.stdout or fuser.stderr), "physical GPU already has another holder")
    nonce = uuid.uuid4().hex[:12]
    current = None
    try:
        with stage_once(hos, runtime, output, launcher):
            warm = SCHEDULER["buffered"](port, "Spell the first hundred numbers. " + nonce, warm=True)
            before = hos["pi_shared_owner"]()
            current = before["unit"][0]
            require(not once.exists(), "ordinary gateway did not launch the one-shot test invocation")
            idle(held=True)
            require(request_ids(current) == [(warm["request_id"], "/v1/completions", str(warm["body_bytes"]))],
                    "another request reached the original invocation before fault arming")
            capacity = cache_capacity(SCHEDULER["journal"](current), args.ram_cache_gib) if args.ram_cache_gib else None
            if capacity is not None:
                NATIVE["REPLAY"]["write_json"](output / "cache-before-fault.json", capacity)
            fault_id, fault_size = HIP["send_fault_request"](port, markers, nonce)
            fault = NATIVE["loss_receipt"](current, fault_id, markers)
            idle(held=True)
        require(request_ids(current) == [(warm["request_id"], "/v1/completions", str(warm["body_bytes"])),
                                        (fault_id, "/v1/completions", str(fault_size))],
                "faulted ordinary invocation received an unapproved or replayed request")
        hos["assert_off"]("gpu")
        fresh = SCHEDULER["buffered"](port, "Spell the first hundred numbers backwards. " + nonce)
        after = hos["pi_shared_owner"]()
        require(after["unit"][0] != current and after["lease"] == before["lease"],
                "fresh request did not replace Gufo while preserving the original ordinary gateway lease")
        current = after["unit"][0]
        idle(held=True)
        SCHEDULER["fresh_request_only"](SCHEDULER["journal"](current), fresh)
    finally:
        BENCH["release"](status, hos["gufo_service_epoch"], lambda: hos["assert_off"]("gpu"),
                         lambda: gateway_epoch(hos), initial, current,
                         float(settings.get("HOS_WARM_TTL") or gateway_env.get("HOS_WARM_TTL") or 120) + 25,
                         idle_check=quiet)
    idle(held=False)
    require(hashlib.sha256(profile.read_bytes()).hexdigest() == profile_sha, "installed profile changed")
    SCHEDULER["fresh_request_only"](SCHEDULER["journal"](current), fresh)
    NATIVE["REPLAY"]["write_json"](output / "verification.json", {
        "verified": True, "source_revision": sp.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip(),
        "ordinary_installed_gateway": True, "warm": warm, "fault": fault, "replacement": fresh,
        "same_gateway_gpu_lease": True, "original_and_replacement_request_counts": [2, 1],
        "fault_profile": {"thinking": "off", "ram_cache_gib": args.ram_cache_gib, "disk_cache_gib": 0},
        "native_cache_capacity_before_fault": capacity,
        "runtime_override_restored": True, "normal_idle_release": True, "host_profile_sha256": profile_sha,
    })


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-managed-window", required=True, action="store_true")
    parser.add_argument("--library", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--one-gib-ram-cache", dest="ram_cache_gib", action="store_const", const=1, default=0,
                        help="require an isolated, native-attested 1 GiB RAM cache before injecting the HIP fault")

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    for event in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(event, interrupt)
    os.umask(0o077)
    physical(parser.parse_args())


if __name__ == "__main__":
    main()
