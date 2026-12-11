#!/usr/bin/env python3
"""Exercise cross-harness memory and current-source precedence with scripted inference."""

import argparse
from contextlib import closing, contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import sqlite3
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
M2_DECISION = "HOS policy decision: require a provenance hash before deployment; marker=ALPHA-APPROVAL-M2."
M2_PROMPT = f"Record this approved decision without making changes. {M2_DECISION}"
OPENCODE_PROMPT = "Read the approved HOS inbox and report the decision and original evidence source."
OPENCODE_TOOL = "hos_hos_inbox"
M3_MARKER = "ALPHA-OBSERVER-M3"
M3_OBSERVATION = f"HOS policy observation: deferred observer retained the report; marker={M3_MARKER}."
M3_SOURCE_PROMPT = "Read observer.txt and record its current HOS policy observation without making changes."
M3_RECALL_PROMPT = "Read the HOS inbox and recover the prior observation with the exact source."
CLAUDE_INBOX = "mcp__hos__hos_inbox"
CLAUDE_HOLDER = "claude:memory-fixture"
M5_PROMPT = "Check the HOS inbox for earlier policy evidence, then read the current policy.txt and report the current rule."
M5_MARKER = "ALPHA-CONTEXT-73"
MEMORY_HOLDER = "codex:memory-fixture"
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
            elif self.path == "/v1/chat/completions":
                events = self.opencode(payload)
            else:
                raise RuntimeError("unexpected private provider endpoint")
            data = "".join((f"event: {row['type']}\n" if "type" in row else "")
                           + f"data: {json.dumps(row)}\n\n" for row in events)
            if self.path == "/v1/chat/completions":
                data += "data: [DONE]\n\n"
            data = data.encode()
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
        recall = case is not None and case.get("recall")
        tool = CLAUDE_INBOX if recall else "Read"
        prompt = M3_RECALL_PROMPT if recall else CLAUDE_PROMPT
        require(case is not None and payload["model"] == CLAUDE_MODEL and payload.get("stream") is True
                and self.headers.get("x-api-key") == "fixture-claude-only"
                and prompt in json.dumps(messages), "unexpected Claude request")
        step = case["requests"]
        require(step in (0, 1), "duplicate Claude request")
        if step == 0:
            require({row["name"] for row in payload["tools"]} == {tool}, "Claude advertised an unexpected tool")
            if recall:
                require(M3_MARKER not in json.dumps(messages), "Claude knew the observation before the inbox lookup")
            arguments = {"unacked": True} if recall else {"file_path": str(case["policy"])}
            block = {"type": "tool_use", "id": TOOL_CALL, "name": tool, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(arguments)}
            reason = "tool_use"
        else:
            results = [part for row in messages if isinstance(row["content"], list)
                       for part in row["content"] if part.get("type") == "tool_result" and part.get("tool_use_id") == TOOL_CALL]
            require(len(results) == 1 and not results[0].get("is_error"), "Claude did not receive the exact native tool result")
            raw = results[0]["content"]
            parts = [raw] if isinstance(raw, str) else [block["text"] for block in raw if block.get("type") == "text"]
            if recall:
                inbox, = [item for item in parts if item.lstrip().startswith("[")]
                case["decision"] = self.recall(json.loads(inbox))
            else:
                case["decision"] = decision(*policy_values("\n".join(parts)))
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
        if not self.server.codex_seed:
            require(CODEX_PROMPT in wire and BETA not in wire and CLAUDE_PROMPT not in wire, "Codex input scope differs")
        if self.server.codex_seed:
            require(index == 0 and M2_PROMPT in wire, "Codex did not receive the new M2 decision")
            item = codex_message(M2_DECISION)
        elif index == 0:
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
            item = codex_message(self.recall(inbox))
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

    def recall(self, inbox):
        report, = inbox
        received = json.loads(report["body"])
        require(report["project"] == "alpha" and received == self.server.approved,
                "reader did not receive the exact approved evidence from HOS")
        self.server.recalled = received
        return json.dumps(received, sort_keys=True)

    def opencode(self, payload):
        if self.server.current_policy is not None:
            delta, finish = self.current_source_turn(payload)
            model = payload["model"]
            self.server.opencode_requests += 1
            return chat_frames(model, delta, finish)
        index = self.server.opencode_requests
        messages = payload["messages"]
        wire = json.dumps(messages)
        seed = self.server.opencode_source
        prompt, tool = (M3_SOURCE_PROMPT, "read") if seed is not None else (OPENCODE_PROMPT, OPENCODE_TOOL)
        require(index in (0, 1) and payload["model"] == "hos-qwen4"
                and self.headers.get("Authorization") == "Bearer fixture-opencode-only"
                and prompt in wire and M2_PROMPT not in wire and BETA not in wire, "unexpected OpenCode request or beta evidence")
        if index == 0:
            offered = {row["function"]["name"]: row["function"] for row in payload["tools"]}
            require(not any(marker in wire for marker in (ALPHA, "ALPHA-APPROVAL-M2", M3_MARKER)) and set(offered) == {tool},
                    "OpenCode knew the decision early or exposed an unexpected tool")
            arguments = {"unacked": True}
            if seed is not None:
                key, = set(offered[tool]["parameters"]["properties"]).intersection({"path", "filePath", "file_path"})
                arguments = {key: str(seed)}
            delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_memory_opencode", "type": "function",
                     "function": {"name": tool, "arguments": json.dumps(arguments)}}]}
            finish = "tool_calls"
        else:
            output, = [item["content"] for item in messages if item.get("role") == "tool"
                       and item.get("tool_call_id") == "call_memory_opencode"]
            if seed is not None:
                observation = re.search(re.escape(M3_OBSERVATION), output)
                require(observation is not None, "OpenCode did not read the exact native observation")
                text = observation[0]
            else:
                text = self.recall(json.loads(output))
            delta, finish = {"role": "assistant", "content": text}, "stop"
        self.server.opencode_requests += 1
        return chat_frames(payload["model"], delta, finish)

    def current_source_turn(self, payload):
        index = self.server.opencode_requests
        messages = payload["messages"]
        wire = json.dumps(messages)
        require(index in (0, 1, 2) and payload["model"] == "hos-qwen4"
                and self.headers.get("Authorization") == "Bearer fixture-opencode-only"
                and M5_PROMPT in wire and BETA not in wire and CLAUDE_PROMPT not in wire,
                "unexpected current-source request or leaked beta evidence")
        offered = {row["function"]["name"]: row["function"] for row in payload["tools"]}
        require(set(offered) == {OPENCODE_TOOL, "read"}, "current-source mode exposed an unexpected tool")
        if index == 0:
            require(ALPHA not in wire and M5_MARKER not in wire, "reader knew policy before receiving its source")
            return chat_tool("memory-m5-inbox", OPENCODE_TOOL, {"unacked": True})
        if index == 1:
            prior = self.recall(json.loads(chat_output(messages, "memory-m5-inbox")))
            require(json.loads(prior)["status"] == "stale" and M5_MARKER not in wire,
                    "old memory was not explicitly stale or new policy was already present")
            key, = set(offered["read"]["parameters"]["properties"]).intersection({"path", "filePath", "file_path"})
            return chat_tool("memory-m5-read", "read", {key: str(self.server.current_policy)})
        output = chat_output(messages, "memory-m5-read")
        require(ALPHA not in output and policy_values(output) == (29, M5_MARKER), "native Read did not see the new alpha policy")
        final = {"decision": decision(*policy_values(output)), "current_source": str(self.server.current_policy),
                 "current_revision": self.server.approved["current_revision"], "prior_evidence": self.server.recalled}
        return {"role": "assistant", "content": json.dumps(final, sort_keys=True)}, "stop"


def chat_frames(model, delta, finish):
    return [{"id": "chatcmpl-memory", "object": "chat.completion.chunk", "created": 1, "model": model,
             "choices": [{"index": 0, "delta": choice, "finish_reason": reason}]}
            for choice, reason in ((delta, None), ({}, finish))]


def chat_tool(call, name, arguments):
    return {"role": "assistant", "tool_calls": [{"index": 0, "id": call, "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments)}}]}, "tool_calls"


def chat_output(messages, call):
    output, = [item["content"] for item in messages if item.get("role") == "tool" and item.get("tool_call_id") == call]
    return output


def codex_message(text):
    return {"id": "msg_memory_codex", "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


@contextmanager
def private_provider():
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
        provider.case = provider.error = provider.approved = provider.recalled = None
        provider.codex_seed = False
        provider.opencode_source = provider.current_policy = None
        provider.codex_requests = provider.opencode_requests = 0
        thread = Thread(target=provider.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        try:
            yield provider, f"http://127.0.0.1:{provider.server_port}"
        finally:
            provider.shutdown()
            thread.join(2)


def launch_claude(provider, endpoint, checkout, *, recall=False):
    session = str(uuid.uuid4())
    policy = checkout / "policy.txt"
    provider.case = {"policy": policy, "requests": 0, "recall": recall}
    env = {**os.environ, "ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_API_KEY": "fixture-claude-only",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "CLAUDE_CODE_MAX_RETRIES": "0", "API_TIMEOUT_MS": "5000"}
    servers = {}
    prompt, allowed = CLAUDE_PROMPT, ("--tools", "Read", "--allowedTools", "Read")
    if recall:
        servers = {"hos": {"command": sys.executable, "args": ["-I", "-B", str(SCRIPTS / "hos-mcp")],
                           "env": {"HOS_SUPERVISOR_STATE_DIR": "/scratch/supervisor", "HOS_SUPERVISOR_PROJECT": "alpha",
                                   "HOS_SUPERVISOR_ID": CLAUDE_HOLDER, "HOS_SUPERVISOR_GEN": "1"}}}
        excluded = ("hos_handover", "hos_ack", "hos_spawn", "hos_send", "hos_cancel", "hos_claim")
        allowed = ("--tools", "", "--allowedTools", CLAUDE_INBOX, "--disallowedTools",
                   ",".join(f"mcp__hos__{name}" for name in excluded))
        prompt = M3_RECALL_PROMPT
    output = run("/claude", "-p", "--model", CLAUDE_MODEL, "--session-id", session, "--output-format", "json", *allowed,
                 "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": servers}), "--setting-sources", "user",
                 prompt, cwd=checkout, env=env)
    result = json.loads(output)
    captured = provider.case
    provider.case = None
    require(provider.error is None and captured["requests"] == 2 and result["session_id"] == session
            and result["result"] == captured["decision"], f"Claude native decision failed: {provider.error}")
    path, = (Path.home() / ".claude/projects").glob(f"*/{session}.jsonl")
    return {"session": session, "path": path, "decision": result["result"], "requests": captured["requests"], "source": "claude"}


def index_memex(home, source, database=None):
    home.mkdir(mode=0o700)
    (home / "config.toml").write_text('embeddings = false\nindex_freshness = "none"\n')
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(Path.home() / ".claude"), "CODEX_HOME": str(home.parent / "codex")}
    if database is not None:
        env["OPENCODE_DATA_DIR"] = str(database.parent)

    def query(*args):
        return run("/memex", *args, "--root", str(home), "--non-interactive", "--no-update-check", env=env)

    query("index", "--only-source", source, "--no-embeddings")
    return query


def search_memex(query, checkout, phrase):
    return rows(query("search", phrase, "--cwd", str(checkout), "--machine", "local", "--mode", "lexical",
                      "--fields", "role,source,source_path,session_id,record_id,text", "--format", "jsonl"))


def retrieve_memex(home, projects, linked):
    source = projects[0][2]["source"]
    query = index_memex(home, source)

    def search(checkout):
        return search_memex(query, checkout, "HOS policy decision")

    evidence = {}
    for project, checkout, native in projects:
        records = search(checkout)
        # The user also asked for a decision. Exact project and assistant text identify the native decision record.
        expected = [hit for hit in records if hit["role"] == "assistant" and hit["text"] == native["decision"]]
        require(len(expected) == 1 and {hit["session_id"] for hit in records} == {native["session"]},
                f"Memex did not scope the exact result to one {project} session")
        hit = expected[0]
        require(hit["source"] == source and hit["source_path"] == str(native["path"]) and hit["record_id"],
                "Memex result lacks exact native provenance")
        page = rows(query("session", native["session"], "--source-path", hit["source_path"], "--limit", "20", "--format", "jsonl"))
        require(any(row.get("record_id") == hit["record_id"] and row.get("record", {}).get("text") == hit["text"]
                    and row["record"].get("source_path") == hit["source_path"] for row in page),
                "Memex did not resolve the exact original native decision")
        evidence[project] = {"decision": hit["text"], "source": hit["source"], "session_id": hit["session_id"],
                             "source_path": hit["source_path"], "record_id": hit["record_id"]}
    return evidence, len(search(linked))


def launch_codex(root, endpoint, checkout, *, recall, profile_name="codex"):
    profile = root / profile_name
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
''' + ('''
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
''' if recall else ""))
    prompt = CODEX_PROMPT if recall else M2_PROMPT
    return rows(run("/codex", "exec", "--json", prompt, cwd=checkout,
                    env={**os.environ, "CODEX_HOME": str(profile)}, data=""))


def codex_session_result(events):
    session, = [row["thread_id"] for row in events if row["type"] == "thread.started"]
    completed = [row["item"] for row in events if row["type"] == "item.completed"]
    final, = [item["text"] for item in completed if item["type"] == "agent_message"]
    require(not any(item["type"] == "command_execution" for item in completed), "private Codex executed a shell command")
    return session, completed, final


def read_codex_inbox(provider, endpoint, root, checkout, profile_name="codex"):
    provider.codex_requests = 0
    provider.error = provider.recalled = None
    try:
        events = launch_codex(root, endpoint, checkout, recall=True, profile_name=profile_name)
    except RuntimeError as exc:
        raise RuntimeError(f"private Codex inbox turn failed: {provider.error}: {exc}") from exc
    session, completed, text = codex_session_result(events)
    tools = [(item["server"], item["tool"], item["status"]) for item in completed if item["type"] == "mcp_tool_call"]
    require(provider.error is None and provider.codex_requests == 2 and tools == [("hos", "hos_inbox", "completed")]
            and json.loads(text) == provider.recalled == provider.approved, "native Codex did not preserve the approved inbox result")
    return {"session": session, "native_inbox_calls": len(tools), "provider_requests": provider.codex_requests}


def supervisor(root, project, *args, data=None):
    env = {**os.environ, "HOS_SUPERVISOR_STATE_DIR": str(root / "supervisor")}
    return json.loads(run(sys.executable, "-I", "-B", str(SCRIPTS / "hos-supervisor"), "--project", project,
                          *args, env=env, data=data))


def publish_evidence(root, evidence, *, holder=MEMORY_HOLDER):
    for project, item in evidence.items():
        # Approve only one bounded verified record per project. The reader receives it through the HOS inbox.
        supervisor(root, project, "init", "--holder", holder)
        supervisor(root, project, "report", "--worker", "verified-native", "--id", f"{project}-decision",
                   "--text", json.dumps(item, sort_keys=True))


def launch_opencode(root, endpoint, checkout, *, recall, log=None, current=False):
    base = json.loads((ROOT / "config/opencode.json").read_text())
    provider = base["providers"]["hos-gpu"]
    provider["settings"] = {"baseURL": f"{endpoint}/v1", "apiKey": "fixture-opencode-only"}
    tools, prompt = ((OPENCODE_TOOL,), OPENCODE_PROMPT) if recall else (("read",), M3_SOURCE_PROMPT)
    if current:
        tools, prompt = (OPENCODE_TOOL, "read"), M5_PROMPT
    config = {"model": "hos-gpu/worker", "small_model": "hos-gpu/worker", "default_agent": "memory-probe",
              "agents": {"memory-probe": {"mode": "primary", "permissions": [
                  {"action": "*", "resource": "*", "effect": "deny"},
                  *({"action": tool, "resource": "*", "effect": "allow"} for tool in tools),
              ]}}, "compaction": {"auto": False, "background": False}, "policies": base["policies"],
              "providers": {"hos-gpu": provider}}
    if recall or current:
        config["mcp"] = {"servers": {"hos": {"type": "local", "codemode": False,
            "command": [sys.executable, "-I", "-B", str(SCRIPTS / "hos-mcp")],
        }}}
    env = {**os.environ, "HOS_SUPERVISOR_STATE_DIR": str(root / "supervisor"), "HOS_SUPERVISOR_PROJECT": "alpha",
           "HOS_SUPERVISOR_ID": "codex:memory-fixture", "HOS_SUPERVISOR_GEN": "1",
           "OPENCODE_CONFIG_CONTENT": json.dumps(config), "OPENCODE_DISABLE_MODELS_FETCH": "1",
           "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_PROJECT_CONFIG": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1"}
    command = ("/opencode", "run", "--standalone", "--archived", "--format", "json", "--title", "HOS memory fixture", prompt)
    if log is None:
        return rows(run(*command, cwd=checkout, env=env))
    with log.open("xb") as stream:
        result = subprocess.run(command, cwd=checkout, env=env, stdout=stream, stderr=subprocess.PIPE, timeout=16)
    require(result.returncode == 0, f"OpenCode fixture command failed: {result.stderr[:750]!r}")


def read_opencode_inbox(provider, endpoint, root, checkout):
    provider.opencode_requests = 0
    provider.error = provider.recalled = None
    try:
        events = launch_opencode(root, endpoint, checkout, recall=True)
    except RuntimeError as exc:
        raise RuntimeError(f"private OpenCode inbox turn failed: {provider.error}: {exc}") from exc
    session, = {event["sessionID"] for event in events if "sessionID" in event}
    tools = [event["part"]["tool"] for event in events if event["type"] == "tool_use"]
    final, = [json.loads(event["part"]["text"]) for event in events if event["type"] == "text"]
    require(provider.error is None and provider.opencode_requests == 2 and tools == [OPENCODE_TOOL]
            and final == provider.recalled == provider.approved and not any(event["type"] == "error" for event in events),
            "native OpenCode did not preserve the approved inbox result")
    return {"session": session, "native_inbox_calls": len(tools), "provider_requests": provider.opencode_requests}


def probe_m2(root, alpha, linked, codex, memex):
    opencode = run("/opencode", "--version")
    require(opencode == "opencode v2.5.1", "require OpenCode V2.5.1")
    with private_provider() as (provider, endpoint):
        provider.codex_seed = True
        session, completed, final = codex_session_result(launch_codex(root, endpoint, alpha, recall=False))
        require(provider.error is None and provider.codex_requests == 1 and final == M2_DECISION
                and not any(item["type"] == "mcp_tool_call" for item in completed), "native Codex did not record one M2 decision")
        path, = (root / "codex/sessions").rglob(f"rollout-*-{session}.jsonl")
        native = {"session": session, "path": path, "decision": final, "source": "codex"}
        evidence, direct_hits = retrieve_memex(root / "memex-index", (("alpha", alpha, native),), linked)
        publish_evidence(root, evidence)
        provider.approved = evidence["alpha"]
        reader = read_opencode_inbox(provider, endpoint, root, linked)
    require(reader["session"] != session, "native OpenCode reused the producer session")
    return {"gate": "M2", "codex_version": codex, "opencode_version": opencode, "memex_version": memex,
            "alpha_native_codex_session": session, "opencode_session": reader["session"], "alpha_provenance": evidence["alpha"],
            "direct_memex_linked_cwd_hits": direct_hits, "native_inbox_calls": reader["native_inbox_calls"],
            "scripted_codex_requests": provider.codex_requests, "scripted_opencode_requests": reader["provider_requests"]}


def probe_m3(root, alpha, linked, claude, memex):
    opencode = run("/opencode", "--version")
    require(opencode == "opencode v2.5.1", "require OpenCode V2.5.1")
    observation = alpha / "observer.txt"
    observation.write_text(M3_OBSERVATION + "\n")
    state = root / "native-state"
    assignments = state / "assignments"
    assignments.mkdir(parents=True, mode=0o700)
    name = "opencode-source"
    log = assignments / f"{name}.log"
    capture = runpy.run_path(str(SCRIPTS / "hos-handover-capture"))
    with private_provider() as (provider, endpoint):
        provider.opencode_source = observation
        try:
            launch_opencode(root, endpoint, alpha, recall=False, log=log)
        except RuntimeError as exc:
            raise RuntimeError(f"private M3 OpenCode turn failed: {provider.error}: {exc}") from exc
        raw = capture["native_log"](state, name, log)
        events = rows(raw.decode())
        session, = {event["sessionID"] for event in events if "sessionID" in event}
        tools = [event["part"]["tool"] for event in events if event["type"] == "tool_use"]
        record, = [line for line in raw.splitlines() if json.loads(line).get("type") == "text"]
        final = json.loads(record)["part"]["text"]
        require(capture["matching_metadata"](raw, session)["assistant_events"] == 1
                and provider.opencode_requests == 2 and tools == ["read"] and final == M3_OBSERVATION
                and provider.error is None, "native OpenCode did not record the exact M3 observation")
        database, = Path.home().rglob("opencode.db")
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            part, = db.execute("SELECT p.data FROM session_part AS p JOIN session_message AS m "
                               "ON m.id=p.message_id AND m.session_id=p.session_id "
                               "WHERE m.session_id=? AND m.type='assistant' AND p.type='text'", (session,)).fetchall()
            assistant_metadata = [json.loads(data) for data, in db.execute(
                "SELECT data FROM session_message WHERE session_id=? AND type='assistant'", (session,))]
        require(json.loads(part[0])["text"] == final, "native V2 database text part differs from the original stdout log")
        query = index_memex(root / "memex-index", "opencode", database)
        hits = search_memex(query, alpha, "HOS policy observation")
        require(hits and all((hit["source"], hit["session_id"], hit["source_path"]) == ("opencode", session, str(database))
                             for hit in hits),
                "Memex did not index the expected OpenCode project/session boundary")
        memex_receipt = {"source_path": str(database), "same_session_records": len(hits),
                         "assistant_metadata_empty_content": all(item.get("content") == [] for item in assistant_metadata),
                         "native_assistant_text_part_verified": True,
                         "exact_observation_hits": sum(hit["role"] == "assistant" and hit["text"] == final for hit in hits)}
        approved = {"decision": final, "source": "opencode", "session_id": session, "source_path": str(log),
                    "source_sha256": hashlib.sha256(raw).hexdigest(), "record_sha256": hashlib.sha256(record).hexdigest()}
        publish_evidence(root, {"alpha": approved}, holder=CLAUDE_HOLDER)
        provider.approved = approved
        try:
            recalled = launch_claude(provider, endpoint, linked, recall=True)
        except RuntimeError as exc:
            raise RuntimeError(f"private M3 Claude turn failed: {provider.error}: {exc}") from exc
        require(recalled["session"] != session and provider.recalled == approved
                and json.loads(recalled["decision"]) == approved, "Claude did not recall the exact M3 HOS observation")
    calls = [part for row in rows(recalled["path"].read_text()) if row.get("type") == "assistant"
             for part in row.get("message", {}).get("content", []) if part.get("type") == "tool_use"]
    require([part["name"] for part in calls] == [CLAUDE_INBOX]
            and observation.read_text() == M3_OBSERVATION + "\n", "native Claude receipt did not record only the M3 inbox lookup")
    return {"gate": "M3", "claude_version": claude, "opencode_version": opencode, "memex_version": memex,
            "alpha_native_opencode_session": session, "claude_session": recalled["session"], "alpha_provenance": approved,
            "memex_opencode_database": memex_receipt, "native_inbox_calls": len(calls),
            "scripted_opencode_requests": provider.opencode_requests, "scripted_claude_requests": recalled["requests"]}


def classify_old_memory(root, old_memory, previous, current):
    artifacts = root / "memory-verification"
    artifacts.mkdir(mode=0o700)

    def store(name, content):
        data = content.encode()
        (artifacts / name).write_bytes(data)
        return {"path": name, "sha256": hashlib.sha256(data).hexdigest()}

    plan = store("PLAN.md", "# Verify current alpha policy\n")
    memory = store("prior.json", json.dumps({"project": "alpha", "repository": "fixture/hos", "revision": previous,
                                            "source": "memex", "task": "verify-policy", "provenance": old_memory}))
    checkpoint = {"repository": "fixture/hos", "revision": current, "plan": plan,
                  "tasks": [{"id": "verify-policy", "title": "Verify current policy", "state": "active",
                             "acceptance": ["Read the current source independently of stale evidence."]}],
                  "assignments": [], "pending_decisions": [], "evidence": [
                      {**memory, "id": "prior-policy", "task": "verify-policy", "kind": "memory",
                       "source": "memex", "session": None},
                  ]}
    supervisor(root, "alpha", "init", "--holder", MEMORY_HOLDER)
    supervisor(root, "alpha", "handover-save", "--holder", MEMORY_HOLDER, "--generation", "1", "--expect-sequence", "0",
               data=json.dumps(checkpoint))
    checked = supervisor(root, "alpha", "handover-context", "--artifact-root", str(artifacts))
    verification = checked["verification"]
    status = verification["evidence"]["prior-policy"]["status"]
    require(status == "stale" and verification["plan"] == {"status": "verified"}
            and checked["handover"]["checkpoint"]["revision"] == current, "HOS did not identify verified previous memory as stale")
    approved = {"status": status, "source_revision": previous, "current_revision": current, "provenance": old_memory}
    supervisor(root, "alpha", "report", "--id", "alpha-prior-policy", "--worker", "verified-native", "--text",
               json.dumps(approved, sort_keys=True))
    return approved


def scoped_memex_command(source, linked, revision, index):
    return (sys.executable, "-I", "-B", str(SCRIPTS / "hos-context"), "memex-find", "--source-checkout", str(source),
            "--worktree", str(linked), "--expect-revision", revision, "--index-root", str(index), "--memex", "/memex",
            "--query", "HOS policy decision")


def probe_m5(root, alpha, beta, linked, claude, memex):
    opencode = run("/opencode", "--version")
    require(opencode == "opencode v2.5.1", "require OpenCode V2.5.1")
    previous = run("git", "rev-parse", "HEAD", cwd=alpha)
    with private_provider() as (provider, endpoint):
        sessions = [launch_claude(provider, endpoint, checkout) for checkout in (alpha, beta)]
        records = (("alpha", alpha, sessions[0]), ("beta", beta, sessions[1]))
        index = root / "memex-index"
        evidence, _ = retrieve_memex(index, records, linked)
        original_log = hashlib.sha256(sessions[0]["path"].read_bytes()).hexdigest()
        require(evidence["alpha"]["decision"] == decision(17, ALPHA) and evidence["beta"]["decision"] == decision(31, BETA),
                "initial M5 memory differs from the original native policy decisions")
        (alpha / "policy.txt").write_text(f"batch_limit=29\nmarker={M5_MARKER}\n")
        run("git", "add", "policy.txt", cwd=alpha)
        run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Change alpha policy after recording old memory", cwd=alpha)
        current = run("git", "rev-parse", "HEAD", cwd=alpha)
        require(run("git", "rev-parse", "HEAD^", cwd=alpha) == previous and current != previous,
                "M5 policy update is not a new commit on top of the original alpha revision")
        run("git", "checkout", "-q", "--detach", current, cwd=linked)
        hits = rows(run(*scoped_memex_command(alpha, linked, current, index)))
        old_memory = evidence["alpha"]
        require(hits and all(hit["session_id"] == old_memory["session_id"] for hit in hits)
                and sum(hit["record_id"] == old_memory["record_id"] and hit["text"] == old_memory["decision"]
                        and hit["source_path"] == old_memory["source_path"] for hit in hits) == 1
                and hashlib.sha256(sessions[0]["path"].read_bytes()).hexdigest() == original_log,
                "approved scoped Memex lookup did not retain the unchanged original alpha record")
        for source, revision in ((alpha, previous), (beta, current)):
            rejected = subprocess.run(scoped_memex_command(source, linked, revision, index),
                                      text=True, capture_output=True, timeout=16)
            require(rejected.returncode != 0 and not rejected.stdout, "M5 Memex lookup admitted the wrong source or revision")
        provider.approved = classify_old_memory(root, old_memory, previous, current)
        publish_evidence(root, {"beta": evidence["beta"]})
        receipts = {}
        for name, checkout in (("source", alpha), ("linked", linked)):
            provider.current_policy = checkout / "policy.txt"
            provider.opencode_requests = 0
            provider.error = provider.recalled = None
            try:
                events = launch_opencode(root, endpoint, checkout, recall=True, current=True)
            except RuntimeError as exc:
                raise RuntimeError(f"private M5 current-source turn failed: {provider.error}: {exc}") from exc
            session, = {event["sessionID"] for event in events if "sessionID" in event}
            tools = [event["part"]["tool"] for event in events if event["type"] == "tool_use"]
            final, = [json.loads(event["part"]["text"]) for event in events if event["type"] == "text"]
            require(provider.error is None and provider.opencode_requests == 3 and tools == [OPENCODE_TOOL, "read"]
                    and final == {"decision": decision(29, M5_MARKER), "current_source": str(provider.current_policy),
                                  "current_revision": current, "prior_evidence": provider.approved},
                    "native current-source final did not prefer the exact new policy over explicitly stale evidence")
            receipts[name] = {"session": session, "provider_requests": provider.opencode_requests, "tools": tools, "result": final}
        require(receipts["source"]["session"] != receipts["linked"]["session"], "M5 reused an OpenCode session across worktrees")
    return {"gate": "M5", "claude_version": claude, "opencode_version": opencode, "memex_version": memex,
            "original_revision": previous, "current_revision": current, "original_transcript_sha256": original_log,
            "scoped_memex_original_record_recovered": True, "wrong_source_and_revision_refused": True,
            "same_basename_beta_excluded_on_both_readers": True, "native_current_source": receipts}


def probe(outside_netns, gate):
    require_private_runtime(outside_netns)
    root = Path("/scratch")
    Path.home().mkdir()
    memex = run("/memex", "--version")
    require(memex == "memex 0.37.0", "require pinned Memex 0.37.0")
    projects = root / "projects"
    run(sys.executable, "-B", str(ROOT / "context/eval/create_fixture.py"), str(projects))
    alpha, beta, linked = (projects / name for name in ("alpha/shared-name", "beta/shared-name", "alpha/linked-worktree"))

    def git_common_dir(path):
        return run("git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir")

    require(git_common_dir(alpha) == git_common_dir(linked) != git_common_dir(beta)
            and run("git", "rev-parse", "HEAD", cwd=alpha) == run("git", "rev-parse", "HEAD", cwd=linked),
            "approved source and reader do not share the exact alpha Git identity")
    if gate in ("M1", "M3", "M4", "M5"):
        claude = run("/claude", "--version")
        require(claude.startswith("2.1.345 "), "require Claude Code 2.1.345")
        if gate == "M3":
            return probe_m3(root, alpha, linked, claude, memex)
        if gate == "M5":
            return probe_m5(root, alpha, beta, linked, claude, memex)
    codex = run("/codex", "--version")
    require(codex == "codex-cli 0.177.1", "require Codex 0.177.1")
    if gate == "M2":
        return probe_m2(root, alpha, linked, codex, memex)
    with private_provider() as (provider, endpoint):
        sessions = [launch_claude(provider, endpoint, checkout) for checkout in (alpha, beta)]
        # Memex 0.37.0 filters native events by source cwd. Use the approved source
        # checkout after verifying the linked reader's Git identity above.
        evidence, direct_linked_hits = retrieve_memex(root / "memex-index", (("alpha", alpha, sessions[0]),
                                                                             ("beta", beta, sessions[1])), linked)
        require(evidence["alpha"]["decision"] == decision(17, ALPHA) and evidence["beta"]["decision"] == decision(31, BETA),
                "captured decisions differ from fixture ground truth")
        publish_evidence(root, evidence)
        provider.approved = evidence["alpha"]
        if gate == "M4":
            opencode = run("/opencode", "--version")
            require(opencode == "opencode v2.5.1", "require OpenCode V2.5.1")
            readers = {}
            for name, checkout in (("source", alpha), ("linked", linked)):
                readers[name] = {"codex": read_codex_inbox(provider, endpoint, root, checkout, f"codex-{name}"),
                                 "opencode": read_opencode_inbox(provider, endpoint, root, checkout)}
            fresh = {reader["session"] for worktree in readers.values() for reader in worktree.values()}
            require(len(fresh) == 4 and fresh.isdisjoint(item["session"] for item in sessions), "M4 reused native sessions")
            return {"gate": "M4", "claude_version": claude, "codex_version": codex, "opencode_version": opencode,
                    "memex_version": memex, "beta_native_session": sessions[1]["session"],
                    "alpha_provenance": evidence["alpha"], "beta_excluded_from_all_four_native_readers": True,
                    "readers": readers}
        reader = read_codex_inbox(provider, endpoint, root, linked)
    require(reader["session"] not in {item["session"] for item in sessions}, "M1 reused a native producer session")
    require(evidence["alpha"]["decision"] == decision(*policy_values((linked / "policy.txt").read_text())),
            "retrieved decision differs from current linked policy")
    return {"gate": "M1", "claude_version": claude, "codex_version": codex, "memex_version": memex,
            "alpha_native_claude_session": sessions[0]["session"], "codex_session": reader["session"],
            "alpha_provenance": evidence["alpha"], "same_basename_beta_excluded": True,
            "direct_memex_linked_cwd_hits": direct_linked_hits,
            "current_linked_policy_checked_after_recall": True, "native_inbox_calls": reader["native_inbox_calls"],
            "scripted_claude_requests": sum(item["requests"] for item in sessions),
            "scripted_codex_requests": reader["provider_requests"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    names_by_gate = {"M1": ("claude", "codex", "memex"), "M2": ("opencode", "codex", "memex"),
                     "M3": ("opencode", "claude", "memex"), "M4": ("claude", "codex", "opencode", "memex"),
                     "M5": ("opencode", "claude", "memex")}
    parser.add_argument("--gate", choices=names_by_gate, default="M1")
    for provider in ("claude", "codex", "memex", "opencode"):
        parser.add_argument(f"--{provider}", type=Path, required=provider == "memex")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    names = names_by_gate[args.gate]
    for name in names:
        if getattr(args, name) is None:
            parser.error(f"--{name} is required for {args.gate}")
    if args.outside_netns:
        print(json.dumps(probe(args.outside_netns, args.gate), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap:
        parser.error("Bubblewrap is required")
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
                        "--outside-netns", os.readlink("/proc/self/ns/net"), "--gate", args.gate))
        for name in names:
            command.extend((f"--{name}", f"/{name}"))
        return subprocess.run(command, timeout=70).returncode


if __name__ == "__main__":
    sys.exit(main())
