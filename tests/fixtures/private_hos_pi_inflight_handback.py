"""Diagnose scoped native Pi custody when handback crosses an admitted turn."""

from contextlib import closing, contextmanager, suppress
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import subprocess
import threading
import time

from private_hos_pi_launcher import (ANSWER, HC, INITIAL_LEAD, MCP, MODEL, RESUME_LEAD, SEED, UPDATE, WORKER_SCOPE,
                                    GufoFixture, PhysicalGufoBridge, gateway_call, message_text, physical_rpc,
                                    registration_headers, require, run, wait_for)


RETIRED_TASK = "Reply with the retired synthetic marker; do not use tools."
RETIRED_REPLY = "RETIRED-HANDOFF-OUTPUT"
PHYSICAL_RETIRED_TASK = ("HOS has already verified the checkout and exact Git revision. This is a read-only chat "
                         "response test and needs no repository information. Do not call tools, open files, or run "
                         f"commands. Reply directly in the chat with {RETIRED_REPLY} on the first line. Continue "
                         "with 48 lines in the form '1. bench handback progress line', increasing the line number "
                         "through 48. Put all text in the chat reply only.")
CHAT = "/v1/chat/completions"
HANDOFF_STATE = "/fixture/pi-handback"
HANDOFF_RELEASE = "/fixture/pi-handback-release"
PHYSICAL_REPLY_LIMIT = 256 * 1024


def sha(data):
    return hashlib.sha256(data).hexdigest()


def reject_tool_delta(calls):
    if not calls:
        return
    known_names = {"read", "grep", "find", "ls", "bash", "edit", "write"}
    require(isinstance(calls, list), "physical handback response attempted a tool call (malformed delta)")
    names = set()
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        if isinstance(name, str) and name in known_names:
            names.add(name)
    raise RuntimeError(f"physical handback response attempted a tool call (entries={len(calls)}, "
                       f"known names={','.join(sorted(names)) or 'none in first fragment'})")


def check_physical_handoff_request(body, step):
    task = (SEED, PHYSICAL_RETIRED_TASK, UPDATE)[step]
    users = [INITIAL_LEAD + WORKER_SCOPE + SEED]
    if step:
        users.append(RESUME_LEAD + WORKER_SCOPE + task)
    messages = body["messages"]
    require(body["model"] == MODEL and body["stream"] is True and body["reasoning_effort"] == "medium"
            and body.get("max_tokens") == 16384
            and body.get("stream_options") == {"include_usage": True}
            and [row["role"] for row in messages] == (["system", "user", "assistant", "user"] if step else ["system", "user"])
            and [message_text(row["content"]) for row in messages if row["role"] == "user"] == users
            and [message_text(row["content"]) for row in messages if row["role"] == "assistant"] == (["Saved."] if step else [])
            and not any(row.get("tool_calls") for row in messages),
            "physical Pi handback request changed its exact approved history, role or bounds")


class PhysicalHandoffBridge(PhysicalGufoBridge):
    @staticmethod
    def configure(bridge):
        bridge.handoff_release = threading.Event()
        bridge.handoff_released_ns = None
        bridge.handoff_physical = None
        bridge.handoff_request = None

    def do_GET(self):
        if self.path != HANDOFF_STATE:
            return super().do_GET()
        with self.server.guard:
            requests = list(zip(("seed", "retired", "recovered"), self.server.sessions))
            seen = bool(self.server.seed_outputs)
            released = self.server.handoff_release.is_set()
        self.reply({"requests": requests, "first_output_visible": seen, "released": released})

    def do_POST(self):
        try:
            if self.path == HANDOFF_RELEASE:
                with self.server.guard:
                    require(self.headers.get_all("Content-Length") == ["0"] and self.server.seed_outputs
                            and not self.server.handoff_release.is_set(), "the physical handback hold is not releasable")
                    self.server.handoff_released_ns = time.monotonic_ns()
                    self.server.handoff_release.set()
                return self.reply({"released": True})
            lengths = self.headers.get_all("Content-Length", [])
            session, = self.headers.get_all("X-Session-Id", [])
            require(self.path == CHAT and len(lengths) == 1 and re.fullmatch(r"[1-9][0-9]{0,5}", lengths[0])
                    and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", session)
                    and not any(name in self.headers for name in ("Expect", "Transfer-Encoding", "Authorization", "Cookie",
                                                                  "X-Api-Key", "X-HOS-Shared-Registration", "X-HOS-Shared-Worker")),
                    "physical handback refused the request envelope")
            raw = self.rfile.read(int(lengths[0]))
            require(len(raw) == int(lengths[0]), "physical handback refused an incomplete request")
            with self.server.guard:
                step = len(self.server.sessions)
                require(step < 3 and (not step or self.server.sessions[0] == session)
                        and (step != 2 or self.server.handoff_physical is not None),
                        "physical handback refused a repeat or another session")
                check_physical_handoff_request(json.loads(raw), step)
                self.server.sessions.append(session)
            if step == 1:
                return self.retired_turn(raw, session)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            GufoFixture.emit(self, "Saved." if step == 0 else ANSWER, "stop")
            self.wfile.write(b"data: [DONE]\n\n")
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                http.client.HTTPException, subprocess.SubprocessError) as error:
            self.server.errors.append(str(error))
            self.close_connection = True

    def retired_turn(self, raw, session):
        self.server.attest()
        with closing(http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=30)) as upstream:
            upstream.connect()
            self.server.attest()
            upstream.request("POST", CHAT, raw, {"Content-Type": "application/json", "X-Session-Id": session})
            with upstream.getresponse() as response:
                kind = response.getheader("Content-Type", "")
                request = response.getheader("X-Request-ID", "")
                require(response.status == 200 and kind.partition(";")[0].strip().lower() == "text/event-stream"
                        and re.fullmatch(r"r[1-9][0-9]{0,11}", request), "retired request did not reach native Gufo SSE")
                self.server.handoff_request = {"id": request, "body_bytes": len(raw), "body_sha256": sha(raw)}
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.end_headers()
                self.read_retired_stream(response)

    def read_retired_stream(self, response):
        raw_size, stopped, done_ns = 0, False, None
        terminal, text = bytearray(), []
        stream_sha = hashlib.sha256()
        while line := response.readline(8192):
            raw_size += len(line)
            require(raw_size <= PHYSICAL_REPLY_LIMIT and line.endswith(b"\n"), "physical handback SSE exceeded its bounds")
            stream_sha.update(line)
            if line.startswith(b"data:"):
                require(done_ns is None, "physical handback received data after the terminal event")
                data = line[5:].strip()
                if data == b"[DONE]":
                    done_ns = time.monotonic_ns()
                else:
                    chunk = json.loads(data)
                    require("error" not in chunk, "physical handback model emitted an SSE error")
                    for choice in chunk.get("choices", []):
                        delta = choice.get("delta", {})
                        reject_tool_delta(delta.get("tool_calls"))
                        if content := delta.get("content"):
                            text.append(content)
                            with self.server.guard:
                                self.server.seed_outputs.append(time.monotonic_ns())
                        stopped |= choice.get("finish_reason") == "stop"
            if done_ns is None:
                self.wfile.write(line)
            else:
                terminal.extend(line)
        answer = "".join(text)
        require(stopped and done_ns is not None and RETIRED_REPLY in answer
                and terminal.endswith((b"\n\n", b"\r\n\r\n")),
                "physical retired turn did not complete with the bounded marker")
        require(self.server.handoff_release.wait(25), "physical handback never released the native terminal event")
        with self.server.guard:
            self.server.handoff_physical = {"done_ns": done_ns, "response_sha256": stream_sha.hexdigest(),
                                            "answer_sha256": sha(answer.encode()), "response_bytes": raw_size}
        self.wfile.write(terminal)
        self.wfile.flush()


def verify_physical_handoff(bridge, invocation, result):
    physical = bridge.handoff_physical
    request = bridge.handoff_request
    require(result["verified"] and result["handback_generation"] == 3 and result["underlying_requests"] == 3
            and result["successor_report_ack_generation"] == 3 and result["retired_report_fenced"]
            and physical and request and physical["answer_sha256"] == result["retired_answer_sha256"],
            "the physical assistant output was not preserved in the retired Pi archive")
    started, claimed = result["handback_claim_ns"]
    first, last = bridge.seed_outputs[0], bridge.seed_outputs[-1]
    released = bridge.handoff_released_ns
    require(first < started <= claimed < released and first <= last <= physical["done_ns"],
            "physical output, approved claim and terminal release did not match")
    journal = subprocess.check_output(["journalctl", "--user", "-u", "hos-gpu.service", "--no-pager", "-o", "cat",
                                       "_SYSTEMD_INVOCATION_ID=" + invocation], text=True, timeout=6)
    lines = set(journal.splitlines())
    received = [line for line in lines if "event=received method=POST " in line]
    require(len(received) == 1
            and f"request={request['id']} event=received method=POST path={CHAT} body_bytes={request['body_bytes']}" in received[0]
            and any(f"request={request['id']} event=completed method=POST path={CHAT} status=200 " in line
                    and "outcome=completed" in line.split() for line in lines),
            "native Gufo journal did not prove exactly the one completed retired POST")
    return {"provider": "one native Gufo retired turn with scripted seed and successor",
            "gufo_invocation": invocation, "physical_request": request, "physical_response": physical,
            "first_physical_output_ns": first, "last_physical_output_ns": last, "terminal_event_released_ns": released,
            "physical_output_straddled_claim": first < started <= claimed < last,
            "physical_terminal_event_held_across_claim": True}


def archived_answer(payload):
    messages = [row["message"] for row in map(json.loads, payload.splitlines())
                if row.get("type") == "message" and row.get("message", {}).get("role") == "assistant"]
    require(len(messages) == 1 and messages[0].get("stopReason") == "stop",
            "retired Pi archive did not contain exactly one complete assistant response")
    return "".join(part["text"] for part in messages[0]["content"] if part["type"] == "text")


class Continuations:
    def __init__(self, host, session, *, committed_followup=False):
        self.host, self.session = host, session
        self.committed_followup = committed_followup

    def pi_reply(self, handler, body, session):
        steps = [(RETIRED_TASK, "retired"), (UPDATE, "recovered")]
        step = len(self.host.requests) - 1
        require(0 <= step < len(steps) and session == self.session, "unexpected continuation or native Pi UUID")
        task, label = steps[step]
        messages = body["messages"]
        users = [message_text(row["content"]) for row in messages if row["role"] == "user"]
        assistants = [message_text(row["content"]) for row in messages if row["role"] == "assistant"]
        expected_users = [INITIAL_LEAD + WORKER_SCOPE + SEED]
        expected_assistants = ["Saved."]
        if step == 1 and self.committed_followup:
            expected_users.append(RESUME_LEAD + WORKER_SCOPE + RETIRED_TASK)
            expected_assistants.append(RETIRED_REPLY)
        require(users == [*expected_users, RESUME_LEAD + WORKER_SCOPE + task]
                and assistants == expected_assistants and not any(row.get("tool_calls") for row in messages),
                "the provider did not see exactly the committed conversation and this approved prompt")
        self.host.requests.append((label, session))
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        if step == 0:
            handler.emit(RETIRED_REPLY[:8])
            self.host.continuation_active.set()
            require(self.host.continue_reply.wait(8), "the private retired turn was not released")
            handler.emit(RETIRED_REPLY[8:], "stop")
        else:
            handler.emit(ANSWER, "stop")
        handler.wfile.write(b"data: [DONE]\n\n")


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


def kill_after_append(hos, host, worker, started, registration, transcript, original, custody_check):
    """Stop only the Herdr worker parent so its isolated Pi child can finish the append first."""
    pid = started["pid"]
    require(type(pid) is int and pid > 1, "invalid private worker PID")
    descriptor = os.pidfd_open(pid)
    stopped, killed = False, False
    keys = ("pid", "address", "labels", "cwd")

    def same_parent():
        current = worker()
        return (current["state"] == "live" and all(current[key] == started[key] for key in keys)
                and hos.proc_start(pid, live=True) == registration["start"])

    def parent_stopped():
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "T"

    try:
        require(same_parent(), "the private native worker or process start changed before the injected death")
        signal.pidfd_send_signal(descriptor, signal.SIGSTOP)
        stopped = True
        wait_for(parent_stopped, "the native worker parent did not stop", timeout=4)
        host.continue_reply.set()
        lock = transcript.parent.parent / "run.lock"

        def settled_append():
            with lock.open("rb") as assignment:
                try:
                    fcntl.flock(assignment, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return None
                full = transcript.read_bytes()
                suffix = full[len(original):]
                require(full.startswith(original) and full.endswith(b"\n")
                        and RETIRED_TASK.encode() in suffix and RETIRED_REPLY.encode() in suffix,
                        "the native child did not finish its exact uncommitted append")
                return full

        appended = wait_for(settled_append, "the native child did not release its assignment lock", timeout=6)
        require(same_parent() and parent_stopped() and host.held(host.lease_names[-1]),
                "the stopped native parent or worktree lease changed before death")
        custody_check()
        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
        killed = True
        return appended
    finally:
        if stopped and not killed:
            with suppress(ProcessLookupError):
                signal.pidfd_send_signal(descriptor, signal.SIGCONT)
        os.close(descriptor)


def same_owner_trial(*, hos, host, checkout, controller, authorize, arguments, finished,
                     owner_env, seed, report, custody, transcript, original):
    """Fence a pending Stop and recover an interrupted Pi append within the same generation."""
    project, holder, generation = (owner_env[key] for key in ("HOS_SUPERVISOR_PROJECT", "HOS_SUPERVISOR_ID",
                                                               "HOS_SUPERVISOR_GEN"))
    pin = ("--holder", holder, "--generation", generation)
    owner = controller("check", *pin)
    require(owner == {"managed": True, "ok": True, "holder": holder, "generation": int(generation), "state": "active"},
            "same-owner fixture requires the exact active seed holder")
    sid = custody["session"]
    info = transcript.stat()
    evidence = [len(original), info.st_dev, info.st_ino, sha(original)]
    require(custody["generation"] == int(generation) and custody["evidence"] == evidence,
            "the first committed report did not seal the exact native session under this holder")
    host.native_scope = Continuations(host, sid)
    follow = arguments("pi-interrupted-same-owner", "scope-pi-same-owner-interrupted", RETIRED_TASK,
                       resume_action_id=seed["action_id"], session_id=sid)
    retry = arguments("pi-retry-same-owner", "scope-pi-same-owner-retry", UPDATE,
                      resume_action_id=seed["action_id"], session_id=sid)
    state = transcript.parent.parent
    intent_path = state / "continuation-intent.json"
    archived_path = state / f"retired-{hos.managed_pi_action_id(project, follow['action_id'])}.jsonl"
    archive_seal = archived_path.with_suffix(".jsonl.sha256")

    def unfenced_custody():
        require(controller("check", *pin) == owner and controller("inbox") == [report]
                and controller("pi-custody", seed["action_id"]) == custody
                and controller("pi-custody", follow["action_id"], check=False).returncode == 2
                and host.requests == [("seed", sid), ("retired", sid)] and not host.errors,
                "worker death changed current authority, seed custody, or native request cardinality")

    authorize(follow, owner_env)
    try:
        with adapter(owner_env) as (_, call):
            running = call("hos_spawn", follow)
            require(running["state"] == "applied" and host.continuation_active.wait(6),
                    "the approved same-owner Pi turn did not reach its held native provider")
            address = running["reference"].split(":")[1]

            def worker():
                return json.loads(run(HC, "get", address, "--json").stdout)

            started = worker()
            (registration,) = hos.shared_registry()
            require(started["state"] == "live" and started["parent"] is None and started["pid"] == registration["pid"]
                    and running["holder"] == holder and running["generation"] == int(generation)
                    and registration["pi"]["authority"]["action_id"] == follow["action_id"],
                    "the interrupted worker was outside the exact owner and generation")
            intent = json.loads(intent_path.read_bytes())
            require(intent["action_id"] == follow["action_id"] and intent["source_action_id"] == seed["action_id"]
                    and intent["reference"] == running["reference"] and intent["evidence"] == evidence
                    and intent["session"] == sid and intent["job"] == custody["job"]
                    and intent["generation"] == int(generation)
                    and intent["payload_sha256"] == running["payload_sha256"],
                    "the durable native append intent did not pin the original custody and worker")
            stop_id = "pi-interrupted-same-owner-stop"
            stop = {"action_id": stop_id, "spawn_action_id": follow["action_id"]}
            stop_payload = {"reference": running["reference"], "spawn_action_id": follow["action_id"]}
            stop_digest = sha(json.dumps(stop_payload, sort_keys=True, separators=(",", ":")).encode())
            stop_args = (stop_id, *pin, "--kind", "cancel", "--target", f"terminal:{running['reference']}",
                         "--payload-sha256", stop_digest)
            require(controller("action-approve", *stop_args)["state"] == "approved",
                    "the separate Stop did not receive its exact approval")
            grant = controller("action-reserve", *stop_args)
            pending = grant["action"]
            transfer = controller("transfer", "--to", "codex:successor", check=False)
            require(grant["granted"] is True and pending["state"] == "reserved" and pending["reference"] is None
                    and call("hos_cancel", stop) == pending and worker()["state"] == "live"
                    and not host.continue_reply.is_set() and transfer.returncode == 4 and stop_id in transfer.stderr,
                    "a spent Stop grant interrupted the held request or failed to fence transfer")
            appended = kill_after_append(hos, host, worker, started, registration, transcript, original, unfenced_custody)
            tombstone = finished(running, succeeds=False)
            require(tombstone["state"] == "finished" and tombstone["reason"] in {"exited", "killed"}
                    and all(tombstone[key] == started[key] for key in ("pid", "address", "cwd", "labels", "argv")),
                    "the killed worker did not leave its exact native Herdr tombstone")
            wait_for(lambda: not hos.shared_registry() and not host.held(host.lease_names[-1]),
                     "killed native worker registration or worktree lease survived")
            require(transcript.read_bytes() == appended and not archived_path.exists()
                    and json.loads(intent_path.read_bytes()) == intent and call("hos_spawn", follow) == running
                    and controller("action-status", retry["action_id"], check=False).returncode == 2,
                    "worker death restored early, changed intent, redelivered, or silently approved recovery")
            unfenced_custody()
            require(call("hos_cancel", stop) == pending and controller("action-status") == pending,
                    "observing the original terminal exit consumed or redelivered the pending Stop")
            hos.verify_managed_pi_worker_death(intent, checkout)
            settlement = ("action-resolve", stop_id, *pin, "--outcome", "applied", "--reference", running["reference"])
            wrong_reference = f"{running['reference'].split(':')[0]}:{'t0' if address != 't0' else 't1'}"
            wrong = controller(*settlement[:-1], wrong_reference, check=False)
            require(wrong.returncode != 0 and controller("action-status") == pending,
                    "a different terminal resolved the pending Stop")
            settled = controller(*settlement)
            require(settled["state"] == "applied" and settled["reference"] == running["reference"]
                    and controller(*settlement) == call("hos_cancel", stop) == settled
                    and controller("action-status") is None and worker() == tombstone,
                    "Stop settlement changed the original native terminal or delivered twice")
            stop_events = [row["event"] for row in controller("journal") if row["event"].startswith("action_")
                           and json.loads(row["detail"]).get("id") == stop_id]
            require(stop_events == ["action_approved", "action_reserved", "action_applied"],
                    "Stop retry recorded a duplicate grant or settlement")

            consent = authorize(retry, owner_env)
            require(consent["state"] == "approved" and consent["holder"] == holder and consent["generation"] == int(generation),
                    "fresh continuation did not receive one explicit approval from the same holder")
            resumed = call("hos_spawn", retry)
            completed = finished(resumed, succeeds=None)
            if completed["exit_code"] != 0:
                screen = run(HC, "read", completed["address"], check=False).stdout
                if "pi-continuation-recovery is unavailable" in screen:
                    proof = controller("pi-continuation-recovery", *pin, "--action", retry["action_id"],
                                       "--prior-action", follow["action_id"], "--reference", running["reference"],
                                       "--worker-reference", resumed["reference"], "--prior-payload-sha256",
                                       running["payload_sha256"], "--source-action", seed["action_id"], "--session", sid,
                                       "--job", custody["job"], "--evidence", json.dumps(evidence), check=False)
                    if proof.returncode == 4 and "exact retired spawn" in proof.stderr:
                        unfenced_custody()
                        require(transcript.read_bytes() == appended and not archived_path.exists()
                                and controller("pi-custody", retry["action_id"], check=False).returncode == 2,
                                "released same-generation refusal changed the native append or accepted custody")
                        raise RuntimeError("Released HOS reproduced the same-owner worker-death gap: recovery proof "
                                           f"refused generation {generation} without a third request "
                                           f"(tombstone {tombstone['reason']}/{tombstone['exit_code']}, "
                                           f"seed {len(original)} bytes {sha(original)}, append {len(appended)} bytes {sha(appended)})")
                raise RuntimeError(f"Fresh same-owner continuation did not recover: {screen[-1800:]}")
            late = controller("report", "--id", hos.managed_pi_action_id(project, follow["action_id"]),
                              "--worker", follow["name"], "--text", RETIRED_REPLY, "--spawn", follow["action_id"],
                              "--reference", running["reference"], *pin,
                              "--pi-custody", json.dumps({"job": custody["job"], "session": sid, "evidence": evidence}),
                              check=False)
            require(late.returncode == 3 and "managed Pi worker has been retired" in late.stderr,
                    "the retired action could still report under the current owner")
            recovered = controller("pi-custody", retry["action_id"])
            reports = controller("inbox")
            final = transcript.read_bytes()
            require(call("hos_spawn", retry) == resumed and worker() == tombstone and controller("check", *pin) == owner
                    and recovered["generation"] == int(generation) and recovered["session"] == sid
                    and recovered["job"] == custody["job"] and recovered["reference"] == resumed["reference"]
                    and recovered["evidence"] == [len(final), info.st_dev, info.st_ino, sha(final)]
                    and final.startswith(original) and RETIRED_TASK.encode() not in final and RETIRED_REPLY.encode() not in final
                    and archived_path.read_bytes() == appended and archive_seal.read_text() == f"{sha(appended)} {len(appended)}\n"
                    and all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (archived_path, archive_seal))
                    and not intent_path.exists() and len(reports) == 2 and reports[0] == report
                    and reports[1]["id"] == recovered["report_id"] and ANSWER in reports[1]["body"]
                    and controller("pi-custody", follow["action_id"], check=False).returncode == 2
                    and host.requests == [("seed", sid), ("retired", sid), ("recovered", sid)] and not host.errors
                    and not hos.shared_registry() and not host.held(host.lease_names[-1])
                    and not run("git", "status", "--porcelain", cwd=checkout).stdout,
                    "fresh approval did not recover exact native Pi custody within the same owner generation")
            report_ids = [item["id"] for item in reports]
            for report_id in report_ids:
                require(controller("ack", report_id, *pin) == {"id": report_id, "acked": True}
                        and controller("ack", report_id, *pin) == {"id": report_id, "already_acked": True},
                        "the original or recovered report did not acknowledge idempotently")
            acknowledgments = [json.loads(row["detail"])["id"] for row in controller("journal") if row["event"] == "ack"]
            require(acknowledgments == report_ids and not controller("inbox", "--unacked"),
                    "report acknowledgment changed custody or produced a duplicate journal event")
    finally:
        host.continue_reply.set()

    return {"verified": True, "provider": "scripted CPU", "native_session": sid, "same_owner_generation": int(generation),
            "unchanged_owner": True, "tombstone_reason": tombstone["reason"], "tombstone_exit_code": tombstone["exit_code"],
            "interrupted_reference": running["reference"], "applied_retry_reference": resumed["reference"],
            "interrupted_report_absent": True, "late_retired_report_fenced": True,
            "pending_stop_replayed_without_delivery": True, "settled_stop_id": stop_id, "stop_journal": stop_events,
            "committed_report": report["id"], "recovered_report": recovered["report_id"],
            "acknowledged_reports": acknowledgments,
            "fresh_approval_recovered_once": True, "underlying_requests": len(host.requests),
            "committed_prefix": {"bytes": len(original), "sha256": sha(original)},
            "sealed_uncommitted_append": {"bytes": len(appended), "sha256": sha(appended)}}


def trial(*, hos, host, repo, checkout, controller, authorize, arguments, finished,
          cloud_env, local_env, attempt, parent, seed, follow, report, custody, transcript, original, worker_death=False,
          report_commit_reply_loss=False, physical_handoff=False):
    cloud, local = cloud_env["HOS_SUPERVISOR_ID"], local_env["HOS_SUPERVISOR_ID"]
    sid = custody["session"]
    retired_task = PHYSICAL_RETIRED_TASK if physical_handoff else RETIRED_TASK
    follow = dict(follow, task=retired_task)
    if not physical_handoff:
        host.native_scope = Continuations(host, sid, committed_followup=report_commit_reply_loss)

    def requests():
        if physical_handoff:
            return [tuple(item) for item in physical_rpc(HANDOFF_STATE)["requests"]]
        return host.requests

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
    barrier = Path.home() / ".pi-report-handback" if report_commit_reply_loss else None
    if barrier is not None:
        barrier.mkdir(mode=0o700)
    pending_reports = [report]
    authorize(follow, local_env)
    try:
        with adapter(local_env) as (old_adapter, old_call):
            running = old_call("hos_spawn", follow)
            require(running["state"] == "applied", "approved native Pi was not applied")
            if physical_handoff:
                wait_for(lambda: physical_rpc(HANDOFF_STATE)["first_output_visible"],
                         "the approved retired turn produced no native Gufo output", timeout=30)
            else:
                require(host.continuation_active.wait(6), "approved native Pi did not reach the held private provider")
            address = running["reference"].split(":")[1]

            def worker():
                return json.loads(run(HC, "get", address, "--json").stdout)

            started = worker()
            (registration,) = hos.shared_registry()
            require(started["state"] == "live" and started["parent"] == parent["address"]
                    and started["pid"] == registration["pid"] and registration["pi"]["authority"]["generation"] == 2
                    and registration["pi"]["authority"]["action_id"] == follow["action_id"]
                    and requests() == [("seed", sid), ("retired", sid)], "wrong running Pi session or authority")

            def stays_live():
                current = worker()
                if physical_handoff:
                    waiting = not physical_rpc(HANDOFF_STATE)["released"]
                else:
                    waiting = not ((barrier / "release").exists() if barrier is not None else host.continue_reply.is_set())
                require(current["state"] == "live" and all(current[k] == started[k] for k in ("pid", "address", "labels", "cwd"))
                        and waiting, "handback changed or released the pinned worker")
                if barrier is not None or physical_handoff:
                    require(host.held(host.lease_names[-1]), "the worker released its worktree before recovering the commit")

            saved = controller("handover-save", *local_pin, "--expect-sequence", "0", data=json.dumps(checkpoint))
            common = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", str(saved["sequence"]))
            if barrier is not None:
                host.continue_reply.set()
                marker = barrier / "committed.json"
                wait_for(marker.is_file, "the generation-2 worker report did not reach the post-commit barrier", timeout=6)
                committed = controller("pi-custody", follow["action_id"])
                committed_tail = transcript.read_bytes()
                pending_reports = controller("inbox", "--unacked")
                require(len(pending_reports) == 2 and pending_reports[0] == report,
                        "the committed continuation did not add exactly one pending report")
                pending = pending_reports[1]
                require(json.loads(marker.read_text()) == {"id": pending["id"], "duplicate": False}
                        and pending["generation"] == 2 and RETIRED_REPLY in pending["body"]
                        and committed["reference"] == running["reference"] and committed["report_id"] == pending["id"]
                        and committed["worker"] == follow["name"] and committed["generation"] == 2
                        and committed["report_sha256"] == sha(pending["body"].encode())
                        and committed["session"] == sid and committed["job"] == custody["job"]
                        and committed["evidence"] == [len(committed_tail), info.st_dev, info.st_ino, sha(committed_tail)]
                        and committed_tail.startswith(original) and RETIRED_REPLY.encode() in committed_tail[len(original):],
                        "the gate did not hold the exact committed Pi continuation reply and transcript")
                stays_live()
            staged = controller("handback-stage", *common, "--holder", local, "--recovery-signal", str(recovery["id"]),
                                "--pending", "preserve", "--approve")
            require(staged["owner"]["state"] == "managed_handback_pending", "controller did not stage exact managed handback")
            stays_live()
            claim_started_ns = time.monotonic_ns()
            moved = controller("handback-claim", *common, "--holder", cloud, "--approve")
            claim_completed_ns = time.monotonic_ns()
            require((moved["owner"]["holder"], moved["owner"]["generation"], moved["owner"]["state"]) == (cloud, 3, "active"),
                    "controller did not grant the next generation")
            stays_live()
            old_call("hos_spawn", follow, fenced=True)
            old_adapter.kill()
            require(old_adapter.wait(timeout=4) == -signal.SIGKILL, "the exact private adapter did not terminate")

        latest = dict(cloud_env, HOS_SUPERVISOR_GEN="3", HOS_HANDOVER_ARTIFACT_ROOT=str(artifacts))
        with adapter(latest) as (new_adapter, new_call):
            require(new_adapter.pid != old_adapter.pid and new_call("hos_inbox", {}) == pending_reports,
                    "replacement adapter did not preserve the newly authorized owner's inbox")
            verified = new_call("hos_handover", {"verify": True})
            require(verified["handover"]["checkpoint"] == checkpoint and verified["verification"]["plan"]["status"] == "verified",
                    "replacement adapter did not read the pinned verified checkpoint")
            code, refusal = gateway_call(hos.PI_SHARED_CHAT, method="POST",
                                         headers=registration_headers(hos, registration["name"], registration["pi"]["token"]))
            require(code == 503 and b"registration is absent or stale" in refusal and len(requests()) == 2,
                    "old live Pi registration was accepted for a new request")
            stays_live()
            held = transcript.read_bytes()
            require(held.startswith(original), "the admitted Pi turn rewrote the committed seed")
            audit_id = hos.managed_pi_action_id(local_env["HOS_SUPERVISOR_PROJECT"], follow["action_id"])
            audit_path = transcript.parent.parent / f"retired-{audit_id}.jsonl"

            if barrier is not None:
                (barrier / "release").touch()
                completed = finished(running)
                wait_for(lambda: not hos.shared_registry() and not host.held(host.lease_names[-1]),
                         "the committed worker registration or worktree lease survived")
                require(json.loads((barrier / "retry.json").read_text()) == {"code": 3, "empty_reply": True}
                        and (completed["pid"], completed["address"]) == (started["pid"], started["address"])
                        and controller("inbox", "--unacked") == pending_reports
                        and controller("pi-custody", seed["action_id"]) == custody
                        and controller("pi-custody", follow["action_id"]) == committed
                        and transcript.read_bytes() == committed_tail
                        and (transcript.stat().st_dev, transcript.stat().st_ino) == (info.st_dev, info.st_ino)
                        and not audit_path.exists(), "the fenced retry changed durable custody or discarded committed bytes")
                require(controller("ack", pending["id"], *local_pin, check=False).returncode == 3
                        and new_call("hos_ack", {"id": pending["id"]}) == {"id": pending["id"], "acked": True}
                        and new_call("hos_ack", {"id": pending["id"]}) == {"id": pending["id"], "already_acked": True},
                        "the exact pending report was not acknowledged once by the new owner")
                retry = arguments("pi-after-handback", "scope-pi-after-handback", UPDATE,
                                  resume_action_id=follow["action_id"], session_id=sid)
                authorize(retry, latest)
                successor = new_call("hos_spawn", retry)
                finished(successor)
                recovered = controller("pi-custody", retry["action_id"])
                final = transcript.read_bytes()
                reports = controller("inbox")
                events = [row["event"] for row in controller("journal") if row["event"] in {"report", "ack"}
                          and json.loads(row["detail"]).get("id") == pending["id"]]
                require(len(reports) == 3 and reports[0] == report and reports[1]["id"] == pending["id"]
                        and reports[1]["body"] == pending["body"] and reports[1]["acked_generation"] == 3
                        and events == ["report", "ack"] and reports[2]["id"] == recovered["report_id"]
                        and ANSWER in reports[2]["body"] and recovered["session"] == sid and recovered["job"] == custody["job"]
                        and recovered["reference"] == successor["reference"] and recovered["generation"] == 3
                        and recovered["evidence"] == [len(final), info.st_dev, info.st_ino, sha(final)]
                        and final.startswith(committed_tail) and not audit_path.exists()
                        and host.requests == [("seed", sid), ("retired", sid), ("recovered", sid)] and not host.errors
                        and not hos.shared_registry() and not host.held(host.lease_names[-1])
                        and not run("git", "status", "--porcelain", cwd=checkout).stdout,
                        "the next owner did not continue from the exact committed Pi turn without duplicate effects")
                return {"verified": True, "provider": "scripted CPU", "native_session": sid,
                        "handback_generation": 3, "committed_reply_lost_after_handback": True, "old_retry_fenced": True,
                        "committed_report": pending["id"], "acknowledgment_generation": 3, "report_ack_journal": events,
                        "committed_turn": {"bytes": len(committed_tail), "sha256": sha(committed_tail)},
                        "recovered_turn": {"bytes": len(final), "sha256": sha(final)}, "same_transcript_inode": True,
                        "successor_report": recovered["report_id"], "underlying_requests": len(host.requests),
                        "registration_and_worktree_lock_released": True}

            def original_custody():
                require(controller("inbox") == [report]
                        and controller("pi-custody", seed["action_id"]) == custody
                        and controller("pi-custody", follow["action_id"], check=False).returncode == 2
                        and (transcript.stat().st_dev, transcript.stat().st_ino) == (info.st_dev, info.st_ino)
                        and requests() == [("seed", sid), ("retired", sid)] and not host.errors,
                        "the retired native append changed accepted custody or submitted another request")

            if worker_death:
                appended = kill_after_append(hos, host, worker, started, registration, transcript, original, original_custody)
            elif physical_handoff:
                require(physical_rpc(HANDOFF_RELEASE, method="POST") == {"released": True},
                        "the retired native response did not release after the approved claim")
            else:
                host.continue_reply.set()
            retired = finished(running, succeeds=False)
            require((retired["pid"], retired["address"]) == (started["pid"], started["address"]),
                    "a different private terminal retired")
            wait_for(lambda: not hos.shared_registry() and not host.held(host.lease_names[-1]),
                     "retired native worker registration or worktree lease survived")
            original_custody()
            if worker_death:
                require(transcript.read_bytes() == appended and not audit_path.exists(),
                        "the killed worker published or restored before a new approval")
            else:
                screen = run(HC, "read", address, check=False).stdout
                restored = transcript.read_bytes()
                archived = audit_path.read_bytes()
                require("fenced" in screen.lower() and restored == original and archived.startswith(held)
                        and retired_task.encode() in archived[len(original):] and RETIRED_REPLY.encode() in archived[len(original):]
                        and stat.S_IMODE(audit_path.stat().st_mode) == 0o600,
                        "retired Pi report, committed prefix or owner-only audit did not match")

            retry = arguments("pi-after-handback", "scope-pi-after-handback", UPDATE,
                              resume_action_id=seed["action_id"], session_id=sid)
            authorize(retry, latest)
            retry_action = new_call("hos_spawn", retry)
            retry_terminal = finished(retry_action, succeeds=None if worker_death else True)
            if worker_death and retry_terminal["exit_code"] != 0:
                screen = run(HC, "read", retry_terminal["address"], check=False).stdout
                if "Scoped Pi source session changed since the approved completion" in screen:
                    original_custody()
                    require(transcript.read_bytes() == appended and not audit_path.exists()
                            and controller("pi-custody", retry["action_id"], check=False).returncode == 2,
                            "release refusal did not preserve the exact uncommitted native append")
                    raise RuntimeError("Released HOS reproduced the stale native Pi tail: exact seed resume refused with "
                                       f"no third request (seed {len(original)} bytes {sha(original)}, "
                                       f"append {len(appended)} bytes {sha(appended)})")
                raise RuntimeError(f"Fresh approved Pi continuation did not recover: {screen[-1800:]}")
            recovered = controller("pi-custody", retry["action_id"])
            reports = controller("inbox")
            final = transcript.read_bytes()
            if worker_death:
                archived = audit_path.read_bytes()
                restored = final[:len(original)]
                require(archived == appended and stat.S_IMODE(audit_path.stat().st_mode) == 0o600,
                        "recovery did not archive the exact append left by the dead worker")
            require(recovered["session"] == sid and recovered["job"] == custody["job"]
                    and recovered["reference"] == retry_action["reference"] and recovered["generation"] == 3
                    and recovered["evidence"] == [len(final), info.st_dev, info.st_ino, sha(final)]
                    and final.startswith(original) and retired_task.encode() not in final and RETIRED_REPLY.encode() not in final
                    and audit_path.read_bytes() == archived and len(reports) == 2 and reports[0] == report
                    and reports[1]["id"] == recovered["report_id"] and ANSWER in reports[1]["body"]
                    and requests() == [("seed", sid), ("retired", sid), ("recovered", sid)] and not host.errors
                    and not hos.shared_registry() and not host.held(host.lease_names[-1])
                    and not run("git", "status", "--porcelain", cwd=checkout).stdout,
                    "new owner did not resume the original native UUID with only committed memory")
            successor = reports[1]
            report_id = successor["id"]
            require(controller("ack", report_id, *local_pin, check=False).returncode == 3
                    and new_call("hos_ack", {"id": report_id}) == {"id": report_id, "acked": True}
                    and new_call("hos_ack", {"id": report_id}) == {"id": report_id, "already_acked": True},
                    "the successor's exact report was not acknowledged once by the active owner")
            events = [row["event"] for row in controller("journal") if row["event"] in {"report", "ack"}
                      and json.loads(row["detail"]).get("id") == report_id]
            prior, acknowledged = controller("inbox")
            require(prior == report and acknowledged["acked_at"] > 0
                    and acknowledged == {**successor, "acked_by": cloud, "acked_generation": 3,
                                         "acked_at": acknowledged["acked_at"]}
                    and new_call("hos_inbox", {"unacked": True}) == [report] and events == ["report", "ack"],
                    "durable report readback or acknowledgment journal changed")
    finally:
        host.continue_reply.set()
        if barrier is not None:
            (barrier / "release").touch()

    return {"verified": True, "provider": "physical handback relay" if physical_handoff else "scripted CPU",
            "native_session": sid, "committed_report": report["id"],
            "retired_turn_reference": running["reference"], "applied_retry_reference": retry_action["reference"],
            "handback_generation": 3, "admitted_worker_survived_owner_and_adapter_change": True,
            "old_registration_refused_new_request": True,
            "new_owner_could_resume_committed_session": True, "underlying_requests": len(requests()),
            "no_retired_content_on_recovery": True, "recovered_report": recovered["report_id"],
            "successor_report_ack_generation": 3, "successor_report_journal": events,
            "committed_seed": {"bytes": len(original), "sha256": sha(original)},
            "held_turn": {"bytes": len(held), "sha256": sha(held)},
            "archived_retired_turn": {"bytes": len(archived), "sha256": sha(archived)},
            "restored_prefix": {"bytes": len(restored), "sha256": sha(restored)},
            "recovered_turn": {"bytes": len(final), "sha256": sha(final)},
            **({"handback_claim_ns": [claim_started_ns, claim_completed_ns],
                "retired_answer_sha256": sha(archived_answer(archived[len(original):]).encode())}
               if physical_handoff else {}),
            **({"exact_retired_worker_killed_after_native_append": True,
                "worktree_lock_held_until_worker_death": True, "killed_worker_report_absent": True,
                "uncommitted_native_append": {"bytes": len(appended), "sha256": sha(appended)}}
               if worker_death else {"retired_report_fenced": True})}
