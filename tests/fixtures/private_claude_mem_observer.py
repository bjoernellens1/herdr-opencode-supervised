#!/usr/bin/env python3
"""Verify a pinned native Claude-Mem observer through a private HOS gateway."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from threading import Thread
from types import SimpleNamespace
import time
from urllib.request import build_opener, ProxyHandler


ROOT = Path("/scratch")
SCRIPTS = Path("/hos/scripts")
WORKER = ["/runtime/bun", "--no-install", "/bundle/scripts/worker-service.cjs"]
WORKER_PORT, GATEWAY_PORT = 38273, 38274
MODEL = "minicpm5:15b-a2.5b"
LLM_TIMEOUT_MS = "4000"
RECOVERY_GAP_SECONDS = 300  # v17.3.5 treats newer, uncommitted tool uses as pending.
MARKER = "ERROR fixture: router boundary regression; run_id=FIXTURE-R42"
TITLE = "Router boundary regression"
BUILD_LOG = ROOT / "alpha" / "project" / "build.log"
BETA_MARKER = "BETA-PRIVATE-FIXTURE-76"
BETA_TITLE = "Independent beta fixture"
BETA_LOG = ROOT / "beta" / "project" / "build.log"
OPENCODE_PROMPT = "Read build.log and report the synthetic regression."
OPENCODE_MODEL = "fixture-opencode"
OPENCODE_READ = "fixture-opencode-read"
OPENCODE_SUMMARY = "Completed the native OpenCode fixture read."
OPENCODE_PLUGIN_SHA = "e112a6aaba9b7ee3bf47d6b3fbef4ec48f129f24e358a035188e41ee1d8ec526"
MODIFIED_OPENCODE_PLUGIN_SHA = "2ab966fe8cdee01b0defe9bb69b3760ff2135a65b1e08687ac895190c04e9e4e"
OPENCODE_BINDING_TASK = "native-read"



def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait_for(check, message, seconds=8):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(.1)
    raise RuntimeError(message)


def invoke(argv, *, cwd=ROOT, env=None, data=None):
    cmd = subprocess.run(argv, cwd=cwd, env=env, input=data, text=True, capture_output=True, timeout=5)
    require(cmd.returncode == 0, f"{Path(argv[0]).name} fixture command failed ({cmd.returncode}): {cmd.stderr[:300]}")
    return cmd.stdout


@contextmanager
def serve(handler, port=0):
    with ThreadingHTTPServer(("127.0.0.1", port), handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(2)


class ScriptedProvider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != "/v1/chat/completions" or not 1 <= size <= 512 * 1024:
            return self.send_error(400)
        payload = self.rfile.read(size)
        body = json.loads(payload)
        title, marker, path = ((BETA_TITLE, BETA_MARKER, BETA_LOG) if BETA_MARKER.encode() in payload
                               else (TITLE, MARKER, BUILD_LOG))
        self.server.requests.append((body.get("model"), marker.encode() in payload, "Authorization" in self.headers))
        summary_text = getattr(self.server, "summary_text", None)
        summary = summary_text is not None and b"ONLY accepted root tag is <summary>" in payload
        if summary_text is not None:
            self.server.request_kinds.append("summary" if summary else "observation")
        if summary:
            text = f"<summary><completed>{summary_text}</completed></summary>"
        else:
            text = (f"<observation><type>discovery</type><title>{title}</title>"
                    f"<subtitle>Exact evidence from build.log</subtitle><facts><fact>{marker}</fact></facts>"
                    f"<narrative>The synthetic build log records {marker}.</narrative>"
                    f"<concepts><concept>problem-solution</concept></concepts>"
                    f"<files_read><file>{path}</file></files_read><files_modified></files_modified></observation>")
        if body.get("stream") is True:
            parts = [{"id": "fixture", "object": "chat.completion.chunk", "created": 0, "model": MODEL,
                      "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                     for delta, finish in (({"role": "assistant", "content": text}, None), ({}, "stop"))]
            output = ("".join("data: " + json.dumps(part) + "\n\n" for part in parts) + "data: [DONE]\n\n").encode()
            content_type = "text/event-stream"
        else:
            output = json.dumps({"id": "fixture", "object": "chat.completion", "created": 0, "model": MODEL,
                                 "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                                              "finish_reason": "stop"}],
                                 "usage": {"prompt_tokens": 12, "completion_tokens": 12, "total_tokens": 24}}).encode()
            content_type = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(output)))
        self.end_headers()
        self.wfile.write(output)


class ScriptedOpenCode(BaseHTTPRequestHandler):
    log_message = ScriptedProvider.log_message

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != "/v1/chat/completions" or not 1 <= size <= 512 * 1024:
            return self.send_error(400)
        body = json.loads(self.rfile.read(size))
        messages = body["messages"]
        wire = json.dumps(messages)
        index = len(self.server.requests)
        self.server.requests.append(index)
        try:
            require(index in (0, 1) and body["model"] == OPENCODE_MODEL and body["stream"] is True
                    and self.headers.get("Authorization") == "Bearer fixture-opencode-only"
                    and OPENCODE_PROMPT in wire, "unexpected OpenCode fixture request")
            if index == 0:
                tools = {item["function"]["name"]: item["function"] for item in body["tools"]}
                require(MARKER not in wire and set(tools) == {"read"}, "unexpected tool or pre-existing evidence")
                key, = set(tools["read"]["parameters"]["properties"]).intersection({"path", "filePath", "file_path"})
                delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": OPENCODE_READ, "type": "function",
                         "function": {"name": "read", "arguments": json.dumps({key: str(BUILD_LOG)})}}]}
                finish = "tool_calls"
            else:
                result, = [item["content"] for item in messages
                           if item.get("role") == "tool" and item.get("tool_call_id") == OPENCODE_READ]
                require(MARKER in result, "native OpenCode did not read the fixture evidence")
                delta, finish = {"role": "assistant", "content": "The fixture read completed."}, "stop"
        except (RuntimeError, ValueError, KeyError) as error:
            self.server.error = str(error)
            return self.send_error(400)
        frames = [{"id": "fixture-opencode", "object": "chat.completion.chunk", "created": 1,
                   "model": OPENCODE_MODEL, "choices": [{"index": 0, "delta": part, "finish_reason": reason}]}
                  for part, reason in ((delta, None), ({}, finish))]
        output = ("".join("data: " + json.dumps(frame) + "\n\n" for frame in frames) + "data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(output)))
        self.end_headers()
        self.wfile.write(output)


def fixture_gateway(provider_port, *, warm_events=None):
    gateway = runpy.run_path(str(SCRIPTS / "hos-gateway"))
    hos = gateway["load_hos"]()
    hos.PORTS = {"npu": provider_port, "gpu": 1}
    hos.STATE = ROOT / "hos-state"

    def forbid_service(*args, **kwargs):
        raise AssertionError("a private observer must not invoke a host service")

    hos.ctl = forbid_service
    lane = gateway["Lane"](hos, "npu")
    lane.observer_profile = "balanced"
    admitted = []

    def proxy_scripted(model):
        require(model == MODEL, "gateway tried to admit a different model")
        admitted.append(model)
        return False

    if warm_events is None:
        lane.begin = proxy_scripted
        lane.end = lambda _: None
    else:
        def scripted_start(profile):
            require(profile == lane.observer_profile, "observer tried to load an unexpected profile")
            warm_events.append(("start", "npu"))
            proxy_scripted(hos.NPU_PROFILES[profile])

        lane._start_model = scripted_start
        hos.stop = lambda backend: warm_events.append(("stop", backend))
        hos.host_env = lambda: {"HOS_EXPERIMENT_DRAIN_SECS": "3"}
    handler = type("FixtureObserverGateway", (gateway["Handler"],),
                   {"lane": lane, "log_message": lambda *_: None})
    return hos, admitted, serve(handler, GATEWAY_PORT)


def worker_json(path, port=WORKER_PORT):
    opener = build_opener(ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}" + path, timeout=.5) as response:
        return json.load(response)


@contextmanager
def native_worker(env, expected_version, port=WORKER_PORT, *, llm_timeout_ms=LLM_TIMEOUT_MS,
                  gateway_port=GATEWAY_PORT):
    log = ROOT / "claude-mem-worker.log"
    with log.open("ab") as saved:
        worker = subprocess.Popen([*WORKER, "--daemon"], cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                  stdout=saved, stderr=saved)

        def ready():
            if worker.poll() is not None:
                raise RuntimeError("native Claude-Mem worker exited before health check")
            try:
                status = worker_json("/api/health", port)
            except OSError:
                return None
            if status.get("initialized") and status.get("mcpReady"):
                return status
            return None

        try:
            health = wait_for(ready, "native worker did not become ready")
            require((health["version"], health["ai"]["provider"], health["dependencies"]["degraded"])
                    == (expected_version, "openai-compatible", False), "unexpected worker version or provider")
            settings = worker_json("/api/settings", port)
            expected = {"CLAUDE_MEM_PROVIDER": "openai-compatible", "CLAUDE_MEM_MEDIA_CAPTURE_ENABLED": "false",
                        "CLAUDE_MEM_MEDIA_INFERENCE_ENABLED": "false", "CLAUDE_MEM_OBSERVER_ENABLED": "true",
                        "CLAUDE_MEM_CHROMA_ENABLED": "false", "CLAUDE_MEM_QUOTA_FALLBACK_PROVIDER": "off",
                        "CLAUDE_MEM_WORKER_AUTOSTART": "false", "CLAUDE_MEM_TRANSCRIPTS_ENABLED": "false",
                        "CLAUDE_MEM_SERVER_VECTOR_SEARCH": "false",
                        "CLAUDE_MEM_LLM_TIMEOUT_MS": llm_timeout_ms,
                        "CLAUDE_MEM_OPENAI_COMPAT_BASE_URL": f"http://127.0.0.1:{gateway_port}/observer/v1"}
            require(all(str(settings.get(key)).lower() == value for key, value in expected.items()),
                    "native worker effective settings conflict with the fixture")
            yield worker.pid
        except BaseException:
            print(log.read_text(errors="replace")[-2400:], file=sys.stderr)
            raise
        finally:
            if worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait(timeout=2)


def run_hook(action, checkout, session, env, **payload):
    data = {"session_id": session, "cwd": str(checkout), "transcript_path": str(ROOT / "unused.jsonl"), **payload}
    return invoke([*WORKER, "hook", "claude-code", action], cwd=checkout, env=env, data=json.dumps(data))


def observe(session, checkout, env, source=BUILD_LOG):
    run_hook("session-init", checkout, session, env, hook_event_name="UserPromptSubmit",
             prompt="Diagnose the synthetic router regression.")
    run_hook("observation", checkout, session, env, hook_event_name="PostToolUse", tool_name="Read",
             tool_use_id=session + "-read", tool_input={"file_path": str(source)},
             tool_response={"content": source.read_text()})


@contextmanager
def native_mcp(checkout, env):
    with subprocess.Popen(["/runtime/bun", "--no-install", "/bundle/scripts/mcp-server.cjs"],
                          cwd=checkout, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as proc:
        next_id = 0

        def send(method, params=None, *, notify=False):
            nonlocal next_id
            message = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                message["params"] = params
            if not notify:
                next_id += 1
                message["id"] = next_id
            proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
            if notify:
                return None
            until = time.monotonic() + 5
            while time.monotonic() < until:
                ready, _, _ = select.select([proc.stdout], [], [], max(0, until - time.monotonic()))
                if not ready:
                    break
                line = proc.stdout.readline()
                require(line, "native MCP process closed stdout")
                row = json.loads(line)
                if row.get("id") == next_id:
                    require("result" in row and not row["result"].get("isError"), f"MCP {method} failed: {row}")
                    return row["result"]
            raise RuntimeError(f"native MCP {method} timed out")

        try:
            send("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                "clientInfo": {"name": "hos-project-scope-fixture", "version": "1"}})
            send("notifications/initialized", notify=True)
            inventory = send("tools/list")
            require({"search", "get_observations"} <= {tool["name"] for tool in inventory["tools"]},
                    "native Claude-Mem MCP catalog is missing the reviewed read actions")

            def call(name, arguments):
                result = send("tools/call", {"name": name, "arguments": arguments})
                return "\n".join(item["text"] for item in result["content"] if item.get("type") == "text")

            yield call
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(2)


def verify_explicit_scope(beta, env, settings, version, alpha_record):
    with native_mcp(beta, env) as call:
        shared_search = call("search", {"query": TITLE, "project": "fixture/alpha", "type": "observations"})
        shared_detail = call("get_observations", {"ids": [alpha_record], "project": "fixture/alpha"})
        require(f"| {TITLE} |" in shared_search and "FIXTURE-R42" in shared_detail,
                "shared-store beta could not explicitly query alpha")

    beta_data = ROOT / "claude-mem-beta"
    beta_data.mkdir()
    beta_port = WORKER_PORT + 2
    (beta_data / "settings.json").write_text(json.dumps({**settings, "CLAUDE_MEM_WORKER_PORT": str(beta_port)}))
    beta_env = dict(env, CLAUDE_MEM_DATA_DIR=str(beta_data))
    BETA_LOG.write_text(BETA_MARKER + "\n")
    with native_worker(beta_env, version, beta_port):
        observe("beta-run", beta, beta_env, BETA_LOG)
        beta_rows = wait_for(lambda: observations(beta_data), "isolated beta observation was not stored")
        require(len(beta_rows) == 1 and beta_rows[0][2] == "fixture/beta", "wrong project in isolated beta store")
        with native_mcp(beta, beta_env) as call:
            beta_search = call("search", {"query": BETA_TITLE, "project": "fixture/beta", "type": "observations"})
            beta_detail = call("get_observations", {"ids": [beta_rows[0][0]], "project": "fixture/beta"})
            alpha_search = call("search", {"query": TITLE, "project": "fixture/alpha", "type": "observations"})
            alpha_detail = call("get_observations", {"ids": [alpha_record], "project": "fixture/alpha"})
            require(f"| {BETA_TITLE} |" in beta_search and BETA_MARKER in beta_detail,
                    "isolated beta could not retrieve its own observation")
            require(alpha_search.startswith("No results found") and alpha_detail == "No selected observations found.",
                    "isolated beta retrieved an alpha observation")
    return {"shared_beta_searches_alpha": True, "shared_beta_reads_alpha_details": True,
            "isolated_beta_reads_own_details": True, "isolated_beta_searches_or_reads_alpha": False}


def observations(data):
    with closing(sqlite3.connect(f"{(data / 'claude-mem.db').as_uri()}?mode=ro", uri=True)) as db:
        return db.execute("SELECT id, title, project, facts, files_read FROM observations ORDER BY id").fetchall()


def observer_metrics(hos):
    if not hos.METRICS.is_file():
        return []
    return [json.loads(line) for line in hos.METRICS.read_text().splitlines()]


def native_observer_counts(session, env):
    coverage = json.loads(invoke([*WORKER, "observer", "gaps", "--session", session, "--json"], env=env))
    require((coverage["contentSessionId"], coverage["project"]) == (session, "fixture/alpha"),
            "native observer coverage refers to a different project or session")
    return coverage["counts"]


def pending_restart_probe(hos, admitted, provider, alpha, settings, env, version):
    data = ROOT / "claude-mem-pending-restart"
    data.mkdir()
    (data / "settings.json").write_text(json.dumps(settings))
    env = dict(env, CLAUDE_MEM_DATA_DIR=str(data))
    invoke([sys.executable, "-B", str(SCRIPTS / "hos-context"), "observer", "resume"])
    metric_start, request_start, admission_start = len(observer_metrics(hos)), len(provider.requests), len(admitted)
    session = "alpha-pending-restart"

    def gateway_attempts():
        return [(row["backend"], row["source"], row["status"]) for row in observer_metrics(hos)[metric_start:]]

    def captured_tool_use():
        with closing(sqlite3.connect(f"{(data / 'claude-mem.db').as_uri()}?mode=ro", uri=True)) as db:
            rows = db.execute("""
                SELECT id, tool_use_id, tool_name, tool_input, tool_response, created_at_epoch
                FROM tool_uses WHERE content_session_id = ?
            """, (session,)).fetchall()
        require(len(rows) == 1 and rows[0][1:3] == (session + "-read", "Read")
                and str(BUILD_LOG) in rows[0][3] and MARKER in rows[0][4],
                "restart arm did not preserve the exact native tool use")
        return rows[0]

    def require_no_forwarding():
        require(gateway_attempts() == [("npu", "observer", 503)] and len(admitted) == admission_start
                and len(provider.requests) == request_start and not observations(data),
                "restart arm changed its single lease refusal or forwarded the event without recovery")

    with ExitStack() as foreground:
        hos.acquire(foreground, ["agent-npu"])
        with native_worker(env, version) as first_pid:
            require(hos.lease_status("agent-npu") == "held" and not hos.preempt_requested("npu")
                    and not (hos.CONFIG / "context-observer.paused").exists(),
                    "restart arm requires foreground lease refusal as its sole gate")
            observe(session, alpha, env)
            wait_for(gateway_attempts, "restart arm did not reach the foreground gate")
            require_no_forwarding()
            pending = native_observer_counts(session, env)
            require(pending["pending"] == sum(pending.values()) == 1, "restart arm requires one pending tool use")
            original = captured_tool_use()

        require((data / ".worker-clean-shutdown").is_file(), "first native worker did not stop cleanly")
        losses = json.loads((data / "observer-loss.json").read_text())
        require(losses["discardedObserverInputsTotal"] == 1 and losses["lastInputLossKind"] == "discarded",
                "native shutdown did not record discarding one live observer input")
        require(captured_tool_use() == original, "native stop changed the durable tool use")

        with native_worker(env, version) as restarted_pid:
            require(restarted_pid != first_pid and captured_tool_use() == original,
                    "worker start did not replace the first worker over the original tool use")
            foreground.close()
            require(hos.lease_status("agent-npu") == "free", "restart arm failed to release the foreground lease")

            recover = [*WORKER, "observer", "recover", "--session", session, "--max-paid-sends", "1", "--json"]
            immediate = json.loads(invoke(recover, env=env))
            require(immediate["candidateCount"] == 0 and immediate["counts"]["pending"] == 1,
                    "native recovery preview did not preserve the fresh pending classification")
            require_no_forwarding()

            seconds_to_gap = RECOVERY_GAP_SECONDS + original[-1] / 1000 - time.time()
            require(0 < seconds_to_gap <= RECOVERY_GAP_SECONDS, "unexpected native capture timestamp")
            time.sleep(seconds_to_gap + .25)
            preview = json.loads(invoke(recover, env=env))
            require(preview["candidateCount"] == preview["counts"]["unobserved_gap"] == 1
                    and preview["candidateIds"] == [original[0]] and preview["toolNames"] == ["Read"],
                    "native recovery preview did not select the original unobserved tool use")
            require_no_forwarding()

            run = json.loads(invoke([*recover, "--yes"], env=env))
            require((run["status"], run["observed"], run["remainingGap"]) == ("completed", 1, 0),
                    f"native explicit recovery did not observe the original tool use: {run['status']}")
            wait_for(lambda: len(gateway_attempts()) >= 2, "gateway did not record explicit recovery")
            require(gateway_attempts() == [("npu", "observer", 503), ("npu", "observer", 200)]
                    and provider.requests[request_start:] == [(MODEL, True, False)]
                    and admitted[admission_start:] == [MODEL], "explicit recovery did not forward the event once")
            committed = native_observer_counts(session, env)
            rows = observations(data)
            require(committed["committed"] == sum(committed.values()) == len(rows) == 1
                    and captured_tool_use() == original and rows[0][1:3] == (TITLE, "fixture/alpha")
                    and MARKER in rows[0][3] and str(BUILD_LOG) in rows[0][4],
                    "explicit recovery did not commit exactly one observation from the original tool use")
            wait_for(lambda: hos.lease_status("agent-npu") == "free", "explicit recovery retained the agent lease")

    return {"durable_tool_uses_retained": 1, "live_observer_inputs_discarded": 1, "automatic_provider_requests": 0,
            "immediate_recovery_candidates": 0, "gap_age_seconds": RECOVERY_GAP_SECONDS,
            "explicit_recovery_status": run["status"], "explicit_recovery_provider_requests": 1,
            "committed_tool_uses": committed["committed"]}



def observer_request(port, status):
    body = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": MARKER}]})
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as connection:
        connection.request("POST", "/observer/v1/chat/completions", body, {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            require(response.status == status and response.getheader("Retry-After") == ("60" if status == 503 else None),
                    "private observer control returned unexpected status or retry guidance")
            return response.read()


def warm_exclusive_probe(alpha, settings, env, version):
    data = ROOT / "claude-mem-warm-exclusive"
    data.mkdir()
    (data / "settings.json").write_text(json.dumps(settings))
    env = dict(env, CLAUDE_MEM_DATA_DIR=str(data))
    invoke([sys.executable, "-B", str(SCRIPTS / "hos-context"), "observer", "resume"])
    lifecycle = []
    ready, release = ROOT / "warm-exclusive.ready", ROOT / "warm-exclusive.release"
    # The harmless foreground child must inherit the actual HOS locks before giving the fixture its receipt.
    command = [sys.executable, "-B", "-c", """
import runpy, sys, time
from pathlib import Path
check = runpy.run_path(sys.argv[1])["require_exclusive_experiment_fds"]
check.__globals__["STATE"] = Path(sys.argv[2])
check("Private observer warm reservation")
Path(sys.argv[3]).touch()
end = time.monotonic() + 8
while not Path(sys.argv[4]).exists() and time.monotonic() < end:
    time.sleep(.025)
raise SystemExit(0 if Path(sys.argv[4]).exists() else 1)
""", str(SCRIPTS / "hos"), str(ROOT / "hos-state"), str(ready), str(release)]

    with serve(ScriptedProvider) as provider, ExitStack() as stack:
        provider.requests = []
        hos, admitted, server = fixture_gateway(provider.server_port, warm_events=lifecycle)
        npu = stack.enter_context(server)
        lane = npu.RequestHandlerClass.lane
        gpu = stack.enter_context(serve(type("IdleGpuGateway", (npu.RequestHandlerClass,),
                                             {"lane": type(lane)(hos, "gpu")})))
        hos.GATEWAY_PORTS = {"gpu": gpu.server_port, "npu": npu.server_port}
        metric_start = len(observer_metrics(hos))

        def statuses():
            return [row["status"] for row in observer_metrics(hos)[metric_start:]
                    if (row["source"], row["backend"]) == ("observer", "npu")]

        locks = ["gpu", "npu", "experiment-gpu", "experiment-npu"]
        session = "alpha-warm-exclusive"
        with native_worker(env, version), ThreadPoolExecutor(max_workers=1) as pool:
            require(b"FIXTURE-R42" in observer_request(npu.server_port, 200), "warm control lost the exact marker")
            wait_for(lambda: lane.held and not lane.active and hos.lease_status("agent-npu") == "free",
                     "first observer request did not leave an idle warm lane")
            require(lifecycle == [("stop", "npu"), ("start", "npu")] and statuses() == [200],
                    "warm control did not load exactly one private NPU model")
            experiment = pool.submit(hos.experiment, SimpleNamespace(command=command, exclusive=True))
            try:
                wait_for(lambda: all(hos.preempt_requested(backend) for backend in ("gpu", "npu")),
                         "exclusive experiment did not reserve both lanes")
                require(lane.held and not ready.exists() and not experiment.done(),
                        "exclusive experiment skipped the gateway's warm lease")
                observe(session, alpha, env)
                wait_for(lambda: 503 in statuses(), "native observer did not defer on warm reservation")
                pending = native_observer_counts(session, env)
                require(pending["pending"] == sum(pending.values()) == 1 and not observations(data)
                        and provider.requests == [(MODEL, True, False)] and admitted == [MODEL]
                        and hos.lease_status("agent-npu") == "free",
                        "native warm refusal forwarded, loaded or lost the original tool use")
                require(lane.held and lane.reap() and not lane.held and lane.clock() - lane.last < lane.ttl,
                        "warm model was not unloaded before TTL by the reservation")
                wait_for(ready.is_file, "exclusive child did not attest its inherited locks")
                require(all(hos.lease_status(name) == "held" for name in locks), "exclusive child lost a lease")
                observer_request(npu.server_port, 503)
                require(provider.requests == [(MODEL, True, False)] and admitted == [MODEL]
                        and lifecycle.count(("start", "npu")) == 1,
                        "active exclusive lease admitted an observer request")
            finally:
                release.touch()
                if lane.held:
                    lane.reap()
            require(experiment.result(timeout=5) == 0, "private exclusive experiment failed")
            rows = wait_for(lambda: observations(data), "native observer did not retry after exclusive release", seconds=14)
            wait_for(lambda: statuses().count(200) == 2 and hos.lease_status("agent-npu") == "free",
                     "native recovery did not release its observer slot")
            committed = native_observer_counts(session, env)
            observed_statuses = statuses()
            require(len(observed_statuses) >= 4 and observed_statuses[0] == observed_statuses[-1] == 200
                    and set(observed_statuses[1:-1]) == {503}
                    and provider.requests == [(MODEL, True, False)] * 2 and admitted == [MODEL, MODEL]
                    and len(rows) == committed["committed"] == sum(committed.values()) == 1
                    and rows[0][1:3] == (TITLE, "fixture/alpha") and MARKER in rows[0][3]
                    and str(BUILD_LOG) in rows[0][4], "native retry did not commit the original tool use exactly once")
            # Unload the recovered private model and attest all resource cleanup without waiting for its TTL.
            with ExitStack() as cleanup:
                hos.acquire(cleanup, [hos.experiment_lock("npu")])
                require(lane.reap() and not lane.held, "recovered warm lane did not unload")
            require(all(hos.lease_status(name) == "free" for name in [*locks, "admission", "model-start", "agent-npu"]),
                    "observer or exclusive experiment retained a private lease")
    return {"warm_gateway_lease_reaped_before_ttl": True, "exclusive_child_verified_leases": True,
            "gateway_statuses": observed_statuses, "native_pending_while_reserved": pending["pending"],
            "native_committed_after_release": committed["committed"],
            "provider_calls_while_reserved": 0, "provider_calls_after_release": 1, "leases_released": True}


def session_summaries(data):
    with closing(sqlite3.connect(f"{(data / 'claude-mem.db').as_uri()}?mode=ro", uri=True)) as db:
        return db.execute("""
            SELECT s.content_session_id, s.platform_source, s.project, summary.completed
            FROM session_summaries summary JOIN sdk_sessions s ON summary.memory_session_id = s.memory_session_id
        """).fetchall()


def opencode_observation_binding(home, data, checkout, revision, raw, events, observation_id, session, *, modified):
    native, = (row["part"] for row in events if row.get("type") == "tool_use")
    call = native["state"]
    require(native["sessionID"] == session and native["id"] == OPENCODE_READ
            and native["tool"] == "read" and call["status"] == "completed"
            and call["input"] == {"path": str(BUILD_LOG)} and isinstance(call["output"], str),
            "native OpenCode tool identity or Read input differs")
    with closing(sqlite3.connect(f"{(data / 'claude-mem.db').as_uri()}?mode=ro", uri=True)) as db:
        links = db.execute("""
            SELECT u.project, u.content_session_id, u.platform_source, u.cwd, u.tool_name,
                   u.tool_use_id, u.tool_input, u.tool_response
            FROM observations o
            JOIN tool_uses u ON u.observation_id = o.id AND u.memory_session_id = o.memory_session_id
            WHERE o.id = ?
            LIMIT 2
        """, (observation_id,)).fetchall()
    if not modified:
        require(not links, "pinned OpenCode V2 plugin now retains a tool-use link")
        return {"build": "pinned", "plugin_sha256": OPENCODE_PLUGIN_SHA, "selected_observation_has_tool_link": False}
    link, = links
    require(link[:6] == ("fixture/alpha", session, "opencode", str(checkout), "Read", native["id"])
            and json.loads(link[6]) == call["input"] and json.loads(link[7]) == call["output"],
            "modified plugin did not bind the exact observation to native tool input and output")

    # Capture the actual event log with a private named assignment at the observed Git revision.
    state, artifacts = home / "hos-state", home / "artifacts"
    (state / "assignments").mkdir(parents=True, mode=0o700)
    artifacts.mkdir(mode=0o700)
    log = state / "assignments" / "native-opencode.log"
    log.write_bytes(raw)
    project = "fixture-opencode-binding"
    record = {"name": "native-opencode", "project": project, "source": "opencode",
              "worktree": str(checkout), "log": str(log), "session": session, "transcript_revision": revision}
    (log.parent / "native-opencode.json").write_text(json.dumps(record))
    projection = json.loads(invoke([str(SCRIPTS / "hos-handover-capture"), "--project", project,
                                    "--repo", str(checkout), "--task", OPENCODE_BINDING_TASK,
                                    "--hos-state", str(state), "--artifact-root", str(artifacts)]))
    ref = projection["evidence"]
    store = runpy.run_path(str(SCRIPTS / "hos-supervisor"))
    checkpoint = {"revision": revision, "assignments": [projection["assignment"]]}
    digest = hashlib.sha256(raw).hexdigest()
    captured = (artifacts / ref["path"]).read_bytes()
    require(store["artifact_check"](artifacts, ref, project, checkpoint, source_sha256=digest)
            == {"status": "verified", "session": session, "assistant_events": 1}
            and store["artifact_check"](artifacts, ref, project, dict(checkpoint, revision="a" * 40),
                                        source_sha256=digest)["status"] == "stale"
            and all(value.encode() not in captured for value in (OPENCODE_READ, MARKER, str(BUILD_LOG))),
            "HOS projection did not bind the exact native log and revision privately")
    return {"build": "modified-test-only", "plugin_sha256": MODIFIED_OPENCODE_PLUGIN_SHA,
            "selected_observation_has_tool_link": True, "exact_native_tool_input_and_output": True,
            "revision_bound_metadata_only_capture": True}


def opencode_hook_probe(hos, admitted, provider, alpha, settings, env, version, *, binding=None):
    require(invoke(["/runtime/opencode", "--version"]).strip() == "opencode v2.5.1",
            "OpenCode hook fixture requires OpenCode V2.5.1")
    suffix = "-" + binding if binding else ""
    data = ROOT / ("claude-mem-opencode" + suffix)
    data.mkdir()
    (data / "settings.json").write_text(json.dumps(settings))
    env = dict(env, CLAUDE_MEM_DATA_DIR=str(data))
    home = ROOT / ("opencode-home" + suffix)
    home.mkdir(mode=0o700)
    env["HOME"] = str(home)
    # The reviewed V2 plugin is discovered only in this private config.
    for suffix in ("CONFIG", "CACHE", "DATA", "STATE"):
        path = home / suffix.lower()
        path.mkdir(mode=0o700)
        env[f"XDG_{suffix}_HOME"] = str(path)
    plugins = home / "config/opencode/plugins"
    plugins.mkdir(parents=True)
    asset = Path("/fixture/opencode-plugin.js").read_bytes()
    if binding:
        require(hashlib.sha256(asset).hexdigest() == OPENCODE_PLUGIN_SHA, "upstream OpenCode plugin hash changed")
        if binding == "modified":
            site = b"await t.captureTool({tool:k,sessionID:D,args:J"
            require(asset.count(site) == 1, "reviewed V2 modification must match exactly one call site")
            asset = asset.replace(site, b"await t.captureTool({tool:k,sessionID:D,toolUseId:v.id,args:J")
            require(hashlib.sha256(asset).hexdigest() == MODIFIED_OPENCODE_PLUGIN_SHA, "modified plugin hash changed")
        revision = invoke(["git", "rev-parse", "--verify", "HEAD"], cwd=alpha).strip()
    (plugins / "claude-mem.js").write_bytes(asset)
    for feature in ("AUTOUPDATE", "MODELS_FETCH", "FREE_MODELS", "PROJECT_CONFIG", "CLAUDE_CODE"):
        env["OPENCODE_DISABLE_" + feature] = "1"
    invoke([sys.executable, "-B", str(SCRIPTS / "hos-context"), "observer", "resume"])
    request_start, admission_start = len(provider.requests), len(admitted)
    metric_start = len(observer_metrics(hos))
    provider.request_kinds, provider.summary_text = [], OPENCODE_SUMMARY
    with native_worker(env, version), serve(ScriptedOpenCode) as turn:
        turn.requests, turn.error = [], None
        base = json.loads(Path("/fixture/opencode.json").read_text())
        opencode_provider = base["providers"]["hos-gpu"]
        opencode_provider["settings"] = {"baseURL": f"http://127.0.0.1:{turn.server_port}/v1",
                                         "apiKey": "fixture-opencode-only"}
        opencode_provider["models"]["worker"]["modelID"] = OPENCODE_MODEL
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps({
            "model": "hos-gpu/worker", "small_model": "hos-gpu/worker", "default_agent": "memory-probe",
            "agents": {"memory-probe": {"mode": "primary", "permissions": [
                {"action": "*", "resource": "*", "effect": "deny"},
                {"action": "read", "resource": "*", "effect": "allow"},
            ]}}, "compaction": {"auto": False, "background": False}, "policies": base["policies"],
            "providers": {"hos-gpu": opencode_provider},
        })
        result = subprocess.run(["/runtime/opencode", "run", "--standalone", "--archived", "--format", "json",
                                 "--title", "HOS observer fixture", OPENCODE_PROMPT], cwd=alpha, env=env,
                                capture_output=True, text=True, timeout=16)
        require(result.returncode == 0 and turn.error is None and turn.requests == [0, 1],
                f"native OpenCode Read turn failed: {turn.error or result.stderr[-750:]!r}")
        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        sessions = {row["sessionID"] for row in events if row.get("sessionID")}
        require(len(sessions) == 1, "OpenCode did not report one native session ID")
        session, = sessions
        rows = wait_for(lambda: observations(data), "OpenCode V2 observer did not commit a native observation")
        require(len(rows) == 1, "OpenCode V2 observer created multiple observations")
        record_id, title, project, facts, files = rows[0]
        require((title, project) == (TITLE, "fixture/alpha") and MARKER in facts and str(BUILD_LOG) in files,
                "OpenCode observation does not preserve the exact project, marker and source")
        record = json.dumps(worker_json(f"/api/observation/{record_id}"))
        require(MARKER in record and str(BUILD_LOG) in record, "native worker lookup lost OpenCode evidence")

        summary = wait_for(lambda: session_summaries(data), "OpenCode V2 observer did not commit the session summary")
        require(summary == [(session, "opencode", "fixture/alpha", OPENCODE_SUMMARY)],
                "OpenCode summary does not match the same native session")
        with closing(sqlite3.connect(f"{(data / 'claude-mem.db').as_uri()}?mode=ro", uri=True)) as db:
            source = db.execute("""
                SELECT s.content_session_id, s.platform_source, s.project
                FROM observations o JOIN sdk_sessions s ON o.memory_session_id = s.memory_session_id
                WHERE o.id = ?
            """, (record_id,)).fetchall()
        require(source == [(session, "opencode", "fixture/alpha")],
                "OpenCode observation does not match the native session and source")
        require(observations(data) == rows and provider.request_kinds == ["observation", "summary"]
                and provider.requests[request_start:] == [(MODEL, True, False)] * 2
                and admitted[admission_start:] == [MODEL, MODEL]
                and [row["status"] for row in observer_metrics(hos)[metric_start:]] == [200, 200],
                "unexpected or credential-bearing observer upstream request")
        provenance = opencode_observation_binding(
            home, data, alpha, revision, result.stdout.encode(), events, record_id, session,
            modified=binding == "modified") if binding else {}
    return {"version": "2.5.1", "project": "fixture/alpha", "native_session": session, "read_observations": 1,
            "session_summaries": 1, "scripted_turn_requests": len(turn.requests), "scripted_observer_requests": 2,
            **provenance}


def probe(outside_netns, version, check_mcp_scope, check_pending_restart, check_opencode_hook,
          check_warm_exclusive=False, check_ordinary_worker=False, check_opencode_binding=False,
          check_claude_export=False):
    require(outside_netns != os.readlink("/proc/self/ns/net")
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and Path.home() == ROOT / "home"
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "observer fixture requires private loopback, data and no accelerator nodes")
    Path.home().mkdir()
    runtime = {"bun": invoke(["/runtime/bun", "--version"]).strip(),
               "node": invoke(["/runtime/node", "--version"]).strip().removeprefix("v")}
    data = ROOT / "claude-mem"
    data.mkdir()
    alpha = BUILD_LOG.parent
    beta = ROOT / "beta" / alpha.name
    for name, checkout in (("alpha", alpha), ("beta", beta)):
        checkout.mkdir(parents=True)
        invoke(["git", "init", "-q"], cwd=checkout)
        invoke(["git", "remote", "add", "origin", f"https://example.invalid/fixture/{name}.git"], cwd=checkout)
    BUILD_LOG.write_text(f"synthetic trace\n{MARKER}\n")
    if check_opencode_binding:
        (alpha / "PLAN.md").write_text(f"- [~] Verify native Read {{#{OPENCODE_BINDING_TASK}}}\n  by: native-opencode\n")
        invoke(["git", "add", "PLAN.md", "build.log"], cwd=alpha)
        invoke(["git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "-qm", "approved native Read"], cwd=alpha)
    settings = json.loads(Path("/fixture/claude-mem-settings.json").read_text())
    settings.update(
        CLAUDE_MEM_WORKER_HOST="127.0.0.1", CLAUDE_MEM_WORKER_PORT=str(WORKER_PORT),
        CLAUDE_MEM_WORKER_AUTOSTART="false", CLAUDE_MEM_OBSERVER_ENABLED="true",
        CLAUDE_MEM_CHROMA_ENABLED="false", CLAUDE_MEM_SERVER_VECTOR_SEARCH="false",
        CLAUDE_MEM_TRANSCRIPTS_ENABLED="false", CLAUDE_MEM_OPENAI_COMPAT_OBSERVATION_BATCH_SIZE="1",
        # Native v17.3.5 bases its transient transport retry delay on the LLM timeout.
        CLAUDE_MEM_LLM_TIMEOUT_MS=LLM_TIMEOUT_MS,
        CLAUDE_MEM_OPENAI_COMPAT_BASE_URL=f"http://127.0.0.1:{GATEWAY_PORT}/observer/v1",
    )
    (data / "settings.json").write_text(json.dumps(settings))
    # v17.3.5 migrates an explicitly saved media-capture false to true on first boot.
    env = dict(os.environ, CLAUDE_MEM_DATA_DIR=str(data), CLAUDE_MEM_TELEMETRY="false", DO_NOT_TRACK="1",
               CLAUDE_MEM_MEDIA_CAPTURE_ENABLED="false", CLAUDE_MEM_MEDIA_INFERENCE_ENABLED="false")
    if check_claude_export:
        from private_claude_mem_claude_export import verified_observation
        print(json.dumps(verified_observation(alpha, data, env, version), indent=2))
        return
    if check_ordinary_worker:
        from private_claude_mem_ordinary_worker import ordinary_worker_probe
        print(json.dumps(ordinary_worker_probe(alpha, settings, env, version), indent=2))
        return
    scope = {}
    expected_requests = 2 if check_mcp_scope else 1
    with serve(ScriptedProvider) as provider:
        provider.requests = []
        hos, admitted, gateway = fixture_gateway(provider.server_port)
        with gateway:
            with native_worker(env, version) as first_pid:
                session = "alpha-run"
                with ExitStack() as foreground:
                    hos.acquire(foreground, ["agent-npu"])
                    observe(session, alpha, env)
                    wait_for(lambda: observer_metrics(hos), "native observer did not reach the foreground gate")
                    require([(row["backend"], row["source"], row["status"]) for row in observer_metrics(hos)]
                            == [("npu", "observer", 503)], "busy foreground slot did not defer the observation")
                    require(hos.lease_status("agent-npu") == "held" and not hos.preempt_requested("npu")
                            and not (hos.CONFIG / "context-observer.paused").exists(),
                            "foreground slot was not the sole private preemption control")
                    require(not admitted and not provider.requests and not observations(data),
                            "foreground refusal allowed model admission, forwarding or native persistence")
                    pending = native_observer_counts(session, env)
                    require(pending["pending"] == sum(pending.values()) == 1,
                            "native observer did not retain the single deferred tool use")
                rows = wait_for(lambda: observations(data), "native observation was not stored")
                wait_for(lambda: len(observer_metrics(hos)) >= 2, "gateway did not record observer recovery")
                require([row["status"] for row in observer_metrics(hos)] == [503, 200]
                        and provider.requests == [(MODEL, True, False)] and admitted == [MODEL],
                        "same native event did not produce exactly one upstream request after release")
                wait_for(lambda: hos.lease_status("agent-npu") == "free", "observer held the released foreground slot")
                committed = native_observer_counts(session, env)
                require(committed["committed"] == sum(committed.values()) == 1,
                        "native observer did not commit the deferred tool use exactly once")
                require(len(rows) == 1, "expected exactly one native observation")
                record_id, title, project, facts, files = rows[0]
                require((title, project) == (TITLE, "fixture/alpha") and MARKER in facts and str(BUILD_LOG) in files,
                        "native observation does not preserve exact project, fact and source")
                record = json.dumps(worker_json(f"/api/observation/{record_id}"))
                require(MARKER in record and str(BUILD_LOG) in record
                        and BUILD_LOG.read_text() == f"synthetic trace\n{MARKER}\n",
                        "native lookup does not preserve the exact original O1 evidence")
                for checkout, present in ((alpha, True), (beta, False)):
                    output = run_hook("context", checkout, "readback-" + str(present), env,
                                      hook_event_name="SessionStart", source="startup")
                    require((TITLE in output) == present, "same-name project context isolation failed")
                if check_mcp_scope:
                    scope = verify_explicit_scope(beta, env, settings, version, record_id)
                invoke([sys.executable, "-B", str(SCRIPTS / "hos-context"), "observer", "pause"])
            require((hos.CONFIG / "context-observer.paused").is_file(), "native HOS pause marker was not created")
            with native_worker(env, version) as restarted_pid:
                require(restarted_pid != first_pid, "native worker did not restart")
                metric_boundary = len(observer_metrics(hos))
                observe("alpha-paused", alpha, env)

                def gateway_deferred():
                    metrics = observer_metrics(hos)[metric_boundary:]
                    return any(row.get("source") == "observer" and row.get("status") == 503 for row in metrics)

                wait_for(gateway_deferred, "restarted worker was not deferred by the actual HOS pause gate")
                require(observations(data) == rows, "paused observation changed the native records")
            require(provider.requests == [(MODEL, True, False)] * expected_requests
                    and admitted == [MODEL] * expected_requests,
                    "unexpected upstream request or model admission during pause")
            require(hos.lease_status("agent-npu") == "free", "observer leaked the private agent-slot lease")
            if check_pending_restart:
                scope["pending_restart"] = pending_restart_probe(hos, admitted, provider, alpha, settings, env, version)
            if check_opencode_binding:
                scope["opencode_binding"] = {
                    build: opencode_hook_probe(hos, admitted, provider, alpha, settings, env, version, binding=build)
                    for build in ("pinned", "modified")
                }
            elif check_opencode_hook:
                scope["opencode_hook"] = opencode_hook_probe(hos, admitted, provider, alpha, settings, env, version)
    if check_warm_exclusive:
        scope["warm_exclusive"] = warm_exclusive_probe(alpha, settings, env, version)
    print(json.dumps({"version": version, "runtime": runtime, "native_o1": True, "same_name_context_isolation": True,
                      "foreground_slot_deferral_and_recovery": True,
                      "gateway_pause_survived_worker_restart": True, "scripted_provider_requests": len(provider.requests),
                      "provider_authorization_header": False, **scope}, indent=2))


def verified_archive_bytes(archive, lock):
    fd = os.open(archive, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_size == lock["archive_bytes"], "Claude-Mem archive size mismatch")
        data = stream.read(lock["archive_bytes"] + 1)
    sri = "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()
    require(hashlib.sha256(data).hexdigest() == lock["sha256"] and sri == lock["npm_integrity"],
            "Claude-Mem archive does not match the reviewed release")
    return data


def extract_verified(archive, destination, lock):
    data = verified_archive_bytes(archive, lock)
    verified = destination / lock["archive"]
    verified.write_bytes(data)
    with tarfile.open(verified, "r:gz") as bundle:
        members = bundle.getmembers()
        require(len(members) == lock["archive_files"]
                and len({item.name for item in members}) == len(members)
                and all(item.isfile() and item.name.startswith("package/") for item in members)
                and sum(item.size for item in members) == lock["unpacked_bytes"], "unexpected Claude-Mem archive inventory")
        bundle.extractall(destination, filter="data")
    return destination / "package/plugin"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="reviewed public claude-mem-17.3.5.tgz")
    parser.add_argument("--bun", type=Path, help="absolute local Bun binary path")
    parser.add_argument("--node", type=Path, help="absolute local Node binary path")
    parser.add_argument("--opencode", type=Path, help="absolute path to the native OpenCode V2.5.1 executable")
    parser.add_argument("--claude", type=Path, help="absolute path to native Claude Code 2.1.345")
    parser.add_argument("--check-mcp-scope", action="store_true", help="compare explicit native MCP queries in both stores")
    parser.add_argument("--check-pending-restart", action="store_true",
                        help="verify the native stop/start outcome and explicit recovery after the five-minute gap threshold")
    parser.add_argument("--check-opencode-hook", action="store_true",
                        help="verify native OpenCode V2 Read observation intake")
    parser.add_argument("--check-opencode-binding", action="store_true",
                        help="compare stock OpenCode V2 observation linkage to a private modified plugin copy")
    parser.add_argument("--check-claude-export", action="store_true",
                        help="verify exact native Claude Bash observation capture and approved attachment")
    parser.add_argument("--check-warm-exclusive", action="store_true",
                        help="verify native warm preemption, exclusive withholding and retry after release")
    parser.add_argument("--check-ordinary-worker", action="store_true",
                        help="verify the native observer against an ordinary private NPU worker")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--version", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        probe(args.outside_netns, args.version, args.check_mcp_scope, args.check_pending_restart,
              args.check_opencode_hook, args.check_warm_exclusive, args.check_ordinary_worker,
              args.check_opencode_binding, args.check_claude_export)
        return 0
    if args.archive is None or any(path is None or not path.is_absolute() for path in (args.bun, args.node)):
        parser.error("provide the archive and absolute paths to Bun and Node")
    opencode_hook = args.check_opencode_hook or args.check_opencode_binding
    if args.check_claude_export:
        if args.claude is None or not args.claude.is_absolute():
            parser.error("--check-claude-export requires the absolute native --claude binary")
        if any((args.check_mcp_scope, args.check_pending_restart, opencode_hook,
                args.check_ordinary_worker, args.check_warm_exclusive)):
            parser.error("--check-claude-export runs separately from other fixture modes")
    if (opencode_hook or args.check_ordinary_worker) and (args.opencode is None or not args.opencode.is_absolute()):
        parser.error("this fixture mode requires the absolute native --opencode binary")
    if args.check_ordinary_worker and any((args.check_mcp_scope, args.check_pending_restart,
                                           opencode_hook, args.check_warm_exclusive)):
        parser.error("--check-ordinary-worker runs independently of the other fixture modes")
    bwrap = shutil.which("bwrap")
    if not bwrap:
        parser.error("Bubblewrap is required")
    fixture = Path(__file__).resolve()
    repository = fixture.parents[2]
    lock = json.loads((repository / "docs/bench/claude-mem-observer.lock.json").read_text())
    with tempfile.TemporaryDirectory(prefix="hos-claude-mem-observer-") as directory:
        private = Path(directory)
        bundle = extract_verified(args.archive, private, lock)
        passwd = private / "passwd"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/home:/bin/sh\n")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(ROOT),
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
                "--ro-bind", str(bundle), "/bundle", "--ro-bind", str(fixture), "/fixture/observer.py",
                "--ro-bind", str(repository / "context/claude-mem.json"), "/fixture/claude-mem-settings.json",
                "--ro-bind", str(args.bun.resolve(strict=True)), "/runtime/bun",
                "--ro-bind", str(args.node.resolve(strict=True)), "/runtime/node",
                "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/runtime:/usr/bin:/bin",
                "--setenv", "BUN_INSTALL_CACHE_DIR", "/scratch/bun-cache", "--chdir", str(ROOT)]
        for script in ("hos", "hos-gateway", "hos-context"):
            argv.extend(("--ro-bind", str(repository / "scripts" / script), str(SCRIPTS / script)))
        if opencode_hook or args.check_ordinary_worker:
            argv.extend(("--ro-bind", str(args.opencode.resolve(strict=True)), "/runtime/opencode",
                         "--ro-bind", str(repository / "config/opencode.json"), "/fixture/opencode.json"))
        if opencode_hook:
            argv.extend(("--ro-bind", str(bundle.parent / "dist/opencode-plugin/index.js"), "/fixture/opencode-plugin.js"))
        if args.check_opencode_binding or args.check_claude_export:
            for script in ("hos-handover-capture", "hos-supervisor", "hos-plan-attribution"):
                argv.extend(("--ro-bind", str(repository / "scripts" / script), str(SCRIPTS / script)))
        if args.check_claude_export:
            helper = fixture.with_name("private_claude_mem_claude_export.py")
            argv.extend(("--ro-bind", str(helper), "/fixture/" + helper.name,
                         "--ro-bind", str(args.claude.resolve(strict=True)), "/runtime/claude"))
        if args.check_ordinary_worker:
            helper = fixture.with_name("private_claude_mem_ordinary_worker.py")
            argv.extend(("--ro-bind", str(helper), "/fixture/" + helper.name))
        argv.extend(("--", "/usr/bin/python3", "-B", "/fixture/observer.py", "--outside-netns",
                     os.readlink("/proc/self/ns/net"), "--version", lock["version"]))
        if args.check_mcp_scope:
            argv.append("--check-mcp-scope")
        if args.check_pending_restart:
            argv.append("--check-pending-restart")
        if args.check_opencode_binding:
            argv.append("--check-opencode-binding")
        elif args.check_opencode_hook:
            argv.append("--check-opencode-hook")
        if args.check_warm_exclusive:
            argv.append("--check-warm-exclusive")
        if args.check_ordinary_worker:
            argv.append("--check-ordinary-worker")
        if args.check_claude_export:
            argv.append("--check-claude-export")
        result = subprocess.run(argv, timeout=(370 if args.check_pending_restart else 50)
                                + (20 if opencode_hook else 0)
                                + (20 if args.check_opencode_binding or args.check_claude_export else 0)
                                + (35 if args.check_warm_exclusive else 0))
        if args.check_opencode_binding:
            verified_archive_bytes(args.archive, lock)
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
