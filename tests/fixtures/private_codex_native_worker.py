"""One private native HOS worker that reports to the Codex handback ledger."""

import argparse
from contextlib import ExitStack
import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import signal
import socket
import subprocess as sp
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid

from private_codex_attested_resume import CLOUD, LOCAL, PROJECT, ROOT, SCRIPTS, require

HERE = Path(__file__).resolve().parent
REPOSITORY = ROOT / "checkout"
WORKTREE = ROOT / "local-worker-checkout"
STATE = ROOT / "supervisor"
RELAY = Path("/live-gufo.sock")
ACTION = "fixture-linked-native-spawn"
NAME = "fixture-linked-native-worker"
CHECKOUT_TASK = "Reply with exactly the following code. Use no tools: "


def worker_report(trial, activation, *, live):
    """Run the scoped native action without mounting the authenticated profile."""
    trial.git("worktree", "add", "--detach", str(WORKTREE), trial.checkpoint["revision"])
    bindings = [
        "--ro-bind", str(SCRIPTS), "/hos/scripts",
        "--ro-bind", "/hos/worker-fixtures", "/hos/tests/fixtures",
        "--ro-bind", "/hc", "/hc", "--ro-bind", "/opencode", "/opencode",
        "--bind", str(STATE), str(STATE),
        "--ro-bind", str(REPOSITORY), str(REPOSITORY),
        "--ro-bind", str(WORKTREE), str(WORKTREE),
    ]
    if live:
        require(RELAY.is_socket(), "local worker requires the private experiment relay")
        bindings.extend(("--ro-bind", str(RELAY), str(RELAY)))
    marker = "HOS-" + uuid.uuid4().hex[:8].upper()
    argv = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net",
            "--unshare-ipc", "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind", "/etc/passwd", "/etc/passwd",
            *bindings, "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/tmp",
            "--setenv", "LANG", "C.UTF-8", "--chdir", "/tmp", "--",
            sys.executable, "-B", f"/hos/tests/fixtures/{Path(__file__).name}",
            "--activation", activation["id"], "--marker", marker,
            "--outside-netns", os.readlink("/proc/self/ns/net")]
    if live:
        argv.append("--live")
    result = sp.run(argv, cwd=ROOT, env=trial.env, text=True, capture_output=True, timeout=70)
    require(result.returncode == 0, f"private native worker exited {result.returncode}: {result.stderr[-500:].strip()}")
    evidence = json.loads(result.stdout)
    pending, = trial.controller("inbox", "--unacked")
    require(pending == evidence["report"] and evidence["worker_model_posts"] == 1
            and evidence["native_action"] == ACTION and evidence["marker_sha256"] == digest(marker.encode()),
            "native worker report did not arrive in the exact private ledger")
    return pending, {key: value for key, value in evidence.items() if key != "report"}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def prepare_template(root, env, gateway, marker, live, *, model=None):
    from private_hos_live_worker_handback import WorkerTrial

    worker = WorkerTrial(SimpleNamespace(opencode="/opencode", live=live))
    worker.code = marker
    worker.start = CHECKOUT_TASK + marker
    worker.configure_gateway(gateway, first_reply=marker)
    # The worker process does not mount the outer credential profile, controller
    # database, Herdr socket, fixture sources, or relay socket.
    settings = worker.configuration()
    if model is not None:
        settings["providers"]["fixture"]["models"]["worker"]["modelID"] = model
    config = shlex.quote(json.dumps(settings))
    command = ["/usr/bin/bwrap", "--die-with-parent", "--unshare-pid", "--clearenv",
               "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
               "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
               "--ro-bind", "/etc/passwd", "/etc/passwd", "--ro-bind", "/opencode", "/opencode",
               "--ro-bind", str(REPOSITORY / ".git"), str(REPOSITORY / ".git"),
               "--ro-bind", str(WORKTREE), str(WORKTREE), "--chdir", str(WORKTREE),
               "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8"]
    for key, path in env.items():
        if key == "HOME" or key.startswith("XDG_"):
            command.extend(("--bind", path, path, "--setenv", key, path))
        elif key.startswith("OPENCODE_DISABLE_"):
            command.extend(("--setenv", key, path))
    shell = ('test ! -e /scratch/supervisor && test ! -e /scratch/fixture-home '
             '&& test ! -e /scratch/quota-account && test ! -e /live-gufo.sock '
             '&& exec /opencode --standalone run --format json "$1"')
    wrapper = root / "opencode-worker"
    wrapper.write_text("#!/bin/sh\n"
                       "printf '\\033]7501;state=idle:app=worker-fixture\\033\\\\'\n"
                       "IFS= read -r instruction || exit 3\n"
                       f'case "$instruction" in *{shlex.quote(worker.start)}*) ;; *) exit 4 ;; esac\n'
                       f"exec {shlex.join(command)} --setenv OPENCODE_CONFIG_CONTENT {config} "
                       f"{shlex.join(('--', '/bin/sh', '-ec', shell, 'worker', worker.start))}\n")
    wrapper.chmod(0o700)
    template = Path(env["XDG_CONFIG_HOME"]) / "herdr-core/templates/explorer.md"
    template.parent.mkdir(parents=True)
    template.write_text(f"---\nname: explorer\ndescription: Private linked worker.\ncommand: {wrapper}\n---\n")
    return worker.start


def inner(args, *, handler=None, model=None, publisher=None, provider_evidence=None, completion_timeout=35):
    from native_opencode_readiness import fixture_env
    from private_hos_handback import body, fenced, rpc
    from private_hos_live_worker_handback import WorkerGateway
    from private_hos_running_worker_handback import json_bytes, wait_for
    from private_hos_scoped_q8_worker import native_export, worker_report as commit_report

    require(os.readlink("/proc/self/ns/net") != args.outside_netns
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and all(not Path(name).exists() for name in ("/scratch/fixture-home", "/scratch/quota-account",
                                                         "/dev/dri", "/dev/kfd", "/dev/accel")),
            "native worker capsule must have private loopback and no cloud credentials or accelerators")
    with tempfile.TemporaryDirectory(prefix="hos-worker-") as directory, ExitStack() as cleanup:
        root = Path(directory)
        gateway = cleanup.enter_context(ThreadingHTTPServer(("127.0.0.1", 18090), handler or WorkerGateway))
        gateway.posts = []
        server = threading.Thread(target=gateway.serve_forever, kwargs={"poll_interval": .03}, daemon=True)
        server.start()
        cleanup.callback(server.join, 2)
        cleanup.callback(gateway.shutdown)
        env = fixture_env(root, gateway.server_port)
        env.update(HOS_HC="/hc", HOS_SUPERVISOR_STATE_DIR=str(STATE), HOS_SUPERVISOR_POLICY="auto-failover")
        start = prepare_template(root, env, gateway, args.marker, args.live, model=model)

        def run(exe, *argv):
            result = sp.run([exe, *argv], cwd=REPOSITORY, env=env, text=True, capture_output=True, timeout=12)
            require(result.returncode == 0, f"private {Path(exe).name} {argv[0]} failed")
            return result.stdout.strip()

        def native(*argv):
            return json.loads(run("/hc", *argv))

        def controller(*argv):
            return json.loads(run(sys.executable, "-B", str(SCRIPTS / "hos-supervisor"),
                                  "--project", PROJECT, *argv))

        version = run("/opencode", "--version")
        require(version == "opencode v2.5.1", "native worker requires installed OpenCode 2.5.1")
        activation = controller("activation-status", "--attempt", args.activation)
        require(activation["state"] == "reserved" and activation["local_holder"] == LOCAL
                and activation["cloud_holder"] == CLOUD and activation["generation"] == 2,
                "worker received the wrong private reserved activation")
        native("server", "start", "--json")
        cleanup.callback(native, "server", "stop", "--json")
        parent = native("run", "--json", "--bg", "--no-parent", "--no-notify", "--name", "fixture-local-parent",
                        "--cwd", str(REPOSITORY), "--label", f"hos-activation={args.activation}",
                        "--", "/usr/bin/sleep", "100")["address"]
        actual = native("get", parent, "--json")
        require(actual["state"] == "live" and actual["cwd"] == str(REPOSITORY)
                and actual["labels"] == {"hos-activation": args.activation},
                "exact private local supervisor terminal was not ready")
        receipt = {key: activation[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        controller("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal=parent)))
        core = native("server", "status", "--json")["core"]["id"]
        head = run("git", "-C", str(WORKTREE), "rev-parse", "HEAD")
        common = run("git", "-C", str(WORKTREE), "rev-parse", "--path-format=absolute", "--git-common-dir")
        checkout_id = digest(os.fsencode(WORKTREE))
        spawn = {"role": "explorer", "name": NAME, "task": start, "expected_head": head}
        rendered = digest(json_bytes(dict(spawn, cwd=str(WORKTREE), git_common_dir=common)))
        local = dict(env, HOS_SUPERVISOR_PROJECT=PROJECT, HOS_SUPERVISOR_ID=LOCAL, HOS_SUPERVISOR_GEN="2",
                     HOS_MCP_LOCAL_SUPERVISOR="1", HOS_SUPERVISOR_ACTIVATION_ID=args.activation,
                     HC_TERMINAL_ID=parent, HOS_MCP_DELEGATION_WORKTREE=str(WORKTREE))
        call = ("hos_spawn", dict(spawn, action_id=ACTION))
        require(fenced(rpc(dict(local, HOS_SUPERVISOR_GEN="1"), call)[0]) and gateway.replies == [],
                "stale local authority reached the worker provider")
        controller("action-approve", ACTION, "--holder", LOCAL, "--generation", "2", "--kind", "spawn",
                   "--target", f"worktree:{core}:{checkout_id}", "--payload-sha256", rendered)
        gateway.allowed = 1
        action = body(rpc(local, call)[0])
        reference = action["reference"]
        actual_core, address = reference.split(":")
        require(actual_core == core and action["id"] == ACTION and action["state"] == "applied"
                and body(rpc(local, call)[0]) == action, "native worker grant failed or replayed")

        def completed():
            require(not gateway.errors, "private local worker gateway rejected a request")
            row = native("get", address, "--json")
            require(row["address"] == address and row["name"] == NAME and row["template"] == "explorer"
                    and row["parent"] == parent and row["cwd"] == str(WORKTREE)
                    and row["labels"] == {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": checkout_id},
                    "native worker terminal changed identity")
            return row if row["state"] == "finished" else None

        terminal = wait_for(completed, "private native worker timed out", seconds=completion_timeout)
        require(terminal["reason"] == "exited" and terminal["exit_code"] == 0 and gateway.replies == [True]
                and native("server", "status", "--json")["core"]["id"] == core,
                "native worker did not complete exactly one provider turn")
        sid, journal = native_export("/opencode", WORKTREE, env)
        rows = journal["messages"]
        require(sid == gateway.session and journal["info"]["outcome"] == "succeeded"
                and [row["type"] for row in rows] == ["user", "assistant", "idle"]
                and rows[1]["rawFinish"] == "stop" and all(part["type"] == "text" for part in rows[1]["content"]),
                "native worker transcript differed from the provider receipt")
        visible = "".join(part["text"] for part in rows[1]["content"]).strip()
        require(visible == args.marker, "the native worker did not return the exact report marker")
        report = (publisher or commit_report)(controller, NAME, 2, ACTION, reference, args.marker, visible,
                                               project=PROJECT)
        evidence = provider_evidence(gateway) if provider_evidence else {}
        return {"report": report, "native_action": ACTION, "worker_model_posts": len(gateway.replies),
                "worker_provider": "Gufo Q4/MTP" if args.live else "scripted",
                "marker_sha256": digest(visible.encode()), "native_session_sha256": digest(sid.encode()), **evidence}


def run_with_gufo(command, timeout):
    from private_hos_live_worker_handback import MODEL
    from private_hos_managed_chat_panel import gpu_drained, interrupted, reserved_gufo, terminate

    signals = (signal.SIGTERM, signal.SIGHUP)
    previous = {sig: signal.signal(sig, interrupted) for sig in signals}
    try:
        with reserved_gufo() as (hos, epoch, floor), tempfile.TemporaryDirectory(prefix="hos-linked-worker-relay-") as directory:
            socket_path = Path(directory) / "gufo.sock"
            relay_factory = runpy.run_path(str(SCRIPTS / "hos-managed-chat-sandbox"))["GatewayRelay"]
            require(gpu_drained(hos), "native linked handback requires idle reserved Gufo")
            with ExitStack() as cleanup:
                relay = cleanup.enter_context(relay_factory(str(socket_path), hos["PORTS"]["gpu"], MODEL))
                thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": .03}, daemon=True)
                thread.start()
                cleanup.callback(thread.join, 2)
                cleanup.callback(relay.shutdown)
                boundary = command.index("--")
                argv = [*command[:boundary], "--ro-bind", str(socket_path), str(RELAY), *command[boundary:]]
                child = sp.Popen(argv, stdout=sp.PIPE, text=True)
                cleanup.callback(child.stdout.close)
                cleanup.callback(terminate, child)
                deadline = time.monotonic() + timeout
                memory = hos["mem_available_gib"]()
                while child.poll() is None:
                    require(time.monotonic() < deadline and hos["gufo_service_epoch"]() == ("active", epoch),
                            "linked handback timed out or changed the reserved Gufo invocation")
                    memory = min(memory, hos["mem_available_gib"]())
                    require(memory >= floor, "linked handback crossed the memory safety floor")
                    time.sleep(.15)
                require(child.returncode == 0, "private linked native handback failed")
                result = json.loads(child.stdout.read())
                require(hos["gufo_service_epoch"]() == ("active", epoch) and gpu_drained(hos)
                        and result["local_worker"]["worker_provider"] == "Gufo Q4/MTP"
                        and result["local_worker"]["worker_model_posts"] == 1,
                        "the exact reserved Gufo invocation did not drain its one linked turn")
                result["local_worker"].update(gufo_drained=True, available_memory_minimum_gib=memory)
        print(json.dumps(result, indent=2))
        return 0
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--activation", required=True)
    parser.add_argument("--marker", required=True)
    parser.add_argument("--outside-netns", required=True)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    require(re.fullmatch(r"[a-f0-9]{32}", args.activation) and re.fullmatch(r"HOS-[A-F0-9]{8}", args.marker),
            "invalid private worker invocation")
    try:
        print(json.dumps(inner(args)))
    except (OSError, RuntimeError, ValueError, sp.SubprocessError) as exc:
        # Only wrapper errors and diagnostic categories leave the private worker.
        print(f"private native worker: {exc if isinstance(exc, RuntimeError) else type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
