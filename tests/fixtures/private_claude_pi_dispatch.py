"""Native Pi worker evidence for Claude's private provider and operator resume."""

from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

from private_codex_resume_pi import PACKAGE, sha
from private_hos_pi_launcher import (HC, INITIAL_LEAD, MODEL_REL, SELF, WORKER_SCOPE, HostFixture,
                                     check_scoped_physical_request, gateway_call, physical_backend,
                                     private_gateway, require, wait_for)


MARKER = "HOS-RESUMED-CLAUDE-PI-37"
TASK = f"Return only {MARKER}. Use no tools and make no edits."
EFFORT, OUTPUT = "medium", 16384
PHYSICAL_TURN = (INITIAL_LEAD + WORKER_SCOPE + TASK, EFFORT, OUTPUT)
ROOT = Path(__file__).resolve().parents[2]
RESTART_PATH = ROOT / "docs/bench/gufo-managed-worker-restart.py"
ORDINARY_MARKER = "HOS-CLAUDE-PI-37"
ORDINARY_PROJECT = "native-claude-handback"
ORDINARY_ACTION = "fixture-approved-pi"


class PiDispatch:
    def __init__(self, run, supervisor, git, project, worker, spawn, sequence, *, physical=False, package=PACKAGE):
        self.run, self.supervisor, self.git = run, supervisor, git
        self.project, self.worker, self.spawn, self.sequence = project, worker, spawn, sequence
        self.action_id = spawn["action_id"]
        self.worktree_id = sha(os.fsencode(worker))
        self.physical = physical
        self.physical_registrations = 0
        self.package = package

    def native(self, *args):
        return json.loads(self.run("hc", *args))

    @contextlib.contextmanager
    def serve(self):
        home = Path.home()
        config = home / ".config/hos"
        config.mkdir(mode=0o700, parents=True)
        (config / "host.env").write_text(f"HOS_MEM_FLOOR_GIB=0\nGUFO_MODEL_REL={MODEL_REL}\n")
        root = Path("/scratch/gpu-fixture")
        root.mkdir(mode=0o700)
        host = HostFixture(root, shared=True, physical=self.physical)
        host.runtime = Path(f"/run/user/{os.getuid()}")
        host.runtime.chmod(0o700)
        host.native_scope, host.effort = self, EFFORT
        host.lease_names = ("gpu", "wt-" + hashlib.sha1(os.fsencode(self.worker)).hexdigest()[:16])
        self.host = host
        bin_dir = Path("/usr/local/bin")
        (bin_dir / "hc").symlink_to(HC)
        for binary, mode in (("systemctl", "--unit-shim"), ("podman", "--podman-shim")):
            shim = bin_dir / binary
            command = ("/usr/bin/env", f"FIXTURE_SYSTEMD_SOCKET={host.address}", "/usr/bin/python3", "-B", SELF, mode)
            shim.write_text("#!/bin/sh\n" + shlex.join(command) + ' "$@"\n')
            shim.chmod(0o700)
        backend = physical_backend(host) if self.physical else contextlib.nullcontext()
        with host.service(), backend, private_gateway(host, physical=self.physical) as (self.hos, lane):
            if self.physical:
                verify = lane.verify_pi_connection

                def verify_native_registration(registration, owner):
                    record = self.check_live_registration()
                    require(registration == (record["name"], record["pi"]["token"]) and owner == self.owner
                            and self.physical_registrations == 0,
                            "physical Pi dispatch did not use its sole approved registration")
                    verify(registration, owner)
                    self.physical_registrations += 1

                lane.verify_pi_connection = verify_native_registration
            require(gateway_call("/ready")[0] == 200 and host.held("gpu"), "private Q4 gateway did not acquire its lease")
            self.owner = self.hos.pi_shared_owner()
            self.native("server", "start", "--json")
            try:
                self.core = self.native("server", "status", "--json")["core"]["id"]
                yield self
            finally:
                self.native("server", "stop", "--json")
        require(not any(host.held(lease) for lease in host.lease_names) and host.gpu is None,
                "private Q4 gateway or leases survived teardown")

    def check_scope(self, directory, nonce):
        sidecar = directory / "pi-delegation.json"
        info, worker = sidecar.lstat(), self.worker.stat()
        expected = {"nonce": nonce, "action_id": self.action_id, "worktree": str(self.worker),
                    "package": str(self.package), "expected_head": self.spawn["expected_head"],
                    "worktree_identity": [worker.st_dev, worker.st_ino]}
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                and info.st_uid == os.geteuid() and json.loads(sidecar.read_bytes()) == expected,
                "operator staged a different or unprotected Pi scope")

    def action(self):
        return self.supervisor("action-status", self.action_id)

    def check_spawn(self, result):
        require(result == self.action() and result["state"] == "applied"
                and result["payload_sha256"] == self.approval["payload_sha256"]
                and result["generation"] == self.approval["generation"] == 3
                and result["checkpoint_sequence"] == self.sequence
                and re.fullmatch(rf"{self.core}:t[0-9a-z]+", result["reference"]),
                "Claude did not receive the exact checkpoint-bound native spawn receipt")

    def child(self, action):
        return self.native("get", action["reference"].split(":")[1], "--json")

    def check_live_registration(self):
        action = self.action()
        self.check_spawn(action)
        child = self.child(action)
        registration, = self.hos.shared_registry()
        require(child["pid"] == registration["pid"] and child["state"] == "live"
                and child["cwd"] == str(self.worker) and child["name"] == self.spawn["name"] and child.get("parent") is None
                and child["labels"] == {"hos-project": self.project, "hos-action": self.action_id,
                                        "hos-worktree": self.worktree_id}
                and registration["name"] == self.spawn["name"]
                and registration["pi"]["owner"] == self.owner == self.hos.pi_shared_owner()
                and all(self.host.held(lease) for lease in self.host.lease_names) and not self.host.held("agent-gpu")
                and not self.host.held("npu") and not self.host.held("agent-npu"),
                "native Pi child did not use the exact private gateway owner")
        return registration

    def pi_reply(self, handler, body, session):
        check_scoped_physical_request(body, *PHYSICAL_TURN)
        require(not self.host.requests, "unexpected repeated private Pi turn")
        self.check_live_registration()
        self.host.requests.append(session)
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        handler.emit(MARKER, "stop")
        handler.wfile.write(b"data: [DONE]\n\n")

    def finished_worker(self, original_report, timeout):
        action = self.action()

        def finished():
            child = self.child(action)
            if child["state"] == "finished":
                require(child.get("exit_code") == 0, "approved native Pi child exited unsuccessfully")
            return child["state"] == "finished" and child.get("exit_code") == 0

        wait_for(finished, "approved native Pi child did not finish", timeout=timeout)
        custody = self.supervisor("pi-custody", self.action_id)
        report, = [item for item in self.supervisor("inbox") if item["id"] != original_report]
        return action, custody, report

    def finish(self, original_report):
        action, custody, report = self.finished_worker(original_report, timeout=27 if self.physical else 12)
        if self.physical:
            require(self.physical_registrations == 1 and not self.host.requests,
                    "the approved physical Pi registration was not used exactly once")
            session = custody["session"]  # The host bridge independently binds the forwarded session to this value.
        else:
            session, = self.host.requests
        transcript, = (self.hos.ASSIGNMENTS / ".pi" / custody["job"] / "sessions").iterdir()
        data, info = transcript.read_bytes(), transcript.stat()
        require(custody["session"] == session == json.loads(data.splitlines()[0])["id"]
                and custody["evidence"] == [len(data), info.st_dev, info.st_ino, sha(data)]
                and custody["report_sha256"] == sha(report["body"].encode()) and custody["report_id"] == report["id"]
                and custody["reference"] == action["reference"] and report["generation"] == 3
                and report["body"].partition("\n")[2].strip() == MARKER and MARKER.encode() in data
                and not self.hos.shared_registry() and not self.host.held(self.host.lease_names[-1])
                and not self.host.errors and not self.git("-C", str(self.worker), "status", "--porcelain"),
                "Pi custody or exact lease cleanup failed")
        proof = {"pi_requests": 1, "pi_workers_launched": 1, "pi_spawn_reference": action["reference"],
                 "pi_session": session, "pi_report": report["id"], "checkpoint_sequence": self.sequence,
                 "private_gateway_and_leases_released": True}
        if self.physical:
            proof["pi_physical_registration_checked"] = True
        return proof, report


class OrdinaryPiDispatch(PiDispatch):
    """Validate the host-launched worker from Claude's private provider namespace."""

    def native(self, *args):
        return json.loads(self.run(os.environ["HOS_HC"], *args))

    def finish(self, original_report):
        action, custody, report = self.finished_worker(original_report, timeout=33)
        self.check_spawn(action)
        child = self.child(action)
        expected_labels = {"hos-project": self.project, "hos-action": self.action_id, "hos-worktree": self.worktree_id}
        require(child["labels"] == expected_labels and child["cwd"] == str(self.worker)
                and child["name"] == self.spawn["name"] and child.get("parent") is None,
                "ordinary Pi worker finished under a different native identity")
        transcripts = self.worker.parent / "home/.local/state/hos/assignments/.pi" / custody["job"] / "sessions"
        transcript, = transcripts.iterdir()
        restart = runpy.run_path(str(RESTART_PATH))
        session = custody["session"]
        identity, data, messages = restart["owned_transcript"](transcript, session)
        restart["committed_marker"](messages, ORDINARY_MARKER, phase="ordinary Claude delegation")
        require(custody["evidence"] == [len(data), *identity[1:], sha(data)]
                and custody["report_sha256"] == sha(report["body"].encode()) and custody["report_id"] == report["id"]
                and custody["reference"] == action["reference"] and report["generation"] == 3
                and report["body"].partition("\n")[2].strip() == ORDINARY_MARKER
                and self.git("-C", str(self.worker), "rev-parse", "HEAD") == self.spawn["expected_head"]
                and not self.git("-C", str(self.worker), "status", "--porcelain"),
                "ordinary Pi report, transcript or pinned checkout differed")
        return {"pi_workers_launched": 1, "pi_spawn_reference": action["reference"], "pi_report": report["id"],
                "pi_session": session, "pi_transcript_sha256": sha(data), "checkpoint_sequence": self.sequence}, report


def ordinary_child(root, installed, package, core, outside):
    from private_claude_handover import probe_handback_resume, require_private_runtime

    require_private_runtime(outside)
    require(Path.home() == root / "claude-home" and not Path.home().exists()
            and all(key not in os.environ for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CONFIG_DIR"))
            and not Path(os.environ["HOS_HOST_ENV"]).exists()
            and not (Path(os.environ["XDG_RUNTIME_DIR"]) / "bus").exists(),
            "ordinary Claude dispatch did not receive a fresh credential-free profile")
    hos = runpy.run_path(str(installed / "hos"))
    with hos["authenticated_herdr_connection"](5) as (connection, deadline):
        require(hos["herdr_source_core"](connection, deadline) == core,
                "the private Claude namespace cannot authenticate its approved disposable core")
    restart = runpy.run_path(str(RESTART_PATH))

    def trial(*args):
        worker = OrdinaryPiDispatch(*args, package=package)
        worker.core = core
        require(worker.native("server", "status", "--json")["core"]["id"] == core,
                "the ordinary Claude launcher reached a different native core")
        return worker

    task = restart["seed_marker_prompt"](ORDINARY_MARKER, padded=True)
    ordinary = SimpleNamespace(root=root, installed=installed, package=package, task=task, trial=trial)
    return probe_handback_resume(outside, pi_dispatch=True, ordinary=ordinary)


def sandbox_command(root, installed, hc, worker_asset, executable, profile, runtime, core, *,
                    entrypoint="private_claude_pi_dispatch.py", codex_hooks=None):
    bwrap = shutil.which("bwrap")
    require(bwrap is not None, "ordinary cloud delegation requires Bubblewrap")
    provider = "codex" if codex_hooks is not None else "claude"
    home = root / f"{provider}-home"
    passwd = root / f"{provider}-passwd"
    passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::{home}:/bin/sh\n")
    cli_mounts, path = [], "/usr/bin:/bin"
    if codex_hooks is not None:
        hooks = root / "codex-hooks.json"
        hooks.write_text(json.dumps(codex_hooks))
        cli_mounts = ["--ro-bind", str(hooks), "/etc/codex/hooks.json",
                      "--tmpfs", "/usr/local", "--dir", "/usr/local/bin", "--ro-bind", str(hc), "/usr/local/bin/hc"]
        path = "/usr/local/bin:" + path
    return [
        bwrap, "--unshare-pid", "--unshare-ipc", "--unshare-net", "--die-with-parent", "--new-session",
        "--clearenv", "--proc", "/proc", "--dev", "/dev", "--dir", "/dev/shm", "--tmpfs", "/tmp",
        "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
        "--bind", str(root), str(root), "--ro-bind", str(installed), str(installed),
        "--ro-bind", str(ROOT), "/benchmark", "--ro-bind", str(hc), str(hc),
        "--ro-bind", str(worker_asset), str(worker_asset), "--ro-bind", str(executable), f"/{provider}", *cli_mounts,
        "--setenv", "HOME", str(home), "--setenv", "TMPDIR", "/tmp",
        "--setenv", "PATH", path, "--setenv", "LANG", "C.UTF-8",
        "--setenv", "HC_SOCKET", str(root / "hc.sock"), "--setenv", "HC_SESSION", root.name,
        "--setenv", "HOS_HC", str(hc), "--setenv", "XDG_RUNTIME_DIR", str(runtime),
        # Only pass the path string. The production profile and runtime directory are not mounted.
        "--setenv", "HOS_HOST_ENV", str(profile), "--chdir", str(root),
        "--", "/usr/bin/python3", "-B", f"/benchmark/tests/fixtures/{entrypoint}",
        str(root), str(installed), str(worker_asset), core, os.readlink("/proc/self/ns/net"),
    ]


def exercise_ordinary(*, restart, hos, installed, hc, package, claude, profile, runtime,
                      invocation, keep_owner, sample):
    hc, package, claude = (path.resolve(strict=True) for path in (hc, package, claude))

    def lease_name(checkout):
        return "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]

    def after_stop(checkout):
        restart["await_evidence"](
            lambda: not hos["shared_active"]("gpu") and hos["lease_status"](lease_name(checkout)) == "free",
            "ordinary Claude delegation left a worker registration or checkout lock")

    with restart["worker_scope"](hc, profile, runtime, after_stop=after_stop) as (root, checkout, core, native, _run):
        db, checkout_stat = root / "supervisor/supervisor.db", checkout.stat()
        keep_owner()
        owner = hos["pi_shared_owner"]()
        require(owner["unit"][0] == invocation, "ordinary Claude delegation did not acquire the approved gateway lane")
        restart["no_unrelated_hip_holders"](hos, owner["gufo"])
        restart["request_ids"](invocation, 0)
        command = sandbox_command(root, installed, hc, package, claude, profile, runtime, core)
        native_task, attested_memory = None, []

        with ThreadPoolExecutor(max_workers=1) as executor:
            trial = executor.submit(subprocess.run, command, capture_output=True, text=True, timeout=105)
            while not trial.done():
                observed = sample()
                attested_memory.append(observed["memory"])
                if observed["processing"] == 1:
                    task = observed["task_id"]
                    require(type(task) is int and task >= 0 and native_task in (None, task),
                            "ordinary Gufo did not expose one stable native task ID")
                    registrations = [row for row in hos["shared_registry"]() if row["backend"] == "gpu"]
                    if native_task is None and registrations and db.is_file():
                        registration, = registrations
                        pin, info = registration["pi"], db.stat()
                        authority = pin["authority"]
                        worker = native("get", authority["terminal"])
                        expected = {"project": ORDINARY_PROJECT, "holder": "claude:private-resume", "generation": 3,
                                    "core": core, "action_id": ORDINARY_ACTION, "terminal": worker["address"],
                                    "database": str(db), "inode": [info.st_dev, info.st_ino]}
                        require(authority == expected and pin["owner"] == owner and pin["worktree"] == str(checkout)
                                and pin["checkout"] == [checkout_stat.st_dev, checkout_stat.st_ino]
                                and worker["state"] == "live" and worker["cwd"] == str(checkout)
                                and registration["name"] == worker["name"] == "fixture-pi-explorer"
                                and worker["pid"] == registration["pid"]
                                and hos["proc_start"](worker["pid"], live=True) == registration["start"]
                                and hos["lease_status"](lease_name(checkout)) == "held",
                                "the installed Gufo slot did not belong to the approved Claude worker")
                        native_task = task
                time.sleep(.05)
            result = trial.result()
        require(result.returncode == 0, f"private ordinary Claude dispatch failed: {result.stderr.strip()[-900:]}")
        proof = json.loads(result.stdout)
        require(native_task is not None and proof["ordinary_pi_report_acknowledgment"]
                and proof["report_acknowledged_generation"] == 3 and proof["pi_workers_launched"] == 1,
                "ordinary Claude dispatch did not verify processing and acknowledgment for exactly one Pi worker")
        request_ids = restart["request_ids"](invocation, 1)
        keep_owner()
        status = sample()
        require(hos["pi_shared_owner"]() == owner and not status["processing"]
                and not status["pending"] and not status["active"],
                "the ordinary gateway did not drain on its original Gufo owner")
    return {**proof, "request_ids": request_ids, "pi_requests": len(request_ids), "native_gufo_task_id": native_task,
            "minimum_available_memory_gib": round(min(attested_memory), 3),
            "ordinary_native_registration_verified": True, "private_core_and_checkout_lease_released": True}


if __name__ == "__main__":
    root_path, installed_path, package_path, core_id, net_namespace = sys.argv[1:]
    try:
        print(json.dumps(ordinary_child(Path(root_path), Path(installed_path), Path(package_path), core_id, net_namespace)))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
