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


def probe_quota(outside_netns):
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

    def supervisor(*args):
        output = subprocess.check_output((sys.executable, "-I", "-B", str(SCRIPTS / "hos-supervisor"), *args),
                                         cwd=cwd, env=env, text=True, timeout=5)
        return json.loads(output)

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

    with contextlib.ExitStack() as stack:
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), FixtureQuotaMessages))
        server.reject, server.requests = True, 0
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
                      "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "user", "--settings", str(overlay),
                      "--session-id", session), env)
        try:
            await_terminal(fd, str(cwd), "Yes,Itrustthisfolder", "entertoconfirm", settle=1)
            os.write(fd, b"\x1b[B\r")
            await_terminal(fd, "private-fixture-key", "DoyouwanttousethisAPIkey?", "entertoconfirm", settle=1)
            os.write(fd, b"\x1b[A\r")
            await_terminal(fd, "Claude Code", "/effort")
            os.write(fd, USER_TEXT.encode())
            time.sleep(.25)  # submit separately from the terminal paste
            os.write(fd, b"\r")
            await_terminal(fd, "Request rejected (429)", "Resend your message to try again")
            exhausted = await_quota(fd, "exhausted")
            rejected_requests = server.requests
            require(exhausted.get("status") == "exhausted"
                    and exhausted.get("owner_pin") == {"holder": holder, "generation": 1}
                    and 1 <= rejected_requests <= 8
                    and exhausted.get("detail") == {"error": "rate_limit", "session_id": session},
                    "native StopFailure did not record the exact pinned session")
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
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            os.close(fd)
    return {"claude": version, "native_stop_failure": "rate_limit", "native_stop_recovery": True,
            "same_pinned_session": True, "linked_exhaustion": True, "loopback_requests": server.requests}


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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude", required=True, type=Path)
    parser.add_argument("--quota-transition", action="store_true", help="exercise the bundled Claude quota hooks")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.claude.is_absolute():
        parser.error("use an absolute local Claude Code 2.1.345 binary path")
    if args.outside_netns:
        run = probe_quota if args.quota_transition else probe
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
        return subprocess.run(argv, timeout=55).returncode


if __name__ == "__main__":
    sys.exit(main())
