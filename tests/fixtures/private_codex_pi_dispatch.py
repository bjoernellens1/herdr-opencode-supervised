"""One attested native Codex dispatch through the ordinary installed Pi gateway."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import threading
import time

from private_codex_attested_resume import CLOUD, PROJECT, provider, require, system_hooks
from private_codex_resume_pi import ACTION, NAME, ORDINARY_ANSWER, DelegationResponses, PiResume, ordinary_task


ROOT = Path(__file__).resolve().parents[2]


def ordinary_child(root, installed, package, core, outside):
    require(os.readlink("/proc/self/ns/net") != outside and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))
            and Path.home() == root / "codex-home" and not Path.home().exists()
            and all(key not in os.environ for key in ("OPENAI_API_KEY", "CODEX_HOME", "CODEX_API_KEY"))
            and not Path(os.environ["HOS_HOST_ENV"]).exists()
            and not (Path(os.environ["XDG_RUNTIME_DIR"]) / "bus").exists(),
            "ordinary Codex dispatch needs a private credential-free runtime")
    # The Codex MCP runner forwards only its approved environment. Resolve
    # Herdr normally from the fresh profile, with no inherited socket variable.
    config = Path.home() / ".config/herdr-core"
    config.mkdir(mode=0o700, parents=True)
    (config / "config.toml").write_text(f"socket = {json.dumps(str(root / 'hc.sock'))}\n")
    hos = runpy.run_path(str(installed / "hos"))
    with hos["authenticated_herdr_connection"](5) as (connection, deadline):
        require(hos["herdr_source_core"](connection, deadline) == core,
                "the private Codex runtime cannot authenticate its disposable Herdr core")
    trial = PiResume(root=root, repo=root / "repo", scripts=installed, worker=root / "checkout", package=package,
                     task=ordinary_task(), role="explorer", ordinary=True)
    require(trial.native("server", "status", "--json")["core"]["id"] == core,
            "the ordinary Codex launcher reached another Herdr core")
    with provider(DelegationResponses) as server:
        return trial.exercise(server, transcript_root=root / "home/.local/state/hos/assignments/.pi")


def sandbox_command(root, installed, hc, package, codex, profile, runtime, core):
    bwrap = shutil.which("bwrap")
    require(bwrap is not None, "ordinary Codex delegation requires Bubblewrap")
    passwd, hooks = root / "codex-passwd", root / "codex-hooks.json"
    passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::{root / 'codex-home'}:/bin/sh\n")
    hooks.write_text(json.dumps(system_hooks(str(installed))))
    return [
        bwrap, "--unshare-pid", "--unshare-ipc", "--unshare-net", "--die-with-parent", "--new-session",
        "--clearenv", "--proc", "/proc", "--dev", "/dev", "--dir", "/dev/shm", "--tmpfs", "/tmp",
        "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64", "--tmpfs", "/usr/local", "--dir", "/usr/local/bin",
        "--ro-bind", str(hc), "/usr/local/bin/hc", "--ro-bind", str(passwd), "/etc/passwd",
        "--ro-bind", str(hooks), "/etc/codex/hooks.json", "--bind", str(root), str(root),
        "--ro-bind", str(installed), str(installed), "--ro-bind", str(ROOT), "/benchmark",
        "--ro-bind", str(hc), str(hc), "--ro-bind", str(package), str(package), "--ro-bind", str(codex), "/codex",
        "--setenv", "HOME", str(root / "codex-home"), "--setenv", "TMPDIR", "/tmp",
        "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
        "--setenv", "HC_SOCKET", str(root / "hc.sock"), "--setenv", "HC_SESSION", root.name,
        "--setenv", "HOS_HC", str(hc), "--setenv", "XDG_RUNTIME_DIR", str(runtime),
        "--setenv", "HOS_HOST_ENV", str(profile), "--chdir", str(root), "--", "/usr/bin/python3", "-B",
        "/benchmark/tests/fixtures/private_codex_pi_dispatch.py",
        str(root), str(installed), str(package), core, os.readlink("/proc/self/ns/net"),
    ]


def exercise_ordinary(*, restart, hos, installed, hc, package, codex, profile, runtime,
                      invocation, keep_owner, sample):
    hc, package, codex = (path.resolve(strict=True) for path in (hc, package, codex))

    def lock_name(checkout):
        return "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]

    def after_stop(checkout):
        restart["await_evidence"](
            lambda: not hos["shared_active"]("gpu") and hos["lease_status"](lock_name(checkout)) == "free",
            "ordinary Codex delegation left a worker registration or checkout lock")

    with restart["worker_scope"](hc, profile, runtime, after_stop=after_stop) as (root, checkout, core, native, _run):
        db, checkout_stat = root / "supervisor/supervisor.db", checkout.stat()
        keep_owner()
        owner = hos["pi_shared_owner"]()
        require(owner["unit"][0] == invocation, "ordinary Codex dispatch did not acquire the approved gateway lane")
        restart["no_unrelated_hip_holders"](hos, owner["gufo"])
        restart["request_ids"](invocation, 0)
        command = sandbox_command(root, installed, hc, package, codex, profile, runtime, core)
        native_task, native_worker, attested_memory = None, None, []

        with ThreadPoolExecutor(max_workers=1) as executor:
            trial = executor.submit(subprocess.run, command, capture_output=True, text=True, timeout=100)
            while not trial.done():
                observed = sample()
                attested_memory.append(observed["memory"])
                if observed["processing"] == 1:
                    task = observed["task_id"]
                    require(type(task) is int and task >= 0 and native_task in (None, task),
                            "ordinary Gufo did not expose one stable native task ID")
                    registrations = [entry for entry in hos["shared_registry"]() if entry["backend"] == "gpu"]
                    if native_task is None and registrations and db.is_file():
                        registration, = registrations
                        pin, info = registration["pi"], db.stat()
                        authority = pin["authority"]
                        worker = native("get", authority["terminal"])
                        expected = {"project": PROJECT, "holder": CLOUD, "generation": 3, "core": core, "action_id": ACTION,
                                    "terminal": worker["address"], "database": str(db), "inode": [info.st_dev, info.st_ino]}
                        require(authority == expected and pin["owner"] == owner and pin["worktree"] == str(checkout)
                                and pin["checkout"] == [checkout_stat.st_dev, checkout_stat.st_ino]
                                and worker["state"] == "live" and worker["cwd"] == str(checkout)
                                and registration["name"] == worker["name"] == NAME and worker["pid"] == registration["pid"]
                                and hos["proc_start"](worker["pid"], live=True) == registration["start"]
                                and hos["lease_status"](lock_name(checkout)) == "held",
                                "the installed Gufo slot did not belong to the approved Codex worker")
                        native_task, native_worker = task, worker["address"]
                time.sleep(.05)
            result = trial.result()
        if result.returncode:
            workers = native("ls", "--all", "--label", f"hos-action={ACTION}")["terminals"]
            tail = native("read", workers[0]["address"], "--lines", "12")["text"][-500:] if len(workers) == 1 else ""
            raise RuntimeError(f"private ordinary Codex dispatch failed: {result.stderr.strip()[-600:]}\n{tail}")
        proof = json.loads(result.stdout)
        require(native_task is not None and proof["verified"] and proof["report_acknowledged_by"] == CLOUD
                and proof["report_acknowledged_generation"] == 3 and proof["pi_workers_launched"] == 1
                and proof["spawn_reference"] == f"{core}:{native_worker}",
                "ordinary Codex did not dispatch and acknowledge the exact sampled Pi worker")
        request_ids = restart["request_ids"](invocation, 1)
        keep_owner()
        status = sample()
        require(hos["pi_shared_owner"]() == owner and not status["processing"] and not status["pending"] and not status["active"],
                "the ordinary gateway did not drain on its original Gufo owner")
    return {**proof, "request_ids": request_ids, "pi_requests": len(request_ids), "native_gufo_task_id": native_task,
            "minimum_available_memory_gib": round(min(attested_memory), 3),
            "ordinary_native_registration_verified": True, "private_core_and_checkout_lease_released": True}


def scripted_ordinary(host, hos, *, installed, hc, package, profile, codex):
    from private_hos_pi_launcher import INITIAL_LEAD, WORKER_SCOPE, check_scoped_physical_request

    restart = runpy.run_path(str(ROOT / "docs/bench/gufo-managed-worker-restart.py"))
    owner = hos.pi_shared_owner()
    invocation = owner["unit"][0]
    active = threading.Event()
    seen = threading.Event()
    sampled = False
    host.lease_names = ("gpu",)
    prompt = INITIAL_LEAD + WORKER_SCOPE + ordinary_task()

    def reply(handler, body, session):
        check_scoped_physical_request(body, prompt, "medium", 16384)
        require(not host.requests, "unexpected repeated scripted Pi request")
        host.requests.append(session)
        active.set()
        try:
            require(seen.wait(4), "outer scripted gateway was not sampled")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.end_headers()
            handler.emit(ORDINARY_ANSWER, "stop")
            handler.wfile.write(b"data: [DONE]\n\n")
        finally:
            active.clear()

    def sample():
        nonlocal sampled
        processing = int(active.is_set())
        if processing:
            # Keep the mock provider in flight until the next sample, after registration was verified.
            if sampled:
                seen.set()
            sampled = True
        return {"processing": processing, "active": len(hos.shared_registry()), "pending": 0,
                "task_id": 1, "memory": hos.mem_available_gib()}

    def request_ids(request_invocation, expected):
        require(request_invocation == invocation and len(host.requests) == expected and not host.errors,
                "private scripted request count or invocation changed")
        return [f"scripted-{index + 1}" for index in range(expected)]

    def check_private_owner(_hos=None, gufo=None):
        require(hos.pi_shared_owner() == owner and (gufo is None or gufo == owner["gufo"]),
                "private scripted gateway owner changed")

    host.provider_reply = reply
    restart.update(request_ids=request_ids, no_unrelated_hip_holders=check_private_owner)
    try:
        result = exercise_ordinary(restart=restart, hos=vars(hos), installed=installed, hc=hc, package=package, codex=codex,
                                   profile=profile, runtime=host.runtime, invocation=invocation,
                                   keep_owner=check_private_owner, sample=sample)
    except RuntimeError as error:
        if host.errors:
            raise RuntimeError(f"{error}\nprivate scripted gateway: {host.errors[0]}") from error
        raise
    result["scripted_task_id"] = result.pop("native_gufo_task_id")
    return {**result, "scripted_worker_gateway": True}


if __name__ == "__main__":
    root_path, installed_path, package_path, core_id, net_namespace = sys.argv[1:]
    try:
        print(json.dumps(ordinary_child(Path(root_path), Path(installed_path), Path(package_path), core_id, net_namespace)))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
