"""Diagnose scoped native Pi custody when handback crosses an admitted turn."""

from contextlib import contextmanager
import hashlib
import json
import select
import signal
import subprocess

from private_hos_pi_launcher import ANSWER, HC, MCP, UPDATE, gateway_call, registration_headers, require, run


def sha(data):
    return hashlib.sha256(data).hexdigest()


@contextmanager
def adapter(env):
    with subprocess.Popen([MCP], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        def call(name, args, *, fenced=False):
            raw = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
            process.stdin.write(json.dumps(raw) + "\n")
            process.stdin.flush()
            require(select.select([process.stdout], [], [], 4)[0], "private MCP adapter did not return a receipt")
            reply = json.loads(process.stdout.readline())["result"]
            text = reply["content"][0]["text"]
            require(reply["isError"] is fenced, f"unexpected private MCP result: {text}")
            if fenced:
                require("FENCED:" in text, "retired adapter did not return the owner fence")
                return text
            return json.loads(text)

        try:
            yield process, call
        finally:
            if process.poll() is None:
                process.stdin.close()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=4)


def trial(*, hos, host, repo, checkout, controller, authorize, arguments, finished,
          cloud_env, local_env, attempt, parent, seed, follow, report, custody, transcript, original):
    cloud, local = cloud_env["HOS_SUPERVISOR_ID"], local_env["HOS_SUPERVISOR_ID"]
    sid = custody["session"]
    require(len(original) == custody["evidence"][0] and sha(original) == custody["evidence"][3],
            "committed Pi seed does not match the starting transcript")
    info = transcript.stat()
    local_pin = ("--holder", local, "--generation", "2")
    artifacts = repo.parent / "handoff-artifacts"
    artifacts.mkdir(mode=0o700)
    plan = artifacts / "PLAN.md"
    plan.write_text("# Private Pi handback\n\n- [~] Verify one in-flight continuation {#handoff}\n")
    checkpoint = {"repository": "fixture/hos", "revision": follow["expected_head"],
                  "plan": {"path": plan.name, "sha256": sha(plan.read_bytes())},
                  "tasks": [{"id": "handoff", "title": "Verify one in-flight continuation", "state": "active",
                             "acceptance": ["Keep the last committed Pi custody and fence the retired holder."]}],
                  "assignments": [{"name": follow["name"], "task": "handoff", "source": "pi", "session": sid}],
                  "pending_decisions": [], "evidence": []}
    recovery = controller("signal", "--source", "codex", "--kind", "quota_recovered", "--dedupe", "pi-inflight-recovery",
                          "--expect-exhausted", str(attempt["signal_id"]))
    authorize(follow, local_env)
    try:
        with adapter(local_env) as (old_adapter, old_call):
            running = old_call("hos_spawn", follow)
            require(running["state"] == "applied" and host.continuation_active.wait(6),
                    "approved native Pi did not reach the held private provider")
            address = running["reference"].split(":")[1]

            def worker():
                return json.loads(run(HC, "get", address, "--json").stdout)

            started = worker()
            (registration,) = hos.shared_registry()
            require(started["state"] == "live" and started["parent"] == parent["address"]
                    and started["pid"] == registration["pid"] and registration["pi"]["authority"]["generation"] == 2
                    and registration["pi"]["authority"]["action_id"] == follow["action_id"]
                    and host.requests == [("seed", sid), ("continuation", sid)], "wrong running Pi session or authority")

            def stays_live():
                current = worker()
                require(current["state"] == "live" and all(current[k] == started[k] for k in ("pid", "address", "labels", "cwd"))
                        and not host.continue_reply.is_set(), "handback changed or released the pinned worker")

            saved = controller("handover-save", *local_pin, "--expect-sequence", "0", data=json.dumps(checkpoint))
            common = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", str(saved["sequence"]))
            staged = controller("handback-stage", *common, "--holder", local, "--recovery-signal", str(recovery["id"]),
                                "--pending", "preserve", "--approve")
            require(staged["owner"]["state"] == "managed_handback_pending", "controller did not stage exact managed handback")
            stays_live()
            moved = controller("handback-claim", *common, "--holder", cloud, "--approve")
            require((moved["owner"]["holder"], moved["owner"]["generation"], moved["owner"]["state"]) == (cloud, 3, "active"),
                    "controller did not grant the next generation")
            stays_live()
            old_call("hos_spawn", follow, fenced=True)
            old_adapter.kill()
            require(old_adapter.wait(timeout=4) == -signal.SIGKILL, "the exact private adapter did not terminate")

        latest = dict(cloud_env, HOS_SUPERVISOR_GEN="3", HOS_HANDOVER_ARTIFACT_ROOT=str(artifacts))
        with adapter(latest) as (new_adapter, new_call):
            require(new_adapter.pid != old_adapter.pid and new_call("hos_inbox", {}) == [report],
                    "replacement adapter did not preserve the newly authorized owner's inbox")
            verified = new_call("hos_handover", {"verify": True})
            require(verified["handover"]["checkpoint"] == checkpoint and verified["verification"]["plan"]["status"] == "verified",
                    "replacement adapter did not read the pinned verified checkpoint")
            code, refusal = gateway_call(hos.PI_SHARED_CHAT, method="POST",
                                         headers=registration_headers(hos, registration["name"], registration["pi"]["token"]))
            require(code == 503 and b"registration is absent or stale" in refusal and len(host.requests) == 2,
                    "old live Pi registration was accepted for a new request")
            stays_live()
            held = transcript.read_bytes()
            require(held.startswith(original), "the admitted Pi turn rewrote the committed seed")
            host.continue_reply.set()
            retired = finished(running, succeeds=False)
            screen = run(HC, "read", address, check=False).stdout
            settled = transcript.read_bytes()
            require((retired["pid"], retired["address"]) == (started["pid"], started["address"])
                    and "fenced" in screen.lower() and settled.startswith(held) and ANSWER.encode() in settled[len(original):]
                    and (transcript.stat().st_dev, transcript.stat().st_ino) == (info.st_dev, info.st_ino)
                    and not hos.shared_registry() and controller("inbox") == [report]
                    and controller("pi-custody", seed["action_id"]) == custody
                    and controller("pi-custody", follow["action_id"], check=False).returncode == 2,
                    "retired Pi changed durable authority or failed to preserve the measured transcript suffix")

            retry = arguments("pi-after-handback", "scope-pi-after-handback", UPDATE,
                              resume_action_id=seed["action_id"], session_id=sid)
            authorize(retry, latest)
            retry_action = new_call("hos_spawn", retry)
            stopped = finished(retry_action, succeeds=False)
            refusal = run(HC, "read", stopped["address"], check=False).stdout
            require("Scoped Pi source session changed since the approved completion" in refusal
                    and transcript.read_bytes() == settled and controller("inbox") == [report]
                    and controller("pi-custody", retry["action_id"], check=False).returncode == 2
                    and len(host.requests) == 2 and not hos.shared_registry()
                    and not run("git", "status", "--porcelain", cwd=checkout).stdout,
                    "new owner did not fail closed on the uncommitted native transcript suffix")
    finally:
        host.continue_reply.set()

    return {"verified": True, "provider": "scripted CPU", "native_session": sid, "committed_report": report["id"],
            "retired_turn_reference": running["reference"], "applied_retry_reference": retry_action["reference"],
            "handback_generation": 3, "admitted_worker_survived_owner_and_adapter_change": True,
            "retired_report_fenced": True, "old_registration_refused_new_request": True,
            "new_owner_could_resume_committed_session": False, "underlying_requests": len(host.requests),
            "committed_seed": {"bytes": len(original), "sha256": sha(original)},
            "held_turn": {"bytes": len(held), "sha256": sha(held)},
            "settled_retired_turn": {"bytes": len(settled), "sha256": sha(settled)}}
