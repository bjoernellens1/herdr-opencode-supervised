#!/usr/bin/env python3
"""Exercise approved native handback with an applied worker still running."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess as sp
import sys
import time

from private_hos_activation import CLOUD, LOCAL, PROJECT, SCRIPTS, probe
from private_hos_handback import body, fenced, rpc, save_checkpoint
from private_hos_recovery import fail_unless

NAME = "running-handback-worker"
SPAWN = "fixture-running-worker"
SEND = "fixture-resume-worker"
START = "HOS-PRIVATE-WORKER-START"
RESUME = "HOS-PRIVATE-WORKER-RESUME"
PROGRESS = "Private native worker started under the local generation."
RESULT = "Private native worker completed under the adopted cloud generation."


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def json_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def wait_for(observe, reason, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        observed = observe()
        if observed:
            return observed
        time.sleep(0.05)
    raise RuntimeError(reason)


def setup(root, _checkout, env, _gateway, _controller):
    env["HOS_SUPERVISOR_PROJECT"] = PROJECT
    worker = root / "scripted-worker.py"
    worker.write_text(f"""import json, os, subprocess, sys, termios

settings = termios.tcgetattr(sys.stdin)
settings[3] &= ~termios.ECHO
termios.tcsetattr(sys.stdin, termios.TCSANOW, settings)

def ctrl(*args):
    return json.loads(subprocess.check_output(
        [sys.executable, {str(SCRIPTS / "hos-supervisor")!r}, "--project", {PROJECT!r}, *args],
        text=True, timeout=5))

def report(text, holder, generation):
    owner = ctrl("owner")
    if (owner["holder"], owner["generation"], owner["state"]) != (holder, generation, "active"):
        raise RuntimeError("scripted worker observed the wrong active holder")
    producer = "native-fixture:" + os.environ["HC_TERMINAL_ID"]
    result = ctrl("report", "--worker", {NAME!r}, "--producer", producer, "--text", text)
    if result["duplicate"]:
        raise RuntimeError("scripted worker received a duplicate native action")
    print("REPORT " + result["id"], flush=True)

print('\\033]7501;state=idle:app=worker-fixture\\033\\\\', end='', flush=True)
started = False
for line in sys.stdin:
    if {START!r} in line and not started:
        report({PROGRESS!r}, {LOCAL!r}, 2)
        started = True
        print("WORKER STARTED", flush=True)
    elif {RESUME!r} in line and started:
        report({RESULT!r}, {CLOUD!r}, 3)
        print("WORKER COMPLETED", flush=True)
        sys.exit(0)
raise RuntimeError("scripted worker lost its native input before completion")
""")
    templates = Path(env["XDG_CONFIG_HOME"]) / "herdr-core/templates"
    templates.mkdir(parents=True)
    command = shlex.join([sys.executable, "-u", str(worker)])
    (templates / "explorer.md").write_text(
        f"---\nname: explorer\ndescription: Private scripted read-only worker.\ncommand: {command}\n---\n"
    )
    launch_reply = root / "native-launch.json"
    release_reply = root / "allow-native-reply"
    wrapper = root / "hold-native-reply.py"
    wrapper.write_text(f"""#!{sys.executable}
import os, subprocess, sys, time
from pathlib import Path

argv = sys.argv[1:]
hc = {env["HOS_HC"]!r}
if argv[:1] != ["run"] or "--name" not in argv or argv[argv.index("--name") + 1] != {NAME!r}:
    os.execv(hc, [hc, *argv])
res = subprocess.run([hc, *argv], capture_output=True, timeout=8)
if res.returncode:
    sys.stderr.buffer.write(res.stderr)
    sys.exit(res.returncode)
path = Path({str(launch_reply)!r})
pending = path.with_suffix(".tmp")
pending.write_bytes(res.stdout)
pending.replace(path)
deadline = time.monotonic() + 10
while not Path({str(release_reply)!r}).exists():
    if time.monotonic() >= deadline:
        sys.exit("fixture release deadline expired")
    time.sleep(.025)
sys.stdout.buffer.write(res.stdout)
""")
    wrapper.chmod(0o700)


def actor(env, holder, generation):
    return {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": holder,
            "HOS_SUPERVISOR_GEN": str(generation)}


def invoke(env, tool, args):
    return rpc(env, (tool, args))[0]


def verify_running(root, worker, env, native, controller, attempt):
    supervisor = native("get", attempt["terminal"], "--json")
    core = native("server", "status", "--json")["core"]["id"]
    local_pin = ("--holder", LOCAL, "--generation", "2")
    local = {**actor(env, LOCAL, 2), "HOS_MCP_LOCAL_SUPERVISOR": "1",
             "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"], "HC_TERMINAL_ID": supervisor["address"]}
    old_cloud = actor(env, CLOUD, 1)
    head = sp.check_output(["git", "-C", worker, "rev-parse", "HEAD"], env=env, text=True, timeout=5).strip()
    common = sp.check_output(["git", "-C", worker, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             env=env, text=True, timeout=5).strip()
    worker_key = sha(os.fsencode(worker))
    payload = {"role": "explorer", "name": NAME, "task": START, "expected_head": head}
    approval = {**payload, "cwd": str(worker), "git_common_dir": str(Path(common).resolve(strict=True))}
    spawn_digest = sha(json_bytes(approval))
    controller("action-approve", SPAWN, *local_pin, "--kind", "spawn", "--target", f"worktree:{core}:{worker_key}",
               "--payload-sha256", spawn_digest)

    native_reply, allow_reply = root / "native-launch.json", root / "allow-native-reply"
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(invoke, {**local, "HOS_HC": str(root / "hold-native-reply.py")},
                             "hos_spawn", {"action_id": SPAWN, **payload})
        try:
            created = wait_for(lambda: json.loads(native_reply.read_bytes()) if native_reply.exists() else None,
                               "real native spawn did not reach the paused delivery boundary")
            address = created["address"]
            reference = f"{core}:{address}"

            def terminal():
                return native("get", address, "--json")

            initial = terminal()
            labels = {"hos-project": PROJECT, "hos-action": SPAWN, "hos-worktree": worker_key}
            fail_unless(initial["state"] == "live" and initial["labels"] == labels and initial["template"] == "explorer"
                        and initial["cwd"] == str(worker) and initial["parent"] == supervisor["address"],
                        "real native spawn did not match its exact approved terminal")
            wait_for(lambda: "WORKER STARTED" in native("read", address, "--json", "--lines", "0")["text"],
                     "scripted worker did not start its native task")
            initial_inbox = controller("inbox", "--unacked")
            fail_unless(len(initial_inbox) == 1 and initial_inbox[0]["body"] == PROGRESS
                        and initial_inbox[0]["worker"] == NAME and initial_inbox[0]["generation"] == 2,
                        "the running worker did not persist its generation-2 progress")
            checkpoint, saved, artifacts = save_checkpoint(root, supervisor, env, controller, local_pin)
            proof = artifacts / "pending-worker.json"
            proof.write_bytes(json_bytes({"native_reference": reference, "spawn_action_id": SPAWN, "state": "live",
                                          "name": NAME, "template": "explorer", "head": head,
                                          "progress_report_id": initial_inbox[0]["id"]}))
            task = checkpoint["tasks"][0]["id"]
            checkpoint["evidence"].append({"id": "pending-native-worker", "task": task, "kind": "artifact",
                                           "source": "host", "path": proof.name, "sha256": sha(proof.read_bytes()),
                                           "session": None})
            saved = controller("handover-save", *local_pin, "--expect-sequence", str(saved["sequence"]),
                               data=json.dumps(checkpoint))
            recovery = controller("signal", "--source", "codex", "--kind", "quota_recovered", "--dedupe", "fixture-recovery",
                                  "--expect-exhausted", str(attempt["signal_id"]))
            common = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", str(saved["sequence"]))
            stage = ("handback-stage", *common, "--holder", LOCAL, "--recovery-signal", str(recovery["id"]),
                     "--pending", "preserve", "--approve")
            reserved = controller("action-status")
            fail_unless(reserved["id"] == SPAWN and reserved["state"] == "reserved" and not future.done(),
                        "the worker was not live while its dispatch receipt was still reserved")
            original_owner = controller("owner")
            controller(*stage, expect=4)
            fail_unless(controller("owner") == original_owner and controller("action-status") == reserved
                        and terminal()["state"] == "live", "reserved dispatch did not block handback atomically")
        finally:
            allow_reply.touch(exist_ok=True)
        applied = body(future.result(timeout=12))
    fail_unless(applied["state"] == "applied" and applied["reference"] == reference
                and controller("action-status", SPAWN) == applied and controller("action-status") is None,
                "real worker dispatch did not commit exactly one durable applied receipt")

    def same_worker(state):
        current = terminal()
        return (native("server", "status", "--json")["core"]["id"] == core and current["state"] == state
                and all(current[key] == initial[key] for key in ("address", "pid", "argv", "labels", "cwd")))

    send_request = {"action_id": SEND, "spawn_action_id": SPAWN, "text": RESUME}
    new_cloud = {**actor(env, CLOUD, 3), "HOS_MCP_PROJECT_ROOT": supervisor["cwd"],
                 "HOS_HANDOVER_ARTIFACT_ROOT": str(artifacts)}
    staged = controller(*stage)
    fail_unless(staged["owner"]["state"] == "managed_handback_pending" and same_worker("live")
                and fenced(invoke(local, "hos_send", send_request))
                and fenced(invoke(new_cloud, "hos_send", send_request))
                and invoke(old_cloud, "hos_claim", {})["isError"], "the staged handback did not preserve the worker and fence both actors")
    controller("handback-claim", *common, "--holder", CLOUD, expect=2)
    claimed = controller("handback-claim", *common, "--holder", CLOUD, "--approve")
    fail_unless((claimed["owner"]["holder"], claimed["owner"]["generation"]) == (CLOUD, 3) and same_worker("live"),
                "the approved cloud claim did not preserve the original live worker")
    progress_ack = ("hos_ack", {"id": initial_inbox[0]["id"]})
    stale, adoption = rpc(old_cloud, progress_ack, ("hos_claim", {}))
    fail_unless(fenced(stale) and body(adoption)["generation"] == 3 and fenced(invoke(local, "hos_send", send_request)),
                "the old cloud generation or retired local holder could still act")
    snapshot = body(invoke(new_cloud, "hos_handover", {"verify": True}))
    fail_unless(snapshot["handover"]["checkpoint"] == checkpoint and snapshot["handover"]["sequence"] == saved["sequence"]
                and snapshot["verification"]["evidence"]["pending-native-worker"] == {"status": "verified"}
                and body(invoke(new_cloud, "hos_inbox", {"unacked": True})) == initial_inbox,
                "new owner did not receive the exact pending worker evidence and progress report")
    fail_unless(body(rpc(new_cloud, progress_ack)[0]) == {"id": initial_inbox[0]["id"], "acked": True},
                "new cloud owner could not acknowledge the generation-2 worker report")

    native("keys", "--json", supervisor["address"], "ctrl+x", "q")
    wait_for(lambda: native("get", supervisor["address"], "--json")["state"] == "finished",
             "the retired native supervisor did not close normally")
    fail_unless(same_worker("live"), "the approved native worker did not outlive its retired supervisor")
    send_digest = sha(json_bytes({"spawn_action_id": SPAWN, "reference": reference, "message_sha256": sha(RESUME.encode())}))
    controller("action-approve", SEND, "--holder", CLOUD, "--generation", "3",
               "--kind", "send", "--target", f"terminal:{reference}", "--payload-sha256", send_digest)
    delivery = body(invoke(new_cloud, "hos_send", send_request))
    fail_unless(delivery["state"] == "applied" and delivery["delivery"]["submitted"] is True
                and delivery["reference"].startswith(reference + ":turn:"),
                "new cloud owner did not submit the exact approved native continuation")
    wait_for(lambda: same_worker("finished"), "the original worker did not complete after the new owner's delivery")
    end = terminal()
    fail_unless(end["reason"] == "exited" and end["exit_code"] == 0
                and native("read", address, "--json", "--lines", "0")["text"].count("WORKER COMPLETED") == 1,
                "the original worker did not consume the continuation exactly once")
    final_inbox = controller("inbox", "--unacked")
    fail_unless(len(final_inbox) == 1 and final_inbox[0]["worker"] == NAME and final_inbox[0]["body"] == RESULT
                and final_inbox[0]["generation"] == 3, "the same native worker did not report to the new generation")
    controller("ack", final_inbox[0]["id"], *local_pin, expect=3)
    fail_unless(body(invoke(new_cloud, "hos_ack", {"id": final_inbox[0]["id"]}))["acked"] is True,
                "the continued worker report did not acknowledge under the active generation")
    fail_unless(controller("action-status", SPAWN) == applied and controller("inbox", "--unacked") == []
                and body(invoke(new_cloud, "hos_send", send_request)) == delivery,
                "the durable receipt or exactly-once continuation was not preserved")
    durable = controller("inbox")
    fail_unless([(row["id"], row["generation"], row["acked_by"], row["acked_generation"]) for row in durable] ==
                [(initial_inbox[0]["id"], 2, CLOUD, 3), (final_inbox[0]["id"], 3, CLOUD, 3)],
                "durable report acknowledgments changed across the final controller restart")
    fail_unless(sp.check_output(["git", "-C", worker, "rev-parse", "HEAD"], env=env, text=True, timeout=5).strip() == head
                and not sp.check_output(["git", "-C", worker, "status", "--porcelain", "--untracked-files=all"],
                                        env=env, text=True, timeout=5).strip(), "the native worker changed its checkout")
    return {"reserved_native_dispatch_blocked_handback": True, "same_worker_live_at_stage_and_claim": True,
            "worker_outlived_retired_supervisor": True, "native_worker_reference": reference,
            "checkpoint_sequence": saved["sequence"], "claimed_generation": 3,
            "new_owner_native_send_submitted_once": True, "worker_finished_normally": True,
            "worker_authored_report_generations": [2, 3], "both_reports_acked_by_new_owner": True,
            "old_holder_fenced": True, "worker_checkout_unchanged": True, "scripted_interactive_worker": True}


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
        return sp.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                       "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                       "--tmpfs", "/run/user", "--", sys.executable, "-B", str(Path(__file__).resolve()),
                       "--hc", args.hc, "--opencode", args.opencode,
                       "--outside-netns", os.readlink("/proc/self/ns/net")], timeout=60).returncode
    result = probe(args, before_activation=setup, after_activation=verify_running, evidence_key="running_worker_handback")
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] and "running_worker_handback" in result else 1


if __name__ == "__main__":
    sys.exit(main())
