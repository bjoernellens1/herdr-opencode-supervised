#!/usr/bin/env python3
"""Qualify one native Claude-Mem observation on the managed physical NPU."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, ExitStack
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import socket
from socketserver import ThreadingMixIn, UnixStreamServer
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time

REPO = Path(__file__).resolve().parent.parent.parent
FIXTURE = Path(__file__).with_name("private_claude_mem_observer.py")
MODEL = "minicpm5:15b-a2.5b"
PORT = 38274
TIMEOUT = "150000"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def inner(version, outer_netns, llm_timeout_ms=TIMEOUT):
    fixture = runpy.run_path("/fixture/observer.py")
    require(os.readlink("/proc/self/ns/net") != outer_netns and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "native observer requires isolated loopback and no accelerator nodes")
    root, home = Path("/scratch"), Path.home()
    require(home == root / "home", "wrong private home")
    home.mkdir(mode=0o700)
    data = root / "claude-mem"
    data.mkdir(mode=0o700)
    path = fixture["BUILD_LOG"]
    path.parent.mkdir(parents=True)
    fixture["invoke"](["git", "init", "-q"], cwd=path.parent)
    fixture["invoke"](["git", "remote", "add", "origin", "https://example.invalid/fixture/alpha.git"], cwd=path.parent)
    path.write_text(f"synthetic trace\n{fixture['MARKER']}\n")
    settings = json.loads(Path("/fixture/claude-mem-settings.json").read_text())
    settings.update(
        CLAUDE_MEM_WORKER_HOST="127.0.0.1", CLAUDE_MEM_WORKER_PORT=str(fixture["WORKER_PORT"]),
        CLAUDE_MEM_WORKER_AUTOSTART="false", CLAUDE_MEM_OBSERVER_ENABLED="true",
        CLAUDE_MEM_CHROMA_ENABLED="false", CLAUDE_MEM_SERVER_VECTOR_SEARCH="false",
        CLAUDE_MEM_TRANSCRIPTS_ENABLED="false", CLAUDE_MEM_OPENAI_COMPAT_OBSERVATION_BATCH_SIZE="1",
        CLAUDE_MEM_LLM_TIMEOUT_MS=llm_timeout_ms, CLAUDE_MEM_OPENAI_COMPAT_BASE_URL=f"http://127.0.0.1:{PORT}/observer/v1",
    )
    (data / "settings.json").write_text(json.dumps(settings))
    env = dict(os.environ, CLAUDE_MEM_DATA_DIR=str(data), CLAUDE_MEM_TELEMETRY="false", DO_NOT_TRACK="1",
               CLAUDE_MEM_MEDIA_CAPTURE_ENABLED="false", CLAUDE_MEM_MEDIA_INFERENCE_ENABLED="false")
    relay = subprocess.Popen(["/usr/bin/socat", f"TCP4-LISTEN:{PORT},bind=127.0.0.1,reuseaddr,fork",
                              "UNIX-CONNECT:/bridge/gateway.sock"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def listening():
        require(relay.poll() is None, "private relay exited")
        with socket.socket() as check:
            check.settimeout(.2)
            return check.connect_ex(("127.0.0.1", PORT)) == 0

    try:
        fixture["wait_for"](listening, "private relay unavailable")
        with fixture["native_worker"](env, version, llm_timeout_ms=llm_timeout_ms):
            fixture["observe"]("alpha-physical", path.parent, env)
            rows = fixture["wait_for"](lambda: fixture["observations"](data), "expected native observation was not stored",
                                       seconds=165)
            require(len(rows) == 1, "expected exactly one native observation")
            record_id, _, project, facts, files = rows[0]
            key = "FIXTURE-R42"
            require(project == "fixture/alpha" and "ERROR" in facts and key in facts and str(path) in files,
                    "real observation did not preserve the synthetic error, run ID and source path")
            detail = json.dumps(fixture["worker_json"](f"/api/observation/{record_id}"))
            require(key in detail and str(path) in detail, "native observation endpoint did not return exact evidence")
            committed = fixture["native_observer_counts"]("alpha-physical", env)
            require(committed["committed"] == sum(committed.values()) == 1,
                    "the native worker did not commit exactly one observation")
        print(json.dumps({"version": version, "observation_id": record_id, "project": project,
                          "exact_native_source_and_run_id": True, "native_tool_use_committed": True}))
    finally:
        if relay.poll() is None:
            relay.terminate()
            relay.wait(timeout=3)


class ObserverServer(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True


class PrivateConnection(HTTPConnection):
    def __init__(self, path, timeout=5):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


def expect_deferred(socket_path):
    with closing(PrivateConnection(socket_path)) as connection:
        connection.request("POST", "/observer/v1/chat/completions",
                           json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "Fixture gate check"}]}),
                           {"Content-Type": "application/json"})
        response = connection.getresponse()
        require(response.status == 503 and response.getheader("Retry-After") == "60", "observer gate did not defer")
        return json.load(response)["error"]["message"]


@contextmanager
def serve(server):
    with server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(2)


def worker_command(args, scratch, lock):
    fixture = runpy.run_path(str(FIXTURE))
    bundle = fixture["extract_verified"](args.archive, scratch, lock)
    passwd = scratch / "passwd"
    passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/home:/bin/sh\n")
    command = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
               "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/scratch",
               "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
               "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
               "--ro-bind", str(bundle), "/bundle", "--ro-bind", str(FIXTURE), "/fixture/observer.py",
               "--ro-bind", str(Path(__file__).resolve()), "/fixture/physical.py",
               "--ro-bind", str(REPO / "context/claude-mem.json"), "/fixture/claude-mem-settings.json",
               "--ro-bind", str(args.bun.resolve(strict=True)), "/runtime/bun",
               "--ro-bind", str(args.node.resolve(strict=True)), "/runtime/node",
               "--ro-bind", str(scratch / "gateway.sock"), "/bridge/gateway.sock",
               "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/runtime:/usr/bin:/bin",
               "--setenv", "HOME", "/scratch/home", "--setenv", "BUN_INSTALL_CACHE_DIR", "/scratch/bun-cache",
               "--chdir", "/scratch", "--", "/usr/bin/python3", "-B", "/fixture/physical.py",
               "--inside", lock["version"], os.readlink("/proc/self/ns/net")]
    return command


def cleanup_owned_lane(lane):
    # The private worker and listening socket are already gone on this path.
    # A slow upstream may not notice the disconnected peer until its next
    # output. Give it time to drain, then retire only the owned invocation
    # while the original NPU lease is still held.
    deadline = time.monotonic() + 12
    while lane.held:
        with lane.mutex:
            if (not lane.active or time.monotonic() >= deadline) and lane.hos.gateway_passthrough("npu") == 0:
                if lane._release():
                    return
        if time.monotonic() >= deadline + 5:
            raise RuntimeError("could not safely stop the owned NPU; inspect the exact invocation")
        time.sleep(.1)


def native_stream(connection, route, started, first, max_tokens):
    payload = {"model": MODEL, "stream": True, "temperature": 0, "max_tokens": max_tokens,
               "messages": [{"role": "user", "content": "Write numbered lines 1 through 100. "
                             "After each number write 'sample record'. Include every line."}]}
    last_output = None
    completed = False
    try:
        with closing(connection):
            connection.request("POST", route, json.dumps(payload),
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            require(response.status == 200 and "text/event-stream" in response.getheader("Content-Type", ""),
                    "provider did not return a successful native stream")
            deadline = time.monotonic() + 60
            for line in response:
                now = time.monotonic()
                require(now < deadline, "native stream exceeded its deadline")
                if not line.startswith(b"data:"):
                    continue
                data = line[5:].strip()
                if data == b"[DONE]":
                    completed = True
                    continue
                for choice in json.loads(data).get("choices", []):
                    delta = choice.get("delta", {})
                    if delta.get("content") or delta.get("reasoning_content"):
                        if not first:
                            first.append(now)
                            started.set()
                        last_output = now
        require(completed and last_output is not None, "provider did not complete its native content stream")
        return last_output
    finally:
        started.set()


def qualify_live_foreground(scratch):
    gateway = runpy.run_path(str(REPO / "scripts/hos-gateway"))
    npu = runpy.run_path(str(REPO / "docs/bench/npu-qualification.py"))
    hos = gateway["load_hos"]()
    hos.require_exclusive_experiment_fds("Physical foreground contention")
    require(hos.preempt_requested("npu"), "expected the inherited real NPU reservation")
    hos.guard_exclusive_start("npu")
    hos.assert_off("npu")
    npu["require_npu_no_visible_holders"]()
    profile = hos.host_env()
    statefile = hos.STATE / "npu.env"
    saved = npu["selection_snapshot"](statefile)
    hos.CONFIG = scratch / "config"
    hos.CONFIG.mkdir(mode=0o700)
    hos.METRICS = scratch / "metrics.jsonl"
    lane = gateway["Lane"](hos, "npu", ttl=0)
    lane.observer_profile = "balanced"
    socket_path = scratch / "gateway.sock"
    handler = type("PhysicalObserverGateway", (gateway["Handler"],), {"lane": lane})
    with ExitStack() as owner:
        gate = hos.start_admission(owner)
        hos.check_memory("balanced", profile)
        epoch = owner.enter_context(npu["owned_npu_invocation"](hos, MODEL))
        gate.close()
        with serve(ObserverServer(str(socket_path), handler)), ThreadPoolExecutor(max_workers=1) as pool:
            started, first = Event(), []
            connection = HTTPConnection("127.0.0.1", hos.PORTS["npu"], timeout=30)
            work = pool.submit(native_stream, connection, "/v1/chat/completions", started, first, 128)
            require(started.wait(timeout=35), "foreground provider did not emit its first content")
            if not first:
                work.result()
            require(first and not work.done(), "foreground generation ended before the observer probe")
            require(expect_deferred(socket_path) == "background memory observer paused",
                    "observer deferral did not come from the reservation gate")
            deferred = time.monotonic()
            npu["require_invocation"](hos, epoch)
            last_output = work.result(timeout=65)
            require(first[0] < deferred < last_output, "no native foreground output followed the observer deferral")
            npu["require_invocation"](hos, epoch)
        metrics = [json.loads(line) for line in hos.METRICS.read_text().splitlines()]
        require([(row["source"], row["status"]) for row in metrics] == [("observer", 503)],
                "unexpected observer gateway request profile")
        status = lane.status()
        require(not (status["held"] or status["active"] or status["passthrough_active"]),
                "observer acquired or proxied the foreground workload")
    hos.assert_off("npu")
    npu["require_npu_no_visible_holders"]()
    require(npu["selection_snapshot"](statefile) == saved, "NPU selector bytes or mode changed")
    return {"model": MODEL, "foreground_service_invocation": epoch, "observer_status": 503,
            "foreground_output_before_and_after_deferral": True, "foreground_stream_completed": True,
            "observer_never_owned_or_proxied": True, "owned_npu_unloaded": True, "selector_restored": True}


@contextmanager
def physical_observer_lane(scratch, ttl):
    gateway = runpy.run_path(str(REPO / "scripts/hos-gateway"))
    npu = runpy.run_path(str(REPO / "docs/bench/npu-qualification.py"))
    hos = gateway["load_hos"]()
    model_api = type("ManagedNpu", (), {})()
    for name in ("STATE", "ctl", "unit", "select_npu_model", "ready", "assert_off", "stop"):
        setattr(model_api, name, getattr(hos, name))
    statefile = hos.STATE / "npu.env"
    saved = npu["selection_snapshot"](statefile)
    baseline = npu["npu_invocation"](hos)
    require(baseline[0] == "inactive" and not hos.port_open("npu"), "managed NPU must start inactive")
    npu["require_npu_no_visible_holders"]()
    profile = hos.host_env()
    # Pause and metrics are private. Device locks, the selector and the systemd
    # service still use the real host, so the existing HOS ownership rules apply.
    hos.CONFIG = scratch / "config"
    hos.CONFIG.mkdir(mode=0o700)
    hos.METRICS = scratch / "metrics.jsonl"
    hos.host_env = lambda: profile
    owned = None
    epochs = []

    def guarded_stop(backend):
        nonlocal owned
        require(backend == "npu", "fixture has no GPU shutdown authority")
        if owned is None:
            require(npu["npu_invocation"](hos)[0] == "inactive" and not hos.port_open("npu"),
                    "refusing to stop a pre-existing NPU invocation")
            return
        manager, owned = owned, None
        manager.__exit__(None, None, None)

    hos.stop = guarded_stop

    class PhysicalLane(gateway["Lane"]):
        def _start_model(self, candidate):
            nonlocal owned
            require(candidate == "balanced" and owned is None and not epochs, "unexpected model admission")
            hos.check_memory(candidate, profile)
            manager = npu["owned_npu_invocation"](model_api, MODEL)
            epoch = manager.__enter__()
            owned = manager
            epochs.append(epoch)

    lane = PhysicalLane(hos, "npu", ttl=ttl)
    lane.observer_profile = "balanced"
    socket_path = scratch / "gateway.sock"
    handler = type("PhysicalObserverGateway", (gateway["Handler"],),
                   {"lane": lane, "log_message": lambda *_: None})
    try:
        with serve(ObserverServer(str(socket_path), handler)):
            yield hos, npu, lane, socket_path, epochs
    finally:
        cleanup_owned_lane(lane)
    require(npu["npu_invocation"](hos)[0] == "inactive" and not hos.port_open("npu"), "owned NPU did not unload")
    npu["require_npu_no_visible_holders"]()
    current = npu["selection_snapshot"](statefile)
    require((current[:2] if current else None) == (saved[:2] if saved else None), "NPU selector bytes or mode changed")


def qualify(args, scratch, lock):
    with physical_observer_lane(scratch, ttl=0) as (hos, npu, lane, socket_path, epochs):
        command = worker_command(args, scratch, lock)
        with ExitStack() as foreground:
            hos.acquire(foreground, ["agent-npu"])
            expect_deferred(socket_path)
            require(not epochs and not lane.held, "foreground refusal admitted hardware")
        completed = subprocess.run(command, cwd=scratch, capture_output=True, text=True, timeout=200)
        require(completed.returncode == 0, "native observation failed: " + completed.stderr[-2200:])
        receipt = json.loads(completed.stdout)
        require(len(epochs) == 1 and lane.held and not lane.active, "expected exactly one drained owned NPU invocation")
        require(npu["require_invocation"](hos, epochs[0]) == epochs[0], "NPU invocation changed")
        (hos.CONFIG / "context-observer.paused").touch()
        expect_deferred(socket_path)
        metrics = [json.loads(line) for line in hos.METRICS.read_text().splitlines()]
        require([(row["source"], row["status"]) for row in metrics] == [("observer", 503), ("observer", 200), ("observer", 503)],
                "unexpected actual observer gateway request profile")
        require(metrics[1].get("prompt_tokens", 0) > 0 and metrics[1].get("completion_tokens", 0) > 0,
                "real FastFlowLM token usage was missing")
        require(hos.lease_status("agent-npu") == "free", "observer agent slot was not released")
        require(lane.reap(), "owned model did not reap through the gateway")
    return {**receipt, "model": MODEL, "real_npu_invocation": epochs[0], "observer_gateway_statuses": [503, 200, 503],
            "actual_foreground_slot_and_pause_deferred": True, "real_usage": {key: metrics[1][key]
            for key in ("prompt_tokens", "completion_tokens")}, "owned_npu_unloaded": True, "selector_restored": True}


def wait_for(predicate, seconds, message):
    deadline = time.monotonic() + seconds
    while not predicate():
        require(time.monotonic() < deadline, message)
        time.sleep(.025)


def attest_foreground_admission():
    hos = runpy.run_path(str(REPO / "scripts/hos-gateway"))["load_hos"]()
    hos.require_exclusive_experiment_fds("Physical observer drain foreground")
    hos.assert_off("npu")
    print(json.dumps({"foreground_admitted_at": time.monotonic()}))


def qualify_live_drain(scratch):
    with physical_observer_lane(scratch, ttl=120) as (hos, npu, lane, socket_path, epochs):
        require(all(hos.lease_status(name) == "free" for name in ("gpu", "npu", "experiment-gpu", "experiment-npu")),
                "managed accelerators and experiment reservations must start free")
        hos.assert_off("gpu")
        require(hos.gateway_passthrough("npu") == 0, "public NPU gateway must be reachable and idle")
        with ThreadPoolExecutor(max_workers=1) as pool:
            started, first = Event(), []
            connection = PrivateConnection(socket_path, timeout=75)
            result = pool.submit(native_stream, connection, "/observer/v1/chat/completions", started, first, 192)
            require(started.wait(timeout=80), "observer did not emit native content")
            if not first:
                result.result()
            require(first and len(epochs) == 1 and lane.status()["active"] == 1 and not result.done(),
                    "observer did not own an active generation before the experiment")
            epoch = npu["require_invocation"](hos, epochs[0])
            hos.guard_exclusive_start("gpu")
            hos.assert_off("gpu")
            command = [str(REPO / "scripts/hos"), "experiment", "--exclusive", "--", sys.executable,
                       "-B", str(Path(__file__).resolve()), "--attest-foreground-admission"]
            experiment = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                wait_for(lambda: hos.preempt_requested("npu") or experiment.poll() is not None, 4,
                         "official experiment did not reserve the NPU during generation")
                require(experiment.poll() is None and lane.status()["active"] == 1 and not lane.reap(),
                        "foreground proceeded or the observer reaped before its generation drained")
                require(expect_deferred(socket_path) == "background memory observer paused",
                        "new observer request did not defer at the reservation gate")
                deferred = time.monotonic()
                npu["require_invocation"](hos, epoch)
                last_output = result.result(timeout=65)
                require(first[0] < deferred < last_output, "no native observer output followed reservation")
                wait_for(lambda: not lane.status()["active"] and hos.lease_status("agent-npu") == "free", 4,
                         "the completed observer did not release its agent slot")
                drained = time.monotonic()
                require(experiment.poll() is None, "foreground exited before the gateway released its model lease")
                npu["require_invocation"](hos, epoch)
                hos.wait_passthrough_drain("npu", 10)
                require(lane.reap() and not lane.held and lane.clock() - lane.last < lane.ttl,
                        "the reservation did not reap the warm observer model before its TTL")
                stdout, stderr = experiment.communicate(timeout=20)
                require(experiment.returncode == 0, "foreground experiment failed: " + stderr[-1200:])
                admitted = json.loads(stdout)["foreground_admitted_at"]
                require(last_output < drained < admitted, "foreground was admitted before native observation drained")
            finally:
                if experiment.poll() is None:
                    experiment.terminate()
                    try:
                        experiment.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        experiment.kill()
                        experiment.wait()
                experiment.stdout.close()
                experiment.stderr.close()
        statuses = [(row["source"], row["status"]) for row in
                    map(json.loads, hos.METRICS.read_text().splitlines())]
        require(statuses == [("observer", 503), ("observer", 200)], "expected exactly one native observer receipt")
    return {"model": MODEL, "observer_invocation": epoch, "observer_gateway_statuses": [503, 200],
            "native_output_continued_after_reservation": True, "foreground_admitted_after_drain": True,
            "owned_npu_unloaded": True, "selector_restored": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--bun", type=Path)
    parser.add_argument("--node", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check-live-foreground", action="store_true",
                      help="require inherited exclusive HOS leases and verify a competing native generation")
    mode.add_argument("--check-live-drain", action="store_true",
                      help="verify an active observer drains before an official foreground experiment")
    mode.add_argument("--attest-foreground-admission", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--inside", nargs=2, metavar=("VERSION", "OUTER_NETNS"), help=argparse.SUPPRESS)
    parser.add_argument("--inside-llm-timeout-ms", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.inside_llm_timeout_ms is not None and (not args.inside or not 500 <= args.inside_llm_timeout_ms <= 300000):
        parser.error("--inside-llm-timeout-ms requires --inside and 500 to 300000 milliseconds")
    os.umask(0o077)
    if args.inside:
        inner(*args.inside, llm_timeout_ms=str(args.inside_llm_timeout_ms or TIMEOUT))
        return
    if args.attest_foreground_admission:
        attest_foreground_admission()
        return
    if not (args.check_live_foreground or args.check_live_drain):
        if not args.archive or any(path is None or not path.is_absolute() for path in (args.bun, args.node)):
            parser.error("provide the pinned archive and absolute Bun and Node paths")
        if any(shutil.which(command) is None for command in ("bwrap", "socat")):
            parser.error("Bubblewrap and socat are required")
        lock = json.loads((REPO / "docs/bench/claude-mem-observer.lock.json").read_text())

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    with tempfile.TemporaryDirectory(prefix="hos-physical-observer-") as directory:
        scratch = Path(directory)
        if args.check_live_foreground:
            receipt = qualify_live_foreground(scratch)
        elif args.check_live_drain:
            receipt = qualify_live_drain(scratch)
        else:
            receipt = qualify(args, scratch, lock)
        print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"physical observer: {exc}")
