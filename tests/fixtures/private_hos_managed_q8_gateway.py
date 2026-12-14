#!/usr/bin/env python3
"""Qualify one private native takeover through the already selected installed Q8 gateway."""

import argparse
from contextlib import ExitStack, suppress
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import signal
import stat
import subprocess as sp
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch
import uuid

from native_opencode_readiness import fixture_env, marker_ready
from private_hos_activation import CLOUD, DELEGATION_SCOPE, LOCAL, PROJECT, SCRIPTS, load_launcher
from private_hos_continuation import HANDOVER_TOOL, Trial, contains_json_object, prompt_for, receipt_for
from private_hos_scoped_q8_worker import native_export, run_scoped_worker

ROOT = SCRIPTS.parent
CONTEXT = 262144
MODEL = "hos-qwen4"
Q8_SHARD = "qwen4-35b-a3b-ud-q8_k_xl-00001-of-00002.gguf"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def verify_export(snapshot, session, checkout, marker, expected_handover):
    info, messages = snapshot["info"], snapshot["messages"]
    require(info["id"] == session and info["location"]["directory"] == str(checkout)
            and info["outcome"] == "succeeded", "OpenCode export identity or outcome differs")
    require([row["type"] for row in messages] == ["user", "assistant", "assistant", "idle"]
            and messages[-1]["outcome"] == "succeeded", "expected exactly one successful native user turn")
    user, read, reply, _ = messages
    require(user["text"].rstrip() == prompt_for(marker) and marker not in user["text"],
            "the native prompt changed or exposed the approved task ID")
    for result in (read, reply):
        require(result["agent"] == "hos-local-supervisor" and result["model"]["providerID"] == "hos-gpu"
                and result["model"]["id"] == "worker" and type(result["time"].get("completed")) is int,
                "unexpected native assistant identity or incomplete response")
    require(read["rawFinish"] == "tool_calls" and reply["rawFinish"] == "stop",
            "model did not finish one handover call followed by one response")
    call, = [part for part in read["content"] if part["type"] == "tool"]
    state = call["state"]
    require(call["name"] == HANDOVER_TOOL and state["status"] == "completed" and state["input"] == {"verify": True}
            and contains_json_object(state["content"], expected_handover),
            "native assistant did not consume the exact verified checkpoint")
    require(all(part["type"] in {"reasoning", "tool"} for part in read["content"])
            and all(part["type"] in {"reasoning", "text"} for part in reply["content"])
            and "".join(part["text"] for part in reply["content"] if part["type"] == "text").strip() == receipt_for(marker),
            "visible reply differed or the model attempted an additional action")


def owns_gpu_lock(state, pid):
    lock = (state / "gpu.lock").stat()
    device = os.major(lock.st_dev), os.minor(lock.st_dev), lock.st_ino
    for line in Path("/proc/locks").read_text().splitlines():
        fields = line.split()
        if fields[1:5] == ["FLOCK", "ADVISORY", "WRITE", str(pid)]:
            major, minor, inode = fields[5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == device:
                return True
    return False


def metric_boundary(path):
    with suppress(FileNotFoundError):
        baseline = path.lstat()
        require(stat.S_ISREG(baseline.st_mode), "installed gateway metrics path is not a regular file")
        return (baseline.st_dev, baseline.st_ino), baseline.st_size
    return None, 0


def gpu_receipts_after(path, boundary):
    identity, offset = boundary
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and identity in (None, (info.st_dev, info.st_ino))
                and 0 <= info.st_size - offset <= 65536, "gateway metrics changed or exceeded the private window")
        stream.seek(offset)
        raw = stream.read(info.st_size - offset)
    rows = [json.loads(row) for row in raw.split(b"\n")[:-1]]
    require(all(isinstance(row, dict) for row in rows), "malformed body-free gateway receipt")
    return sum(row.get("backend") == "gpu" and row.get("source") == "agent" and row.get("status") == 200
               for row in rows)


class InstalledLane:
    def __init__(self, path, digest):
        self.hos = runpy.run_path(str(SCRIPTS / "hos"))
        self.guard = runpy.run_path(str(ROOT / "docs/bench/gufo-managed-q4-sharing.py"))
        self.verify_props = runpy.run_path(str(ROOT / "docs/bench/gufo-prefix-budget.py"))["verify_props"]
        self.gateway = self.gateway_epoch()
        self.gateway_env = self.guard["process_environment"](self.gateway[1])
        self.profile, self.home, self.override = self.selected_profile(path)
        self.digest = digest
        require(sha(self.profile.read_bytes()) == digest, "candidate profile digest differs")
        self.runtime = Path(self.gateway_env.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
        require(self.home == self.hos["HOME"] and self.runtime.is_absolute()
                and self.runtime.resolve() == self.hos["STATE"].parent.resolve(),
                "probe and installed gateway must share the HOS runtime lease directory")
        with patch.dict(os.environ, {"HOS_HOST_ENV": str(self.profile)}):
            self.settings = self.hos["host_env"]()
        settings = self.settings
        self.relative = Path(settings.get("GUFO_MODEL_REL") or "")
        require((self.hos["gpu_quantization"](settings), self.hos["gpu_context"](settings),
                 self.hos["gpu_sessions"](settings), self.hos["gpu_speculative"](settings),
                 self.hos["gpu_vision"](settings)) == ("q8", CONTEXT, 1, "mtp", False)
                and self.relative.name.lower() == Q8_SHARD and not self.relative.is_absolute()
                and ".." not in self.relative.parts and settings.get("HOS_FAILOVER_GPU_QUALIFIED") == "1"
                and not self.hos["gpu_cache_disk_gib"](settings) and not self.hos["gpu_cache_ram_reserve_gib"](settings),
                "requires the qualified Q8/MTP 256K one-slot text profile with persistent checkpoints disabled")
        self.ttl = float(settings.get("HOS_WARM_TTL") or self.gateway_env.get("HOS_WARM_TTL") or 120)
        require(15 <= self.ttl <= 180, "gateway warm TTL must leave time for the bounded native proof")
        self.floor = max(16, self.hos["mem_floor_gib"](settings))
        self.epoch = None

    def unit(self, name, *keys):
        result = self.hos["ctl"]("show", name, *(f"--property={key}" for key in keys)).stdout
        return self.guard["environment"](result.splitlines())

    def gateway_epoch(self):
        unit = self.unit("hos-gateway.service", "ActiveState", "InvocationID", "MainPID")
        pid, invocation = int(unit.get("MainPID") or 0), unit.get("InvocationID", "")
        require(unit.get("ActiveState") == "active" and pid > 0 and re.fullmatch(r"[a-f0-9]{32}", invocation)
                and invocation != "0" * 32, "installed gateway instance is unavailable")
        return invocation, pid

    def selected_profile(self, path):
        return self.guard["profile_contract"](
            path, self.gateway_env, self.unit("hos-gateway.service", "EnvironmentFiles"),
            self.unit("hos-gpu.service", "Environment", "EnvironmentFiles", "PassEnvironment", "UnsetEnvironment"),
            self.guard["environment"](self.hos["ctl"]("show-environment").stdout.splitlines()),
        )

    def status(self):
        return self.guard["checked_status"](self.guard["request"](18090, "/hos/status"))

    def cold(self, agent_slot="free"):
        require(self.gateway_epoch() == self.gateway and self.selected_profile(self.profile) ==
                (self.profile, self.home, self.override) and sha(self.profile.read_bytes()) == self.digest,
                "the selected gateway or candidate profile changed")
        row = self.status()
        require(not row["held"] and row["active"] == 0 and self.hos["gufo_service_epoch"]()[0] in {"inactive", "failed"}
                and not self.hos["preempt_requested"]("gpu") and not self.hos["shared_active"]("gpu")
                and self.hos["lease_status"]("gpu") == "free" and self.hos["lease_status"]("agent-gpu") == agent_slot,
                "requires a cold, unreserved installed GPU lane and the expected HOS agent lease")
        free = self.hos["mem_available_gib"]()
        needed = self.hos["footprint_gib"]("gpu", self.settings)
        require(free - needed >= self.floor,
                f"cold Q8 needs {needed:.1f} GiB plus the {self.floor:.1f} GiB floor, with {free:.1f} GiB available")
        self.hos["assert_off"]("gpu")

    def verify_running(self):
        require(self.gateway_epoch() == self.gateway and not self.hos["preempt_requested"]("gpu"),
                "installed gateway or GPU reservation changed during the native turn")
        state, epoch = self.hos["gufo_service_epoch"]()
        if state in {"inactive", "activating"} and self.epoch is None:
            return False
        require(state == "active" and epoch is not None and (self.epoch is None or self.epoch == epoch),
                "managed GPU invocation changed during the native turn")
        if self.hos["gufo_probe"]("/ready")[0] != 200:
            require(self.epoch is None, "managed GPU became unready during the native turn")
            return False
        row = self.status()
        require(row["held"] and owns_gpu_lock(self.hos["STATE"], self.gateway[1])
                and self.hos["mem_available_gib"]() >= self.floor,
                "the installed gateway did not own the GPU lease above the host memory floor")
        if self.epoch is None:
            gpu = self.unit("hos-gpu.service", "ActiveState", "InvocationID", "MainPID")
            pid = int(gpu.get("MainPID") or 0)
            require(pid > 0 and gpu["ActiveState"] == "active" and gpu["InvocationID"] == epoch,
                    "managed GPU process identity changed")
            env = self.guard["process_environment"](pid)
            require(env.get("HOME") == str(self.home) and (env.get("HOS_HOST_ENV") or None) == self.override,
                    "managed GPU did not start under the attested profile")
            argv = os.fsdecode(Path(f"/proc/{pid}/cmdline").read_bytes()).rstrip("\0").split("\0")
            require("--dflash-model" not in argv and [arg for option, arg in zip(argv, argv[1:])
                    if option == "--speculative"] == ["mtp"], "managed Gufo must use the qualified MTP invocation")
            self.verify_props(self.hos, self.relative)
            require(self.hos["gufo_service_epoch"]() == ("active", epoch), "GPU invocation changed during attestation")
            self.epoch = epoch
        return True

    def close(self):
        def released():
            self.hos["assert_off"]("gpu")
            require(self.hos["lease_status"]("gpu") == "free" and self.hos["lease_status"]("agent-gpu") == "free",
                    "native supervisor or managed GPU lease did not release")

        self.guard["release"](self.status, self.hos["gufo_service_epoch"], released, self.gateway_epoch,
                              self.gateway, self.epoch, self.ttl + 55)
        require(sha(self.profile.read_bytes()) == self.digest, "installed candidate profile changed")


def private_environment(root, args, lane):
    env = fixture_env(root, 18090)
    env.pop("OPENCODE_CONFIG_CONTENT", None)
    binaries = root / "bin"
    binaries.mkdir()
    (binaries / "opencode").symlink_to(args.opencode)
    env.update(XDG_RUNTIME_DIR=str(lane.runtime), HOS_HC=str(args.hc), PATH=f"{binaries}:{env['PATH']}",
               HOS_SUPERVISOR_STATE_DIR=str(root / "supervisor"), HOS_SUPERVISOR_POLICY="auto-failover",
               HOS_HOST_ENV=str(root / "client.env"))
    if value := os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        env["DBUS_SESSION_BUS_ADDRESS"] = value
    settings = {key: value for key, value in lane.settings.items() if key.startswith("HOS_GPU_")
                or key in {"GUFO_MODEL_REL", "GUFO_SPECULATIVE", "HOS_MEM_FLOOR_GIB", "HOS_SHARE_SESSION_GIB"}}
    settings.update(GUFO_MODEL_DIR=str(lane.hos["model_roots"](lane.settings)[0]["gufo"]),
                    HOS_FAILOVER_GPU_QUALIFIED="1")
    Path(env["HOS_HOST_ENV"]).write_text("".join(f"{key}={shlex.quote(value)}\n" for key, value in settings.items()))
    return env


def managed_handback(trial, lane, root, env, native, controller, attempt, continuation, *, pending_report=None):
    epochs = lane.gateway, lane.epoch
    require(epochs[1] is not None and lane.verify_running(), "the verified GPU invocation is not available for handback")
    proof = trial.handback_after_continuation(root, None, env, native, controller, attempt, continuation,
                                               pending_report=pending_report)
    require(lane.verify_running() and (lane.gateway, lane.epoch) == epochs,
            "the installed gateway or owned GPU invocation changed during handback")
    return {**proof, "same_managed_gateway_gpu_invocations": True}


def finish_native_trial(native, controller, core, terminal, proof):
    require(native("server", "status")["core"]["id"] == core, "the private native core changed")
    native("keys", terminal, "ctrl+x", "q")
    for _ in range(60):
        end = native("get", terminal)
        if end["state"] == "finished":
            break
        time.sleep(.15)
    else:
        raise RuntimeError("private native terminal did not exit normally")
    require(end.get("reason") == "exited" and end.get("exit_code") == 0,
            "private native terminal ended without a successful orderly exit")
    controller("check", "--holder", CLOUD, "--generation", "1", expect=3)
    if "handback" in proof:
        controller("check", "--holder", CLOUD, "--generation", str(proof["handback"]["claimed_generation"]))
        controller("check", "--holder", LOCAL, "--generation", str(proof["generation"]), expect=3)
    return {**proof, "native_terminal_exited": True}


def native_trial(args, lane):
    with tempfile.TemporaryDirectory(prefix="hos-installed-takeover-") as directory, ExitStack() as cleanup:
        root = Path(directory)
        env = private_environment(root, args, lane)
        repo, checkout = root / "repo", root / "worktree"
        repo.mkdir()

        def run(exe, *argv, data=None, expected=0, timeout=15):
            cmd = sp.run([exe, *argv], env=env, cwd=repo, input=data, capture_output=True, text=True, timeout=timeout)
            require(cmd.returncode == expected, f"private {Path(exe).name} command returned {cmd.returncode}")
            return cmd.stdout

        def native(*argv):
            return json.loads(run(args.hc, "--json", *argv))

        def controller(command, *argv, expect=0, data=None):
            result = run(sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, command, *argv,
                         expected=expect, data=data)
            return json.loads(result) if result else None

        run("git", "init", "-q")
        run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "fixture")
        run("git", "worktree", "add", "--detach", str(checkout))
        native_parent = getattr(args, "native_parent", False)
        handback = args.handback or args.scoped_worker
        worker_checkout = root / "worker" if args.scoped_worker or native_parent else None
        if worker_checkout is not None:
            run("git", "worktree", "add", "--detach", str(worker_checkout))
            env[DELEGATION_SCOPE] = str(worker_checkout)
        marker = f"HOS-{100000 + uuid.uuid4().int % 900000}"
        trial = Trial(marker=marker)
        controller("init", "--holder", CLOUD)
        trial.setup(root, checkout, env, SimpleNamespace(), controller)
        config_file = Path(env["XDG_CONFIG_HOME"]) / "opencode/opencode.json"
        config = json.loads(config_file.read_bytes())
        config_file.with_name("cli.json").write_text('{"highlights":false}\n')
        config["small_model"] = "hos-gpu/worker"
        del config["providers"]["hos-gpu"]["models"]["takeover-small"]
        config["policies"] = [row for row in config["policies"] if row["resource"] != "hos-npu"]
        config_file.write_text(json.dumps(config))
        controller("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "fixture")
        native("server", "start")
        cleanup.callback(native, "server", "stop")
        require(Path(env["HC_SOCKET"]).is_socket(), "cannot attest the private Herdr socket")
        core = native("server", "status")["core"]["id"]
        lane.cold()
        attempt = json.loads(run(sys.executable, str(SCRIPTS / "hos-activate"), "--project", PROJECT, "launch",
                                 "--source", "codex", "--cloud-holder", CLOUD, "--generation", "1",
                                 "--local-holder", LOCAL, "--worktree", str(checkout), "--wait", "20", timeout=60))
        require(attempt.get("state") == "active" and attempt["generation"] == 2 and attempt["profile"] == "q8"
                and attempt["backend"] == "gpu",
                "native launcher did not activate a GPU generation-2 local holder "
                f"(status={attempt.get('status')}, state={attempt.get('state')})")
        terminal = attempt["terminal"]
        row = native("get", terminal)
        require(native("server", "status")["core"]["id"] == core and row["labels"]["hos-activation"] == attempt["id"]
                and row["cwd"] == str(checkout) and marker_ready(row) and row["status"]["state"] == "idle"
                and load_launcher().owns_agent_slot(SimpleNamespace(STATE=lane.hos["STATE"]), "gpu", row["pid"]),
                "native supervisor terminal lacks exact readiness and the real HOS agent slot")
        if worker_checkout is not None:
            require(f"{DELEGATION_SCOPE}={worker_checkout}" in row["argv"],
                    "the native activation did not pin the approved worker checkout")
        controller("check", "--holder", LOCAL, "--generation", "2")
        controller("check", "--holder", CLOUD, "--generation", "1", expect=3)
        expected = controller("handover-context", "--artifact-root", str(checkout))
        require(expected["handover"]["checkpoint"] == trial.checkpoint and
                expected["handover"]["sequence"] == trial.saved["sequence"] and expected["verification"] ==
                {"plan": {"status": "verified"}, "evidence": {"approval": {"status": "verified"}}},
                "the independent checkpoint proof differs")
        lane.cold(agent_slot="held")
        metrics = lane.hos["METRICS"]
        boundary = metric_boundary(metrics)
        if native_parent:
            worker_proof, _ = run_scoped_worker(
                args, lane, worker_checkout, env, run, native, controller, attempt, row, core, native_parent=True)
            successful_posts = gpu_receipts_after(metrics, boundary)
            require(4 <= successful_posts <= 6, "the gateway did not log both native turns within the expected count")
            require(lane.verify_running(), "the shared Q8 invocation did not survive native delegation")
            proof = {"generation": 2, "scoped_worker": worker_proof, "old_cloud_fenced": True,
                     "successful_gpu_gateway_posts": successful_posts}
            return finish_native_trial(native, controller, core, terminal, proof)

        sent = native("send", "--if", "idle", "--", terminal, prompt_for(marker))
        require(sent.get("started") is True and sent.get("turn") == 0, "native turn 0 did not start exactly once")
        deadline = time.monotonic() + args.turn_seconds
        while time.monotonic() < deadline:
            running = lane.verify_running()
            current = native("get", terminal)
            require(current["state"] == "live" and current["pid"] == row["pid"], "takeover terminal exited or changed")
            if running and marker_ready(current):
                screen = native("read", terminal, "--lines", "0")["text"]
                if receipt_for(marker) in screen or (type(current.get("turn")) is int and current["turn"] > sent["turn"]):
                    break
            time.sleep(.15)
        else:
            raise RuntimeError("native managed continuation did not complete before the deadline")
        sid, snapshot = native_export(args.opencode, checkout, env)
        verify_export(snapshot, sid, checkout, marker, expected)
        require(lane.verify_running(), "the ready GPU invocation did not survive the completed native turn")
        successful_posts = gpu_receipts_after(metrics, boundary)
        require(2 <= successful_posts <= 3, "the installed gateway did not log both successful native request stages")
        proof = {"native_turn": sent["turn"], "generation": 2, "sequence": trial.saved["sequence"],
                 "session_sha256": sha(sid.encode()), "native_receipt_sha256": sha(receipt_for(marker).encode()),
                 "verified_checkpoint_consumed": True, "old_cloud_fenced": True,
                 "successful_gpu_gateway_posts": successful_posts}
        pending_report = None
        if worker_checkout is not None:
            worker_boundary = metric_boundary(metrics)
            proof["scoped_worker"], pending_report = run_scoped_worker(
                args, lane, worker_checkout, env, run, native, controller, attempt, row, core)
            worker_posts = gpu_receipts_after(metrics, worker_boundary)
            require(2 <= worker_posts <= 3,
                    "the gateway did not log the worker's tool and report requests within the expected count")
            proof["scoped_worker"]["successful_gpu_gateway_posts"] = worker_posts
            latest_sid, latest_snapshot = native_export(args.opencode, checkout, env)
            require(latest_sid == sid, "the scoped worker introduced another supervisor session")
            verify_export(latest_snapshot, sid, checkout, marker, expected)
        if handback:
            continuation = {"native_turn": proof["native_turn"], "sequence": proof["sequence"],
                            "revision": trial.checkpoint["revision"], "receipt_sha256": proof["native_receipt_sha256"]}
            proof["handback"] = managed_handback(trial, lane, root, env, native, controller, attempt, continuation,
                                                 pending_report=pending_report)
            if pending_report is not None:
                require(proof["handback"]["scoped_worker_report_id"] == proof["scoped_worker"]["report_id"]
                        and proof["handback"]["pending_report_sha256"] == proof["scoped_worker"]["report_sha256"],
                        "the cloud handback did not preserve the exact scoped worker report")
        return finish_native_trial(native, controller, core, terminal, proof)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-managed-window", action="store_true")
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--profile-sha256", required=True)
    parser.add_argument("--hc", required=True, type=Path)
    parser.add_argument("--opencode", required=True, type=Path)
    parser.add_argument("--handback", action="store_true", help="seal the verified turn and exercise an approved cloud handback")
    parser.add_argument("--scoped-worker", action="store_true", help="verify one scoped shared GPU worker, then hand back")
    parser.add_argument("--turn-seconds", type=int, default=195)
    args = parser.parse_args()
    if (not args.approved_managed_window or not all(path.is_absolute() for path in (args.profile, args.hc, args.opencode))
            or not re.fullmatch(r"[a-f0-9]{64}", args.profile_sha256) or not 20 <= args.turn_seconds <= 240):
        parser.error("requires explicit approval, absolute paths, exact profile digest and a bounded turn timeout")

    def interrupt(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        lane = InstalledLane(args.profile, args.profile_sha256)
        lane.cold()
        try:
            proof = native_trial(args, lane)
        except BaseException:
            try:
                lane.close()
            except Exception as cleanup_error:
                print(f"managed Q8 takeover cleanup unverified: {cleanup_error}", file=sys.stderr)
            raise
        lane.close()
    except KeyboardInterrupt:
        print("managed Q8 takeover interrupted", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, TypeError, IndexError, KeyError,
            http.client.HTTPException, sp.SubprocessError) as error:
        print(f"managed Q8 takeover refused: {error}", file=sys.stderr)
        return 1
    print(json.dumps({**proof, "profile_sha256": lane.digest, "gateway_invocation": lane.gateway[0],
                      "gpu_invocation": lane.epoch, "production_gateway_admission_verified": True,
                      "gpu_and_agent_leases_released": True, "passed": True}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
