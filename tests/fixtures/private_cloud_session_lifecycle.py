#!/usr/bin/env python3
"""Verify pinned native cloud lifecycle hooks with disposable loopback providers."""

import argparse
from contextlib import closing, contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
import uuid

from private_claude_handover import (
    ASSISTANT_TEXT as CLAUDE_ANSWER, MODEL as CLAUDE_MODEL, USER_TEXT as CLAUDE_PROMPT,
    FixtureMessages, require,
)


ROOT = Path("/scratch")
FIXTURE = Path(__file__).resolve()
CONTROLLER = "/hos/scripts/hos-supervisor"
FIXTURE_DIR = "/hos/tests/fixtures"
CODEX_MODEL = "gpt-5.3-codex"
CODEX_PROMPT = "Reply with the synthetic lifecycle marker."
CODEX_ANSWER = "Lifecycle fixture acknowledged."
TASK, ASSIGNMENT = "native-lifecycle", "cloud-owner"
EVENTS = ("SessionStart", "SessionEnd")


class FixtureResponses(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if self.path != "/v1/responses" or "Authorization" in self.headers or not 1 <= size <= 512 * 1024:
            return self.send_error(400)
        body = json.loads(self.rfile.read(size))
        users = [part.get("text") for item in body.get("input", []) if item.get("role") == "user"
                 for part in item["content"] if part.get("type") == "input_text"]
        if body.get("model") != CODEX_MODEL or not users or users[-1] != CODEX_PROMPT:
            return self.send_error(400)
        self.server.requests += 1
        message = {"type": "message", "id": "msg_lifecycle", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": CODEX_ANSWER, "annotations": []}]}
        response = {"id": "resp_lifecycle", "object": "response", "created_at": 0, "status": "completed",
                    "model": CODEX_MODEL, "output": [message],
                    "usage": {"input_tokens": 13, "output_tokens": 7, "total_tokens": 20,
                              "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens_details": {"reasoning_tokens": 0}}}
        events = [{"type": "response.created", "response": {**response, "status": "in_progress", "output": []}},
                  {"type": "response.output_item.done", "output_index": 0, "item": message},
                  {"type": "response.completed", "response": response}]
        data = "".join(f"event: {row['type']}\ndata: {json.dumps(row)}\n\n" for row in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@contextmanager
def provider(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.requests = 0
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(2)


def command(*args, env=None, cwd=ROOT, data=None, expected=0):
    result = subprocess.run(args, cwd=cwd, env=env, input=data, text=True, capture_output=True, timeout=30)
    require(result.returncode == expected, f"private {Path(args[0]).name} exit {result.returncode}: {result.stderr[:400]}")
    return result.stdout.strip()


def hook_args(source):
    return ("--holder", source, "--generation", "1", "--source", source)


def supervisor_args(source, *args):
    return (sys.executable, "-B", CONTROLLER, "--project", "native-" + source, *args)


def hook_settings(source, adapter=False):
    option = " --adapter" if adapter else ""
    handler = {"type": "command",
               "command": f"/usr/bin/python3 -B {FIXTURE_DIR}/{FIXTURE.name} --hook {source}{option}", "timeout": 3}
    return {"hooks": {event: [{"hooks": [handler]}] for event in EVENTS}}


def require_private_runtime(outside_netns):
    require(outside_netns and outside_netns != os.readlink("/proc/self/ns/net")
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))
            and os.environ.get("HOS_SUPERVISOR_STATE_DIR") == str(ROOT / "supervisor")
            and Path.home() == ROOT / "fixture-home",
            "fixture requires private loopback, private supervisor state and no accelerator nodes")


def native_hook(source, adapter):
    require_private_runtime(os.environ.get("HOS_FIXTURE_OUTSIDE_NETNS"))
    # Forward the original native bytes to the controller. Persist only selected metadata in scratch.
    raw = sys.stdin.buffer.read(16 * 1024 + 1)
    require(len(raw) <= 16 * 1024, "native hook input exceeded bound")
    row = json.loads(raw)
    if adapter:
        manifest = ROOT / "manifests" / f"{source}.json"
        result = subprocess.run((sys.executable, "-I", "-B", "/hos/scripts/hos-cloud-session-hook",
                                 "--manifest", manifest), input=raw, capture_output=True, timeout=2.8)
        require(not result.stdout and not result.stderr, f"{source} adapter emitted hook output")
        with closing(sqlite3.connect(ROOT / "supervisor" / "supervisor.db")) as db:
            enrolled = db.execute("SELECT id, session, transcript IS NOT NULL FROM cloud_session_enrollments WHERE project=?",
                                  ("native-" + source,)).fetchone()
        binding = {"id": enrolled[0], "session": enrolled[1], "path_bound": bool(enrolled[2])} if enrolled else None
    else:
        result = subprocess.run(supervisor_args(source, "cloud-session-bind", *hook_args(source), "--enrollment",
                                                (ROOT / f"{source}.receipt").read_text()),
                                input=raw, capture_output=True, timeout=2.5)
        binding = json.loads(result.stdout) if result.returncode == 0 else None
    selected = {field: row.get(field) for field in ("hook_event_name", "session_id", "cwd", "source",
                                                    "reason", "transcript_path")}
    selected.update(bind_code=result.returncode, result=binding)
    with (ROOT / f"{source}.hooks").open("a") as stream:
        stream.write(json.dumps(selected) + "\n")
    return result.returncode if adapter else 0


def enroll(repo, worker, revision, source, transcript_root, adapter):
    plan = (repo / "PLAN.md").read_bytes()
    checkpoint = {
        "repository": "fixture/hos", "revision": revision,
        "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan).hexdigest()},
        "tasks": [{"id": TASK, "title": "Verify lifecycle", "state": "active",
                   "acceptance": ["Verify exact native root metadata."]}],
        "assignments": [{"name": ASSIGNMENT, "task": TASK, "source": source, "session": None}],
        "pending_decisions": [], "evidence": [],
    }
    transcript_root.mkdir(parents=True)
    command(*supervisor_args(source, "init", "--holder", source))
    command(*supervisor_args(source, "handover-save", "--holder", source, "--generation", "1", "--expect-sequence", "0"),
            data=json.dumps(checkpoint))
    enrolled = json.loads(command(*supervisor_args(source, "cloud-session-enroll", *hook_args(source),
                                                    "--expect-sequence", "1", "--approve", "--task", TASK,
                                                    "--assignment", ASSIGNMENT, "--repo", repo, "--worktree", worker,
                                                    "--provider-root", transcript_root)))
    (ROOT / f"{source}.receipt").write_text(enrolled["id"])
    if adapter:
        evidence = ROOT / f"{source}-evidence"
        evidence.mkdir()
        manifests = ROOT / "manifests"
        manifests.mkdir(mode=0o700, exist_ok=True)
        manifest = manifests / f"{source}.json"
        manifest.write_text(json.dumps({
            "project": "native-" + source, "provider": source, "holder": source, "generation": enrolled["generation"],
            "enrollment": enrolled["id"], "worktree": str(worker), "state_dir": str(ROOT / "supervisor"),
            "evidence_root": str(evidence), "capture_on_close": True,
        }))
        manifest.chmod(0o600)
    return enrolled


def verify_durable_path(source, transcript_root, receipt, session):
    native_path, = transcript_root.rglob(f"*{session}.jsonl")
    with closing(sqlite3.connect(ROOT / "supervisor" / "supervisor.db")) as db:
        actual = db.execute("SELECT id, holder, generation, sequence, session, transcript "
                            "FROM cloud_session_enrollments WHERE project=?",
                            ("native-" + source,)).fetchone()
    require(native_path.is_file() and actual == (receipt["id"], source, receipt["generation"], receipt["sequence"],
                                                  session, str(native_path.relative_to(transcript_root))),
            f"{source} durable enrollment does not match the receipt and native session path")
    return native_path


def verify(source, worker, transcript_root, receipt, session):
    hook_log = ROOT / f"{source}.hooks"
    events = [json.loads(line) for line in hook_log.read_text().splitlines()] if hook_log.is_file() else []
    require([row["hook_event_name"] for row in events] == list(EVENTS),
            f"{source} lifecycle did not yield both expected root events: "
            + repr([(row["hook_event_name"], row["bind_code"]) for row in events]))
    start, end = events
    require(all((row["session_id"], row["cwd"], row["bind_code"]) == (session, str(worker), 0)
                and (row["result"]["id"], row["result"]["session"]) == (receipt["id"], session) for row in events),
            f"{source} rejected or misattributed native root metadata: "
            + repr([(row["hook_event_name"], row["bind_code"], row["source"], row["transcript_path"] is None)
                    for row in events]))
    native_path = verify_durable_path(source, transcript_root, receipt, session)
    require(end["transcript_path"] == str(native_path)
            and start["transcript_path"] in (None, str(native_path))
            and start["result"]["path_bound"] == (start["transcript_path"] is not None)
            and end["result"]["path_bound"],
            f"{source} hook path does not match the independently observed native file location")
    return {"startup_path_present": start["transcript_path"] is not None, "path_bound_at_start": start["result"]["path_bound"],
            "end_reason": end["reason"], "durable_path_matches": True, "events": list(EVENTS)}


def attach_metadata(source, original, published, evidence_root):
    receipt = json.loads(published)
    ref = receipt["evidence"]
    sequence = receipt["checkpoint_sequence"]
    flags = (*hook_args(source), "--expect-sequence", str(sequence), "--artifact-root", str(evidence_root))
    expected = {**original["handover"]["checkpoint"], "assignments": [receipt["assignment"]], "evidence": [ref]}
    proposal = json.loads(command(*supervisor_args(source, "cloud-capture-propose", *flags), data=published))
    require(proposal == expected and json.loads(command(*supervisor_args(source, "handover-read"))) == original,
            f"{source} proposal changed native evidence or the prior checkpoint")
    attach_args = supervisor_args(source, "cloud-capture-attach", *flags, "--approve")
    outcome = json.loads(command(*attach_args, data=published))
    require(outcome == {"holder": source, "generation": 1, "sequence": sequence + 1,
                        "enrollment": receipt["enrollment"], "evidence_id": ref["id"]},
            f"{source} attachment did not return the exact one-step metadata receipt")
    verified = json.loads(command(*supervisor_args(source, "handover-context", "--artifact-root", evidence_root)))
    verification = verified.pop("verification")
    updated = {**original["handover"], "checkpoint": expected, "sequence": sequence + 1,
               "updated": verified["handover"]["updated"]}
    require(verified == {**original, "handover": updated}
            and verification["evidence"] == {ref["id"]: {"status": "verified", "session": ref["session"],
                                                         "assistant_events": receipt["assistant_events"]}},
            f"{source} attachment did not preserve the approved metadata and scope")
    require(not command(*attach_args, data=published, expected=4)
            and json.loads(command(*supervisor_args(source, "handover-read"))) == verified,
            f"{source} stale attachment approval changed the committed checkpoint")
    return {"published_receipt_attached": True, "verified_checkpoint_sequence": sequence + 1,
            "stale_attachment_refused": True}


def publish_metadata(source, enrollment, session, adapter, *, attach=False):
    evidence = ROOT / f"{source}-evidence"
    evidence.mkdir(exist_ok=True)
    if adapter:
        record = evidence / f"cloud-capture-{enrollment['id']}.json"
        require(record.is_file() and record.stat().st_mode & 0o777 == 0o600,
                f"{source} adapter did not leave an owner-only publication receipt")
        published = record.read_text()
    checkpoint = command(*supervisor_args(source, "handover-read"))
    capture = (sys.executable, "-B", "/hos/scripts/hos-handover-capture", "--project", "native-" + source,
               *hook_args(source), "--enrollment", enrollment["id"], "--artifact-root", evidence)
    receipt = json.loads(command(*capture))
    require(receipt["enrollment"] == enrollment["id"] and receipt["assignment"]["session"] == session
            and receipt["assistant_events"] == 1 and (not adapter or json.loads(published) == receipt)
            and json.loads(command(*capture)) == receipt,
            f"{source} native capture receipt did not match the enrollment and idempotent retry")
    ref = receipt["evidence"]
    artifact = (evidence / ref["path"]).read_bytes()
    require(hashlib.sha256(artifact).hexdigest() == ref["sha256"]
            and all(value.encode() not in artifact for value in (CODEX_PROMPT, CODEX_ANSWER, CLAUDE_PROMPT, CLAUDE_ANSWER))
            and command(*supervisor_args(source, "handover-read")) == checkpoint,
            f"{source} capture did not leave the approved checkpoint intact with metadata-only evidence")
    result = {"receipt_published": True, "assistant_events": 1, "identical_retry": True, "checkpoint_unchanged": True}
    if adapter:
        result["hook_output_empty"] = True
    if attach:
        result["checkpoint_unchanged_by_publication"] = result.pop("checkpoint_unchanged")
        result.update(attach_metadata(source, json.loads(checkpoint), published, evidence))
    return result


def probe(outside_netns, publish, adapter, claude_per_launch=False, *, attach=False):
    require_private_runtime(outside_netns)
    home = Path.home()
    home.mkdir()
    repo, worker = ROOT / "repo", ROOT / "worker"
    repo.mkdir()
    plan = f"- [~] Verify lifecycle {{#{TASK}}}\n  by: {ASSIGNMENT}\n"
    (repo / "PLAN.md").write_text(plan)

    def git(*args):
        return command("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args, cwd=repo)

    git("init", "-q")
    git("add", "PLAN.md")
    git("commit", "-qm", "approved fixture revision")
    revision = git("rev-parse", "HEAD")
    git("worktree", "add", "-q", "--detach", worker)
    codex_version = command("/codex", "--version")
    claude_version = command("/claude", "--version")
    require(codex_version == "codex-cli 0.177.1" and claude_version.startswith("2.1.345 "),
            "expected Codex 0.177.1 and Claude Code 2.1.345")
    codex = home / ".codex"
    transcript_root = codex / "sessions"
    receipt = enroll(repo, worker, revision, "codex", transcript_root, adapter)
    with provider(FixtureResponses) as api:
        (codex / "config.toml").write_text(f"""
model = "{CODEX_MODEL}"
model_provider = "private_fixture"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
check_for_update_on_startup = false
[model_providers.private_fixture]
name = "Private HOS fixture"
base_url = "http://127.0.0.1:{api.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""")
        output = command("/codex", "exec", "--json", "-", cwd=worker, data=CODEX_PROMPT)
        records = [json.loads(line) for line in output.splitlines()]
        session, = [row["thread_id"] for row in records if row.get("type") == "thread.started"]
        require(api.requests == 1 and any(row.get("item", {}).get("text") == CODEX_ANSWER for row in records),
                "Codex did not complete the exact scripted turn")
    codex_result = verify("codex", worker, transcript_root, receipt, session)
    if publish or adapter:
        codex_result.update(publish_metadata("codex", receipt, session, adapter, attach=attach))
    claude = home / ".claude"
    transcript_root = claude / "projects" / "-scratch-worker"
    receipt = enroll(repo, worker, revision, "claude", transcript_root, adapter)
    approved_before = command(*supervisor_args("claude", "handover-read"))
    settings_file = claude / "settings.json"
    session = str(uuid.uuid4())
    if claude_per_launch:
        manifest = ROOT / "manifests" / "claude.json"
        flags = ("--settings", command(sys.executable, "-I", "-B", "/hos/scripts/hos-cloud-session-hook",
                                       "--manifest", manifest, "--claude-settings", cwd=worker))
    else:
        settings_file.write_text(json.dumps(hook_settings("claude", adapter)))
        flags = ()

    class EnrolledMessages(FixtureMessages):
        def do_POST(self):
            with closing(sqlite3.connect(ROOT / "supervisor" / "supervisor.db")) as db:
                row = db.execute("SELECT id, session FROM cloud_session_enrollments WHERE project=?",
                                 ("native-claude",)).fetchone()
            if row != (receipt["id"], session):
                return self.send_error(409, "native startup enrollment was not bound before the model request")
            return super().do_POST()

    with provider(EnrolledMessages if claude_per_launch else FixtureMessages) as api:
        env = {**os.environ, "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{api.server_port}",
               "ANTHROPIC_API_KEY": "synthetic-private-fixture-key", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        response = json.loads(command("/claude", "-p", "--model", CLAUDE_MODEL, "--session-id", session,
                                      "--output-format", "json", "--tools", "", "--strict-mcp-config", "--mcp-config",
                                      '{"mcpServers":{}}', "--setting-sources", "user", *flags, CLAUDE_PROMPT, cwd=worker, env=env))
        require(api.requests == 1 and response.get("result") == CLAUDE_ANSWER and response.get("session_id") == session,
                "Claude did not complete the exact scripted turn")
    if claude_per_launch:
        verify_durable_path("claude", transcript_root, receipt, session)
        require(not settings_file.exists() and not (worker / ".claude").exists()
                and command(*supervisor_args("claude", "handover-read")) == approved_before,
                "per-launch Claude hook wrote settings or changed the approved checkpoint")
        claude_result = {"bound_before_provider_turn": True, "durable_path_matches": True,
                         "launch_settings_only": True}
    else:
        claude_result = verify("claude", worker, transcript_root, receipt, session)
    if publish or adapter:
        claude_result.update(publish_metadata("claude", receipt, session, adapter, attach=attach))
        if claude_per_launch:
            claude_result.pop("hook_output_empty", None)
    print(json.dumps({codex_version: codex_result, claude_version: claude_result}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--claude", type=Path)
    parser.add_argument("--publish-metadata", action="store_true", help="also capture the synthetic native logs")
    parser.add_argument("--adapter", action="store_true", help="run the owner-scoped adapter at native start and close")
    parser.add_argument("--attach-capture", action="store_true", help="explicitly attach the native close-hook receipt in the private ledger")
    parser.add_argument("--claude-per-launch", action="store_true", help="pass the adapter settings only to this Claude launch")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--hook", choices=("codex", "claude"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.claude_per_launch and not args.adapter:
        parser.error("--claude-per-launch requires --adapter")
    if args.attach_capture and not args.adapter:
        parser.error("--attach-capture requires --adapter")
    if args.hook:
        return native_hook(args.hook, args.adapter)
    if args.outside_netns:
        probe(args.outside_netns, args.publish_metadata, args.adapter, args.claude_per_launch, attach=args.attach_capture)
        return 0
    if any(path is None or not path.is_absolute() for path in (args.codex, args.claude)):
        parser.error("provide absolute paths to both pinned binaries")
    bwrap = shutil.which("bwrap")
    if not bwrap:
        parser.error("Bubblewrap is required")
    with tempfile.TemporaryDirectory(prefix="hos-native-lifecycle-") as directory:
        passwd, settings = (Path(directory) / name for name in ("passwd", "hooks.json"))
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/fixture-home:/bin/sh\n")
        settings.write_text(json.dumps(hook_settings("codex", args.adapter)))
        outside_netns = os.readlink("/proc/self/ns/net")
        command_line = [
            bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
            "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(ROOT),
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
            "--ro-bind", str(settings), "/etc/codex/hooks.json",
            "--ro-bind", str(FIXTURE), f"{FIXTURE_DIR}/{FIXTURE.name}",
            "--ro-bind", str(FIXTURE.with_name("private_claude_handover.py")), f"{FIXTURE_DIR}/private_claude_handover.py",
            "--ro-bind", str(FIXTURE.parents[2] / "scripts" / "hos-supervisor"), CONTROLLER,
            "--ro-bind", str(args.codex.resolve(strict=True)), "/codex",
            "--ro-bind", str(args.claude.resolve(strict=True)), "/claude",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin",
            "--setenv", "HOS_FIXTURE_OUTSIDE_NETNS", outside_netns,
            "--setenv", "HOS_SUPERVISOR_STATE_DIR", str(ROOT / "supervisor"), "--chdir", str(ROOT),
            "--", "/usr/bin/python3", "-B", f"{FIXTURE_DIR}/{FIXTURE.name}",
            "--outside-netns", outside_netns,
        ]
        if args.publish_metadata or args.adapter:
            scripts = FIXTURE.parents[2] / "scripts"
            for name in ("hos-handover-capture", "hos-plan-attribution"):
                command_line[1:1] = ("--ro-bind", str(scripts / name), f"/hos/scripts/{name}")
        if args.publish_metadata:
            command_line.append("--publish-metadata")
        if args.adapter:
            adapter = FIXTURE.parents[2] / "scripts" / "hos-cloud-session-hook"
            command_line[1:1] = ("--ro-bind", str(adapter), "/hos/scripts/hos-cloud-session-hook")
            command_line.append("--adapter")
        if args.claude_per_launch:
            command_line.append("--claude-per-launch")
        if args.attach_capture:
            command_line.append("--attach-capture")
        return subprocess.run(command_line, timeout=75).returncode


if __name__ == "__main__":
    sys.exit(main())
