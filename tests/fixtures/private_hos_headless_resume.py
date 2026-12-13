#!/usr/bin/env python3
"""Check one explicit headless restart through installed Herdr and OpenCode.

This uses a disposable scripted CPU provider and operator CLI. It makes no
claim about managed ownership transfer or retries of the operator command.
"""

import argparse
import contextlib
import fcntl
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading

from native_opencode_readiness import fixture_env
from private_hos_continuation import scripted_stream
from private_hos_recovery import fail_unless
from private_hos_running_worker_handback import wait_for
from private_hos_scoped_q8_worker import native_export

ROOT = Path(__file__).resolve().parents[2]
NAME = "private-headless-worker"
FIRST = "Private headless original task 572."
FOLLOWUP = "Private headless follow-up task 361."
ANSWER = "Private headless follow-up receipt 361."
PRIMARY = "hos-qwen4"
SMALL = "fixture-headless-title"
INSTALLED_ASSETS = {
    "hos": "scripts/hos",
    "hos-gateway": "scripts/hos-gateway",
    "context/managed-chat-opencode.json": "config/opencode.json",
}


class ScriptedGateway(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/ready":
            data = {}
        elif self.path == "/v1/models":
            data = {"data": [{"id": PRIMARY}]}
        else:
            return self.send_error(404)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if self.path != "/v1/chat/completions" or not 1 <= length <= 128 * 1024:
            return self.send_error(400)
        body = json.loads(self.rfile.read(length))
        model = body["model"]
        session = self.headers.get("x-opencode-session-id")
        users = [json.dumps(row["content"]) for row in body["messages"] if row["role"] == "user"]
        history = [(text.count(FIRST), text.count(FOLLOWUP)) for text in users]
        initial = model == PRIMARY and history == [(1, 0)]
        if model == PRIMARY and self.server.attempt_registration is not None:
            registration = json.loads(self.server.attempt_registration.read_bytes())
            self.server.primary_attempts.append(registration["opencode"])
        if model == SMALL:
            self.server.titles.append(session)
            answer = "Private headless assignment"
        elif initial:
            self.server.primary.append(("initial", session))
            answer = "Private headless partial response."
        elif model == PRIMARY and history == [(1, 0), (0, 1)]:
            self.server.primary.append(("continuation", session))
            answer = ANSWER
        else:
            self.server.primary.append(("unexpected", session))
            return self.send_error(400)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        data = scripted_stream(model, {"content": answer}, "stop")
        try:
            if initial:
                # Leave the initial request in flight until the real operator cancels.
                self.wfile.write(data.split(b"\n\n", 1)[0] + b"\n\n")
                self.wfile.flush()
                self.connection.settimeout(16)
                if self.connection.recv(1) == b"":
                    self.server.initial_disconnected.set()
            else:
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            if initial:
                self.server.initial_disconnected.set()
        except TimeoutError:
            # The probe requires observed EOF; a deadline here cannot pass it.
            pass


def gateway_status():
    with contextlib.closing(HTTPConnection("127.0.0.1", 18090, timeout=.5)) as client, contextlib.suppress(OSError):
        client.request("GET", "/hos/status")
        with client.getresponse() as response:
            if response.status == 200:
                return json.loads(response.read(4096))
    return {}


def process_stat(pid):
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()


@contextlib.contextmanager
def pause_native_opencode(worker, registration, executable):
    """Keep the registered worker live while controlling which request the replacement receives."""
    parent = worker["pid"]
    fail_unless(type(parent) is int and parent > 1 and parent == registration["pid"]
                and process_stat(parent)[19] == registration["start"], "the registered private worker process changed")
    children = Path(f"/proc/{parent}/task/{parent}/children").read_text().split()
    fail_unless(len(children) == 1, "the pinned private worker did not have one native OpenCode child")
    child, = map(int, children)
    process = Path(f"/proc/{child}")
    descriptor = os.pidfd_open(child)
    stopped = False
    try:
        fail_unless(int(process_stat(child)[1]) == parent and process_stat(parent)[19] == registration["start"]
                    and (process / "exe").samefile(executable) and (process / "cwd").samefile(worker["cwd"]),
                    "the private worker child was not the pinned OpenCode process and checkout")
        signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
        stopped = True
        wait_for(lambda: process_stat(child)[0] == "T", "the private OpenCode child did not pause", 3)
        yield child
    finally:
        if stopped:
            with contextlib.suppress(ProcessLookupError):
                signal.pidfd_send_signal(descriptor, signal.SIGCONT)
        os.close(descriptor)


def installed_command(library):
    fail_unless(library.is_dir() and library.resolve(strict=True) == library, "use the canonical installed library")
    entry = library.parent.parent / "bin/hos"
    fail_unless(entry.is_symlink() and os.readlink(entry) == str(library / "hos"),
                "installed hos command does not point to the verified library")
    return entry


def verify_installed_assets(library):
    assets = {}
    for name, source in INSTALLED_ASSETS.items():
        path = library / name
        fail_unless(path.is_file() and path.resolve(strict=True) == path, f"invalid installed asset: {name}")
        raw = path.read_bytes()
        fail_unless(raw == (ROOT / source).read_bytes(), f"installed asset differs from the reviewed checkout: {name}")
        assets[name] = hashlib.sha256(raw).hexdigest()
    return assets


def start_gateway(stack, env, argv):
    gateway = subprocess.Popen(argv, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop():
        if gateway.poll() is None:
            gateway.terminate()
            try:
                gateway.wait(timeout=3)
            except subprocess.TimeoutExpired:
                gateway.kill()
                gateway.wait(timeout=3)

    stack.callback(stop)

    def ready():
        fail_unless(gateway.poll() is None, "private HOS gateway exited unexpectedly")
        status = gateway_status()
        return status.get("held") is False and status.get("passthrough_active") == 0

    wait_for(ready, "private HOS gateway did not become ready")
    return gateway, stop


def probe(args):
    if (args.outside_netns == os.readlink("/proc/self/ns/net")
            or {name for _, name in socket.if_nameindex()} != {"lo"}
            or any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))):
        raise RuntimeError("Private loopback and no accelerator devices are required")
    gateway_restart = args.gateway_restart or args.gateway_restart_before_cancel
    with tempfile.TemporaryDirectory(prefix="hos-headless-") as temporary, contextlib.ExitStack() as stack:
        root = Path(temporary)
        gateway_command = (sys.executable, "-B", ROOT / "scripts/hos-gateway")
        worker_command = (sys.executable, ROOT / "scripts/hos")
        config_source = ROOT / "config/opencode.json"
        installed = {}
        if args.installed_lib:
            worker_command = (installed_command(args.installed_lib),)
            gateway_command = (args.installed_lib / "hos-gateway",)
            config_source = args.installed_lib / "context/managed-chat-opencode.json"
            installed = {"installed_assets_sha256": verify_installed_assets(args.installed_lib),
                         "installed_hos_command": str(worker_command[0]),
                         "installed_gateway_command": str(gateway_command[0])}
        ports = (18080,) if gateway_restart else (18080, 18090)
        for port in ports:
            provider = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", port), ScriptedGateway))
            thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            stack.callback(thread.join, 2)
            stack.callback(provider.shutdown)
        provider.primary, provider.titles = [], []
        provider.attempt_registration = None
        provider.primary_attempts = []
        provider.initial_disconnected = threading.Event()
        env = fixture_env(root, 18090)
        env.pop("OPENCODE_CONFIG_CONTENT")
        env["HOS_HC"] = args.hc
        host = root / "host.env"
        # The scripted loopback server allocates no model or inference memory.
        host.write_text("HOS_SHARE_SESSION_GIB=0\nHOS_MEM_FLOOR_GIB=0\n")
        env["HOS_HOST_ENV"] = str(host)
        shim = root / "bin"
        shim.mkdir()
        ctl = shim / "systemctl"
        unexpected_ctl = root / "unexpected-systemctl"
        ctl.write_text('#!/bin/sh\n'
                       '[ "$*" = "--user show -p ActiveState --value hos-gpu.service" ] '
                       f'|| {{ touch {shlex.quote(str(unexpected_ctl))}; exit 99; }}\n'
                       'printf "active\\n"\n')
        ctl.chmod(0o700)
        env["PATH"] = str(shim) + ":" + env["PATH"]
        runtime = Path(env["XDG_RUNTIME_DIR"]) / "hos"
        runtime.mkdir(mode=0o700)
        registration_path = runtime / f"shared-{NAME}.json"
        if args.gateway_restart_before_cancel:
            provider.attempt_registration = registration_path
        fake_owner = stack.enter_context((runtime / "gpu.lock").open("w"))
        fcntl.flock(fake_owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if gateway_restart:
            gateway, stop_gateway = start_gateway(stack, env, gateway_command)

        config = json.loads(config_source.read_bytes())
        config["small_model"] = "hos-gpu/headless-title"
        config["providers"]["hos-gpu"]["models"]["headless-title"] = {
            "modelID": SMALL, "name": "Private headless title", "limit": {"context": 4096, "output": 128}}
        config_dir = Path(env["XDG_CONFIG_HOME"]) / "opencode"
        config_dir.mkdir(mode=0o700)
        (config_dir / "opencode.json").write_text(json.dumps(config))
        repo, checkout, task = root / "repo", root / "checkout", root / "task.md"
        repo.mkdir()
        task.write_text(FIRST)

        def run(exe, *argv, cwd=repo, extra=None, check=True):
            result = subprocess.run([exe, *argv], env={**env, **(extra or {})}, cwd=cwd,
                                    capture_output=True, text=True, timeout=16)
            if check and result.returncode:
                raise RuntimeError(f"{Path(exe).name} {argv[0]} failed: {result.stderr[:480]}")
            return result.stdout

        def native(*argv, check=True):
            return json.loads(run(args.hc, *argv, check=check) or "{}")

        def hos(*argv, extra=None):
            return run(*worker_command, *argv, extra=extra)

        def record():
            path = Path(env["HOME"]) / ".local/state/hos/assignments" / (NAME + ".json")
            return json.loads(path.read_bytes())

        run("git", "init", "-q")
        run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-q", "--allow-empty", "-m", "Disposable headless assignment")
        revision = run("git", "rev-parse", "HEAD").strip()
        run("git", "worktree", "add", "--detach", str(checkout))
        native("server", "start", "--json")
        stack.callback(native, "server", "stop", "--json", check=False)
        parent = native("run", "--json", "--bg", "--name", "disposable-parent", "--no-parent",
                        "--cwd", str(checkout), "--", "/usr/bin/sleep", "75")["address"]
        hos("assign", "explorer", "--worktree", str(checkout), "--task", str(task), "--name", NAME,
            "--share", "--opencode", args.opencode, "--timeout", "25", extra={"HC_TERMINAL_ID": parent})

        def initial_session():
            rec = record()
            if rec["state"] in ("failed", "busy"):
                raise RuntimeError(f"headless assignment {rec['state']}: {rec.get('error', '')}")
            if provider.primary and (len(provider.primary) != 1 or provider.primary[0][0] != "initial"):
                raise RuntimeError("unexpected initial provider request count or shape")
            if not provider.primary or not Path(rec["log"]).exists():
                return None
            session = provider.primary[0][1]
            for line in Path(rec["log"]).read_text().splitlines():
                with contextlib.suppress(ValueError):
                    if session and json.loads(line).get("sessionID") == session:
                        return session
            return None

        session = wait_for(initial_session, "OpenCode did not persist its in-flight session before cancellation", 12)
        worker = native("get", NAME, "--json")
        fail_unless(worker["state"] == "live" and worker["parent"] == parent and worker["cwd"] == str(checkout)
                    and registration_path.is_file(),
                    "headless worker was not a live child of the disposable parent")
        native("kill", parent, "--json")
        after = native("get", NAME, "--json")
        fail_unless(native("get", parent, "--json")["state"] == "finished" and after["state"] == "live"
                    and (worker["address"], worker["pid"]) == (after["address"], after["pid"]),
                    "original headless terminal did not survive native parent loss")
        replacement = None
        stale_attempt = {}
        if gateway_restart:
            status = gateway_status()
            fail_unless(status.get("held") is False and status.get("passthrough_active") == 1,
                        "the private gateway did not have the original shared request in flight")
            if args.gateway_restart_before_cancel:
                registration = json.loads(registration_path.read_bytes())
                fail_unless(registration["name"] == NAME and registration["opencode"]["failed"] is False
                            and re.fullmatch(r"[a-f0-9]{32}", registration["opencode"].get("gateway_epoch") or "")
                            and provider.primary == [("initial", session)],
                            "the first private gateway did not bind the admitted worker")
                with pause_native_opencode(worker, registration, args.opencode) as child:
                    gateway.kill()
                    fail_unless(gateway.wait(timeout=3) == -signal.SIGKILL and not gateway_status()
                                and provider.initial_disconnected.wait(4),
                                "the private gateway crash did not interrupt the owned upstream request")
                    replacement, _ = start_gateway(stack, env, gateway_command)
                    live = native("get", worker["address"], "--json")
                    fail_unless(replacement.pid != gateway.pid and live["state"] == "live"
                                and live["pid"] == worker["pid"] and live["cwd"] == worker["cwd"]
                                and process_stat(child)[0] == "T" and json.loads(registration_path.read_bytes()) == registration,
                                "the original native worker or its live registration changed during gateway replacement")
                    stale_attempt = {"gateway_restarted_before_cancel": True, "old_gateway_pid": gateway.pid,
                                     "replacement_gateway_pid": replacement.pid, "old_native_worker_live_at_replacement": True}
            else:
                stop_gateway()
                fail_unless(not gateway_status(), "the stopped private gateway still answered")
            fail_unless(gateway.poll() is not None and provider.initial_disconnected.wait(4),
                        "gateway process loss did not disconnect the original upstream request")
        # Retire the interrupted worker before the explicit continuation.
        hos("cancel", NAME)
        stopped = record()
        allowed_states = {"cancelled", "failed"} if gateway_restart else {"cancelled"}
        fail_unless(stopped["state"] in allowed_states and stopped["session"] == session
                    and native("get", NAME, "--json")["state"] == "finished"
                    and provider.initial_disconnected.wait(4) and not list(runtime.glob("shared-*.json")),
                    "operator cancel did not retire the original worker and preserve its session")
        recovery = {"cancelled_in_flight": True}
        if gateway_restart:
            old_events = [json.loads(line) for line in Path(stopped["log"]).read_text().splitlines() if line.startswith("{")]
            fail_unless(not any(event["type"] == "step_finish" and event["part"].get("reason") == "stop" for event in old_events),
                        "the interrupted native turn unexpectedly completed")
            metrics = Path(env["HOME"]) / ".local/state/hos/metrics.jsonl"
            metric_offset = metrics.stat().st_size if metrics.exists() else 0
            initial_titles = len(provider.titles)
            if replacement is None:
                replacement, _ = start_gateway(stack, env, gateway_command)
            fail_unless(gateway.pid != replacement.pid, "gateway recovery did not start a new process")
            recovery = {"gateway_process_restarted": True, "initial_model_turn_interrupted": True,
                        "operator_retired_interrupted_worker": True, **stale_attempt}
        hos("steer", NAME, FOLLOWUP)

        def completed():
            rec = record()
            if rec["state"] in ("failed", "busy", "cancelled"):
                raise RuntimeError(f"headless continuation {rec['state']}: {rec.get('error', '')}")
            return rec if rec["state"] == "done" else None

        done = wait_for(completed, "headless continuation did not finish", 12)
        resumed = native("get", NAME, "--json")
        sid, snapshot = native_export(args.opencode, checkout, env)
        users = [row["text"] for row in snapshot["messages"] if row["type"] == "user"]
        events = [json.loads(line) for line in Path(done["log"]).read_text().splitlines() if line.startswith("{")]
        answers = [event for event in events if event["type"] == "text" and event["part"].get("text") == ANSWER]
        fail_unless(done["session"] == sid == session and done["steers"] == 1 and len(users) == 2
                    and done.get("transcript_revision") == stopped.get("transcript_revision") == revision
                    and all(done[key] == stopped[key] for key in ("name", "worktree", "created", "log"))
                    and all(text.endswith(marker) for text, marker in zip(users, (FIRST, FOLLOWUP)))
                    and provider.primary == [("initial", sid), ("continuation", sid)]
                    and provider.titles in ([], [sid]) and len(answers) == 1 and answers[0]["sessionID"] == sid
                    and snapshot["info"]["outcome"] == "succeeded" and resumed["address"] != worker["address"]
                    and resumed["cwd"] == str(checkout), "expected one exact continuation in the original session")
        if args.installed_lib:
            expected_argv = [str(args.installed_lib / "hos"), "_lease-hold", "--name", NAME]
            fail_unless(worker["argv"][1:] == resumed["argv"][1:] == expected_argv
                        and done["harness"] == stopped["harness"] == "opencode",
                        "both native worker terminals must use the verified installed OpenCode entry point")
        fail_unless(not list(runtime.glob("shared-*.json")) and not unexpected_ctl.exists(),
                    "private shared registration or unexpected service command")
        worktree_lock = "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16] + ".lock"
        with (runtime / worktree_lock).open("r+") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if gateway_restart:
            receipts = [json.loads(line) for line in metrics.read_bytes()[metric_offset:].splitlines()]
            session_digest = hashlib.sha256(sid.encode()).hexdigest()
            status = gateway_status()
            fail_unless(len(receipts) == 1 + len(provider.titles) - initial_titles
                        and all((row.get("status"), row.get("backend"), row.get("source"),
                                 row.get("reported_opencode_session_sha256")) == (200, "gpu", "agent", session_digest)
                                for row in receipts)
                        and status.get("held") is False and status.get("passthrough_active") == 0,
                        "replacement gateway did not record one successful receipt for the original session")
            recovery["replacement_gateway_receipts"] = len(receipts)
        if args.gateway_restart_before_cancel:
            old, fresh = provider.primary_attempts
            old_epoch, fresh_epoch = old.get("gateway_epoch"), fresh.get("gateway_epoch")
            fail_unless(old == registration["opencode"] and not fresh["failed"] and old["token"] != fresh["token"]
                        and all(isinstance(epoch, str) and re.fullmatch(r"[a-f0-9]{32}", epoch)
                                for epoch in (old_epoch, fresh_epoch)) and old_epoch != fresh_epoch,
                        "the replacement did not admit exactly one newly bound attempt on a different gateway epoch")
            recovery.update(old_gateway_epoch=old_epoch, replacement_gateway_epoch=fresh_epoch,
                            fresh_attempt_token_changed=True, old_attempt_upstream_replays=0,
                            replacement_primary_requests=1)
        return {"verified": True, "parent_loss": True, **recovery, **installed, "persisted_session_reused": True,
                "same_assignment_and_worktree": True, "transcript_revision_preserved": True,
                "native_user_turns": len(users), "primary_requests": len(provider.primary), "exact_followup_receipts": len(answers),
                "private_worktree_and_shared_registration_released": True,
                "provider": "scripted CPU", "scope": "explicit operator CLI, independent of managed handback"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    gateway_mode = parser.add_mutually_exclusive_group()
    gateway_mode.add_argument("--gateway-restart", action="store_true", help="interrupt an in-flight turn by replacing the private HOS gateway")
    gateway_mode.add_argument("--gateway-restart-before-cancel", action="store_true",
                              help="restart the private gateway before cancellation and fence the exact live attempt")
    parser.add_argument("--installed-lib", type=Path, help="verify the canonical installed runtime in a private gateway replay")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.installed_lib and (not args.installed_lib.is_absolute() or not (args.gateway_restart or args.gateway_restart_before_cancel)):
        parser.error("--installed-lib requires an absolute library and a gateway restart mode")
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute installed executable paths")
    if args.outside_netns is None:
        if not (bwrap := shutil.which("bwrap")):
            parser.error("Bubblewrap is required")
        command = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc"]
        namespace = ("--outside-netns", os.readlink("/proc/self/ns/net"))
        if args.installed_lib:
            entry = installed_command(args.installed_lib)
            command += ["--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--ro-bind", "/usr", "/usr",
                        "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                        "--symlink", "usr/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
                        "--tmpfs", "/tmp", "--tmpfs", "/run", "--ro-bind", str(ROOT), "/hos",
                        "--ro-bind", str(args.installed_lib), str(args.installed_lib),
                        "--symlink", str(args.installed_lib / "hos"), str(entry),
                        "--ro-bind", str(Path(args.hc).resolve(strict=True)), "/hc",
                        "--ro-bind", str(Path(args.opencode).resolve(strict=True)), "/opencode",
                        "--chdir", "/hos", "--", "/usr/bin/python3", "-B",
                        f"/hos/tests/fixtures/{Path(__file__).name}", "--hc", "/hc", "--opencode", "/opencode",
                        "--installed-lib", str(args.installed_lib), *namespace]
        else:
            python = "/usr/bin/python3" if args.gateway_restart_before_cancel else sys.executable
            command += ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                        "--tmpfs", "/tmp", "--tmpfs", "/run/user", "--", python, str(Path(__file__).resolve()),
                        "--hc", args.hc, "--opencode", args.opencode, *namespace]
        if args.gateway_restart:
            command.append("--gateway-restart")
        if args.gateway_restart_before_cancel:
            command.append("--gateway-restart-before-cancel")
        return subprocess.run(command, timeout=60, check=False).returncode
    print(json.dumps(probe(args), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
