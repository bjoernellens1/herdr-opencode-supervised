#!/usr/bin/env python3
"""Verify capture of one Claude Code rollout produced with a private scripted provider."""

import argparse
import contextlib
import errno
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import uuid


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
PROJECT, TASK, ASSIGNMENT = "claude-handover-fixture", "native-proof", "claude-owner"
MODEL = "claude-sonnet-4-6"
USER_TEXT = "Synthetic private request for the Claude native handover fixture."
ASSISTANT_TEXT = "Synthetic private response carried only in the Claude native transcript."
RESUME_TEXT = "Resume the approved checkpoint and acknowledge the pending fixture report."
RESUME_REPLY = "Approved native continuation recorded."
RESUME_REPORT = "fixture-native-pending-report"
RESUME_BODY = "The local reviewer left this exact pending evidence."
RESUME_FENCED_REPLY = "The private HOS tools refused this session."


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class FixtureMessages(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if self.path.split("?", 1)[0] != "/v1/messages" or not 1 <= size <= 512 * 1024:
            return self.send_error(404)
        payload = json.loads(self.rfile.read(size))
        messages = payload.get("messages", [])
        if not any(row.get("role") == "user" and USER_TEXT in json.dumps(row.get("content")) for row in messages):
            return self.send_error(400)
        message = {"id": "msg_fixture", "type": "message", "role": "assistant", "model": MODEL,
                   "content": [], "stop_reason": None, "stop_sequence": None,
                   "usage": {"input_tokens": 13, "output_tokens": 0}}
        frames = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": ASSISTANT_TEXT}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
             "usage": {"output_tokens": 7}},
            {"type": "message_stop"},
        ]
        if payload.get("stream") is True:
            data = "".join(f"event: {row['type']}\ndata: {json.dumps(row)}\n\n" for row in frames).encode()
            content_type = "text/event-stream"
        else:
            message.update(content=[{"type": "text", "text": ASSISTANT_TEXT}], stop_reason="end_turn")
            data = json.dumps(message).encode()
            content_type = "application/json"
        self.server.requests += 1
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def require_private_runtime(outside_netns):
    require(outside_netns != os.readlink("/proc/self/ns/net")
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "Claude fixture requires private loopback and no accelerator nodes")


class FixtureQuotaMessages(FixtureMessages):
    def do_POST(self):
        if self.headers.get("x-api-key") != "synthetic-private-fixture-key":
            return self.send_error(403)
        if not self.server.reject:
            return super().do_POST()
        size = int(self.headers.get("Content-Length", 0))
        if self.path.split("?", 1)[0] != "/v1/messages" or not 1 <= size <= 512 * 1024:
            return self.send_error(400)
        self.rfile.read(size)
        self.server.requests += 1
        data = b'{"type":"error","error":{"type":"rate_limit_error","message":"synthetic private rate limit"}}'
        self.send_response(429)
        self.send_header("Content-Type", "application/json")
        self.send_header("Retry-After", "0")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class FixtureResumeMessages(FixtureMessages):
    def do_POST(self):
        self.server.posts += 1
        if self.server.phase == "initial":
            return super().do_POST()
        try:
            self.script_resume()
        except (KeyError, ValueError, RuntimeError) as exc:
            self.server.error = str(exc)
            self.send_error(400)

    def script_resume(self):
        size = int(self.headers.get("Content-Length", 0))
        require(self.path.split("?", 1)[0] == "/v1/messages" and 1 <= size <= 512 * 1024,
                "unexpected native resume request")
        payload = json.loads(self.rfile.read(size))
        require(payload.get("stream") is True, "native resume requires streamed tool calls")
        transcript = payload["messages"]
        wire = json.dumps(transcript)
        require(all(marker in wire for marker in (ASSISTANT_TEXT, RESUME_TEXT)), "native resume omitted prior session")
        tools = [("hos_handover", {"verify": True}), ("hos_inbox", {"unacked": True}),
                 ("hos_ack", {"id": RESUME_REPORT})]
        scoped_worker = self.server.operator_approved is not None and self.server.worker_spawn is not None
        if scoped_worker:
            tools.append(("hos_spawn", self.server.worker_spawn))
            if self.server.worker_trial is not None:
                tools.extend((("hos_inbox", {"unacked": True}), ("hos_ack", None)))
        retry_ack = scoped_worker and self.server.lose_ack_reply
        if retry_ack:
            tools.append(("hos_ack", None))
        step = self.server.step
        fenced = self.server.expect_fenced
        artifact = self.server.resume_artifact
        if self.server.operator_approved is not None:
            artifact = self.operator_attestation()
            if self.server.worker_trial is not None:
                self.server.worker_trial.check_scope(artifact.parent, self.server.operator_observed[2])
        if artifact is not None:
            require(artifact.exists() == (not fenced), "native resume hook published the wrong launch receipt state")
            advertised = {tool["name"] for tool in payload["tools"] if tool["name"].startswith("mcp__hos__")}
            require(advertised == {f"mcp__hos__{name}" for name, _ in tools}, "resume exposed unexpected HOS tools")
            if scoped_worker and self.server.worker_spawn.get("native_report") is True:
                tool, = [tool for tool in payload["tools"] if tool["name"] == "mcp__hos__hos_spawn"]
                schema = tool["input_schema"]
                require(set(schema["properties"]) == set(schema["required"]) == set(self.server.worker_spawn)
                        and schema["properties"]["role"]["enum"] == ["explorer"]
                        and schema["properties"]["native_report"]["enum"] == [True],
                        "Claude received worker authority beyond the approved native NPU tool")
        if step:
            matching = [part for row in transcript for part in row.get("content", [])
                        if isinstance(part, dict) and part.get("type") == "tool_result"
                        and part.get("tool_use_id") == f"toolu_fixture_{step}"]
            require(len(matching) == 1, f"step {step} tool result count: {len(matching)}")
            result = matching[0]
            content = result["content"]
            outputs = ([content.strip()] if isinstance(content, str)
                       else [block["text"].strip() for block in content if block.get("type") == "text"])
            # Claude can append its own token accounting to an MCP result on the wire.
            outputs = [re.sub(r"\s*<system-reminder>\s*<total_tokens>\d+ tokens left</total_tokens>"
                              r"\s*</system-reminder>\s*$", "", text) for text in outputs]
            if fenced or (scoped_worker and step == 4 and self.server.worker_trial is None):
                output = outputs[0] if len(outputs) == 1 else ""
                expected_error = ("FENCED: Claude resume lacks a valid attestation for this launch" if fenced
                                  else "FENCED: resumed Pi request does not match the approved launch")
                require(result.get("is_error") and output == expected_error,
                        f"native refusal differed for {tools[step - 1][0]}")
            elif retry_ack and step == 6:
                require(result.get("is_error") and outputs == [
                    "Acknowledgment outcome is unknown. Retry hos_ack with the same report ID."
                ], "lost acknowledgment reply was not marked uncertain")
                self.server.committed_ack = self.server.observe_ack(self.server.worker_report)
            else:
                require(not result.get("is_error"), "native resume tool failed")
                payloads = [text for text in outputs if text.startswith(("{", "["))]
                require(len(payloads) == 1, f"step {step} should carry one JSON tool receipt")
                evidence = json.loads(payloads[0])
                if step == 1:
                    require(evidence["verification"] == {"plan": {"status": "verified"}, "evidence": {}}
                            and evidence["handover"]["checkpoint"] == self.server.checkpoint
                            and evidence["owner"]["generation"] == 3, "native resume received a different checkpoint")
                elif step == 2:
                    report, = evidence
                    require(report["id"] == RESUME_REPORT and report["body"] == RESUME_BODY
                            and report["generation"] == 2, "native resume received a different report")
                elif step == 3:
                    require(evidence == {"id": RESUME_REPORT, "acked": True}, "native resume did not acknowledge")
                elif step == 4:
                    self.server.worker_trial.check_spawn(evidence)
                    self.server.worker_proof, self.server.worker_report = self.server.worker_trial.finish(RESUME_REPORT)
                elif step == 5:
                    require(evidence == [self.server.worker_report], "Claude received a different worker report")
                else:
                    status = "already_acked" if retry_ack else "acked"
                    require(evidence == {"id": self.server.worker_report["id"], status: True},
                            "Claude did not acknowledge the exact worker report")
                    if retry_ack:
                        require(self.server.observe_ack(self.server.worker_report) == self.server.committed_ack,
                                "acknowledgment replay changed the original worker receipt")
        if step < len(tools):
            tool, arguments = tools[step]
            if arguments is None:
                arguments = {"id": self.server.worker_report["id"]}
            name, = [row["name"] for row in payload["tools"] if row["name"] == f"mcp__hos__{tool}"]
            block = {"type": "tool_use", "id": f"toolu_fixture_{step + 1}", "name": name, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
            reason = "tool_use"
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": RESUME_FENCED_REPLY if fenced else RESUME_REPLY}
            reason = "end_turn"
        message = {"id": f"msg_resume_{step}", "type": "message", "role": "assistant", "model": MODEL,
                   "content": [], "stop_reason": None, "stop_sequence": None,
                   "usage": {"input_tokens": 13, "output_tokens": 0}}
        frames = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None},
             "usage": {"output_tokens": 7}},
            {"type": "message_stop"},
        ]
        data = "".join(f"event: {row['type']}\ndata: {json.dumps(row)}\n\n" for row in frames).encode()
        self.server.step += 1
        self.server.requests += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def operator_attestation(self):
        if getattr(self.server, "observe_reservation", None):
            self.server.observe_reservation()
        receipts = list(self.server.launch_root.glob("hos-claude-resume-*/resume-attestation.json"))
        require(len(receipts) == 1, "operator launcher did not publish exactly one private attestation")
        artifact = receipts[0]
        directory, info = artifact.parent.lstat(), artifact.lstat()
        require(stat.S_ISDIR(directory.st_mode) and stat.S_IMODE(directory.st_mode) == 0o700
                and stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
                and directory.st_uid == info.st_uid == os.geteuid() and info.st_nlink == 1
                and 0 < info.st_size <= 4096, "operator launcher did not protect its native attestation")
        receipt = json.loads(artifact.read_bytes())
        nonce = receipt.get("nonce") if isinstance(receipt, dict) else None
        require(isinstance(nonce, str) and re.fullmatch(r"[a-f0-9]{32}", nonce)
                and receipt == dict(self.server.operator_approved, nonce=nonce),
                "operator launcher attested a different checkout, claim or native session")
        observed = artifact.parent, info.st_ino, nonce
        require(self.server.operator_observed in (None, observed), "operator launch attestation changed during the turn")
        self.server.operator_observed = observed
        return artifact


def await_terminal(fd, *markers, settle=0):
    started = time.monotonic()
    deadline = started + 6
    ready = False
    screen = bytearray()
    while (remaining := deadline - time.monotonic()) > 0 and select.select([fd], [], [], remaining)[0]:
        try:
            chunk = os.read(fd, 16384)
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            break
        if not chunk:
            break
        if b"\x1b[6n" in chunk:
            os.write(fd, b"\x1b[1;1R")
        if b"\x1b[?u" in chunk:
            os.write(fd, b"\x1b[?0u")
        screen += chunk
        require(len(screen) <= 256 * 1024, "private Claude terminal exceeded the fixture output bound")
        clean = re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", screen)
        compact = b"".join(clean.split())
        if all(b"".join(mark.encode().split()) in compact for mark in markers):
            ready = True
            deadline = started + settle
    if ready:
        return
    raise RuntimeError(f"private Claude terminal did not show {markers!r}")


def quota_handback_checkpoint(checkout, env, session):
    (checkout / "PLAN.md").write_text("# Fixture\n\n- [~] Preserve the pending review {#quota-handback}\n")

    def git(*args):
        return subprocess.check_output(("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                                        *args), cwd=checkout, env=env, text=True, timeout=5).strip()

    git("init", "-q", "--initial-branch=fixture")
    git("add", "PLAN.md")
    git("commit", "-qm", "fixture checkpoint")
    revision = git("rev-parse", "HEAD")
    return {"repository": "fixture/hos", "revision": revision, "branch": "refs/heads/fixture",
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256((checkout / "PLAN.md").read_bytes()).hexdigest()},
            "tasks": [{"id": "quota-handback", "title": "Preserve the pending review", "state": "active",
                       "acceptance": ["Keep the exact pending review after the approved cloud claim."]}],
            "assignments": [{"name": "reviewer", "task": "quota-handback", "source": "claude", "session": session}],
            "pending_decisions": [], "evidence": []}


def prepare_quota_handback(supervisor, checkout, cloud, checkpoint, exhaustion, *, previous_sequence=0):
    local = "fixture-quota-local"
    reservation = supervisor("activation-reserve", "--source", "claude", "--cloud-holder", cloud,
                             "--local-holder", local, "--generation", "1", "--verified-feed", "--signal-id",
                             str(exhaustion), "--lanes", '{"gpu":{"state":"ready","qualified":true,"profile":"q8"}}')
    require(reservation["status"] == "reserved" and reservation["attempt"]["signal_id"] == exhaustion,
            "the exact native Claude exhaustion did not grant verified activation")
    attempt = reservation["attempt"]
    receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
    terminal = "t9"
    result = supervisor("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal=terminal)))
    require(result["state"] == "active" and result["generation"] == 2, "private local takeover did not become active")
    local_pin = ("--holder", local, "--generation", "2")
    saved = supervisor("handover-save", *local_pin, "--expect-sequence", str(previous_sequence), "--checkout", str(checkout),
                       data=json.dumps(checkpoint))
    supervisor("report", "--worker", "reviewer", "--id", RESUME_REPORT, "--text", RESUME_BODY)
    pending, = supervisor("inbox", "--unacked")
    require(pending["id"] == RESUME_REPORT and pending["body"] == RESUME_BODY and pending["generation"] == 2,
            "private local takeover did not store its exact report")

    common = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", str(saved["sequence"]))
    stage = ("handback-stage", *common, "--holder", local, "--pending", "preserve", "--approve", "--recovery-signal")
    supervisor(*stage, str(exhaustion), expected=4, diagnostic="no matching fresh recovery")
    action = ("quota-handback-spawn", *local_pin, "--kind", "spawn", "--target", "t9", "--payload-sha256", "a" * 64)
    approved = supervisor("action-approve", *action)

    def handback(recovery, replay=None):
        require(supervisor("check", *local_pin)["ok"] is True, "native recovery changed local ownership before review")
        supervisor("handback-claim", *common, "--holder", cloud, "--approve", expected=3)
        staged = supervisor(*stage, str(recovery))
        require(staged["owner"]["state"] == "managed_handback_pending" and staged["owner"]["pending_holder"] == cloud,
                "the exact recovery did not stage handback to the original Claude holder")
        supervisor("action-reserve", *action, expected=3)
        require(supervisor("action-status", action[0]) == approved, "pending handback changed the local launch approval")
        generation = 3
        claim_scope = common
        extra = {}
        if replay is not None:
            second_failure = replay(True)["signal_id"]
            supervisor("handback-claim", *common, "--holder", cloud, "--approve", expected=4,
                       diagnostic="no matching fresh recovery")
            require(supervisor("owner") == staged["owner"], "new exhaustion changed the staged owner")
            aborted = supervisor("handback-abort", *common, "--holder", local, "--approve")
            require(aborted["owner"]["generation"] == 3, "approved abort did not restore local ownership")

            state = checkout.parent / "quota-state"
            launches = state / "launches"
            launches.mkdir(exist_ok=True)
            argv = ["hos", "agent", str(checkout)]
            core = "a" * 32
            launch = dict(receipt, phase="submitted", core=core, root=str(checkout), terminal=terminal, argv=argv)
            (launches / f'{attempt["id"]}.json').write_text(json.dumps(launch))
            proof = {"id": attempt["id"], "holder": local, "launch_generation": 2, "generation": 3,
                     "terminal": terminal, "core": core, "cwd": str(checkout),
                     "argv_sha256": hashlib.sha256(json.dumps(argv, separators=(",", ":")).encode()).hexdigest()}
            supervisor("activation-rebind", "--proof", json.dumps(proof))

            # Move only the disposable provider episode and activation through the usual six-hour cutoff.
            with contextlib.closing(sqlite3.connect(state / "supervisor.db")) as db, db:
                age = 3 * 24 * 60 * 60
                db.execute("UPDATE signals SET ts=ts-? WHERE project=? AND source='claude'", (age, attempt["project"]))
                db.execute("UPDATE activations SET created=created-?, updated=updated-? WHERE id=?",
                           (age, age, attempt["id"]))
            require(supervisor("quota-status", "--source", "claude")["status"] == "unknown", "fixture failed to age quota")
            renewed = replay(False)
            events = [json.loads(row["detail"]) for row in supervisor("journal") if row["event"] == "signal"]
            require(len(events) == 4 and events[-1]["id"] == renewed["signal_id"]
                    and events[-1]["exhausted_id"] == second_failure,
                    "successful native replay did not recover the second, aged failure")
            saved_after_abort = supervisor("handover-save", "--holder", local, "--generation", "3",
                                           "--expect-sequence", str(saved["sequence"]), "--checkout", str(checkout),
                                           data=json.dumps(checkpoint))
            claim_scope = ("--attempt", attempt["id"], "--generation", "3", "--checkpoint-sequence",
                           str(saved_after_abort["sequence"]))
            restage = ("handback-stage", *claim_scope, "--holder", local, "--pending", "preserve", "--approve", "--recovery-signal")
            supervisor(*restage, str(recovery), expected=4, diagnostic="no matching fresh recovery")
            supervisor(*restage, str(renewed["signal_id"]))
            generation = 4
            extra = {"second_native_429_fenced_claim": True, "exact_fixture_launch_rebound": True,
                     "aged_exhaustion_recovered_from_same_native_session": True}
        claimed = supervisor("handback-claim", *claim_scope, "--holder", cloud, "--approve")
        require(claimed["owner"]["holder"] == cloud and claimed["owner"]["generation"] == generation,
                "explicit handback did not grant the original Claude holder its next generation")
        current = ("--holder", cloud, "--generation", str(generation), "--expect-sequence", claim_scope[-1])
        after = supervisor("handover-context", *current)
        require(after["handover"]["checkpoint"] == checkpoint and after["verification"]["plan"]["status"] == "verified"
                and supervisor("inbox", *current, "--unacked") == [pending],
                "approved handback changed the checkpoint or pending report")
        return {"verified_feed_activation_generation": 2, "local_supervisor": "fixture launch receipt",
                "handback_requires_native_recovery": True, "staged_local_dispatch_refused": True,
                "approved_handback_generation": generation, "pending_report_preserved": True, **extra}

    return handback


def probe_quota(outside_netns, *, handback=False, repeat_exhaustion=False, enrolled=False):
    require_private_runtime(outside_netns)
    root = Path("/scratch")
    require(Path.home() == root / "fixture-home", "quota fixture requires a disposable Claude profile")
    Path.home().mkdir()
    (Path.home() / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True, "theme": "dark"}))
    cwd = root / "quota-checkout"
    cwd.mkdir()
    session = str(uuid.uuid4())
    holder = "claude:private-fixture"
    env = {**os.environ, "PATH": "/hos/scripts:/usr/bin:/bin", "TERM": "xterm-256color",
           "HOS_SUPERVISOR_STATE_DIR": str(root / "quota-state"), "HOS_SUPERVISOR_PROJECT": "native-claude-quota",
           "HOS_SUPERVISOR_ID": holder, "HOS_SUPERVISOR_GEN": "1",
           "ANTHROPIC_API_KEY": "synthetic-private-fixture-key", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
           "CLAUDE_CODE_MAX_RETRIES": "0", "API_TIMEOUT_MS": "5000"}

    if handback:
        env.update(HOS_SUPERVISOR_AUTO_FAILOVER="1", HOS_HANDOVER_ARTIFACT_ROOT=str(cwd),
                   GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        checkpoint = quota_handback_checkpoint(cwd, env, session)

    def supervisor(*args, data=None, expected=0, diagnostic=None):
        command = (sys.executable, "-I", "-B", str(SCRIPTS / "hos-supervisor"), *args)
        result = subprocess.run(command, cwd=cwd, env=env, input=data, capture_output=True, text=True, timeout=5)
        require(result.returncode == expected and (diagnostic is None or diagnostic in result.stderr),
                f"private controller {args[0]} returned {result.returncode} instead of {expected}: {result.stderr[:400]}")
        return json.loads(result.stdout) if result.stdout else None

    def await_quota(fd, status):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            row = supervisor("quota-status", "--source", "claude", "--include-signal")
            if row.get("status") == status:
                return row
            if select.select([fd], [], [], .1)[0]:
                os.read(fd, 16384)
        raise RuntimeError(f"native quota hook did not record {status!r}")

    version = subprocess.check_output(("/claude", "--version"), cwd=cwd, env=env, text=True, timeout=5).strip()
    require(version.startswith("2.1.345 "), "expected installed Claude Code 2.1.345")
    supervisor("init", "--holder", holder)
    overlay = SCRIPTS.parent / "claude" / "quota-hooks.json"
    hooks = json.loads(overlay.read_text())["hooks"]
    require(all(hooks[event][0]["hooks"][0]["command"] == "hos-quota-hook claude --pinned"
                for event in ("StopFailure", "Stop")), "fixture needs the bundled pinned quota overlay")

    settings = str(overlay)
    if enrolled:
        native_root = Path.home() / ".claude" / "projects" / "-scratch-quota-checkout"
        native_root.mkdir(parents=True)
        evidence = root / "quota-evidence"
        evidence.mkdir(mode=0o700)
        checkpoint["assignments"][0]["session"] = None
        supervisor("handover-save", "--holder", holder, "--generation", "1", "--expect-sequence", "0",
                   "--checkout", str(cwd), data=json.dumps(checkpoint))
        enrollment_args = ("cloud-session-enroll", "--holder", holder, "--generation", "1", "--source", "claude",
                           "--expect-sequence", "1", "--task", "quota-handback", "--assignment", "reviewer",
                           "--repo", str(cwd), "--worktree", str(cwd), "--provider-root", str(native_root), "--approve")
        enrollment = supervisor(*enrollment_args)
        checkpoint["assignments"][0]["session"] = session
        manifest = evidence / "launch.json"
        with os.fdopen(os.open(manifest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump({"project": env["HOS_SUPERVISOR_PROJECT"], "holder": holder, "provider": "claude",
                       "generation": 1, "state_dir": env["HOS_SUPERVISOR_STATE_DIR"], "worktree": str(cwd),
                       "evidence_root": str(evidence), "enrollment": enrollment["id"]}, stream)
        lifecycle = json.loads(subprocess.check_output(
            (sys.executable, "-I", "-B", str(SCRIPTS / "hos-cloud-session-hook"), "--manifest", str(manifest),
             "--claude-settings"), cwd=cwd, env=env, text=True, timeout=5,
        ))
        lifecycle["hooks"].update(hooks)
        settings = json.dumps(lifecycle)

    handback_proof = {}
    with contextlib.ExitStack() as stack:
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), FixtureQuotaMessages))
        server.reject, server.requests = not enrolled, 0
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(server.shutdown)
        env["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{server.server_port}"
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(cwd)
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 120, 0, 0))
            os.execve("/claude", ("/claude", "--model", MODEL, "--tools", "", "--strict-mcp-config",
                      "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "user", "--settings", settings,
                      "--session-id", session), env)
        try:
            await_terminal(fd, str(cwd), "Yes,Itrustthisfolder", "entertoconfirm", settle=1)
            os.write(fd, b"\x1b[B\r")
            await_terminal(fd, "private-fixture-key", "DoyouwanttousethisAPIkey?", "entertoconfirm", settle=1)
            os.write(fd, b"\x1b[A\r")
            await_terminal(fd, "Claude Code", "/effort")
            if enrolled:
                os.write(fd, USER_TEXT.encode())
                time.sleep(.25)
                os.write(fd, b"\r")
                await_terminal(fd, ASSISTANT_TEXT)
                require(supervisor(*enrollment_args)["session"] == session,
                        "native SessionStart did not bind the intended quota session")
                foreign = {"hook_event_name": "StopFailure", "session_id": str(uuid.uuid4()), "error": "rate_limit"}
                subprocess.run(
                    (sys.executable, "-I", "-B", str(SCRIPTS / "hos-quota-hook"), "claude", "--pinned"),
                    cwd=cwd, env=env, input=json.dumps(foreign), text=True, check=True, timeout=5,
                )
                require(not supervisor("signals", "--source", "claude"),
                        "another session under the same holder published a quota signal")
                server.reject = True
            requests_before_rejection = server.requests
            os.write(fd, USER_TEXT.encode())
            time.sleep(.25)  # submit separately from the terminal paste
            os.write(fd, b"\r")
            await_terminal(fd, "Request rejected (429)", "Resend your message to try again")
            exhausted = await_quota(fd, "exhausted")
            rejected_requests = server.requests
            require(exhausted.get("status") == "exhausted"
                    and exhausted.get("owner_pin") == {"holder": holder, "generation": 1}
                    and 1 <= rejected_requests - requests_before_rejection <= 8
                    and exhausted.get("detail") == {"error": "rate_limit", "session_id": session},
                    "native StopFailure did not record the exact pinned session")
            if handback:
                finish_handback = prepare_quota_handback(supervisor, cwd, holder, checkpoint, exhausted["signal_id"],
                                                         previous_sequence=int(enrolled))
            server.reject = False
            os.write(fd, USER_TEXT.encode())
            time.sleep(.25)
            os.write(fd, b"\r")
            recovered = await_quota(fd, "ok")
            events = [json.loads(row["detail"]) for row in supervisor("journal") if row["event"] == "signal"]
            require(len(events) == 2 and events[-1]["exhausted_id"] == exhausted["signal_id"]
                    and recovered.get("detail") == {"session_id": session}
                    and 1 <= server.requests - rejected_requests <= 8,
                    "native recovery did not link the one exhausted episode")
            if handback:
                def replay(reject):
                    requests_before = server.requests
                    server.reject = reject
                    os.write(fd, USER_TEXT.encode())
                    time.sleep(.25)
                    os.write(fd, b"\r")
                    if reject:
                        await_terminal(fd, "Request rejected (429)", "Resend your message to try again")
                    observed = await_quota(fd, "exhausted" if reject else "ok")
                    require(observed["signal_id"] > recovered["signal_id"]
                            and observed["detail"] == (exhausted["detail"] if reject else {"session_id": session})
                            and (not reject or observed["owner_pin"] == exhausted["owner_pin"])
                            and 1 <= server.requests - requests_before <= 8,
                            "the resumed native quota notice did not match the same approved session")
                    return observed

                handback_proof = finish_handback(recovered["signal_id"], replay if repeat_exhaustion else None)
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            os.close(fd)
    if enrolled:
        handback_proof.update(native_session_start_enrolled_quota_source=True, other_session_hook_refused=True)
    return {"claude": version, "native_stop_failure": "rate_limit", "native_stop_recovery": True,
            "same_pinned_session": True, "linked_exhaustion": True, "loopback_requests": server.requests, **handback_proof}


def probe(outside_netns):
    require_private_runtime(outside_netns)
    root = Path("/scratch")
    home = Path.home()
    home.mkdir()
    repo, worker, state, evidence = (root / part for part in ("repo", "worker checkout", "state", "evidence"))
    repo.mkdir()
    evidence.mkdir()
    (state / "assignments").mkdir(parents=True)
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "HOS_SUPERVISOR_STATE_DIR": str(root / "supervisor")}

    def run(*argv, data=None, cwd=repo, env=env):
        result = subprocess.run(argv, text=True, capture_output=True, input=data, timeout=25, cwd=cwd, env=env)
        require(result.returncode == 0, f"private command failed with exit {result.returncode}: {result.stderr[:400]}")
        return result.stdout.strip()

    def git(*args):
        return run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args)

    def supervisor(*args, data=None):
        return json.loads(run(sys.executable, "-B", str(SCRIPTS / "hos-supervisor"), "--project", PROJECT,
                              *args, data=data))

    version = run("/claude", "--version")
    require(version.startswith("2.1.345 "), "expected installed Claude Code 2.1.345")
    plan = f"## Fixture {{#fixture}}\n- [~] Verify capture {{#{TASK}}}\n  by: {ASSIGNMENT}\n"
    git("init", "-q")
    (repo / "PLAN.md").write_text(plan)
    git("add", "PLAN.md")
    git("commit", "-qm", "approved fixture revision")
    revision = git("rev-parse", "HEAD")
    git("worktree", "add", "-q", "--detach", str(worker))
    session = str(uuid.uuid4())
    with contextlib.ExitStack() as stack:
        provider = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), FixtureMessages))
        provider.requests = 0
        thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(provider.shutdown)
        claude_env = {**env, "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{provider.server_port}",
                      "ANTHROPIC_API_KEY": "synthetic-private-fixture-key", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        response = json.loads(run("/claude", "-p", "--model", MODEL, "--session-id", session, "--output-format", "json",
                                  "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                                  "--setting-sources", "user", USER_TEXT, cwd=worker, env=claude_env))
        require(provider.requests == 1 and response.get("result") == ASSISTANT_TEXT,
                "CLI did not consume the private scripted response exactly once")
    projects = home / ".claude" / "projects"
    rollout, = projects.glob(f"*/{session}.jsonl")
    raw = rollout.read_bytes()
    require(all(text.encode() in raw for text in (USER_TEXT, ASSISTANT_TEXT)), "native rollout lacks fixture content")
    native_sha = hashlib.sha256(raw).hexdigest()
    (state / "assignments" / f"{ASSIGNMENT}.json").write_text(json.dumps({
        "name": ASSIGNMENT, "source": "claude", "project": PROJECT, "task": TASK, "worktree": str(worker),
        "session": session, "revision": revision, "log": str(rollout), "log_sha256": native_sha,
    }))
    output = run(sys.executable, "-B", str(SCRIPTS / "hos-handover-capture"), "--project", PROJECT,
                 "--repo", str(repo), "--task", TASK, "--hos-state", str(state), "--artifact-root",
                 str(evidence), "--claude-project-dir", str(rollout.parent))
    capture = json.loads(output)
    ref = capture["evidence"]
    artifact = (evidence / ref["path"]).read_bytes()
    header = json.loads(artifact.splitlines()[0])
    require(capture["assistant_events"] == 1 and ref["session"] == session and header["revision"] == revision
            and hashlib.sha256(artifact).hexdigest() == ref["sha256"] and header["source_sha256"] == native_sha
            and all(value not in output and value.encode() not in artifact
                    for value in (USER_TEXT, ASSISTANT_TEXT, str(rollout), str(worker))),
            "projection did not prove exact native metadata without private content")
    (evidence / "PLAN.md").write_text(plan)
    checkpoint = {
        "repository": "fixture/hos", "revision": revision,
        "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan.encode()).hexdigest()},
        "tasks": [{"id": TASK, "title": "Verify capture", "state": "active", "acceptance": ["Verify metadata."]}],
        "pending_decisions": [], "assignments": [capture["assignment"]], "evidence": [ref],
    }

    def save_and_verify(sequence):
        supervisor("handover-save", "--holder", "claude", "--generation", "1",
                   "--expect-sequence", str(sequence), data=json.dumps(checkpoint))
        return supervisor("handover-context", "--artifact-root", str(evidence))["verification"]["evidence"][ref["id"]]

    supervisor("init", "--holder", "claude")
    require(save_and_verify(0) == {"status": "verified", "session": session, "assistant_events": 1},
            "controller did not verify the native Claude projection")
    git("commit", "--allow-empty", "-qm", "different checkpoint revision")
    checkpoint["revision"] = git("rev-parse", "HEAD")
    require(save_and_verify(1) == {"status": "stale"}, "controller accepted a different checkpoint revision")
    return {"claude": version, "session": session, "registered_revision": revision,
            "assistant_events": 1, "stdout_and_artifact_metadata_only": True, "controller_verified": True,
            "changed_checkpoint_revision_rejected": True, "scripted_loopback_responses": provider.requests}


def probe_handback_resume(outside_netns, *, attested=False, operator=False, pi_refusal=False, pi_dispatch=False,
                          physical_pi=False, npu_dispatch=False, npu_dispatch_type=None, lose_ack_reply=False, once=False,
                          ordinary=None):
    require_private_runtime(outside_netns)
    require(ordinary is None or (not physical_pi and pi_dispatch != npu_dispatch),
            "ordinary Claude dispatch needs exactly one worker route")
    native_dispatch = pi_dispatch or npu_dispatch
    operator = operator or pi_refusal or native_dispatch
    attested = attested or operator
    root = Path("/scratch") if ordinary is None else ordinary.root
    home, repo = Path.home(), root / ("resume-checkout" if ordinary is None else "repo")
    home.mkdir()
    if ordinary is None:
        repo.mkdir()
    project, cloud, local = "native-claude-handback", "claude:private-resume", "fixture-local"
    scripts = ordinary.installed if ordinary else Path("/candidate/lib") if pi_dispatch else SCRIPTS
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "HOS_SUPERVISOR_STATE_DIR": str(root / "supervisor"), "HOS_SUPERVISOR_AUTO_FAILOVER": "1",
           "HOS_SUPERVISOR_PROJECT": project, "HOS_HANDOVER_ARTIFACT_ROOT": str(repo)}
    if npu_dispatch and ordinary is None:
        from private_claude_npu_dispatch import OPEN_CODE, NpuDispatch, private_npu_env
        env.update(private_npu_env())
        npu_dispatch_type = npu_dispatch_type or NpuDispatch

    def run(*argv, data=None, expected=0, command_env=env):
        result = subprocess.run(argv, text=True, capture_output=True, input=data,
                                timeout=65 if ordinary else 55 if physical_pi else 45 if native_dispatch else 18,
                                cwd=repo, env=command_env)
        require(result.returncode == expected,
                f"private command expected exit {expected}, got {result.returncode}: "
                f"{(result.stderr or result.stdout)[:400]}")
        return result.stdout.strip()

    def supervisor(*args, data=None, expected=0):
        raw = run(sys.executable, "-B", str(scripts / "hos-supervisor"), "--project", project,
                  *args, data=data, expected=expected)
        return json.loads(raw) if raw else None

    def observe_ack(report):
        from private_claude_worker_ack_reply_cut import MARKER

        report_id = report["id"]
        require(json.loads(MARKER.read_bytes()) == {"id": report_id, "acked": True},
                "the private controller did not drop the exact worker acknowledgment reply")
        acknowledged, = [item for item in supervisor("inbox") if item["id"] == report_id]
        entries = [item for item in supervisor("journal") if item["event"] == "ack"
                   and json.loads(item["detail"])["id"] == report_id]
        require(acknowledged == dict(report, acked_by=cloud, acked_generation=3, acked_at=acknowledged["acked_at"])
                and acknowledged["acked_at"] is not None and len(entries) == 1
                and json.loads(entries[0]["detail"]) == {"id": report_id, "by": cloud, "generation": 3},
                "the committed report or its acknowledgment journal record changed")
        return acknowledged, entries[0]

    def git(*args):
        return run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args)

    version = run("/claude", "--version")
    require(version.startswith("2.1.345 "), "expected installed Claude Code 2.1.345")
    plan = b"# Fixture\n\n- [~] Review the pending report {#native-resume}\n"
    (repo / "PLAN.md").write_bytes(plan)
    git("init", "-q")
    git("add", "PLAN.md")
    git("commit", "-qm", "approved resume checkout")
    revision = git("rev-parse", "HEAD")
    worker_flags = ()
    if pi_dispatch or pi_refusal:
        pi_action, pi_worker, pi_package = "fixture-approved-pi", root / "pi-worker", root / "pi-package"
        if ordinary:
            pi_worker, pi_package, PI_TASK = root / "checkout", ordinary.package, ordinary.task
            git("-C", str(pi_worker), "checkout", "--detach", revision)
        elif pi_dispatch:
            from private_claude_pi_dispatch import PACKAGE, TASK as PI_TASK, PiDispatch
            pi_package = PACKAGE
        else:
            # The wrong action is rejected before the adapter resolves a core or opens a Pi package.
            pi_package.mkdir(mode=0o700)
        if ordinary is None:
            git("worktree", "add", "--detach", str(pi_worker), revision)
        worker_flags = ("--pi-action", pi_action, "--pi-worktree", str(pi_worker), "--pi-package", str(pi_package))
    if npu_dispatch:
        npu_action = "fixture-approved-npu"
        if ordinary is None:
            npu_worker, opencode = Path("/scratch/worker"), OPEN_CODE
            git("worktree", "add", "--detach", str(npu_worker), revision)
        else:
            npu_worker, opencode = root / "checkout", ordinary.opencode
            git("-C", str(npu_worker), "checkout", "--detach", revision)
        worker_flags = ("--npu-action", npu_action, "--npu-worktree", str(npu_worker), "--npu-opencode", str(opencode))
    session = str(uuid.uuid4())
    supervisor("init", "--holder", cloud)
    checkpoint = {
        "repository": "fixture/hos", "revision": revision,
        "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan).hexdigest()},
        "tasks": [{"id": "native-resume", "title": "Review pending report", "state": "active",
                   "acceptance": ["Read the verified checkpoint and acknowledge the exact report."]}],
        "assignments": [{"name": "cloud-reviewer", "task": "native-resume", "source": "claude", "session": None}],
        "pending_decisions": [], "evidence": [],
    }

    def private_manifest(name, contents):
        private_dir = root / name
        private_dir.mkdir(mode=0o700)
        manifest = private_dir / "launch.json"
        with os.fdopen(os.open(manifest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump(contents, stream)
        return manifest

    def launch_settings(manifest, *, resume=False):
        kind = ("--resume-manifest", "--claude-resume-settings") if resume else ("--manifest", "--claude-settings")
        return ("--settings", run(sys.executable, "-I", "-B", str(scripts / "hos-cloud-session-hook"), kind[0],
                                  str(manifest), kind[1]))

    def original_enrollment():
        return supervisor("cloud-session-enroll", "--holder", cloud, "--generation", "1", "--source", "claude",
                          "--expect-sequence", "1", "--task", "native-resume", "--assignment", "cloud-reviewer",
                          "--repo", str(repo), "--worktree", str(repo), "--provider-root", str(provider_root), "--approve")

    def operator_command(*, attempt=None, artifact_root=repo):
        once_flag = ("--once",) if once else ()
        return (sys.executable, "-B", str(scripts / "hos-cloud-resume"), "--project", project, "--holder", cloud,
                "--generation", "3", "--attempt", attempt or activation["id"], "--expect-sequence",
                str(saved["sequence"]), "--artifact-root", str(artifact_root), "--approve", "--claude", "/claude",
                "--model", MODEL, "--prompt", RESUME_TEXT, *once_flag, *worker_flags)

    def observe_reservation():
        (receipt,) = [json.loads(row["detail"]) for row in supervisor("journal")
                      if row["event"] == "cloud_resume_launch_reserved"]
        keys = ("project", "generation", "holder", "provider", "attempt", "checkpoint_sequence", "enrollment", "session")
        require(all(receipt[key] == approved[key] for key in keys)
                and all(re.fullmatch(r"[a-f0-9]{64}", receipt[key]) for key in ("approval_sha256", "launch_sha256")),
                "native Claude provider arrived before the exact committed reservation")
        return receipt

    def refuse_operator(**changes):
        posts = provider.posts
        result = subprocess.run(operator_command(**changes), capture_output=True, timeout=18, cwd=repo,
                                env=operator_env)
        require(result.returncode > 0 and not result.stdout and provider.posts == posts
                and not list(launch_root.glob("hos-claude-resume-*"))
                and supervisor("inbox", "--unacked")[0]["id"] == RESUME_REPORT,
                "refused operator launch reached the provider, changed the report or leaked a launch directory")

    initial_settings = ()
    previous_sequence = 0
    if attested:
        supervisor("handover-save", "--holder", cloud, "--generation", "1", "--expect-sequence", "0",
                   data=json.dumps(checkpoint))
        previous_sequence = 1
        provider_root = home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(repo))
        provider_root.mkdir(parents=True)
        original = original_enrollment()
        evidence = root / "initial-evidence"
        evidence.mkdir(mode=0o700)
        manifest = private_manifest("initial-launch", {
            "project": project, "holder": cloud, "provider": "claude", "generation": 1,
            "state_dir": env["HOS_SUPERVISOR_STATE_DIR"], "worktree": str(repo), "evidence_root": str(evidence),
            "enrollment": original["id"],
        })
        initial_settings = launch_settings(manifest)
    with contextlib.ExitStack() as stack:
        provider = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), FixtureResumeMessages))
        provider.phase, provider.requests, provider.step, provider.error = "initial", 0, 0, None
        provider.expect_fenced, provider.resume_artifact = False, None
        provider.posts, provider.operator_approved, provider.operator_observed = 0, None, None
        provider.worker_spawn, provider.worker_trial = None, None
        provider.lose_ack_reply, provider.observe_ack = lose_ack_reply, observe_ack
        thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(provider.shutdown)
        claude_env = {**env, "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{provider.server_port}",
                      "ANTHROPIC_API_KEY": "synthetic-private-fixture-key", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                      "CLAUDE_CODE_MAX_RETRIES": "0",
                      "API_TIMEOUT_MS": "45000" if ordinary else "25000" if native_dispatch else "5000"}
        if operator:
            launch_root = root / "launcher-tmp"
            launch_root.mkdir(mode=0o700)
            operator_env = {**claude_env, "TMPDIR": str(launch_root)}
            provider.launch_root = launch_root
        claude = ("/claude", "-p", "--model", MODEL, "--output-format", "json", "--tools", "",
                  "--strict-mcp-config", "--setting-sources", "user")
        initial = json.loads(run(*claude, "--mcp-config", '{"mcpServers":{}}', "--session-id", session,
                                 *initial_settings, USER_TEXT, command_env=claude_env))
        require(initial.get("result") == ASSISTANT_TEXT and initial.get("session_id") == session
                and provider.requests == 1, "initial native session did not persist its single scripted turn")
        transcript, = (home / ".claude" / "projects").glob(f"*/{session}.jsonl")
        initial_bytes, initial_stat = transcript.read_bytes(), transcript.stat()
        if attested:
            require(original_enrollment() == {"id": original["id"], "generation": 1, "sequence": 1,
                                              "session": session, "path_bound": True}
                    and transcript.parent == provider_root, "native startup did not bind the exact original enrollment")
            wrong_session = str(uuid.uuid4())
            wrong_initial = json.loads(run(*claude, "--mcp-config", '{"mcpServers":{}}', "--session-id", wrong_session,
                                           USER_TEXT, command_env=claude_env))
            wrong_transcript = provider_root / f"{wrong_session}.jsonl"
            require(wrong_initial.get("result") == ASSISTANT_TEXT and wrong_initial.get("session_id") == wrong_session
                    and wrong_transcript.is_file() and provider.requests == 2,
                    "second native session did not persist its single scripted turn")

        exhausted = supervisor("signal", "--source", "claude", "--kind", "quota_exhausted",
                               "--dedupe", "fixture-exhaustion")
        activation = supervisor(
            "activation-reserve", "--source", "claude", "--cloud-holder", cloud, "--generation", "1",
            "--local-holder", local, "--signal-id", str(exhausted["id"]), "--lanes",
            '{"gpu":{"state":"ready","qualified":true,"profile":"q8"}}',
        )["attempt"]
        receipt = {key: activation[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        supervisor("activation-finalize", "--receipt",
                   json.dumps(dict(receipt, outcome="ready", terminal="fixture-local-terminal")))
        checkpoint["assignments"][0]["session"] = session
        provider.checkpoint = checkpoint
        saved = supervisor("handover-save", "--holder", local, "--generation", "2", "--expect-sequence",
                           str(previous_sequence), data=json.dumps(checkpoint))
        supervisor("report", "--worker", "local-reviewer", "--id", RESUME_REPORT, "--text", RESUME_BODY)
        recovery = supervisor("signal", "--source", "claude", "--kind", "quota_recovered", "--dedupe", "fixture-recovery",
                              "--expect-exhausted", str(exhausted["id"]))
        common = ("--attempt", activation["id"], "--generation", "2", "--checkpoint-sequence", str(saved["sequence"]))
        supervisor("handback-stage", *common, "--holder", local, "--recovery-signal", str(recovery["id"]),
                   "--pending", "preserve", "--approve")
        supervisor("ack", RESUME_REPORT, "--holder", cloud, "--generation", "3", expected=3)
        supervisor("handback-claim", *common, "--holder", cloud, expected=2)
        require(len(supervisor("inbox", "--unacked")) == 1, "preclaim attempts lost the pending report")
        if operator:
            refuse_operator()
        claimed = supervisor("handback-claim", *common, "--holder", cloud, "--approve")
        require(claimed["owner"]["holder"] == cloud and claimed["owner"]["generation"] == 3,
                "claim did not create the intended cloud generation")
        if pi_dispatch or pi_refusal:
            spawn = {"action_id": pi_action, "harness": "pi", "role": "explorer", "name": "fixture-pi-explorer",
                     "task": PI_TASK if pi_dispatch else "Return a synthetic result only.", "expected_head": revision}
            core = "a" * 32
            if pi_dispatch:
                if ordinary:
                    provider.worker_trial = ordinary.trial(run, supervisor, git, project, pi_worker, spawn,
                                                               saved["sequence"])
                else:
                    provider.worker_trial = stack.enter_context(PiDispatch(run, supervisor, git, project, pi_worker, spawn,
                                                                           saved["sequence"], physical=physical_pi).serve())
                core = provider.worker_trial.core
            common_dir = git("rev-parse", "--path-format=absolute", "--git-common-dir")
            payload = {key: spawn[key] for key in ("role", "name", "task", "expected_head")}
            payload.update(cwd=str(pi_worker), git_common_dir=common_dir, mode="shared-gpu-q4-pi",
                           pi={"package": str(pi_package), "writable_files": [], "resume_action_id": None, "session_id": None})
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            target = f"worktree:{core}:{hashlib.sha256(os.fsencode(pi_worker)).hexdigest()}"
            approved_pi = supervisor("action-approve", pi_action, "--holder", cloud, "--generation", "3",
                                     "--kind", "spawn", "--target", target, "--payload-sha256", digest)
            provider.worker_spawn = spawn if pi_dispatch else dict(spawn, action_id="fixture-wrong-pi")
            if pi_dispatch:
                provider.worker_trial.approval = approved_pi
        if npu_dispatch:
            dispatch = npu_dispatch_type if ordinary is None else ordinary.trial
            trial = dispatch(run, supervisor, git, project, npu_worker, npu_action, cloud, revision, saved["sequence"])
            provider.worker_trial = stack.enter_context(trial.serve())
            provider.worker_spawn = provider.worker_trial.spawn

        provider.phase = "resume"
        allowed = ("--allowedTools", "mcp__hos__hos_handover,mcp__hos__hos_inbox,mcp__hos__hos_ack")
        mcp_env = {"HOS_SUPERVISOR_ID": cloud, "HOS_SUPERVISOR_GEN": "3"}
        approved = None
        if attested:
            approved = supervisor("cloud-session-resume-check", "--holder", cloud, "--source", "claude",
                                  "--generation", "3", "--attempt", activation["id"], "--expect-sequence",
                                  str(saved["sequence"]), "--approve")
            require(approved["session"] == session and approved["enrollment"] == original["id"],
                    "resume preflight selected a different original native session")
        if operator:
            refuse_operator(attempt=uuid.uuid4().hex)
            refuse_operator(artifact_root=f"{repo}/../{repo.name}")
        if once:
            provider.observe_reservation = observe_reservation

        def resume_cli(*, fenced=False):
            provider.step, provider.error, provider.expect_fenced = 0, None, fenced
            provider.resume_artifact = None
            scoped_env = dict(mcp_env)
            settings = ()
            nonce = None
            if approved is not None:
                nonce = uuid.uuid4().hex
                contents = {key: value for key, value in approved.items() if key != "original_generation"}
                manifest = private_manifest("wrong-resume" if fenced else "approved-resume",
                                            dict(contents, nonce=nonce, state_dir=env["HOS_SUPERVISOR_STATE_DIR"]))
                provider.resume_artifact = manifest.with_name("resume-attestation.json")
                scoped_env.update(HOS_MCP_CLOUD_RESUME_MANIFEST=str(manifest), HOS_MCP_CLOUD_RESUME_NONCE=nonce)
                settings = launch_settings(manifest, resume=True)
            mcp = json.dumps({"mcpServers": {"hos": {
                "command": sys.executable, "args": ["-B", str(scripts / "hos-mcp")], "env": scoped_env,
            }}})
            return (*claude, "--mcp-config", mcp, *settings, *allowed, "--resume"), nonce

        def resume(actual_session, *, fenced=False):
            if operator and not fenced:
                provider.step, provider.error, provider.expect_fenced = 0, None, False
                provider.resume_artifact, provider.operator_approved = None, approved
                invocation, launch_env, nonce = operator_command(), operator_env, None
            else:
                invocation, nonce = resume_cli(fenced=fenced)
                invocation, launch_env = (*invocation, actual_session, RESUME_TEXT), claude_env
            try:
                result = json.loads(run(*invocation, command_env=launch_env))
            except RuntimeError as exc:
                if provider.error:
                    raise RuntimeError(f"private provider rejected native continuation: {provider.error}") from exc
                raise
            expected_reply = RESUME_FENCED_REPLY if fenced else RESUME_REPLY
            expected_steps = 4 if fenced else (7 + lose_ack_reply) if native_dispatch else 5 if pi_refusal else 4
            require(provider.error is None and provider.step == expected_steps and result.get("result") == expected_reply
                    and result.get("session_id") == actual_session, "native resume did not complete the exact scripted turn")
            return nonce

        if attested:
            wrong_nonce = resume(wrong_session, fenced=True)
            require(not provider.resume_artifact.exists() and RESUME_FENCED_REPLY.encode() in wrong_transcript.read_bytes()
                    and supervisor("inbox", "--unacked")[0]["id"] == RESUME_REPORT and provider.requests == 6,
                    "the existing wrong native session changed the report or wrote a launch receipt")
        else:
            invocation, _ = resume_cli()
            run(*invocation, str(uuid.uuid4()), RESUME_TEXT, expected=1, command_env=claude_env)
            require(provider.requests == 1 and provider.step == 0 and supervisor("inbox", "--unacked")[0]["id"] == RESUME_REPORT,
                    "unknown session reached the provider or changed the report")
        nonce = resume(session)
        if once:
            reserved, rollout_before, posts = observe_reservation(), transcript.read_bytes(), provider.posts
            duplicate = subprocess.run(operator_command(), capture_output=True, timeout=18, cwd=repo, env=operator_env)
            require(duplicate.returncode == 1 and not duplicate.stdout
                    and b"No automatic retry for one-shot cloud resume." in duplicate.stderr
                    and provider.posts == posts and transcript.read_bytes() == rollout_before
                    and observe_reservation() == reserved, "a second launcher replayed the native Claude turn")
        if operator:
            require(provider.operator_observed is not None, "provider did not observe the operator launch attestation")
            directory, _, nonce = provider.operator_observed
            expected_posts = (13 + lose_ack_reply) if native_dispatch else 11 if pi_refusal else 10
            require(nonce != wrong_nonce and not directory.exists() and not list(launch_root.glob("hos-claude-resume-*"))
                    and provider.requests == provider.posts == expected_posts,
                    "operator launch reused a nonce, left a private directory or made extra requests")
        elif attested:
            artifact = provider.resume_artifact
            require(nonce != wrong_nonce and stat.S_IMODE(artifact.stat().st_mode) == 0o600
                    and json.loads(artifact.read_bytes()) == dict(approved, nonce=nonce) and provider.requests == 10,
                    "native hook did not write the owner-only attestation for the independent approved nonce")
        final_bytes, final_stat = transcript.read_bytes(), transcript.stat()
        require((final_stat.st_dev, final_stat.st_ino) == (initial_stat.st_dev, initial_stat.st_ino)
                and final_bytes.startswith(initial_bytes) and RESUME_REPLY.encode() in final_bytes[len(initial_bytes):],
                "native Claude did not append the final reply to the original session")
    worker_proof = provider.worker_proof if native_dispatch else {}
    report_ids = {RESUME_REPORT, provider.worker_report["id"]} if native_dispatch else {RESUME_REPORT}
    reports = supervisor("inbox")
    require(len(reports) == len(report_ids) and {item["id"] for item in reports} == report_ids
            and all(item["acked_by"] == cloud and item["acked_generation"] == 3 for item in reports)
            and supervisor("inbox", "--unacked") == [], "native acknowledgements did not persist under claimed ownership")
    require(supervisor("handover-read")["handover"]["checkpoint"] == checkpoint,
            "native turn changed the approved checkpoint")
    if pi_refusal:
        require(supervisor("action-status", pi_action) == approved_pi and supervisor("action-status") is None,
                "mismatched action changed the exact Pi approval or granted a delivery")
        supervisor("action-status", provider.worker_spawn["action_id"], expected=2)
    proof = ({"original_native_startup_enrollment_bound": True, "native_resume_attestation_published": True,
              "existing_wrong_session_fenced_from_all_three_tools": True, "independent_launch_nonces": True,
              "wrong_session_reached_scripted_provider": True, "only_three_managed_tools_advertised": True} if attested
             else {"unknown_session_refused_before_provider": True})
    if operator:
        proof.update(operator_cli=True, preclaim_operator_launch_refused=True, stale_attempt_refused=True,
                     lexical_artifact_root_refused=True, private_attestation_observed_during_turn=True,
                     private_launch_directory_cleaned=True)
    if once:
        proof.update(one_shot_reserved_before_native_provider=True,
                     one_shot_duplicate_blocked_after_launcher_exit=True)
    if pi_refusal:
        proof.pop("only_three_managed_tools_advertised")
        proof.update(opt_in_pi_spawn_advertised=True, mismatched_native_pi_action_refused=True,
                     exact_pi_approval_unchanged=True, pi_workers_launched=0)
    if pi_dispatch:
        proof.pop("only_three_managed_tools_advertised")
        proof.update(opt_in_pi_spawn_advertised=True, native_pi_report_read_and_acknowledged=True, **worker_proof)
    if ordinary:
        report_id = provider.worker_report["id"]
        acks = [json.loads(row["detail"]) for row in supervisor("journal") if row["event"] == "ack"]
        require([entry for entry in acks if entry["id"] == report_id] == [{"id": report_id, "by": cloud, "generation": 3}],
                "ordinary worker report did not have one exact Claude acknowledgment")
        proof.update(claude_session=session, claude_transcript_sha256=hashlib.sha256(final_bytes).hexdigest(),
                     **{f"ordinary_{'pi' if pi_dispatch else 'npu'}_report_acknowledgment": True})
    if npu_dispatch:
        proof.pop("only_three_managed_tools_advertised")
        proof.update(opt_in_npu_spawn_advertised=True, native_npu_report_read_and_acknowledged=True, **worker_proof)
    if lose_ack_reply:
        proof.update(committed_ack_reply_lost=True, native_ack_retry_preserved_one_journal_entry=True)
    return {"claude": version, "same_native_session": True, "verified_checkpoint_consumed": True,
            "unapproved_claim_and_preclaim_ack_refused": True, **proof,
            "report_acknowledged_generation": 3,
            "approved_checkpoint_unchanged": True, "loopback_requests": provider.requests}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--quota-transition", action="store_true", help="exercise the bundled Claude quota hooks")
    mode.add_argument("--quota-handback", action="store_true", help="use native Claude quota signals to exercise managed handback")
    mode.add_argument("--quota-repeat-exhaustion", action="store_true", help="refuse staged handback after a second native 429")
    mode.add_argument("--enrolled-quota-handback", action="store_true", help="bind the native quota hooks to the enrolled session")
    mode.add_argument("--handback-resume", action="store_true", help="resume the original native session after handback")
    mode.add_argument("--attested-handback-resume", action="store_true", help="verify the native resume hook and scoped MCP fence")
    mode.add_argument("--operator-handback-resume", action="store_true", help="verify the operator launcher after claimed handback")
    mode.add_argument("--operator-pi-refusal", action="store_true", help="exercise the native scoped Pi tool and refuse a wrong action")
    mode.add_argument("--operator-pi-dispatch", action="store_true", help="dispatch one native Pi worker after Claude resume")
    mode.add_argument("--operator-npu-dispatch", action="store_true", help="dispatch one native OpenCode explorer after Claude resume")
    parser.add_argument("--hc", type=Path, help="absolute installed Herdr Core executable")
    parser.add_argument("--pi-prefix", type=Path, help="absolute pinned Pi package prefix")
    parser.add_argument("--live-q4", action="store_true", help="use one physical Pi request under hos experiment --exclusive")
    parser.add_argument("--opencode", type=Path, help="absolute native OpenCode 2.5.1 executable")
    parser.add_argument("--lose-ack-reply", action="store_true", help="drop the first committed native NPU worker acknowledgment reply")
    parser.add_argument("--one-shot", action="store_true", help="require one durable launcher reservation")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.claude.is_absolute():
        parser.error("use an absolute local Claude Code 2.1.345 binary path")
    if args.live_q4 and not args.operator_pi_dispatch:
        parser.error("--live-q4 requires --operator-pi-dispatch")
    if args.lose_ack_reply and not args.operator_npu_dispatch:
        parser.error("--lose-ack-reply requires --operator-npu-dispatch")
    if args.one_shot and not args.operator_handback_resume:
        parser.error("--one-shot requires --operator-handback-resume")
    if args.outside_netns:
        if args.quota_handback or args.quota_repeat_exhaustion or args.enrolled_quota_handback:
            print(json.dumps(probe_quota(args.outside_netns, handback=True,
                                         repeat_exhaustion=args.quota_repeat_exhaustion,
                                         enrolled=args.enrolled_quota_handback), indent=2))
            return 0
        if (args.attested_handback_resume or args.operator_handback_resume or args.operator_pi_refusal
                or args.operator_pi_dispatch or args.operator_npu_dispatch):
            print(json.dumps(probe_handback_resume(args.outside_netns, attested=args.attested_handback_resume,
                                                   operator=args.operator_handback_resume,
                                                   pi_refusal=args.operator_pi_refusal,
                                                   pi_dispatch=args.operator_pi_dispatch,
                                                   physical_pi=args.live_q4,
                                                   npu_dispatch=args.operator_npu_dispatch,
                                                   lose_ack_reply=args.lose_ack_reply, once=args.one_shot), indent=2))
            return 0
        run = probe_handback_resume if args.handback_resume else probe_quota if args.quota_transition else probe
        print(json.dumps(run(args.outside_netns), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap:
        parser.error("Bubblewrap is required")
    with tempfile.TemporaryDirectory(prefix="hos-claude-handover-ns-") as directory:
        passwd = Path(directory) / "passwd"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/fixture-home:/bin/sh\n")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/scratch",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
                "--ro-bind", str(SCRIPTS.parent), "/hos", "--ro-bind", str(args.claude.resolve(strict=True)), "/claude",
                "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin", "--chdir", "/scratch",
                "--", "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{Path(__file__).name}", "--claude", "/claude",
                "--outside-netns", os.readlink("/proc/self/ns/net")]
        if args.quota_transition:
            argv.append("--quota-transition")
        if args.quota_handback:
            argv.append("--quota-handback")
        if args.quota_repeat_exhaustion:
            argv.append("--quota-repeat-exhaustion")
        if args.enrolled_quota_handback:
            argv.append("--enrolled-quota-handback")
        if args.handback_resume:
            argv.append("--handback-resume")
        if args.attested_handback_resume:
            argv.append("--attested-handback-resume")
        if args.operator_handback_resume:
            argv.append("--operator-handback-resume")
        if args.one_shot:
            argv.append("--one-shot")
        if args.operator_pi_refusal:
            argv.append("--operator-pi-refusal")
        if args.operator_pi_dispatch:
            if not all(path is not None and path.is_absolute() for path in (args.hc, args.pi_prefix)):
                parser.error("--operator-pi-dispatch requires absolute --hc and --pi-prefix paths")
            from private_codex_resume_pi import mounts

            split = argv.index("--")
            argv[split:split] = mounts(SCRIPTS, args.hc, args.pi_prefix)
            argv.append("--operator-pi-dispatch")
        if args.live_q4:
            from private_claude_pi_dispatch import PHYSICAL_TURN
            from private_hos_pi_launcher import hardware_shared

            print(json.dumps(hardware_shared([*argv, "--live-q4"], scoped_turn=PHYSICAL_TURN), indent=2))
            return 0
        if args.operator_npu_dispatch:
            if not all(path is not None and path.is_absolute() for path in (args.hc, args.opencode)):
                parser.error("--operator-npu-dispatch requires absolute --hc and --opencode paths")
            split = argv.index("--")
            argv[split:split] = ["--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
                                "--ro-bind", str(args.opencode.resolve(strict=True)), "/opencode"]
            argv.append("--operator-npu-dispatch")
        if args.lose_ack_reply:
            split = argv.index("--")
            shim = SCRIPTS.parent / "tests/fixtures/private_claude_worker_ack_reply_cut.py"
            argv[split:split] = ["--ro-bind", str(SCRIPTS), "/fixture-authority", "--ro-bind", str(shim),
                                "/hos/scripts/hos-supervisor"]
            argv.append("--lose-ack-reply")
        return subprocess.run(argv, timeout=90 if args.operator_npu_dispatch else 75 if args.operator_pi_dispatch else 55).returncode


if __name__ == "__main__":
    sys.exit(main())
