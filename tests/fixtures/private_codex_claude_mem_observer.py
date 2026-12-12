#!/usr/bin/env python3
"""Exercise the pinned Claude-Mem hooks on a native, loopback-only Codex turn."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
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


def probe(outside_netns, version):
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
    invoke(["git", "remote", "add", "origin", "https://example.invalid/fixture/alpha.git"], cwd=checkout)
    BUILD_LOG.write_text(f"synthetic trace\n{MARKER}\n")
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
                      "session_summaries": len(summaries), "exact_native_session": True}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "bun", "node", "codex"):
        parser.add_argument(f"--{name}", type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--version", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        probe(args.outside_netns, args.version)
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
        for script in ("hos", "hos-gateway", "hos-context"):
            argv.extend(("--ro-bind", str(repository / "scripts" / script), f"/hos/scripts/{script}"))
        for fixture in (Path(__file__).name, "private_claude_mem_observer.py", "private_cross_harness_memory.py",
                        "private_claude_handover.py", "private_codex_context_campaign.py"):
            argv.extend(("--ro-bind", str(repository / "tests/fixtures" / fixture), f"/hos/tests/fixtures/{fixture}"))
        argv.extend(("--", "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{Path(__file__).name}",
                     "--outside-netns", os.readlink("/proc/self/ns/net"), "--version", lock["version"]))
        return subprocess.run(argv, timeout=55).returncode


if __name__ == "__main__":
    sys.exit(main())
