#!/usr/bin/env python3
"""Verify recovery from a scoped MCP process death around private Herdr cancellation."""

import argparse
from functools import partial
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


def install_dispatch_checkpoint(root, hc, prefix, *, exact=False, before_delivery=False):
    operation = prefix[0]
    checkpoint = root / f"native-{operation}.jsonl"
    boundary = "before" if before_delivery else "after"
    wrapper = root / f"hc-crash-{boundary}-{operation}"
    wrapper.write_text(f"""#!{sys.executable}
import json, os, signal, subprocess, sys

argv = sys.argv[1:]
prefix = {list(prefix)!r}
if (argv if {exact!r} else argv[:len(prefix)]) != prefix:
    os.execv({hc!r}, [{hc!r}, *argv])
caller = os.getppid()
if {before_delivery!r}:
    with open({str(checkpoint)!r}, 'a') as log:
        first = log.tell() == 0
        log.write(json.dumps({{'argv': argv, 'forwarded': not first}}) + '\\n')
        log.flush()
        os.fsync(log.fileno())
    if first:
        os.kill(caller, signal.SIGKILL)
        sys.exit(0)
    os.execv({hc!r}, [{hc!r}, *argv])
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


def recover(root, worker, env, native, controller, attempt, *, before_delivery=False):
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
    target = f"terminal:{reference}"
    authorization = (*pin, "--kind", "cancel", "--target", target, "--payload-sha256", digest)
    controller("action-approve", action, *authorization)
    kill_argv = ("kill", f"{core}/{address}", "--json")
    wrapper, checkpoint = install_dispatch_checkpoint(root, env["HOS_HC"], kill_argv, exact=True,
                                                      before_delivery=before_delivery)
    mcp_env = {**env, "HOS_HC": str(wrapper), "HOS_MCP_LOCAL_SUPERVISOR": "1", "HC_TERMINAL_ID": attempt["terminal"],
               "HOS_SUPERVISOR_ID": LOCAL, "HOS_SUPERVISOR_PROJECT": PROJECT,
               "HOS_SUPERVISOR_GEN": str(attempt["generation"]), "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"]}
    def invoke(expect=0, *, action_id=action):
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": "hos_cancel",
                                         "arguments": {"action_id": action_id, "spawn_action_id": spawn}}})
        process = subprocess.run([sys.executable, str(SCRIPTS / "hos-mcp")], input=request + "\n", text=True,
                                 capture_output=True, timeout=15, env=mcp_env)
        fail_unless(process.returncode == expect, f"unexpected adapter exit {process.returncode}: {process.stderr[:500]}")
        return json.loads(process.stdout)["result"] if process.stdout else None

    def observe_worker():
        observed = native("get", address, "--json")
        fail_unless(native("server", "status", "--json")["core"]["id"] == core
                    and all(observed[key] == original[key] for key in ("address", "labels", "cwd", "argv")),
                    "the native core or worker identity changed")
        return observed

    def read_dispatches():
        return [json.loads(row) for row in checkpoint.read_text().splitlines()]

    def verify_exit():
        observed = observe_worker()
        fail_unless(observed["state"] == "finished" and observed["reason"] == "killed",
                    "the exact private worker did not report cancellation")
        return observed

    fail_unless(invoke(expect=-signal.SIGKILL) is None, "crashed adapter returned an MCP response")
    before = controller("action-status", action)
    fail_unless(before["state"] == "reserved" and before["reference"] is None
                and before["target"] == target and before["payload_sha256"] == digest,
                "interruption did not leave the exact reservation awaiting reconciliation")
    if not before_delivery:
        controller("transfer", "--to", "codex:recovered", expect=4)
    retry = invoke()
    fail_unless(not retry["isError"] and json.loads(retry["content"][0]["text"]) == before,
                "restart did not return the existing pending action")

    if before_delivery:
        def verify_no_cancellation():
            observed = observe_worker()
            fail_unless(observed["state"] == "live" and observed["pid"] == original["pid"]
                        and read_dispatches() == [{"argv": list(kill_argv), "forwarded": False}],
                        "the original approval forwarded a cancellation or changed the native worker")

        def verify_transfer_refused(state):
            owner = controller("owner")
            refused = subprocess.run([sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", PROJECT,
                                      "transfer", "--to", "codex:recovered"], env=env, text=True,
                                     capture_output=True, timeout=12)
            fail_unless(refused.returncode == 4 and f"action {action!r} is {state}; reconcile its external effect first"
                        in refused.stderr and controller("owner") == owner,
                        f"transfer did not refuse the exact pending action: {refused.stderr[:350]}")

        verify_transfer_refused("reserved")
        uncertain = controller("action-resolve", action, *pin, "--outcome", "unknown")
        fail_unless(uncertain["state"] == "uncertain" and uncertain["reference"] is None
                    and controller("action-status") == uncertain, "the unresolved effect was not recorded as uncertain")
        verify_transfer_refused("uncertain")
        verify_no_cancellation()

        absent = controller("action-resolve", action, *pin, "--outcome", "absent")
        retry = invoke()
        fail_unless(absent["state"] == "absent" and absent["reference"] is None
                    and not retry["isError"] and json.loads(retry["content"][0]["text"]) == absent
                    and controller("action-status") is None, "the old approval did not replay the exact absent record")
        replacement = "private-fresh-cancel"
        denied = invoke(action_id=replacement)
        fail_unless(denied["isError"] and "action requires a matching approval" in denied["content"][0]["text"],
                    "a new action entered delivery before exact approval")
        verify_no_cancellation()

        controller("action-approve", replacement, *authorization)
        fresh = invoke(action_id=replacement)
        applied = controller("action-status", replacement)
        fail_unless(not fresh["isError"] and json.loads(fresh["content"][0]["text"]) == applied
                    and (applied["state"], applied["reference"]) == ("applied", reference),
                    "fresh approval did not commit the exact native cancellation receipt")
        for action_id, receipt in ((action, absent), (replacement, applied)):
            replay = invoke(action_id=action_id)
            fail_unless(not replay["isError"] and json.loads(replay["content"][0]["text"]) == receipt,
                        "native cancellation replay changed a durable receipt")
        native_exit = verify_exit()
        fail_unless(read_dispatches() == [{"argv": list(kill_argv), "forwarded": forwarded}
                                        for forwarded in (False, True)]
                    and controller("action-status") is None and native("get", attempt["terminal"], "--json")["state"] == "live",
                    "fresh approval did not cancel exactly one worker on the original core")
        return {"dispatches": 1, "native_worker_exit": native_exit["reason"], "crashed_before_delivery": True,
                "state_after_restart": before["state"], "reserved_and_uncertain_blocked_transfer": True,
                "native_cancellations_before_fresh_approval": 0, "durable_state": absent["state"],
                "replacement_state": applied["state"], "durable_reference": applied["reference"],
                "supervisor_survived": True, "same_worker": True}

    native_exit = verify_exit()
    # subprocess.run has reaped the killed adapter. The returned native exit
    # and core identity are the operator's proof before resolving the action.
    unrelated = f"{core}:{attempt['terminal']}"
    fail_unless(unrelated != reference, "the worker unexpectedly shares the supervisor terminal")
    journal = controller("journal")
    controller("action-resolve", action, *pin, "--outcome", "applied", "--reference", unrelated, expect=2)
    retry = invoke()
    fail_unless(controller("action-status", action) == before and controller("journal") == journal
                and not retry["isError"] and json.loads(retry["content"][0]["text"]) == before,
                "the other terminal receipt changed the reserved Stop or granted redelivery")
    controller("transfer", "--to", "codex:recovered", expect=4)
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
    dispatches = read_dispatches()
    fail_unless(len(dispatches) == 1 and dispatches[0]["returncode"] == 0,
                "fixture expected exactly one successful native kill request")
    supervisor = native("get", attempt["terminal"], "--json")
    fail_unless(supervisor["state"] == "live", "cancellation or reconciliation terminated the supervisor")
    return {"dispatches": len(dispatches), "native_worker_exit": native_exit["reason"], "crashed_before_mcp_reply": True,
            "state_after_restart": before["state"], "ownership_blocked_while_pending": True,
            "durable_state": after["state"], "durable_reference": after["reference"],
            "new_generation": new_owner["generation"], "stale_generation_fenced": True, "supervisor_survived": True,
            "other_terminal_receipt_refused": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--crash-before-delivery", action="store_true",
                        help="stop the adapter after reservation and before forwarding its native cancellation")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.scoped = True
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute installed executable paths")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        command = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                   "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                   "--tmpfs", "/run/user", "--", sys.executable, str(Path(__file__).resolve()),
                   "--hc", args.hc, "--opencode", args.opencode,
                   "--outside-netns", os.readlink("/proc/self/ns/net")]
        if args.crash_before_delivery:
            command.append("--crash-before-delivery")
        return subprocess.run(command, timeout=60).returncode
    result = probe(args, after_activation=partial(recover, before_delivery=args.crash_before_delivery))
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] and "recovery" in result else 1


if __name__ == "__main__":
    sys.exit(main())
