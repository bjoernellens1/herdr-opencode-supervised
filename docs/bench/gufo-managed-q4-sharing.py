#!/usr/bin/env python3
"""Qualify healthy sharing and recovery on a cold managed one-slot Q4/MTP gateway."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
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
import struct
import subprocess
import sys
import time
from types import SimpleNamespace
import uuid


ROOT = Path(__file__).resolve().parents[2]
CONTEXT = 131072
MODEL = "hos-qwen4"
Q4_SHARD = "qwen4-35b-a3b-ud-q4_k_xl-00001-of-00002.gguf"
CHAT_PATH = "/v1/chat/completions"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def request(port, path, *, payload=None, timeout=4):
    deadline = time.monotonic() + timeout
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)) as conn:
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"} if body else {}
        conn.request("POST" if body else "GET", path, body=body, headers=headers)
        sock = conn.sock
        response = conn.getresponse()
        require(response.status == 200, f"{path} returned HTTP {response.status}")
        data = bytearray()
        while not response.isclosed():
            remaining = deadline - time.monotonic()
            require(remaining > 0, f"{path} exceeded the request deadline")
            if sock is not None:
                sock.settimeout(remaining)
            chunk = response.read1(min(8192, 64 * 1024 + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            require(len(data) <= 64 * 1024, f"{path} returned an oversized response")
        require(not response.length, f"{path} returned an incomplete response")
        return bytes(data)


def marker_payload(marker, records):
    lane_name = marker.split("-")[2]
    filler = "".join(f"{lane_name} archive record {ind}: meadow folded canvas slate.\n" for ind in range(records))
    return {"model": MODEL, "max_tokens": 32, "reasoning_effort": "none", "temperature": 0, "cache_prompt": False,
            "cache_persist": False, "stream": False, "messages": [{"role": "user", "content":
                f"Remember verification marker {marker}.\n{filler}\nReturn the verification marker alone."}]}


def marker_request(port, marker, *, records=1200, minimum_tokens=1001):
    started = time.monotonic()
    answer = json.loads(request(port, CHAT_PATH, payload=marker_payload(marker, records), timeout=120))
    choices = answer["choices"]
    visible = choices[0]["message"].get("content")
    used = answer["usage"]["prompt_tokens"]
    require(len(choices) == 1 and choices[0]["finish_reason"] == "stop" and isinstance(visible, str)
            and visible.strip() == marker and type(used) is int and used >= minimum_tokens,
            "a client did not receive its exact distinct marker after meaningful prefill")
    return {"marker": marker, "prompt_tokens": used, "seconds": round(time.monotonic() - started, 3)}


def checked_status(raw):
    row = json.loads(raw)
    require(isinstance(row, dict) and row.get("backend") == "gpu" and type(row.get("held")) is bool
            and type(row.get("active")) is int and row["active"] >= 0
            and type(row.get("passthrough_active")) is int and row["passthrough_active"] == 0,
            "cannot prove managed gateway ownership or exclusive benchmark traffic")
    return row


def measure_pair(sample, submit, nonce):
    baseline = sample()
    require((baseline["active"], baseline["pending"], baseline["processing"]) == (0, 0, 0),
            "shared positive probe requires an idle managed model")
    min_memory = baseline["memory"]
    overlapping_queue = False
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = {side: pool.submit(submit, f"HOS-Q4-{side}-{nonce}") for side in ("OWNER", "WORKER")}
        while not all(job.done() for job in future.values()):
            observed = sample()
            require(observed["active"] <= 2 and observed["pending"] <= 1 and observed["processing"] <= 1,
                    "unanticipated gateway or native traffic during the managed probe")
            overlapping_queue |= observed["active"] == 2 and observed["processing"] == 1 and observed["pending"] == 1
            min_memory = min(min_memory, observed["memory"])
            time.sleep(0.1)
        results = {side.lower(): job.result() for side, job in future.items()}
    for _ in range(20):
        final = sample()
        min_memory = min(min_memory, final["memory"])
        if (final["active"], final["pending"], final["processing"]) == (0, 0, 0):
            break
        time.sleep(0.1)
    else:
        raise RuntimeError("requests or native queue did not drain")
    require(overlapping_queue, "did not observe two gateway requests with one native processing and one queued")
    return {"results": results, "shared_queue_observed": True, "minimum_available_gib": round(min_memory, 3)}


def measure_pending_cancel(sample, port, nonce, *, transition_timeout=8, verify_overflow=False):
    """Use one native task ID to distinguish removal from admission of the waiter."""
    baseline = sample()
    require((baseline["active"], baseline["pending"], baseline["processing"]) == (0, 0, 0),
            "pending cancellation requires an idle managed model")
    min_memory = baseline["memory"]

    def wait_for(active, pending, processing, message, *, holder=None, task=None):
        nonlocal min_memory
        deadline = time.monotonic() + transition_timeout
        while time.monotonic() < deadline:
            row = sample()
            min_memory = min(min_memory, row["memory"])
            require(row["active"] <= 2 and row["pending"] <= 1 and row["processing"] <= 1,
                    "unanticipated traffic during the native cancellation probe")
            if holder is not None and holder.done():
                holder.result()  # Surface any request failure rather than a misleading timing failure.
                raise RuntimeError(message + ": original request already completed")
            if task is not None and row["processing"] == 1:
                require(row["task_id"] == task, "the active native task changed during cancellation")
            if (row["active"], row["pending"], row["processing"]) == (active, pending, processing):
                return row
            time.sleep(0.05)
        raise RuntimeError(message)

    holder_marker = f"HOS-Q4-HOLDER-{nonce}"
    waiter_marker = f"HOS-Q4-WAITER-{nonce}"
    replacement_marker = f"HOS-Q4-REPLACEMENT-{nonce}"
    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(marker_request, port, holder_marker, records=2400)
        running = wait_for(1, 0, 1, "did not observe the original request processing", holder=holder)
        task = running["task_id"]
        require(type(task) is int and task >= 0, "Gufo did not report the active native task ID")
        with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=transition_timeout)) as waiter:
            waiter.connect()
            waiter.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            waiter.request("POST", CHAT_PATH, body=json.dumps(marker_payload(waiter_marker, 4)).encode(),
                           headers={"Content-Type": "application/json"})
            wait_for(2, 1, 1, "did not observe the waiting request in Gufo's queue", holder=holder, task=task)
            if verify_overflow:
                with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=transition_timeout)) as overflow:
                    payload = marker_payload(f"HOS-Q4-OVERFLOW-{nonce}", 4)
                    overflow.request("POST", CHAT_PATH, body=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
                    reply = overflow.getresponse()
                    require(reply.status == 429, f"one-slot queue overflow returned HTTP {reply.status}")
                    data = json.loads(reply.read(4096))
                    require(isinstance(data.get("error"), dict), "one-slot queue overflow did not return a native error")
                wait_for(2, 1, 1, "overflow changed the native holder or waiter", holder=holder, task=task)
            cancelled = time.monotonic()
        wait_for(1, 0, 1, "queued request did not detach while the original task was processing", holder=holder, task=task)
        cancel_seconds = round(time.monotonic() - cancelled, 3)
        replacement = marker_request(port, replacement_marker, records=4, minimum_tokens=1)
        original = holder.result()
    wait_for(0, 0, 0, "requests or native queue did not drain after replacement")
    return {"results": {"holder": original, "replacement": replacement},
            "native_pending_cancellation": {"task_id": task, "pending_before": 1, "pending_after": 0,
                                            "holder_processing": True, "seconds": cancel_seconds},
            **({"native_queue_overflow_status": 429} if verify_overflow else {}),
            "minimum_available_gib": round(min_memory, 3)}


def release(sample, gpu_epoch, assert_off, gateway_epoch, initial_gateway, owned_invocation, timeout, *, idle_check=None):
    deadline = time.monotonic() + timeout
    stayed_idle = True
    while time.monotonic() < deadline:
        require(gateway_epoch() == initial_gateway, "managed gateway instance changed before cleanup")
        if idle_check is not None and not idle_check():
            stayed_idle = False
        try:
            row = sample()
        except (OSError, http.client.HTTPException):
            # The normal stop path can hold the gateway lock while unloading the service.
            time.sleep(0.5)
            continue
        if idle_check is not None and (row["active"] != 0 or not idle_check()):
            stayed_idle = False
        state = gpu_epoch()
        if owned_invocation is None and row["held"] and state[0] == "active":
            owned_invocation = state[1]
        require(state[0] != "unknown" and (state[1] is None or state[1] == owned_invocation),
                "managed GPU invocation became unidentifiable or changed before cleanup")
        if not row["held"] and row["active"] == 0 and state[0] in {"inactive", "failed"}:
            assert_off()
            require(state[0] == "inactive", "GPU lease released but Gufo finished in failed state")
            require(stayed_idle and (idle_check is None or idle_check()),
                    "competing traffic, registration or reservation during managed worker cleanup")
            return
        time.sleep(0.5)
    raise RuntimeError("could not verify normal GPU idle unload before the cleanup deadline")


def environment(assignments):
    variables = {}
    for assignment in assignments:
        key, sep, value = assignment.partition("=")
        if sep:
            require(key not in variables, "ambiguous managed process environment")
            variables[key] = value
    return variables


def process_environment(pid):
    return environment(os.fsdecode(value) for value in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"))


def profile_contract(requested, gateway_env, gateway_unit, gpu_unit, manager_env):
    home = Path(gateway_env.get("HOME") or "")
    require(home.is_absolute(), "installed HOS gateway has no absolute HOME")
    default = home / ".config/hos/host.env"
    override = gateway_env.get("HOS_HOST_ENV") or None
    chosen = Path(override) if override else default
    require(chosen.is_absolute() and "Environment" in gpu_unit and not gpu_unit.get("EnvironmentFiles")
            and all(key in gpu_unit and not gpu_unit[key]
                    for key in ("PassEnvironment", "UnsetEnvironment")),
            "GPU unit has an unverified profile or environment overlay")
    gpu_env = environment(shlex.split(gpu_unit["Environment"]))
    require(gpu_env.get("HOME", str(home)) == str(home) and manager_env.get("HOME", str(home)) == str(home)
            and (gpu_env.get("HOS_HOST_ENV") or None) == override
            and (manager_env.get("HOS_HOST_ENV") or None) in (None, override),
            "gateway, GPU unit and user manager do not agree on the HOS profile and HOME")
    if override is None:
        require(gateway_unit.get("EnvironmentFiles") == f"{default} (ignore_errors=yes)",
                "standard gateway must load exactly HOME/.config/hos/host.env as its optional EnvironmentFile")
    profile = chosen.resolve(strict=True)
    require(profile.is_file() and (requested is None or requested.resolve(strict=True) == profile),
            "requested profile differs from the installed managed profile")
    return profile, home, override


def verify_gpu_process(gpu, invocation, process_env, argv, home, override, relative, *, context=CONTEXT):
    require(gpu.get("ActiveState") == "active" and gpu.get("InvocationID") == invocation,
            "the managed GPU invocation changed before verification")
    require(process_env.get("HOME") == str(home) and (process_env.get("HOS_HOST_ENV") or None) == override,
            "the running GPU process has a different default HOME or profile")
    arguments = list(zip(argv, argv[1:]))
    models = [Path(arg) for option, arg in arguments if option == "--model"]
    sessions = [arg for option, arg in arguments if option == "--sessions"]
    expected = {"--speculative": "mtp", "--context": str(context), "--served-model-name": MODEL}
    require(models == [Path("/models") / relative] and sessions in (["1"], ["01"])
            and "--dflash-model" not in argv and "--mmproj" not in argv and all(
                [arg for option, arg in arguments if option == flag] == [value]
                for flag, value in expected.items()), "the running GPU process arguments differ from the frozen profile")


def verify_native_watchdog(argv, expected_ms):
    flags = [value for option, value in zip(argv, argv[1:]) if option == "--stall-timeout-ms"]
    require(argv.count("--stall-timeout-ms") == 1 and flags == [str(expected_ms)],
            "the exact Gufo process did not receive the approved native watchdog timeout")


def live_probe(requested, cancel_pending=False, verify_overflow=False, *, q8_cache=False,
               process_loss=None, shared_pi=None, opencode_loss=None, operator_default=False, inflight_pi=None,
               codex_ack=None, claude_pi=None, codex_pi=None, native_watchdog_ms=None):
    watchdog = native_watchdog_ms is not None
    require(sum(bool(mode) for mode in (cancel_pending, process_loss, shared_pi, opencode_loss, inflight_pi,
                                        claude_pi, codex_pi, watchdog)) <= 1,
            "choose one managed sharing benchmark mode")
    dispatch_pi = claude_pi or codex_pi
    native_pi = process_loss or shared_pi or inflight_pi or dispatch_pi
    native_worker = native_pi or opencode_loss
    require(not native_worker or not q8_cache, "installed native recovery requires the Q4 benchmark profile")
    require(not operator_default or shared_pi, "operator default requires healthy shared Pi")
    require(not codex_ack or (inflight_pi and codex_ack.is_absolute() and codex_ack.is_file() and os.access(codex_ack, os.X_OK)),
            "native Codex acknowledgment requires the in-flight Pi arm and the absolute executable")
    hos = runpy.run_path(str(ROOT / "scripts/hos"))
    inherited_agent_slot = os.environ.pop(hos["MANAGED_GATEWAY_EXPERIMENT_FD"], None)
    require(not inflight_pi or inherited_agent_slot is not None,
            "the in-flight Pi handback requires hos experiment --managed-gateway")
    require(not dispatch_pi or inherited_agent_slot is not None,
            "ordinary cloud dispatch requires hos experiment --managed-gateway")
    agent_fd = None
    if inherited_agent_slot is not None:
        require(shared_pi or inflight_pi or dispatch_pi or watchdog,
                "hos experiment --managed-gateway requires the healthy --shared-pi arm, Pi handback, ordinary cloud "
                "dispatch or --native-watchdog-ms")
        agent_fd = hos["require_managed_gateway_experiment_fd"](inherited_agent_slot)
    if inflight_pi:
        handback = runpy.run_path(str(Path(__file__).with_name("gufo-managed-pi-handback.py")))
    gateway_port = hos["GATEWAY_PORTS"]["gpu"]
    gpu_epoch = hos["gufo_service_epoch"]
    quantization, context = ("q8", 262144) if q8_cache else ("q4", CONTEXT)
    shard = Q4_SHARD.replace("ud-q4_", "ud-q8_") if q8_cache else Q4_SHARD

    def unit_fields(name, *keys):
        details = hos["ctl"]("show", name, *(f"--property={key}" for key in keys)).stdout
        return dict(line.split("=", 1) for line in details.splitlines() if "=" in line)

    def gateway_epoch():
        unit = unit_fields("hos-gateway.service", "ActiveState", "InvocationID", "MainPID")
        pid = int(unit.get("MainPID") or 0)
        epoch = unit.get("InvocationID", "")
        require(unit.get("ActiveState") == "active" and pid > 0 and re.fullmatch(r"[a-f0-9]{32}", epoch)
                and epoch != "0" * 32, "the installed HOS gateway must already be running")
        return epoch, pid

    def status():
        return checked_status(request(gateway_port, "/hos/status"))

    initial_gateway = gateway_epoch()
    gateway_env = process_environment(initial_gateway[1])
    if watchdog:
        preflight = runpy.run_path(str(Path(__file__).with_name("gufo-managed-worker-preflight.py")))
        installed = hos["HOME"] / ".local/lib/herdr-opencode-supervised"
        for name in ("hos", "hos-gateway", "gpu-server"):
            require((installed / name).read_bytes() == (ROOT / "scripts" / name).read_bytes(),
                    f"the installed {name} differs from the checked-out benchmark release")
        command = Path(f"/proc/{initial_gateway[1]}/cmdline").read_bytes().split(b"\0")
        require(os.fsencode(installed / "hos-gateway") in command,
                "the running gateway does not use the installed entry point")
    asset_options = {"scoped": True} if inflight_pi or dispatch_pi else {}
    if codex_ack or dispatch_pi:
        asset_options["cloud_resume"] = True
    if native_worker:
        installed = hos["HOME"] / ".local/lib/herdr-opencode-supervised"
        preflight = runpy.run_path(str(Path(__file__).with_name("gufo-managed-worker-preflight.py")))
        installed_assets = preflight["verify_assets"](installed, **asset_options)
        command = Path(f"/proc/{initial_gateway[1]}/cmdline").read_bytes().split(b"\0")
        require(os.fsencode(installed / "hos-gateway") in command,
                "the running gateway does not use the installed entry point")
        if dispatch_pi:
            hc, executable, supervisor_cli = dispatch_pi
            require(supervisor_cli.is_absolute() and supervisor_cli.is_file() and os.access(supervisor_cli, os.X_OK),
                    "ordinary cloud dispatch requires the absolute native executable")
            sys.path.insert(0, str(ROOT / "tests/fixtures"))
            try:
                if claude_pi:
                    from private_claude_pi_dispatch import exercise_ordinary
                else:
                    from private_codex_pi_dispatch import exercise_ordinary
            finally:
                sys.path.pop(0)
        else:
            hc, executable = native_worker
        require(hc.is_file() and os.access(hc, os.X_OK), "private Herdr launcher is not executable")
        if native_pi:
            runpy.run_path(str(installed / "hos_pi_worker.py"))["package_cli"](executable)
        else:
            opencode = runpy.run_path(str(Path(__file__).with_name("gufo-managed-opencode-restart.py")))
            opencode["verify_open_code"](executable)

    def selected_profile():
        return profile_contract(
            requested, gateway_env, unit_fields("hos-gateway.service", "EnvironmentFiles"),
            unit_fields("hos-gpu.service", "Environment", "EnvironmentFiles", "PassEnvironment", "UnsetEnvironment"),
            environment(hos["ctl"]("show-environment").stdout.splitlines()),
        )

    profile, home, override = selected_profile()
    runtime = Path(gateway_env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    require(home == hos["HOME"] and runtime.is_absolute() and runtime.resolve() == hos["STATE"].parent.resolve(),
            "gateway and probe must share the same HOS home and runtime lease directory")
    config_hash = hashlib.sha256(profile.read_bytes()).hexdigest()
    os.environ["HOS_HOST_ENV"] = str(profile)
    os.environ.pop("HOS_WARM_TTL", None)
    env = hos["host_env"]()
    if watchdog:
        require(60000 <= native_watchdog_ms <= 2147483647
                and hos["gpu_stall_timeout_ms"](env) == native_watchdog_ms,
                "the selected profile does not match the requested positive native watchdog timeout")
    require(not operator_default or env.get("HOS_GPU_WORKER_HARNESS") == "pi",
            "the selected profile must opt in to the Pi operator default")
    if verify_overflow:
        require(cancel_pending and requested is not None and override is not None and hos["gpu_max_pending"](env) == 1,
                "the overflow trial needs an explicitly selected private profile with HOS_GPU_MAX_PENDING=1")
    relative = Path(env.get("GUFO_MODEL_REL") or "")
    require((hos["gpu_quantization"](env), hos["gpu_context"](env), hos["gpu_sessions"](env),
             hos["gpu_speculative"](env), hos["gpu_vision"](env)) == (quantization, context, 1, "mtp", False)
            and relative.name.lower() == shard and not relative.is_absolute() and ".." not in relative.parts,
            f"profile must be pinned Qwen4 {quantization} {context} one-slot MTP text")
    floor = hos["mem_floor_gib"](env)
    ttl = float(env.get("HOS_WARM_TTL") or gateway_env.get("HOS_WARM_TTL") or 120)
    require(5 <= ttl <= 180, "expected a managed gateway warm TTL between 5 and 180 seconds")

    with ExitStack() as owner_slot:
        if agent_fd is None:
            hos["acquire"](owner_slot, ["agent-gpu"])
        else:
            owner_slot.callback(os.close, agent_fd)
        cold = status()
        require(not cold["held"] and cold["active"] == 0 and gpu_epoch()[0] in {"inactive", "failed"}
                and hos["lease_status"]("gpu") == "free" and not hos["preempt_requested"]("gpu")
                and not hos["shared_active"]("gpu"), "GPU lane is not cold, free and unreserved")
        hos["assert_off"]("gpu")
        if native_worker or watchdog:
            holders = subprocess.run(["/usr/bin/fuser", "/dev/kfd"], capture_output=True, timeout=5)
            require(holders.returncode == 1 and not (holders.stdout or holders.stderr),
                    "the cold GPU has unrelated or unverifiable HIP holders")
        nonce = uuid.uuid4().hex[:8].upper()
        name = f"{quantization}-sharing-probe-{nonce.lower()}"
        invocation = None
        require_idle_unreserved = False

        def verify_gateway():
            require(gateway_epoch() == initial_gateway and selected_profile() == (profile, home, override)
                    and hashlib.sha256(profile.read_bytes()).hexdigest() == config_hash,
                    "installed gateway or profile changed")

        def keep_owner():
            verify_gateway()
            require(not hos["preempt_requested"]("gpu") and hos["lease_status"]("gpu") == "held"
                    and status()["held"], "the installed gateway no longer owns this unreserved lane")

        def demand():
            nonlocal invocation
            verify_gateway()
            request(gateway_port, "/ready", timeout=315)
            state, selected = gpu_epoch()
            require(state == "active" and selected is not None and selected != invocation and status()["held"]
                    and hos["lease_status"]("gpu") == "held", "could not attribute the demand-start to the managed gateway")
            invocation = selected
            verify_gateway()
            gpu = unit_fields("hos-gpu.service", "ActiveState", "InvocationID", "MainPID")
            pid = int(gpu.get("MainPID") or 0)
            require(pid > 0 and gpu.get("ActiveState") == "active" and gpu.get("InvocationID") == invocation,
                    "the managed GPU invocation changed before verification")
            argv = os.fsdecode(Path(f"/proc/{pid}/cmdline").read_bytes()).rstrip("\0").split("\0")
            verify_gpu_process(gpu, invocation, process_environment(pid), argv, home, override, relative, context=context)
            if verify_overflow:
                require([arg for option, arg in zip(argv, argv[1:]) if option == "--max-pending"] == ["1"],
                        "the managed GPU invocation did not attest exactly one pending request")
            require(gpu_epoch() == ("active", invocation), "the managed GPU invocation changed after verification")
            code, raw = hos["gufo_probe"]("/props")
            props = hos["telemetry_json"](raw)
            identity = hos["gufo_model_info"](raw)
            model_path = props.get("model_path") if isinstance(props, dict) else None
            require(code == 200 and identity == {"model": MODEL, "context_per_slot_tokens": context,
                                                 "configured_slots": 1, "vision": False}
                    and isinstance(model_path, str) and Path(model_path) == Path("/models") / relative
                    and "0.41.0" in str(props.get("build_info", "")),
                    "the ready Gufo service differs from the frozen profile")
            return invocation

        try:
            demand()
            def sample():
                require(gateway_epoch() == initial_gateway and gpu_epoch() == ("active", invocation)
                        and not hos["preempt_requested"]("gpu") and hos["lease_status"]("gpu") == "held",
                        "managed gateway or GPU invocation or lease changed during the trial")
                observed = status()
                mem = hos["mem_available_gib"]()
                m_code, metrics = hos["gufo_probe"]("/metrics")
                s_code, slots = hos["gufo_probe"]("/slots")
                pending = hos["gufo_metric_totals"](metrics)["queued_requests"]
                slot = hos["gufo_slot_totals"](slots)
                require(observed["held"] and mem >= floor and (m_code, s_code) == (200, 200)
                        and slot["slots"] == 1 and type(pending) is int,
                        f"managed sampler lost proof (held={observed['held']}, memory={mem:.2f} GiB, "
                        f"metrics_status={m_code}, slots_status={s_code}, slots={slot['slots']}, pending={pending})")
                counts = {"active": observed["active"], "pending": pending, "processing": slot["processing_slots"],
                          "memory": mem}
                if (cancel_pending or inflight_pi or dispatch_pi) and counts["processing"] == 1:
                    counts["task_id"] = hos["telemetry_json"](slots)[0].get("id_task")
                return counts

            if watchdog:
                owner = hos["pi_shared_gpu_identity"]()
                require(owner["unit"][0] == invocation, "Gufo belongs to a different unit invocation")
                native_pid = owner["gufo"][1]
                argv = os.fsdecode(Path(f"/proc/{native_pid}/cmdline").read_bytes()).rstrip("\0").split("\0")
                verify_native_watchdog(argv, native_watchdog_ms)
                require(hos["pi_shared_gpu_identity"]() == owner, "Gufo changed during watchdog attestation")
                result = marker_request(gateway_port, f"HOS-WATCHDOG-A-{nonce}", records=64, minimum_tokens=256)
                counts = sample()
                require(hos["pi_shared_gpu_identity"]() == owner
                        and all(counts[key] == 0 for key in ("active", "processing", "pending")),
                        "the attested Gufo invocation changed or did not drain after the marker")
                result.update(native_watchdog_ms=native_watchdog_ms, timer_expiry_exercised=False)
            elif dispatch_pi:
                cli = {"claude" if claude_pi else "codex": supervisor_cli}
                result = exercise_ordinary(restart=preflight["RESTART"], hos=hos, installed=installed, hc=hc,
                                           package=executable, profile=profile, runtime=runtime, invocation=invocation,
                                           keep_owner=keep_owner, sample=sample, **cli)
            elif inflight_pi:
                result = handback["exercise"](restart=preflight["RESTART"], hos=hos, installed=installed,
                                              hc=hc, package=executable, profile=profile, runtime=runtime,
                                              invocation=invocation, nonce=nonce, keep_owner=keep_owner, sample=sample,
                                              codex_ack=codex_ack)
            elif native_pi:
                result = preflight["RESTART"]["exercise"](
                    hos=hos, installed=installed, hc=hc, package=executable, profile=profile, runtime=runtime,
                    old_invocation=invocation, nonce=nonce, keep_owner=keep_owner, status=status,
                    sample=sample, demand_replacement=demand if process_loss else None, healthy=bool(shared_pi),
                    operator_default=operator_default,
                )
            elif opencode_loss:
                result = opencode["exercise"](
                    restart=preflight["RESTART"], hos=hos, installed=installed, hc=hc, executable=executable,
                    profile=profile, runtime=runtime, old_invocation=invocation, nonce=nonce,
                    keep_owner=keep_owner, status=status, sample=sample, demand_replacement=demand,
                )
            else:
                with ExitStack() as worker:
                    attached = hos["shared_attach"]("gpu", SimpleNamespace(name=name), "worker")
                    worker.callback(hos["shared_unregister"], attached)
                    require(attached == name and hos["shared_names"]("gpu") == [name], "expected exactly one probe registration")
                    if cancel_pending:
                        result = measure_pending_cancel(sample, gateway_port, nonce, verify_overflow=verify_overflow)
                    else:
                        result = measure_pair(sample, lambda marker: marker_request(gateway_port, marker), nonce)
            require(not hos["shared_active"]("gpu"), "shared worker registration remains after the probe")
            require_idle_unreserved = bool(shared_pi or opencode_loss or inflight_pi or dispatch_pi or watchdog)
        finally:
            # Release the registration before waiting. The gateway owns the model and unloads through its normal TTL.
            def assert_released():
                hos["assert_off"]("gpu")
                require(hos["lease_status"]("gpu") == "free", "GPU lease did not release")

            def unreserved_idle():
                return not hos["preempt_requested"]("gpu") and not hos["shared_active"]("gpu")

            # A failed exercise can still have an owned request draining.
            idle_check = unreserved_idle if require_idle_unreserved else None
            release(status, gpu_epoch, assert_released, gateway_epoch, initial_gateway, invocation, ttl + 55,
                    idle_check=idle_check)
        if shared_pi or inflight_pi or dispatch_pi:
            expected_posts = 1 if dispatch_pi else 3 if inflight_pi else 2
            require(preflight["RESTART"]["request_ids"](invocation, expected_posts) == result["request_ids"],
                    "installed Pi request identities changed before idle unload")
            result["request_ids_verified_after_unload"] = True
            if agent_fd is not None:
                result["managed_gateway_experiment_agent_slot"] = True
        if watchdog:
            result["request_id"], = preflight["RESTART"]["request_ids"](invocation, 1)
        if opencode_loss:
            for leg in ("old", "replacement"):
                identifiers = result[f"{leg}_request_ids"]
                require(preflight["RESTART"]["request_ids"](result[f"{leg}_invocation"], len(identifiers)) == identifiers,
                        "OpenCode request identities changed before idle unload")
            require(not hos["shared_active"]("gpu") and not hos["preempt_requested"]("gpu"),
                    "the disposed OpenCode lane is still registered or reserved")
            result["request_ids_verified_after_unload"] = True
    if opencode_loss:
        require(hos["lease_status"]("gpu") == hos["lease_status"]("agent-gpu") == "free",
                "the ordinary GPU and agent GPU leases did not both release")
        require(gateway_epoch() == initial_gateway and not status()["held"], "the installed gateway changed at cleanup")
        result["gpu_and_agent_gpu_leases_released"] = True
    if dispatch_pi:
        require(hos["lease_status"]("gpu") == "free" and hos["lease_status"]("agent-gpu") == "held"
                and gateway_epoch() == initial_gateway and not status()["held"],
                "the ordinary GPU did not unload while the experiment owner retained its slot")
        result["agent_slot_held_by_experiment_at_unload"] = True
    require(hashlib.sha256(profile.read_bytes()).hexdigest() == config_hash, "profile changed during the trial")
    if native_worker:
        require(preflight["verify_assets"](installed, **asset_options) == installed_assets,
                "installed native worker assets changed during the trial")
        result["installed_asset_sha256"] = installed_assets
    return {**result, "gpu_invocation": invocation, "gateway_invocation": initial_gateway[0],
            "profile_source": "explicit" if override else "installed-default", "profile_sha256": config_hash,
            "memory_floor_gib": floor, "gpu_released": True, "passed": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-managed-window", action="store_true", help="confirm a dedicated live HOS benchmark window")
    parser.add_argument("--profile", type=Path, help="optionally assert the absolute profile path selected by both units")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--native-watchdog-ms", type=int, help="attest a positive timeout in Gufo and verify one marker")
    modes.add_argument("--cancel-pending", action="store_true", help="qualify cancellation of one queued request")
    parser.add_argument("--verify-overflow", action="store_true", help="also require 429 from a private one-request queue")
    modes.add_argument("--process-loss", action="store_true", help="cut only the test Gufo process during a native Pi turn")
    modes.add_argument("--shared-pi", action="store_true", help="verify two healthy native Pi turns on one installed invocation")
    modes.add_argument("--pi-inflight-handback", action="store_true",
                       help="verify one approved handback during native Pi inference on the installed gateway")
    modes.add_argument("--pi-codex-ack", type=Path, metavar="CODEX",
                       help="verify Pi handback and acknowledge its report with an isolated native Codex resume")
    modes.add_argument("--pi-claude-dispatch", type=Path, metavar="CLAUDE",
                       help="dispatch one approved Pi worker and acknowledge its report through native Claude")
    modes.add_argument("--pi-codex-dispatch", type=Path, metavar="CODEX",
                       help="dispatch one approved Pi worker and acknowledge its report through native Codex")
    modes.add_argument("--process-loss-opencode", action="store_true",
                       help="cut only the test Gufo process during a native OpenCode turn")
    parser.add_argument("--operator-default", action="store_true", help="omit --harness in the healthy shared Pi arm")
    parser.add_argument("--opencode", type=Path, help="absolute pinned native OpenCode 2.5.1 executable")
    parser.add_argument("--hc", type=Path, help="absolute Herdr CLI path for the disposable core")
    parser.add_argument("--pi-prefix", type=Path, help="absolute pinned Pi 1.10.0 npm prefix")
    args = parser.parse_args()
    if not args.approved_managed_window or (args.profile is not None and not args.profile.is_absolute()):
        parser.error("requires an approved managed window and an absolute --profile when supplied")
    if args.operator_default and not args.shared_pi:
        parser.error("--operator-default requires --shared-pi")
    if args.pi_codex_ack is not None and not args.pi_codex_ack.is_absolute():
        parser.error("--pi-codex-ack requires the absolute native Codex executable")
    if args.pi_claude_dispatch is not None and not args.pi_claude_dispatch.is_absolute():
        parser.error("--pi-claude-dispatch requires the absolute native Claude executable")
    if args.pi_codex_dispatch is not None and not args.pi_codex_dispatch.is_absolute():
        parser.error("--pi-codex-dispatch requires the absolute native Codex executable")
    if args.process_loss_opencode:
        if args.verify_overflow or args.pi_prefix is not None or not all(
            path is not None and path.is_absolute() for path in (args.hc, args.opencode)
        ):
            parser.error("--process-loss-opencode requires absolute --hc and --opencode")
    elif args.opencode is not None:
        parser.error("--opencode requires --process-loss-opencode")
    elif (args.process_loss or args.shared_pi or args.pi_inflight_handback or args.pi_codex_ack
          or args.pi_claude_dispatch or args.pi_codex_dispatch):
        if args.verify_overflow or not all(
            path is not None and path.is_absolute() for path in (args.hc, args.pi_prefix)
        ):
            parser.error("Pi modes require absolute --hc and --pi-prefix and run on their own")
    elif args.hc is not None or args.pi_prefix is not None:
        parser.error("--hc and --pi-prefix require a native worker mode")
    if (args.process_loss or args.process_loss_opencode) and (
            not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal")):
        parser.error("process loss needs Linux Python with pidfd support, such as /usr/bin/python3")

    def interrupt(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGHUP, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        process_loss = (args.hc, args.pi_prefix) if args.process_loss else None
        shared_pi = (args.hc, args.pi_prefix) if args.shared_pi else None
        extra_mode = {}
        if args.process_loss_opencode:
            extra_mode["opencode_loss"] = (args.hc, args.opencode)
        if args.pi_inflight_handback or args.pi_codex_ack:
            extra_mode["inflight_pi"] = (args.hc, args.pi_prefix)
        if args.pi_codex_ack:
            extra_mode["codex_ack"] = args.pi_codex_ack
        if args.pi_claude_dispatch:
            extra_mode["claude_pi"] = (args.hc, args.pi_prefix, args.pi_claude_dispatch)
        if args.pi_codex_dispatch:
            extra_mode["codex_pi"] = (args.hc, args.pi_prefix, args.pi_codex_dispatch)
        if args.native_watchdog_ms is not None:
            extra_mode["native_watchdog_ms"] = args.native_watchdog_ms
        report = live_probe(args.profile, args.cancel_pending, args.verify_overflow,
                            process_loss=process_loss, shared_pi=shared_pi, operator_default=args.operator_default,
                            **extra_mode)
    except KeyboardInterrupt:
        print("managed Q4 probe interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError, IndexError, KeyError,
            subprocess.SubprocessError, http.client.HTTPException) as error:
        print(f"managed Q4 probe: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
