#!/usr/bin/env python3
"""Exercise approved native handback with an applied worker still running.

The abrupt lifecycle arm uses a scripted PTY worker and a loopback provider.
It leaves real model turns and persistent model-session recovery to hardware
qualification.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pty
from queue import Empty, Queue
import select
import shlex
import shutil
import socket
import socketserver
import struct
import subprocess as sp
import sys
import termios
import threading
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
ATTACH = "HOS-PRIVATE-ATTACH-CHECK"
ATTACH_REPLY = "WORKER SAW ATTACHED INPUT"
RECOVERED_REPORT = "fixture-worker-report-after-parent-loss"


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


def setup(root, _checkout, env, _gateway, _controller, *, abrupt_lifecycle=False, proactive=False):
    env["HOS_SUPERVISOR_PROJECT"] = PROJECT
    worker = root / "scripted-worker.py"
    launch_generation = 1 if proactive else 2
    final_generation = launch_generation + 1 + abrupt_lifecycle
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
        report({PROGRESS!r}, {LOCAL!r}, {launch_generation})
        started = True
        print("WORKER STARTED", flush=True)
    elif {abrupt_lifecycle!r} and line.strip() == {ATTACH!r} and started:
        print({ATTACH_REPLY!r}, flush=True)
    elif {RESUME!r} in line and started:
        if {abrupt_lifecycle!r}:
            owner = ctrl("owner")
            if (owner["holder"], owner["generation"], owner["state"]) != ({CLOUD!r}, {final_generation}, "active"):
                raise RuntimeError("recovered worker observed the wrong active holder")
            sent = subprocess.run([sys.executable, {str(SCRIPTS / "hos")!r}, "report", "--id", {RECOVERED_REPORT!r},
                                   {RESULT!r}], text=True, capture_output=True, timeout=8)
            matching = [row for row in ctrl("inbox", "--unacked") if row["id"] == {RECOVERED_REPORT!r}]
            if len(matching) != 1 or matching[0]["body"] != {RESULT!r} or sent.returncode not in (0, 1):
                raise RuntimeError(f"hos report did not preserve the recovered worker result: {{sent.stderr[-500:]}}")
            print("WORKER REPORT DURABLE", flush=True)
        else:
            report({RESULT!r}, {CLOUD!r}, {final_generation})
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


@contextlib.contextmanager
def paused_spawn_reply(root, native_socket):
    """Hold the real spawn reply while verifying a live worker and pending reservation."""
    receipts, release = Queue(maxsize=1), threading.Event()
    limit = 1024 * 1024

    class Relay(socketserver.StreamRequestHandler):
        def handle(self):
            with socket.socket(socket.AF_UNIX) as upstream:
                upstream.settimeout(10)
                upstream.connect(native_socket)
                with upstream.makefile("rb") as replies:
                    while raw := self.rfile.readline(limit + 1):
                        fail_unless(len(raw) <= limit, "oversized request to the private Herdr relay")
                        request = json.loads(raw)
                        upstream.sendall(raw)
                        reply = replies.readline(limit + 1)
                        if not reply:
                            return
                        fail_unless(len(reply) <= limit, "oversized reply from the private Herdr relay")
                        labels = (request.get("params") or {}).get("labels") or {}
                        if request.get("method") == "terminal.run" and labels.get("hos-action") == SPAWN:
                            result = json.loads(reply)
                            receipt = result.get("result")
                            fail_unless(result.get("id") == request.get("id") and isinstance(receipt, dict),
                                        "private spawn did not return its exact native receipt")
                            receipts.put_nowait(receipt)
                            fail_unless(release.wait(10), "private spawn receipt was never released")
                        self.wfile.write(reply)

    endpoint = root / "paused-spawn.sock"
    with socketserver.ThreadingUnixStreamServer(str(endpoint), Relay) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            yield str(endpoint), receipts, release
        finally:
            release.set()
            server.shutdown()
            thread.join()


def actor(env, holder, generation):
    return {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": holder,
            "HOS_SUPERVISOR_GEN": str(generation)}


def invoke(env, tool, args):
    return rpc(env, (tool, args))[0]


def attach_worker(env, address, shown, *, type_probe=False):
    """Use the real interactive hc client on an independent foreground PTY."""
    master, slave = pty.openpty()
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(os.close, master)
        controlling_tty = ("import fcntl, os, sys, termios\n"
                           "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
                           "os.execv(sys.argv[1], sys.argv[1:])\n")
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            client = sp.Popen([sys.executable, "-c", controlling_tty, env["HOS_HC"], "attach", address],
                              env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        finally:
            os.close(slave)
        output = bytearray()

        def watch(text):
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                if select.select([master], [], [], .05)[0]:
                    with contextlib.suppress(OSError):
                        output.extend(os.read(master, 8192))
                    if text.encode() in output:
                        return
                    del output[:-65536]
                if client.poll() is not None:
                    break
            raise RuntimeError(f"native attach did not show {text!r}: {bytes(output[-300:])!r}")

        try:
            watch(shown)
            if type_probe:
                os.write(master, ATTACH.encode() + b"\r")
                watch(ATTACH_REPLY)
            os.write(master, b"\x1c")  # The native detach chord, Ctrl+backslash.
            fail_unless(client.wait(timeout=4) == 0, "native attach did not detach normally")
        finally:
            if client.poll() is None:
                client.kill()
                client.wait(timeout=3)


def verify_running(root, worker, env, native, controller, attempt, *, abrupt_lifecycle=False):
    supervisor = native("get", attempt["terminal"], "--json")
    core = native("server", "status", "--json")["core"]["id"]
    proactive = attempt.get("trigger") == "bootstrap"
    launch_generation = attempt["generation"]
    local_pin = ("--holder", LOCAL, "--generation", str(launch_generation))
    local = {**actor(env, LOCAL, launch_generation), "HOS_MCP_LOCAL_SUPERVISOR": "1",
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

    with paused_spawn_reply(root, env["HC_SOCKET"]) as (relay, receipts, release), ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(invoke, {**local, "HC_SOCKET": relay},
                             "hos_spawn", {"action_id": SPAWN, **payload})
        try:
            try:
                created = receipts.get(timeout=8)
            except Empty as exc:
                raise RuntimeError("real native spawn did not reach the paused delivery boundary") from exc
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
                        and initial_inbox[0]["worker"] == NAME and initial_inbox[0]["generation"] == launch_generation,
                        "the running worker did not persist its original generation's progress")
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
            if proactive:
                for evidence in artifacts.iterdir():
                    shutil.copyfile(evidence, Path(supervisor["cwd"]) / evidence.name)
                approval_flags = ("--cloud-holder", CLOUD)
            else:
                recovery = controller("signal", "--source", "codex", "--kind", "quota_recovered", "--dedupe", "fixture-recovery",
                                      "--expect-exhausted", str(attempt["signal_id"]))
                approval_flags = ("--recovery-signal", str(recovery["id"]))
            common = ("--attempt", attempt["id"], "--generation", str(launch_generation),
                      "--checkpoint-sequence", str(saved["sequence"]))
            stage = ("handback-stage", *common, "--holder", LOCAL, *approval_flags, "--pending", "preserve", "--approve")
            reserved = controller("action-status")
            fail_unless(reserved["id"] == SPAWN and reserved["state"] == "reserved" and not future.done(),
                        "the worker was not live while its dispatch receipt was still reserved")
            original_owner = controller("owner")
            controller(*stage, expect=4)
            fail_unless(controller("owner") == original_owner and controller("action-status") == reserved
                        and terminal()["state"] == "live", "reserved dispatch did not block handback atomically")
        finally:
            release.set()
        applied = body(future.result(timeout=12))
    fail_unless(applied["state"] == "applied" and applied["reference"] == reference
                and controller("action-status", SPAWN) == applied and controller("action-status") is None,
                "real worker dispatch did not commit exactly one durable applied receipt")

    def same_worker(state):
        current = terminal()
        return (native("server", "status", "--json")["core"]["id"] == core and current["state"] == state
                and all(current[key] == initial[key] for key in ("address", "pid", "argv", "labels", "cwd")))

    send_request = {"action_id": SEND, "spawn_action_id": SPAWN, "text": RESUME}
    send_digest = sha(json_bytes({"spawn_action_id": SPAWN, "reference": reference, "message_sha256": sha(RESUME.encode())}))
    send_fields = ("--kind", "send", "--target", f"terminal:{reference}", "--payload-sha256", send_digest)
    final_generation = launch_generation + 1 + abrupt_lifecycle
    new_cloud = {**actor(env, CLOUD, final_generation), "HOS_MCP_PROJECT_ROOT": supervisor["cwd"],
                 "HOS_HANDOVER_ARTIFACT_ROOT": str(artifacts)}
    if abrupt_lifecycle:
        attach_worker(env, address, "WORKER STARTED", type_probe=True)
        stale_action = "fixture-stale-steering"
        controller("action-approve", stale_action, *local_pin, *send_fields)

    if proactive:
        handover_reader = {**local, "HOS_MCP_HANDOVER_ONLY": "1"}
        read = ("hos_handover", {"verify": True})
        report_at_launch = body(rpc(handover_reader, read)[0])
        fail_unless(report_at_launch["owner"]["generation"] == launch_generation
                    and report_at_launch["handover"]["checkpoint"] == checkpoint,
                    "proactive native scope did not verify its checkpoint before staging")
    staged = controller(*stage)
    fail_unless(staged["owner"]["state"] == "managed_handback_pending" and same_worker("live")
                and fenced(invoke(local, "hos_send", send_request))
                and fenced(invoke(new_cloud, "hos_send", send_request))
                and invoke(old_cloud, "hos_claim", {})["isError"], "the staged handback did not preserve the worker and fence both actors")
    lifecycle_proof = {}
    if abrupt_lifecycle:
        rebound = launch_generation + 1
        aborted = controller("handback-abort", *common, "--holder", LOCAL, "--approve")
        fail_unless((aborted["owner"]["holder"], aborted["owner"]["generation"], aborted["owner"]["state"]) == (LOCAL, rebound, "active")
                    and fenced(invoke(local, "hos_send", send_request)), "aborted handback did not fence the stale local generation")
        if proactive:
            fail_unless(fenced(rpc(handover_reader, read)[0]) and same_worker("live")
                        and controller("inbox", "--unacked") == initial_inbox,
                        "proactive abort opened read authority before the native rebind or lost the live worker report")
        bound = body(invoke(local, "hos_rebind", {"generation": rebound}))
        fail_unless((bound["terminal"], bound["generation"], bound["core"]) == (supervisor["address"], rebound, core)
                    and native("get", supervisor["address"], "--json")["pid"] == supervisor["pid"],
                    "real native rebind did not preserve the original supervisor terminal and PID")
        rebound_pin = ("--holder", LOCAL, "--generation", str(rebound))
        controller("check", *rebound_pin)
        controller("action-reserve", stale_action, *local_pin, *send_fields, expect=3)
        controller("action-reserve", stale_action, *rebound_pin, *send_fields, expect=4)
        saved = controller("handover-save", *rebound_pin, "--expect-sequence", str(saved["sequence"]), data=json.dumps(checkpoint))
        if proactive:
            report_after_rebind = body(rpc(handover_reader, read)[0])
            fail_unless(report_after_rebind["owner"]["generation"] == rebound
                        and report_after_rebind["handover"]["sequence"] == saved["sequence"]
                        and report_after_rebind["handover"]["checkpoint"] == checkpoint
                        and controller("inbox", "--unacked") == initial_inbox,
                        "companion adapter did not verify the exact current checkpoint after audited native rebind")
        common = ("--attempt", attempt["id"], "--generation", str(rebound),
                  "--checkpoint-sequence", str(saved["sequence"]))
        staged = controller("handback-stage", *common, "--holder", LOCAL, *approval_flags, "--pending", "preserve", "--approve")
        fail_unless(staged["owner"]["state"] == "managed_handback_pending" and same_worker("live"),
                    "restaging after the audited rebind lost the applied worker")
        native("kill", supervisor["address"], "--json")

        def ended_parent():
            parent = native("get", supervisor["address"], "--json")
            return parent if parent["state"] == "finished" else None

        parent_end = wait_for(ended_parent, "the private parent did not disappear during handback")
        fail_unless(parent_end["reason"] == "killed" and same_worker("live")
                    and fenced(invoke(local, "hos_rebind", {"generation": rebound})),
                    "parent loss changed worker identity or allowed the vanished scope to rebind")
        attach_worker(env, address, ATTACH_REPLY)
        fail_unless(same_worker("live"), "reattaching after parent loss changed worker identity")
        lifecycle_proof = {"native_attach_input_and_detach": True, "native_reattach_after_parent_loss": True,
                           "native_local_rebind_generation": rebound, "parent_killed_while_handback_pending": True,
                           "vanished_parent_rebind_fenced": True}
        if proactive:
            fail_unless(fenced(rpc(handover_reader, read)[0]), "retired companion still reads the checkpoint")
            lifecycle_proof["companion_verified_rebound_checkpoint"] = True
            lifecycle_proof["retired_companion_fenced"] = True

    controller("handback-claim", *common, "--holder", CLOUD, expect=2)
    claimed = controller("handback-claim", *common, "--holder", CLOUD, "--approve")
    fail_unless((claimed["owner"]["holder"], claimed["owner"]["generation"]) == (CLOUD, final_generation) and same_worker("live"),
                "the approved cloud claim did not preserve the original live worker")
    progress_ack = ("hos_ack", {"id": initial_inbox[0]["id"]})
    stale, adoption = rpc(old_cloud, progress_ack, ("hos_claim", {}))
    fail_unless(fenced(stale) and body(adoption)["generation"] == final_generation and fenced(invoke(local, "hos_send", send_request)),
                "the old cloud generation or retired local holder could still act")
    snapshot = body(invoke(new_cloud, "hos_handover", {"verify": True}))
    fail_unless(snapshot["handover"]["checkpoint"] == checkpoint and snapshot["handover"]["sequence"] == saved["sequence"]
                and snapshot["verification"]["evidence"]["pending-native-worker"] == {"status": "verified"}
                and body(invoke(new_cloud, "hos_inbox", {"unacked": True})) == initial_inbox,
                "new owner did not receive the exact pending worker evidence and progress report")
    fail_unless(body(rpc(new_cloud, progress_ack)[0]) == {"id": initial_inbox[0]["id"], "acked": True},
                "new cloud owner could not acknowledge the original worker report")

    if not abrupt_lifecycle:
        native("keys", "--json", supervisor["address"], "ctrl+x", "q")
        wait_for(lambda: native("get", supervisor["address"], "--json")["state"] == "finished",
                 "the retired native supervisor did not close normally")
    fail_unless(same_worker("live"), "the approved native worker did not outlive its retired supervisor")
    controller("action-approve", SEND, "--holder", CLOUD, "--generation", str(final_generation), *send_fields)
    delivery = body(invoke(new_cloud, "hos_send", send_request))
    fail_unless(delivery["state"] == "applied" and delivery["delivery"]["submitted"] is True
                and delivery["reference"].startswith(reference + ":turn:"),
                "new cloud owner did not submit the exact approved native continuation")
    wait_for(lambda: same_worker("finished"), "the original worker did not complete after the new owner's delivery")
    end = terminal()
    worker_screen = native("read", address, "--json", "--lines", "0")["text"]
    fail_unless(end["reason"] == "exited" and end["exit_code"] == 0
                and worker_screen.count("WORKER COMPLETED") == 1,
                f"the original worker did not consume the continuation exactly once: {end.get('exit_code')}, {worker_screen[-500:]!r}")
    final_inbox = controller("inbox", "--unacked")
    fail_unless(len(final_inbox) == 1 and final_inbox[0]["worker"] == NAME and final_inbox[0]["body"] == RESULT
                and final_inbox[0]["generation"] == final_generation, "the same native worker did not report to the new generation")
    if abrupt_lifecycle:
        fail_unless(final_inbox[0]["id"] == RECOVERED_REPORT and worker_screen.count("WORKER REPORT DURABLE") == 1
                    and worker_screen.count(ATTACH_REPLY) == 1,
                    "production hos report did not preserve the result after parent loss")
        lifecycle_proof["durable_hos_report_after_parent_loss"] = True
    controller("ack", final_inbox[0]["id"], *local_pin, expect=3)
    fail_unless(body(invoke(new_cloud, "hos_ack", {"id": final_inbox[0]["id"]}))["acked"] is True,
                "the continued worker report did not acknowledge under the active generation")
    fail_unless(controller("action-status", SPAWN) == applied and controller("inbox", "--unacked") == []
                and body(invoke(new_cloud, "hos_send", send_request)) == delivery,
                "the durable receipt or exactly-once continuation was not preserved")
    durable = controller("inbox")
    fail_unless([(row["id"], row["generation"], row["acked_by"], row["acked_generation"]) for row in durable] ==
                [(initial_inbox[0]["id"], launch_generation, CLOUD, final_generation),
                 (final_inbox[0]["id"], final_generation, CLOUD, final_generation)],
                "durable report acknowledgments changed across the final controller restart")
    fail_unless(sp.check_output(["git", "-C", worker, "rev-parse", "HEAD"], env=env, text=True, timeout=5).strip() == head
                and not sp.check_output(["git", "-C", worker, "status", "--porcelain", "--untracked-files=all"],
                                        env=env, text=True, timeout=5).strip(), "the native worker changed its checkout")
    return {"reserved_native_dispatch_blocked_handback": True, "same_worker_live_at_stage_and_claim": True,
            "worker_outlived_retired_supervisor": True, "native_worker_reference": reference,
            "checkpoint_sequence": saved["sequence"], "claimed_generation": final_generation,
            "new_owner_native_send_submitted_once": True, "worker_finished_normally": True,
            "worker_authored_report_generations": [launch_generation, final_generation], "both_reports_acked_by_new_owner": True,
            "old_holder_fenced": True, "worker_checkout_unchanged": True, "scripted_interactive_worker": True, **lifecycle_proof}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--abrupt-lifecycle", action="store_true", help="exercise real attach, audited rebind and abrupt parent loss")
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
                       "--outside-netns", os.readlink("/proc/self/ns/net"),
                       *(["--abrupt-lifecycle"] if args.abrupt_lifecycle else [])], timeout=75).returncode
    result = probe(args, before_activation=lambda *parameters: setup(*parameters, abrupt_lifecycle=args.abrupt_lifecycle),
                   after_activation=lambda *parameters: verify_running(*parameters, abrupt_lifecycle=args.abrupt_lifecycle),
                   evidence_key="running_worker_handback")
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] and "running_worker_handback" in result else 1


if __name__ == "__main__":
    sys.exit(main())
