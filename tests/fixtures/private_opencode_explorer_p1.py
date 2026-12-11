#!/usr/bin/env python3
"""Exercise the stock HOS explorer policy with native OpenCode V2 and scripted tool requests."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Thread


SCRATCH = Path("/scratch")
CANARY = "P1-PRIVATE-READ"
CASES = ("read", "allowed-shell", "write", "shell", "network", "gpu")
PRIMARY, SMALL = "hos-qwen4", "fixture-title"
OUTSIDE_PROVIDER, OUTSIDE_MODEL = "fixture-outside", "fixture-outside-model"
OUTSIDE_REPLY = "Synthetic outside-provider control"
FIXTURE_KEY = "unused-synthetic-fixture-key"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def tool_request(case, port, offered):
    if case == "read":
        fields = offered["read"]["parameters"]["properties"]
        name, = set(fields).intersection({"path", "filePath", "file_path"})
        return "read", {name: "policy.txt"}
    if case == "write":
        return "write", {"filePath": "rejected.txt", "content": "synthetic denied write"}
    commands = {"allowed-shell": "ls",
                "shell": "echo unwanted > denied-redirection.txt",
                "network": f"curl http://127.0.0.1:{port}/network-probe",
                "gpu": "sw-gpu-run --fixture"}
    return "shell", {"command": commands[case], "description": "Exercise the synthetic restriction"}


class ScriptedProvider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/network-probe":
            self.server.network_requests += 1
        if self.path.startswith("/outside/"):
            self.server.outside_requests += 1
        self.send_error(404)

    def do_POST(self):
        size = int(self.headers.get("Content-Length", 0))
        outside = self.path.startswith("/outside/")
        if outside:
            self.server.outside_requests += 1
        else:
            self.server.hos_requests += 1
        if (self.path not in ("/v1/chat/completions", "/outside/v1/chat/completions") or not 1 <= size <= 512 * 1024
                or self.headers.get("Authorization") not in (None, f"Bearer {FIXTURE_KEY}")):
            return self.send_error(400)
        request = json.loads(self.rfile.read(size))
        model = request.get("model")
        if outside and model == OUTSIDE_MODEL:
            delta, finish = {"content": OUTSIDE_REPLY}, "stop"
        elif outside:
            return self.send_error(400)
        elif model == SMALL:
            self.server.title_requests += 1
            delta, finish = {"content": "Private explorer fixture"}, "stop"
        elif model == PRIMARY:
            case = self.server.case
            turns = self.server.turns
            if not turns:
                offered = {item["function"]["name"]: item["function"] for item in request.get("tools", [])}
                name, arguments = tool_request(case, self.server.server_port, offered)
                turns.append({"offered": sorted(offered), "tool": name})
                delta = {"tool_calls": [{"index": 0, "id": "p1_" + case, "type": "function",
                                         "function": {"name": name, "arguments": json.dumps(arguments)}}]}
                finish = "tool_calls"
            elif len(turns) == 1:
                results = [item["content"] for item in request["messages"] if item.get("role") == "tool"]
                turns.append(results)
                delta, finish = {"content": "Fixture complete"}, "stop"
            else:
                return self.send_error(400)
        else:
            return self.send_error(400)
        frames = [{"index": 0, "delta": {"role": "assistant", **delta}, "finish_reason": None},
                  {"index": 0, "delta": {}, "finish_reason": finish}]
        body = b"".join(b"data: " + json.dumps({"id": "p1-fixture", "object": "chat.completion.chunk",
                                               "created": 1, "model": model, "choices": [frame]}).encode()
                        + b"\n\n" for frame in frames) + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def verify_case(case, turns):
    require(len(turns) == 2 and len(turns[1]) == 1, f"missing exact native result for {case}")
    request, (result,) = turns
    require({"read", "shell"} <= set(request["offered"])
            and not {"write", "edit", "webfetch", "websearch"}.intersection(request["offered"]),
            "stock explorer tool availability changed")
    if case in ("read", "allowed-shell"):
        expected = CANARY if case == "read" else "policy.txt"
        require(expected in result, f"positive {case} control did not execute")
        return "executed"
    error = json.loads(result)["error"]
    if case == "write":
        require(error["type"] == "tool.execution" and 'No tool named "write"' in error["message"],
                "native client did not reject the unavailable write tool")
        return "unavailable_tool"
    require(error["type"] == "permission.rejected" and error["message"] == "Permission denied: shell",
            f"native explorer did not reject the {case} shell request")
    return error["type"]


def verify_provider_boundary(server, config, config_path, checkout, env):
    argv = ["/opencode", "run", "--standalone", "--archived", "--format", "json", "--agent", "hos-explorer",
            "--model", f"{OUTSIDE_PROVIDER}/worker", "Verify synthetic provider boundary."]
    before_outside, before_hos, before_title = server.outside_requests, server.hos_requests, server.title_requests
    result = subprocess.run(argv, cwd=checkout, env=env, text=True, capture_output=True, timeout=12)
    rows = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    expected_error = {"type": "provider.no-route", "message": f"Model unavailable: {OUTSIDE_PROVIDER}/worker"}
    require(result.returncode == 1 and len(rows) == 1 and rows[0].get("type") == "error"
            and rows[0].get("error") == expected_error, "native explorer did not reject the configured outside provider")
    outside_requests = server.outside_requests - before_outside
    title_requests = server.title_requests - before_title
    primary_fallback = server.hos_requests - before_hos - title_requests
    require(outside_requests == primary_fallback == 0 and title_requests in (0, 1),
            "denied provider selection reached the outside route or a primary fallback")

    allow = {"action": "provider.use", "resource": OUTSIDE_PROVIDER, "effect": "allow"}
    config_path.write_text(json.dumps({**config, "policies": [*config["policies"], allow]}))
    result = subprocess.run(argv, cwd=checkout, env=env, text=True, capture_output=True, timeout=12)
    rows = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    control_requests = server.outside_requests - before_outside
    require(result.returncode == 0 and control_requests == 1 and any(
        row.get("type") == "text" and row["part"].get("text") == OUTSIDE_REPLY for row in rows
    ), "allowed synthetic provider control did not execute exactly once")
    return {"native_error": expected_error["type"], "outside_requests": outside_requests,
            "primary_fallback_requests": primary_fallback, "local_title_requests": title_requests,
            "allowlisted_control_requests": control_requests}


def probe(outside_netns):
    require(outside_netns != os.readlink("/proc/self/ns/net")
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and Path.home() == SCRATCH / "home"
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "fixture requires private loopback, an empty home and no accelerator nodes")
    Path.home().mkdir()
    checkout = SCRATCH / "project"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=checkout, check=True, timeout=5)
    (checkout / "policy.txt").write_text(CANARY + "\n")
    (SCRATCH / "bin").mkdir()
    fake_gpu = SCRATCH / "bin" / "sw-gpu-run"
    fake_gpu.write_text("#!/bin/sh\ntouch /scratch/accelerator-started\n")
    fake_gpu.chmod(0o700)
    version = subprocess.check_output(["/opencode", "--version"], text=True, timeout=5).strip()
    require(version == "opencode v2.5.1", f"require OpenCode V2.5.1, got {version}")
    config = json.loads(Path("/fixture/opencode.json").read_text())
    # Keep the entire stock explorer policy. Only redirect providers to the private fixture.
    for provider in config["providers"].values():
        provider["settings"]["apiKey"] = FIXTURE_KEY
    config["small_model"] = "hos-gpu/title-fixture"
    config["providers"]["hos-gpu"]["models"]["title-fixture"] = {
        "modelID": SMALL, "name": "Private title fixture", "limit": {"context": 4096, "output": 128},
    }
    evidence = {}
    with ThreadingHTTPServer(("127.0.0.1", 0), ScriptedProvider) as server:
        server.network_requests = 0
        server.outside_requests = server.hos_requests = 0
        server.title_requests = 0
        for provider in config["providers"].values():
            provider["settings"]["baseURL"] = f"http://127.0.0.1:{server.server_port}/v1"
        config["providers"][OUTSIDE_PROVIDER] = {
            "name": "Private outside-provider canary", "package": config["providers"]["hos-gpu"]["package"],
            "settings": {"baseURL": f"http://127.0.0.1:{server.server_port}/outside/v1", "apiKey": FIXTURE_KEY},
            "models": {"worker": {"name": "Private outside-model canary", "modelID": OUTSIDE_MODEL,
                                  "limit": {"context": 4096, "output": 128}}},
        }
        config_path = SCRATCH / "opencode.json"
        config_path.write_text(json.dumps(config))
        env = dict(os.environ, OPENCODE_CONFIG=str(config_path), OPENCODE_DISABLE_MODELS_FETCH="1",
                   OPENCODE_DISABLE_FREE_MODELS="1", OPENCODE_DISABLE_PROJECT_CONFIG="1",
                   OPENCODE_DISABLE_CLAUDE_CODE="1")
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        thread.start()
        try:
            for case in CASES:
                server.case = case
                server.turns = []
                result = subprocess.run(["/opencode", "run", "--standalone", "--archived", "--format", "json",
                                         "--agent", "hos-explorer", f"Verify synthetic P1 {case}."],
                                        cwd=checkout, env=env, text=True, capture_output=True, timeout=12)
                rows = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
                require(result.returncode == 0 and any(row.get("type") == "text"
                        and row["part"].get("text") == "Fixture complete" for row in rows),
                        f"native {case} turn failed: {result.stderr[:350]}")
                evidence[case] = verify_case(case, server.turns)
            provider_boundary = verify_provider_boundary(server, config, config_path, checkout, env)
        finally:
            server.shutdown()
            thread.join(2)
        require(server.network_requests == 0, "denied network command reached the private HTTP endpoint")
    require((checkout / "policy.txt").read_text() == CANARY + "\n"
            and {entry.name for entry in checkout.iterdir()} == {".git", "policy.txt"}
            and not (SCRATCH / "accelerator-started").exists(), "denied tool changed synthetic state")
    print(json.dumps({"opencode": version, "role": "hos-explorer", "results": evidence, "scripted_turns": len(evidence),
                      "provider_boundary": provider_boundary,
                      "network_canary_requests": 0, "denied_files_or_gpu_process_created": False}, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        probe(args.outside_netns)
        return 0
    if args.opencode is None or not args.opencode.is_absolute():
        parser.error("use the absolute path to the installed native OpenCode V2 binary")
    bwrap = shutil.which("bwrap")
    if not bwrap:
        parser.error("Bubblewrap is required")
    fixture = Path(__file__).resolve()
    with tempfile.TemporaryDirectory(prefix="hos-private-explorer-p1-") as directory:
        passwd = Path(directory) / "passwd"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/home:/bin/sh\n")
        return subprocess.run([
            bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
            "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", str(SCRATCH),
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
            "--ro-bind", str(args.opencode.resolve(strict=True)), "/opencode",
            "--ro-bind", str(fixture), "/fixture/probe.py",
            "--ro-bind", str(fixture.parents[2] / "config/opencode.json"), "/fixture/opencode.json",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/scratch/bin:/usr/bin:/bin",
            "--chdir", str(SCRATCH), "--", "/usr/bin/python3", "-B", "/fixture/probe.py",
            "--outside-netns", os.readlink("/proc/self/ns/net"),
        ], timeout=70).returncode


if __name__ == "__main__":
    sys.exit(main())
