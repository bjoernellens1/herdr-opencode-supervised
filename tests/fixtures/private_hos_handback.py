#!/usr/bin/env python3
"""Verify one approved cloud handback in private Herdr without inference or cloud credentials."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from private_hos_activation import CLOUD, LOCAL, PROJECT, SCRIPTS, probe
from private_hos_recovery import fail_unless


def rpc(env, *calls):
    requests = [{"jsonrpc": "2.0", "id": number, "method": "tools/call",
                 "params": {"name": name, "arguments": args}}
                for number, (name, args) in enumerate(calls, 1)]
    process = subprocess.run([sys.executable, str(SCRIPTS / "hos-mcp")], env=env, capture_output=True,
                             input="".join(json.dumps(request) + "\n" for request in requests),
                             text=True, check=True, timeout=15)
    replies = list(map(json.loads, process.stdout.splitlines()))
    fail_unless([reply["id"] for reply in replies] == [request["id"] for request in requests],
                "adapter did not return every requested receipt")
    return [reply["result"] for reply in replies]


def body(reply):
    fail_unless(not reply["isError"], reply["content"][0]["text"])
    return json.loads(reply["content"][0]["text"])


def fenced(reply):
    return reply["isError"] and "FENCED:" in reply["content"][0]["text"]


def save_checkpoint(root, terminal, env, controller, local_pin):
    artifacts = root / "artifacts"
    artifacts.mkdir()
    plan = artifacts / "PLAN.md"
    plan.write_text("# Synthetic handback\n\n- [ ] Verify checkpoint continuity\n")
    native = artifacts / "native-terminal.json"
    native.write_text(json.dumps({key: terminal[key] for key in ("address", "labels", "status", "reported")}))
    revision = subprocess.check_output(["git", "-C", terminal["cwd"], "rev-parse", "HEAD"],
                                       env=env, text=True, timeout=8).strip()
    task = "verify-checkpoint"
    checkpoint = {"repository": "fixture/hos", "revision": revision,
                  "plan": {"path": plan.name, "sha256": hashlib.sha256(plan.read_bytes()).hexdigest()},
                  "tasks": [{"id": task, "title": "Verify continuation", "state": "active",
                             "acceptance": ["Confirm the original acknowledgment and pending decision."]}],
                  "assignments": [{"name": LOCAL, "task": task, "source": "opencode", "session": None}],
                  "pending_decisions": [{"id": "next-check", "task": task, "question": "Approve the follow-up check?"}],
                  "evidence": [{"id": "native-readiness", "task": task, "kind": "artifact", "source": "host",
                                "path": native.name, "sha256": hashlib.sha256(native.read_bytes()).hexdigest(),
                                "session": None}]}
    saved = controller("handover-save", *local_pin, "--expect-sequence", "0", data=json.dumps(checkpoint))
    return checkpoint, saved, artifacts


def handback(root, _worker, env, native, controller, attempt, *, continued_checkpoint=None, pending_report=None):
    terminal = native("get", attempt["terminal"], "--json")
    core = native("server", "status", "--json")["core"]["id"]
    local_generation = str(attempt["generation"])
    next_generation = attempt["generation"] + 1
    local_pin = ("--holder", LOCAL, "--generation", local_generation)
    acknowledged, pending = "fixture-acknowledged", "fixture-pending"
    if continued_checkpoint is None:
        checkpoint, saved, artifacts = save_checkpoint(root, terminal, env, controller, local_pin)
        pending_body = "Follow-up requires review."
    else:
        checkpoint, saved, artifacts, sealed_receipt_sha256 = continued_checkpoint
        pending_body = f"Follow-up requires review of native continuation artifact {sealed_receipt_sha256}."
    controller("report", "--id", acknowledged, "--worker", "fixture-worker", "--text", "First check verified.")
    if pending_report is not None:
        pending, pending_body = pending_report["id"], pending_report["body"]
        fail_unless(pending != acknowledged, "the native worker report must have a distinct durable identity")
    else:
        controller("report", "--id", pending, "--worker", "fixture-worker", "--text", pending_body)
    controller("ack", acknowledged, *local_pin)
    pending_before = controller("inbox", "--unacked")
    fail_unless(len(pending_before) == 1 and (pending_before[0]["id"], pending_before[0]["body"],
                                            pending_before[0]["generation"]) == (pending, pending_body, attempt["generation"]),
                "the local generation did not leave the exact pending report")
    if pending_report is not None:
        fail_unless(pending_before == [pending_report], "the scoped worker's durable report was changed or lost")
    before = controller("handover-context", "--artifact-root", str(artifacts))
    fail_unless(before["handover"]["checkpoint"] == checkpoint
                and before["verification"] == {"plan": {"status": "verified"},
                                               "evidence": {item["id"]: {"status": "verified"}
                                                            for item in checkpoint["evidence"]}},
                "the checkpoint or its pinned evidence did not verify")

    recovery = controller("signal", "--source", attempt["source"], "--kind", "quota_recovered",
                          "--dedupe", "fixture-recovery", "--expect-exhausted", str(attempt["signal_id"]))
    common = ("--attempt", attempt["id"], "--generation", local_generation,
              "--checkpoint-sequence", str(saved["sequence"]))
    stale_action = "fixture-old-cancel-approval"
    cancel = ("hos_cancel", {"action_id": stale_action, "spawn_action_id": "undelivered-spawn"})
    action = (stale_action, *local_pin, "--kind", "cancel", "--target",
              f"terminal:{core}:{terminal['address']}", "--payload-sha256", "a" * 64)
    controller("action-approve", *action)
    local = {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": LOCAL,
             "HOS_SUPERVISOR_GEN": local_generation, "HOS_MCP_LOCAL_SUPERVISOR": "1",
             "HC_TERMINAL_ID": terminal["address"], "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"]}
    cloud = {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": CLOUD,
             "HOS_SUPERVISOR_GEN": "1", "HOS_HANDOVER_ARTIFACT_ROOT": str(artifacts)}
    local_reader = {**local, "HOS_MCP_HANDOVER_ONLY": "1"}
    read_checkpoint = ("hos_handover", {"verify": True})
    if continued_checkpoint is not None:
        fail_unless(body(rpc(local_reader, read_checkpoint)[0]) == before,
                    "the active native local scope did not verify its updated checkpoint")
    stage = ("handback-stage", *common, "--holder", LOCAL, "--recovery-signal", str(recovery["id"]),
             "--pending", "preserve")
    def check_local_fenced():
        if continued_checkpoint is None:
            fail_unless(fenced(rpc(local, cancel)[0]), "the old scoped adapter could still dispatch its approval")
        else:
            # This native model turn has only the verified read tool. Check its
            # fence and the same generation's direct ledger reservation fence.
            fail_unless(fenced(rpc(local_reader, read_checkpoint)[0]), "the retired native scope could still read")
            controller("action-reserve", *action, expect=3)

    controller(*stage, expect=2)
    if continued_checkpoint is not None:
        previous_stage = list(stage)
        previous_stage[previous_stage.index("--checkpoint-sequence") + 1] = str(saved["sequence"] - 1)
        controller(*previous_stage, "--approve", expect=4)
    staged = controller(*stage, "--approve")
    fail_unless(staged["owner"]["state"] == "managed_handback_pending" and staged["owner"]["pending_holder"] == CLOUD,
                "approved staging did not freeze ownership for the original cloud holder")
    controller("check", *local_pin, expect=3)
    controller("check", "--holder", CLOUD, "--generation", str(next_generation), expect=3)
    check_local_fenced()
    fail_unless(rpc(cloud, ("hos_claim", {}))[0]["isError"], "the cloud adapter bypassed the staged handback fence")
    controller("handback-claim", *common, "--holder", "codex:other", "--approve", expect=3)
    controller("handback-claim", *common, "--holder", CLOUD, expect=2)
    claimed = controller("handback-claim", *common, "--holder", CLOUD, "--approve")
    fail_unless((claimed["owner"]["holder"], claimed["owner"]["generation"], claimed["owner"]["state"])
                == (CLOUD, next_generation, "active"), "approved cloud claim did not grant the next generation")
    fail_unless(controller("handback-claim", *common, "--holder", CLOUD, "--approve") == claimed,
                "claim retry changed the recorded owner or checkpoint")

    ack = ("hos_ack", {"id": pending})
    stale_ack, adopted, context, unacked, fresh_ack = rpc(cloud, ack, ("hos_claim", {}),
                                                       ("hos_handover", {"verify": True}),
                                                       ("hos_inbox", {"unacked": True}), ack)
    fail_unless(fenced(stale_ack) and body(adopted)["generation"] == next_generation,
                "the restarted cloud adapter did not require explicit generation adoption")
    received = body(context)
    fail_unless(received["handover"] == before["handover"] and received["verification"] == before["verification"]
                and received["reports"] == before["reports"], "checkpoint or report metadata changed across claim")
    fail_unless(body(unacked) == pending_before and body(fresh_ack) == {"id": pending, "acked": True}
                and controller("inbox", "--unacked") == [],
                "the new cloud generation could not continue the unacknowledged report")
    after = {row["id"]: row for row in controller("inbox")}
    fail_unless((after[acknowledged]["acked_by"], after[acknowledged]["acked_generation"]) == (LOCAL, attempt["generation"])
                and (after[pending]["acked_by"], after[pending]["acked_generation"]) == (CLOUD, next_generation),
                "durable acknowledgments were not preserved across holders")

    controller("check", *local_pin, expect=3)
    check_local_fenced()
    fail_unless(controller("action-status", stale_action)["state"] == "approved",
                "the old generation's approval changed despite the fence")
    live = native("get", terminal["address"], "--json")
    fail_unless(live["state"] == "live" and all(live[key] == terminal[key] for key in ("address", "pid", "argv", "labels"))
                and native("server", "status", "--json")["core"]["id"] == core,
                "the still-live supervisor terminal changed during handback")
    return {"checkpoint_sequence": saved["sequence"], "checkpoint_revision": checkpoint["revision"],
            "artifacts_verified": True, "recovery_signal": recovery["id"], "recovery_source": "synthetic_private_signal",
            "cloud_resume_mode": "private_mcp_fixture", "original_cloud_holder": CLOUD,
            "pending_report_sha256": hashlib.sha256(pending_body.encode()).hexdigest(),
            **({"scoped_worker_report_id": pending} if pending_report is not None else {}),
            **({"native_continuation_artifact_sha256": sealed_receipt_sha256, "old_checkpoint_stage_refused": True,
                "native_checkpoint_tool_fenced": True}
               if continued_checkpoint is not None else {}),
            "claimed_generation": next_generation, "both_fenced_while_staged": True,
            "cloud_adapter_adopted_generation": True, "local_ack_preserved": True, "cloud_ack_committed": True,
            "stale_local_approval_fenced": True, "same_local_terminal_still_live": True}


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
    result = probe(args, after_activation=handback, evidence_key="handback")
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] and "handback" in result else 1


if __name__ == "__main__":
    sys.exit(main())
