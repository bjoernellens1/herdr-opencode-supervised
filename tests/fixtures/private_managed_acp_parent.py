#!/usr/bin/env python3
"""Exercise the real Herdr, HOS ledger and private native ACP parent boundary."""

import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import threading

from native_opencode_readiness import fixture_env
from private_managed_acp import Control, NEXT, Provider, START, config, require


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
SCRATCH = Path("/scratch")
PROJECT, OWNER = "private-managed-acp", "codex:private-parent"


def probe(binary, hc):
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
        root = SCRATCH / "runtime"
        root.mkdir(mode=0o700)
        env = fixture_env(root, provider.server_port)
        env.update(OPENCODE_CONFIG_CONTENT=json.dumps(config(provider.server_port)),
                   HOS_SUPERVISOR_STATE_DIR=str(root / "supervisor"), HOS_SUPERVISOR_AUTO_FAILOVER="1")
        checkout = root / "checkout"
        checkout.mkdir()

        def run(*args, expected=0):
            result = sp.run(args, cwd=checkout, env=env, text=True, capture_output=True, timeout=8)
            if result.returncode != expected:
                raise RuntimeError(f"private command exit {result.returncode} wanted {expected}: {result.stderr[:220]}")
            return result.stdout.strip()

        def native(*args):
            return json.loads(run(str(hc), *args) or "{}")

        def controller(*args, expected=0):
            raw = run(sys.executable, "-B", str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, *args, expected=expected)
            return json.loads(raw) if raw else None

        run("git", "init", "-q")
        run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "ACP fixture")
        revision = run("git", "rev-parse", "HEAD")
        native("server", "start", "--json")
        stack.callback(native, "server", "stop", "--json")
        address = native("run", "--json", "--bg", "--name", "private-managed-acp", "--no-parent", "--cwd", str(checkout),
                         "--label", f"hos-project={PROJECT}", "--label", "hos-managed-acp=1", "--", "/usr/bin/sleep", "80")["address"]
        terminal = native("get", address, "--json")
        core = native("server", "status", "--json")["core"]["id"]
        worker = f"{core}:{address}"
        log = root / "broker.log"
        stderr = stack.enter_context(log.open("w"))
        process = sp.Popen((sys.executable, "-B", str(SCRIPTS / "hos-managed-acp"), "--opencode", str(binary),
                            "--worktree", str(checkout), "--expect-head", revision, "--worker", worker,
                            "--model", "hos-gpu/worker", "--agent", "hos-light-editor", "--timeout", "18"),
                           cwd=checkout, env=env, stdin=sp.PIPE, stdout=sp.PIPE, stderr=stderr, text=True)

        def shutdown():
            process.stdin.close()
            try:
                process.wait(timeout=10)
            except sp.TimeoutExpired:
                process.kill()
                process.wait(timeout=4)

        stack.callback(shutdown)
        control = Control(process, log)
        ManagedActions = runpy.run_path(str(SCRIPTS / "hos-managed-acp-parent.py"))["ManagedActions"]
        pipe_calls = []
        drop_stop_reply = False

        def pipe_call(method, params):
            pipe_calls.append((method, params and params.get("execution")))
            result = control.call(method, params)
            if method == "stop" and drop_stop_reply:
                raise ConnectionError("scripted loss after the actual broker accepted Stop")
            return result

        def parent(generation):
            return ManagedActions(project=PROJECT, holder=OWNER, generation=generation, worker=worker, worktree=checkout,
                                  revision=revision, model="hos-gpu/worker", agent="hos-light-editor", native=native,
                                  controller=controller, broker_call=pipe_call, broker_finished=control.finished)

        def approve(operator, action, kind, execution, text=None):
            identity = operator.approval(kind, execution, text)
            return controller("action-approve", action, "--holder", OWNER, "--generation", str(operator.generation),
                              "--kind", identity["kind"], "--target", identity["target"],
                              "--payload-sha256", identity["payload_sha256"])

        def refuse(call):
            before = len(pipe_calls)
            try:
                call()
            except RuntimeError:
                require(len(pipe_calls) == before, "fenced owner or changed digest touched the private pipe")
            else:
                raise RuntimeError("stale owner or changed approval digest was accepted")

        a, b = "1" * 32, "2" * 32
        controller("init", "--holder", OWNER)
        stale = parent(1)
        approve(stale, "stale-send", "send", a, START)
        controller("transfer", "--to", "codex:other")
        refuse(lambda: stale.execute("stale-send", "send", a, START))
        controller("transfer", "--to", OWNER)
        managed = parent(3)
        approve(managed, "send-a", "send", a, START)
        refuse(lambda: managed.execute("send-a", "send", a, "unapproved changed message"))
        refuse(lambda: managed.execute("unapproved-send", "send", a, START))
        sent = managed.execute("send-a", "send", a, START)
        require(sent["state"] == "applied" and provider.first_admitted.wait(10), "approved Send did not reach the private provider")
        before = len(pipe_calls)
        require(managed.execute("send-a", "send", a, START) == sent and len(pipe_calls) == before,
                "duplicate Send reached the private pipe")
        approve(managed, "stop-a", "interrupt", a)
        stopped = managed.execute("stop-a", "interrupt", a)
        require(stopped["state"] == "applied" and provider.first_disconnected.wait(4),
                "approved Stop did not prove exact native cancellation and provider disconnect")
        approve(managed, "send-b", "send", b, NEXT)
        require(managed.execute("send-b", "send", b, NEXT)["state"] == "applied" and provider.next_admitted.wait(10),
                "same native ACP session did not start its second exact turn")
        before = len(pipe_calls)
        require(managed.execute("stop-a", "interrupt", a) == stopped and len(pipe_calls) == before
                and control.call("status", managed.scope(b))["state"] == "running",
                "replayed Stop reached the new native execution")
        approve(managed, "fresh-old-stop", "interrupt", a)
        require(managed.execute("fresh-old-stop", "interrupt", a)["state"] == "absent"
                and control.call("status", managed.scope(b))["state"] == "running",
                "fresh approval for a retired execution reached the new turn")
        approve(managed, "stop-b", "interrupt", b)
        drop_stop_reply = True
        unresolved = managed.execute("stop-b", "interrupt", b)
        require(unresolved["state"] == "uncertain", "lost Stop receipt did not seal the action ledger")
        before = len(pipe_calls)
        require(managed.execute("stop-b", "interrupt", b) == unresolved and len(pipe_calls) == before,
                "uncertain Stop retry reached the private pipe")
        controller("transfer", "--to", "codex:other", expected=4)
        finished = control.finished(b)
        after = native("get", address, "--json")
        require(finished["native_reply"] is True and finished["stopReason"] == "cancelled" and finished["retired"] is True
                and provider.primary == [("first", managed.session), ("next", managed.session)]
                and (after["address"], after["pid"], after["state"]) == (address, terminal["pid"], "live")
                and native("server", "status", "--json")["core"]["id"] == core
                and (controller("owner")["holder"], controller("owner")["generation"]) == (OWNER, 3),
                "uncertain receipt unexpectedly changed the real worker, provider or owner")
        require([method for method, _ in pipe_calls if method in ("prompt", "stop")] == ["prompt", "stop", "prompt", "stop"],
                "more than one external execution for an approved action")
        return {"real_herdr_core_terminal_pinned_and_live": True, "same_native_opencode_session": True,
                "stale_owner_and_altered_message_fenced": True, "duplicate_send_and_stop_never_reached_pipe": True,
                "fresh_stop_for_retired_execution_had_no_effect": True,
                "original_stop_applied_after_native_drain": True, "lost_stop_receipt_uncertain": True,
                "uncertain_stop_retry_and_transfer_fenced": True, "loopback_primary_requests": len(provider.primary)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", required=True, type=Path)
    parser.add_argument("--hc", required=True, type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        require(args.outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "fixture requires private loopback and no accelerator nodes")
        print(json.dumps(probe(args.opencode, args.hc), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap or not args.opencode.is_absolute() or not args.hc.is_absolute():
        parser.error("Bubblewrap and absolute native binary paths are required")
    with tempfile.TemporaryDirectory(prefix="hos-native-managed-parent-") as temp:
        passwd = Path(temp, "passwd")
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/fixture-home:/bin/sh\n")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(SCRATCH),
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd", "--ro-bind", str(SCRIPTS.parent), "/hos",
                "--ro-bind", str(args.opencode.resolve(strict=True)), "/opencode", "--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
                "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(SCRATCH),
                "--", "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{Path(__file__).name}", "--opencode", "/opencode",
                "--hc", "/hc", "--outside-netns", os.readlink("/proc/self/ns/net")]
        return sp.run(argv, timeout=75).returncode


if __name__ == "__main__":
    sys.exit(main())
