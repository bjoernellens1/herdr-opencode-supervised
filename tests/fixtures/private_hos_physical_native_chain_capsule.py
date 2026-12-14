#!/usr/bin/env python3
"""Private native chain capsule. The outer runner owns both accelerator relays."""

import argparse
from contextlib import closing, ExitStack
import fcntl
from http.client import HTTPException
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess as sp
import sys
import threading
import time
from types import SimpleNamespace

from native_opencode_readiness import is_prompt, marker_ready
from private_hos_activation import LOCAL, PROJECT, SCRIPTS, StaticGateway, load_launcher, probe
from private_hos_continuation import contains_json_object, scripted_stream
from private_hos_local_gpu_npu_native_replay import OPT_IN, adapter_env, proc_fields
from private_hos_managed_chat import UnixHTTPConnection
from private_hos_native_worker_reports import require
from private_hos_physical_native_worker_report import (ACK as NPU_ACK, MAX_STREAM, MESSAGE, MODEL as NPU_MODEL,
                                                       PROMPT as NPU_PROMPT, matched_tool_call, native_stream_tool)
from private_hos_running_worker_handback import json_bytes, sha, wait_for
from private_hos_scoped_q8_worker import native_export


SOCKETS = {lane: Path(f"/native-chain-{lane}.sock") for lane in ("gpu", "npu")}
ORDINARY_RUNTIME = Path("/ordinary-npu-runtime")
MODELS = {"gpu": "hos-qwen4", "npu": NPU_MODEL}
TITLE_MODEL = "native-chain-title"
GPU_ACK = "The approved native explorer was started."
SPAWN_TOOL = "hos-scope_hos_spawn"
ACTION, NAME = "native-chain-spawn", "native-chain-explorer"
ROUTE = "/v1/chat/completions"


class ChainGateway(StaticGateway):
    def do_GET(self):
        if self.server.lane == "gpu":
            return super().do_GET()
        if self.path != "/v1/models":
            return self.send_error(404)
        body = json_bytes({"object": "list", "data": [{"id": NPU_MODEL, "object": "model"}]})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        state = self.server
        try:
            length = int(self.headers.get("Content-Length", "0"))
            require(self.path == ROUTE and 0 < length <= 512 * 1024
                    and not self.headers.get("Transfer-Encoding"), "unexpected private model route")
            raw = self.rfile.read(length)
            require(len(raw) == length, "incomplete private model request")
            payload = json.loads(raw)
            if state.lane == "npu" and state.trial.ordinary_npu:
                status, content_type, stream = state.trial.ordinary_reply(payload, raw)
            else:
                status, content_type, stream = 200, "text/event-stream", state.trial.reply(state.lane, payload)
            state.posts.append("accepted")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(stream)))
            self.end_headers()
            self.wfile.write(stream)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, HTTPException, AttributeError) as error:
            state.trial.errors.append(f"{state.lane}: {error}")
            self.send_error(400)


class Chain:
    def __init__(self, *, ordinary_npu=False):
        self.ordinary_npu = ordinary_npu
        self.errors = []
        self.lock = threading.Lock()
        self.turns = dict.fromkeys(SOCKETS, 0)
        self.titles = dict.fromkeys(SOCKETS, 0)
        self.intervals, self.call_ids, self.stream_hashes = {}, {}, {}
        self.npu_identity = None

    def prepare(self, _root, checkout, env, gateway, _controller):
        self.checkout = checkout
        self.gpu_gateway = gateway
        gateway.lane, gateway.trial = "gpu", self
        if self.ordinary_npu:
            env["XDG_RUNTIME_DIR"] = str(ORDINARY_RUNTIME)
        with Path(env["HOS_HOST_ENV"]).open("a") as host:
            host.write(f"{OPT_IN}=/opencode\n")
        config = json.loads((SCRIPTS.parent / "config/opencode.json").read_bytes())
        config["small_model"] = "hos-gpu/chain-title"
        config["providers"]["hos-gpu"]["models"]["chain-title"] = {
            "modelID": TITLE_MODEL, "name": "Private chain title", "limit": {"context": 4096, "output": 64},
        }
        directory = Path(env["XDG_CONFIG_HOME"]) / "opencode"
        directory.mkdir(mode=0o700)
        (directory / "opencode.json").write_text(json.dumps(config))

    def core(self):
        return self.native("server", "status", "--json")["core"]["id"]

    def check_parent(self):
        row = self.native("get", self.pin["terminal"], "--json")
        require(self.core() == self.core_id and row["state"] == "live"
                and all(row[key] == self.parent[key] for key in ("pid", "argv", "labels", "cwd", "address"))
                and proc_fields(row["pid"])[19].decode() == self.pin["start"]
                and self.launcher.owns_agent_slot(self.locks, "gpu", row["pid"]), "GPU supervisor identity or lease changed")
        self.controller("check", *self.authority)
        return row

    def applied(self):
        action = self.controller("action-status", ACTION)
        expected = {"id": ACTION, "project": PROJECT, "holder": LOCAL, "generation": self.generation,
                    "kind": "spawn", "state": "applied", "target": self.target, "payload_sha256": self.digest}
        require(action and all(action.get(key) == value for key, value in expected.items())
                and re.fullmatch(rf"{self.core_id}:t[0-9a-z]+", action.get("reference", "")), "wrong applied spawn receipt")
        return action

    def check_child(self):
        self.check_parent()
        address = self.applied()["reference"].split(":")[1]
        row = self.native("get", address, "--json")
        require(row["state"] == "live" and row.get("parent") == self.pin["terminal"] and row["name"] == NAME
                and row["cwd"] == str(self.worker) and row["pid"] != self.parent["pid"]
                and row["labels"] == {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": self.worker_id}
                and self.launcher.owns_agent_slot(self.locks, "npu", row["pid"])
                and not self.launcher.owns_agent_slot(self.locks, "gpu", row["pid"]),
                "the approved child did not own the independent NPU agent lease")
        identity = (row["pid"], proc_fields(row["pid"])[19].decode())
        require(self.npu_identity in (None, identity), "approved NPU terminal process changed")
        self.npu_identity = identity

    def reply(self, lane, payload):
        model = payload.get("model")
        require(payload.get("stream") is True and model in (MODELS[lane], TITLE_MODEL if lane == "gpu" else NPU_MODEL),
                "unexpected request model or streaming flag")
        tool = SPAWN_TOOL if lane == "gpu" else "shell"
        tools = [entry for entry in payload.get("tools", []) if entry["function"]["name"] == tool]
        if not tools:
            require((lane == "gpu" and model == TITLE_MODEL) or (lane == "npu" and not payload.get("tools")),
                    "a routed model turn omitted its expected tool")
            with self.lock:
                require(self.titles[lane] == 0, "unexpected extra title request")
                self.titles[lane] += 1
            return scripted_stream(model, {"content": "Private NPU delegation"}, "stop")
        require(model == MODELS[lane] and len(tools) == 1, "unexpected routed tool schema")
        users = [row["content"] for row in payload["messages"] if row["role"] == "user"]
        results = [row for row in payload["messages"] if row["role"] == "tool"]
        prompt = self.gpu_prompt if lane == "gpu" else NPU_PROMPT
        # OpenCode's interactive submission can add one trailing space after a multiline paste.
        require(len(users) == 1 and (is_prompt(users[0], prompt) or (lane == "gpu" and is_prompt(users[0], prompt + " "))),
                "native trial prompt changed")
        with self.lock:
            turn = self.turns[lane]
            require(turn < 2 and len(results) == turn, "unexpected additional routed turn")
            self.turns[lane] += 1
        if lane == "gpu":
            self.check_parent()
        else:
            self.check_child()
        if results:
            (result,) = results
            require(result.get("tool_call_id") == self.call_ids[lane], "native harness returned a different tool result")
            if lane == "gpu":
                require(contains_json_object(result.get("content"), self.applied()), "parent did not receive the exact spawn receipt")
            else:
                matches = re.findall(r"stored report ([a-f0-9]{32})", json.dumps(result.get("content")))
                require(len(matches) == 1, "child did not return one native durable report receipt")
                self.report_id = matches[0]
            return scripted_stream(model, {"content": GPU_ACK if lane == "gpu" else NPU_ACK}, "stop")
        return self.forward(lane, payload, tools)

    def forward(self, lane, payload, tools):
        if lane == "gpu":
            require(self.controller("action-status", ACTION) == self.approval, "spawn reserved before native tool delivery")
        else:
            require("gpu" in self.intervals, "NPU request preceded verified GPU tool completion")
            payload.pop("reasoning_effort", None)
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        payload.update(tools=tools, temperature=0, max_tokens=2048 if lane == "gpu" else 256)
        started = time.monotonic_ns()
        with closing(UnixHTTPConnection(SOCKETS[lane])) as relay:
            relay.timeout = 225 if lane == "gpu" else 100
            relay.request("POST", ROUTE, json_bytes(payload), {"Content-Type": "application/json"})
            with relay.getresponse() as response:
                require(response.status == 200 and "text/event-stream" in response.getheader("Content-Type", ""),
                        f"reserved {lane} tool relay refused the request (HTTP {response.status})")
                stream = response.read(MAX_STREAM + 1)
        ended = time.monotonic_ns()
        if lane == "gpu":
            identifier, arguments = native_stream_tool(stream, SPAWN_TOOL)
            require(isinstance(arguments, dict) and json_bytes(arguments) == json_bytes(self.spawn),
                    "Q8 tool arguments differ from the operator-approved native spawn")
        else:
            identifier = matched_tool_call(stream, self.worker)
        self.intervals[lane] = [started, ended]
        self.call_ids[lane], self.stream_hashes[lane] = identifier, sha(stream)
        return stream

    def ordinary_reply(self, payload, raw):
        model = payload.get("model")
        require(model == NPU_MODEL and payload.get("stream") is True
                and "gpu" in self.intervals, "ordinary NPU request preceded verified GPU tool completion")
        self.check_child()
        tools = [entry for entry in payload.get("tools") or [] if entry["function"]["name"] == "shell"]
        results = [row for row in payload["messages"] if row["role"] == "tool"]
        with self.lock:
            turn = self.turns["npu"]
            if tools:
                users = [row["content"] for row in payload["messages"] if row["role"] == "user"]
                require(turn < 2 and len(results) == turn and len(users) == 1 and is_prompt(users[0], NPU_PROMPT)
                        and len(tools) == 1,
                        "ordinary OpenCode changed the approved task or tool sequence")
                self.turns["npu"] += 1
            else:
                require(not payload.get("tools") and self.titles["npu"] < 2, "unexpected ordinary auxiliary request")
                self.titles["npu"] += 1
        if tools and turn:
            (result,) = results
            require(result.get("tool_call_id") == self.call_ids["npu"], "ordinary OpenCode returned another tool result")
            self.report_id, = re.findall(r"stored report ([a-f0-9]{32})", json.dumps(result.get("content")))
        started = time.monotonic_ns()
        with closing(UnixHTTPConnection(SOCKETS["npu"])) as relay:
            relay.timeout = 70
            relay.request("POST", ROUTE, raw, {"Content-Type": "application/json"})
            with relay.getresponse() as response:
                status, content_type = response.status, response.getheader("Content-Type", "application/json")
                stream = response.read(MAX_STREAM + 1)
        require(len(stream) <= MAX_STREAM and (status == 200 and stream.rstrip().endswith(b"data: [DONE]")
                or not tools and status == 400), "ordinary NPU returned an invalid completion")
        if tools and turn == 0:
            self.intervals["npu"] = [started, time.monotonic_ns()]
            self.call_ids["npu"], self.stream_hashes["npu"] = matched_tool_call(stream, self.worker), sha(stream)
        return status, content_type, stream

    def run(self, root, worker, env, native, controller, attempt):
        self.worker, self.native, self.controller = worker, native, controller
        self.launcher = load_launcher()
        self.locks = SimpleNamespace(STATE=Path(env["XDG_RUNTIME_DIR"]) / "hos")
        self.generation, self.core_id = attempt["generation"], self.core()
        require((attempt["backend"], attempt["profile"], self.generation) == ("gpu", "q8", 2), "unqualified private parent")
        self.authority = ("--holder", LOCAL, "--generation", str(self.generation))
        self.parent = native("get", attempt["terminal"], "--json")
        self.pin = {"activation_id": attempt["id"], "terminal": self.parent["address"], "pid": self.parent["pid"],
                    "start": proc_fields(self.parent["pid"])[19].decode()}
        adapter_env(root, self.parent, attempt)
        self.check_parent()
        head, common = sp.check_output(["git", "-C", str(worker), "rev-parse", "HEAD", "--path-format=absolute",
                                       "--git-common-dir"], env=env, text=True, timeout=5).splitlines()
        self.spawn = {"action_id": ACTION, "role": "explorer", "name": NAME, "task": NPU_PROMPT,
                      "expected_head": head, "native_report": True}
        self.worker_id = sha(os.fsencode(worker))
        self.target = f"worktree:{self.core_id}:{self.worker_id}"
        payload = {key: self.spawn[key] for key in ("role", "name", "task", "expected_head")}
        payload.update(cwd=str(worker), git_common_dir=common, mode="native-npu-report", opencode="/opencode",
                       profile="light", local_parent=self.pin)
        self.digest = sha(json_bytes(payload))
        self.approval = controller("action-approve", ACTION, *self.authority, "--kind", "spawn", "--target", self.target,
                                   "--payload-sha256", self.digest)
        require(self.approval["state"] == "approved", "expected the exact approval to precede native dispatch")
        self.gpu_prompt = (f"Call exactly one already approved {SPAWN_TOOL} tool with the following JSON arguments. "
                           "Do not inspect files or call other tools.\n" + json_bytes(self.spawn).decode())
        submitted = native("send", "--json", "--if", "idle", "--", self.pin["terminal"], self.gpu_prompt)
        require(submitted.get("started") is True and submitted.get("turn") == 0, "expected one native GPU supervisor turn")

        def finished():
            require(not self.errors, str(self.errors))
            parent = self.check_parent()
            if self.turns != {"gpu": 2, "npu": 2} or not marker_ready(parent):
                return None
            address = self.applied()["reference"].split(":")[1]
            row = native("get", address, "--json")
            return row if row["state"] == "finished" else None

        child = wait_for(finished, "the bounded native delegation chain did not complete", seconds=320)
        action = self.applied()
        text = native("read", child["address"], "--json", "--lines", "1200" if self.ordinary_npu else "140")["text"]
        native_reply = ("".join(text.split()).count('"type":"step_finish"') == 2 if self.ordinary_npu else NPU_ACK in text)
        require(child.get("reason") == "exited" and child.get("exit_code") == 0 and child.get("parent") == self.pin["terminal"]
                and f"{self.core_id}:{child['address']}" == action["reference"]
                and child["cwd"] == str(self.worker) and child["name"] == NAME
                and f"stored report {self.report_id}" in " ".join(text.split()) and native_reply,
                "native child report or final acknowledgement missing")
        self.verify(root, env, action)
        return {"gpu_request_interval_ns": self.intervals["gpu"], "npu_request_interval_ns": self.intervals["npu"],
                "gpu_relayed_requests": 1, "npu_relayed_requests": 2 + self.titles["npu"] if self.ordinary_npu else 1,
                "gpu_tool_stream_sha256": self.stream_hashes["gpu"], "npu_tool_stream_sha256": self.stream_hashes["npu"],
                "scripted_final_acknowledgements": not self.ordinary_npu,
                "native_send_turn": submitted["turn"], "spawn_reference": action["reference"], "report_id": self.report_id,
                "report_generation": self.generation, "gpu_parent_slot_preserved": True, "independent_npu_slot_released": True}

    def verify(self, root, env, action):
        _, exported = native_export("/opencode", self.checkout, env)
        messages = exported["messages"]
        (tool,) = [part for row in messages for part in row.get("content", []) if part.get("type") == "tool"]
        state = tool["state"]
        require(tool["name"] == SPAWN_TOOL and state["status"] == "completed" and json_bytes(state["input"]) == json_bytes(self.spawn)
                and contains_json_object(state.get("content"), action)
                and any(part.get("type") == "text" and part.get("text") == GPU_ACK
                        for row in messages for part in row.get("content", [])), "native parent export differs from the exact approved action")
        (report,) = self.controller("inbox")
        source = self.controller("native-report-source", self.report_id)
        expected = {"project": PROJECT, "holder": LOCAL, "generation": self.generation, "action_id": ACTION,
                    "report_id": self.report_id, "worker": NAME, "reference": action["reference"], "target": self.target,
                    "payload_sha256": self.digest, "report_sha256": sha(MESSAGE.encode())}
        require(report["id"] == self.report_id and report["body"] == MESSAGE
                and all(source.get(key) == value for key, value in expected.items()), "wrong worker-authored durable report")
        with closing(sqlite3.connect((root / "supervisor/supervisor.db").as_uri() + "?mode=ro", uri=True)) as db:
            require(db.execute("SELECT id, state FROM supervisor_actions").fetchall() == [(ACTION, "applied")]
                    and db.execute("SELECT count(*) FROM reports").fetchone() == (1,), "additional action or report was recorded")
        require(self.intervals["gpu"][1] <= self.intervals["npu"][0]
                and len(self.native("ls", "--all", "--json")["terminals"]) == 2, "tool responses or native terminals were not isolated")
        self.check_parent()
        with (self.locks.STATE / "agent-npu.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for checkout in (self.checkout, self.worker):
            require(not sp.check_output(["git", "status", "--porcelain"], env=env, cwd=checkout, timeout=5),
                    "native trial modified a checkout")


def capsule(outside_netns, *, ordinary_npu=False):
    require(outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
            and all(path.is_socket() for path in SOCKETS.values()), "private loopback and both exact Unix relays are required")
    trial = Chain(ordinary_npu=ordinary_npu)
    with ExitStack() as stack:
        gateway = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 18091), ChainGateway))
        gateway.lane, gateway.trial, gateway.posts = "npu", trial, []
        thread = threading.Thread(target=gateway.serve_forever, kwargs={"poll_interval": .03})
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(gateway.shutdown)
        args = SimpleNamespace(hc="/hc", opencode="/opencode", scoped=True, outside_netns=outside_netns)
        result = probe(args, after_activation=trial.run, before_activation=trial.prepare, gateway_handler=ChainGateway,
                       expect_model_turn=True, evidence_key="chain")
        require(result.get("verified") is True, "private GPU supervisor did not reach verified readiness")
        return {**result["chain"], "hc": result["hc"], "opencode": result["opencode"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outside-netns", required=True)
    parser.add_argument("--ordinary-npu", action="store_true")
    args = parser.parse_args()
    try:
        print(json.dumps(capsule(args.outside_netns, ordinary_npu=args.ordinary_npu)))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, sp.SubprocessError) as error:
        print(f"private native chain capsule: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
