#!/usr/bin/env python3
"""Verify native Codex resume attestation with two existing private threads."""

import argparse
import contextlib
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pty
import re
import select
import shlex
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
import time
import tomllib
import uuid

from private_cloud_session_lifecycle import CODEX_ANSWER, CODEX_MODEL, CODEX_PROMPT, FixtureResponses, provider, require
from private_claude_handover import await_terminal


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
ROOT = Path("/scratch")
PROJECT, CLOUD, LOCAL = "native-codex-handback", "codex:private-resume", "fixture-local"
TASK, OWNER, REPORT = "review", "cloud-reviewer", "private-pending-report"
BODY = "A private local review observation for handback."
PROMPT = "Read the approved checkpoint and pending report, then acknowledge the exact report."
REPLY, REFUSED = "Native Codex continuation completed.", "The private HOS tools refused this thread."
TOOLS = (("hos_handover", {"verify": True}), ("hos_inbox", {"unacked": True}), ("hos_ack", {"id": REPORT}))


def system_hooks(directory="/hos/scripts"):
    start = []
    for matcher, flag in (("startup", "--codex-manifest-env"), ("resume", "--codex-resume-manifest-env")):
        command = shlex.join(("/usr/bin/python3", "-I", "-B", f"{directory}/hos-cloud-session-hook", flag))
        start.append({"matcher": matcher, "hooks": [{"type": "command", "command": command, "timeout": 3}]})
    return {"hooks": {"SessionStart": start}}


def native_accessibility_preference_only(before, after):
    previous, current = (tomllib.loads(data.decode()) for data in (before, after))
    tui = current.get("tui")
    if not isinstance(tui, dict) or tui.pop("screen_reader_detection_done", None) is not True:
        return False
    if not tui and "tui" not in previous:
        del current["tui"]
    return previous == current


def once_launches(state=None, project=PROJECT):
    database = ((state or ROOT / "supervisor") / "supervisor.db").as_uri() + "?mode=ro"
    try:
        with contextlib.closing(sqlite3.connect(database, uri=True)) as db:
            rows = db.execute(
                "SELECT generation, holder, provider, attempt, checkpoint_sequence, enrollment, session,"
                " approval_sha256, launch_sha256 FROM cloud_resume_launches WHERE project=? ORDER BY generation",
                (project,),
            ).fetchall()
            journal = db.execute("SELECT COUNT(*) FROM journal WHERE project=? AND event='cloud_resume_launch_reserved'",
                                 (project,)).fetchone()[0]
    except sqlite3.Error as error:
        raise RuntimeError("the private launcher reservation ledger is unavailable") from error
    require(len(rows) == journal and all(re.fullmatch(r"[a-f0-9]{64}", digest)
                                         for row in rows for digest in row[-2:]),
            "each one-shot launch needs one committed reservation journal event and two scope digests")
    return rows


class ResumeResponses(FixtureResponses):
    def do_POST(self):
        self.server.posts += 1
        if self.server.phase == "seed":
            return super().do_POST()
        try:
            self.resume_response()
        except (KeyError, ValueError, RuntimeError) as error:
            self.server.error = str(error)
            self.send_error(400)

    def resume_response(self):
        size = int(self.headers.get("Content-Length", 0))
        require(self.path == "/v1/responses" and "Authorization" not in self.headers and 1 <= size <= 512 * 1024,
                "expected one credential-free private Responses request")
        payload = json.loads(self.rfile.read(size))
        wire = json.dumps(payload["input"])
        if (self.server.allow_title and not payload["tools"] and PROMPT in wire
                and "Generate a concise, single-line task title" in wire):
            require(payload["stream"] is True and self.server.title_requests == 0,
                    "native TUI attempted an unexpected title request")
            self.server.title_requests += 1
            item = {"type": "message", "id": "msg_fixture_title", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "Review handback report", "annotations": []}]}
            self.write_response(item, "title")
            return
        require(payload["stream"] is True and PROMPT in wire and CODEX_ANSWER in wire,
                "Codex request omitted its resumed native history")
        namespace, = [tool for tool in payload["tools"] if tool.get("name") == "mcp__hos"]
        require({tool["name"] for tool in namespace["tools"]} == {name for name, _ in TOOLS},
                "unexpected managed tools in resumed Codex request")
        server, step = self.server, self.server.step
        generation = getattr(server, "resumed_generation", 3)
        if generation == 5 and not server.fenced:
            require(REPLY in wire, "repeat native resume omitted the first completed handback turn")
        if server.operator_scope is None:
            require(server.receipt.exists() == (not server.fenced), "private resume attestation has an unexpected presence")
        else:
            self.operator_receipt(server)
        if step:
            previous, = [item["output"] for item in payload["input"] if item.get("type") == "function_call_output"
                         and item.get("call_id") == f"call_resume_{generation}_{step}"]
            self.require_tool_result(previous, step)
        if step < len(TOOLS):
            name, arguments = TOOLS[step]
            if name == "hos_ack":
                arguments = {"id": getattr(server, "report_id", REPORT)}
            item = {"type": "function_call", "id": f"fc_resume_{generation}_{step}", "call_id": f"call_resume_{generation}_{step + 1}",
                    "namespace": namespace["name"], "name": name, "arguments": json.dumps(arguments), "status": "completed"}
        else:
            item = {"type": "message", "id": f"msg_resume_{generation}", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": REFUSED if server.fenced else REPLY, "annotations": []}]}
        server.step += 1
        server.requests += 1
        self.write_response(item, f"resume_{generation}_{step}")

    def write_response(self, item, label):
        response = {"id": f"resp_{label}", "object": "response", "created_at": 0, "status": "completed",
                    "model": CODEX_MODEL, "output": [item],
                    "usage": {"input_tokens": 9, "output_tokens": 3, "total_tokens": 12,
                              "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}}}
        events = [{"type": "response.created", "response": {**response, "status": "in_progress", "output": []}},
                  {"type": "response.output_item.done", "output_index": 0, "item": item},
                  {"type": "response.completed", "response": response}]
        data = "".join(f"event: {row['type']}\ndata: {json.dumps(row)}\n\n" for row in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def operator_receipt(self, server):
        if getattr(server, "once", False):
            scope = server.operator_scope
            expected = tuple(scope[key] for key in ("generation", "holder", "provider", "attempt",
                                                    "checkpoint_sequence", "enrollment", "session"))
            reserved = once_launches(getattr(server, "supervisor_state", None), scope["project"])
            require(reserved and reserved[-1][:-2] == expected,
                    "native provider arrived before the exact committed reservation")
        (receipt,) = list(server.launch_temp.glob("hos-codex-resume-*/resume-attestation.json"))
        directory, info = receipt.parent.lstat(), receipt.lstat()
        require(stat.S_ISDIR(directory.st_mode) and stat.S_IMODE(directory.st_mode) == 0o700
                and stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                and directory.st_uid == info.st_uid == os.geteuid() and 0 < info.st_size <= 4096,
                "operator resume receipt did not stay private")
        raw = json.loads(receipt.read_bytes())
        nonce = raw["nonce"]
        require(isinstance(nonce, str) and len(nonce) == 32 and set(nonce) <= set("0123456789abcdef")
                and raw == dict(server.operator_scope, nonce=nonce), "operator resumed a different approved scope")
        observed = (receipt.parent, info.st_ino, nonce)
        require(server.operator_observed in (None, observed), "operator resume receipt changed during the native turn")
        server.operator_observed = observed

    def require_tool_result(self, previous, step):
        outputs = [previous] if isinstance(previous, str) else [item["text"] for item in previous if "text" in item]
        if self.server.fenced:
            require("FENCED: Codex resume lacks a valid attestation for this launch" in outputs and BODY not in "".join(outputs),
                    f"wrong thread was not fenced from {TOOLS[step - 1][0]}")
            return
        payloads = [json.loads(text) for text in outputs if text.strip().startswith(("{", "["))]
        require(len(payloads) == 1, f"step {step} should carry one JSON receipt")
        evidence = payloads[0]
        generation = getattr(self.server, "resumed_generation", 3)
        report_id = getattr(self.server, "report_id", REPORT)
        if step == 1:
            require(evidence["handover"]["checkpoint"] == self.server.checkpoint
                    and evidence["verification"] == {"plan": {"status": "verified"}, "evidence": {}}
                    and evidence["owner"]["generation"] == generation, "resumed Codex received another checkpoint")
        elif step == 2:
            report, = evidence
            require((report["id"], report["body"], report["generation"]) == (report_id, BODY, generation - 1),
                    "resumed Codex received another report")
        else:
            require(evidence == {"id": report_id, "acked": True}, "resumed Codex did not acknowledge the report")


class Trial:
    def __init__(self, *, operator=False, interactive=False, published_prefix=False, once=False,
                 root=ROOT, repo=None, scripts=SCRIPTS):
        self.operator = operator or interactive
        self.interactive = interactive
        self.published_prefix = published_prefix
        self.once = once
        self.root, self.scripts = root, scripts
        self.repo = repo if repo is not None else root / "checkout"
        if repo is None:
            self.repo.mkdir()
        self.home = Path.home() / ".codex"
        self.sessions = self.home / "sessions"
        self.sessions.mkdir(parents=True)
        self.launch_temp = root / "operator-tmp"
        self.launch_temp.mkdir(mode=0o700)
        self.env = {**os.environ, "HOS_SUPERVISOR_STATE_DIR": str(root / "supervisor"),
                    "HOS_HANDOVER_ARTIFACT_ROOT": str(self.repo), "HOS_SUPERVISOR_AUTO_FAILOVER": "1",
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        self.version = self.command("/codex", "--version")
        require(self.version in ("codex-cli 0.177.1", "codex-cli 0.177.3", "codex-cli 0.177.4"),
                "fixture requires installed Codex 0.177.1, 0.177.3 or 0.177.4")
        plan = b"# Fixture\n\n- [~] Review the pending report {#review}\n"
        if self.published_prefix:
            plan += f"  by: {OWNER}\n".encode()
        (self.repo / "PLAN.md").write_bytes(plan)
        self.git("init", "-q")
        self.git("add", "PLAN.md")
        self.git("commit", "-qm", "approved revision")
        self.checkpoint = {
            "repository": "fixture/hos", "revision": self.git("rev-parse", "HEAD"),
            "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan).hexdigest()},
            "tasks": [{"id": TASK, "title": "Review the pending report", "state": "active",
                       "acceptance": ["Read the verified checkpoint and acknowledge the exact report."]}],
            "assignments": [{"name": OWNER, "task": TASK, "source": "codex", "session": None}],
            "pending_decisions": [], "evidence": [],
        }

    def command(self, *args, data=None, expected=0, extra_env=None):
        result = subprocess.run(args, cwd=self.repo, env={**self.env, **(extra_env or {})}, text=True,
                                input=data, capture_output=True, timeout=25)
        require(result.returncode == expected,
                f"private command exit {result.returncode} wanted {expected}: {(result.stderr or result.stdout)[-500:]}")
        return result.stdout.strip()

    def git(self, *args):
        return self.command("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args)

    def controller(self, *args, data=None, expected=0):
        raw = self.command(sys.executable, "-B", str(self.scripts / "hos-supervisor"), "--project", PROJECT, *args,
                           data=data, expected=expected)
        return json.loads(raw) if raw else None

    def save(self, holder, generation, previous):
        return self.controller("handover-save", "--holder", holder, "--generation", str(generation),
                               "--expect-sequence", str(previous), data=json.dumps(self.checkpoint))["sequence"]

    def enroll(self):
        return self.controller("cloud-session-enroll", "--holder", CLOUD, "--generation", "1", "--source", "codex",
                               "--expect-sequence", "1", "--task", TASK, "--assignment", OWNER, "--repo", str(self.repo),
                               "--worktree", str(self.repo), "--provider-root", str(self.sessions), "--approve")

    def manifest(self, label, content):
        directory = self.root / label
        directory.mkdir(mode=0o700)
        path = directory / "launch.json"
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump(dict(content, state_dir=self.env["HOS_SUPERVISOR_STATE_DIR"]), stream)
        return path

    def seed(self, manifest=None):
        extra_env = {"HOS_CODEX_SESSION_MANIFEST": str(manifest)} if manifest else None
        raw = self.command("/codex", "exec", "--json", CODEX_PROMPT, extra_env=extra_env)
        records = [json.loads(line) for line in raw.splitlines()]
        session, = [row["thread_id"] for row in records if row.get("type") == "thread.started"]
        require(any(row.get("item", {}).get("text") == CODEX_ANSWER for row in records), "native Codex seed did not finish")
        path, = self.sessions.rglob(f"*{session}.jsonl")
        return session, path, path.stat().st_ino

    def claim_handback(self, session, server, *, quota=None, worker=None, cloud_generation=1, previous=1,
                       report_id=REPORT, before_claim=None):
        local_generation = cloud_generation + 1
        resumed_generation = cloud_generation + 2
        signal = ("signal", "--source", "codex")
        exhausted = (quota.exhaust(self) if quota else
                     self.controller(*signal, "--kind", "quota_exhausted", "--dedupe", f"fixture-exhaustion-{cloud_generation}"))
        activation = self.controller(
            "activation-reserve", "--source", "codex", "--cloud-holder", CLOUD, "--generation", str(cloud_generation),
            "--local-holder", LOCAL, "--signal-id", str(exhausted["id"]), "--lanes",
            '{"gpu":{"state":"ready","qualified":true,"profile":"q8"}}',
        )["attempt"]
        if worker is None:
            receipt = {key: activation[key] for key in
                       ("id", "project", "generation", "local_holder", "backend", "profile")}
            self.controller("activation-finalize", "--receipt",
                            json.dumps(dict(receipt, outcome="ready", terminal="fixture-local-terminal")))
        else:
            report_id = worker(self, activation)
        self.checkpoint["assignments"][0]["session"] = session
        sequence = self.save(LOCAL, local_generation, previous)
        if worker is None:
            self.controller("report", "--worker", "local-reviewer", "--id", report_id, "--text", BODY)
        recovery = (quota.recover(self, exhausted) if quota else
                    self.controller(*signal, "--kind", "quota_recovered", "--dedupe", f"fixture-recovery-{cloud_generation}",
                                    "--expect-exhausted", str(exhausted["id"])))
        common = ("--attempt", activation["id"], "--generation", str(local_generation), "--checkpoint-sequence", str(sequence))
        self.controller("handback-stage", *common, "--holder", LOCAL, "--recovery-signal", str(recovery["id"]),
                        "--pending", "preserve", "--approve")
        self.controller("ack", report_id, "--holder", CLOUD, "--generation", str(resumed_generation), expected=3)
        self.controller("handback-claim", *common, "--holder", CLOUD, expected=2)
        if self.operator:
            self.refuse_operator(server, {"attempt": activation["id"], "checkpoint_sequence": sequence,
                                          "generation": resumed_generation},
                                 error="hos-supervisor refused", report_id=report_id)
        wait_for_claim = contextlib.nullcontext()
        if before_claim is not None:
            wait_for_claim = before_claim(activation["id"], sequence, resumed_generation, report_id)
        with wait_for_claim:
            claimed = self.controller("handback-claim", *common, "--holder", CLOUD, "--approve")
        return claimed, activation["id"], sequence

    def handback(self, session, server, *, quota=None, worker=None, before_claim=None):
        _, activation, sequence = self.claim_handback(session, server, quota=quota, worker=worker,
                                                      before_claim=before_claim)
        return self.resume_check(activation, sequence)

    def resume_check(self, activation, sequence, *, generation=3, expected=0):
        return self.controller("cloud-session-resume-check", "--holder", CLOUD, "--source", "codex", "--generation", str(generation),
                               "--expect-sequence", str(sequence), "--attempt", activation, "--approve",
                               expected=expected)

    def resume(self, server, selected, approved, *, fenced=False, label=None):
        session, rollout, inode = selected
        nonce = uuid.uuid4().hex
        manifest = self.manifest(label or ("wrong-launch" if fenced else "approved-launch"),
                                 {**{key: value for key, value in approved.items() if key != "original_generation"}, "nonce": nonce})
        flags = self.command(sys.executable, "-I", "-B", str(SCRIPTS / "hos-cloud-session-hook"),
                             "--resume-manifest", str(manifest), "--codex-resume-settings")
        require(tomllib.loads(flags) == {"hooks": {"SessionStart": system_hooks()["hooks"]["SessionStart"][1:]}},
                "generated Codex override differs from the private trusted hook")
        server.receipt = manifest.with_name("resume-attestation.json")
        server.phase, server.step, server.error, server.fenced = "resume", 0, None, fenced
        server.operator_scope = None
        extra_env = {"HOS_CODEX_RESUME_MANIFEST": str(manifest), "HOS_MCP_CLOUD_RESUME_MANIFEST": str(manifest),
                     "HOS_MCP_CLOUD_RESUME_NONCE": nonce, "HOS_SUPERVISOR_PROJECT": PROJECT,
                     "HOS_SUPERVISOR_ID": CLOUD, "HOS_SUPERVISOR_GEN": str(approved["generation"])}
        keys = ("HOS_HANDOVER_ARTIFACT_ROOT", "HOS_SUPERVISOR_STATE_DIR", "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL",
                *extra_env.keys())
        overrides = {"command": sys.executable, "args": ["-B", str(SCRIPTS / "hos-mcp")], "cwd": str(self.repo),
                     "env_vars": keys, "enabled": True, "tools.hos_ack.approval_mode": "approve"}
        config = [item for key, value in overrides.items() for item in ("-c", f"mcp_servers.hos.{key}={json.dumps(value)}")]
        try:
            raw = self.command("/codex", "exec", "resume", "--json", *config, session, PROMPT, extra_env=extra_env)
        except RuntimeError as error:
            if server.error:
                raise RuntimeError(f"private provider rejected Codex turn: {server.error}") from error
            raise
        records = [json.loads(line) for line in raw.splitlines()]
        reply = REFUSED if fenced else REPLY
        require(server.error is None and server.step == 4 and rollout.stat().st_ino == inode and reply.encode() in rollout.read_bytes()
                and any(row.get("thread_id") == session for row in records)
                and any(row.get("item", {}).get("text") == reply for row in records), "Codex did not finish the exact native turn")
        if fenced:
            unacked, = self.controller("inbox", "--unacked")
            require(not server.receipt.exists() and unacked["id"] == getattr(server, "report_id", REPORT),
                    "wrong Codex thread mutated the report or launch")
        else:
            require(stat.S_IMODE(server.receipt.stat().st_mode) == 0o600
                    and json.loads(server.receipt.read_bytes()) == dict(approved, nonce=nonce), "native receipt did not match approved scope")
        return nonce

    def operator_args(self, approved, *, attempt=None, prompt=PROMPT, watch=False):
        command = (sys.executable, "-B", str(self.scripts / "hos-cloud-resume"), "--codex", "/codex", "--project", PROJECT,
                "--holder", CLOUD, "--generation", str(approved["generation"]), "--expect-sequence", str(approved["checkpoint_sequence"]),
                "--attempt", attempt or approved["attempt"], "--approve", "--artifact-root", str(self.repo),
                "--model", CODEX_MODEL)
        if watch:
            command = (*command, "--watch-claim", "--watch-timeout", "60", "--poll-interval", "1")
        elif self.once:
            command = (*command, "--once")
        return command if prompt is None else (*command, "--prompt", prompt)

    def refuse_operator(self, server, approved, *, error, report_id=REPORT, **changes):
        posts = server.posts
        result = subprocess.run(self.operator_args(approved, **changes), cwd=self.repo,
                                env=dict(self.env, TMPDIR=str(self.launch_temp)), text=True, capture_output=True, timeout=16)
        require(result.returncode == 1 and not result.stdout and error in result.stderr and posts == server.posts
                and not list(self.launch_temp.glob("hos-codex-resume-*"))
                and [item["id"] for item in self.controller("inbox", "--unacked")] == [report_id],
                f"operator negative preflight did not preserve the provider and report: {result.stderr[:300]}")

    def interactive_operator(self, server, approved):
        env = dict(self.env, TMPDIR=str(self.launch_temp), TERM="xterm-256color")
        pid, fd = pty.fork()
        if pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 132, 0, 0))
            os.chdir(self.repo)
            os.execve(sys.executable, self.operator_args(approved, prompt=None), env)
        reaped = False
        try:
            await_terminal(fd, "OpenAI Codex")
            os.write(fd, b"\x1b[200~" + PROMPT.encode() + b"\x1b[201~")
            time.sleep(.25)
            os.write(fd, b"\r")
            await_terminal(fd, REPLY)
            require(server.step == 4 and server.title_requests == 1 and server.error is None,
                    "native TUI did not finish its one managed turn and title")
            time.sleep(.4)
            screen = bytearray()
            deadline = time.monotonic() + 30
            os.write(fd, b"\x03")  # The pinned native UI quits on Ctrl-C when idle.
            while time.monotonic() < deadline:
                waited, status = os.waitpid(pid, os.WNOHANG)
                if waited:
                    reaped = True
                    code = os.waitstatus_to_exitcode(status)
                    require(code == 0, f"private Codex TUI launcher exited {code}")
                    return
                if select.select([fd], [], [], .1)[0]:
                    try:
                        chunk = os.read(fd, 16384)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        continue
                    if b"\x1b[6n" in chunk:
                        os.write(fd, b"\x1b[1;1R")
                    if b"\x1b[?u" in chunk:
                        os.write(fd, b"\x1b[?0u")
                    screen += chunk
                    require(len(screen) <= 256 * 1024, "private Codex quit screen exceeded its fixture limit")
            clean = re.sub(rb"\x1b\[[0-?]*[ -/]*[@-~]", b"", screen).decode(errors="replace")
            tail = " ".join(clean.split())[-1400:]
            raise RuntimeError(f"private Codex TUI launcher exceeded 30 s at quit. Synthetic terminal tail: {tail!r}")
        finally:
            os.close(fd)
            if not reaped:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)

    def run_operator(self, server, selected, approved):
        session, rollout, inode = selected
        config = self.home / "config.toml"
        original_config = config.read_bytes()
        report_id = getattr(server, "report_id", REPORT)
        self.refuse_operator(server, approved, attempt=uuid.uuid4().hex, error="hos-supervisor refused", report_id=report_id)
        with config.open("ab") as stream:
            stream.write(b'\n[mcp_servers.unrelated]\ncommand = "/usr/bin/false"\n')
        self.refuse_operator(server, approved, error="only the scoped HOS MCP server enabled", report_id=report_id)
        config.write_bytes(original_config)
        user_hooks = self.home / "hooks.json"
        user_hooks.write_text(json.dumps({"hooks": {"SessionStart": system_hooks()["hooks"]["SessionStart"][1:]}}))
        self.refuse_operator(server, approved, error="exactly one fixed on-disk HOS resume hook", report_id=report_id)
        user_hooks.unlink()
        server.operator_scope, server.launch_temp = approved, self.launch_temp
        server.operator_observed = None
        server.phase, server.step, server.error, server.fenced = "resume", 0, None, False
        hook_before = Path("/etc/codex/hooks.json").read_bytes()
        try:
            if self.interactive:
                self.interactive_operator(server, approved)
                exact_reply = True  # interactive_operator verified the final visible reply in the terminal.
            else:
                raw = self.command(*self.operator_args(approved), extra_env={"TMPDIR": str(self.launch_temp)})
                records = [json.loads(line) for line in raw.splitlines()]
                exact_reply = (any(row.get("thread_id") == session for row in records)
                               and any(row.get("item", {}).get("text") == REPLY for row in records))
        except RuntimeError as error:
            if server.error:
                raise RuntimeError(f"private provider rejected the operator turn: {server.error}") from error
            raise
        require(server.error is None and server.step == 4 and rollout.stat().st_ino == inode and REPLY.encode() in rollout.read_bytes()
                and exact_reply, "operator did not finish the exact native turn")
        require(server.operator_observed is not None, "no private operator attestation was observed")
        directory, _, nonce = server.operator_observed
        resumed_config = config.read_bytes()
        native_accessibility = self.interactive and native_accessibility_preference_only(original_config, resumed_config)
        server.operator_exit = {"observed_launch_directory_removed": not directory.exists() and not directory.is_symlink(),
                                "no_matching_launch_directories_remain": not list(self.launch_temp.glob("hos-codex-resume-*")),
                                "profile_bytes_unchanged": resumed_config == original_config,
                                "only_native_accessibility_preference_changed": native_accessibility,
                                "managed_hook_bytes_unchanged": Path("/etc/codex/hooks.json").read_bytes() == hook_before,
                                "user_hook_still_absent": not user_hooks.exists() and not user_hooks.is_symlink(),
                                "launcher_returncode": 0}
        exit_receipt = server.operator_exit
        if not (exit_receipt["observed_launch_directory_removed"] and exit_receipt["no_matching_launch_directories_remain"]
                and (exit_receipt["profile_bytes_unchanged"] or native_accessibility)
                and exit_receipt["managed_hook_bytes_unchanged"]
                and exit_receipt["user_hook_still_absent"]):
            print(json.dumps({"operator_post_exit": exit_receipt}, indent=2), file=sys.stderr, flush=True)
            raise RuntimeError("Codex operator post-exit observations require review")
        if self.once:
            self.refuse_once_replays(server, approved, rollout)
        return nonce

    def refuse_once_replays(self, server, approved, rollout):
        posts, original, reserved = server.posts, rollout.read_bytes(), once_launches()
        for prompt in (PROMPT, "Example replacement text for the refused operator retry"):
            result = subprocess.run(self.operator_args(approved, prompt=prompt), cwd=self.repo,
                                    env=dict(self.env, TMPDIR=str(self.launch_temp)), text=True,
                                    capture_output=True, timeout=16)
            require(result.returncode == 1 and not result.stdout
                    and "No automatic retry for one-shot cloud resume." in result.stderr
                    and posts == server.posts and rollout.read_bytes() == original and once_launches() == reserved
                    and not list(self.launch_temp.glob("hos-codex-resume-*")),
                    "a new launcher process replayed or replaced the consumed one-shot launch")

    def prepare_handback(self, server, *, watch=False, withdraw=False, seed_other=True):
        server.phase, server.checkpoint = "seed", self.checkpoint
        server.posts, server.operator_scope, server.operator_observed = 0, None, None
        server.allow_title, server.title_requests = self.interactive, 0
        server.once = self.once
        (self.home / "config.toml").write_text(f'''
model = "{CODEX_MODEL}"
model_provider = "private_fixture"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
check_for_update_on_startup = false
[projects."{self.repo}"]
trust_level = "trusted"
[model_providers.private_fixture]
name = "Private scripted fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
''')
        if self.operator:
            with (self.home / "config.toml").open("a") as stream:
                stream.write('\n[mcp_servers.hos]\ncommand = "/usr/bin/false"\nenabled = false\n'
                             '\n[mcp_servers.hos.tools.hos_ack]\napproval_mode = "approve"\n')
        self.controller("init", "--holder", CLOUD)
        self.save(CLOUD, 1, 0)
        enrolled = self.enroll()
        evidence = self.root / "initial-evidence"
        evidence.mkdir(mode=0o700)
        manifest = self.manifest("initial-launch", {"project": PROJECT, "holder": CLOUD, "provider": "codex", "generation": 1,
                                                    "worktree": str(self.repo), "evidence_root": str(evidence),
                                                    "enrollment": enrolled["id"]})
        original = self.seed(manifest)
        if self.published_prefix:
            publication = json.loads(self.command(
                sys.executable, "-B", str(self.scripts / "hos-handover-capture"), "--project", PROJECT,
                "--artifact-root", str(evidence), "--holder", CLOUD, "--generation", "1",
                "--source", "codex", "--enrollment", enrolled["id"],
            ))
            require(publication["source_sha256"] == hashlib.sha256(original[1].read_bytes()).hexdigest(),
                    "the native source capture did not publish the exact rollout")
        other = self.seed() if seed_other else None
        require((other is None or original[0] != other[0]) and server.requests == 1 + seed_other
                and self.enroll() == dict(enrolled, session=original[0], path_bound=True),
                "the startup hook did not durably bind exactly one original native thread")
        self.seeded = original
        self.enrollment = enrolled["id"]
        before_claim = self.watch_claim(server, withdraw=withdraw) if watch else None
        approved = self.handback(original[0], server, before_claim=before_claim)
        require(approved["enrollment"] == enrolled["id"] and approved["session"] == original[0], "incorrect original enrollment selected")
        return original, other, approved

    def trigger_events(self, event, expected, *, field="attempt"):
        rows = [(row["seq"], json.loads(row["detail"])) for row in self.controller("journal") if row["event"] == event]
        return [(sequence, detail) for sequence, detail in rows if detail.get(field) == expected]

    def watch_claim(self, server, *, withdraw=False):
        @contextlib.contextmanager
        def watch(attempt, sequence, generation, report_id):
            session, rollout, inode = self.seeded
            approved = {"project": PROJECT, "holder": CLOUD, "provider": "codex", "generation": generation,
                        "attempt": attempt, "checkpoint_sequence": sequence, "original_generation": 1,
                        "enrollment": self.enrollment, "session": session, "worktree": str(self.repo),
                        "revision": self.checkpoint["revision"]}
            server.operator_scope, server.launch_temp = approved, self.launch_temp
            server.operator_observed = None
            server.phase, server.step, server.error, server.fenced = "resume", 0, None, False
            server.resumed_generation, server.report_id = generation, report_id
            posts, previous = server.posts, rollout.read_bytes()
            env = dict(self.env, TMPDIR=str(self.launch_temp))
            launcher = subprocess.Popen(self.operator_args(approved, watch=True), cwd=self.repo, env=env,
                                        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    rows = self.trigger_events("cloud_resume_intent_armed", attempt)
                    if rows:
                        armed_sequence, armed = rows[0]
                        break
                    if launcher.poll() is not None:
                        _, stderr = launcher.communicate()
                        raise RuntimeError(f"private watcher exited before arming: {stderr[:400]}")
                    time.sleep(.1)
                else:
                    raise RuntimeError("private watcher did not durably arm before the claim")
                require(len(rows) == 1 and armed["generation"] == generation and armed["checkpoint_sequence"] == sequence
                        and len(armed["intent"]) == 32 and server.posts == posts and launcher.poll() is None
                        and not any(row[0] == generation for row in once_launches()),
                        "watcher reached its provider or reserved a launch before claim")
                if withdraw:
                    self.controller("cloud-session-resume-withdraw", "--source", "codex", "--holder", CLOUD,
                                    "--generation", str(generation), "--attempt", attempt, "--expect-sequence", str(sequence),
                                    "--intent", armed["intent"], "--approve")
                yield  # The existing controller commits the separately approved claim here.
                stdout, stderr = launcher.communicate(timeout=70)
                if withdraw:
                    withdrawn, = self.trigger_events("cloud_resume_intent_withdrawn", armed["intent"], field="intent")
                    require(launcher.returncode != 0 and not stdout and withdrawn[1]["intent"] == armed["intent"]
                            and withdrawn[0] > armed_sequence and server.posts == posts and rollout.read_bytes() == previous
                            and not any(row[0] == generation for row in once_launches()),
                            "withdrawn watcher had a native effect after the explicit claim")
                else:
                    (claimed_sequence, _), = self.trigger_events("managed_handback_claimed", attempt, field="activation_id")
                    (reserved_sequence, reserved), = self.trigger_events("cloud_resume_launch_reserved", attempt)
                    records = [json.loads(line) for line in stdout.splitlines()]
                    native_reply = any(row.get("item", {}).get("text") == REPLY for row in records)
                    require(launcher.returncode == 0 and server.error is None and server.step == 4
                            and server.posts == posts + 4 and armed_sequence < claimed_sequence < reserved_sequence
                            and reserved["intent"] == armed["intent"] and native_reply
                            and any(row.get("thread_id") == session for row in records)
                            and rollout.stat().st_ino == inode and rollout.read_bytes().startswith(previous),
                            f"watcher did not complete the exact native resume after claim: {stderr[:400]}")
                    require(server.operator_observed is not None and not server.operator_observed[0].exists(),
                            "the watched native launcher retained its temporary attestation")
                    self.refuse_once_replays(server, approved, rollout)
            finally:
                if launcher.poll() is None:
                    launcher.terminate()
                    try:
                        launcher.communicate(timeout=3)
                    except subprocess.TimeoutExpired:
                        launcher.kill()
                        launcher.communicate()
                launcher.stdout.close()
                launcher.stderr.close()
        return watch

    def probe_watch(self, server, *, withdraw):
        original, _, approved = self.prepare_handback(server, watch=True, withdraw=withdraw)
        if withdraw:
            pending, = self.controller("inbox", "--unacked")
            require(pending["id"] == REPORT and server.posts == server.requests == 2,
                    "the withdrawn watcher changed the preserved pending report or requested inference")
            return {"codex": self.version, "withdrawn_before_claim": True, "claim_committed": True,
                    "pending_report_preserved": True, "native_resume_requests": 0}
        second_report = REPORT + "-second"
        self.claim_handback(original[0], server, cloud_generation=3, previous=approved["checkpoint_sequence"],
                            report_id=second_report, before_claim=self.watch_claim(server))
        require([row[0] for row in once_launches()] == [3, 5]
                and {row["id"]: (row["acked_by"], row["acked_generation"]) for row in self.controller("inbox")}
                == {REPORT: (CLOUD, 3), second_report: (CLOUD, 5)}
                and server.posts == server.requests == 10, "watched handbacks did not complete on the same thread")
        return {"codex": self.version, "explicit_claim_before_native_turn": True, "watched_generations": [3, 5],
                "original_native_session_preserved": True, "both_report_acknowledgments_preserved": True,
                "duplicate_launches_refused": True, "scripted_loopback_requests": server.requests}

    def verify_published_prefix(self, server, original, approved):
        _, rollout, inode = original
        generation = approved["generation"]
        saved = rollout.read_bytes()
        lines = saved.splitlines(keepends=True)
        for line_number, raw in enumerate(lines[1:], 1):
            row = json.loads(raw)
            payload = row.get("payload", {})
            if row["type"] == "response_item" and payload.get("role") == "assistant":
                for block in payload.get("content", []):
                    if block.get("text") == CODEX_ANSWER:
                        block["text"] += " Altered private fixture history."
                        lines[line_number] = (json.dumps(row) + "\n").encode()
                        break
                else:
                    continue
                break
        altered = b"".join(lines)
        require(altered != saved and lines[0] == saved.splitlines(keepends=True)[0],
                "fixture could not change one assistant record under the original header")
        try:
            rollout.write_bytes(altered)
            require(rollout.stat().st_ino == inode, "fixture did not preserve the original rollout inode")
            self.resume_check(approved["attempt"], approved["checkpoint_sequence"], generation=generation, expected=4)
            self.refuse_operator(server, approved, error="hos-supervisor refused",
                                 report_id=getattr(server, "report_id", REPORT))
            self.resume(server, original, approved, fenced=True, label=f"altered-prefix-launch-{generation}")
        finally:
            rollout.write_bytes(saved)
        return saved

    def repeat_handback(self, server, original, other, approved):
        second_report = REPORT + "-second"
        claimed, activation, sequence = self.claim_handback(
            original[0], server, cloud_generation=3, previous=approved["checkpoint_sequence"], report_id=second_report)
        require(claimed["owner"]["generation"] == 5, "repeat handback did not claim generation 5")
        self.resume_check(approved["attempt"], approved["checkpoint_sequence"], expected=3)
        second = self.resume_check(activation, sequence, generation=5)
        require(second["attempt"] != approved["attempt"] and second["checkpoint_sequence"] > approved["checkpoint_sequence"]
                and all(second[key] == approved[key] for key in ("enrollment", "session", "worktree", "revision")),
                "repeat handback did not reuse the original native enrollment")
        server.resumed_generation, server.report_id = 5, second_report
        previous = self.verify_published_prefix(server, original, second)
        wrong_nonce = self.resume(server, other, second, fenced=True, label="repeat-wrong-thread")
        right_nonce = self.run_operator(server, original, second)
        current = original[1].read_bytes()
        reports = {report["id"]: (report["acked_by"], report["acked_generation"])
                   for report in self.controller("inbox")}
        require(current.startswith(previous) and len(current) > len(previous)
                and wrong_nonce != right_nonce and reports == {REPORT: (CLOUD, 3), second_report: (CLOUD, 5)}
                and self.controller("inbox", "--unacked") == []
                and self.controller("handover-read")["handover"]["checkpoint"] == self.checkpoint,
                "repeat native resume did not preserve the rollout and both report acknowledgments")
        require(server.requests == 26 and server.posts == 26,
                "repeat native resume attempted an unexpected provider request")
        return {"repeat_ack_generation": 5, "repeat_stale_preflight_refused": True,
                "repeat_published_prefix_enforced": True, "repeat_existing_wrong_thread_fenced": True,
                "repeat_same_enrollment_and_native_transcript": True, "repeat_both_report_acknowledgments_preserved": True,
                "repeat_operator_post_exit": server.operator_exit}

    def probe(self, server, *, repeat=False):
        original, other, approved = self.prepare_handback(server)
        previous = self.verify_published_prefix(server, original, approved) if self.published_prefix else None
        wrong_nonce = self.resume(server, other, approved, fenced=True)
        right_nonce = self.run_operator(server, original, approved) if self.operator else self.resume(server, original, approved)
        report, = self.controller("inbox")
        expected_requests = 14 if self.published_prefix else 10
        require((report["id"], report["acked_by"], report["acked_generation"]) == (REPORT, CLOUD, 3)
                and self.controller("inbox", "--unacked") == [] and right_nonce != wrong_nonce
                and server.requests == expected_requests
                and server.title_requests == int(self.interactive) and server.posts == server.requests + server.title_requests
                and self.controller("handover-read")["handover"]["checkpoint"] == self.checkpoint,
                "Codex protected handback did not preserve the exact checkpoint and report acknowledgment")
        operator_proof = ({"operator_cli": True, "interactive_native_terminal": self.interactive,
                           "native_title_requests": server.title_requests,
                           "stale_and_preclaim_launch_refused": True,
                           "unrelated_server_and_duplicate_hook_refused": True, "approval_and_hook_configuration_unchanged": True,
                           "private_launch_directory_cleaned": True, "operator_post_exit": server.operator_exit}
                          if self.operator else {})
        if self.published_prefix:
            appended = original[1].read_bytes()
            check = self.resume_check(approved["attempt"], approved["checkpoint_sequence"])
            require(appended.startswith(previous) and len(appended) > len(previous) and check == approved,
                    "the actual native append did not preserve the published prefix and approved scope")
            operator_proof.update(altered_prefix_preflight_refused=True, altered_native_resume_hook_refused=True,
                                  exact_restored_prefix_and_native_append_verified=True)
        if repeat:
            operator_proof.update(self.repeat_handback(server, original, other, approved))
        if self.once:
            require([row[0] for row in once_launches()] == [3, 5], "the two one-shot claims did not retain both launch reservations")
            operator_proof.update(one_shot_reserved_before_native_provider=True,
                                  one_shot_duplicate_and_changed_prompt_blocked_after_launcher_exit=True,
                                  one_shot_reserved_generations=[3, 5])
        return {"codex": self.version, "original_native_startup_enrolled": True, "same_thread_and_rollout_resumed": True,
                "existing_wrong_thread_fenced_from_all_three_tools": True, "independent_launch_nonces": True,
                "resume_hook_wrote_private_receipt": True, "read_only_tools_and_explicit_ack_completed": True,
                "ack_generation": 3, "checkpoint_unchanged": True, "loopback_requests": server.requests, **operator_proof}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, type=Path)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--operator", action="store_true", help="exercise the headless operator resume launcher")
    modes.add_argument("--operator-interactive", action="store_true", help="exercise the operator launcher through a native PTY")
    modes.add_argument("--operator-pi", action="store_true", help="verify one approved Pi dispatch through native Codex")
    modes.add_argument("--operator-pi-dispatch", action="store_true", help="replay the installed Codex dispatch sequence with a scripted gateway")
    modes.add_argument("--operator-npu", action="store_true", help="verify one approved native NPU dispatch through Codex")
    modes.add_argument("--operator-npu-restart", action="store_true", help="verify native NPU report recovery across two Codex launches")
    parser.add_argument("--published-prefix", action="store_true", help="exercise the published transcript guard with --operator")
    parser.add_argument("--repeat-handback", action="store_true", help="exercise an additional claimed handback and native resume")
    parser.add_argument("--one-shot", action="store_true", help="require one durable launcher reservation per native handback")
    parser.add_argument("--watch-claim", action="store_true", help="arm a native watcher before each explicit claim")
    parser.add_argument("--withdraw-watch", action="store_true", help="withdraw the exact armed intent before the explicit claim")
    parser.add_argument("--hc", type=Path, help="absolute native Herdr CLI path for a worker dispatch")
    parser.add_argument("--pi-prefix", type=Path, help="absolute pinned Pi package prefix for a native Pi dispatch")
    parser.add_argument("--opencode", type=Path, help="absolute OpenCode 2.5.1 binary for --operator-npu")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    pi_mode = args.operator_pi or args.operator_pi_dispatch
    if args.published_prefix and not args.operator:
        parser.error("--published-prefix requires --operator")
    if args.repeat_handback and not args.published_prefix:
        parser.error("--repeat-handback requires --published-prefix")
    if args.one_shot and not args.repeat_handback:
        parser.error("--one-shot requires --repeat-handback")
    if args.watch_claim and (not args.published_prefix or args.one_shot or args.repeat_handback):
        parser.error("--watch-claim requires --published-prefix and runs its own two-cycle replay")
    if args.withdraw_watch and not args.watch_claim:
        parser.error("--withdraw-watch requires --watch-claim")
    if args.outside_netns:
        require(args.outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
                and Path.home() == ROOT / "fixture-home" and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "fixture requires private loopback, disposable profile, and no accelerator nodes")
        if pi_mode:
            from private_codex_resume_pi import run

            print(json.dumps(run(ordinary=args.operator_pi_dispatch), indent=2))
            return 0
        if args.operator_npu or args.operator_npu_restart:
            from private_codex_resume_npu import run

            print(json.dumps(run(restart_supervisor=args.operator_npu_restart), indent=2))
            return 0
        with provider(ResumeResponses) as server:
            trial = Trial(operator=args.operator, interactive=args.operator_interactive,
                          published_prefix=args.published_prefix, once=args.one_shot or args.watch_claim)
            result = (trial.probe_watch(server, withdraw=args.withdraw_watch) if args.watch_claim
                      else trial.probe(server, repeat=args.repeat_handback))
            print(json.dumps(result, indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap or not args.codex.is_absolute():
        parser.error("Bubblewrap and an absolute installed Codex path are required")
    with tempfile.TemporaryDirectory(prefix="hos-native-codex-resume-") as temp:
        passwd, hooks = Path(temp, "passwd"), Path(temp, "hooks.json")
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/fixture-home:/bin/sh\n")
        hooks.write_text(json.dumps(system_hooks("/candidate/lib" if pi_mode else "/hos/scripts")))
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(ROOT),
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
                "--ro-bind", str(hooks), "/etc/codex/hooks.json", "--ro-bind", str(SCRIPTS.parent), "/hos",
                "--ro-bind", str(args.codex.resolve(strict=True)), "/codex", "--setenv", "LANG", "C.UTF-8",
                "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(ROOT), "--", "/usr/bin/python3", "-B",
                f"/hos/tests/fixtures/{Path(__file__).name}", "--codex", "/codex", "--outside-netns", os.readlink("/proc/self/ns/net")]
        if args.operator:
            argv.append("--operator")
        if args.published_prefix:
            argv.append("--published-prefix")
        if args.repeat_handback:
            argv.append("--repeat-handback")
        if args.one_shot:
            argv.append("--one-shot")
        if args.watch_claim:
            argv.append("--watch-claim")
        if args.withdraw_watch:
            argv.append("--withdraw-watch")
        if args.operator_interactive:
            argv.append("--operator-interactive")
        if pi_mode:
            if not all(path is not None and path.is_absolute() for path in (args.hc, args.pi_prefix)):
                parser.error("native Pi dispatch requires absolute --hc and --pi-prefix paths")
            from private_codex_resume_pi import mounts

            split = argv.index("--")
            argv[split:split] = mounts(SCRIPTS, args.hc, args.pi_prefix)
            if args.operator_pi_dispatch:
                # The outer disposable Herdr starts workers with the ordinary system PATH.
                # Bind only the scripted systemctl there, without exposing a host manager.
                systemctl = Path(temp) / "systemctl"
                systemctl.write_text("#!/bin/sh\n" + shlex.join(("/usr/bin/env",
                    "FIXTURE_SYSTEMD_SOCKET=/scratch/gpu-fixture/systemd.sock", "/usr/bin/python3", "-B",
                    "/fixture/private_hos_pi_launcher.py", "--unit-shim")) + ' "$@"\n')
                systemctl.chmod(0o700)
                argv[argv.index("--"):argv.index("--")] = ["--ro-bind", str(systemctl), "/usr/bin/systemctl"]
            argv.append("--operator-pi-dispatch" if args.operator_pi_dispatch else "--operator-pi")
        if args.operator_npu or args.operator_npu_restart:
            if not all(path is not None and path.is_absolute() for path in (args.hc, args.opencode)):
                parser.error("the native NPU modes require absolute --hc and --opencode paths")
            from private_codex_resume_npu import mounts

            split = argv.index("--")
            argv[split:split] = mounts(args.hc, args.opencode)
            argv.append("--operator-npu-restart" if args.operator_npu_restart else "--operator-npu")
        return subprocess.run(argv, timeout=100).returncode


if __name__ == "__main__":
    sys.exit(main())
