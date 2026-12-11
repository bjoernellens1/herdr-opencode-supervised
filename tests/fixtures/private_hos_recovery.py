#!/usr/bin/env python3
"""Verify recovery from a scoped MCP process death after a real private Herdr cancellation."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys

from private_hos_activation import LOCAL, PROJECT, SCRIPTS, probe


def fail_unless(condition, message):
    if not condition:
        raise RuntimeError(message)


def install_dispatch_checkpoint(root, hc, prefix, *, exact=False):
    operation = prefix[0]
    checkpoint = root / f"native-{operation}.jsonl"
    wrapper = root / f"hc-crash-after-{operation}"
    wrapper.write_text(f"""#!{sys.executable}
import json, os, signal, subprocess, sys

argv = sys.argv[1:]
prefix = {list(prefix)!r}
if (argv if {exact!r} else argv[:len(prefix)]) != prefix:
    os.execv({hc!r}, [{hc!r}, *argv])
caller = os.getppid()
result = subprocess.run([{hc!r}, *argv], capture_output=True, text=True, timeout=8)
with open({str(checkpoint)!r}, 'a') as log:
    log.write(json.dumps({{'argv': argv, 'returncode': result.returncode, 'receipt': result.stdout}}) + '\\n')
    log.flush()
    os.fsync(log.fileno())
if result.returncode == 0:
    os.kill(caller, signal.SIGKILL)
sys.stdout.write(result.stdout)
sys.stderr.write(result.stderr)
sys.exit(result.returncode)
""")
    wrapper.chmod(0o700)
    return wrapper, checkpoint


def recover(root, worker, env, native, controller, attempt):
    spawn, action = "private-disposable-spawn", "private-crash-cancel"
    core = native("server", "status", "--json")["core"]["id"]
    worktree = hashlib.sha256(os.fsencode(worker)).hexdigest()
    labels = {"hos-project": PROJECT, "hos-action": spawn, "hos-worktree": worktree}
    launched = native("run", "--json", "--bg", "--name", "disposable-worker", "--no-notify", "--no-parent",
                      "--cwd", str(worker), *(arg for item in labels.items() for arg in ("--label", "=".join(item))),
                      "--", "/usr/bin/sleep", "90")
    address = launched["address"]
    reference = f"{core}:{address}"
    original = native("get", address, "--json")
    fail_unless(original["state"] == "live" and original["labels"] == labels and original["cwd"] == str(worker),
                "private worker was not a live terminal with the expected identity")
    pin = ("--holder", LOCAL, "--generation", str(attempt["generation"]))
    # Seed only the spawn ledger with the already observed native worker. The
    # cancellation, crash, ownership interlock and resolution use real CLIs.
    approval = (spawn, *pin, "--kind", "spawn", "--target", f"worktree:{core}:{worktree}",
                "--payload-sha256", "b" * 64)
    controller("action-approve", *approval)
    fail_unless(controller("action-reserve", *approval)["granted"], "fixture spawn approval did not reserve")
    controller("action-resolve", spawn, *pin, "--outcome", "applied", "--reference", reference)
    payload = {"spawn_action_id": spawn, "reference": reference}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    controller("action-approve", action, *pin, "--kind", "cancel", "--target", f"terminal:{reference}",
               "--payload-sha256", digest)
    wrapper, checkpoint = install_dispatch_checkpoint(root, env["HOS_HC"], ("kill", address, "--json"), exact=True)
    mcp_env = {**env, "HOS_HC": str(wrapper), "HOS_MCP_LOCAL_SUPERVISOR": "1", "HC_TERMINAL_ID": attempt["terminal"],
               "HOS_SUPERVISOR_ID": LOCAL, "HOS_SUPERVISOR_PROJECT": PROJECT,
               "HOS_SUPERVISOR_GEN": str(attempt["generation"]), "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"]}
    request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "hos_cancel", "arguments": {"action_id": action, "spawn_action_id": spawn}}})

    def invoke(expect=0):
        process = subprocess.run([sys.executable, str(SCRIPTS / "hos-mcp")], input=request + "\n", text=True,
                                 capture_output=True, timeout=15, env=mcp_env)
        fail_unless(process.returncode == expect, f"unexpected adapter exit {process.returncode}: {process.stderr[:500]}")
        return json.loads(process.stdout)["result"] if process.stdout else None

    fail_unless(invoke(expect=-signal.SIGKILL) is None, "crashed adapter returned an MCP response")
    native_exit = native("get", address, "--json")
    fail_unless(native_exit["state"] == "finished" and native_exit["reason"] == "killed"
                and native_exit["labels"] == labels and native_exit["cwd"] == str(worker)
                and native("server", "status", "--json")["core"]["id"] == core,
                "private native effect could not be tied to the exact approved worker")
    before = controller("action-status", action)
    fail_unless(before["state"] == "reserved" and before["reference"] is None,
                "interruption did not leave the reservation awaiting reconciliation")
    controller("transfer", "--to", "codex:recovered", expect=4)
    retry = invoke()
    fail_unless(not retry["isError"] and json.loads(retry["content"][0]["text"]) == before,
                "restart did not return the existing pending action")
    # subprocess.run has reaped the killed adapter. The returned native exit
    # and core identity are the operator's proof before resolving the action.
    controller("action-resolve", action, *pin, "--outcome", "applied", "--reference", reference)
    after = controller("action-status", action)
    retry = invoke()
    fail_unless(not retry["isError"] and json.loads(retry["content"][0]["text"]) == after
                and (after["state"], after["reference"]) == ("applied", reference),
                "reconciled durable receipt did not survive a fresh adapter")
    new_owner = controller("transfer", "--to", "codex:recovered")
    fail_unless(new_owner["generation"] == attempt["generation"] + 1, "ownership transfer did not advance generation")
    stale = invoke()
    fail_unless(stale["isError"] and "FENCED:" in stale["content"][0]["text"], "the retired supervisor was not fenced")
    dispatches = [json.loads(row) for row in checkpoint.read_text().splitlines()]
    fail_unless(len(dispatches) == 1 and dispatches[0]["returncode"] == 0,
                "fixture expected exactly one successful native kill request")
    supervisor = native("get", attempt["terminal"], "--json")
    fail_unless(supervisor["state"] == "live", "cancellation or reconciliation terminated the supervisor")
    return {"dispatches": len(dispatches), "native_worker_exit": native_exit["reason"], "crashed_before_mcp_reply": True,
            "state_after_restart": before["state"], "ownership_blocked_while_pending": True,
            "durable_state": after["state"], "durable_reference": after["reference"],
            "new_generation": new_owner["generation"], "stale_generation_fenced": True, "supervisor_survived": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.scoped = True
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute installed executable paths")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return subprocess.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                               "--tmpfs", "/run/user", "--", sys.executable, str(Path(__file__).resolve()),
                               "--hc", args.hc, "--opencode", args.opencode,
                               "--outside-netns", os.readlink("/proc/self/ns/net")], timeout=60).returncode
    result = probe(args, after_activation=recover)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] and "recovery" in result else 1


if __name__ == "__main__":
    sys.exit(main())
