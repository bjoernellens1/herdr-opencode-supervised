#!/usr/bin/env python3
"""Verify capture of one Claude Code rollout produced with a private scripted provider."""

import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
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


def probe(outside_netns):
    require(outside_netns != os.readlink("/proc/self/ns/net")
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "Claude fixture requires private loopback and no accelerator nodes")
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
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.claude.is_absolute():
        parser.error("use an absolute local Claude Code 2.1.345 binary path")
    if args.outside_netns:
        print(json.dumps(probe(args.outside_netns), indent=2))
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
        return subprocess.run(argv, timeout=55).returncode


if __name__ == "__main__":
    sys.exit(main())
