"""Opt-in real Herdr, managed chat transport and OpenCode with a private scripted provider."""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import threading
import time

from native_opencode_readiness import fixture_env
from private_managed_acp import NEXT, NEXT_REPLY, Provider, START, config, require


REPO = Path(__file__).resolve().parents[2]
ROOT = Path("/scratch")
PROJECT, HOLDER = "private-managed-chat", "codex:private-chat"
MODEL, AGENT = "hos-gpu/worker", "hos-light-editor"


def wait_for(predicate, message, timeout=12):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = predicate()
        if result:
            return result
        time.sleep(.08)
    raise RuntimeError(message)


def terminal_entry():
    # The hc command owns the terminal. The service must prove that parent pin.
    service, worktree = map(Path, sys.argv[2:4])
    revision = sys.argv[4]
    pid = os.getpid()
    start = Path("/proc/self/stat").read_bytes().rpartition(b") ")[2].split()[19].decode()
    addr = os.environ["HC_TERMINAL_ID"]
    status = json.loads(sp.check_output(("/hc", "server", "status", "--json"), timeout=5))
    worker = status["core"]["id"] + ":" + addr
    command = [sys.executable, "-B", service, "serve", "--worker", worker, "--project", PROJECT,
               "--holder", HOLDER, "--generation", "1", "--terminal-pid", str(pid), "--terminal-start", start,
               "--worktree", worktree, "--expect-head", revision, "--hc", "/hc", "--runtime-dir", ROOT / "chat",
               "--model", MODEL, "--agent", AGENT, "--timeout", "25"]
    with (ROOT / "terminal-service.log").open("w") as log:
        process = sp.Popen(command, stdout=log, stderr=sp.STDOUT)
        try:
            while not (ROOT / "finish").exists() and process.poll() is None:
                time.sleep(.05)
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=25)
        return process.returncode


def probe():
    with ExitStack() as stack:
        provider = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Provider))
        provider.primary, provider.titles = [], []
        provider.first_admitted, provider.first_disconnected = threading.Event(), threading.Event()
        provider.next_admitted, provider.release_next = threading.Event(), threading.Event()
        thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(provider.shutdown)
        stack.callback(provider.release_next.set)
        root = ROOT / "runtime"
        root.mkdir()
        env = fixture_env(root, provider.server_port)
        env.update(OPENCODE_CONFIG_CONTENT=json.dumps(config(provider.server_port)),
                   HOS_MANAGED_CHAT_OPENCODE="/opencode",
                   HOS_SUPERVISOR_STATE_DIR=str(root / "supervisor"), HOS_SUPERVISOR_AUTO_FAILOVER="1")
        checkout = root / "checkout"
        checkout.mkdir()

        def run(*argv, expected=0, input_=None):
            result = sp.run(argv, cwd=checkout, env=env, text=True, capture_output=True, timeout=28, input=input_)
            require(result.returncode == expected, f"private {Path(argv[0]).name} exit {result.returncode}: {result.stderr[:220]}")
            return result.stdout.strip()

        def native(*argv):
            return json.loads(run("/hc", *argv) or "{}")

        def controller(*argv):
            return json.loads(run(sys.executable, "-B", REPO / "scripts/hos-supervisor", "--project", PROJECT, *argv) or "{}")

        scripts = ROOT / "scripts"
        scripts.mkdir()
        for name in ("hos-managed-chat", "hos-managed-acp", "hos-managed-acp-parent.py", "hos-supervisor"):
            shutil.copyfile(REPO / "scripts" / name, scripts / name)
        # Outer Bubblewrap isolates the entire fixture. This adapter exists only
        # inside that fixture and checks the service's environment filtering.
        wrapper = scripts / "hos-managed-chat-sandbox"
        wrapper.write_text("""#!/bin/sh
set -eu
[ -z "${HC_SOCKET-}" ] && [ -z "${HOS_SUPERVISOR_STATE_DIR-}" ]
export XDG_CACHE_HOME="$HOS_MANAGED_CHAT_STATE/cache"
export XDG_CONFIG_HOME="$HOS_MANAGED_CHAT_STATE/config"
export XDG_DATA_HOME="$HOS_MANAGED_CHAT_STATE/data"
export XDG_STATE_HOME="$HOS_MANAGED_CHAT_STATE/state"
export OPENCODE_DISABLE_AUTOUPDATE=1 OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_FREE_MODELS=1
exec /opencode "$@"
""")
        wrapper.chmod(0o700)
        service = scripts / "hos-managed-chat"
        run("git", "init", "-q")
        run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "chat")
        revision = run("git", "rev-parse", "HEAD")
        controller("init", "--holder", HOLDER)
        native("server", "start", "--json")
        stack.callback(native, "server", "stop", "--json")
        terminal = native("run", "--json", "--bg", "--name", "private-chat-service", "--no-parent", "--cwd", str(checkout),
                          "--label", f"hos-project={PROJECT}", "--label", "hos-managed-acp=1", "--", sys.executable, "-B", __file__,
                          "--terminal-entry", service, checkout, revision)["address"]
        stack.callback((ROOT / "finish").touch)
        worker = native("server", "status", "--json")["core"]["id"] + ":" + terminal
        endpoint = ROOT / "chat" / worker / "chat.sock"
        invocation = None

        def request(op, *, accepted=True, stdin=False, **fields):
            body = json.dumps(dict(op=op, **({"invocation": invocation} if invocation else {}), **fields))
            command = [sys.executable, "-B", service, "request", "--worker", worker, "--runtime-dir", ROOT / "chat"]
            raw = run(*command, expected=int(not accepted), input_=body + "\n") if stdin else run(
                *command, "--json", body, expected=int(not accepted))
            response = json.loads(raw)
            require(response["ok"] is accepted, "unexpected transport acceptance")
            if not accepted:
                return response
            result = response["result"]
            require(result["worker"] == worker and (invocation is None or result["invocation"] == invocation),
                    "transport moved to a different launch")
            return result

        try:
            wait_for(endpoint.exists, "service socket unavailable")
        except RuntimeError as error:
            raise RuntimeError(f"{error}: {ROOT.joinpath('terminal-service.log').read_text()[-500:]}") from error
        require(endpoint.stat().st_mode & 0o777 == 0o600 and endpoint.parent.stat().st_mode & 0o777 == 0o700,
                "service endpoint or directory is not owner-only")
        launch = request("status", stdin=True)
        invocation = launch["invocation"]
        require(launch["state"] == "idle" and launch["execution"] is None, "launch was not idle")
        previous, invocation = invocation, "0" * 32
        request("status", accepted=False)
        invocation = previous

        def approve(action, *, changed=False):
            exact = request("approval", handle=action["handle"])
            payload_hash = "0" * 64 if changed else exact["payload_sha256"]
            result = controller("action-approve", exact["id"], "--holder", exact["holder"], "--generation",
                                str(exact["generation"]), "--kind", exact["kind"], "--target", exact["target"],
                                "--payload-sha256", payload_hash)
            require(result["state"] == "approved", "expected a real separately approved ledger action")

        bad = request("prepare", kind="send", text="must not reach the provider")
        approve(bad, changed=True)
        request("execute", handle=bad["handle"], accepted=False)
        first = request("prepare", kind="send", text=START)
        request("execute", handle=first["handle"], accepted=False)
        request("execute", handle=first["handle"], approved=True, accepted=False)
        require(not provider.primary, "an unapproved or altered action reached the provider")
        approve(first)
        require(request("action", handle=first["handle"])["state"] == "approved", "approval projection mismatch")
        require(request("execute", handle=first["handle"])["state"] == "applied" and provider.first_admitted.wait(8),
                "approved Send did not reach provider")
        require(request("execute", handle=first["handle"])["state"] == "applied", "Send replay changed its receipt")
        request("prepare", kind="stop", execution="0" * 32, accepted=False)
        stop = request("prepare", kind="stop", execution=first["execution"])
        approve(stop)
        require(request("execute", handle=stop["handle"])["state"] == "applied" and provider.first_disconnected.wait(4),
                "approved Stop did not retire the exact native execution")
        wait_for(lambda: request("status")["state"] == "finished", "A did not finish")
        second = request("prepare", kind="send", text=NEXT)
        approve(second)
        require(request("execute", handle=second["handle"])["state"] == "applied" and provider.next_admitted.wait(8),
                "approved second Send did not reach provider")
        require(request("prepare", kind="stop", execution=first["execution"])["handle"] == stop["handle"]
                and request("execute", handle=stop["handle"])["state"] == "applied"
                and request("status")["execution"] == second["execution"], "archived Stop retargeted the second execution")
        provider.release_next.set()
        wait_for(lambda: request("status")["output"] == NEXT_REPLY, "exact B reply did not appear")
        wait_for(lambda: request("status")["stop_reason"] == "end_turn", "second turn did not finish normally")
        controller("transfer", "--to", "codex:new-owner")
        request("status", accepted=False)
        require([name for name, _ in provider.primary] == ["first", "next"]
                and provider.primary[0][1] == provider.primary[1][1], "the private native session or request count changed")
        (ROOT / "finish").touch()
        wait_for(lambda: not endpoint.parent.exists(), "service did not remove its per-launch runtime")
        return {"native_terminal": True, "separate_approval": True, "altered_approval_refused": True,
                "archived_stop_left_b_running": True, "owner_change_fenced": True, "stale_invocation_refused": True,
                "worker_environment_filtered": True, "private_requests": len(provider.primary), "runtime_cleaned": True}


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--terminal-entry":
        return terminal_entry()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", required=True, type=Path)
    parser.add_argument("--hc", required=True, type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        require(args.outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "fixture requires private loopback and no accelerator nodes")
        print(json.dumps(probe(), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap or not args.opencode.is_absolute() or not args.hc.is_absolute():
        parser.error("Bubblewrap and absolute native binary paths are required")
    with tempfile.TemporaryDirectory(prefix="hos-native-managed-chat-") as temp:
        passwd = Path(temp, "passwd")
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/fixture-home:/bin/sh\n")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(ROOT),
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd", "--ro-bind", str(REPO), "/hos",
                "--ro-bind", str(args.opencode.resolve(strict=True)), "/opencode", "--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
                "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(ROOT),
                "--", "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{Path(__file__).name}", "--opencode", "/opencode",
                "--hc", "/hc", "--outside-netns", os.readlink("/proc/self/ns/net")]
        return sp.run(argv, timeout=85).returncode


if __name__ == "__main__":
    sys.exit(main())
