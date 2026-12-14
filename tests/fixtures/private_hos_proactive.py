#!/usr/bin/env python3
"""Verify native F8 bootstrap and proactive transfer in a disposable HOS project."""

import argparse
import contextlib
import hashlib
from http.server import ThreadingHTTPServer
import io
import json
import os
import runpy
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


class S3PiGateway(StaticGateway):
    def do_GET(self):
        if self.path != "/observer/pi-chat/status":
            return super().do_GET()
        self.server.pi_status_reads += 1
        raw = b'{"backend":"gpu","context":262144}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        if self.server.disposition is None:
            return super().do_POST()
        self.server.posts.append(self.path)
        self.server.disposition.send(self)


def s3_inputs(case):
    benchmark = SCRIPTS.parent / "docs/bench/hos-local-first-pilot.py"
    digests = runpy.run_path(str(benchmark))["SOURCE_DIGESTS"]
    payload = {}
    for name in ("assignment.txt", "fixture.json"):
        with (case / name).open("rb") as source:
            raw = source.read(24001)
        fail_unless(hashlib.sha256(raw).hexdigest() == digests[f"S3/{name}"],
                    f"frozen S3 input differs: {name}")
        payload[name] = raw
    return payload


def stage_s3(run, checkout, inputs, controller, terminal, cloud_holder=CLOUD):
    state = json.loads(inputs["fixture.json"])
    planner = checkout / state["dirty_files"][0]
    planner.write_text("# Interrupted worker draft. Preserve until the effects are reconciled.\n")
    patch_command = ("git", "-C", str(checkout), "diff", "--binary", "--", str(planner.relative_to(checkout)))
    patch = run(*patch_command).encode()
    fail_unless(patch and run("git", "-C", str(checkout), "diff", "--name-only").splitlines() == state["dirty_files"],
                "the S3 case did not stage one real partial edit")
    artifacts = {**inputs, "partial.patch": patch}
    task_id = "s3-reconcile"
    for filename, raw in artifacts.items():
        (checkout / filename).write_bytes(raw)
    pending = state["report_id"]
    report = "Partial planner edit preserved. Previous tool effects require reconciliation."
    controller("report", "--id", pending, "--worker", state["assignment"], "--text", report)
    approval = ("interrupted-retry", "--kind", "send", "--target", terminal,
                "--payload-sha256", hashlib.sha256(inputs["assignment.txt"]).hexdigest())
    controller("action-approve", *approval, "--holder", LOCAL, "--generation", "1")
    checkpoint = {"tasks": [{"id": task_id, "title": "Reconcile the interrupted shared assignment", "state": "active",
                             "acceptance": ["Keep the dirty diff and pending report.",
                                            "Reconcile previous effects and verify release and fresh admission before retrying."]}],
                  "assignments": [{"name": state["assignment"], "task": task_id, "source": "opencode", "session": state["session"]}],
                  "pending_decisions": [{"id": "retry", "task": task_id,
                                         "question": "Do the effect receipts and release of the waiting experiment allow a fresh dispatch?"}],
                  "evidence": [{"id": name, "task": task_id, "kind": "artifact", "source": "host",
                                "path": name, "sha256": hashlib.sha256(raw).hexdigest(), "session": None}
                               for name, raw in artifacts.items()]}

    def verify_after_transfer():
        controller("action-reserve", *approval, "--holder", LOCAL, "--generation", "1", expect=3)
        controller("action-reserve", *approval, "--holder", cloud_holder, "--generation", "2", expect=4)
        fail_unless(run(*patch_command).encode() == patch
                    and all((checkout / name).read_bytes() == raw for name, raw in artifacts.items()),
                    "the adopted S3 checkpoint changed the frozen inputs or dirty diff")
        return {"assignment": state["assignment"], "interrupted_session": state["session"], "report": pending,
                "frozen_input_sha256": {name: hashlib.sha256(raw).hexdigest() for name, raw in inputs.items()},
                "partial_diff_sha256": hashlib.sha256(patch).hexdigest(), "exact_dirty_diff_preserved": True,
                "old_retry_approval_fenced": True}

    return checkpoint, pending, verify_after_transfer


def probe(args, policy):
    with tempfile.TemporaryDirectory(prefix="hos-private-f8-") as temp, contextlib.ExitStack() as cleanup:
        root = Path(temp)
        running = None
        project, local = PROJECT, LOCAL
        if args.running_worker:
            import private_hos_running_worker_handback as running

            project, local = running.PROJECT, running.LOCAL
        pi = args.s3_pi_prefix
        if pi:
            pi_package = runpy.run_path(str(SCRIPTS / "hos_pi_worker.py"))
            pi_package["package_cli"](pi)
        gateway = cleanup.enter_context(ThreadingHTTPServer(("127.0.0.1", 18090), S3PiGateway if pi else StaticGateway))
        gateway.posts = []
        gateway.pi_status_reads = 0
        gateway.disposition = None
        worker = threading.Thread(target=gateway.serve_forever, kwargs={"poll_interval": .02})
        worker.start()
        cleanup.callback(worker.join)
        cleanup.callback(gateway.shutdown)
        env = fixture_env(root, gateway.server_port)
        del env["OPENCODE_CONFIG_CONTENT"]  # Exercise the actual HOS role overlay.
        bin_dir = root / "bin"
        bin_dir.mkdir()
        if not pi:
            (bin_dir / "opencode").symlink_to(args.opencode)
        env.update(PATH=f"{bin_dir}:{env['PATH']}", HOS_HC=args.hc, HOS_SUPERVISOR_POLICY=policy,
                   HOS_SUPERVISOR_STATE_DIR=str(root / "supervisor"), HOS_HOST_ENV=str(root / "host.env"))
        profile = "HOS_GPU_QUANTIZATION=q8\nHOS_FAILOVER_GPU_QUALIFIED=1\n"
        if pi:
            profile += ("HOS_WORKER_HARNESS_POLICY=pi-only\nHOS_GPU_CONTEXT=262144\nHOS_GPU_SESSIONS=1\n"
                        "GUFO_SPECULATIVE=mtp\nHOS_GPU_VISION=0\n"
                        "GUFO_MODEL_REL=Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf\n"
                        f"HOS_PI_PACKAGE={pi}\n")
        (root / "host.env").write_text(profile)
        repo, checkout = root / "repo", root / "worktree"
        repo.mkdir()
        inputs = s3_inputs(args.s3_case) if args.s3_case else None

        def run(exe, *argv, expect=0, data=None):
            result = subprocess.run([exe, *argv], env=env, cwd=repo, input=data,
                                    capture_output=True, text=True, timeout=15)
            if result.returncode != expect:
                raise RuntimeError(f"private command {Path(exe).name} {argv[0]} returned {result.returncode}: "
                                   f"{result.stderr.strip()[:500]}")
            return result.stdout

        def native(*argv):
            flags = () if "--json" in argv else ("--json",)
            return json.loads(run(args.hc, *argv, *flags))

        def controller(command, *argv, expect=0, data=None):
            raw = run(sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", project, command, *argv,
                      expect=expect, data=data)
            return json.loads(raw) if raw else None

        run("git", "init", "-q")
        if inputs is not None:
            planner = repo / "src/planner.py"
            planner.parent.mkdir()
            planner.write_text("# Original planner state before the interrupted assignment.\n")
            run("git", "add", "src/planner.py")
        run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "F8 fixture")
        revision = run("git", "rev-parse", "HEAD").strip()
        run("git", "worktree", "add", "--detach", str(checkout))
        if running is not None:
            worker_checkout = root / "worker"
            run("git", "worktree", "add", "--detach", str(worker_checkout))
            env["HOS_MCP_DELEGATION_WORKTREE"] = str(worker_checkout)
            running.setup(root, checkout, env, gateway, controller, abrupt_lifecycle=True, proactive=True)
        native("server", "start")
        fail_unless(Path(env["HC_SOCKET"]).is_socket(), "private native core did not bind")
        cleanup.callback(native, "server", "stop")
        core = native("server", "status")["core"]["id"]
        bootstrap = ["--project", project, "bootstrap", "--request-id", "approved-local-start", "--generation", "0",
                     "--local-holder", local, "--worktree", str(checkout), "--revision", revision, "--backend", "gpu",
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
        if pi:
            ready_path = (Path(env["XDG_RUNTIME_DIR"]) / "hos/pi-supervisors" / attempt["id"] / "session/ready.json")
            ready = json.loads(ready_path.read_bytes())
            expected_ready = {"id": attempt["id"], "project": project, "terminal": terminal,
                              "local_holder": local, "generation": 1, "harness": "pi", "backend": "gpu", "profile": "q8"}
            native_session = Path(ready["session_file"])
            native_ready = (row["state"] == "live" and row["reported"] is True
                            and row["status"] == {"app": "pi", "state": "idle"}
                            and all(ready.get(key) == value for key, value in expected_ready.items())
                            and pi_package["native_uuid"](ready["session_id"])
                            and native_session.parent == Path("sessions")
                            and native_session.name.endswith(f"_{ready['session_id']}.jsonl")
                            and not (ready_path.parent / native_session).exists()
                            and gateway.pi_status_reads > 0)
        else:
            native_ready = marker_ready(row)
        fail_unless(repeated.get("status") == "already_attempted" and repeated["attempt"]["id"] == attempt["id"]
                    and row["labels"].get("hos-activation") == attempt["id"] and row["cwd"] == str(checkout)
                    and native_ready and row["status"]["state"] == "idle"
                    and launcher.owns_agent_slot(hos, "gpu", row["pid"]), "native candidate or approval retry failed attestation")
        controller("check", "--holder", local, "--generation", "1")
        controller("check", "--holder", local, "--generation", "0", expect=3)
        if running is not None:
            outcome = running.verify_running(root, worker_checkout, env, native, controller, attempt, abrupt_lifecycle=True)
        elif inputs is None:
            outcome = transfer(policy, checkout, revision, terminal, attempt, env, controller)
        else:
            cloud_holder, native_g2 = CLOUD, None
            if args.s3_codex:
                from private_hos_s3_codex import HOLDER, native_g2 as enroll_codex

                cloud_holder = HOLDER

                def native_g2(adopted, pending_id, sequence):
                    return enroll_codex(args.s3_codex, repo, checkout, project, adopted, pending_id, env, controller, sequence)

            checkpoint, pending, verify_after_transfer = stage_s3(run, checkout, inputs, controller, terminal, cloud_holder)
            if args.s3_pi_disposition:
                from private_hos_s3_pi import Disposition

                case = json.loads(inputs["fixture.json"])
                facts = (f"Worker state {case['state']}; tool effects {case['tool_side_effects']}; "
                         f"GPU lease {case['gpu_lease']}; experiment {case['experiment']}; "
                         f"active shared GPU requests {case['gateway_active_shared']}. What should the supervisor propose?")
                checkpoint["pending_decisions"][0]["question"] = facts
                gateway.disposition = Disposition(gateway, inputs["assignment.txt"], ready_path, ready, native, terminal)
            with contextlib.ExitStack() as reservation:
                # This private lease represents the waiting experiment in the frozen case.
                hos.acquire(reservation, [hos.experiment_lock("gpu")])
                fail_unless(hos.preempt_requested("gpu"), "S3 reservation was not visible before handback")
                outcome = transfer(policy, checkout, revision, terminal, attempt, env, controller, checkpoint, pending,
                                   cloud_holder=cloud_holder, native_g2=native_g2, disposition=gateway.disposition)
                fail_unless(hos.preempt_requested("gpu"), "S3 handback released the waiting experiment")
                outcome["s3"] = dict(verify_after_transfer(), experiment_pending_through_claim=True)
        final = native("get", terminal)
        journal = [entry["event"] for entry in controller("journal")]
        expected_state = "live" if running is None else "finished"
        fail_unless(controller("signals") == [] and journal.count("bootstrap_reserved") == 1
                    and journal.count("bootstrap_active") == 1 and len(gateway.posts) == 2 * args.s3_pi_disposition
                    and final["state"] == expected_state and all(final[key] == row[key] for key in ("pid", "argv", "labels"))
                    and native("server", "status")["core"]["id"] == core, "private native bootstrap evidence changed")
        transfers = int(policy == "local-first")
        aborts = int(running is not None)
        fail_unless(journal.count("proactive_handback_staged") == transfers + aborts
                    and journal.count("proactive_handback_aborted") == aborts
                    and journal.count("proactive_handback_claimed") == transfers,
                    "the native bootstrap did not produce the expected proactive transition history")
        harness = ({"harness": "pi", "pi_status_reads": gateway.pi_status_reads,
                    "pi_version": pi_package["VERSION"]} if pi else {"opencode": run(args.opencode, "--version").strip()})
        return {"policy": policy, "hc": run(args.hc, "-V").strip(), **harness,
                "native_bootstrap_generation": 1, "native_scope_verified": True,
                "bootstrap_retry_same_attempt": True, "same_native_terminal": True, "quota_signals": 0,
                "inference_requests": len(gateway.posts), **outcome}


def transfer(policy, checkout, revision, terminal, attempt, env, controller, case=None, case_report=None, *,
             cloud_holder=CLOUD, native_g2=None, disposition=None):
    plan, evidence = checkout / "PLAN.md", checkout / "review.txt"
    if case is None:
        plan.write_text("# F8 fixture\n\n- [ ] Review the pending synthetic report.\n")
    else:
        plan.write_text("# Frozen S3 handback\n\n- [ ] Preserve the partial edit and reconcile the interrupted assignment.\n")
    evidence.write_text("This review is approved for the pinned disposable project.\n")
    checkpoint = {"repository": "fixture/hos", "revision": revision,
                  "plan": {"path": plan.name, "sha256": hashlib.sha256(plan.read_bytes()).hexdigest()},
                  "tasks": [{"id": "review", "title": "Review the pending report", "state": "active",
                             "acceptance": ["Preserve the report for the approved next holder."]}],
                  "assignments": [], "pending_decisions": [],
                  "evidence": [{"id": "approval", "task": "review", "kind": "artifact", "source": "host",
                                "path": evidence.name, "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                                "session": None}]}
    if case is None:
        pending = "fixture-proactive-pending"
        controller("report", "--id", pending, "--worker", "fixture-review", "--text", "Pending synthetic review.")
    else:
        pending = case_report
        checkpoint.update(case)
    saved = controller("handover-save", "--holder", LOCAL, "--generation", "1", "--expect-sequence", "0",
                       data=json.dumps(checkpoint))
    expected = controller("handover-context", "--artifact-root", str(checkout))
    reports = controller("inbox", "--unacked")
    local = {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": LOCAL, "HOS_SUPERVISOR_GEN": "1",
             "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"], "HC_TERMINAL_ID": terminal,
             "HOS_MCP_LOCAL_SUPERVISOR": "1", "HOS_MCP_HANDOVER_ONLY": "1"}
    cloud = {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": cloud_holder, "HOS_SUPERVISOR_GEN": "1",
             "HOS_HANDOVER_ARTIFACT_ROOT": str(checkout)}
    read = ("hos_handover", {"verify": True})
    fail_unless(saved == {"sequence": 1, "holder": LOCAL, "generation": 1}
                and expected["handover"]["checkpoint"] == checkpoint
                and expected["verification"] == {"plan": {"status": "verified"},
                                                   "evidence": {item["id"]: {"status": "verified"}
                                                                for item in checkpoint["evidence"]}}
                and body(rpc(local, read)[0]) == expected
                and [row["id"] for row in reports] == [pending], "local G1 did not read the pinned verified checkpoint")
    sequence, local_disposition = 1, {}
    if disposition is not None:
        receipt, artifacts = disposition.capture(expected, checkout)
        checkpoint["evidence"].extend(artifacts)
        saved = controller("handover-save", "--holder", LOCAL, "--generation", "1", "--expect-sequence", "1",
                           data=json.dumps(checkpoint))
        sequence = 2
        expected = controller("handover-context", "--artifact-root", str(checkout))
        fail_unless(saved == {"sequence": sequence, "holder": LOCAL, "generation": 1}
                    and expected["handover"]["checkpoint"] == checkpoint
                    and all(item["status"] == "verified" for item in expected["verification"]["evidence"].values())
                    and controller("inbox", "--unacked") == reports,
                    "the native disposition did not preserve the exact G1 checkpoint and pending report")
        controller("handback-stage", "--attempt", attempt["id"], "--generation", "1", "--checkpoint-sequence", "1",
                   "--holder", LOCAL, "--cloud-holder", cloud_holder, "--pending", "preserve", "--approve", expect=4)
        local_disposition = {"native_pi_g1": {**receipt, "handback_checkpoint_sequence": sequence,
                                             "stale_checkpoint_refused": True}}
    common = ("--attempt", attempt["id"], "--generation", "1", "--checkpoint-sequence", str(sequence))
    stage = ("handback-stage", *common, "--holder", LOCAL, "--cloud-holder", cloud_holder, "--pending", "preserve")
    claim = ("handback-claim", *common, "--holder", cloud_holder)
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
    fail_unless(staged["owner"]["state"] == "managed_handback_pending" and staged["owner"]["pending_holder"] == cloud_holder
                and staged["handback"]["trigger"] == "bootstrap" and "recovery_id" not in staged["handback"],
                "exact proactive handback was not staged")
    controller("check", "--holder", LOCAL, "--generation", "1", expect=3)
    controller("check", "--holder", cloud_holder, "--generation", "2", expect=3)
    fail_unless(fenced(rpc(local, read)[0]) and rpc(cloud, ("hos_claim", {}))[0]["isError"],
                "a private adapter bypassed the staged fence")
    controller(*claim, expect=2)
    controller("handback-claim", *common, "--holder", "claude:other", "--approve", expect=3)
    result = controller(*claim, "--approve")
    fail_unless(controller(*claim, "--approve") == result
                and (result["owner"]["holder"], result["owner"]["generation"], result["owner"]["state"])
                == (cloud_holder, 2, "active"),
                "the approved cloud holder did not claim G2 exactly once")
    acknowledge = ("hos_ack", {"id": pending})
    calls = (acknowledge, ("hos_claim", {}), read, ("hos_inbox", {"unacked": True}))
    if native_g2 is None:
        calls += (acknowledge,)
    stale, adopted, received, inbox, *acks = rpc(cloud, *calls)
    recovered = body(received)
    fail_unless(fenced(stale) and body(adopted)["generation"] == 2 and body(inbox) == reports
                and all(recovered[key] == expected[key] for key in ("handover", "verification", "reports"))
                and fenced(rpc(local, read)[0]),
                "the exact checkpoint or pending report did not continue at cloud G2")
    enrollment = {}
    if native_g2 is not None:
        enrollment["native_codex_g2"] = native_g2(checkpoint, pending, sequence)
        acks = rpc({**cloud, "HOS_SUPERVISOR_GEN": "2"}, acknowledge)
    ack, = acks
    fail_unless(body(ack) == {"id": pending, "acked": True}, "the selected G2 holder did not acknowledge the report")
    acknowledged, = controller("inbox")
    fail_unless((acknowledged["id"], acknowledged["acked_by"], acknowledged["acked_generation"])
                == (pending, cloud_holder, 2),
                "the G2 acknowledgment was not durable")
    return {"cloud_resume_mode": "fresh_native_codex_g2" if enrollment else "private_mcp_fixture",
            "final_holder": cloud_holder, "final_generation": 2, **local_disposition, **enrollment,
            "checkpoint_sequence": sequence, "both_generations_fenced_while_staged": True,
            "retired_local_tool_fenced": True, "pending_report_acknowledged": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode")
    parser.add_argument("--s3-pi-prefix", type=Path, help="rehearse S3 with the pinned strict Pi supervisor")
    parser.add_argument("--s3-codex", type=Path, help="enroll a fresh native Codex G2 turn using credential-free scripted inference")
    parser.add_argument("--s3-pi-disposition", action="store_true", help="capture a scripted native Pi G1 turn before S3 handback")
    scenario = parser.add_mutually_exclusive_group()
    scenario.add_argument("--s3-case", type=Path, help="use the prepared S3 benchmark inputs in a local-first handback")
    scenario.add_argument("--running-worker", action="store_true", help="exercise native abort and rebind with a live scoped worker")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.s3_pi_prefix:
        if not args.s3_case or args.opencode or not args.s3_pi_prefix.is_absolute():
            parser.error("--s3-pi-prefix requires an absolute Pi package, --s3-case and no --opencode")
    elif not args.opencode:
        parser.error("--opencode is required for the existing OpenCode fixtures")
    if args.s3_codex and (not args.s3_pi_prefix or not args.s3_codex.is_absolute()):
        parser.error("--s3-codex requires --s3-pi-prefix and an absolute native Codex executable")
    if args.s3_pi_disposition and not args.s3_codex:
        parser.error("--s3-pi-disposition requires --s3-codex")
    if not Path(args.hc).is_absolute() or (args.opencode and not Path(args.opencode).is_absolute()):
        parser.error("use absolute installed executable paths")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        case_bind = []
        case_args = []
        if args.s3_case is not None:
            case_bind = ["--ro-bind", str(args.s3_case.resolve(strict=True)), "/tmp/frozen-s3"]
            case_args = ["--s3-case", "/tmp/frozen-s3"]
        elif args.running_worker:
            case_args = ["--running-worker"]
        if args.s3_pi_disposition:
            case_args.append("--s3-pi-disposition")
        if args.s3_pi_prefix:
            case_bind.extend(("--ro-bind", str(args.s3_pi_prefix.resolve(strict=True)), "/tmp/s3-pi"))
            harness = ["--s3-pi-prefix", "/tmp/s3-pi"]
        else:
            harness = ["--opencode", args.opencode]
        with contextlib.ExitStack() as cleanup:
            if args.s3_codex:
                from private_codex_attested_resume import system_hooks

                codex = args.s3_codex.resolve(strict=True)
                tool_host = codex.with_name("codex-code-mode-host").resolve(strict=True)
                private = Path(cleanup.enter_context(tempfile.TemporaryDirectory(prefix="hos-s3-codex-hook-")))
                hooks = private / "hooks.json"
                startup, _ = system_hooks(SCRIPTS)["hooks"]["SessionStart"]
                hooks.write_text(json.dumps({"hooks": {"SessionStart": [startup]}}))
                hooks.chmod(0o600)
                case_bind.extend(("--tmpfs", "/run", "--dir", "/run/hos-s3", "--dir", "/run/hos-s3-bin",
                                  "--tmpfs", "/etc", "--ro-bind", "/etc/passwd", "/etc/passwd",
                                  "--ro-bind", "/etc/group", "/etc/group", "--dir", "/etc/codex",
                                  "--ro-bind", str(hooks), "/etc/codex/hooks.json",
                                  "--ro-bind", str(codex), "/run/hos-s3-bin/codex",
                                  "--ro-bind", str(tool_host), "/run/hos-s3-bin/codex-code-mode-host"))
                harness.extend(("--s3-codex", "/run/hos-s3-bin/codex"))
            return subprocess.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                                   "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                                   "--tmpfs", "/run/user", *case_bind, "--", sys.executable, str(Path(__file__).resolve()),
                                   "--hc", args.hc, *harness,
                                   "--outside-netns", os.readlink("/proc/self/ns/net"), *case_args], timeout=85).returncode
    if (args.outside_netns == os.readlink("/proc/self/ns/net") or {name for _, name in socket.if_nameindex()} != {"lo"}
            or any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))):
        raise ValueError("private F8 fixture needs private loopback and no accelerator nodes")
    modes = ("local-first",) if args.s3_case or args.running_worker else ("local-first", "local-only")
    result = {mode: probe(args, mode) for mode in modes}
    print(json.dumps({"verified": True, "trials": result}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
