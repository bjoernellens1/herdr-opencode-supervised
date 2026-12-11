#!/usr/bin/env python3
"""Exercise a scoped spawn and lost adapter receipt on a private Herdr socket."""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

from private_hos_recovery import SCRIPTS, fail_unless, install_dispatch_checkpoint


PROJECT = "spawn-recovery-fixture"
HOLDER = "codex:spawn-fixture"
ACTION = "private-spawn-crash"
NAME = "private-worker"
ROLE = "explorer"
TASK = "Record the exact disposable command after the native spawn."


def recover_spawn(root, worker, env, run, native, controller):
    core = native("server", "status", "--json")["core"]["id"]
    expected_head = run("git", "-C", str(worker), "rev-parse", "--verify", "HEAD").stdout.strip()
    common_dir = run("git", "-C", str(worker), "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
    worktree_identity = hashlib.sha256(os.fsencode(worker)).hexdigest()
    payload = {"cwd": str(worker), "git_common_dir": common_dir, "expected_head": expected_head,
               "name": NAME, "role": ROLE, "task": TASK}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    pin = ("--holder", HOLDER, "--generation", "1")
    target = f"worktree:{core}:{worktree_identity}"
    controller("action-approve", ACTION, *pin, "--kind", "spawn", "--target", target, "--payload-sha256", digest)

    wrapper, checkpoint = install_dispatch_checkpoint(root, env["HOS_HC"], ("run", "--json", "--bg", "--name", NAME))
    mcp_env = {**env, "HOS_HC": str(wrapper)}
    request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "hos_spawn", "arguments": {
                              "action_id": ACTION, **{key: payload[key] for key in ("role", "name", "task", "expected_head")},
                          }}})

    def invoke(expect=0):
        result = run(sys.executable, "-B", str(SCRIPTS / "hos-mcp"), data=request + "\n", env=mcp_env, expect=expect)
        return json.loads(result.stdout)["result"] if result.stdout else None

    fail_unless(invoke(expect=-signal.SIGKILL) is None, "terminated adapter returned an MCP reply")
    dispatch, = [json.loads(line) for line in checkpoint.read_text().splitlines()]
    fail_unless(dispatch["returncode"] == 0, "native spawn did not succeed")
    address = json.loads(dispatch["receipt"])["address"]
    reference = f"{core}:{address}"
    labels = {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": worktree_identity}
    approved_argv = [ROLE, f"{TASK}\n\nRequired checkout HEAD: {expected_head}. Verify before doing work."]
    observed = native("get", address, "--json")
    fail_unless(observed["state"] == "live" and observed["address"] == address and observed["name"] == NAME
                and observed["labels"] == labels and observed["cwd"] == str(worker)
                and observed["argv"] == approved_argv and native("server", "status", "--json")["core"]["id"] == core,
                "native terminal does not match the approved spawn")
    marker = root / "worker-started.json"
    deadline = time.monotonic() + 3
    while not marker.is_file() and time.monotonic() < deadline:
        time.sleep(0.02)
    fail_unless(marker.is_file() and json.loads(marker.read_text()) == {
        "cwd": str(worker), "args": approved_argv[1:], "pid": observed["pid"],
    }, "approved command did not execute exactly as captured")

    pending = controller("action-status", ACTION)
    fail_unless(pending["state"] == "reserved" and pending["reference"] is None
                and pending["target"] == target and pending["payload_sha256"] == digest,
                "interrupted spawn did not preserve the exact reservation")
    retry = invoke()
    fail_unless(not retry["isError"] and json.loads(retry["content"][0]["text"]) == pending,
                "fresh adapter did not return the existing reservation")
    controller("transfer", "--to", "codex:fixture-successor", expect=4)
    stored = controller("action-resolve", ACTION, *pin, "--outcome", "applied", "--reference", reference)
    retry = invoke()
    fail_unless(not retry["isError"] and json.loads(retry["content"][0]["text"]) == stored
                and stored["state"] == "applied" and stored["reference"] == reference,
                "fresh adapter did not recover the reconciled native receipt")

    owner = controller("transfer", "--to", "codex:fixture-successor")
    stale = invoke()
    fail_unless(owner["generation"] == 2 and stale["isError"] and "FENCED:" in stale["content"][0]["text"],
                "the old generation could still dispatch")
    matches = [row for row in native("ls", "--all", "--json")["terminals"] if row.get("name") == NAME]
    recovered = native("get", address, "--json")
    fail_unless(len(checkpoint.read_text().splitlines()) == 1 and len(matches) == 1
                and matches[0]["address"] == address and recovered["state"] == "live" and recovered["labels"] == labels,
                "the approved action launched more than once or lost its native worker")
    return {"dispatches": 1, "command_executed": True, "crashed_before_reply": True,
            "restart_state": pending["state"], "transfer_blocked_while_pending": True,
            "reconciled_state": stored["state"], "receipt": reference,
            "stale_generation_fenced": True, "worker_survived": True}


def probe(hc, outside_netns):
    if (outside_netns == os.readlink("/proc/self/ns/net") or {name for _, name in socket.if_nameindex()} != {"lo"}
            or any(Path("/dev", name).exists() for name in ("kfd", "dri", "accel"))):
        raise ValueError("the spawn fixture needs private loopback and no accelerator nodes")
    with tempfile.TemporaryDirectory(prefix="hos-spawn-recovery-") as directory, contextlib.ExitStack() as stack:
        root = Path(directory)
        repository, worker, bin_dir = root / "repository", root / "worker checkout", root / "bin"
        repository.mkdir()
        bin_dir.mkdir()
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "TERM": "xterm-256color",
               "HC_SOCKET": str(root / "core.sock"), "HC_SESSION": "hos-spawn-recovery", "HOS_HC": hc,
               "HOS_SUPERVISOR_STATE_DIR": str(root / "supervisor"), "HOS_SUPERVISOR_PROJECT": PROJECT,
               "HOS_SUPERVISOR_ID": HOLDER, "HOS_SUPERVISOR_GEN": "1",
               "HOS_MCP_PROJECT_ROOT": str(repository), "HOS_MCP_DELEGATION_WORKTREE": str(worker)}
        for key in ("CONFIG_HOME", "CACHE_HOME", "DATA_HOME", "STATE_HOME", "RUNTIME_DIR"):
            directory = root / key.lower()
            directory.mkdir(mode=0o700)
            env[f"XDG_{key}"] = str(directory)
        command = bin_dir / ROLE
        command.write_text(f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path

marker = Path({str(root / 'worker-started.json')!r})
pending = marker.with_suffix(".tmp")
with pending.open("x") as stream:
    json.dump({{"cwd": os.getcwd(), "args": sys.argv[1:], "pid": os.getpid()}}, stream)
pending.rename(marker)
time.sleep(30)
""")
        command.chmod(0o700)

        def run(exe, *argv, data=None, env=env, expect=0):
            result = subprocess.run([exe, *argv], env=env, cwd=repository, input=data, text=True,
                                    capture_output=True, timeout=12)
            fail_unless(result.returncode == expect, f"private {Path(exe).name} {argv[0]} returned "
                        f"{result.returncode}: {result.stderr[:300]}")
            return result

        def native(*argv):
            return json.loads(run(hc, *argv).stdout)

        def controller(command, *argv, expect=0):
            result = run(sys.executable, "-B", str(SCRIPTS / "hos-supervisor"), "--project", PROJECT,
                         command, *argv, expect=expect)
            return json.loads(result.stdout) if result.stdout else None

        run("git", "init", "-q")
        run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "fixture")
        run("git", "worktree", "add", "--detach", str(worker))
        controller("init", "--holder", HOLDER)
        native("server", "start", "--json")
        fail_unless(Path(env["HC_SOCKET"]).is_socket(), "Herdr did not bind the private socket")
        stack.callback(native, "server", "stop", "--json")
        return {"hc": run(hc, "-V").stdout.strip(), **recover_spawn(root, worker, env, run, native, controller)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True, type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.hc.is_absolute():
        parser.error("use an absolute path to the installed Herdr-core executable")
    if args.outside_netns is not None:
        print(json.dumps(probe(str(args.hc), args.outside_netns), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap:
        parser.error("Bubblewrap is required")
    with tempfile.TemporaryDirectory(prefix="hos-spawn-namespace-") as temporary:
        passwd = Path(temporary) / "passwd"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/tmp:/bin/sh\n")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
                "--ro-bind", str(SCRIPTS.parent), "/hos", "--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
                "--setenv", "LANG", "C.UTF-8", "--chdir", "/hos",
                "--", "/usr/bin/python3", "-B", str(Path("/hos/tests/fixtures") / Path(__file__).name),
                "--hc", "/hc", "--outside-netns", os.readlink("/proc/self/ns/net")]
        return subprocess.run(argv, timeout=40).returncode


if __name__ == "__main__":
    sys.exit(main())
