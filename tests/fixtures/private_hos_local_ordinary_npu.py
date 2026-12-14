#!/usr/bin/env python3
"""Use a private Q8 parent and the ordinary installed NPU worker gateway."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

from private_claude_npu_dispatch import NpuGateway, wait_for
from private_claude_ordinary_npu import (
    ASSETS, DEVICE, MODEL, PROMPT, ROOT, current_config, gateway_identity, gateway_status, idle,
    metrics_since, pinned_assets, request, request_breakdown, require_gpu_reservation, restore_selector,
)
from private_hos_native_worker_reports import capsule_command
from private_hos_physical_native_chain import CAPSULE, Chain, add_relays, model_request, replay_request, require
from private_hos_physical_native_chain_host import Host, file_pin, no_hip_holder


RUNTIME = "/ordinary-npu-runtime"
LIBRARY = ".local/lib/herdr-opencode-supervised"
CHAIN_ASSETS = {name: f"scripts/{name}" for name in ("hos-activate", "hos-handover-capture", "hos-plan-attribution")}


def runtime_pins(installed):
    pins = pinned_assets(installed)
    for name, reviewed in CHAIN_ASSETS.items():
        path = installed / name
        data = path.read_bytes()
        require(path.resolve(strict=True) == path and data == (ROOT / reviewed).read_bytes(),
                f"installed native launch asset differs from the reviewed checkout: {name}")
        pins[name] = hashlib.sha256(data).hexdigest()
    return pins


@contextmanager
def serve(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(3)
            require(not thread.is_alive(), "private relay did not stop")


def start_capsule(args, scratch, mounts):
    checkout_root = scratch / "capsule"
    checkout_root.mkdir(mode=0o700)
    command = capsule_command(args.hc, args.opencode, str(checkout_root), CAPSULE)
    boundary = command.index("--")
    return subprocess.Popen([*command[:boundary], *mounts, *command[boundary:], "--ordinary-npu"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


class OrdinaryLane:
    def __init__(self, installed, hos, *, model_floor, physical):
        self.installed, self.hos, self.floor, self.physical = installed, hos, model_floor, physical
        self.ttl = float(hos["host_env"]().get("HOS_WARM_TTL") or 120)
        require(0 < self.ttl <= 180, "expected a bounded ordinary NPU warm TTL")
        self.selector = hos["STATE"] / "npu.env"
        self.saved = hos["npu_selection_snapshot"](self.selector)
        self.metrics = hos["METRICS"]
        self.before = self.metrics.stat() if self.metrics.is_file() else None
        self.published = self.invocation = self.previous = None
        self.requests = self.completions = self.brackets = 0
        self.minimum = hos["mem_available_gib"]()
        self.gateway = gateway_identity(hos, installed) if physical else None
        self.config = current_config(self.gateway) if physical else None
        self.activity = runpy.run_path(str(installed / "hos_xdna_activity.py"))["read_xdna_activity"] if physical else None
        require(idle(hos) and not hos["preempt_requested"]("npu"), "ordinary NPU must start idle and unreserved")

    def sample(self):
        hos = self.hos
        self.minimum = min(self.minimum, hos["mem_available_gib"]())
        require(self.minimum >= self.floor and not hos["preempt_requested"]("npu")
                and (not self.physical or gateway_identity(hos, self.installed) == self.gateway),
                "ordinary NPU crossed the memory floor or changed its gateway or reservation")
        status = gateway_status()
        if not status["active"]:
            self.previous = None
            return
        require(self.requests and status["active"] <= 2 and status["held"] and status["profile"] == "light"
                and all(hos["lease_status"](name) == "held" for name in ("npu", "agent-npu"))
                and not hos["port_open"]("gpu"), "ordinary NPU did not own the serial Light request")
        selection = hos["npu_selection_snapshot"](self.selector)
        require(selection is not None and selection[0] == hos["npu_selection_bytes"](MODEL),
                "ordinary NPU selected a different model")
        require(self.published in (None, selection),
                f"ordinary NPU selector was replaced during {self.requests} admitted requests")
        self.published = selection
        if self.physical:
            service = hos["overlap_systemd_invocation"]("npu")
            require(self.invocation in (None, service), "ordinary NPU invocation changed")
            if self.invocation is None:
                models = request(hos["PORTS"]["npu"], "/v1/models", 4, bound=1024 * 1024)
                require(any(row.get("id") == MODEL for row in models["data"]), "installed FastFlowLM model differs")
            self.invocation = service
            members = hos["overlap_scope_pids"](service[3], service[1], service[2])
            sample = {key: counts[0] for key, counts in self.activity(DEVICE).items()}
            require(all(pid in members for pid, _ in sample), "a foreign XDNA context appeared")
            if gateway_status()["active"] and hos["overlap_systemd_invocation"]("npu") == service:
                if self.previous is not None:
                    deltas = [sample[key] - self.previous[key] for key in sample.keys() & self.previous.keys()]
                    require(all(delta >= 0 for delta in deltas), "attributed XDNA counters regressed")
                    self.completions += sum(deltas)
                    self.brackets += any(delta > 0 for delta in deltas)
                self.previous = sample
            else:
                self.previous = None

    def restore(self):
        wait_for(lambda: idle(self.hos), "ordinary NPU did not idle-unload", seconds=self.ttl + 45)
        restore_selector(self.hos, self.selector, self.saved, self.published)
        require(all(self.hos["lease_status"](name) == "free" for name in ("npu", "agent-npu")),
                "ordinary NPU worker or gateway lease survived")
        if self.physical:
            self.hos["require_idle_overlap_npu"](DEVICE)
            require(not self.activity(DEVICE) and gateway_identity(self.hos, self.installed) == self.gateway
                    and current_config(self.gateway) == self.config, "NPU or installed configuration did not restore")

    def report(self, proof):
        metrics = request_breakdown(metrics_since(self.metrics, self.before), 2)
        require(proof["npu_relayed_requests"] == self.requests == metrics["gateway_npu_requests"],
                "native capsule and ordinary gateway request counts differ")
        if self.physical:
            require(self.completions > 0 and self.invocation is not None, "no positive attributed XDNA during owned requests")
            metrics.update(fastflowlm_invocation=self.invocation[0], ordinary_gateway=self.gateway[0],
                           attributed_xdna_completions=self.completions, positive_xdna_brackets=self.brackets)
        return {**metrics, "minimum_available_memory_gib": round(self.minimum, 3),
                "npu_selector_restored": True, "npu_and_worker_leases_released": True}


def trial(args, scratch, installed, hos, stopped, *, host=None, shorten_scripted_idle=None):
    physical = host is not None
    gate = OrdinaryLane(installed, hos, model_floor=host.floor if physical else 1, physical=physical)
    gpu = Chain((lambda lane, raw: model_request(host, lane, raw)) if physical else replay_request, stopped)
    state = hos["STATE"]
    agent_lock = state / "agent-npu.lock"
    os.close(hos["lock"]("agent-npu"))
    identity = agent_lock.stat()
    gateway = runpy.run_path(str(installed / "hos-managed-chat-sandbox"))
    admission = threading.Lock()

    def authorize():
        with admission:
            current = agent_lock.stat()
            require(not stopped.is_set() and 0 <= gate.requests < 4 and len(gpu.attempts) == 1
                    and gpu.attempts[0]["stage"] == "owned-request-released"
                    and hos["lease_status"]("agent-npu") == "held"
                    and (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino)
                    and not hos["port_open"]("gpu"), "ordinary NPU request lacks an exact live worker and released GPU request")
            if gate.requests == 0 and physical:
                no_hip_holder()
            gate.requests += 1

    def restore():
        if shorten_scripted_idle is not None:
            shorten_scripted_idle()
        gate.restore()

    with ExitStack() as stack:
        mounts = add_relays(stack, scratch, gpu, ("gpu",))
        endpoint = scratch / "ordinary-npu.sock"
        server = gateway["GatewayRelay"](str(endpoint), 18091, MODEL, authorize_post=authorize)
        stack.enter_context(serve(server))
        endpoint.chmod(0o600)
        mounts.extend(("--ro-bind", str(endpoint), "/native-chain-npu.sock", "--tmpfs", RUNTIME,
                       "--dir", RUNTIME + "/hos", "--bind", str(agent_lock), RUNTIME + "/hos/agent-npu.lock"))
        mounts.extend(("--ro-bind", str(installed), "/hos/scripts"))
        try:
            with start_capsule(args, scratch, mounts) as capsule, ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(capsule.communicate, timeout=360)
                try:
                    while not future.done():
                        gate.sample()
                        time.sleep(.025)
                    stdout, stderr = future.result()
                except (Exception, KeyboardInterrupt):
                    stopped.set()
                    if capsule.poll() is None:
                        capsule.terminate()
                        try:
                            capsule.wait(timeout=4)
                        except subprocess.TimeoutExpired:
                            capsule.kill()
                    raise
            require(capsule.returncode == 0 and not stopped.is_set() and not gpu.failure,
                    f"ordinary local native chain failed: {gpu.failure or stderr[-1100:]}")
            proof = json.loads(stdout)
            primary, = gpu.attempts
            left, right = proof["gpu_request_interval_ns"]
            require(left <= primary["wire_interval_ns"][0] < primary["wire_interval_ns"][1] <= right
                    <= proof["npu_request_interval_ns"][0]
                    and primary["response_sha256"] == proof["gpu_tool_stream_sha256"]
                    and proof["report_generation"] == 2 and proof["gpu_parent_slot_preserved"]
                    and proof["independent_npu_slot_released"], "native local authority or serial GPU stream changed")
        except (Exception, KeyboardInterrupt) as error:
            try:
                restore()
            except Exception as cleanup:
                raise RuntimeError(f"{error}; ordinary NPU cleanup failed: {cleanup}") from cleanup
            raise
        else:
            restore()
    if physical:
        host.check_cold()
    return {"accepted": True, "scripted_providers": not physical, "private_q8_parent": True,
            "native": proof, "gpu_request": primary, **gate.report(proof)}


class ScriptedNpu(NpuGateway):
    prompt = PROMPT

    def require_native_worker(self):
        require(self.server.hos.lease_status("npu") == "held"
                and self.server.hos.lease_status("agent-npu") == "held", "native NPU request lacks its real fixture leases")
        # Leave the scripted reply in flight for the same selector/lease sampler as the physical arm.
        time.sleep(.15)

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        body = json.dumps({"data": [{"id": MODEL}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def scripted(args, scratch, stopped):
    from http.server import ThreadingHTTPServer

    require(os.readlink("/proc/self/ns/net") != args.outside and {name for _, name in socket.if_nameindex()} == {"lo"}
            and Path.home() == Path("/scratch/outer-home")
            and not any(Path("/dev", name).exists() for name in ("accel", "dri", "kfd")), "scripted replay is not isolated")
    os.environ["XDG_RUNTIME_DIR"] = str(scratch / "runtime")
    installed = Path.home() / LIBRARY
    for relative, reviewed in {**ASSETS, **CHAIN_ASSETS}.items():
        target = installed / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / reviewed, target)
    gateway = runpy.run_path(str(installed / "hos-gateway"))
    hos = gateway["load_hos"]()
    hos.STATE.mkdir(mode=0o700, parents=True)
    (hos.STATE / "npu.env").write_bytes(hos.npu_selection_bytes(hos.NPU_PROFILES["balanced"]))
    lane = gateway["Lane"](hos, "npu")
    errors = []
    with ExitStack() as model, ExitStack() as services:
        active = False

        def ctl(command, *cmd, **_kwargs):
            nonlocal active
            require(cmd[-1] == "hos-npu.service", "scripted fixture tried to manage a host service")
            if command == "start":
                require(not active, "scripted FastFlowLM started twice without stop")
                backend = model.enter_context(serve(ThreadingHTTPServer(("127.0.0.1", 18081), ScriptedNpu)))
                backend.hos, backend.errors, backend.turn = hos, errors, 0
                active = True
            elif command == "stop":
                model.close()
                active = False
            else:
                require(command == "show", "unexpected scripted systemd operation")
            return subprocess.CompletedProcess(command, 0, stdout="active\n" if active else "inactive\n")

        hos.ctl = ctl
        handler = type("PrivateInstalledNpuGateway", (gateway["Handler"],), {"lane": lane})
        services.enter_context(serve(ThreadingHTTPServer(("127.0.0.1", 18091), handler)))
        draining = threading.Event()

        def reap():
            while not draining.wait(.025):
                lane.reap()

        thread = threading.Thread(target=reap)
        thread.start()
        def shorten_idle():
            with lane.mutex:
                lane.ttl = 0

        try:
            proof = trial(args, scratch, installed, vars(hos), stopped, shorten_scripted_idle=shorten_idle)
            require(not errors, f"scripted FastFlowLM rejected a worker request: {errors[:1]}")
            return proof
        finally:
            draining.set()
            thread.join(3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true")
    mode.add_argument("--approved-ordinary-npu-window", action="store_true")
    for name in ("hc", "opencode", "gpu-profile", "output"):
        parser.add_argument(f"--{name}", type=Path)
    parser.add_argument("--outside", help=argparse.SUPPRESS)
    args = parser.parse_args()
    require(all(path and path.is_absolute() for path in (args.hc, args.opencode)), "supply absolute native binary paths")
    if args.replay and not args.outside:
        with tempfile.TemporaryDirectory(prefix="hos-local-ordinary-outer-") as directory:
            passwd = Path(directory) / "passwd"
            passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/outer-home:/bin/sh\n")
            return subprocess.run([
                "bwrap", "--unshare-pid", "--unshare-ipc", "--unshare-net", "--die-with-parent", "--new-session",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--dir", "/dev/shm", "--tmpfs", "/tmp",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--dir", "/scratch/outer-home", "--ro-bind", str(ROOT), str(ROOT),
                "--ro-bind", str(passwd), "/etc/passwd", "--ro-bind", str(args.hc.resolve(strict=True)), "/fixture-hc",
                "--ro-bind", str(args.opencode.resolve(strict=True)), "/fixture-opencode",
                "--setenv", "HOME", "/scratch/outer-home", "--setenv", "TMPDIR", "/tmp",
                "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8", "--chdir", "/scratch", "--",
                "/usr/bin/python3", "-B", str(Path(__file__)), "--replay", "--hc", "/fixture-hc", "--opencode",
                "/fixture-opencode", "--outside", os.readlink("/proc/self/ns/net")
            ], timeout=375).returncode
    stopped = threading.Event()

    def interrupt(_signum, _frame):
        stopped.set()
        raise KeyboardInterrupt

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)
    with tempfile.TemporaryDirectory(prefix="hos-local-ordinary-npu-") as directory:
        scratch = Path(directory)
        if args.replay:
            proof = scripted(args, scratch, stopped)
        else:
            require(args.gpu_profile and args.gpu_profile.is_absolute() and args.output and args.output.is_absolute()
                    and args.output.parent.is_dir() and not args.output.exists(), "supply an approved private Q8 profile and fresh receipt")
            installed = Path.home() / LIBRARY
            pins = runtime_pins(installed)
            hos = runpy.run_path(str(installed / "hos"))
            gpu_profile = args.gpu_profile.resolve(strict=True)
            gpu_pin = file_pin(gpu_profile)
            host = Host(scratch, gpu_profile, Path.home() / ".local/lib/fastflowlm-1.0.15/flm",
                        stopped, verify_experiment=require_gpu_reservation)
            proof = trial(args, scratch, installed, hos, stopped, host=host)
            require(runtime_pins(installed) == pins and file_pin(gpu_profile) == gpu_pin,
                    "installed assets or the private Q8 profile changed during the native trial")
            with args.output.open("x") as stream:
                json.dump(proof, stream, indent=2)
    print(json.dumps(proof, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
