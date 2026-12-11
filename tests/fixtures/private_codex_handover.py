#!/usr/bin/env python3
"""Verify metadata capture of one Codex-native rollout in a private namespace."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile

from private_codex_context_campaign import app_server, require


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
PROJECT, TASK, ASSIGNMENT = "codex-handover-fixture", "native-proof", "codex-owner"
USER_TEXT = "Synthetic private request for the native handover fixture."
ASSISTANT_TEXT = "Synthetic private response carried only in the native rollout."


def probe(outside_netns):
    require(outside_netns != os.readlink("/proc/self/ns/net")
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "Codex fixture requires private loopback and no accelerator nodes")
    root = Path("/scratch")
    codex = Path.home() / ".codex"
    codex.mkdir(parents=True)
    codex.joinpath("config.toml").write_text("""
model = "gpt-5.3-codex"
model_provider = "private_fixture"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
check_for_update_on_startup = false
[model_providers.private_fixture]
name = "Offline handover fixture"
base_url = "http://127.0.0.1:9/v1"
wire_api = "responses"
request_max_retries = 0
""")
    repo, worker, state, evidence = (root / part for part in ("repo", "worker checkout", "state", "evidence"))
    repo.mkdir()
    evidence.mkdir()
    (state / "assignments").mkdir(parents=True)
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "HOS_SUPERVISOR_STATE_DIR": str(root / "supervisor")}

    def run(*argv, data=None):
        result = subprocess.run(argv, text=True, capture_output=True, input=data, timeout=15, env=env)
        if result.returncode:
            raise RuntimeError(f"private command failed with exit {result.returncode}: {result.stderr[:350]}")
        return result.stdout.strip()

    def git(*args):
        return run("git", "-C", str(repo), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args)

    def supervisor(*args, data=None):
        return json.loads(run(sys.executable, "-B", str(SCRIPTS / "hos-supervisor"), "--project", PROJECT,
                              *args, data=data))

    require(run("/codex", "--version") == "codex-cli 0.177.1", "expected installed Codex 0.177.1")
    plan = f"## Fixture {{#fixture}}\n- [~] Verify capture {{#{TASK}}}\n  by: {ASSIGNMENT}\n"
    git("init", "-q")
    (repo / "PLAN.md").write_text(plan)
    git("add", "PLAN.md")
    git("commit", "-qm", "approved fixture revision")
    revision = git("rev-parse", "HEAD")
    git("worktree", "add", "-q", "--detach", str(worker))
    with app_server(root / "app-server.jsonl") as (send, _):
        thread = send("thread/start", {"cwd": str(worker)})["thread"]
        session = thread["id"]
        send("thread/inject_items", {"threadId": session, "items": [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": USER_TEXT}]},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": ASSISTANT_TEXT}]},
        ]})
        observed = send("thread/read", {"threadId": session})["thread"]
        require(observed["id"] == session, "app-server returned another thread")
        rollout = Path(observed["path"])
    sessions = codex / "sessions"
    require(rollout.is_relative_to(sessions), "native rollout escaped the private sessions root")
    raw = rollout.read_bytes()
    require(all(text.encode() in raw for text in (USER_TEXT, ASSISTANT_TEXT)), "native rollout lacks fixture content")
    (state / "assignments" / f"{ASSIGNMENT}.json").write_text(json.dumps({
        "name": ASSIGNMENT, "source": "codex", "project": PROJECT, "task": TASK, "worktree": str(worker),
        "session": session, "revision": revision, "log": str(rollout),
    }))
    output = run(sys.executable, "-B", str(SCRIPTS / "hos-handover-capture"), "--project", PROJECT,
                 "--repo", str(repo), "--task", TASK, "--hos-state", str(state), "--artifact-root",
                 str(evidence), "--codex-sessions-root", str(sessions))
    capture = json.loads(output)
    ref = capture["evidence"]
    artifact = (evidence / ref["path"]).read_bytes()
    require(capture["assistant_events"] == 1 and ref["session"] == session
            and hashlib.sha256(artifact).hexdigest() == ref["sha256"]
            and json.loads(artifact.splitlines()[0])["source_sha256"] == hashlib.sha256(raw).hexdigest()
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
    supervisor("init", "--holder", "codex")
    supervisor("handover-save", "--holder", "codex", "--generation", "1", "--expect-sequence", "0",
               data=json.dumps(checkpoint))
    verified = supervisor("handover-context", "--artifact-root", str(evidence))["verification"]["evidence"][ref["id"]]
    require(verified == {"status": "verified", "session": session, "assistant_events": 1},
            "controller did not verify the native projection")
    git("commit", "--allow-empty", "-qm", "different checkpoint revision")
    checkpoint["revision"] = git("rev-parse", "HEAD")
    supervisor("handover-save", "--holder", "codex", "--generation", "1", "--expect-sequence", "1",
               data=json.dumps(checkpoint))
    stale = supervisor("handover-context", "--artifact-root", str(evidence))["verification"]["evidence"][ref["id"]]
    require(stale == {"status": "stale"}, "controller accepted a native projection at a different checkpoint revision")
    return {"codex": "0.177.1", "session": session, "revision": revision, "assistant_events": 1,
            "stdout_and_artifact_metadata_only": True, "controller_verified": True,
            "changed_checkpoint_revision_rejected": True, "model_turns": 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.codex.is_absolute():
        parser.error("use an absolute local Codex 0.177.1 binary path")
    if args.outside_netns:
        print(json.dumps(probe(args.outside_netns), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap:
        parser.error("Bubblewrap is required")
    with tempfile.TemporaryDirectory(prefix="hos-codex-handover-ns-") as directory:
        passwd = Path(directory) / "passwd"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/fixture-home:/bin/sh\n")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/scratch",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
                "--ro-bind", str(SCRIPTS.parent), "/hos", "--ro-bind", str(args.codex.resolve(strict=True)), "/codex",
                "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin", "--chdir", "/scratch",
                "--", "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{Path(__file__).name}", "--codex", "/codex",
                "--outside-netns", os.readlink("/proc/self/ns/net")]
        return subprocess.run(argv, timeout=80).returncode


if __name__ == "__main__":
    sys.exit(main())
