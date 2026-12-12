"""One native OpenCode NPU supervisor delegates to Pi using private scripted input."""

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import runpy
import threading

from native_opencode_readiness import is_prompt, marker_ready
from private_hos_continuation import contains_json_object, scripted_stream
from private_hos_pi_launcher import HC, HOS, INITIAL_LEAD, SUPERVISOR, WORKER_SCOPE, message_text, require, run, wait_for


PROJECT, CLOUD, LOCAL = "native-pi-supervisor", "codex:private-fixture", "npu-private-fixture"
ACTION, NAME = "native-supervisor-pi-spawn", "native-supervisor-pi-child"
TOOL, CALL = "hos-scope_hos_spawn", "call_private_supervisor_pi"
MARKER, ACK = "HOS-APPROVED-PI-91", "The private Pi worker was dispatched."
TASK = f"Return only {MARKER}. Use no tools and make no edits."
PACKAGE = "/package"
NPU_MODEL, TITLE = "qwen3.5:4b", "fixture-title-pi"


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sha(value):
    return hashlib.sha256(value).hexdigest()


class NpuScript(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        self.reply(encoded({"object": "list", "data": [{"id": NPU_MODEL, "object": "model"}]}), "application/json")

    def do_POST(self):
        scope = self.server.scope
        try:
            size = int(self.headers.get("Content-Length", "0"))
            require(self.path == "/v1/chat/completions" and 0 < size <= 256 * 1024
                    and self.headers.get("Authorization") in (None, "Bearer local-unused"), "unexpected NPU route")
            payload = json.loads(self.rfile.read(size))
            self.reply(scope.npu_reply(payload), "text/event-stream")
        except (OSError, ValueError, RuntimeError, TypeError, KeyError) as error:
            scope.host.errors.append(f"scripted NPU: {error}")
            self.send_error(400)


class Scope:
    def __init__(self, hos, host, repo, checkout):
        self.hos, self.host, self.repo, self.checkout = hos, host, repo, checkout
        self.core = self.native("server", "status", "--json")["core"]["id"]
        self.worker_id = sha(os.fsencode(checkout))
        self.target = f"worktree:{self.core}:{self.worker_id}"
        head, common = run("git", "-C", checkout, "rev-parse", "HEAD", "--path-format=absolute",
                           "--git-common-dir").stdout.splitlines()
        self.spawn = {"action_id": ACTION, "role": "documenter", "name": NAME, "task": TASK, "expected_head": head,
                      "harness": "pi"}
        payload = {key: self.spawn[key] for key in ("role", "name", "task", "expected_head")}
        payload.update(cwd=str(checkout), git_common_dir=common, mode="shared-gpu-q4-pi",
                       pi={"package": PACKAGE, "writable_files": [], "resume_action_id": None, "session_id": None})
        self.digest = sha(encoded(payload))
        self.prompt = f"Call exactly one already approved {TOOL} tool, using this JSON. Do not call any other tool.\n"
        self.prompt += encoded(self.spawn).decode()
        self.turns, self.titles = 0, 0
        self.title_lock = threading.Lock()
        self.authority = ("--holder", LOCAL, "--generation", "2")
        self.owner = hos.pi_shared_owner()

    @staticmethod
    def native(*args):
        return json.loads(run(HC, *args).stdout)

    @staticmethod
    def controller(*args):
        return json.loads(run(SUPERVISOR, "--project", PROJECT, *args).stdout)

    @staticmethod
    def mcp(env, method, params=None):
        wire = encoded({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).decode() + "\n"
        return json.loads(run(HOS, "mcp", env=env, data=wire).stdout)["result"]

    def check_parent(self):
        current = self.native("get", self.parent["address"], "--json")
        require(current["state"] == "live"
                and all(current[key] == self.parent[key] for key in ("address", "pid", "argv", "labels", "cwd"))
                and self.native("server", "status", "--json")["core"]["id"] == self.core
                and self.launcher["owns_agent_slot"](self.hos, "npu", current["pid"])
                and not self.host.held("agent-gpu"), "native supervisor changed identity or authority")
        self.controller("check", *self.authority)
        return current

    def applied(self):
        value = self.controller("action-status", ACTION)
        expected = dict(id=ACTION, kind="spawn", project=PROJECT, holder=LOCAL, generation=2, target=self.target,
                        payload_sha256=self.digest, state="applied")
        require(all(value[key] == field for key, field in expected.items())
                and re.fullmatch(rf"{self.core}:t[0-9a-z]+", value["reference"]), "wrong native applied action")
        return value

    def parent_env(self, attempt):
        record = json.loads(self.hos.record_path(attempt["launch_name"]).read_bytes())
        process = Path("/proc", str(record["pid"]))
        stat = (process / "stat").read_bytes().rpartition(b") ")[2].split()
        require(record["backend"] == "npu" and record["role"] == "local-supervisor"
                and int(stat[1]) == self.parent["pid"] and stat[19].decode() == record["start"]
                and (process / "exe").samefile("/fixture/opencode"), "parent OpenCode identity changed")
        env = dict(os.fsdecode(value).split("=", 1) for value in (process / "environ").read_bytes().split(b"\0") if value)
        expected = {"HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": LOCAL, "HOS_SUPERVISOR_GEN": "2",
                    "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"], "HC_TERMINAL_ID": self.parent["address"],
                    "HOS_MCP_LOCAL_SUPERVISOR": "1", "HOS_MCP_PI_PACKAGE": PACKAGE,
                    "HOS_MCP_DELEGATION_WORKTREE": str(self.checkout)}
        require(all(env.get(key) == value for key, value in expected.items()), "parent MCP scope did not match activation")
        return env

    def npu_reply(self, payload):
        model = payload["model"]
        require(payload.get("stream") is True and model in (NPU_MODEL, TITLE), "unexpected NPU model or transport")
        if model == TITLE:
            with self.title_lock:
                require(not self.titles, "unexpected repeated title request")
                self.titles += 1
            require(not payload.get("tools"), "title request offered tools")
            return scripted_stream(TITLE, {"content": "Private Pi delegation"}, "stop")
        tools = [item["function"] for item in payload.get("tools", []) if item["function"]["name"] == TOOL]
        require(len(tools) == 1 and tools[0]["parameters"]["properties"]["harness"]["enum"] == ["opencode", "pi"],
                "the native NPU caller did not offer the opted-in Pi schema")
        users = [row["content"] for row in payload["messages"] if row["role"] == "user"]
        results = [row for row in payload["messages"] if row["role"] == "tool"]
        require(len(users) == 1 and any(is_prompt(users[0], self.prompt + suffix) for suffix in ("", " "))
                and self.turns < 2 and len(results) == self.turns, "unexpected native supervisor turn")
        self.turns += 1
        self.check_parent()
        if results:
            require(results[0].get("tool_call_id") == CALL
                    and contains_json_object(results[0]["content"], self.applied()), "native OpenCode saw the wrong action receipt")
            return scripted_stream(model, {"content": ACK}, "stop")
        require(self.controller("action-status", ACTION) == self.approval, "native request did not precede dispatch")
        delta = {"tool_calls": [{"index": 0, "id": CALL, "type": "function",
                                 "function": {"name": TOOL, "arguments": encoded(self.spawn).decode()}}]}
        return scripted_stream(model, delta, "tool_calls")

    def pi_reply(self, handler, body, sid):
        users = [message_text(row["content"]) for row in body["messages"] if row["role"] == "user"]
        require(users == [INITIAL_LEAD + WORKER_SCOPE + TASK] and not self.host.requests
                and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", sid), "unexpected Pi request")
        authority, = self.hos.shared_registry()
        action = self.applied()
        child = self.native("get", action["reference"].split(":")[1], "--json")
        self.check_parent()
        require(child["pid"] == authority["pid"] and child["parent"] == self.parent["address"]
                and child["cwd"] == str(self.checkout) and child["name"] == NAME and child["state"] == "live"
                and child["labels"] == {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": self.worker_id}
                and authority["name"] == NAME and authority["pi"]["owner"] == self.owner
                and self.hos.pi_shared_owner() == self.owner and not self.host.held("npu"), "wrong native Pi child, registration or owner")
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        self.host.requests.append(("approved", sid))
        handler.emit(MARKER, "stop")
        handler.wfile.write(b"data: [DONE]\n\n")

    def exercise(self):
        attempt = json.loads(run("/candidate/lib/hos-activate", "--project", PROJECT, "launch", "--source", "codex",
                                 "--cloud-holder", CLOUD, "--generation", "1", "--local-holder", LOCAL,
                                 "--worktree", self.repo.parent / "parent", "--wait", "12", timeout=22).stdout)
        require((attempt["state"], attempt["backend"], attempt["profile"], attempt["generation"]) ==
                ("active", "npu", "light", 2), f"normal native NPU supervisor did not activate: {attempt}")
        self.parent = self.native("get", attempt["terminal"], "--json")
        self.check_parent()
        self.approval = self.controller("action-approve", ACTION, *self.authority, "--kind", "spawn", "--target", self.target,
                                        "--payload-sha256", self.digest)
        require(self.approval["state"] == "approved", "the private spawn was not approved")
        without_package = self.parent_env(attempt)
        del without_package["HOS_MCP_PI_PACKAGE"]
        spawn, = [item for item in self.mcp(without_package, "tools/list")["tools"] if item["name"] == "hos_spawn"]
        require("harness" not in spawn["inputSchema"]["properties"], "Pi schema was offered without configured scope")
        call = {"name": "hos_spawn", "arguments": self.spawn}
        absent = self.mcp(without_package, "tools/call", call)
        require(absent.get("isError") is True and "operator-configured absolute HOS_MCP_PI_PACKAGE" in absent["content"][0]["text"],
                "the active supervisor dispatched Pi without a configured package")
        old_env = dict(os.environ, HOS_SUPERVISOR_ID=CLOUD, HOS_SUPERVISOR_GEN="1", HOS_MCP_PROJECT_ROOT=str(self.repo),
                       HOS_MCP_PI_PACKAGE=PACKAGE)
        stale = self.mcp(old_env, "tools/call", call)
        require(stale.get("isError") is True and "FENCED" in stale["content"][0]["text"]
                and not self.host.requests and self.controller("action-status", ACTION) == self.approval,
                "the superseded generation reached dispatch or provider")
        submitted = self.native("send", "--json", "--if", "idle", "--", self.parent["address"], self.prompt)
        require(submitted.get("started") is True and submitted.get("turn") == 0, "private native prompt was not submitted")

        def finish():
            require(not self.host.errors, str(self.host.errors))
            if self.turns != 2 or not marker_ready(self.check_parent()):
                return None
            action = self.applied()
            row = self.native("get", action["reference"].split(":")[1], "--json")
            return action if row["state"] == "finished" and row.get("exit_code") == 0 else None

        action = wait_for(finish, "native supervisor or Pi child did not finish", timeout=22)
        report, = self.controller("inbox")
        custody = self.controller("pi-custody", ACTION)
        _, sid = self.host.requests[0]
        session_dir = self.hos.ASSIGNMENTS / ".pi" / custody["job"] / "sessions"
        transcript, = session_dir.iterdir()
        data = transcript.read_bytes()
        info = transcript.stat()
        evidence = [len(data), info.st_dev, info.st_ino, sha(data)]
        require(report["body"].splitlines()[-1].strip() == MARKER and report["generation"] == 2
                and custody["session"] == sid == json.loads(data.splitlines()[0])["id"]
                and custody["evidence"] == evidence and custody["reference"] == action["reference"]
                and custody["report_sha256"] == sha(report["body"].encode())
                and MARKER.encode() in data
                and custody["report_id"] == report["id"] and not self.hos.shared_registry()
                and not self.host.held(self.host.lease_names[-1])
                and not run("git", "-C", self.checkout, "status", "--porcelain").stdout,
                "wrong Pi report, transcript, checkout or cleanup")
        screen = self.native("read", self.parent["address"], "--json", "--lines", "140")["text"]
        require(ACK in screen, "native supervisor did not display the scripted acknowledgment")
        return {"verified": True, "provider": "scripted CPU", "activation": attempt["id"], "native_turn": submitted["turn"],
                "supervisor_backend": "npu", "spawn_reference": action["reference"], "report": report["id"],
                "pi_session": sid, "pi_requests": len(self.host.requests), "npu_primary_requests": self.turns,
                "npu_titles": self.titles, "unconfigured_pi_refused": True, "stale_generation_refused": True}


def trial(hos, host, repo, checkout):
    parent = repo.parent / "parent"
    run("git", "-C", repo, "worktree", "add", "--detach", parent)
    os.environ.update(HOS_SUPERVISOR_POLICY="auto-failover", HOS_SUPERVISOR_PROJECT=PROJECT,
                      HOS_MCP_DELEGATION_WORKTREE=str(checkout), HC_DRAFT_MS="0", TERM="xterm-256color")
    for mode in ("AUTOUPDATE", "MODELS_FETCH", "FREE_MODELS", "PROJECT_CONFIG", "CLAUDE_CODE"):
        os.environ["OPENCODE_DISABLE_" + mode] = "1"
    with Path(os.environ["HOS_HOST_ENV"]).open("a") as stream:
        stream.write(f"HOS_FAILOVER_NPU_PROFILE=light\nHOS_MCP_PI_PACKAGE={PACKAGE}\n")
    (repo.parent / "bin/opencode").symlink_to("/fixture/opencode")
    require(run("/fixture/opencode", "--version").stdout.strip() == "opencode v2.5.1", "expected native OpenCode 2.5.1")
    config = json.loads(Path("/candidate/lib/context/managed-chat-opencode.json").read_bytes())
    config["small_model"] = "hos-npu/fixture-title"
    config["providers"]["hos-npu"]["models"]["fixture-title"] = {
        "modelID": TITLE, "name": "Private title", "limit": {"context": 4096, "output": 64},
    }
    for directory in (Path(os.environ["XDG_CONFIG_HOME"]) / "opencode", hos.CONFIG / "opencode-v2/opencode"):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        (directory / "opencode.json").write_bytes(encoded(config))
    scope = Scope(hos, host, repo, checkout)
    scope.launcher = runpy.run_path("/candidate/lib/hos-activate")
    host.native_scope, host.effort = scope, "medium"
    scope.controller("init", "--holder", CLOUD)
    scope.controller("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "private-native-pi")
    with ThreadingHTTPServer(("127.0.0.1", 18091), NpuScript) as server:
        server.scope = scope
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            result = scope.exercise()
        finally:
            server.shutdown()
            thread.join(2)
        require(not thread.is_alive() and not host.errors, "private NPU script failed cleanup")
    return result
