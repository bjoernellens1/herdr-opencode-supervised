#!/usr/bin/env python3
"""Stage and replay the historical Q4 stall through the reserved managed GPU service."""

import argparse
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


def inputs(run_id):
    return {case: PACK["wire"](body)
            for case, body in PACK["synthetic_requests"](run_id, 1200000, "baseline") if case != "cold-progress"}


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


def prepare(root, image, models, run_id):
    identity = check_inputs(root, image, models, run_id)
    source = (ROOT / "scripts" / "gpu-server").read_text()
    stage_launcher(source, "hos-gufo-stall-preflight")
    root.mkdir(mode=0o700)
    write_json(root / "plan.json", {"arms": list(ARMS), "run_id": run_id, "image": image,
                                  "model_root": str(models), "launcher_sha256": digest(source.encode()),
                                  "model_identity": identity,
                                  "requests": {case: digest(body) for case, body in inputs(run_id).items()}})


def control(*args):
    return subprocess.check_output(["systemctl", "--user", *args], text=True, timeout=60, stderr=subprocess.DEVNULL)


def service():
    fields = ("ActiveState", "InvocationID", "MainPID", "ExecMainCode", "ExecMainStatus")
    return dict(line.split("=", 1) for line in control("show", UNIT, "--property=" + ",".join(fields)).splitlines())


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
    before = service()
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
        try:
            control("start", UNIT)
        finally:
            after = service()
            epoch = after.get("InvocationID", "")
            pid = int(after.get("MainPID", "0"))
            if pid > 0 and INVOCATION.fullmatch(epoch) and epoch != before.get("InvocationID"):
                with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                    if os.fsencode("HOS_HOST_ENV=" + str(envfile)) in (
                            Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")):
                        invocation = epoch
        if invocation is None:
            raise RuntimeError("private managed GPU invocation could not be verified")
        hos["ready"]("gpu")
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


def loss_evidence(invocation, request):
    trace = subprocess.check_output(
        ["journalctl", "--user", "--no-pager", "-o", "cat", "-n", "500",
         "_SYSTEMD_INVOCATION_ID=" + invocation], text=True, timeout=10, stderr=subprocess.DEVNULL)
    latest = None
    matched = watchdog = False
    for line in trace.splitlines():
        if "event=received " in line and "method=POST " in line and f"path={PACK['CHAT']} " in line:
            received = re.search(r"\brequest=(r[1-9][0-9]{0,11})\b", line)
            latest = received[1] if received else None
        if "event=device_lost " in line and "scheduler made no progress for 300000 ms" in line:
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


def run_arm(hos, root, source, plan, arm, bodies, mem_floor):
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
        attempted = True
        with managed(hos, scratch, source, settings, container) as invocation:
            deadline = time.monotonic() + 1200
            for case, body in bodies.items():
                PACK["verify_arm"](arm, invocation)
                remaining = int(deadline - time.monotonic())
                if remaining < 1:
                    break
                row = measure(case, body, min(520, remaining))
                rows.append(row)
                write_json(root / f"{arm}-{case}.json", {"invocation": invocation, **row})
                if row["error_code"] is not None or not row["complete"] or row["curl_status"]:
                    if row["error_code"] == "device_lost":
                        for _ in range(14):
                            if service().get("ActiveState") in {"inactive", "failed"}:
                                break
                            time.sleep(1)
                    evidence = loss_evidence(invocation, row["request"])
                    break
        outcome = {"arm": arm, "cases": len(rows), "completed": sum(
            bool(row["complete"] and row["error_code"] is None and not row["curl_status"]) for row in rows),
            "matched_recurrence": recurred(rows, evidence), "service": evidence}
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
    bodies = inputs(plan["run_id"])
    if (plan["launcher_sha256"] != digest(source.encode()) or plan["arms"] != list(ARMS)
            or plan["model_identity"] != identity
            or plan["requests"] != {case: digest(body) for case, body in bodies.items()}):
        raise ValueError("prepared replay inputs changed")
    with (root / "run.started").open("x"):
        pass
    mem_floor = max(16, hos["mem_floor_gib"](hos["host_env"]()))
    baseline = run_arm(hos, root, source, plan, ARMS[0], bodies, mem_floor)
    print(json.dumps(baseline), flush=True)
    if baseline["matched_recurrence"]:
        valid = True
        for arm in ARMS[1:]:
            outcome = run_arm(hos, root, source, plan, arm, bodies, mem_floor)
            print(json.dumps(outcome), flush=True)
            valid &= outcome["matched_recurrence"] or outcome["completed"] == len(bodies)
        return 0 if valid else 1
    return 0 if baseline["completed"] == len(bodies) else 1


def interrupt(_signal, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--image")
    parser.add_argument("--models", type=Path)
    parser.add_argument("--run-id", default="q4-stall-replay")
    args = parser.parse_args()
    root = args.out.resolve()
    try:
        if args.action == "prepare":
            if not args.image or args.models is None:
                parser.error("prepare requires --image and --models")
            prepare(root, args.image, args.models.resolve(strict=True), args.run_id)
            return 0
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
