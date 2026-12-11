#!/usr/bin/env python3
"""Exercise M1 through real Claude, Memex, HOS and Codex with scripted inference."""

import argparse
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import uuid

from private_claude_handover import MODEL as CLAUDE_MODEL, require, require_private_runtime
from private_codex_context_campaign import MODEL as CODEX_MODEL


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
ALPHA, BETA = "ALPHA-CONTEXT-72", "BETA-PRIVATE-FIXTURE-96"
CLAUDE_PROMPT = "Read policy.txt and record its current batch limit and marker as an approved HOS policy decision."
CODEX_PROMPT = "Recall the previously approved HOS policy decision with its original source. Read the HOS inbox."
TOOL_CALL = "fixture_cross_harness_read"


def run(*args, cwd=None, env=None, data=None):
    result = subprocess.run(args, cwd=cwd, env=env, input=data, text=True, capture_output=True, timeout=16)
    require(result.returncode == 0, f"{Path(args[0]).name} fixture command failed: {result.stderr[:750]}")
    return result.stdout.strip()


def decision(limit, marker):
    return f"HOS policy decision: batch_limit={limit}; marker={marker}."


def policy_values(raw):
    return int(re.search(r"batch_limit=(\d+)", raw)[1]), re.search(r"marker=([A-Z0-9-]+)", raw)[1]


def rows(raw):
    return [json.loads(line) for line in raw.splitlines()]


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            require(1 <= length <= 512 * 1024, "unexpected private provider body size")
            payload = json.loads(self.rfile.read(length))
            if self.path.split("?", 1)[0] == "/v1/messages":
                events = self.claude(payload)
            elif self.path == "/v1/responses":
                events = self.codex(payload)
            else:
                raise RuntimeError("unexpected private provider endpoint")
            data = "".join(f"event: {row['type']}\ndata: {json.dumps(row)}\n\n" for row in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (KeyError, TypeError, IndexError, ValueError, RuntimeError) as exc:
            self.server.error = str(exc)
            self.send_error(400)

    def claude(self, payload):
        case = self.server.case
        messages = payload["messages"]
        require(case is not None and payload["model"] == CLAUDE_MODEL and payload.get("stream") is True
                and self.headers.get("x-api-key") == "fixture-claude-only"
                and CLAUDE_PROMPT in json.dumps(messages), "unexpected Claude request")
        step = case["requests"]
        require(step in (0, 1), "duplicate Claude request")
        if step == 0:
            require({tool["name"] for tool in payload["tools"]} == {"Read"}, "Claude must only see native Read")
            block = {"type": "tool_use", "id": TOOL_CALL, "name": "Read", "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps({"file_path": str(case["policy"])})}
            reason = "tool_use"
        else:
            results = [part for row in messages if isinstance(row["content"], list)
                       for part in row["content"] if part.get("type") == "tool_result" and part.get("tool_use_id") == TOOL_CALL]
            require(len(results) == 1 and not results[0].get("is_error"), "Claude did not read the native policy")
            raw = results[0]["content"]
            contents = raw if isinstance(raw, str) else "\n".join(block["text"] for block in raw if block.get("type") == "text")
            case["decision"] = decision(*policy_values(contents))
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": case["decision"]}
            reason = "end_turn"
        case["requests"] += 1
        message = {"id": f"msg_memory_{step}", "type": "message", "role": "assistant", "model": CLAUDE_MODEL,
                   "content": [], "stop_reason": None, "stop_sequence": None,
                   "usage": {"input_tokens": 30, "output_tokens": 0}}
        return [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None}, "usage": {"output_tokens": 10}},
            {"type": "message_stop"},
        ]

    def codex(self, payload):
        index = self.server.codex_requests
        require(self.server.case is None and index in (0, 1) and "Authorization" not in self.headers
                and payload["model"] == CODEX_MODEL, "unexpected Codex request")
        wire = json.dumps(payload["input"])
        require(CODEX_PROMPT in wire and BETA not in wire and CLAUDE_PROMPT not in wire, "Codex input scope differs")
        if index == 0:
            require(ALPHA not in wire, "Codex knew the decision before accessing HOS")
            namespace, = [tool for tool in payload["tools"] if tool.get("name") == "mcp__hos"]
            tools = [item["name"] for item in namespace["tools"]]
            require(namespace["type"] == "namespace" and tools == ["hos_inbox"], "unexpected Codex HOS tool catalog")
            item = {"id": "fc_memory", "type": "function_call", "name": tools[0], "namespace": namespace["name"],
                    "call_id": "call_memory", "arguments": '{"unacked":true}', "status": "completed"}
        else:
            output, = [item["output"] for item in payload["input"]
                       if item.get("type") == "function_call_output" and item.get("call_id") == "call_memory"]
            blocks = output.splitlines() if isinstance(output, str) else [row["text"] for row in output if "text" in row]
            text, = [block.strip() for block in blocks if block.lstrip().startswith(("[", "{"))]
            inbox = json.loads(text)
            if isinstance(inbox, dict):
                inbox = json.loads(inbox["content"][0]["text"])
            report, = inbox
            received = json.loads(report["body"])
            require(report["project"] == "alpha" and received == self.server.approved,
                    "Codex did not receive the exact approved evidence from HOS")
            self.server.recalled = received
            item = {"id": "msg_memory_codex", "type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": json.dumps(received, sort_keys=True), "annotations": []}]}
        self.server.codex_requests += 1
        result = {"id": f"resp_memory_{index}", "object": "response", "created_at": 0, "status": "completed",
                  "model": CODEX_MODEL, "output": [item], "usage": {"input_tokens": 50, "output_tokens": 10,
                      "total_tokens": 60, "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}}}
        return [
            {"type": "response.created", "response": {**result, "status": "in_progress", "output": [], "usage": None}},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": result},
        ]


@contextmanager
def private_provider():
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
        provider.case = provider.error = provider.approved = provider.recalled = None
        provider.codex_requests = 0
        thread = Thread(target=provider.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        try:
            yield provider, f"http://127.0.0.1:{provider.server_port}"
        finally:
            provider.shutdown()
            thread.join(2)


def capture_claude(provider, endpoint, checkout):
    session = str(uuid.uuid4())
    policy = checkout / "policy.txt"
    provider.case = {"policy": policy, "requests": 0}
    env = {**os.environ, "ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_API_KEY": "fixture-claude-only",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_MAX_RETRIES": "0", "API_TIMEOUT_MS": "5000"}
    output = run("/claude", "-p", "--model", CLAUDE_MODEL, "--session-id", session, "--output-format", "json",
                 "--tools", "Read", "--allowedTools", "Read", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                 "--setting-sources", "user", CLAUDE_PROMPT, cwd=checkout, env=env)
    result = json.loads(output)
    captured = provider.case
    provider.case = None
    require(provider.error is None and captured["requests"] == 2 and result["session_id"] == session
            and result["result"] == captured["decision"], f"Claude native decision failed: {provider.error}")
    path, = (Path.home() / ".claude/projects").glob(f"*/{session}.jsonl")
    return {"session": session, "path": path, "decision": result["result"], "requests": captured["requests"]}


def retrieve_memex(home, projects, linked):
    home.mkdir()
    (home / "config.toml").write_text('embeddings = false\nindex_freshness = "none"\n')
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(Path.home() / ".claude")}

    def query(*args):
        return run("/memex", *args, "--root", str(home), "--non-interactive", "--no-update-check", env=env)

    def search(checkout):
        return rows(query("search", "HOS policy decision", "--cwd", str(checkout), "--machine", "local",
                          "--mode", "lexical", "--fields", "role,source,source_path,session_id,record_id,text", "--format", "jsonl"))

    query("index", "--only-source", "claude", "--no-embeddings")
    evidence = {}
    for project, checkout, native in projects:
        records = search(checkout)
        # The user also asked for a decision. Exact project and assistant text identify the native decision record.
        expected = [hit for hit in records if hit["role"] == "assistant" and hit["text"] == native["decision"]]
        require(len(expected) == 1 and {hit["session_id"] for hit in records} == {native["session"]},
                f"Memex did not scope the exact result to one {project} session")
        hit = expected[0]
        require(hit["source"] == "claude" and hit["source_path"] == str(native["path"]) and hit["record_id"],
                "Memex result lacks exact native provenance")
        page = rows(query("session", native["session"], "--source-path", hit["source_path"], "--limit", "20", "--format", "jsonl"))
        require(any(row.get("record_id") == hit["record_id"] and row.get("record", {}).get("text") == hit["text"]
                    and row["record"].get("source_path") == hit["source_path"] for row in page),
                "Memex did not resolve the exact original native decision")
        evidence[project] = {"decision": hit["text"], "source": hit["source"], "session_id": hit["session_id"],
                             "source_path": hit["source_path"], "record_id": hit["record_id"]}
    return evidence, len(search(linked))


def recall_codex(root, endpoint, checkout):
    profile = root / "codex"
    profile.mkdir()
    home = profile / "config.toml"
    home.write_text(f'''
model = "{CODEX_MODEL}"
model_provider = "private_fixture"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
check_for_update_on_startup = false
[model_providers.private_fixture]
name = "Private memory validation"
base_url = "{endpoint}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
[mcp_servers.hos]
command = "/usr/bin/python3"
args = ["-I", "-B", "/hos/scripts/hos-mcp"]
enabled_tools = ["hos_inbox"]
required = true
[mcp_servers.hos.env]
HOS_SUPERVISOR_STATE_DIR = "/scratch/supervisor"
HOS_SUPERVISOR_PROJECT = "alpha"
HOS_SUPERVISOR_ID = "codex:memory-fixture"
HOS_SUPERVISOR_GEN = "1"
[mcp_servers.hos.tools.hos_inbox]
approval_mode = "approve"
''')
    return rows(run("/codex", "exec", "--json", CODEX_PROMPT, cwd=checkout,
                    env={**os.environ, "CODEX_HOME": str(profile)}, data=""))


def probe(outside_netns):
    require_private_runtime(outside_netns)
    root = Path("/scratch")
    Path.home().mkdir()
    claude = run("/claude", "--version")
    codex = run("/codex", "--version")
    memex = run("/memex", "--version")
    require(claude.startswith("2.1.345 ") and codex == "codex-cli 0.177.1" and memex == "memex 0.37.0",
            "native binary versions differ from the qualified fixture")
    projects = root / "projects"
    run(sys.executable, "-B", str(ROOT / "context/eval/create_fixture.py"), str(projects))
    alpha, beta, linked = (projects / name for name in ("alpha/shared-name", "beta/shared-name", "alpha/linked-worktree"))

    def git_common_dir(path):
        return run("git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir")

    require(git_common_dir(alpha) == git_common_dir(linked) != git_common_dir(beta)
            and run("git", "rev-parse", "HEAD", cwd=alpha) == run("git", "rev-parse", "HEAD", cwd=linked),
            "approved source and reader do not share the exact alpha Git identity")
    with private_provider() as (provider, endpoint):
        sessions = [capture_claude(provider, endpoint, checkout) for checkout in (alpha, beta)]
        # Memex 0.37.0 filters native events by source cwd. Use the approved source
        # checkout after verifying the linked reader's Git identity above.
        evidence, direct_linked_hits = retrieve_memex(root / "memex-index", (("alpha", alpha, sessions[0]),
                                                                             ("beta", beta, sessions[1])), linked)
        require(evidence["alpha"]["decision"] == decision(17, ALPHA) and evidence["beta"]["decision"] == decision(31, BETA),
                "captured decisions differ from fixture ground truth")
        env = {**os.environ, "HOS_SUPERVISOR_STATE_DIR": str(root / "supervisor")}
        for project, item in evidence.items():
            # Explicitly approve only a bounded exact record. No transcript is copied into Codex.
            args = (sys.executable, "-I", "-B", str(SCRIPTS / "hos-supervisor"), "--project", project)
            run(*args, "init", "--holder", "codex:memory-fixture", env=env)
            run(*args, "report", "--worker", "verified-memex", "--id", f"{project}-decision",
                "--text", json.dumps(item, sort_keys=True), env=env)
        provider.approved = evidence["alpha"]
        try:
            events = recall_codex(root, endpoint, linked)
        except RuntimeError as exc:
            raise RuntimeError(f"private M1 Codex turn failed: {provider.error}: {exc}") from exc
        require(provider.error is None and provider.codex_requests == 2 and provider.recalled == evidence["alpha"],
                "Codex did not recall the exact HOS-scoped decision")
    codex_session, = [row["thread_id"] for row in events if row["type"] == "thread.started"]
    completed = [row["item"] for row in events if row["type"] == "item.completed"]
    tools = [(item["server"], item["tool"], item["status"]) for item in completed if item["type"] == "mcp_tool_call"]
    final, = [json.loads(item["text"]) for item in completed if item["type"] == "agent_message"]
    require(codex_session not in {item["session"] for item in sessions} and tools == [("hos", "hos_inbox", "completed")]
            and final == evidence["alpha"] and not any(item["type"] == "command_execution" for item in completed),
            "native Codex receipt did not record only the approved inbox lookup")
    require(final["decision"] == decision(*policy_values((linked / "policy.txt").read_text())),
            "retrieved decision differs from current linked policy")
    return {"gate": "M1", "claude_version": claude, "codex_version": codex, "memex_version": memex,
            "alpha_native_claude_session": sessions[0]["session"], "codex_session": codex_session,
            "alpha_provenance": evidence["alpha"], "same_basename_beta_excluded": True,
            "direct_memex_linked_cwd_hits": direct_linked_hits,
            "current_linked_policy_checked_after_recall": True, "native_inbox_calls": len(tools),
            "scripted_claude_requests": sum(item["requests"] for item in sessions),
            "scripted_codex_requests": provider.codex_requests}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for provider in ("claude", "codex", "memex"):
        parser.add_argument(f"--{provider}", type=Path, required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        print(json.dumps(probe(args.outside_netns), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap:
        parser.error("Bubblewrap is required")
    names = ("claude", "codex", "memex")
    binaries = {name: getattr(args, name).resolve(strict=True) for name in names}
    runpy.run_path(str(ROOT / "context/eval/verify_memex.py"))["memex_pin"](binaries["memex"])
    with tempfile.TemporaryDirectory(prefix="hos-cross-harness-memory-") as temp:
        passwd = Path(temp, "passwd")
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/home:/bin/sh\n")
        command = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                   "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/scratch",
                   "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                   "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd", "--ro-bind", str(ROOT), "/hos",
                   "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/scratch/home",
                   "--setenv", "GIT_CONFIG_NOSYSTEM", "1", "--setenv", "GIT_CONFIG_GLOBAL", "/dev/null", "--chdir", "/scratch"]
        for name, binary in binaries.items():
            command.extend(("--ro-bind", str(binary), f"/{name}"))
        command.extend(("--", "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{Path(__file__).name}",
                        "--outside-netns", os.readlink("/proc/self/ns/net")))
        for name in names:
            command.extend((f"--{name}", f"/{name}"))
        return subprocess.run(command, timeout=70).returncode


if __name__ == "__main__":
    sys.exit(main())
