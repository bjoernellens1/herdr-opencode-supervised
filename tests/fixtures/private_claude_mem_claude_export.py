"""Verify an explicitly reviewed Claude Bash observation in a sealed checkpoint."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import uuid

from observer import (
    BUILD_LOG, MARKER, MODEL, ROOT, SCRIPTS, TITLE, ScriptedProvider, fixture_gateway, invoke, native_worker,
    observations, require, serve, wait_for,
)


PROJECT, HOLDER, TASK = "claude-native-observation", "claude:private-observer", "native-bash"
COMMAND = f"/usr/bin/cat {BUILD_LOG}"
CALL_ID = "toolu_fixture_claude_bash"
PROMPT = "Run the single approved Bash read and verify the private result."
REPLY = "The approved read completed."
CLAUDE_MODEL = "claude-sonnet-4-6"


class ClaudeSource(ScriptedProvider):
    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        if self.path.split("?", 1)[0] != "/v1/messages" or not 1 <= size <= 512 * 1024:
            return self.send_error(404)
        body = json.loads(self.rfile.read(size))
        step = len(self.server.requests)
        wire = json.dumps(body["messages"])
        require(body["model"] == CLAUDE_MODEL and PROMPT in wire and step in (0, 1),
                "unexpected private native Claude request")
        if step == 0:
            require(any(tool["name"] == "Bash" for tool in body["tools"]), "Claude did not offer native Bash")
            block = {"type": "tool_use", "id": CALL_ID, "name": "Bash", "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps({"command": COMMAND})}
            stop = "tool_use"
        else:
            require(MARKER in wire and CALL_ID in wire, "Claude did not receive the exact native tool result")
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": REPLY}
            stop = "end_turn"
        self.server.requests.append(step)
        message = {"id": f"msg_native_{step}", "type": "message", "role": "assistant", "model": CLAUDE_MODEL,
                   "content": [], "stop_reason": None, "stop_sequence": None,
                   "usage": {"input_tokens": 13, "output_tokens": 0}}
        frames = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 5}},
            {"type": "message_stop"},
        ]
        data = "".join(f"event: {row['type']}\ndata: {json.dumps(row)}\n\n" for row in frames).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def hash_bytes(raw):
    return hashlib.sha256(raw).hexdigest()


def verified_observation(checkout, data, env, version):
    plan = f"- [~] Verify one native Bash observation {{#{TASK}}}\n  by: native-claude\n".encode()
    (checkout / "PLAN.md").write_bytes(plan)
    invoke(["git", "switch", "-q", "--orphan", "approved-observation"], cwd=checkout)
    invoke(["git", "add", "PLAN.md", BUILD_LOG.name], cwd=checkout)
    invoke(["git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "approved native observation"], cwd=checkout)
    revision = invoke(["git", "rev-parse", "HEAD"], cwd=checkout).strip()
    require(invoke(["/runtime/claude", "--version"], cwd=checkout).startswith("2.1.345 "), "unexpected Claude release")
    session = str(uuid.uuid4())
    base = "/runtime/bun --no-install /bundle/scripts/worker-service.cjs hook claude-code"
    settings = {"hooks": {
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": base + " session-init"}]}],
        "PostToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": base + " observation"}]}],
    }}
    with serve(ScriptedProvider) as observer, serve(ClaudeSource) as claude:
        observer.requests, claude.requests = [], []
        _, admitted, gateway = fixture_gateway(observer.server_port)
        with gateway, native_worker(env, version):
            native_env = {**env, "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{claude.server_port}",
                          "ANTHROPIC_API_KEY": "synthetic-private-fixture-key", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
            run = subprocess.run(
                ["/runtime/claude", "-p", "--model", CLAUDE_MODEL, "--session-id", session, "--output-format", "json",
                 "--tools", "Bash", "--allowedTools", f"Bash({COMMAND})", "--strict-mcp-config",
                 "--mcp-config", '{"mcpServers":{}}', "--setting-sources", "user", "--settings", json.dumps(settings), PROMPT],
                cwd=checkout, env=native_env, text=True, capture_output=True, timeout=16)
            require(run.returncode == 0 and json.loads(run.stdout).get("result") == REPLY
                    and claude.requests == [0, 1], "the private native Claude Bash turn failed")
            (observation,) = wait_for(lambda: observations(data), "Claude-Mem did not observe the native Bash call")
            require(observer.requests == [(MODEL, True, False)] and admitted == [MODEL],
                    "the stock hook did not issue exactly one private observer request")
    observation_id, _, observer_project, *_ = observation
    rollout, = (Path.home() / ".claude" / "projects").glob(f"*/{session}.jsonl")
    return attach_verified_export(checkout, data / "claude-mem.db", plan, revision, session, rollout,
                                  observation_id, observer_project)


def attach_verified_export(checkout, original, plan, revision, session, rollout, observation_id, observer_project):
    state, artifacts, snapshots = (ROOT / name for name in ("handover-state", "evidence", "snapshots"))
    for path in (state, artifacts, snapshots):
        path.mkdir(mode=0o700)
    (artifacts / "PLAN.md").write_bytes(plan)
    env = {"HOME": str(Path.home()), "PATH": os.defpath, "HOS_SUPERVISOR_STATE_DIR": str(state)}
    hidden = (COMMAND, MARKER, CALL_ID, str(rollout))

    def cli(script, *args, data=None, expected=0):
        result = subprocess.run([SCRIPTS / script, *args], cwd=checkout, env=env, input=data, text=True,
                                capture_output=True, timeout=8)
        require(result.returncode == expected and not any(value in result.stdout + result.stderr for value in hidden),
                f"private {script} returned unexpected or unredacted evidence: {result.returncode} {result.stderr[:250]}")
        return json.loads(result.stdout) if result.stdout else None

    def ctl(*args, data=None):
        return cli("hos-supervisor", "--project", PROJECT, *args, data=json.dumps(data) if data is not None else None)

    pin = ("--holder", HOLDER, "--generation", "1")
    cloud = (*pin, "--source", "claude")
    checkpoint = {"repository": observer_project, "branch": "refs/heads/approved-observation", "revision": revision,
                  "plan": {"path": "PLAN.md", "sha256": hash_bytes(plan)},
                  "tasks": [{"id": TASK, "title": "Verify native Bash", "state": "active", "acceptance": ["Read one observed result."]}],
                  "assignments": [{"name": "native-claude", "task": TASK, "source": "claude", "session": None}],
                  "pending_decisions": [], "evidence": []}
    ctl("init", "--holder", HOLDER)
    ctl("handover-save", *pin, "--expect-sequence", "0", "--checkout", str(checkout), data=checkpoint)
    enrollment = ctl("cloud-session-enroll", *cloud, "--approve", "--expect-sequence", "1", "--task", TASK,
                     "--assignment", "native-claude", "--repo", str(checkout), "--worktree", str(checkout),
                     "--provider-root", str(rollout.parent))
    ctl("cloud-session-bind", *cloud, "--enrollment", enrollment["id"], data={"session_id": session, "cwd": str(checkout),
         "transcript_path": str(rollout), "hook_event_name": "SessionStart", "source": "startup"})
    publication = cli("hos-handover-capture", "--project", PROJECT, *cloud, "--enrollment", enrollment["id"],
                      "--artifact-root", str(artifacts))
    ctl("cloud-capture-attach", *cloud, "--approve", "--expect-sequence", "1", "--artifact-root", str(artifacts), data=publication)
    before = ctl("handover-context", "--artifact-root", str(artifacts))
    ledger = (state / "supervisor.db").read_bytes()
    original_bytes = original.read_bytes()

    def snapshot(name, *, change=None):
        path = snapshots / f"{name}.db"
        with closing(sqlite3.connect(original.as_uri() + "?mode=ro", uri=True)) as src, closing(sqlite3.connect(path)) as dst:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
            if change == "stdout":
                (response,), = dst.execute("SELECT tool_response FROM tool_uses").fetchall()
                wrong = {**json.loads(response), "stdout": "fabricated"}
                dst.execute("UPDATE tool_uses SET tool_response=?", (json.dumps(wrong),))
            elif change == "tool-id":
                dst.execute("UPDATE tool_uses SET tool_use_id='wrong-fixture-tool'")
            if change is not None:
                dst.commit()
        path.chmod(0o600)
        return path, hash_bytes(path.read_bytes())

    def export(path, digest, *, expected=0):
        return cli("hos-context", "claude-mem-export", "--approve", "--project", PROJECT, *pin,
                   "--expect-sequence", "2", "--task", TASK, "--checkout", str(checkout),
                   "--artifact-root", str(artifacts), "--native-transcript", str(rollout),
                   "--transcript-evidence", publication["evidence"]["id"], "--snapshot", str(path),
                   "--snapshot-sha256", digest, "--observer-project", observer_project,
                   "--observation-id", str(observation_id), expected=expected)

    for changed in ("stdout", "tool-id"):
        denied = export(*snapshot(changed, change=changed), expected=1)
        require(denied is None and not list(artifacts.glob("claude-mem-*")), "changed tool evidence produced an export")
    reviewed = snapshot("reviewed")
    evidence = export(*reviewed)
    raw = (artifacts / evidence["path"]).read_bytes()
    require(evidence == export(*reviewed) and hash_bytes(raw) == evidence["sha256"]
            and all(value.encode() not in raw for value in (*hidden, TITLE))
            and (state / "supervisor.db").read_bytes() == ledger and original.read_bytes() == original_bytes
            and hash_bytes(reviewed[0].read_bytes()) == reviewed[1], "export altered approved state or leaked native content")
    ctl("handover-memory-attach", *pin, "--approve", "--expect-sequence", "2", "--checkout", str(checkout),
        "--artifact-root", str(artifacts), "--id", evidence["id"], "--task", TASK, "--source", "claude-mem",
        "--path", evidence["path"], "--sha256", evidence["sha256"])
    after = ctl("handover-context", "--artifact-root", str(artifacts))
    expected = before["verification"]["evidence"] | {evidence["id"]: {"status": "verified"}}
    require(after["owner"] == before["owner"] and after["handover"]["sequence"] == before["handover"]["sequence"] + 1
            and after["verification"]["evidence"] == expected, "explicit attachment did not verify under the same owner")
    return {"scripted_claude_requests": 2, "pinned_observer_requests": 1, "native_source": "claude",
            "exact_bash_observation_exported": True, "changed_stdout_and_tool_id_refused": True,
            "digest_only_artifact": True, "explicit_attachment_verified": True}
