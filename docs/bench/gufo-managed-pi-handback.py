"""Verify scoped Pi custody over an already attested installed GPU gateway."""

from contextlib import closing
import hashlib
import http.client
import json
import os
from pathlib import Path
import runpy
import stat
import sys
import time


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def active_task(observation):
    counts = tuple(observation[key] for key in ("active", "processing", "pending"))
    require(counts in {(0, 0, 0), (1, 0, 0), (1, 1, 0)}, "an unexpected request or queue joined the Pi handback")
    if counts == (1, 1, 0):
        task = observation.get("task_id")
        require(type(task) is int and task >= 0, "the installed Gufo slot has no attested active task ID")
        return task


def checkout_slot(checkout):
    return "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]


def claim_in_flight(controller, observe, in_flight, transfer, recovery_id, local, cloud):
    stage = controller("handback-stage", *transfer, "--holder", local, "--recovery-signal", str(recovery_id),
                       "--pending", "preserve")
    require(stage["owner"]["state"] == "managed_handback_pending" and observe() == in_flight,
            "staging did not preserve the same in-flight Pi request")
    started = time.monotonic_ns()
    claim = controller("handback-claim", *transfer, "--holder", cloud)
    finished = time.monotonic_ns()
    require((claim["owner"]["holder"], claim["owner"]["generation"], claim["owner"]["state"]) == (cloud, 3, "active")
            and observe() == in_flight, "the same native Pi request was not still processing after the approved claim")
    return [started, finished]


def reject_retired_registration(hos, registration):
    payload = json.dumps({"model": hos["MODELS"]["gpu"], "stream": True, "messages": [
        {"role": "user", "content": "A retired registration must never forward this request."},
    ]})
    headers = dict(zip(hos["PI_SHARED_HEADERS"], (registration["name"], registration["pi"]["token"]), strict=True))
    with closing(http.client.HTTPConnection("127.0.0.1", hos["GATEWAY_PORTS"]["gpu"], timeout=5)) as client:
        client.request("POST", hos["PI_SHARED_CHAT"], payload, headers)
        response = client.getresponse()
        require(response.status == 503 and b"registration is absent or stale" in response.read(4096),
                "the retired Pi registration did not receive the ordinary gateway's stale-registration refusal")


def exercise(*, restart, hos, installed, hc, package, profile, runtime, invocation, nonce, keep_owner, sample,
             codex_ack=None):
    project = f"pi-handback-{nonce.lower()}"
    cloud, local = "codex:pi-handback-fixture", "local-supervisor"
    marker, retired_marker = f"HOS-RESTART-{nonce}", f"HOS-RETIRED-{nonce}"
    no_tools = ("HOS has already verified the exact checkout and Git revision. This is a read-only chat response test "
                "and needs no repository information. Do not call tools, open files, or run commands. ")

    def after_stop(checkout):
        restart["await_evidence"](lambda: not hos["shared_active"]("gpu") and hos["lease_status"](checkout_slot(checkout)) == "free",
                                  "private Herdr stop left a worker registration or checkout lock", timeout=8)

    with restart["worker_scope"](hc, profile, runtime, after_stop=after_stop) as (root, checkout, core, native, run):
        repository = root / "repo"
        plan = (repository if codex_ack else root) / "PLAN.md"
        plan.write_text("# Pi custody benchmark\n\n- [~] Recall the approved seed {#recall}\n")
        if codex_ack:
            run("git", "add", "PLAN.md")
            run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "Pin private native Codex checkpoint")
            run("git", "checkout", "--detach", run("git", "rev-parse", "HEAD"), cwd=checkout)
            invoke_codex = runpy.run_path(str(Path(__file__).with_name("gufo-managed-codex-ack.py")))["invoke"]
        state = root / "supervisor"
        state.mkdir(mode=0o700)
        base = {"HOS_SUPERVISOR_STATE_DIR": str(state), "HOS_SUPERVISOR_PROJECT": project,
                "HOS_SUPERVISOR_POLICY": "auto-failover", "HOS_MCP_PROJECT_ROOT": str(repository),
                "HOS_MCP_DELEGATION_WORKTREE": str(checkout), "HOS_MCP_PI_PACKAGE": str(package), "TMPDIR": str(root)}
        local_pin = ("--holder", local, "--generation", "2")
        head = run("git", "rev-parse", "--verify", "HEAD", cwd=checkout)
        common = run("git", "rev-parse", "--path-format=absolute", "--git-common-dir", cwd=checkout)
        target = f"worktree:{core}:{sha256(os.fsencode(checkout))}"
        checkout_lock = checkout_slot(checkout)
        observed_memory = []
        checkpoint = {"repository": "fixture/hos", "revision": head,
                      "plan": {"path": plan.name, "sha256": sha256(plan.read_bytes())},
                      "tasks": [{"id": "recall", "title": "Recall the seed", "state": "active",
                                 "acceptance": ["Preserve the committed Pi UUID and seed key."]}],
                      "assignments": [], "pending_decisions": [], "evidence": []}

        def controller(*args, expected=0, data=None):
            call = run(sys.executable, "-B", installed / "hos-supervisor", "--project", project, *args,
                       extra_env=base, data=data, check=False)
            require(call.returncode == expected, f"unexpected private controller {args[0]} result ({call.returncode})")
            return json.loads(call.stdout) if expected == 0 else None

        def mcp(authority, tool, parameters, *, fenced=False):
            request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": parameters}}
            raw = run(installed / "hos-mcp", extra_env=authority, data=json.dumps(request) + "\n")
            reply = json.loads(raw)["result"]
            require(reply["isError"] is fenced, f"unexpected private {tool} result")
            body = reply["content"][0]["text"]
            if fenced:
                require("FENCED:" in body, f"private {tool} did not return the owner fence")
            else:
                return json.loads(body)

        def arguments(label, task, *, source=None, session=None):
            args = dict(action_id=label, name=f"{label}-{nonce.lower()}", role="explorer", task=task,
                        expected_head=head, harness="pi")
            if source is not None:
                args.update(resume_action_id=source, session_id=session)
            return args

        def spawn(authority, args):
            payload = {key: args[key] for key in ("expected_head", "name", "role", "task")}
            payload.update(cwd=str(checkout), git_common_dir=common, mode="shared-gpu-q4-pi",
                           pi={"package": str(package), "writable_files": [],
                               "resume_action_id": args.get("resume_action_id"), "session_id": args.get("session_id")})
            digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
            controller("action-approve", args["action_id"], "--holder", authority["HOS_SUPERVISOR_ID"],
                       "--generation", authority["HOS_SUPERVISOR_GEN"], "--kind", "spawn", "--target", target,
                       "--payload-sha256", digest)
            action = mcp(authority, "hos_spawn", args)
            require(action["state"] == "applied" and action["target"] == target and action["reference"].startswith(core + ":"),
                    "the applied Pi action does not match the approved Herdr core and checkout")
            return action

        def terminal(action):
            return native("get", action["reference"].split(":", 1)[1])

        def finished(action, *, succeeds):
            def observe():
                row = terminal(action)
                return row if row["state"] == "finished" else None

            row = restart["await_evidence"](observe, f"private Pi action {action['id']} did not finish")
            require(row.get("reason") == "exited" and type(row.get("exit_code")) is int
                    and (row["exit_code"] == 0) is succeeds, f"private Pi action {action['id']} did not exit as expected")
            return row

        def drained():
            row = sample()
            observed_memory.append(row["memory"])
            require(active_task(row) is None and row["active"] == 0 and not hos["shared_active"]("gpu")
                    and hos["lease_status"](checkout_lock) == "free", "the private Pi worker did not drain its gateway and checkout")

        keep_owner()
        owner = hos["pi_shared_owner"]()
        require(owner["unit"][0] == invocation, "the ordinary gateway did not attest the demand-started Gufo invocation")
        restart["no_unrelated_hip_holders"](hos, owner["gufo"])
        drained()
        restart["request_ids"](invocation, 0)
        controller("init", "--holder", cloud)
        cloud_env = dict(base, HOS_SUPERVISOR_ID=cloud, HOS_SUPERVISOR_GEN="1")
        previous_sequence = "0"
        codex_result = {}
        if codex_ack:
            assignment = {"name": "codex-review", "task": "recall", "source": "codex", "session": None}
            checkpoint["assignments"].append(assignment)
            checkpoint["pending_decisions"].append({
                "id": "follow-up-window", "task": "recall",
                "question": "Should the operator approve a separate follow-up benchmark after verifying recall?",
            })
            saved = controller("handover-save", "--holder", cloud, "--generation", "1", "--expect-sequence", "0",
                               data=json.dumps(checkpoint))
            previous_sequence = str(saved["sequence"])
            enrollment_args = ("cloud-session-enroll", "--holder", cloud, "--generation", "1", "--source", "codex",
                               "--expect-sequence", previous_sequence, "--task", "recall", "--assignment", assignment["name"],
                               "--repo", str(repository), "--worktree", str(repository),
                               "--provider-root", str(root / "codex-home/.codex/sessions"), "--approve")
            (root / "codex-home/.codex/sessions").mkdir(parents=True, mode=0o700)
            enrollment = controller(*enrollment_args)["id"]
            original_codex = invoke_codex("seed", root, installed, codex_ack, project=project, holder=cloud,
                                          enrollment=enrollment)
            bound = controller(*enrollment_args)
            require(bound["id"] == enrollment and bound["session"] == original_codex["session"] and bound["path_bound"],
                    "the native Codex startup hook did not durably bind the original thread")
            assignment["session"] = original_codex["session"]
        seed = arguments("seed-pi", restart["seed_marker_prompt"](marker, padded=True))
        finished(spawn(cloud_env, seed), succeeds=True)
        drained()
        first_ids = restart["request_ids"](invocation, 1)
        custody = controller("pi-custody", seed["action_id"])
        seed_report, = controller("inbox", "--unacked")
        session, job = custody["session"], custody["job"]
        transcript, = (root / "home/.local/state/hos/assignments/.pi" / job / "sessions").iterdir()
        identity, original, messages = restart["owned_transcript"](transcript, session)
        restart["committed_marker"](messages, marker, phase="handback seed")
        require(seed_report["id"] == custody["report_id"] and seed_report["generation"] == 1 and marker in seed_report["body"],
                "the seed did not publish its exact generation-1 custody report")
        require(custody["evidence"] == [len(original), *identity[1:], sha256(original)], "seed transcript does not match custody")

        exhaustion = controller("signal", "--source", "codex", "--kind", "quota_exhausted")
        attempt = controller("activation-reserve", "--source", "codex", "--cloud-holder", cloud, "--generation", "1",
                             "--local-holder", local, "--signal-id", str(exhaustion["id"]), "--lanes",
                             '{"npu":{"state":"ready","profile":"light","qualified":true}}')["attempt"]
        parent = native("run", "--bg", "--name", attempt["launch_name"], "--cwd", repository, "--no-parent",
                        "--label", "hos-activation=" + attempt["id"], "--", "/usr/bin/sleep", "240")
        local_env = dict(base, HOS_SUPERVISOR_ID=local, HOS_SUPERVISOR_GEN="2", HOS_MCP_LOCAL_SUPERVISOR="1",
                         HOS_SUPERVISOR_ACTIVATION_ID=attempt["id"], HC_TERMINAL_ID=parent["address"])
        proof = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        activated = controller("activation-finalize", "--receipt",
                               json.dumps(dict(proof, outcome="ready", terminal=parent["address"])))
        require((activated["state"], activated["generation"]) == ("active", 2), "private local takeover did not activate")
        checkpoint["assignments"].append({"name": seed["name"], "task": "recall", "session": session, "source": "pi"})
        saved = controller("handover-save", *local_pin, "--expect-sequence", previous_sequence, data=json.dumps(checkpoint))
        recovery = controller("signal", "--source", "codex", "--kind", "quota_recovered",
                              "--expect-exhausted", str(attempt["signal_id"]))
        transfer = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", str(saved["sequence"]), "--approve")
        retired = arguments("retired-pi", no_tools + f"Put {retired_marker} on the first line. "
                            "Then output exactly 96 lines in the form '1. benchmark handback progress line', numbering each "
                            "line from 1 to 96. Do not abbreviate. Stop after line 96.",
                            source=seed["action_id"], session=session)
        old_action = spawn(local_env, retired)
        db = state / "supervisor.db"
        db_stat, checkout_stat = db.stat(), checkout.stat()
        expected_authority = {"project": project, "holder": local, "generation": 2, "core": core,
                              "action_id": retired["action_id"], "terminal": old_action["reference"].split(":", 1)[1],
                              "database": str(db), "inode": [db_stat.st_dev, db_stat.st_ino]}

        def observe_retired():
            row = sample()
            observed_memory.append(row["memory"])
            task = active_task(row)
            if task is None:
                return None
            require(hos["lease_status"]("gpu") == "held" and not hos["preempt_requested"]("gpu"),
                    "the ordinary gateway GPU lease changed during the processing sample")
            worker = terminal(old_action)
            registration, = [entry for entry in hos["shared_registry"]() if entry["backend"] == "gpu"]
            pin = registration["pi"]
            require(worker["state"] == "live" and worker["parent"] == parent["address"] and worker["cwd"] == str(checkout)
                    and registration["name"] == retired["name"] and registration["pid"] == worker["pid"]
                    and hos["proc_start"](worker["pid"], live=True) == registration["start"]
                    and pin["owner"] == owner and pin["worktree"] == str(checkout)
                    and pin["checkout"] == [checkout_stat.st_dev, checkout_stat.st_ino]
                    and pin["authority"] == expected_authority and hos["lease_status"](checkout_lock) == "held",
                    "the in-flight Gufo task did not belong to the approved generation-2 worker")
            return task, registration

        in_flight = restart["await_evidence"](observe_retired, "the retired Pi turn never occupied the ordinary Gufo slot", timeout=60)
        claim_times = claim_in_flight(controller, observe_retired, in_flight, transfer, recovery["id"], local, cloud)
        reject_retired_registration(hos, in_flight[1])
        require(observe_retired() == in_flight, "the retired registration did not stay live through the gateway fence check")
        mcp(local_env, "hos_spawn", retired, fenced=True)
        finished(old_action, succeeds=False)
        drained()
        retired_ids = restart["request_ids"](invocation, 2)
        require(retired_ids[:1] == first_ids, "Gufo request identity changed during handback")
        audit = transcript.parent.parent / ("retired-" + hos["managed_pi_action_id"](project, retired["action_id"]) + ".jsonl")
        _, archived, _ = restart["owned_transcript"](audit, session)
        trailing = [json.loads(line).get("message", {}) for line in archived[len(original):].splitlines()]
        assistant, = [message for message in trailing if message.get("role") == "assistant"]
        require(archived.startswith(original) and assistant["stopReason"] == "stop"
                and any(part.get("type") == "text" and retired_marker in part["text"] for part in assistant["content"])
                and stat.S_IMODE(audit.stat().st_mode) == 0o600
                and restart["owned_transcript"](transcript, session)[:2] == (identity, original),
                "the retired transcript archive or restored seed did not match")
        require(controller("inbox") == [seed_report] and controller("pi-custody", seed["action_id"]) == custody,
                "the retired Pi turn published a report or changed seed custody")
        controller("pi-custody", retired["action_id"], expected=2)

        successor_env = dict(cloud_env, HOS_SUPERVISOR_GEN="3", HOS_HANDOVER_ARTIFACT_ROOT=str(plan.parent))
        approved = mcp(successor_env, "hos_handover", {"verify": True})
        require(approved["handover"]["checkpoint"] == checkpoint and approved["verification"]["plan"]["status"] == "verified",
                "the successor did not recover the approved checkpoint")
        successor = arguments("recall-pi", restart["recall_marker_prompt"](),
                              source=seed["action_id"], session=session)
        new_action = spawn(successor_env, successor)
        finished(new_action, succeeds=True)
        drained()
        restored, final, _ = restart["owned_transcript"](transcript, session)
        require(restored == identity and final.startswith(original) and retired_marker.encode() not in final,
                "the successor did not extend the restored seed on its original transcript inode")
        restart["committed_marker"](final[len(original):], marker, phase="handback successor")
        current = controller("pi-custody", successor["action_id"])
        previous, new_report = controller("inbox", "--unacked")
        report_id = new_report["id"]
        require(previous == seed_report and current["reference"] == new_action["reference"] and current["report_id"] == report_id
                and current["generation"] == new_report["generation"] == 3 and marker in new_report["body"]
                and current["job"] == job and current["session"] == session
                and current["evidence"] == [len(final), *identity[1:], sha256(final)], "generation-3 Pi report changed custody")
        controller("ack", report_id, *local_pin, expected=3)
        if codex_ack:
            codex_result = invoke_codex("ack", root, installed, codex_ack, project=project, holder=cloud, enrollment=enrollment,
                                        seed=original_codex, attempt=attempt["id"], sequence=saved["sequence"], checkpoint=checkpoint,
                                        pending_reports=[seed_report, new_report])
            require(codex_result["native_codex_acknowledged_report"] == report_id, "native Codex acknowledged a different Pi report")
        else:
            require(mcp(successor_env, "hos_ack", {"id": report_id}) == {"id": report_id, "acked": True}
                    and mcp(successor_env, "hos_ack", {"id": report_id}) == {"id": report_id, "already_acked": True},
                    "the approved successor did not acknowledge the report once")
        require(controller("inbox", "--unacked") == [seed_report], "the acknowledgment affected a different pending report")
        events = [entry["event"] for entry in controller("journal") if entry["event"] in {"report", "ack"}
                  and json.loads(entry["detail"]).get("id") == report_id]
        first_report, acknowledged = controller("inbox")
        require(events == ["report", "ack"] and first_report == seed_report and acknowledged["acked_by"] == cloud
                and acknowledged["acked_generation"] == 3 and acknowledged["body"] == new_report["body"]
                and hos["pi_shared_owner"]() == owner and not run("git", "status", "--porcelain", cwd=checkout),
                "the durable report, ordinary gateway owner or clean checkout changed")
        posts = restart["request_ids"](invocation, 3)
        require(posts[:2] == retired_ids and len(set(posts)) == 3, "unexpected Gufo request identities across handback")
    scope = ("installed native Pi handback with Codex acknowledgment over scripted loopback" if codex_ack else
             "installed native Pi handback with scripted cloud controller")
    return {"scope": scope, "request_ids": posts,
            "same_gateway_lease": True, "native_session": session, "handback_generation": 3,
            "native_task_id_across_claim": in_flight[0], "claim_monotonic_ns": claim_times,
            "retired_registration_refused": True, "retired_report_fenced": True,
            "retired_transcript_sha256": sha256(archived), "same_transcript_inode": True,
            "successor_report": report_id, "successor_ack_journal": events,
            "private_herdr_stopped": True, "queue_and_scope_released": True,
            "minimum_available_gib": round(min(observed_memory), 3), **codex_result}
