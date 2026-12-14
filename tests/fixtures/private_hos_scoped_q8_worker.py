"""Verify one operator-approved native shared worker during a managed Q8 trial."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess as sp
import time
from types import SimpleNamespace
import uuid

from private_hos_activation import LOCAL, PROJECT, load_launcher
from native_opencode_readiness import marker_ready
from private_hos_continuation import contains_json_object
from private_hos_handback import body, rpc
from private_hos_recovery import fail_unless


SPAWN_TOOL = "hos-scope_hos_spawn"
PARENT_REPLY = "Approved native shared tester dispatched."


def seal(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def worker_payload(worktree, common, request):
    return {**{key: value for key, value in request.items() if key != "action_id"},
            "cwd": str(worktree), "git_common_dir": str(common), "mode": "shared-gpu-q8"}


def native_export(opencode, checkout, env):
    def command(*args):
        return json.loads(sp.check_output([opencode, "session", *args, "--standalone"],
                                          cwd=checkout, env=env, timeout=20))

    sid, = [entry["id"] for entry in command("list", "--format", "json") if entry.get("directory") == str(checkout)]
    return sid, command("export", sid)


def done_report(head, marker):
    return f"DONE\nMarker: {marker}\nChanged files: none\nCommands: git rev-parse HEAD -> {head}\nRisks: none"


def verify_worker_export(snapshot, sid, worktree, task, head, marker):
    info, messages = snapshot["info"], snapshot["messages"]
    fail_unless(info["id"] == sid and info["location"]["directory"] == str(worktree)
                and info["outcome"] == "succeeded",
                "expected one successful native worker turn in the approved checkout")
    fail_unless([row["type"] for row in messages] == ["user", "assistant", "assistant", "idle"]
                and messages[-1]["outcome"] == "succeeded",
                "expected one checkout-tool step and one final native worker response")
    user, check, answer, _ = messages
    fail_unless(user["text"].rstrip().endswith(task)
                and all(row["agent"] == "hos-tester" and row["model"]["providerID"] == "hos-gpu"
                        and row["model"]["id"] == "worker" and type(row["time"].get("completed")) is int
                        for row in (check, answer)),
                "the native worker prompt, identity or completion differed")
    tools = [part for part in check["content"] if part["type"] == "tool"]
    fail_unless(check["rawFinish"] == "tool_calls" and len(tools) == 1 and tools[0]["name"] == "shell"
                and all(part["type"] in {"reasoning", "tool"} for part in check["content"]),
                "expected exactly one native shell tool and no other work")
    state = tools[0]["state"]
    params, metadata = state["input"], state.get("metadata") or {}
    fail_unless(state["status"] == "completed" and params.get("command") == "git rev-parse HEAD"
                and params.get("workdir", str(worktree)) == str(worktree) and params.get("background", False) is False,
                "the native shell tool did not run the exact foreground checkout check")
    output = state["content"]
    fail_unless(metadata.get("status") == "completed" and type(metadata.get("exit")) is int and metadata["exit"] == 0
                and metadata.get("truncated") is False and len(output) == 1 and output[0]["type"] == "text"
                and output[0]["text"].strip() == head,
                "the completed shell result did not prove the approved full HEAD")
    visible = "".join(part["text"] for part in answer["content"] if part["type"] == "text").strip()
    fail_unless(answer["rawFinish"] == "stop" and all(part["type"] in {"reasoning", "text"} for part in answer["content"])
                and visible == done_report(head, marker), "worker's visible DONE report did not match the approval")
    return visible


def worker_report(controller, name, generation, action, reference, marker, visible, *, project=PROJECT):
    receipt = {"origin": "fixture-verifier", "worker": name, "action_id": action, "native_reference": reference,
               "visible_marker_sha256": seal(marker.encode()), "visible_report_sha256": seal(visible.encode())}
    text = json_bytes(receipt).decode()
    producer = f"verified-native:{reference}"
    report_id = seal(json_bytes(["hos-report-v1", project, ["producer", producer], text]))[:32]
    command = ("report", "--worker", "fixture-verifier", "--producer", producer, "--text", text)
    fail_unless(controller(*command) == {"id": report_id, "duplicate": False}
                and controller(*command) == {"id": report_id, "duplicate": True},
                "the verified worker report did not commit and replay idempotently")
    unacked = controller("inbox", "--unacked")
    fail_unless(len(unacked) == 1 and all(unacked[0].get(key) == value for key, value in
                {"id": report_id, "project": project, "worker": "fixture-verifier", "body": text,
                 "generation": generation, "acked_by": None}.items()),
                "the exact verified worker report is not pending under the active generation")
    return unacked[0]


def spawn_prompt(request):
    return (f"Call exactly one already approved {SPAWN_TOOL} with the following exact JSON arguments. "
            f"Do not inspect files or call other tools. After the tool succeeds, say exactly {PARENT_REPLY}\n"
            + json_bytes(request).decode())


def verify_parent_spawn(snapshot, sid, checkout, prompt, request, grant):
    info, messages = snapshot["info"], snapshot["messages"]
    fail_unless(info["id"] == sid and info["location"]["directory"] == str(checkout)
                and info["outcome"] == "succeeded"
                and [row["type"] for row in messages] == ["user", "assistant", "assistant", "idle"]
                and messages[-1]["outcome"] == "succeeded",
                "expected one successful native supervisor Spawn turn")
    user, spawn, answer, _ = messages
    fail_unless(user["text"].rstrip() == prompt
                and all(row["agent"] == "hos-local-supervisor" and row["model"]["providerID"] == "hos-gpu"
                        and row["model"]["id"] == "worker" and type(row["time"].get("completed")) is int
                        for row in (spawn, answer)),
                "the exact native supervisor prompt, model or completion differed")
    tools = [part for part in spawn["content"] if part["type"] == "tool"]
    fail_unless(spawn["rawFinish"] == "tool_calls" and len(tools) == 1 and tools[0]["name"] == SPAWN_TOOL
                and all(part["type"] in {"reasoning", "tool"} for part in spawn["content"]),
                "expected exactly one native supervisor Spawn tool call")
    state = tools[0]["state"]
    fail_unless(state["status"] == "completed" and json_bytes(state["input"]) == json_bytes(request)
                and contains_json_object(state.get("content"), grant),
                "native supervisor Spawn did not return the exact applied action")
    visible = "".join(part["text"] for part in answer["content"] if part["type"] == "text").strip()
    fail_unless(answer["rawFinish"] == "stop" and all(part["type"] in {"reasoning", "text"} for part in answer["content"])
                and visible == PARENT_REPLY, "native supervisor did not finish its exact Spawn receipt")


def run_scoped_worker(args, lane, worktree, env, run, native, controller, attempt, supervisor, core, *, native_parent=False):
    gpu_epoch, gateway = lane.epoch, lane.gateway

    def verify_owner():
        nonlocal gpu_epoch
        running = lane.verify_running()
        if running and gpu_epoch is None and native_parent:
            gpu_epoch = lane.epoch
        if native_parent:
            lane.verify_single_slot()
        fail_unless(running and lane.epoch == gpu_epoch and lane.gateway == gateway,
                    "the approved worker did not stay on the supervisor's owned GPU invocation")

    if not native_parent:
        verify_owner()
    fail_unless(not lane.hos["shared_active"]("gpu"), "the worker arm needs a free shared registry")
    head = run("git", "-C", worktree, "rev-parse", "--verify", "HEAD").strip()
    common = Path(run("git", "-C", worktree, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    common = common.resolve(strict=True)
    fail_unless(not run("git", "-C", worktree, "status", "--porcelain", "--untracked-files=all").strip(),
                "the worker checkout must be clean")
    word = uuid.uuid4().hex[:8]
    marker, name, action = f"HOS-SHARED-WORKER-{word.upper()}", f"q8-tester-{word}", f"fixture-q8-spawn-{word}"
    filler = "" if native_parent else "".join(f"Archive entry {index:03d} is synthetic padding.\n" for index in range(160)) + "\n"
    task = (f"{filler}Run exactly one foreground shell command, git rev-parse HEAD, in the assigned worktree. "
            f"The approved full HEAD is {head}. Use no other tools and do not change files. "
            "If the command fails or the HEAD differs, report BLOCKED. If it matches, return exactly the following "
            f"five plain-text lines without Markdown:\n{done_report(head, marker)}")
    request = {"action_id": action, "role": "tester", "name": name, "task": task, "expected_head": head}
    payload = worker_payload(worktree, common, request)
    digest = seal(json_bytes(payload))
    worker_id = seal(os.fsencode(worktree))
    target = f"worktree:{core}:{worker_id}"
    generation = attempt["generation"]
    pin = ("--holder", LOCAL, "--generation", str(generation))
    controller("action-approve", action, *pin, "--kind", "spawn", "--target", target, "--payload-sha256", digest)
    local = {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": LOCAL,
             "HOS_SUPERVISOR_GEN": str(generation), "HOS_MCP_LOCAL_SUPERVISOR": "1",
             "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"], "HC_TERMINAL_ID": supervisor["address"]}
    call = ("hos_spawn", request)
    deadline = time.monotonic() + args.turn_seconds
    if native_parent:
        prompt = spawn_prompt(request)
        sent = native("send", "--if", "idle", "--", supervisor["address"], prompt)
        fail_unless(sent.get("started") is True and sent.get("turn") == 0, "native supervisor Spawn did not start its sole turn")
        while time.monotonic() < deadline:
            grant = controller("action-status", action)
            if grant["state"] == "applied":
                break
            fail_unless(grant["state"] in {"approved", "reserved"}, "native supervisor did not apply the approved Spawn")
            time.sleep(.04)
        else:
            raise RuntimeError("native supervisor did not dispatch the approved Spawn before the deadline")
    else:
        grant = body(rpc(local, call)[0])
    expected_grant = {"id": action, "project": PROJECT, "holder": LOCAL, "generation": generation,
                      "kind": "spawn", "target": target, "payload_sha256": digest, "state": "applied"}
    fail_unless(all(grant.get(key) == value for key, value in expected_grant.items())
                and isinstance(grant.get("reference"), str) and re.fullmatch(f"{core}:t[0-9a-z]+", grant["reference"]),
                "the scoped adapter did not apply exactly the approved native worker action")
    reference = grant["reference"]
    address = reference.split(":")[1]
    labels = {"hos-project": PROJECT, "hos-action": action, "hos-worktree": worker_id}
    worker_request = dict(payload, project=PROJECT, holder=LOCAL, generation=generation, core=core,
                          action_id=action, parent=supervisor["address"], activation_id=attempt["id"])
    live_registration = False
    while time.monotonic() < deadline:
        verify_owner()
        row = native("get", address)
        argv = row["argv"]
        fail_unless(row["address"] == address and row["cwd"] == str(worktree) and row["name"] == name
                    and row["labels"] == labels and row["parent"] == supervisor["address"]
                    and len(argv) >= 2 and argv[-2] == "_managed-worker" and argv[-1].startswith("--request=")
                    and json.loads(argv[-1].removeprefix("--request=")) == worker_request,
                    "native terminal diverged from its exact approved shared-GPU action")
        entries = [item for item in lane.hos["shared_registry"]() if item["backend"] == "gpu"]
        for item in entries:
            fail_unless(item["name"] == name and item["pid"] == row["pid"] and item["model"] == "worker"
                        and item["start"] == lane.hos["proc_start"](row["pid"]),
                        "shared registry did not belong to the exact approved worker")
        live_registration |= bool(entries)
        if row["state"] == "finished":
            fail_unless(row["reason"] == "exited" and row["exit_code"] == 0 and not entries and live_registration,
                        "the exact native worker did not finish and release its verified shared registration")
            break
        fail_unless(row["state"] == "live", "the approved native worker became unobservable")
        time.sleep(.10)
    else:
        current = native("get", address)
        if (native("server", "status")["core"]["id"] == core and current["state"] == "live"
                and all(current[key] == row[key] for key in ("address", "pid", "argv", "labels", "cwd"))):
            native("keys", address, "ctrl+c")
        raise RuntimeError("approved shared worker did not complete before the benchmark deadline")
    parent_proof = {}
    if native_parent:
        while time.monotonic() < deadline:
            verify_owner()
            parent = native("get", supervisor["address"])
            if marker_ready(parent):
                break
            time.sleep(.05)
        else:
            raise RuntimeError("native supervisor did not finish its Spawn turn before the deadline")
        parent_checkout = Path(supervisor["cwd"])
        parent_sid, parent_export = native_export(args.opencode, parent_checkout, env)
        verify_parent_spawn(parent_export, parent_sid, parent_checkout, prompt, request, grant)
        parent_proof = {"native_supervisor_spawn_verified": True, "native_supervisor_turn": sent["turn"],
                        "native_supervisor_session_sha256": seal(parent_sid.encode())}
    sid, snapshot = native_export(args.opencode, worktree, env)
    visible = verify_worker_export(snapshot, sid, worktree, task, head, marker)
    fail_unless(run("git", "-C", worktree, "rev-parse", "--verify", "HEAD").strip() == head
                and not run("git", "-C", worktree, "status", "--porcelain", "--untracked-files=all").strip(),
                "the read-only worker changed the approved checkout")
    fail_unless(controller("action-status", action) == grant and body(rpc(local, call)[0]) == grant
                and [entry["address"] for entry in native("ls", "--all", "--label", f"hos-action={action}")["terminals"]]
                    == [address],
                "the approved native spawn receipt did not survive a fresh adapter retry exactly once")
    still_live = native("get", supervisor["address"])
    fail_unless(native("server", "status")["core"]["id"] == core and still_live["state"] == "live"
                and all(still_live[key] == supervisor[key] for key in ("pid", "argv", "labels", "cwd"))
                and load_launcher().owns_agent_slot(SimpleNamespace(STATE=lane.hos["STATE"]),
                                                     "gpu", supervisor["pid"]),
                "the original native supervisor changed or lost its agent lease during delegated work")
    verify_owner()
    report = worker_report(controller, name, generation, action, reference, marker, visible)
    return ({"action_id": action, "action_payload_sha256": digest, "native_worker_reference": reference,
             "native_session_sha256": seal(sid.encode()), "native_marker_sha256": seal(marker.encode()),
             "native_worker_report_sha256": seal(visible.encode()), "worker_head_verified": True,
             "durable_spawn_state": "applied", "spawn_replay_kept_one_terminal": True,
             "shared_registration_seen_and_released": True, "same_managed_gateway_gpu_invocations": True,
             "report_id": report["id"], "report_origin": "fixture-verifier", "report_sha256": seal(report["body"].encode()),
             **parent_proof},
            report)
