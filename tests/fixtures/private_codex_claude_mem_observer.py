#!/usr/bin/env python3
"""Exercise the pinned Claude-Mem hooks on a native, loopback-only Codex turn."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile

from private_claude_mem_observer import (
    BUILD_LOG, GATEWAY_PORT, LLM_TIMEOUT_MS, MARKER, MODEL, ROOT, TITLE, WORKER_PORT,
    ScriptedProvider, extract_verified, fixture_gateway, invoke, native_worker,
    observations, observer_metrics, require, serve, session_summaries, wait_for,
)
from private_cross_harness_memory import Provider, codex_message


CODEX_VERSION = "codex-cli 0.177.3"
CODEX_MODEL = "gpt-5.3-codex"
PROMPT = "Read the synthetic build log exactly once using the shell."
TOOL_CALL = "call_fixture_read"
COMMAND = f"/usr/bin/cat {BUILD_LOG}"
FINAL = "Read the fixture log."
SUMMARY = "Completed the native Codex fixture read."
HOOK_EVENTS = ("UserPromptSubmit", "PostToolUse", "Stop")
PROJECT = "fixture/alpha"
REMOTE = "https://example.invalid/" + PROJECT + ".git"
EXEC_RESULT = re.compile(
    r"Chunk ID: [a-f0-9]{6}\nWall time: [0-9]+\.[0-9]+ seconds\nProcess exited with code 0\n"
    r"Original token count: [0-9]+\nOutput:\n(?P<stdout>.*)\Z", re.DOTALL,
)


class CodexResponses(Provider):
    def codex(self, payload):
        index = self.server.codex_requests
        require("Authorization" not in self.headers and payload["model"] == CODEX_MODEL
                and PROMPT in json.dumps(payload["input"]) and index in (0, 1),
                "unexpected Codex request or credential")
        if index == 0:
            require(MARKER not in json.dumps(payload["input"])
                    and any(tool.get("name") == "exec_command" for tool in payload["tools"]),
                    "native Codex did not offer the shell control")
            item = {"id": "fc_fixture_read", "type": "function_call", "name": "exec_command",
                    "call_id": TOOL_CALL, "arguments": json.dumps({"cmd": COMMAND, "login": False}),
                    "status": "completed"}
        else:
            output, = [item["output"] for item in payload["input"]
                       if item.get("type") == "function_call_output" and item.get("call_id") == TOOL_CALL]
            require(MARKER in json.dumps(output), "native Codex did not return the exact shell evidence")
            item = codex_message(FINAL)
        self.server.codex_requests += 1
        result = {"id": f"resp_fixture_{index}", "object": "response", "created_at": 0, "status": "completed",
                  "model": CODEX_MODEL, "output": [item], "usage": {"input_tokens": 30, "output_tokens": 5,
                      "total_tokens": 35, "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}}}
        return [{"type": "response.created", "response": {**result, "status": "in_progress", "output": [], "usage": None}},
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {"type": "response.completed", "response": result}]


def run_codex(endpoint, checkout, env):
    profile = ROOT / "codex"
    profile.mkdir()
    (profile / "config.toml").write_text(f'''
model = "{CODEX_MODEL}"
model_provider = "private_fixture"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
check_for_update_on_startup = false
[model_providers.private_fixture]
name = "Private Codex hook validation"
base_url = "{endpoint}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
''')
    completed = subprocess.run(["/codex", "exec", "--json", PROMPT], cwd=checkout, env={**env, "CODEX_HOME": str(profile)},
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    require(completed.returncode == 0, f"native Codex failed: {completed.stderr[-1800:]} {completed.stdout[-1800:]}")
    rows = [json.loads(row) for row in completed.stdout.splitlines()]
    session, = [row["thread_id"] for row in rows if row["type"] == "thread.started"]
    items = [row["item"] for row in rows if row["type"] == "item.completed"]
    commands = [item for item in items if item["type"] == "command_execution"]
    require(len(commands) == 1 and MARKER in commands[0]["aggregated_output"]
            and [item["text"] for item in items if item["type"] == "agent_message"] == [FINAL],
            "native Codex result or command receipt differs")
    return session


def native_observation_source(data, observation_id):
    with closing(sqlite3.connect(f"{(data / 'claude-mem.db').as_uri()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT t.observation_id, t.project, t.content_session_id, t.platform_source,
                   t.tool_name, t.cwd, t.tool_use_id, t.tool_input, t.tool_response,
                   o.project AS observation_project, s.project AS session_project,
                   s.content_session_id AS native_session, s.platform_source AS native_platform
            FROM tool_uses AS t
            JOIN observations AS o ON o.id = t.observation_id AND o.memory_session_id = t.memory_session_id
            JOIN sdk_sessions AS s ON s.memory_session_id = o.memory_session_id
            WHERE o.id = ?
            LIMIT 2
        """, (observation_id,)).fetchall()
    require(len(rows) == 1, "observation requires exactly one native triggering tool use")
    return dict(rows[0])


def observation_matches_tool(row, expected, command, stdout):
    return (all(row.get(key) == value for key, value in expected.items())
            and json.loads(row["tool_input"]) == {"command": command}
            and json.loads(row["tool_response"]) == stdout)


def verify_observation_binding(data, observation_id, session, checkout, revision):
    capture = runpy.run_path("/hos/scripts/hos-handover-capture")
    store = capture["STORE"]
    native_root = ROOT / "codex" / "sessions"
    rollout, = native_root.rglob(f"*{session}.jsonl")
    native = capture["codex_log"](native_root, rollout, session, checkout, revision)
    assistant_events = capture["codex_metadata"](native, checkout)
    parse = store["handover_json"]
    header, *events = [parse(line) for line in native.splitlines() if line.strip()]
    branch = invoke(["git", "symbolic-ref", "--short", "HEAD"], cwd=checkout).strip()
    require(header["payload"]["git"] == {"commit_hash": revision, "branch": branch, "repository_url": REMOTE}
            and invoke(["git", "rev-parse", "--verify", "HEAD"], cwd=checkout).strip() == revision,
            "native rollout Git identity differs from the approved fixture")

    responses = [event["payload"] for event in events if event["type"] == "response_item"]
    call, = [event for event in responses if event["type"] == "function_call"]
    output, = [event for event in responses if event["type"] == "function_call_output"]
    arguments = parse(call["arguments"])
    result = EXEC_RESULT.fullmatch(output["output"])
    require(call["name"] == "exec_command" and call["call_id"] == output["call_id"] == TOOL_CALL
            and set(arguments) == {"cmd", "login"} and arguments["cmd"] == COMMAND
            and arguments["login"] is False and result is not None
            and result["stdout"].encode() == BUILD_LOG.read_bytes(),
            "pinned native rollout did not contain the exact successful fixture call and response")

    data_digest = hashlib.sha256(native).hexdigest()
    evidence, projection = capture["project_metadata"](
        "codex", session, {"project": "fixture-observation-binding", "task": "native-observation",
                           "assignment": "native-codex"},
        {"type": "session_meta", "payload": {"id": session}, "revision": revision},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant"}},
        assistant_events, data_digest,
    )
    evidence_root = ROOT / "observation-evidence"
    evidence_root.mkdir(mode=0o700)
    ref = projection["evidence"]
    capture["put_artifact"](evidence_root, ref["path"], evidence)
    checkpoint = {"revision": revision, "assignments": [projection["assignment"]]}
    verification = store["artifact_check"](
        evidence_root, ref, "fixture-observation-binding", checkpoint, source_sha256=data_digest)
    require(verification == {"status": "verified", "session": session, "assistant_events": 1}
            and store["artifact_check"](evidence_root, ref, "fixture-observation-binding",
                                        dict(checkpoint, revision="a" * 40), source_sha256=data_digest)["status"] == "stale"
            and store["artifact_check"](evidence_root, ref, "fixture-observation-binding",
                                        checkpoint, source_sha256="b" * 64)["status"] == "conflicting"
            and all(value.encode() not in evidence for value in (COMMAND, MARKER, TOOL_CALL, str(rollout))),
            "HOS projection did not retain the approved revision and metadata-only disclosure")

    observed = native_observation_source(data, observation_id)
    expected = {"observation_id": observation_id, "project": PROJECT, "observation_project": PROJECT,
                "session_project": PROJECT, "content_session_id": session, "native_session": session,
                "platform_source": "codex", "native_platform": "codex", "tool_name": "Bash",
                "cwd": str(checkout), "tool_use_id": call["call_id"]}
    require(observation_matches_tool(observed, expected, arguments["cmd"], result["stdout"]),
            "stored observation did not match the independently pinned native call and output")
    for field, foreign in {
        "project": "fixture/foreign", "observation_project": "fixture/foreign", "session_project": "fixture/foreign",
        "content_session_id": "foreign-session", "native_session": "foreign-session", "platform_source": "claude",
        "observation_id": observation_id + 1, "tool_use_id": "foreign-use", "cwd": "/scratch/foreign",
        "tool_input": json.dumps({"command": COMMAND + " other"}), "tool_response": json.dumps(result["stdout"] + "x"),
    }.items():
        require(not observation_matches_tool(dict(observed, **{field: foreign}), expected, arguments["cmd"], result["stdout"]),
                f"observation verifier accepted a substituted {field}")
    return {"tool_use_id_matches_rollout": True, "exact_command_and_stdout_bound": True,
            "approved_revision_verified": True, "metadata_only_projection_verified": True,
            "foreign_scope_and_changed_tool_bytes_refused": True}


def probe(outside_netns, version, *, verify_binding=False):
    require(outside_netns != os.readlink("/proc/self/ns/net")
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and Path.home() == ROOT / "home"
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "Codex observer requires private loopback, data and no accelerator nodes")
    Path.home().mkdir()
    require(invoke(["/codex", "--version"]).strip() == CODEX_VERSION, "wrong Codex version")
    checkout = BUILD_LOG.parent
    checkout.mkdir(parents=True)
    invoke(["git", "init", "-q"], cwd=checkout)
    invoke(["git", "remote", "add", "origin", REMOTE], cwd=checkout)
    BUILD_LOG.write_text(f"synthetic trace\n{MARKER}\n")
    if verify_binding:
        invoke(["git", "add", "build.log"], cwd=checkout)
        invoke(["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "-qm", "approved fixture input"], cwd=checkout)
        revision = invoke(["git", "rev-parse", "--verify", "HEAD"], cwd=checkout).strip()
    binding = {}
    data = ROOT / "claude-mem"
    data.mkdir()
    claude_config = Path.home() / ".claude"
    cached_plugin = claude_config / "plugins/cache/thedotmack/claude-mem" / version
    cached_plugin.parent.mkdir(parents=True)
    cached_plugin.symlink_to("/bundle", target_is_directory=True)
    settings = json.loads(Path("/fixture/claude-mem-settings.json").read_text())
    settings.update(
        CLAUDE_MEM_WORKER_HOST="127.0.0.1", CLAUDE_MEM_WORKER_PORT=str(WORKER_PORT),
        CLAUDE_MEM_WORKER_AUTOSTART="false", CLAUDE_MEM_OBSERVER_ENABLED="true",
        CLAUDE_MEM_CHROMA_ENABLED="false", CLAUDE_MEM_SERVER_VECTOR_SEARCH="false",
        CLAUDE_MEM_TRANSCRIPTS_ENABLED="false", CLAUDE_MEM_OPENAI_COMPAT_OBSERVATION_BATCH_SIZE="1",
        CLAUDE_MEM_LLM_TIMEOUT_MS=LLM_TIMEOUT_MS,
        CLAUDE_MEM_OPENAI_COMPAT_BASE_URL=f"http://127.0.0.1:{GATEWAY_PORT}/observer/v1",
    )
    (data / "settings.json").write_text(json.dumps(settings))
    env = dict(os.environ, CLAUDE_CONFIG_DIR=str(claude_config), CLAUDE_MEM_DATA_DIR=str(data),
               CLAUDE_MEM_TELEMETRY="false", DO_NOT_TRACK="1", CLAUDE_MEM_MEDIA_CAPTURE_ENABLED="false",
               CLAUDE_MEM_MEDIA_INFERENCE_ENABLED="false")
    with serve(ScriptedProvider) as observer, serve(CodexResponses) as codex:
        observer.requests, observer.request_kinds, observer.summary_text = [], [], SUMMARY
        codex.codex_requests, codex.error = 0, None
        hos, admitted, gateway = fixture_gateway(observer.server_port)
        with gateway, native_worker(env, version):
            session = run_codex(f"http://127.0.0.1:{codex.server_port}", checkout, env)
            require(codex.error is None and codex.codex_requests == 2, f"native Codex protocol failed: {codex.error}")
            rows = wait_for(lambda: observations(data), "native hook did not commit an observation")
            require(len(rows) == 1 and rows[0][1:3] == (TITLE, "fixture/alpha")
                    and json.loads(rows[0][3]) == [MARKER] and json.loads(rows[0][4]) == [str(BUILD_LOG)],
                    f"native observation differs: {rows}")
            with closing(sqlite3.connect(f"{(data / 'claude-mem.db').as_uri()}?mode=ro", uri=True)) as db:
                observed, = db.execute("""
                    SELECT content_session_id, project, platform_source, tool_name, observation_id, cwd,
                           tool_input, tool_response
                    FROM tool_uses
                """).fetchall()
            require(observed[:6] == (session, "fixture/alpha", "codex", "Bash", rows[0][0], str(checkout))
                    and str(BUILD_LOG) in observed[6] and MARKER in observed[7],
                    f"observed tool call differs: {observed}")
            if verify_binding:
                binding = verify_observation_binding(data, rows[0][0], session, checkout, revision)
            summaries = wait_for(lambda: session_summaries(data), "native Codex Stop did not commit a summary")
            require(summaries == [(session, "codex", "fixture/alpha", SUMMARY)],
                    "Codex summary does not match the same native thread and project")
            require(observations(data) == rows and observer.request_kinds == ["observation", "summary"]
                    and observer.requests == [(MODEL, True, False)] * 2 and admitted == [MODEL, MODEL]
                    and [(row["backend"], row["source"], row["status"]) for row in observer_metrics(hos)]
                    == [("npu", "observer", 200)] * 2, "observer forwarding scope/count differs")
            wait_for(lambda: hos.lease_status("agent-npu") == "free", "observer did not release its private agent slot")
    print(json.dumps({"codex": CODEX_VERSION, "claude_mem": version, "codex_requests": codex.codex_requests,
                      "observer_requests": len(observer.requests), "observer_request_kinds": observer.request_kinds,
                      "observer_authorization_header": False, "committed_observation": True,
                      "session_summaries": len(summaries), "exact_native_session": True, **binding}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "bun", "node", "codex"):
        parser.add_argument(f"--{name}", type=Path)
    parser.add_argument("--verify-observation-binding", action="store_true",
                        help="also verify exact native tool use against the approved Git revision and HOS projection")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--version", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        probe(args.outside_netns, args.version, verify_binding=args.verify_observation_binding)
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap or args.archive is None or any(path is None or not path.is_absolute()
                                               for path in (args.bun, args.node, args.codex)):
        parser.error("provide Bubblewrap, the reviewed archive, and absolute Bun, Node and Codex paths")
    repository = Path(__file__).resolve().parents[2]
    lock = json.loads((repository / "docs/bench/claude-mem-observer.lock.json").read_text())
    with tempfile.TemporaryDirectory(prefix="hos-codex-claude-mem-observer-") as temp:
        private = Path(temp)
        bundle = extract_verified(args.archive, private, lock)
        passwd = private / "passwd"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/home:/bin/sh\n")
        hooks = private / "hooks.json"
        upstream = json.loads((bundle / "hooks/codex-hooks.json").read_text())["hooks"]
        hooks.write_text(json.dumps({"hooks": {event: upstream[event] for event in HOOK_EVENTS}}))
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(ROOT),
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
                "--ro-bind", str(hooks), "/etc/codex/hooks.json", "--ro-bind", str(bundle), "/bundle",
                "--ro-bind", str(repository / "context/claude-mem.json"),
                "/fixture/claude-mem-settings.json", "--ro-bind", str(args.bun.resolve(strict=True)), "/runtime/bun",
                "--ro-bind", str(args.node.resolve(strict=True)), "/runtime/node",
                "--ro-bind", str(args.codex.resolve(strict=True)), "/codex", "--setenv", "LANG", "C.UTF-8",
                "--setenv", "PATH", "/runtime:/usr/bin:/bin", "--setenv", "HOME", "/scratch/home",
                "--setenv", "BUN_INSTALL_CACHE_DIR", "/scratch/bun-cache", "--chdir", str(ROOT)]
        scripts = ("hos", "hos-gateway", "hos-context")
        if args.verify_observation_binding:
            scripts += ("hos-supervisor", "hos-handover-capture", "hos-plan-attribution")
        for script in scripts:
            argv.extend(("--ro-bind", str(repository / "scripts" / script), f"/hos/scripts/{script}"))
        for fixture in (Path(__file__).name, "private_claude_mem_observer.py", "private_cross_harness_memory.py",
                        "private_claude_handover.py", "private_codex_context_campaign.py"):
            argv.extend(("--ro-bind", str(repository / "tests/fixtures" / fixture), f"/hos/tests/fixtures/{fixture}"))
        argv.extend(("--", "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{Path(__file__).name}",
                     "--outside-netns", os.readlink("/proc/self/ns/net"), "--version", lock["version"]))
        if args.verify_observation_binding:
            argv.append("--verify-observation-binding")
        return subprocess.run(argv, timeout=55).returncode


if __name__ == "__main__":
    sys.exit(main())
