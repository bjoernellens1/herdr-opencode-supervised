#!/usr/bin/env python3
"""Recover a lost scoped native send receipt on an isolated Herdr core."""

import argparse
from functools import partial
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys

from private_hos_activation import CLOUD, LOCAL, PROJECT, SCRIPTS, probe
from private_hos_handback import body, fenced, rpc, save_checkpoint
from private_hos_recovery import fail_unless, install_dispatch_checkpoint
from private_hos_running_worker_handback import actor, json_bytes, sha, wait_for


NAME = "send-recovery-worker"
SPAWN = "private-recovery-worker-spawn"
SEND = "private-crash-send"
REPLACEMENT_SEND = "private-fresh-send"
START = "HOS-PRIVATE-START-SEND-FIXTURE"
MESSAGE = "HOS-PRIVATE-SEND-RECEIPT-ONCE"


def setup(root, _checkout, env, _gateway, _controller):
    script = root / "interactive-worker.py"
    script.write_text(f"""import json, os, re, sys, termios

settings = termios.tcgetattr(sys.stdin)
settings[3] &= ~termios.ECHO
termios.tcsetattr(sys.stdin, termios.TCSANOW, settings)
print('\\033]7501;state=idle:app=worker-fixture\\033\\\\', end='', flush=True)
for line in sys.stdin:
    text = line.strip().removeprefix('\\x1b[200~').removesuffix('\\x1b[201~')
    message = re.fullmatch(r'<hc from="([^"]+)">(.*)</hc>', text)
    if {START!r} in text:
        print('WORKER READY FOR SEND', flush=True)
    elif message and message[2] == {MESSAGE!r}:
        with open({str(root / 'worker-delivery.jsonl')!r}, 'a') as log:
            log.write(json.dumps({{'input': message[2], 'from': message[1], 'pid': os.getpid()}}) + '\\n')
            log.flush()
            os.fsync(log.fileno())
        print('WORKER RECEIVED APPROVED INPUT', flush=True)
""")
    templates = Path(env["XDG_CONFIG_HOME"]) / "herdr-core/templates"
    templates.mkdir(parents=True)
    command = shlex.join([sys.executable, "-u", str(script)])
    (templates / "explorer.md").write_text(f"---\nname: explorer\ncommand: {command}\n---\n")


def install_pre_delivery_send_checkpoint(root, hc, expected):
    checkpoint = root / "native-send-before.jsonl"
    wrapper = root / "hc-crash-before-send"
    wrapper.write_text(f"""#!{sys.executable}
import json, os, signal, sys

argv = sys.argv[1:]
if argv == {list(expected)!r}:
    with open({str(checkpoint)!r}, "a") as log:
        first = log.tell() == 0
        log.write(json.dumps({{'argv': argv, 'forwarded': not first}}) + '\\n')
        log.flush()
        os.fsync(log.fileno())
    if first:
        os.kill(os.getppid(), signal.SIGKILL)
        sys.exit(0)
os.execv({hc!r}, [{hc!r}, *argv])
""")
    wrapper.chmod(0o700)
    return wrapper, checkpoint


def recover_send(root, worker, env, native, controller, attempt, *, before_delivery=False):
    generation = attempt["generation"]
    supervisor = native("get", attempt["terminal"], "--json")
    local = {**actor(env, LOCAL, generation), "HOS_MCP_LOCAL_SUPERVISOR": "1",
             "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"], "HC_TERMINAL_ID": supervisor["address"]}
    local_pin = ("--holder", LOCAL, "--generation", str(generation))
    core = native("server", "status", "--json")["core"]["id"]
    head, common = subprocess.check_output(
        ["git", "-C", worker, "rev-parse", "HEAD", "--path-format=absolute", "--git-common-dir"],
        env=env, text=True, timeout=5).splitlines()
    worktree_key = sha(os.fsencode(worker))
    spawn = {"name": NAME, "role": "explorer", "task": START, "expected_head": head}
    spawn_digest = sha(json_bytes({**spawn, "cwd": str(worker), "git_common_dir": str(Path(common).resolve(strict=True))}))
    controller("action-approve", SPAWN, *local_pin, "--kind", "spawn", "--target", f"worktree:{core}:{worktree_key}",
               "--payload-sha256", spawn_digest)
    spawned = body(rpc(local, ("hos_spawn", {"action_id": SPAWN, **spawn}))[0])
    address = spawned["reference"].partition(":")[2]
    reference = f"{core}:{address}"
    original = native("get", address, "--json")
    labels = {"hos-project": PROJECT, "hos-action": SPAWN, "hos-worktree": worktree_key}
    fail_unless(spawned["state"] == "applied" and spawned["reference"] == reference and original["state"] == "live"
                and original["labels"] == labels and original["template"] == "explorer"
                and original["cwd"] == str(worker) and original["parent"] == supervisor["address"],
                "the approved spawn did not establish the exact native worker")

    def screen():
        return native("read", address, "--json", "--lines", "40")["text"]

    def observe_worker():
        observed = native("get", address, "--json")
        fail_unless(native("server", "status", "--json")["core"]["id"] == core
                    and all(observed[key] == original[key] for key in
                            ("state", "address", "pid", "argv", "labels", "cwd", "parent", "template")),
                    "the native core or worker identity changed")
        return observed

    wait_for(lambda: "WORKER READY FOR SEND" in screen(), "the scripted interactive worker did not become ready")
    _, checkpoint, _ = save_checkpoint(root, supervisor, env, controller, local_pin)
    recovery = controller("signal", "--source", attempt["source"], "--kind", "quota_recovered",
                          "--dedupe", "fixture-send-recovery", "--expect-exhausted", str(attempt["signal_id"]))
    common = ("--attempt", attempt["id"], "--generation", str(generation),
              "--checkpoint-sequence", str(checkpoint["sequence"]))
    stage = ("handback-stage", *common, "--holder", LOCAL, "--recovery-signal", str(recovery["id"]),
             "--pending", "preserve", "--approve")
    target = f"terminal:{reference}"
    digest = sha(json_bytes({"spawn_action_id": SPAWN, "reference": reference, "message_sha256": sha(MESSAGE.encode())}))
    approval = (SEND, *local_pin, "--kind", "send", "--target", target, "--payload-sha256", digest)
    controller("action-approve", *approval)
    send_argv = ("send", "--json", "--", f"{core}/{address}", MESSAGE)
    if before_delivery:
        original_turn = observe_worker()["turn"]
        wrapper, dispatches = install_pre_delivery_send_checkpoint(root, env["HOS_HC"], send_argv)
    else:
        wrapper, dispatches = install_dispatch_checkpoint(root, env["HOS_HC"], send_argv, exact=True)
    request = ("hos_send", {"action_id": SEND, "spawn_action_id": SPAWN, "text": MESSAGE})
    adapted = {**local, "HOS_HC": str(wrapper)}
    rpc_line = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": request[0], "arguments": request[1]}})
    lost = subprocess.run([sys.executable, "-B", str(SCRIPTS / "hos-mcp")], env=adapted, text=True,
                          input=rpc_line + "\n", capture_output=True, timeout=15)
    fail_unless(lost.returncode == -signal.SIGKILL and not lost.stdout,
                f"adapter did not die at the native send checkpoint: {lost.stderr[:350]}")
    pending = controller("action-status", SEND)
    fail_unless(pending["state"] == "reserved" and pending["reference"] is None
                and pending["target"] == target and pending["payload_sha256"] == digest,
                "crashed adapter did not leave the exact durable reservation")
    owner_before = controller("owner")
    if before_delivery:
        blocked = subprocess.run([sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, *stage],
                                 env=env, capture_output=True, text=True, timeout=12)
        fail_unless(blocked.returncode == 4 and f"action {SEND!r} is reserved; reconcile its external effect first"
                    in blocked.stderr, f"managed handback did not refuse the exact pending action: {blocked.stderr[:350]}")
    else:
        controller(*stage, expect=4)
    fail_unless(controller("owner") == owner_before and controller("action-status") == pending,
                "reserved send did not block managed handback atomically")
    fail_unless(body(rpc(adapted, request)[0]) == pending, "restarted adapter did not return the existing reservation")

    delivery = root / "worker-delivery.jsonl"
    exact_delivery = {"input": MESSAGE, "from": f"{supervisor['address']} {supervisor['name']}", "pid": original["pid"]}
    if before_delivery:
        def verify_no_delivery():
            fail_unless(observe_worker()["turn"] == original_turn and not delivery.exists()
                        and "WORKER RECEIVED APPROVED INPUT" not in screen()
                        and [json.loads(row) for row in dispatches.read_text().splitlines()]
                        == [{"argv": list(send_argv), "forwarded": False}],
                        "the original approval forwarded input or changed the native worker turn")

        verify_no_delivery()
        absent = controller("action-resolve", SEND, *local_pin, "--outcome", "absent")
        fail_unless(absent["state"] == "absent" and absent["reference"] is None
                    and controller("action-status") is None and body(rpc(adapted, request)[0]) == absent,
                    "restarted adapter did not return the exact absent record")
        replacement = (request[0], {**request[1], "action_id": REPLACEMENT_SEND})
        denied = rpc(adapted, replacement)[0]
        fail_unless(denied["isError"] and "action requires a matching approval" in denied["content"][0]["text"],
                    "a new action entered delivery before exact approval")
        verify_no_delivery()

        controller("action-approve", REPLACEMENT_SEND, *approval[1:])
        fresh = body(rpc(adapted, replacement)[0])
        turn = fresh.get("delivery", {}).get("turn")
        applied = controller("action-status", REPLACEMENT_SEND)
        fail_unless(type(turn) is int and 0 <= turn < 2**64
                    and applied["state"] == "applied" and applied["reference"] == f"{reference}:turn:{turn}"
                    and fresh == {**applied, "delivery": {"submitted": True, "turn": turn}},
                    f"fresh approval did not establish the exact native submission receipt: "
                    f"{original_turn=}, {fresh=}, {applied=}")
        wait_for(lambda: "WORKER RECEIVED APPROVED INPUT" in screen(), "the worker did not receive the new approved input")
        fail_unless(body(rpc(adapted, request)[0]) == absent and body(rpc(adapted, replacement)[0]) == fresh
                    and observe_worker()["turn"] == turn and controller("action-status") is None
                    and [json.loads(row) for row in dispatches.read_text().splitlines()]
                    == [{"argv": list(send_argv), "forwarded": forwarded} for forwarded in (False, True)]
                    and [json.loads(row) for row in delivery.read_text().splitlines()] == [exact_delivery],
                    "receipt replay did not preserve exactly one approved delivery to the same worker")
        return {"adapter_killed_before_delivery": True, "state_after_restart": pending["state"],
                "managed_handback_blocked_while_pending": True, "durable_state": absent["state"],
                "worker_deliveries_before_fresh_approval": 0, "dispatches": 1, "worker_deliveries": 1,
                "replacement_state": applied["state"], "durable_reference": applied["reference"],
                "same_worker_survived": True}

    dispatch, = [json.loads(row) for row in dispatches.read_text().splitlines()]
    receipt = json.loads(dispatch["receipt"])
    turn = receipt.get("turn")
    fail_unless(dispatch["argv"] == list(send_argv) and dispatch["returncode"] == 0
                and type(turn) is int and 0 <= turn < 2**64, "native receipt did not establish the exact submission")
    try:
        wait_for(lambda: "WORKER RECEIVED APPROVED INPUT" in screen(), "the native worker did not observe the submitted input")
    except RuntimeError as error:
        raise RuntimeError(f"{error} (receipt={receipt}, screen={screen()[-700:]!r})") from error
    def verify_delivery():
        fail_unless(observe_worker()["turn"] == turn and len(dispatches.read_text().splitlines()) == 1
                    and [json.loads(line) for line in delivery.read_text().splitlines()] == [exact_delivery],
                    "native task, terminal identity or exactly-once evidence did not match")

    verify_delivery()
    applied_ref = f"{reference}:turn:{turn}"
    unrelated = f"{core}:{attempt['terminal']}:turn:{turn}"
    fail_unless(unrelated != applied_ref, "the worker unexpectedly shares the supervisor terminal")
    journal = controller("journal")
    controller("action-resolve", SEND, *local_pin, "--outcome", "applied", "--reference", unrelated, expect=2)
    fail_unless(controller("action-status", SEND) == pending and controller("journal") == journal
                and body(rpc(adapted, request)[0]) == pending,
                "the other terminal receipt changed the reserved Send or granted redelivery")
    controller(*stage, expect=4)
    applied = controller("action-resolve", SEND, *local_pin, "--outcome", "applied", "--reference", applied_ref)
    fail_unless(applied["state"] == "applied" and applied["reference"] == applied_ref and controller("action-status") is None
                and body(rpc(adapted, request)[0]) == {**applied, "delivery": {"submitted": True, "turn": turn}},
                "fresh adapter did not return the reconciled native submission receipt")
    staged = controller(*stage)
    fail_unless(staged["owner"]["state"] == "managed_handback_pending" and fenced(rpc(adapted, request)[0]),
                "staged handback did not fence the local adapter")
    owner = controller("handback-claim", *common, "--holder", CLOUD, "--approve")["owner"]
    fail_unless((owner["holder"], owner["generation"], owner["state"]) == (CLOUD, generation + 1, "active")
                and fenced(rpc(adapted, request)[0]) and controller("action-status", SEND) == applied,
                "the next generation did not fence the old approval and preserve its receipt")
    controller("action-reserve", *approval, expect=3)
    verify_delivery()
    return {"dispatches": 1, "worker_deliveries": 1, "adapter_killed_before_reply": True,
            "state_after_restart": pending["state"], "managed_handback_blocked_while_pending": True,
            "durable_state": applied["state"], "durable_reference": applied_ref, "claim_generation": owner["generation"],
            "stale_generation_fenced": True, "same_worker_survived": True, "other_terminal_receipt_refused": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--crash-before-delivery", action="store_true",
                        help="stop the adapter after reservation and before forwarding its native send")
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
                   "--tmpfs", "/run/user", "--", sys.executable, "-B", str(Path(__file__).resolve()),
                   "--hc", args.hc, "--opencode", args.opencode,
                   "--outside-netns", os.readlink("/proc/self/ns/net")]
        if args.crash_before_delivery:
            command.append("--crash-before-delivery")
        return subprocess.run(command, timeout=60).returncode
    result = probe(args, before_activation=setup, evidence_key="send_recovery",
                   after_activation=partial(recover_send, before_delivery=args.crash_before_delivery))
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] and "send_recovery" in result else 1


if __name__ == "__main__":
    sys.exit(main())
