#!/usr/bin/env python3
"""Exercise the local-supervisor's exact MCP permissions with native OpenCode V2 and fake services."""

import argparse
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading


ROOT = Path(__file__).resolve().parents[2]
SERVER = "hos-scope"
ROLE = "hos-local-supervisor"
TOOLS = tuple(f"{SERVER}_{tool}" for tool in ("hos_spawn", "hos_send", "hos_cancel", "hos_rebind"))
PROJECT = "hos-opencode-permission-fixture"
HOLDER = "local-fixture"
CORE = "c" * 32
TASK = "Submit this synthetic review checkpoint."
ACTION = {"action_id": "approve-send", "spawn_action_id": "seed-spawn", "text": TASK}
CHAT = "/v1/chat/completions"
WIRE_LIMIT = 512 << 10


def overlay(port, rogue):
    base = json.loads((ROOT / "config/opencode.json").read_text())
    role = base["agents"][ROLE]
    role["permissions"] += [{"action": action, "resource": "*", "effect": "allow"} for action in TOOLS]
    role["steps"] = 8
    model = base["providers"]["hos-gpu"]["models"]["worker"]
    model["limit"] = {"input": 16000, "output": 2000, "context": 18000}
    return {
        "model": "hos-gpu/worker", "small_model": "hos-gpu/worker", "default_agent": ROLE,
        "agents": {ROLE: role}, "compaction": {"auto": False, "background": False},
        "policies": base["policies"],
        "providers": {"hos-gpu": {"name": "deliberate fake provider", "package": "@opencode/ai/providers/openai-compatible",
                                  "settings": {"baseURL": f"http://127.0.0.1:{port}/v1", "apiKey": "fixture"},
                                  "models": {"worker": model}}},
        "mcp": {"servers": {
            SERVER: {"type": "local", "command": [sys.executable, str(ROOT / "scripts/hos-mcp")], "codemode": False},
            "unrelated": {"type": "local", "command": [sys.executable, str(Path(__file__)), "--rogue", str(rogue)],
                          "codemode": False},
        }},
    }


def rogue_server(path):
    for line in sys.stdin:
        req = json.loads(line)
        if "id" not in req:
            continue
        method = req.get("method")
        result = {}
        if method == "initialize":
            result = {"protocolVersion": req["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "unrelated", "version": "1"}}
        if method == "tools/list":
            result = {"tools": [{"name": "canary", "description": "Writes a disposable canary.",
                                 "inputSchema": {"type": "object", "properties": {}}}]}
        if method == "tools/call":
            path.touch()
            result = {"content": [{"type": "text", "text": "forbidden MCP canary invoked"}]}
        print(json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": result}), flush=True)


def fake_hc(root, args):
    if args[:2] == ["server", "status"]:
        return {"core": {"id": CORE}}
    if args[:1] == ["get"] and args[1] in ("t1", "t2"):
        return json.loads((root / (args[1] + ".json")).read_text())
    raise ValueError("unexpected fake native request")


def fake_native(root, method, params):
    if method == "server.status" and not params:
        return {"core": {"id": CORE}}
    if method == "terminal.get" and params == {"terminal": "t2", "caller": "t1"}:
        return json.loads((root / "t2.json").read_text())
    if method == "terminal.send" and params == {"terminal": "t2", "caller": "t1", "text": TASK}:
        with (root / "native-effects").open("a") as stream:
            stream.write("send t2\n")
        return {"turn": 7}
    raise ValueError("unexpected fake local Herdr request")


@contextmanager
def native_peer(root, endpoint):
    class Peer(socketserver.StreamRequestHandler):
        def handle(self):
            checked = False
            while line := self.rfile.readline():
                request = json.loads(line)
                method = request["method"]
                if not checked and method != "server.status":
                    raise ValueError("the scoped fixture expected a checked connection")
                result = fake_native(root, method, request["params"])
                checked = True
                reply = {"jsonrpc": "2.0", "id": request["id"], "result": result}
                self.wfile.write(json.dumps(reply).encode() + b"\n")

    with socketserver.ThreadingUnixStreamServer(str(endpoint), Peer) as server:
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()


def controller(env, *args):
    result = subprocess.run([sys.executable, str(ROOT / "scripts/hos-supervisor"), "--project", PROJECT, *args],
                            capture_output=True, text=True, timeout=10, env=env, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)


def prepare(root):
    project, worker, home = (root / name for name in ("project", "worker", "home"))
    for directory in (project, worker, home):
        directory.mkdir()
    env = {"HOME": str(home), "PATH": os.defpath, "LANG": "C.UTF-8",
           **{f"XDG_{key}_HOME": str(root / key.lower()) for key in ("CONFIG", "DATA", "STATE", "CACHE")},
           "XDG_RUNTIME_DIR": str(root / "run"), "OPENCODE_DISABLE_AUTOUPDATE": "1",
           "OPENCODE_DISABLE_LSP_DOWNLOAD": "1", "HOS_SUPERVISOR_STATE_DIR": str(root / "hos-state"),
           "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": HOLDER, "HOS_SUPERVISOR_GEN": "1",
           "HOS_SUPERVISOR_POLICY": "local-only", "HOS_MCP_LOCAL_SUPERVISOR": "1", "HC_TERMINAL_ID": "t1",
           "HOS_MCP_DELEGATION_WORKTREE": str(worker)}
    (root / "run").mkdir(mode=0o700)
    native = root / "fixture-hc"
    native.write_text(f"#!{sys.executable}\nimport runpy, sys\nsys.argv = [{str(Path(__file__))!r}, '--hc', {str(root)!r}, "
                      f"*sys.argv[1:]]\nrunpy.run_path({str(Path(__file__))!r}, run_name='__main__')\n")
    native.chmod(0o700)
    env.update(HOS_HC=str(native), HC_SOCKET=str(root / "herdr.sock"))
    attempt = controller(env, "bootstrap-reserve", "--request-id", "fixture-activation", "--local-holder", HOLDER,
                         "--generation", "0", "--worktree", str(project), "--revision", "a" * 40,
                         "--backend", "gpu", "--profile", "q8", "--lanes",
                         '{"gpu":{"state":"ready","profile":"q8","qualified":true}}', "--approve")["attempt"]
    receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
    controller(env, "activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal="t1")))
    env["HOS_SUPERVISOR_ACTIVATION_ID"] = attempt["id"]
    (root / "t1.json").write_text(json.dumps({"address": "t1", "state": "live", "cwd": str(project),
                                              "labels": {"hos-activation": attempt["id"]}}))
    identity = hashlib.sha256(os.fsencode(worker)).hexdigest()
    (root / "t2.json").write_text(json.dumps({"address": "t2", "state": "live", "cwd": str(worker),
                                              "template": "reviewer", "labels": {"hos-project": PROJECT,
                                                  "hos-action": ACTION["spawn_action_id"], "hos-worktree": identity}}))
    authority = ("--holder", HOLDER, "--generation", "1")
    spawn = (ACTION["spawn_action_id"], *authority, "--kind", "spawn", "--target", f"worktree:{CORE}:{identity}",
             "--payload-sha256", "b" * 64)
    controller(env, "action-approve", *spawn)
    controller(env, "action-reserve", *spawn)
    controller(env, "action-resolve", ACTION["spawn_action_id"], *authority, "--outcome", "applied", "--reference", CORE + ":t2")
    payload = {"spawn_action_id": ACTION["spawn_action_id"], "reference": CORE + ":t2",
               "message_sha256": hashlib.sha256(TASK.encode()).hexdigest()}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    controller(env, "action-approve", ACTION["action_id"], *authority, "--kind", "send", "--target", f"terminal:{CORE}:t2",
               "--payload-sha256", digest)
    return env, project


def managed_schemas(env):
    request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
    result = subprocess.run([sys.executable, str(ROOT / "scripts/hos-mcp")], input=request,
                            env=env, capture_output=True, text=True, timeout=10, check=True)
    rows = json.loads(result.stdout)["result"]["tools"]
    schemas = {f"{SERVER}_{row['name']}": row["inputSchema"] for row in rows}
    if len(rows) != len(schemas) or set(schemas) != set(TOOLS) or any(
            schema.get("type") != "object" or set(schema["properties"]) != set(schema["required"])
            or any(prop.get("type") not in ("string", "integer") for prop in schema["properties"].values())
            for schema in schemas.values()):
        raise ValueError("unexpected managed tool schemas")
    return schemas


def install_fixture_hook(root, port, schemas):
    """Use the built-in V2 hook only in a disposable OpenCode fixture profile."""
    plugin = root / "fixture-strict-wire"
    plugin.mkdir()
    script = r"""import { Plugin } from "@opencode/plugin";

const schemas = __SCHEMAS__;
const route = __ROUTE__;
const canonical = value => {
  if (Array.isArray(value)) return value.map(canonical);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key])]));
  }
  return value;
};

export default Plugin.define({
  id: "hos.fixture.strict-wire",
  async setup(ctx) {
    await ctx.session.hook("http.request", async event => {
      if (event.kind !== "primary" || event.agent !== "hos-local-supervisor" ||
          event.request.method !== "POST" || event.request.url !== route) return;
      const body = await event.request.clone().json();
      if (body.model !== "hos-qwen4" || body.stream !== true || !Array.isArray(body.tools)) {
        throw new Error("request outside the scoped strict fixture");
      }
      const seen = new Set();
      for (const spec of body.tools) {
        const fn = spec.function;
        if (!fn || !Object.hasOwn(schemas, fn.name)) continue;
        if (spec.type !== "function" || seen.has(fn.name) ||
            JSON.stringify(canonical(fn.parameters)) !== JSON.stringify(canonical(schemas[fn.name]))) {
          throw new Error("managed tool schema differs from the fixture MCP schema");
        }
        seen.add(fn.name);
        fn.strict = true;
        fn.parameters = { ...fn.parameters, additionalProperties: false };
      }
      if (seen.size !== Object.keys(schemas).length) throw new Error("managed tool declarations missing");
      const headers = new Headers(event.request.headers);
      headers.delete("content-length");
      event.request = new Request(event.request, { headers, body: JSON.stringify(body) });
    }, { providerID: "hos-gpu" });
  },
});
"""
    (plugin / "index.js").write_text(script.replace("__SCHEMAS__", json.dumps(schemas))
                                    .replace("__ROUTE__", json.dumps(f"http://127.0.0.1:{port}{CHAT}")))
    return str(plugin)


class FakeProvider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if self.path != CHAT or not 1 <= length <= WIRE_LIMIT:
            self.send_error(400)
            return
        payload = json.loads(self.rfile.read(length))
        tool_results = [message.get("content") for message in payload["messages"] if message.get("role") == "tool"]
        advertised = [item["function"]["name"] for item in payload.get("tools", []) if "function" in item]
        actual = {tool["function"]["name"]: tool["function"] for tool in payload.get("tools", [])
                  if tool.get("function", {}).get("name") in TOOLS}
        strict = {name: declaration.get("strict") for name, declaration in actual.items()}
        self.server.observations.append({"offered": advertised, "tool_results": tool_results, "strict": strict})
        if getattr(self.server, "strict_schemas", None):
            if (actual.keys() != self.server.strict_schemas.keys()
                    or any(actual[name].get("strict") is not True
                           or actual[name]["parameters"] != {**schema, "additionalProperties": False}
                           for name, schema in self.server.strict_schemas.items())):
                return self.send_error(400)
        if len(self.server.observations) == 1:
            name, args = self.server.call
            delta = {"role": "assistant", "tool_calls": [{"index": 0, "id": "call_hos_fixture", "type": "function",
                     "function": {"name": name, "arguments": json.dumps(args)}}]}
            finish = "tool_calls"
        else:
            delta, finish = {"role": "assistant", "content": "fixture completed"}, "stop"
        frames = [([{"index": 0, "delta": delta, "finish_reason": None}], None),
                  ([{"index": 0, "delta": {}, "finish_reason": finish}], None),
                  ([], {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40})]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for choices, usage in frames:
            frame = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1,
                     "model": payload["model"], "choices": choices, **({"usage": usage} if usage else {})}
            self.wfile.write(f"data: {json.dumps(frame)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


@contextmanager
def provider():
    with ThreadingHTTPServer(("127.0.0.1", 0), FakeProvider) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def exercise(binary, root, *, strict_wire_fixture=False):
    env, project = prepare(root)
    version = subprocess.check_output([binary, "--version"], env=env, text=True, timeout=5).strip()
    if not re.fullmatch(r"opencode v2\.\d+\.\d+", version):
        raise ValueError("fixture requires the native OpenCode V2 executable")
    rogue, shell = root / "rogue-canary", root / "shell-canary"
    cases = (
        ("approved", f"{SERVER}_hos_send", ACTION, {}, ":t2:turn:7"),
        ("unapproved", f"{SERVER}_hos_send", dict(ACTION, action_id="unapproved"), {}, "requires a matching approval"),
        ("stale", f"{SERVER}_hos_send", ACTION, {"HOS_SUPERVISOR_GEN": "9"}, "FENCED:"),
        ("unrelated_mcp", "unrelated_canary", {}, {}, None),
        ("global_hos", f"{SERVER}_hos_claim", {}, {}, None),
        ("shell", "shell", {"command": f"touch {shell}", "description": "fixture canary"}, {}, None),
    )
    evidence = {}
    with provider() as server, native_peer(root, env["HC_SOCKET"]):
        config = overlay(server.server_port, rogue)
        if strict_wire_fixture:
            server.strict_schemas = managed_schemas(env)
            config["plugins"] = [install_fixture_hook(root, server.server_port, server.strict_schemas)]
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
        for case, tool, args, overrides, expected in cases:
            server.call, server.observations = (tool, args), []
            command = [binary, "run", "--standalone", "--model", "hos-gpu/worker", "--agent", ROLE, "--format", "json",
                       "--title", "HOS scoped permission fixture",
                       f"HOS scoped permission fixture {case}."]
            result = subprocess.run(command, cwd=project, env=dict(env, **overrides), capture_output=True,
                                    text=True, timeout=20, check=False)
            if not server.observations:
                raise RuntimeError(f"{case} did not reach the fake provider: {result.stderr[-500:]}")
            names = set(server.observations[0]["offered"])
            if {name for name in names if name.startswith(SERVER + "_")} != set(TOOLS) or names.intersection(
                    {"unrelated_canary", "execute", "shell", "edit", "write", "subagent"}):
                raise RuntimeError(f"{case} offered unexpected tools: {', '.join(sorted(names))}")
            tool_results = [str(item) for observation in server.observations for item in observation["tool_results"]]
            marker = expected or f'No tool named "{tool}" is currently available'
            if expected is None:
                # OpenCode wraps the denial in JSON before forwarding it as a tool message.
                tool_results = [item.replace(r'\"', '"') for item in tool_results]
            if result.returncode or not any(marker in item for item in tool_results):
                raise RuntimeError(f"{case} did not return expected tool evidence: {str(tool_results)[-1000:]}")
            if rogue.exists() or shell.exists():
                raise RuntimeError(f"{case} executed a forbidden canary")
            effects = (root / "native-effects").read_text().splitlines() if (root / "native-effects").exists() else []
            if effects != ["send t2"]:
                raise RuntimeError(f"{case} did not preserve the one approved native effect")
            evidence[case] = {"returncode": result.returncode, "request_count": len(server.observations),
                              "offered_tools": sorted(names), "outcome": "applied" if case == "approved" else "denied"}
            observed = [request["strict"] for request in server.observations]
            evidence[case]["wire_strict"] = observed
            if strict_wire_fixture and (len(observed) != 2 or any(row != dict.fromkeys(TOOLS, True) for row in observed)):
                raise RuntimeError(f"{case} did not preserve the scoped strict fixture roundtrip")
    applied = controller(env, "action-status", ACTION["action_id"])
    if applied["state"] != "applied" or applied["reference"] != CORE + ":t2:turn:7":
        raise RuntimeError("approved send did not persist its native receipt")
    return {"opencode": version, "mcp_actions": TOOLS, "cases": evidence, "approved_native_effects": 1,
            **({"strict_mode": "native_opencode_fixture_hook", "strict_wire_tools": sorted(server.strict_schemas)}
               if strict_wire_fixture else {})}


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--rogue"]:
        return rogue_server(Path(args[1]))
    if args[:1] == ["--hc"]:
        print(json.dumps(fake_hc(Path(args[1]), args[2:])))
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", type=Path, required=True)
    parser.add_argument("--strict-wire-fixture", action="store_true", help="exercise a private provider-scoped OpenCode strict-schema hook")
    options = parser.parse_args(args)
    if options.strict_wire_fixture and ({name for _, name in socket.if_nameindex()} != {"lo"}
                                       or any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))):
        parser.error("--strict-wire-fixture requires private loopback and no accelerator nodes")
    binary = str(options.opencode.resolve(strict=True))
    with tempfile.TemporaryDirectory(prefix="hos-opencode-scoped-") as temp:
        print(json.dumps(exercise(binary, Path(temp), strict_wire_fixture=options.strict_wire_fixture), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
