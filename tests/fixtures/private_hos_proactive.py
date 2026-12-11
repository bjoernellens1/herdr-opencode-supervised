#!/usr/bin/env python3
"""Verify native F8 bootstrap and proactive transfer in a disposable HOS project."""

import argparse
import contextlib
import hashlib
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

from native_opencode_readiness import fixture_env, marker_ready
from private_hos_activation import SCRIPTS, StaticGateway, load_launcher
from private_hos_handback import body, fenced, rpc
from private_hos_recovery import fail_unless


PROJECT, LOCAL, CLOUD = "hos-private-f8", "local-qwen4", "claude:private-f8"


def probe(args, policy):
    with tempfile.TemporaryDirectory(prefix="hos-private-f8-") as temp, contextlib.ExitStack() as cleanup:
        root = Path(temp)
        gateway = cleanup.enter_context(ThreadingHTTPServer(("127.0.0.1", 18090), StaticGateway))
        gateway.posts = []
        worker = threading.Thread(target=gateway.serve_forever, kwargs={"poll_interval": .02})
        worker.start()
        cleanup.callback(worker.join)
        cleanup.callback(gateway.shutdown)
        env = fixture_env(root, gateway.server_port)
        del env["OPENCODE_CONFIG_CONTENT"]  # Exercise the actual HOS role overlay.
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "opencode").symlink_to(args.opencode)
        env.update(PATH=f"{bin_dir}:{env['PATH']}", HOS_HC=args.hc, HOS_SUPERVISOR_POLICY=policy,
                   HOS_SUPERVISOR_STATE_DIR=str(root / "supervisor"), HOS_HOST_ENV=str(root / "host.env"))
        (root / "host.env").write_text("HOS_GPU_QUANTIZATION=q8\nHOS_FAILOVER_GPU_QUALIFIED=1\n")
        repo, checkout = root / "repo", root / "worktree"
        repo.mkdir()

        def run(exe, *argv, expect=0, data=None):
            result = subprocess.run([exe, *argv], env=env, cwd=repo, input=data,
                                    capture_output=True, text=True, timeout=15)
            if result.returncode != expect:
                raise RuntimeError(f"private command {Path(exe).name} {argv[0]} returned {result.returncode}: "
                                   f"{result.stderr.strip()[:500]}")
            return result.stdout

        def native(*argv):
            return json.loads(run(args.hc, *argv, "--json"))

        def controller(command, *argv, expect=0, data=None):
            raw = run(sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, command, *argv,
                      expect=expect, data=data)
            return json.loads(raw) if raw else None

        run("git", "init", "-q")
        run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "F8 fixture")
        revision = run("git", "rev-parse", "HEAD").strip()
        run("git", "worktree", "add", "--detach", str(checkout))
        native("server", "start")
        fail_unless(Path(env["HC_SOCKET"]).is_socket(), "private native core did not bind")
        cleanup.callback(native, "server", "stop")
        core = native("server", "status")["core"]["id"]
        bootstrap = ["--project", PROJECT, "bootstrap", "--request-id", "approved-local-start", "--generation", "0",
                     "--local-holder", LOCAL, "--worktree", str(checkout), "--revision", revision, "--backend", "gpu",
                     "--profile", "q8", "--approve", "--wait", "12"]
        with patch.dict(os.environ, env, clear=True):
            launcher = load_launcher()
            hos = launcher.load_hos()
            hos.mem_available_gib = lambda: 100.0  # Synthetic capacity; private namespace has no hardware.
            launcher.load_hos = lambda: hos
            with contextlib.redirect_stdout(io.StringIO()) as out:
                fail_unless(launcher.main(bootstrap) == 0, "private bootstrap launcher failed")
            attempt = json.loads(out.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as out:
                fail_unless(launcher.main(bootstrap) == 0, "private bootstrap retry failed")
            repeated = json.loads(out.getvalue())
        fail_unless((attempt.get("trigger"), attempt.get("state"), attempt.get("generation"), attempt.get("revision"),
                     attempt.get("worktree"), attempt.get("backend"), attempt.get("profile")) ==
                    ("bootstrap", "active", 1, revision, str(checkout), "gpu", "q8"), "native bootstrap did not commit G1")
        terminal = attempt["terminal"]
        row = native("get", terminal)
        fail_unless(repeated.get("status") == "already_attempted" and repeated["attempt"]["id"] == attempt["id"]
                    and row["labels"].get("hos-activation") == attempt["id"] and row["cwd"] == str(checkout)
                    and marker_ready(row) and row["status"]["state"] == "idle"
                    and launcher.owns_agent_slot(hos, "gpu", row["pid"]), "native candidate or approval retry failed attestation")
        controller("check", "--holder", LOCAL, "--generation", "1")
        controller("check", "--holder", LOCAL, "--generation", "0", expect=3)
        outcome = transfer(policy, checkout, revision, terminal, attempt, env, controller)
        final = native("get", terminal)
        journal = [entry["event"] for entry in controller("journal")]
        fail_unless(controller("signals") == [] and journal.count("bootstrap_reserved") == 1
                    and journal.count("bootstrap_active") == 1 and not gateway.posts
                    and final["state"] == "live" and all(final[key] == row[key] for key in ("pid", "argv", "labels"))
                    and native("server", "status")["core"]["id"] == core, "private native bootstrap evidence changed")
        transfers = 1 if policy == "local-first" else 0
        fail_unless(all(journal.count(f"proactive_handback_{event}") == transfers for event in ("staged", "claimed")),
                    "the native bootstrap did not produce the expected proactive transition history")
        return {"policy": policy, "hc": run(args.hc, "-V").strip(), "opencode": run(args.opencode, "--version").strip(),
                "native_bootstrap_generation": 1, "native_scope_verified": True,
                "bootstrap_retry_same_attempt": True, "same_native_terminal": True, "quota_signals": 0,
                "inference_requests": 0, **outcome}


def transfer(policy, checkout, revision, terminal, attempt, env, controller):
    plan, evidence = checkout / "PLAN.md", checkout / "review.txt"
    plan.write_text("# F8 fixture\n\n- [ ] Review the pending synthetic report.\n")
    evidence.write_text("This review is approved for the pinned disposable project.\n")
    checkpoint = {"repository": "fixture/hos", "revision": revision,
                  "plan": {"path": plan.name, "sha256": hashlib.sha256(plan.read_bytes()).hexdigest()},
                  "tasks": [{"id": "review", "title": "Review the pending report", "state": "active",
                             "acceptance": ["Preserve the report for the approved next holder."]}],
                  "assignments": [], "pending_decisions": [],
                  "evidence": [{"id": "approval", "task": "review", "kind": "artifact", "source": "host",
                                "path": evidence.name, "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                                "session": None}]}
    pending = "fixture-proactive-pending"
    controller("report", "--id", pending, "--worker", "fixture-review", "--text", "Pending synthetic review.")
    saved = controller("handover-save", "--holder", LOCAL, "--generation", "1", "--expect-sequence", "0",
                       data=json.dumps(checkpoint))
    expected = controller("handover-context", "--artifact-root", str(checkout))
    reports = controller("inbox", "--unacked")
    local = {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": LOCAL, "HOS_SUPERVISOR_GEN": "1",
             "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"], "HC_TERMINAL_ID": terminal,
             "HOS_MCP_LOCAL_SUPERVISOR": "1", "HOS_MCP_HANDOVER_ONLY": "1"}
    cloud = {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": CLOUD, "HOS_SUPERVISOR_GEN": "1",
             "HOS_HANDOVER_ARTIFACT_ROOT": str(checkout)}
    read = ("hos_handover", {"verify": True})
    fail_unless(saved == {"sequence": 1, "holder": LOCAL, "generation": 1}
                and expected["handover"]["checkpoint"] == checkpoint
                and expected["verification"] == {"plan": {"status": "verified"}, "evidence": {"approval": {"status": "verified"}}}
                and body(rpc(local, read)[0]) == expected
                and [row["id"] for row in reports] == [pending], "local G1 did not read the pinned verified checkpoint")
    common = ("--attempt", attempt["id"], "--generation", "1", "--checkpoint-sequence", "1")
    stage = ("handback-stage", *common, "--holder", LOCAL, "--cloud-holder", CLOUD, "--pending", "preserve")
    claim = ("handback-claim", *common, "--holder", CLOUD)
    controller(*stage, expect=2)
    if policy == "local-only":
        controller(*stage, "--approve", expect=2)
        controller(*claim, "--approve", expect=2)
        controller("check", "--holder", LOCAL, "--generation", "1")
        fail_unless(body(rpc(local, read)[0]) == expected and controller("inbox", "--unacked") == reports,
                    "local-only did not preserve the local checkpoint and report")
        return {"cloud_escalation_refused": True, "final_holder": LOCAL, "final_generation": 1,
                "pending_report_preserved": True}

    staged = controller(*stage, "--approve")
    fail_unless(staged["owner"]["state"] == "managed_handback_pending" and staged["owner"]["pending_holder"] == CLOUD
                and staged["handback"]["trigger"] == "bootstrap" and "recovery_id" not in staged["handback"],
                "exact proactive handback was not staged")
    controller("check", "--holder", LOCAL, "--generation", "1", expect=3)
    controller("check", "--holder", CLOUD, "--generation", "2", expect=3)
    fail_unless(fenced(rpc(local, read)[0]) and rpc(cloud, ("hos_claim", {}))[0]["isError"],
                "a private adapter bypassed the staged fence")
    controller(*claim, expect=2)
    controller("handback-claim", *common, "--holder", "claude:other", "--approve", expect=3)
    result = controller(*claim, "--approve")
    fail_unless(controller(*claim, "--approve") == result
                and (result["owner"]["holder"], result["owner"]["generation"], result["owner"]["state"]) == (CLOUD, 2, "active"),
                "the approved cloud holder did not claim G2 exactly once")
    acknowledge = ("hos_ack", {"id": pending})
    stale, adopted, received, inbox, ack = rpc(cloud, acknowledge, ("hos_claim", {}), read,
                                               ("hos_inbox", {"unacked": True}), acknowledge)
    recovered = body(received)
    fail_unless(fenced(stale) and body(adopted)["generation"] == 2 and body(inbox) == reports
                and all(recovered[key] == expected[key] for key in ("handover", "verification", "reports"))
                and body(ack) == {"id": pending, "acked": True} and fenced(rpc(local, read)[0]),
                "the exact checkpoint or pending report did not continue at cloud G2")
    acknowledged, = controller("inbox")
    fail_unless((acknowledged["id"], acknowledged["acked_by"], acknowledged["acked_generation"]) == (pending, CLOUD, 2),
                "the G2 acknowledgment was not durable")
    return {"cloud_resume_mode": "private_mcp_fixture", "final_holder": CLOUD, "final_generation": 2,
            "checkpoint_sequence": 1, "both_generations_fenced_while_staged": True,
            "retired_local_tool_fenced": True, "pending_report_acknowledged": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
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
                               "--outside-netns", os.readlink("/proc/self/ns/net")], timeout=85).returncode
    if (args.outside_netns == os.readlink("/proc/self/ns/net") or {name for _, name in socket.if_nameindex()} != {"lo"}
            or any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))):
        raise ValueError("private F8 fixture needs private loopback and no accelerator nodes")
    result = {mode: probe(args, mode) for mode in ("local-first", "local-only")}
    print(json.dumps({"verified": True, "trials": result}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
