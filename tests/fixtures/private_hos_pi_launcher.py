#!/usr/bin/python3 -B
"""Exercise the installed-layout Pi assignment launcher using private Herdr and CPU fixtures."""

import argparse
import contextlib
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time


HOS = "/candidate/lib/hos"
HC = "/fixture/hc"
SELF = "/fixture/private_hos_pi_launcher.py"
MODEL = "hos-qwen4"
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
        if self.path not in {"/ready", "/v1/models"}:
            return self.send_error(404)
        body = json.dumps({"data": [{"id": MODEL}]} if self.path == "/v1/models" else {"status": "ok"}).encode()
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
            require(all(fixture.held(name) for name in fixture.lease_names), "Native request lacked exclusive HOS leases")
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
            else:
                require(argv in (["--user", "start", "hos-gpu.service"], ["--user", "stop", "hos-gpu.service"]),
                        f"Unexpected fixture systemd request: {argv}")
                fixture.transitions.append(argv[1])
                if argv[1] == "start":
                    require(fixture.gpu is None, "GPU fixture was started twice")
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
    def __init__(self, path):
        self.gpu = None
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


def probe(outside_netns):
    require(os.readlink("/proc/self/ns/net") != outside_netns and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path(path).exists() for path in ("/home", "/dev/dri", "/dev/kfd", "/dev/accel", "/run/user")),
            "Private CPU-only namespace was not established")
    with tempfile.TemporaryDirectory(prefix="pi-launcher-") as temporary:
        scratch = Path(temporary)
        host = HostFixture(scratch)
        home, bin_dir, repo, checkout = (scratch / part for part in ("home", "bin", "repo", "checkout"))
        for path in (home, bin_dir, repo):
            path.mkdir(mode=0o700)
        env = scratch / "host.env"
        env.write_text("HOS_MEM_FLOOR_GIB=0\n")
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
        host.lease_names = ("gpu", "agent-gpu", "wt-" + digest)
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

        with host.service():
            run(HC, "server", "start", "--json")
            try:
                run(HOS, "assign", "light-editor", "--harness", "pi", "--pi-package", "/package", "--name", NAME,
                    "--worktree", str(checkout), "--task", str(task), "--timeout", "25")
                first = wait_for(finished, "First native HOS Pi assignment did not finish")
                require(first["harness"] == "pi" and first["session"] and not any(host.held(name) for name in host.lease_names),
                        "First assignment failed to persist session identity or release its leases")
                sessions = record.parent / ".pi" / first["pi_job_id"] / "sessions"
                transcript, = sessions.iterdir()
                seed_bytes = transcript.read_bytes()
                require(json.loads(seed_bytes.splitlines()[0])["id"] == first["session"],
                        "First HOS receipt did not match the Pi native transcript header")
                run(HOS, "steer", NAME, UPDATE)
                require(host.continuation_active.wait(8), "The exact native Pi continuation never reached the private provider")
                active = assignment()
                stale = run(HOS, "_lease-hold", "--name", NAME, "--pi-turn", first["pi_turn"], check=False)
                require(stale.returncode != 0 and "no longer owns" in stale.stderr and assignment() == active,
                        "The previous native turn was able to mutate the active continuation")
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
                require(not host.errors and host.gpu is None and not any(host.held(name) for name in host.lease_names)
                        and host.transitions == ["stop", "start", "stop"] * 2
                        and host.requests == [("seed", first["session"]), ("continuation", first["session"])],
                        f"Unexpected private requests or cleanup: {host.errors}, {host.transitions}, {host.requests}")
            finally:
                host.continue_reply.set()
                run(HC, "server", "stop", "--json")
    require(not scratch.exists(), "Private launcher scratch directory survived teardown")
    return {"verified": True, "pi": "1.10.0", "provider": "scripted CPU", "real_private_herdr": True,
            "installed_layout": True, "same_native_session": True, "stale_native_turn_refused": True,
            "provider_requests": len(host.requests), "exact_leases_released": True, "private_teardown": True}


def main():
    if sys.argv[1:2] == ["--unit-shim"]:
        return unit_shim(sys.argv[2:])
    if sys.argv[1:2] == ["--podman-shim"]:
        require(sys.argv[2:] == ["container", "exists", "hos-gufo"], "Unexpected private Podman call")
        return 1
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pi-prefix", type=Path)
    parser.add_argument("--hc", type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        print(json.dumps(probe(args.outside_netns), indent=2))
        return 0
    if not args.pi_prefix or not args.pi_prefix.is_absolute() or not args.hc or not args.hc.is_absolute():
        parser.error("--pi-prefix and --hc require absolute installed paths")
    if not (bwrap := shutil.which("bwrap")):
        parser.error("Bubblewrap is required")
    self = Path(__file__).resolve()
    repo = self.parents[2]
    files = {SELF: self, HC: args.hc.resolve(strict=True), HOS: repo / "scripts/hos",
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
    return subprocess.run(command, check=False, timeout=90).returncode


if __name__ == "__main__":
    sys.exit(main())
