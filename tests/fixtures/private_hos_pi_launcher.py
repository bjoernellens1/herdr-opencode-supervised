#!/usr/bin/python3 -B
"""Exercise the installed-layout Pi assignment launcher using private Herdr and CPU fixtures."""

import argparse
import contextlib
import fcntl
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid


HOS = "/candidate/lib/hos"
GATEWAY = "/candidate/lib/hos-gateway"
HC = "/fixture/hc"
SELF = "/fixture/private_hos_pi_launcher.py"
MODEL = "hos-qwen4"
MODEL_REL = "fixture/qwen4-35b-a3b-ud-q4_k_xl-00001-of-00002.gguf"
NAME = "pi-launcher"
SEED = "Remember the key HOS-LAUNCHER-7."
UPDATE = "Return the remembered key."
ANSWER = "HOS-LAUNCHER-7"


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def run(*argv, cwd=None, check=True):
    result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=12)
    if check and result.returncode:
        raise RuntimeError(f"{Path(argv[0]).name} {argv[1:3]} failed: {result.stderr.strip()[-1000:]}")
    return result


def wait_for(predicate, detail, timeout=12):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(.025)
    raise RuntimeError(detail)


class GufoFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        bodies = {"/ready": {"status": "ok"}, "/v1/models": {"data": [{"id": MODEL}]}, "/props": {
            "model_alias": MODEL, "model_path": "/models/" + MODEL_REL, "modalities": {"vision": False},
            "default_generation_settings": {"n_ctx": 131072}, "total_slots": 1,
        }}
        if self.path not in bodies:
            return self.send_error(404)
        body = json.dumps(bodies[self.path]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def emit(self, text, reason=None):
        data = {"id": "fixture", "object": "chat.completion.chunk", "created": 1, "model": MODEL,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": reason}]}
        self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def do_POST(self):
        fixture = self.server.fixture
        try:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            sid = self.headers["X-Session-Id"]
            require(self.path == "/v1/chat/completions" and body.get("model") == MODEL and body.get("stream") is True
                    and body.get("reasoning_effort") == "none" and self.headers.get("Authorization") is None,
                    "Unexpected provider route, role, or credential")
            require(all(fixture.held(name) for name in fixture.lease_names), "Native request lacked its HOS leases")
            if fixture.shared:
                require(not fixture.held("agent-gpu") and self.headers.get("X-HOS-Shared-Registration") is None
                        and self.headers.get("X-HOS-Shared-Worker") is None, "Shared worker borrowed or leaked authority")
            require(not fixture.held("npu") and not fixture.held("agent-npu"), "GPU launch acquired an unrelated NPU lease")
            users = [json.dumps(row["content"]) for row in body["messages"] if row["role"] == "user"]
            require(users and SEED in users[0], "Original user turn missing from native session")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if len(users) == 1:
                fixture.requests.append(("seed", sid))
                self.emit("Saved.", "stop")
            else:
                require(len(users) == 2 and UPDATE in users[1], "Unexpected continuation prompt")
                fixture.requests.append(("continuation", sid))
                self.emit("HOS-")
                fixture.continuation_active.set()
                require(fixture.continue_reply.wait(8), "The fixture did not release its continuation")
                self.emit("LAUNCHER-7", "stop")
            self.wfile.write(b"data: [DONE]\n\n")
        except Exception as exc:
            fixture.errors.append(str(exc))


class GpuUnitFixture(socketserver.StreamRequestHandler):
    def handle(self):
        fixture = self.server.fixture
        argv = json.loads(self.rfile.readline())
        expected = ["--user", "show", "-p", "ActiveState", "--value", "hos-gpu.service"]
        try:
            if argv == expected:
                answer = "active\n" if fixture.gpu else "inactive\n"
            elif argv in (expected[:4] + ["-p", "InvocationID", "hos-gpu.service"],
                          expected[:4] + ["-p", "InvocationID", "-p", "MainPID", "-p", "ControlGroup", "hos-gpu.service"]):
                active = fixture.unit_process is not None and fixture.unit_process.poll() is None
                answer = f"ActiveState={'active' if active else 'inactive'}\nInvocationID={fixture.invocation}\n"
                if "MainPID" in argv:
                    answer += f"MainPID={fixture.unit_process.pid if active else 0}\nControlGroup=/fixture/hos-gpu.service\n"
            else:
                require(argv in (["--user", "start", "hos-gpu.service"], ["--user", "stop", "hos-gpu.service"]),
                        f"Unexpected fixture systemd request: {argv}")
                fixture.transitions.append(argv[1])
                if argv[1] == "start":
                    require(fixture.gpu is None, "GPU fixture was started twice")
                    if fixture.shared:
                        fixture.start_witnesses()
                    fixture.gpu = ThreadingHTTPServer(("127.0.0.1", 18080), GufoFixture)
                    fixture.gpu.fixture = fixture
                    fixture.gpu_thread = threading.Thread(target=fixture.gpu.serve_forever, kwargs={"poll_interval": .02})
                    fixture.gpu_thread.start()
                else:
                    fixture.stop_gpu()
                answer = ""
            reply = {"status": 0, "stdout": answer}
        except Exception as exc:
            fixture.errors.append(str(exc))
            reply = {"status": 1, "stdout": ""}
        self.wfile.write(json.dumps(reply).encode() + b"\n")


class HostFixture:
    def __init__(self, path, shared=False):
        self.shared = shared
        self.gpu = None
        self.unit_process = self.container_process = None
        self.invocation = self.container_id = ""
        self.requests, self.transitions, self.errors = [], [], []
        self.continuation_active, self.continue_reply = threading.Event(), threading.Event()
        self.runtime = path / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.address = path / "systemd.sock"

    def held(self, name):
        path = self.runtime / "hos" / f"{name}.lock"
        if not path.is_file():
            return False
        with path.open("rb") as lease:
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    def stop_gpu(self):
        if self.gpu is not None:
            self.gpu.shutdown()
            self.gpu.server_close()
            self.gpu_thread.join(2)
            self.gpu = None
        for process in (self.unit_process, self.container_process):
            if process is not None:
                process.terminate()
                process.wait(timeout=2)
        self.unit_process = self.container_process = None

    def start_witnesses(self):
        self.invocation = uuid.uuid4().hex
        self.unit_process = subprocess.Popen([
            "/usr/bin/python3", "-c", "import time; time.sleep(120)", "--speculative", "mtp",
            "--context", "131072", "--sessions", "1", "--served-model-name", MODEL, "--model", "/models/" + MODEL_REL,
        ])
        self.replace_container()

    def replace_container(self):
        if self.container_process is not None:
            self.container_process.terminate()
            self.container_process.wait(timeout=2)
        self.container_process = subprocess.Popen(["/usr/bin/sleep", "120"])
        self.container_id = uuid.uuid4().hex + uuid.uuid4().hex

    @contextlib.contextmanager
    def service(self):
        with socketserver.UnixStreamServer(str(self.address), GpuUnitFixture) as server:
            server.fixture = self
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            worker.start()
            try:
                yield
            finally:
                self.continue_reply.set()
                server.shutdown()
                worker.join(2)
                self.stop_gpu()
            require(not worker.is_alive(), "Private service shim did not exit")


def unit_shim(argv):
    with socket.socket(socket.AF_UNIX) as control:
        control.connect(os.environ["FIXTURE_SYSTEMD_SOCKET"])
        control.sendall(json.dumps(argv).encode() + b"\n")
        with control.makefile("rb") as incoming:
            reply = json.loads(incoming.readline())
    print(reply["stdout"], end="")
    return reply["status"]


@contextlib.contextmanager
def private_gateway(host):
    gateway = runpy.run_path(GATEWAY)
    hos = gateway["load_hos"]()
    lane = gateway["Lane"](hos, "gpu")
    original_verify = lane.verify_pi_connection

    def container_witness(service_group, *, timeout):
        require(service_group == "/fixture/hos-gpu.service" and 0 < timeout <= 2, "Unexpected fixture container probe")
        pid = host.container_process.pid
        start = hos.proc_start(pid)
        require(start is not None, "Private Gufo container witness is not running")
        return host.container_id, pid, start, f"/fixture/libpod-{host.container_id}.scope"

    def verify_after_connect(registration, owner):
        if host.replace_before_post:
            host.replace_before_post = False
            host.replace_container()
        return original_verify(registration, owner)

    host.replace_before_post = False
    hos.overlap_gpu_container = container_witness
    lane.verify_pi_connection = verify_after_connect
    handler = type("PrivateSharedPi", (gateway["Handler"],), {"lane": lane})
    with ThreadingHTTPServer(("127.0.0.1", 18090), handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            yield hos, lane
        finally:
            server.shutdown()
            thread.join(2)
            with lane.mutex:
                if lane.held:
                    lane._release()
            require(not thread.is_alive() and not lane.held, "Private gateway did not release its owner lease")


def gateway_call(route, *, method="GET", headers=None):
    body = None if method == "GET" else json.dumps({"model": MODEL, "stream": True, "messages": [
        {"role": "user", "content": "An unauthorized fixture request must never reach Gufo."},
    ]})
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", 18090, timeout=10)) as connection:
        connection.request(method, route, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response.read()


def registration_headers(hos, name, token):
    return dict(zip(hos.PI_SHARED_HEADERS, (name, token)))


def check_stale_owner(hos, host, checkout):
    owner = hos.pi_shared_owner()
    token = "9" * 32
    stat = checkout.stat()
    name = hos.shared_attach("gpu", SimpleNamespace(name="fixture-stale-owner"), MODEL, pi_pin={
        "owner": owner, "token": token, "worktree": str(checkout), "checkout": [stat.st_dev, stat.st_ino],
    })
    try:
        wrapper = host.unit_process.pid
        host.replace_before_post = True
        status, response = gateway_call(hos.PI_SHARED_CHAT, method="POST", headers=registration_headers(hos, name, token))
        require(status == 503 and b"owner changed before request forwarding" in response
                and not host.replace_before_post and host.unit_process.pid == wrapper
                and len(host.requests) == 2,
                "A changed Gufo container reached upstream under the unchanged wrapper")
    finally:
        hos.shared_unregister(name, token=token)


def probe(outside_netns, shared, operator_default):
    require(os.readlink("/proc/self/ns/net") != outside_netns and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path(path).exists() for path in ("/home", "/dev/dri", "/dev/kfd", "/dev/accel", "/run/user")),
            "Private CPU-only namespace was not established")
    with tempfile.TemporaryDirectory(prefix="pi-launcher-") as temporary:
        scratch = Path(temporary)
        host = HostFixture(scratch, shared=shared)
        home, bin_dir, repo, checkout = (scratch / part for part in ("home", "bin", "repo", "checkout"))
        for path in (home, bin_dir, repo):
            path.mkdir(mode=0o700)
        env = scratch / "host.env"
        gpu_settings = f"HOS_MEM_FLOOR_GIB=0\nGUFO_MODEL_REL={MODEL_REL}\n"
        env.write_text(gpu_settings + ("HOS_GPU_WORKER_HARNESS=pi\nHOS_PI_PACKAGE=/package\n" if operator_default else ""))
        os.environ.update(HOME=str(home), PATH=f"{bin_dir}:/usr/bin:/bin", XDG_RUNTIME_DIR=str(host.runtime),
                          XDG_CONFIG_HOME=str(home / ".config"), XDG_STATE_HOME=str(home / ".local/state"),
                          XDG_DATA_HOME=str(home / ".local/share"), HOS_HOST_ENV=str(env), HOS_HC=HC,
                          HC_SOCKET=str(scratch / "herdr.sock"), FIXTURE_SYSTEMD_SOCKET=str(host.address))
        for name, mode in (("systemctl", "--unit-shim"), ("podman", "--podman-shim")):
            shim = bin_dir / name
            shim.write_text(f'#!/bin/sh\nexec /usr/bin/python3 -B {SELF} {mode} "$@"\n')
            shim.chmod(0o700)
        run("git", "init", "-q", cwd=repo)
        run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "seed", cwd=repo)
        run("git", "worktree", "add", "--detach", str(checkout), cwd=repo)
        digest = hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]
        worktree_lease = "wt-" + digest
        host.lease_names = ("gpu", worktree_lease) if shared else ("gpu", "agent-gpu", worktree_lease)
        task = scratch / "task.txt"
        task.write_text(SEED)
        record = home / ".local/state/hos/assignments" / f"{NAME}.json"

        def assignment():
            return json.loads(record.read_text())

        def finished():
            current = assignment()
            if current["state"] in {"failed", "busy"}:
                log = Path(current["log"])
                raise RuntimeError(f"Pi assignment did not succeed: {current.get('error')} {log.read_text()[-1200:] if log.exists() else ''}")
            if current["state"] == "done" and json.loads(run(HC, "get", current["pi_terminal"], "--json").stdout)["state"] == "finished":
                return current

        gateway_context = private_gateway(host) if shared else contextlib.nullcontext()
        with host.service(), gateway_context as gateway:
            if shared:
                hos, lane = gateway
                status, _ = gateway_call(hos.PI_SHARED_CHAT, method="POST",
                                         headers=registration_headers(hos, NAME, "8" * 32))
                require(status == 503 and not host.transitions and not host.requests,
                        "Unowned shared request started a GPU service")
                require(gateway_call("/ready")[0] == 200 and host.held("gpu"),
                        "Ordinary gateway readiness did not establish the owned lane")
                status, _ = gateway_call(hos.PI_SHARED_CHAT, method="POST")
                require(status == 400 and not host.requests, "Missing authority was sent to the warm GPU provider")
            run(HC, "server", "start", "--json")
            try:
                runtime = (("explorer", "--backend", "gpu", "--effort", "off") if operator_default
                           else ("light-editor", "--harness", "pi", "--pi-package", "/package"))
                run(HOS, "assign", *runtime, "--name", NAME,
                    "--worktree", str(checkout), "--task", str(task), "--timeout", "25", *(("--share",) if shared else ()))
                first = wait_for(finished, "First native HOS Pi assignment did not finish")
                require(first["harness"] == "pi" and first["session"] and host.held("gpu") == shared
                        and not host.held(worktree_lease) and not host.held("agent-gpu"),
                        "First assignment failed to persist session identity or release its leases")
                sessions = record.parent / ".pi" / first["pi_job_id"] / "sessions"
                transcript, = sessions.iterdir()
                seed_bytes = transcript.read_bytes()
                require(json.loads(seed_bytes.splitlines()[0])["id"] == first["session"],
                        "First HOS receipt did not match the Pi native transcript header")
                if operator_default:
                    require(first["pi_options"]["package_prefix"] == "/package",
                            "Omitted harness did not persist the operator-pinned Pi package")
                    env.write_text(gpu_settings + "HOS_GPU_WORKER_HARNESS=opencode\n")
                run(HOS, "steer", NAME, UPDATE)
                require(host.continuation_active.wait(8), "The exact native Pi continuation never reached the private provider")
                active = assignment()
                stale = run(HOS, "_lease-hold", "--name", NAME, "--pi-turn", first["pi_turn"], check=False)
                require(stale.returncode != 0 and "no longer owns" in stale.stderr and assignment() == active,
                        "The previous native turn was able to mutate the active continuation")
                if shared:
                    (registration,) = hos.shared_registry()
                    token = registration["pi"]["token"]
                    status, response = gateway_call(hos.PI_SHARED_CHAT, method="POST",
                                                    headers=registration_headers(hos, NAME, "0" * 32))
                    require(status == 503 and b"registration is absent or stale" in response,
                            "A wrong registration token reached the provider")
                    with contextlib.ExitStack() as experiment:
                        hos.acquire(experiment, ["experiment-gpu"])
                        status, response = gateway_call(hos.PI_SHARED_CHAT, method="POST",
                                                        headers=registration_headers(hos, NAME, token))
                        require(status == 503 and b"reserved for an experiment" in response and not lane.reap(),
                                "The queued experiment neither fenced new work nor let its admitted turn drain")
                        host.continue_reply.set()
                        wait_for(finished, "Native Pi continuation did not drain before its queued experiment")
                host.continue_reply.set()
                next_turn = wait_for(finished, "Native Pi continuation did not finish")
                require(next_turn["session"] == first["session"] and next_turn["pi_job_id"] == first["pi_job_id"]
                        and next_turn["worktree"] == first["worktree"] == str(checkout)
                        and next_turn["pi_core"] == first["pi_core"] and next_turn["pi_terminal"] != first["pi_terminal"]
                        and next_turn["pi_turn"] != first["pi_turn"] and next_turn["steers"] == 1
                        and run(HOS, "logs", NAME).stdout.splitlines().count(ANSWER) == 1,
                        "The launcher did not preserve the exact Pi session with one continuation")
                resumed = transcript.read_bytes()
                require(list(sessions.iterdir()) == [transcript] and resumed.startswith(seed_bytes)
                        and len(resumed) > len(seed_bytes) and not run("git", "status", "--porcelain", cwd=checkout).stdout,
                        "Pi replaced its preceding session or modified the read-only worktree")
                if shared:
                    require(hos.shared_registry() == [], "A completed shared turn retained its registration")
                    check_stale_owner(hos, host, checkout)
                expected_transitions = ["stop", "start"] if shared else ["stop", "start", "stop"] * 2
                require(not host.errors and (host.gpu is not None) == shared and host.held("gpu") == shared
                        and not host.held("agent-gpu") and not host.held(worktree_lease)
                        and host.transitions == expected_transitions
                        and host.requests == [("seed", first["session"]), ("continuation", first["session"])],
                        f"Unexpected private requests or cleanup: {host.errors}, {host.transitions}, {host.requests}")
            finally:
                host.continue_reply.set()
                run(HC, "server", "stop", "--json")
        require(host.gpu is None and not any(host.held(lease) for lease in ("gpu", "agent-gpu", worktree_lease))
                and (not shared or host.transitions == ["stop", "start", "stop"]),
                "Private service or leases survived shutdown")
    require(not scratch.exists(), "Private launcher scratch directory survived teardown")
    return {"verified": True, "pi": "1.10.0", "provider": "scripted CPU", "real_private_herdr": True,
            "installed_layout": True, "same_native_session": True, "stale_native_turn_refused": True,
            "provider_requests": len(host.requests), "exact_leases_released": True, "private_teardown": True,
            **({"operator_default_selected": True, "resume_survived_policy_rollback": True} if operator_default else {}),
            **({"shared_gateway": True, "queued_experiment_refused": True, "changed_container_refused": True} if shared else {})}


def main():
    if sys.argv[1:2] == ["--unit-shim"]:
        return unit_shim(sys.argv[2:])
    if sys.argv[1:2] == ["--podman-shim"]:
        require(sys.argv[2:] == ["container", "exists", "hos-gufo"], "Unexpected private Podman call")
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pi-prefix", type=Path)
    parser.add_argument("--hc", type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--shared", action="store_true", help="exercise the real candidate shared gateway handler")
    modes.add_argument("--operator-default", action="store_true", help="exercise implicit Pi selection and policy rollback")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        print(json.dumps(probe(args.outside_netns, args.shared, args.operator_default), indent=2))
        return 0
    if not args.pi_prefix or not args.pi_prefix.is_absolute() or not args.hc or not args.hc.is_absolute():
        parser.error("--pi-prefix and --hc require absolute installed paths")
    if not (bwrap := shutil.which("bwrap")):
        parser.error("Bubblewrap is required")
    self = Path(__file__).resolve()
    repo = self.parents[2]
    files = {SELF: self, HC: args.hc.resolve(strict=True), HOS: repo / "scripts/hos", GATEWAY: repo / "scripts/hos-gateway",
             "/candidate/lib/hos_pi_worker.py": repo / "scripts/hos_pi_worker.py",
             "/candidate/lib/hos-numbered-read.mjs": repo / "pi-extensions/hos-numbered-read.mjs",
             "/candidate/lib/context/managed-chat-opencode.json": repo / "config/opencode.json",
             "/package": args.pi_prefix.resolve(strict=True)}
    command = [bwrap, "--unshare-net", "--unshare-pid", "--unshare-ipc", "--die-with-parent", "--new-session",
               "--clearenv", "--ro-bind", "/usr", "/usr", "--tmpfs", "/usr/local", "--symlink", "usr/bin", "/bin",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
               "--tmpfs", "/tmp", "--chdir", "/tmp", "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin"]
    for target, source in files.items():
        command.extend(("--ro-bind", str(source), target))
    command += ["--", "/usr/bin/python3", "-B", SELF, "--outside-netns", os.readlink("/proc/self/ns/net")]
    if args.shared:
        command.append("--shared")
    if args.operator_default:
        command.append("--operator-default")
    return subprocess.run(command, check=False, timeout=90).returncode


if __name__ == "__main__":
    sys.exit(main())
