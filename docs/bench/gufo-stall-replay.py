#!/usr/bin/env python3
"""Stage and replay the historical Q4 stall through the reserved managed GPU service."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
PACK = runpy.run_path(str(Path(__file__).with_name("gufo-stall-pack.py")))
UNIT = "hos-gpu.service"
ARMS = ("watchdog", "watchdog-disk-off", "watchdog-mtp-off")
PROGRESS_ARM = "progress-control"
COLD_CASE = "cold-progress"
# Historical one-slot Q4 prefills reached 2.95K tokens/s. This narrow band
# targets about 71–95 seconds of cold prefill with a 60-second watchdog.
COLD_TOKEN_WINDOW = (210000, 222000)
SHAPE_VERSION = "token-frontiers-initial-queue-v1"
OVERLAP = ("r3", "r4")
MODEL = "UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf"
PATH = re.compile(r"/[A-Za-z0-9_./-]+")
INVOCATION = re.compile(r"[a-f0-9]{32}")
REQUEST_ID = re.compile(r"r[1-9][0-9]{0,11}")
GIB = 1 << 30
IMAGE = re.compile(r"ghcr\.io/gufo-org/toolboxes/gufo-runtime(?::0\.41\.0)?@sha256:[a-f0-9]{64}")


def digest(body):
    return hashlib.sha256(body).hexdigest()


def write_json(path, value):
    with path.open("x") as stream:
        print(json.dumps(value, indent=2, allow_nan=False), file=stream)


def inputs(run_id, *, cold_prefill=False):
    if cold_prefill:
        return {COLD_CASE: PACK["wire"](PACK["cold_progress_request"](run_id, 1200000))}
    return {case: PACK["wire"](body)
            for case, body in PACK["synthetic_requests"](run_id, 1200000, "baseline") if case != COLD_CASE}


def shape_targets():
    rows = PACK["historical_evidence"]()["requests"]
    return {
        row["request"]: {key: row["completion"][key] for key in ("prompt_tokens", "cached_tokens", "generated_tokens")}
        if row["completion"] is not None else {"prompt_tokens": 25874, "cached_tokens": 25500, "generated_tokens": None}
        for row in rows
    }


def shape_manifest():
    return {"version": SHAPE_VERSION, "targets": shape_targets(), "overlap": list(OVERLAP),
            "replay_sha256": digest(Path(__file__).read_bytes()),
            "pack_sha256": digest(Path(PACK["__file__"]).read_bytes())}


def profile(model_root, image, arm, cache, mem_floor):
    context, speculative, disk, stall = PACK["ARMS"][arm]
    return {"GUFO_IMAGE": image, "GUFO_MODEL_DIR": str(model_root), "GUFO_MODEL_REL": MODEL,
            "HOS_GPU_QUANTIZATION": "q4", "HOS_GPU_CONTEXT": str(context), "HOS_GPU_SESSIONS": "1",
            "HOS_GPU_THINK": "off", "HOS_GPU_VISION": "0", "GUFO_SPECULATIVE": speculative,
            "HOS_GPU_CACHE_RAM_GIB": "12", "HOS_GPU_CACHE_RAM_RESERVE_GIB": "",
            "HOS_GPU_CACHE_DISK_GIB": str(disk), "HOS_GPU_STALL_TIMEOUT_MS": str(stall),
            "HOS_MEM_FLOOR_GIB": str(mem_floor), "HOS_REPLAY_CACHE": str(cache)}


def stage_launcher(source, container):
    anchors = {
        'cache="$HOME/.cache/hos/gufo/$namespace"': 'cache="${HOS_REPLAY_CACHE:?}/$namespace"',
        "--name hos-gufo --pull=never": f"--name {container} --pull=never",
    }
    for old, new in anchors.items():
        if source.count(old) != 1:
            raise ValueError("gpu-server staging anchor changed")
        source = source.replace(old, new)
    return source


def check_inputs(root, image, models, run_id):
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,48}", run_id):
        raise ValueError("use an alphanumeric or hyphen run ID")
    if not IMAGE.fullmatch(image):
        raise ValueError("pin the Gufo 0.41.0 image by digest")
    if not PATH.fullmatch(str(models)) or not PATH.fullmatch(str(root)) or root.is_relative_to(models):
        raise ValueError("use separate absolute model and replay paths suitable for systemd")
    shards = (MODEL, MODEL.replace("00001-of", "00002-of"))
    identity = {}
    for rel in shards:
        shard = models / rel
        if shard.resolve(strict=True) != shard or not shard.is_file():
            raise ValueError("both original Q4 shards must be local regular files")
        stat = shard.stat()
        identity[rel] = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
    return identity


def prepare(root, image, models, run_id, *, cold_prefill=False, historical_shape=False):
    if cold_prefill and historical_shape:
        raise ValueError("the historical shape and cold-prefill control are separate")
    identity = check_inputs(root, image, models, run_id)
    source = (ROOT / "scripts" / "gpu-server").read_text()
    stage_launcher(source, "hos-gufo-stall-preflight")
    root.mkdir(mode=0o700)
    requests = inputs(run_id, cold_prefill=cold_prefill)
    plan = {"arms": [PROGRESS_ARM] if cold_prefill else list(ARMS), "run_id": run_id, "image": image,
            "model_root": str(models), "launcher_sha256": digest(source.encode()), "model_identity": identity,
            "requests": {case: digest(body) for case, body in requests.items()}}
    if cold_prefill:
        plan["cold_token_window"] = list(COLD_TOKEN_WINDOW)
    if historical_shape:
        plan["historical_shape"] = shape_manifest()
    write_json(root / "plan.json", plan)


def control(*args, timeout=60):
    return subprocess.check_output(["systemctl", "--user", *args], text=True, timeout=timeout, stderr=subprocess.DEVNULL)


def service(*, timeout=60):
    fields = ("ActiveState", "InvocationID", "MainPID", "ExecMainCode", "ExecMainStatus")
    raw = control("show", UNIT, "--property=" + ",".join(fields), timeout=timeout)
    return dict(line.split("=", 1) for line in raw.splitlines())


def startup_invocation(previous, envfile):
    """Wait for Type=simple exec without adopting a replacement invocation."""
    deadline = time.monotonic() + 2
    expected = os.fsencode("HOS_HOST_ENV=" + str(envfile))
    invocation = None
    while (remaining := deadline - time.monotonic()) > 0:
        current = service(timeout=remaining)
        epoch = current.get("InvocationID", "")
        if invocation is not None and epoch != invocation:
            raise RuntimeError("managed GPU invocation changed during startup attribution")
        if INVOCATION.fullmatch(epoch) and epoch != "0" * 32 and epoch != previous:
            invocation = epoch
            pid = int(current.get("MainPID", "0"))
            if pid > 0 and current.get("ActiveState") in {"active", "activating"}:
                # MainPID can be present before exec makes its environment readable.
                with contextlib.suppress(FileNotFoundError, ProcessLookupError, PermissionError):
                    observed = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                    if [value for value in observed if value.startswith(b"HOS_HOST_ENV=")] == [expected]:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        confirmed = service(timeout=remaining)
                        if confirmed.get("InvocationID") != invocation:
                            raise RuntimeError("managed GPU invocation changed during startup attribution")
                        if (confirmed.get("MainPID") == current.get("MainPID")
                                and confirmed.get("ActiveState") in {"active", "activating"}):
                            return invocation
        time.sleep(min(.05, max(0, deadline - time.monotonic())))
    return None


def dropin_content(start, envfile, container, guard):
    return ("[Service]\nExecStart=\n"
            f"ExecCondition={guard}\n"
            f"ExecStart={start}\nEnvironment=HOS_HOST_ENV={envfile}\nRestart=no\n"
            "ExecStop=\nExecStopPost=\n"
            f"ExecStop=-/usr/bin/podman stop -t 15 {container}\n"
            f"ExecStopPost=-/usr/bin/podman rm -f {container}\n")


def container_absent(container):
    result = subprocess.run(["/usr/bin/podman", "container", "exists", container], timeout=10,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode != 1:
        raise RuntimeError("private replay container is still present or unverified")


@contextlib.contextmanager
def managed(hos, root, source, settings, container):
    marker = root / "runner.guard"
    with marker.open("x") as stream:
        guard = f"/usr/bin/test /proc/{os.getpid()}/fd/{stream.fileno()} -ef {marker}"
        with managed_invocation(hos, root, source, settings, container, guard) as invocation:
            yield invocation


@contextlib.contextmanager
def managed_invocation(hos, root, source, settings, container, guard):
    # This function is called only under the checked HOS GPU/NPU experiment leases.
    hos["assert_off"]("gpu")
    container_absent(container)
    envfile = root / "arm.env"
    envfile.write_text("".join(f"{key}={shlex.quote(value)}\n" for key, value in settings.items()))
    start = root / "gpu-server"
    start.write_text(stage_launcher(source, container))
    start.chmod(0o700)
    runtime = Path(os.environ["XDG_RUNTIME_DIR"])
    if runtime.resolve(strict=True) != runtime or not PATH.fullmatch(str(runtime)) or runtime.stat().st_uid != os.getuid():
        raise ValueError("unverified systemd user runtime directory")
    folder = runtime / "systemd/user/hos-gpu.service.d"
    folder.mkdir(parents=True, exist_ok=True)
    if folder.resolve(strict=True) != folder:
        raise ValueError("unexpected symlink in the runtime drop-in directory")
    dropin = folder / f"99-{container}.conf"
    content = dropin_content(start, envfile, container, guard)
    with dropin.open("x") as stream:
        stream.write(content)
        owner = os.fstat(stream.fileno())
    invocation = None
    original = os.environ.get("HOS_HOST_ENV")
    try:
        os.environ["HOS_HOST_ENV"] = str(envfile)
        control("daemon-reload")
        effective = control("show", UNIT, "--property=ExecStart,ExecStop,ExecStopPost,ExecCondition,Restart,DropInPaths")
        if (str(dropin) not in effective or f"path={start} ;" not in effective or "Restart=no\n" not in effective
                or f"{guard} ;" not in effective
                or f"stop -t 15 {container} ;" not in effective or f"rm -f {container} ;" not in effective):
            raise RuntimeError("private drop-in was not selected by systemd")
        hos["assert_off"]("gpu")
        before = service()
        if before.get("ActiveState") not in {"inactive", "failed"}:
            raise RuntimeError("GPU unit is no longer inactive before replay startup")
        try:
            control("start", UNIT)
        finally:
            invocation = startup_invocation(before.get("InvocationID"), envfile)
        if invocation is None:
            raise RuntimeError("private managed GPU invocation could not be verified")
        hos["ready"]("gpu")
        after = service()
        if after.get("ActiveState") != "active" or after.get("InvocationID") != invocation:
            raise RuntimeError("managed GPU invocation changed before replay readiness")
        yield invocation
    finally:
        if original is None:
            os.environ.pop("HOS_HOST_ENV", None)
        else:
            os.environ["HOS_HOST_ENV"] = original
        identity = dropin.stat(follow_symlinks=False)
        if ((identity.st_dev, identity.st_ino) != (owner.st_dev, owner.st_ino) or dropin.read_text() != content):
            raise RuntimeError("replay drop-in changed; cleanup ownership is unverified")
        current = service()
        if current.get("ActiveState") not in {"inactive", "failed"}:
            if invocation is None or current.get("InvocationID") != invocation:
                raise RuntimeError("unowned managed GPU invocation; replay left untouched")
            control("stop", UNIT)
        hos["assert_off"]("gpu")
        container_absent(container)
        dropin.unlink()
        control("daemon-reload")
        (root / "released").touch()


def measure(case, raw, seconds):
    cmd = ["curl", "--disable", "--noproxy", "*", "--proto", "=http", "--silent", "--no-buffer",
           "--include", "--connect-timeout", "5", "--max-time", str(seconds), "-H", "Content-Type: application/json",
           "--data-binary", "@-", "http://127.0.0.1:18080" + PACK["CHAT"]]
    started = time.monotonic()
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            proc.stdin.write(raw)
            proc.stdin.close()
            status = re.fullmatch(rb"HTTP/[0-9.]+ ([0-9]{3})[^\r\n]*\r?\n", proc.stdout.readline(1024))
            headers = http.client.parse_headers(proc.stdout) if status else {}
            request = headers.get("X-Request-ID", "")
            row = PACK["summarize_stream"](proc.stdout)
            if row["complete"]:
                proc.stdout.read(4096)
        finally:
            proc.stdout.close()
            try:
                code = proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                code = proc.wait()
    return {"case": case, "request": request if REQUEST_ID.fullmatch(request) else None,
            "status": int(status[1]) if status else None, "curl_status": code, "body_bytes": len(raw),
            "sha256": digest(raw), "wall_s": round(time.monotonic() - started, 3), **row}


def loss_evidence(invocation, request, stall_ms=300000):
    trace = subprocess.check_output(
        ["journalctl", "--user", "--no-pager", "-o", "cat", "-n", "500",
         "_SYSTEMD_INVOCATION_ID=" + invocation], text=True, timeout=10, stderr=subprocess.DEVNULL)
    latest = None
    matched = watchdog = False
    for line in trace.splitlines():
        if "event=received " in line and "method=POST " in line and f"path={PACK['CHAT']} " in line:
            received = re.search(r"\brequest=(r[1-9][0-9]{0,11})\b", line)
            latest = received[1] if received else None
        if "event=device_lost " in line and f"scheduler made no progress for {stall_ms} ms" in line:
            watchdog = True
            matched = request is not None and request == latest
    final = service()
    return {"matched_request": matched, "native_scheduler_timeout": watchdog,
            "same_invocation": final.get("InvocationID") == invocation,
            "exit_status": final.get("ExecMainStatus"), "exit_code": final.get("ExecMainCode"),
            "state": final.get("ActiveState")}


def recurred(rows, evidence):
    return (len(rows) == 9 and all(row["complete"] and row["error_code"] is None
                                  and not row["curl_status"] for row in rows[:-1])
            and rows[-1]["case"] == PACK["TARGET"] and rows[-1]["first_output_s"] is None
            and rows[-1]["error_code"] == "device_lost" and evidence.get("matched_request") is True
            and evidence.get("native_scheduler_timeout") is True and evidence.get("same_invocation") is True
            and evidence.get("exit_status") == "75" and evidence.get("exit_code") == "1"
            and evidence.get("state") in {"inactive", "failed"})


def rendered_cold_prompt(raw):
    transport = runpy.run_path(str(Path(__file__).with_name("gufo-token-count.py")))
    try:
        payload = transport["post"](18080, transport["COUNT_ROUTE"], raw, 10, max_request=PACK["MAX_COLD_BYTES"])
        return transport["rendered_count"](payload)
    except transport["ProbeFailure"] as exc:
        raise ValueError(f"native rendered prompt count failed: {exc.outcome}") from exc


def calibrate_cold_prompt(run_id, count=rendered_cold_prompt):
    low, high = 100000, PACK["MAX_COLD_BYTES"]
    checks = []
    for _ in range(8):
        size = (low + high) // 2
        raw = PACK["wire"](PACK["cold_progress_request"](run_id, size))
        tokens = count(raw)
        checks.append({"body_bytes": len(raw), "rendered_tokens": tokens})
        if COLD_TOKEN_WINDOW[0] <= tokens <= COLD_TOKEN_WINDOW[1]:
            return raw, {"rendered_tokens": tokens, "body_bytes": len(raw), "sha256": digest(raw), "checks": checks}
        if tokens < COLD_TOKEN_WINDOW[0]:
            low = size + 1
        else:
            high = size - 1
        if low > high:
            break
    raise ValueError("could not calibrate the bounded cold prompt in eight native count checks")


def calibrate_shape(run_id, count=rendered_cold_prompt):
    """Target historical rendered counts using only new synthetic messages."""
    history, bodies, receipt = [], {}, {}
    settings = PACK["fixture_settings"]()
    prior = 0
    for case, target in shape_targets().items():
        if case in OVERLAP:
            history = [{"role": "system", "content": f"{case} {SHAPE_VERSION} {run_id}. Synthetic scope only."}]
            prior = 0
        else:
            call_id = f"call_fixture_{case}"
            history.append({"role": "assistant", "content": None, "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": "fixture_record",
                 "arguments": json.dumps({"item": case})}}]})
        role = "user" if case in OVERLAP else "tool"
        message = {"role": role}
        if role == "tool":
            message["tool_call_id"] = call_id
        tokens = target["prompt_tokens"]
        tolerance = max(24, tokens // 200)
        low, high = 0, max(1024, (tokens - prior) * 7 + 512)
        for attempt in range(1, 9):
            size = (low + high) // 2
            message["content"] = f"Synthetic evidence {case}. " + PACK["filler"](size, case)
            suffix = [] if role == "user" else [{"role": "user", "content": f"Report the synthetic status for {case}."}]
            trajectory = [*history, message, *suffix]
            body = PACK["wire"]({**settings, "messages": trajectory,
                                 "max_completion_tokens": target["generated_tokens"] or 512})
            observed = count(body)
            if abs(observed - tokens) <= tolerance:
                bodies[case] = body
                history = trajectory
                prior = observed
                receipt[case] = {"target_prompt_tokens": tokens, "rendered_tokens": observed,
                                 "body_bytes": len(body), "sha256": digest(body), "count_checks": attempt}
                break
            if observed < tokens:
                low = size + 1
            else:
                high = size - 1
            if low > high:
                break
        else:
            raise ValueError(f"{case} could not approximate its historical rendered count in eight checks")
        if case not in bodies:
            raise ValueError(f"{case} has no bounded synthetic rendered-count match")
    return bodies, receipt


def overlap_pair(hos, invocation, mem_floor, bodies, submit=measure):
    def sample():
        if hos["gufo_service_epoch"]() != ("active", invocation) or hos["mem_available_gib"]() < mem_floor:
            raise ValueError("lost replay invocation or memory floor during initial overlap")
        metrics_code, metrics = hos["gufo_probe"]("/metrics")
        slots_code, slots = hos["gufo_probe"]("/slots")
        pending = hos["gufo_metric_totals"](metrics)["queued_requests"]
        counts = hos["gufo_slot_totals"](slots)
        processing = counts["processing_slots"]
        if (metrics_code, slots_code) != (200, 200) or counts["slots"] != 1 or pending not in (0, 1) or processing not in (0, 1):
            raise ValueError("unverified one-slot native queue telemetry")
        return processing, pending

    if sample() != (0, 0):
        raise ValueError("initial overlap requires an empty native slot and queue")
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(submit, "r3", bodies["r3"], 20)
        deadline = time.monotonic() + 8
        while not first.done() and time.monotonic() < deadline:
            if sample() == (1, 0):
                second = pool.submit(submit, "r4", bodies["r4"], 20)
                queued = False
                while not first.done() and not second.done() and time.monotonic() < deadline:
                    if sample() == (1, 1):
                        queued = True
                        break
                    time.sleep(.025)
                rows = [first.result(), second.result()]
                return rows, {"one_processing_one_pending": queued, "drained": sample() == (0, 0)}
            time.sleep(.025)
        return [first.result()], {"one_processing_one_pending": False, "drained": False}


def shape_frontiers(rows, calibration):
    targets = shape_targets()
    result = {}
    for row in rows:
        case, timing = row["case"], row["timings"]
        observed_cache = timing.get("cache_n")
        processed = timing.get("prompt_n")
        rendered = calibration[case]["rendered_tokens"]
        target_cache = targets[case]["cached_tokens"]
        result[case] = {"counted_prompt": rendered, "target_cached": target_cache,
                        "observed_cached": observed_cache,
                        "matches_count": observed_cache is not None and processed is not None
                        and observed_cache + processed == rendered,
                        "frontier_near": observed_cache is not None
                        and abs(observed_cache - target_cache) <= (64 if case in OVERLAP else 512)}
    return result


def cold_gates(row, tokens, same_invocation):
    watchdog_ms = PACK["ARMS"][PROGRESS_ARM][3]
    prefill = row["native_prefill"]
    timing = row["timings"]
    first_output = row["first_output_s"]
    return {
        "same_managed_invocation": same_invocation,
        "cold_prompt_matches_count": (COLD_TOKEN_WINDOW[0] <= tokens <= COLD_TOKEN_WINDOW[1]
                                      and timing.get("cache_n") == 0 and timing.get("prompt_n") == tokens
                                      and prefill.get("cache") == 0 and prefill.get("total") == tokens
                                      and prefill.get("processed") == tokens),
        "native_progress_crosses_watchdog": (prefill.get("updates", 0) >= 2
                                             and prefill["first_ms"] < watchdog_ms < prefill["last_ms"]),
        "first_output_after_watchdog": first_output is not None and first_output > watchdog_ms / 1000,
        "complete_generation": (row["status"] == 200 and row["request"] is not None and row["complete"]
                                and row["error_code"] is None and row["curl_status"] == 0
                                and 1 <= timing.get("predicted_n", 0) <= 16),
    }


def run_arm(hos, root, source, plan, arm, bodies, mem_floor, shape_calibration=None):
    scratch = Path(tempfile.mkdtemp(prefix=arm + "-", dir=root))
    cache = scratch / "cache"
    cache.mkdir(mode=0o700)
    settings = profile(plan["model_root"], plan["image"], arm, cache, mem_floor)
    attempted = False
    try:
        if int(settings["HOS_GPU_CACHE_DISK_GIB"]) and shutil.disk_usage(cache).free < 65 * GIB:
            raise RuntimeError("private cache filesystem needs 65 GiB available")
        hos["check_memory"]("gpu", settings)
        container = "hos-gufo-stall-" + scratch.name
        rows, evidence = [], {}
        qualification = {}
        attempted = True
        with managed(hos, scratch, source, settings, container) as invocation:
            deadline = time.monotonic() + 1200
            overlap = None
            if arm == PROGRESS_ARM:
                PACK["verify_arm"](arm, invocation)
                raw, calibration = calibrate_cold_prompt(plan["run_id"])
                write_json(root / f"{arm}-calibration.json", {"invocation": invocation, **calibration})
                bodies = {COLD_CASE: raw}
            if shape_calibration is not None:
                PACK["verify_arm"](arm, invocation)
                if arm == ARMS[0]:
                    calibrated, receipt = calibrate_shape(plan["run_id"])
                    bodies.update(calibrated)
                    shape_calibration.update(receipt)
                    write_json(root / f"{arm}-shape-calibration.json", {"invocation": invocation, "cases": receipt})
                if any(digest(raw) != shape_calibration[case]["sha256"] for case, raw in bodies.items()):
                    raise ValueError("calibrated historical shape bytes changed")
                PACK["verify_arm"](arm, invocation)
                first, overlap = overlap_pair(hos, invocation, mem_floor, bodies)
            else:
                first = []

            def requests():
                yield from first
                if overlap is not None and not all(overlap.values()):
                    return
                for case, body in bodies.items():
                    if overlap is not None and case in OVERLAP:
                        continue
                    PACK["verify_arm"](arm, invocation)
                    remaining = int(deadline - time.monotonic())
                    if remaining < 1:
                        return
                    yield measure(case, body, min(180 if arm == PROGRESS_ARM else 520, remaining))

            for row in requests():
                rows.append(row)
                write_json(root / f"{arm}-{row['case']}.json", {"invocation": invocation, **row})
                if row["error_code"] is not None or not row["complete"] or row["curl_status"]:
                    if row["error_code"] == "device_lost":
                        for _ in range(14):
                            if service().get("ActiveState") in {"inactive", "failed"}:
                                break
                            time.sleep(1)
                    evidence = loss_evidence(invocation, row["request"], PACK["ARMS"][arm][3])
                    break
            if arm == PROGRESS_ARM and rows:
                same_invocation = False
                if rows[0]["complete"] and rows[0]["error_code"] is None and not rows[0]["curl_status"]:
                    PACK["verify_arm"](arm, invocation)
                    same_invocation = True
                gates = cold_gates(rows[0], calibration["rendered_tokens"], same_invocation)
                qualification = {"cold_progress_qualified": all(gates.values()), "gates": gates}
        matched_recurrence = recurred(rows, evidence)
        if shape_calibration is not None:
            frontiers = shape_frontiers(rows, shape_calibration)
            anchors = list(bodies)[:-1] if matched_recurrence else list(bodies)
            shape_matched = all(overlap.values()) and all(
                case in frontiers and frontiers[case]["matches_count"] and frontiers[case]["frontier_near"]
                for case in anchors)
            qualification = {"historical_overlap": overlap, "historical_frontiers": frontiers,
                             "historical_shape_matched": shape_matched, "native_recurrence_evidence": matched_recurrence}
            if arm == ARMS[0]:
                matched_recurrence &= shape_matched
        outcome = {"arm": arm, "cases": len(rows), "completed": sum(
            bool(row["complete"] and row["error_code"] is None and not row["curl_status"]) for row in rows),
            "matched_recurrence": matched_recurrence, "service": evidence, **qualification}
        write_json(root / f"{arm}.json", outcome)
        return outcome
    finally:
        if not attempted or (scratch / "released").is_file():
            shutil.rmtree(scratch)
        else:
            print(f"Replay scratch retained pending cleanup verification: {scratch}", file=sys.stderr)


def live(root):
    hos = runpy.run_path(str(ROOT / "scripts" / "hos"))
    hos["require_exclusive_experiment_fds"]()
    plan = json.loads((root / "plan.json").read_text())
    identity = check_inputs(root, plan["image"], Path(plan["model_root"]), plan["run_id"])
    source = (ROOT / "scripts" / "gpu-server").read_text()
    cold_prefill = plan["arms"] == [PROGRESS_ARM]
    historical_shape = "historical_shape" in plan
    shape_calibration = {} if historical_shape else None
    arms = [PROGRESS_ARM] if cold_prefill else list(ARMS)
    bodies = inputs(plan["run_id"], cold_prefill=cold_prefill)
    if (plan["launcher_sha256"] != digest(source.encode()) or plan["arms"] != arms
            or plan["model_identity"] != identity
            or plan["requests"] != {case: digest(body) for case, body in bodies.items()}
            or (cold_prefill and plan.get("cold_token_window") != list(COLD_TOKEN_WINDOW))
            or (historical_shape and (cold_prefill or plan["historical_shape"] != shape_manifest()))):
        raise ValueError("prepared replay inputs changed")
    with (root / "run.started").open("x"):
        pass
    mem_floor = max(16, hos["mem_floor_gib"](hos["host_env"]()))
    baseline = run_arm(hos, root, source, plan, arms[0], bodies, mem_floor, shape_calibration)
    print(json.dumps(baseline), flush=True)
    if cold_prefill:
        return 0 if baseline.get("cold_progress_qualified") else 1
    if baseline["matched_recurrence"]:
        valid = True
        for arm in ARMS[1:]:
            outcome = run_arm(hos, root, source, plan, arm, bodies, mem_floor, shape_calibration)
            print(json.dumps(outcome), flush=True)
            valid &= outcome["matched_recurrence"] or outcome["completed"] == len(bodies)
        return 0 if valid else 1
    return 0 if baseline["completed"] == len(bodies) and baseline.get("historical_shape_matched", True) else 1


def interrupt(_signal, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--image")
    parser.add_argument("--models", type=Path)
    parser.add_argument("--run-id", default="q4-stall-replay")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cold-prefill", action="store_true", help="prepare a separate native cold-prefill control")
    mode.add_argument("--historical-shape", action="store_true", help="stage rendered-token and initial-queue matching")
    args = parser.parse_args()
    root = args.out.resolve()
    try:
        if args.action == "prepare":
            if not args.image or args.models is None:
                parser.error("prepare requires --image and --models")
            prepare(root, args.image, args.models.resolve(strict=True), args.run_id, cold_prefill=args.cold_prefill,
                    historical_shape=args.historical_shape)
            return 0
        if args.cold_prefill or args.historical_shape:
            parser.error("mode switches apply to prepare; run uses the staged plan")
        if not PATH.fullmatch(str(root)) or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
            raise ValueError("replay requires a private prepared directory")
        signal.signal(signal.SIGTERM, interrupt)
        return live(root)
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError, KeyError, http.client.HTTPException, subprocess.SubprocessError) as exc:
        print(f"stall replay: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
