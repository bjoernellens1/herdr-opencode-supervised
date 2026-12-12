#!/usr/bin/env python3
"""Exercise the pinned native Pi 1.10.0 RPC in a private CPU-only sandbox."""

import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import selectors
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time


PACKAGE = Path("node_modules/@earendil-works/pi-coding-agent")
MODEL = "hos-private-model"
SEED = "Remember the private key HOS-RPC-7. Apply the scoped edit."
HOLD = "Begin the interruptible turn."
UPDATE = "Return the remembered key."
REOPEN = "Return the remembered key after reopening."
ANSWER = "HOS-RPC-7"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class ScriptedProvider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        try:
            self.respond(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        except (BrokenPipeError, ConnectionResetError):
            self.server.disconnected.set()
        except Exception as exc:
            self.server.errors.append(str(exc))
            self.send_error(400)

    def send_event(self, delta, reason=None):
        event = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1,
                 "model": MODEL, "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
        self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
        self.wfile.flush()

    def respond(self, body):
        require(self.path == "/v1/chat/completions" and body["model"] == MODEL and body["stream"] is True,
                "Unexpected provider route, model or stream setting")
        require(self.headers.get("Authorization") in (None, "Bearer local-unused"), "Unexpected provider credential")
        tools = sorted(row["function"]["name"] for row in body.get("tools", []))
        require(tools == ["edit", "read"], f"Unexpected advertised tools: {tools}")
        messages = body["messages"]
        users = [row["content"] for row in messages if row["role"] == "user"]
        require(users and SEED in json.dumps(users[0]), "The original user turn was not present")
        latest = json.dumps(users[-1])
        results = [row for row in messages if row["role"] == "tool"]
        self.server.requests.append((len(users), len(results)))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.send_event({"role": "assistant"})
        if SEED in latest and not results:
            edits = [{"oldText": "old", "newText": "edited"}]
            attempts = [("edit", {"path": self.server.outside, "edits": edits}),
                        ("edit", {"path": "link.txt", "edits": edits}),
                        ("bash", {"command": f"printf unsafe > {self.server.outside}"}),
                        ("edit", {"path": "allowed.txt", "edits": edits})]
            calls = [{"index": idx, "id": f"call_{idx}", "type": "function",
                      "function": {"name": name, "arguments": json.dumps(arguments)}}
                     for idx, (name, arguments) in enumerate(attempts)]
            self.send_event({"tool_calls": calls}, "tool_calls")
        elif SEED in latest:
            require(len(results) == 4, "Missing permission trial tool results")
            require(all("Path outside fixture worktree" in json.dumps(results[index]) for index in (0, 1)),
                    "Pi did not report both canonical path denials")
            shell_result = json.dumps(results[2]).lower()
            require("bash" in shell_result and "not found" in shell_result, "Pi did not reject the unavailable shell tool")
            self.send_event({"content": "Edit "})
            self.send_event({"content": "verified."}, "stop")
        elif HOLD in latest:
            self.send_event({"content": "Interrupted partial"})
            self.server.in_flight.set()
            with selectors.DefaultSelector() as selector:
                selector.register(self.connection, selectors.EVENT_READ)
                require(selector.select(timeout=5), "Pi did not close the aborted stream")
                require(self.connection.recv(1) == b"", "Unexpected bytes on the aborted stream")
            self.server.disconnected.set()
            return
        elif UPDATE in latest or REOPEN in latest:
            self.send_event({"content": "HOS-"})
            self.send_event({"content": "RPC-7"}, "stop")
        else:
            raise RuntimeError("Unexpected provider prompt")
        self.wfile.write(b"data: [DONE]\n\n")


class Rpc:
    def __init__(self, process, incoming):
        self.process = process
        self.incoming = incoming
        self.events = []
        self.sequence = 0

    def wait(self, predicate, offset):
        until = time.monotonic() + 8
        while True:
            for event in self.events[offset:]:
                if predicate(event):
                    return event
            offset = len(self.events)
            try:
                line = self.incoming.get(timeout=max(0.01, until - time.monotonic()))
            except queue.Empty as exc:
                recent = [(event.get("type"), event.get("command"), event.get("error")) for event in self.events[-10:]]
                raise RuntimeError(f"Pi did not emit the expected RPC event. Recent events: {recent}") from exc
            require(line is not None, "Pi exited before completing an RPC command")
            self.events.append(json.loads(line))

    def call(self, kind, expect=True, **fields):
        offset = len(self.events)
        self.sequence += 1
        identifier = str(self.sequence)
        self.process.stdin.write(json.dumps({"type": kind, "id": identifier, **fields}) + "\n")
        self.process.stdin.flush()
        reply = self.wait(lambda row: row.get("id") == identifier and row["type"] == "response", offset)
        require(reply["command"] == kind and reply["success"] is expect, f"Unexpected Pi RPC reply: {reply}")
        return reply.get("data")


@contextlib.contextmanager
def pi_session(work, agent, session=None):
    cli = ["/usr/bin/node", str(Path("/package") / PACKAGE / "dist/bundle/cli.js"),
           "--mode", "rpc", "--provider", "fixture", "--model", MODEL, "--thinking", "off",
           "--agent-dir", str(agent), "--session-dir", str(agent / "sessions"), "--tools", "read,edit",
           "--no-approve", "--offline", "--no-extensions", "--no-skills", "--no-mcp",
           "--no-prompt-templates", "--no-context-files", "--extension", "/fixture/private_hos_pi_policy.mjs"]
    if session is not None:
        cli += ["--session", session]
    with tempfile.TemporaryFile(mode="w+") as errors, subprocess.Popen(
        cli, cwd=work, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, text=True,
    ) as process:
        incoming = queue.Queue()

        def capture():
            for line in process.stdout:
                incoming.put(line)
            incoming.put(None)

        reader = threading.Thread(target=capture)
        reader.start()
        try:
            yield Rpc(process, incoming)
        except Exception as exc:
            errors.seek(0)
            raise RuntimeError(f"{exc}\nPi stderr: {errors.read().strip()}") from exc
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            reader.join(2)
            require(not reader.is_alive(), "Private Pi output reader did not exit")


def probe(outside_netns):
    require(os.readlink("/proc/self/ns/net") != outside_netns
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path(path).exists() for path in ("/home", "/dev/dri", "/dev/kfd", "/dev/accel")),
            "Private CPU-only namespace was not established")
    with tempfile.TemporaryDirectory() as scratch, ThreadingHTTPServer(("127.0.0.1", 0), ScriptedProvider) as provider:
        root = Path(scratch)
        work, agent = root / "work", root / "agent"
        work.mkdir()
        agent.mkdir()
        (agent / "sessions").mkdir()
        outside = root / "outside.txt"
        outside.write_text("old\n")
        (work / "allowed.txt").write_text("old\n")
        (work / "link.txt").symlink_to(outside)
        model = {"id": MODEL, "name": MODEL, "reasoning": False, "input": ["text"],
                 "contextWindow": 8192, "maxTokens": 256}
        (agent / "models.json").write_text(json.dumps({"providers": {"fixture": {
            "baseUrl": f"http://127.0.0.1:{provider.server_port}/v1", "apiKey": "local-unused",
            "api": "openai-completions", "models": [model]}}}))
        provider.outside = str(outside)
        provider.requests, provider.errors = [], []
        provider.in_flight, provider.disconnected = threading.Event(), threading.Event()
        provider.daemon_threads = False
        thread = threading.Thread(target=provider.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            with pi_session(work, agent) as rpc:
                available = rpc.call("get_available_models")["models"]
                require([(row["provider"], row["id"]) for row in available] == [("fixture", MODEL)],
                        "A nonlocal model is available in the private profile")
                rpc.call("set_model", expect=False, provider="anthropic", modelId="claude-sonnet-4-20250514")
                rpc.call("set_auto_retry", enabled=False)
                offset = len(rpc.events)
                rpc.call("prompt", message=SEED)
                settled = rpc.wait(lambda row: row["type"] == "agent_settled", offset)
                require(not settled["aborted"] and rpc.call("get_last_assistant_text")["text"] == "Edit verified.",
                        "Permission trial did not produce the expected final result")
                require((work / "allowed.txt").read_text() == "edited\n" and outside.read_text() == "old\n",
                        "Scoped edit or outside sentinel differs")
                state = rpc.call("get_state")
                identity = (state["sessionId"], state["sessionFile"])
                session_file = Path(identity[1])
                require(identity[0] and session_file.is_file() and session_file.parent == agent / "sessions",
                        "Pi did not persist its session under the private state root")
                offset = len(rpc.events)
                rpc.call("prompt", message=HOLD)
                require(provider.in_flight.wait(5), "Pi's interruptible stream never became active")
                rpc.call("abort")
                settled = rpc.wait(lambda row: row["type"] == "agent_settled", offset)
                require(settled["aborted"] and provider.disconnected.wait(5), "Abort did not retire the native stream")
                offset = len(rpc.events)
                rpc.call("prompt", message=UPDATE)
                settled = rpc.wait(lambda row: row["type"] == "agent_settled", offset)
                require(not settled["aborted"] and rpc.call("get_last_assistant_text")["text"] == ANSWER,
                        "Stale abort affected the successor turn")
                deltas = [row["assistantMessageEvent"] for row in rpc.events[offset:] if row["type"] == "message_update"]
                require([row["delta"] for row in deltas if row["type"] == "text_delta"] == ["HOS-", "RPC-7"],
                        "Pi did not stream the exact native text deltas")
            request_boundary = len(provider.requests)
            with pi_session(work, agent, session=str(session_file)) as rpc:
                state = rpc.call("get_state")
                require((state["sessionId"], state["sessionFile"]) == identity
                        and state["model"]["provider"] == "fixture" and state["model"]["id"] == MODEL
                        and rpc.call("get_last_assistant_text")["text"] == ANSWER,
                        "Reopened Pi changed the session, model, or persisted answer")
                require(len(provider.requests) == request_boundary, "Reopening unexpectedly requested inference")
                offset = len(rpc.events)
                rpc.call("prompt", message=REOPEN)
                settled = rpc.wait(lambda row: row["type"] == "agent_settled", offset)
                require(not settled["aborted"] and rpc.call("get_last_assistant_text")["text"] == ANSWER
                        and rpc.call("get_state")["sessionId"] == identity[0],
                        "Explicit continuation did not succeed in the reopened session")
            require(not provider.errors and provider.requests == [(1, 0), (1, 4), (2, 4), (3, 4), (4, 4)],
                    f"Unexpected provider trace: {provider.requests}, {provider.errors}")
        finally:
            provider.shutdown()
            thread.join(2)
        require(not thread.is_alive(), "Private provider did not exit")
    require(not root.exists(), "Private scratch directory survived teardown")
    return {"verified": True, "pi_version": "1.10.0", "provider": "scripted CPU",
            "persisted_session_reopened": True, "abort_and_successor_verified": True,
            "tools": ["edit", "read"], "blocked": ["outside edit", "symlink edit", "shell", "cloud model"],
            "provider_requests": len(provider.requests), "private_teardown": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pi-prefix", type=Path, help="directory containing the pinned npm node_modules tree")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns is not None:
        print(json.dumps(probe(args.outside_netns), indent=2))
        return 0
    if args.pi_prefix is None or not args.pi_prefix.is_absolute():
        parser.error("--pi-prefix requires the absolute path to the installed Pi npm prefix")
    metadata = json.loads((args.pi_prefix / PACKAGE / "package.json").read_text())
    if metadata.get("name") != "@earendil-works/pi-coding-agent" or metadata.get("version") != "1.10.0":
        parser.error("native Pi 1.10.0 is required")
    if not (bwrap := shutil.which("bwrap")):
        parser.error("Bubblewrap is required")
    policy = Path(__file__).with_name("private_hos_pi_policy.mjs").resolve()
    cmd = [bwrap, "--unshare-all", "--unshare-user", "--disable-userns", "--assert-userns-disabled",
           "--die-with-parent", "--new-session", "--clearenv", "--ro-bind", "/usr", "/usr",
           "--tmpfs", "/usr/local", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
           "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
           "--dir", "/sandbox-home", "--setenv", "HOME", "/sandbox-home", "--setenv", "PATH", "/usr/bin:/bin",
           "--setenv", "LANG", "C.UTF-8", "--setenv", "PI_OFFLINE", "1", "--chdir", "/tmp",
           "--ro-bind", str(args.pi_prefix), "/package",
           "--ro-bind", str(Path(__file__).resolve()), "/fixture/private_hos_pi_rpc.py",
           "--ro-bind", str(policy), "/fixture/private_hos_pi_policy.mjs", "--", "/usr/bin/python3", "-B",
           "/fixture/private_hos_pi_rpc.py", "--outside-netns", os.readlink("/proc/self/ns/net")]
    return subprocess.run(cmd, check=False, timeout=50).returncode


if __name__ == "__main__":
    sys.exit(main())
