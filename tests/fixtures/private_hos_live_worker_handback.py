#!/usr/bin/env python3
"""Verify that a real native OpenCode session survives an approved HOS handback."""

import argparse
from contextlib import closing, ExitStack
from http.client import HTTPException
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import threading
import time
import uuid

from native_opencode_readiness import fixture_config, marker_ready
from private_hos_activation import CLOUD, LOCAL, PROJECT, SCRIPTS, StaticGateway, probe
from private_hos_continuation import scripted_stream
from private_hos_handback import body, fenced, handback, rpc
from private_hos_managed_chat import UnixHTTPConnection, stream_evidence
from private_hos_managed_chat_panel import gpu_drained, interrupted, reserved_gufo, terminate
from private_hos_running_worker_handback import actor, json_bytes, sha, wait_for
from private_hos_scoped_q8_worker import native_export, worker_report


MODEL = "hos-qwen4"
TITLE_MODEL = "fixture-small"
START_REPLY = "READY"
FOLLOWUP = "Reply with only the exact handback code from the first user message."
SOCKET = Path("/live-gufo.sock")
ROUTE = "/v1/chat/completions"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class WorkerGateway(StaticGateway):
    def do_POST(self):
        state = self.server
        try:
            length = int(self.headers.get("Content-Length", "0"))
            require(self.path == ROUTE and 0 < length <= 128 * 1024
                    and not self.headers.get("Transfer-Encoding"), "unexpected worker route")
            raw = self.rfile.read(length)
            payload = json.loads(raw)
            users = [json.dumps(row["content"]) for row in payload["messages"] if row["role"] == "user"]
            require(payload.get("stream") is True and users and not payload.get("tools"), "unexpected worker payload")
            if payload["model"] == TITLE_MODEL:
                require(state.allowed and state.start in "".join(users), "unexpected auxiliary request")
                with state.lock:
                    require("title" not in state.posts, "duplicate worker title request")
                    state.posts.append("title")
                return self.respond(scripted_stream(TITLE_MODEL, {"content": "Handback fixture"}, "stop"))
            require(payload["model"] == MODEL and payload.get("reasoning_effort") == "none"
                    and payload.get("temperature") == 0, "unexpected worker model or sampling profile")
            session = self.headers.get("x-opencode-session-id")
            with state.lock:
                index = len(state.replies)
                require(index < state.allowed and len(users) == index + 1 and state.start in users[0]
                        and (index == 0 or FOLLOWUP in users[-1]) and session
                        and (not state.session or state.session == session), "unexpected worker turn or session")
                state.session = session
                state.replies.append(False)
            if state.live:
                with closing(UnixHTTPConnection(SOCKET)) as client:
                    client.request("POST", ROUTE, raw, {"Content-Type": "application/json",
                                                         "X-Opencode-Session-Id": session})
                    with client.getresponse() as response:
                        require(response.status == 200 and "text/event-stream" in response.getheader("Content-Type", ""),
                                "Gufo refused the approved turn")
                        data = response.read(128 * 1024 + 1)
                        require(len(data) <= 128 * 1024, "oversized live stream")
                        frames = [stream_evidence(line) for line in data.splitlines()]
                        require(any(visible for visible, _ in frames) and any(finished for _, finished in frames)
                                and data.rstrip().endswith(b"data: [DONE]"), "incomplete live stream")
            else:
                data = scripted_stream(MODEL, {"content": (state.first_reply, state.code)[index]}, "stop")
            self.respond(data)
            with state.lock:
                state.replies[index] = True
                state.posts.append(f"worker-turn-{index}")
        except (HTTPException, OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            state.errors.append(str(error))
            self.send_error(400)

    def respond(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class WorkerTrial:
    def __init__(self, args):
        self.args = args
        self.code = f"HOS-{uuid.uuid4().hex[:8].upper()}"
        self.start = (f"The handback code is {self.code}. Remember it for a later message. "
                      f"For this first reply only, write exactly: {START_REPLY}")

    def configure_gateway(self, gateway, *, first_reply=START_REPLY):
        self.gateway = gateway
        gateway.start, gateway.code, gateway.live = self.start, self.code, self.args.live
        gateway.first_reply = first_reply
        gateway.allowed, gateway.session = 0, None
        gateway.lock, gateway.replies, gateway.errors = threading.Lock(), [], []

    def configuration(self):
        config = fixture_config(18090)
        provider = config["providers"]["fixture"]
        provider["name"] = "Private handback fixture"
        provider["models"]["worker"].update(modelID=MODEL, body={"reasoning_effort": "none", "temperature": 0})
        config["agents"]["readiness-probe"]["system"] = (
            "The launcher already verified the checkout. This benchmark uses no tools or files. "
            "Remember the supplied code in this conversation. Reply with the exact requested value "
            "and omit all formatting and punctuation beyond that value."
        )
        return config

    def setup(self, root, _checkout, env, gateway, _controller):
        self.configure_gateway(gateway)
        worker = root / "opencode-worker"
        worker.write_text("#!/bin/sh\n"
                          f"export OPENCODE_CONFIG_CONTENT={shlex.quote(json.dumps(self.configuration()))}\n"
                          f"exec {shlex.quote(self.args.opencode)} --standalone --prompt \"$1\"\n")
        worker.chmod(0o700)
        templates = Path(env["XDG_CONFIG_HOME"]) / "herdr-core/templates"
        templates.mkdir(parents=True)
        (templates / "explorer.md").write_text(
            f"---\nname: explorer\ndescription: Private native OpenCode handback worker.\ncommand: {worker}\n---\n"
        )

    def verify(self, root, worker, env, native, controller, attempt):
        gateway = self.gateway
        parent = native("get", attempt["terminal"], "--json")
        core = native("server", "status", "--json")["core"]["id"]
        local = {**actor(env, LOCAL, 2), "HOS_MCP_LOCAL_SUPERVISOR": "1",
                 "HC_TERMINAL_ID": parent["address"], "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"]}
        git = ["git", "-C", worker]
        head, common = sp.check_output([*git, "rev-parse", "HEAD", "--path-format=absolute", "--git-common-dir"],
                                       env=env, text=True, timeout=5).splitlines()
        worktree = sha(os.fsencode(worker))
        spawn_id, name = "fixture-live-worker", "model-handback-worker"
        spawn = {"role": "explorer", "name": name, "task": self.start, "expected_head": head}
        digest = sha(json_bytes({**spawn, "cwd": str(worker), "git_common_dir": str(Path(common).resolve(strict=True))}))
        controller("action-approve", spawn_id, "--holder", LOCAL, "--generation", "2", "--kind", "spawn",
                   "--target", f"worktree:{core}:{worktree}", "--payload-sha256", digest)
        gateway.allowed = 1
        spawn_call = ("hos_spawn", {"action_id": spawn_id, **spawn})
        applied = body(rpc(local, spawn_call)[0])
        reference = applied["reference"]
        actual_core, address = reference.split(":")
        original = native("get", address, "--json")
        require(actual_core == core and applied["state"] == "applied" and original["state"] == "live"
                and original["cwd"] == str(worker) and original["parent"] == parent["address"]
                and original["template"] == "explorer" and original["labels"] ==
                {"hos-project": PROJECT, "hos-action": spawn_id, "hos-worktree": worktree},
                "applied spawn did not establish the exact native worker")

        def same_worker():
            row = native("get", address, "--json")
            require(native("server", "status", "--json")["core"]["id"] == core and row["state"] == "live"
                    and all(row[key] == original[key] for key in ("pid", "argv", "labels", "cwd")),
                    "the native worker changed during the handback")
            return row

        def observe(expected):
            def ready():
                require(not gateway.errors, f"private worker gateway refused a request: {gateway.errors}")
                return gateway.replies == [True] * len(expected) and marker_ready(same_worker())

            wait_for(ready, "live worker did not complete the exact native turn", seconds=35)
            worker_config = dict(env)
            worker_config.pop("OPENCODE_CONFIG_CONTENT", None)
            sid, snapshot = native_export(self.args.opencode, worker, worker_config)
            require(sid == gateway.session and snapshot["info"]["outcome"] == "succeeded",
                    "native session or outcome did not match the provider receipt")
            messages = snapshot["messages"]
            replies = ["".join(part["text"] for part in row["content"] if part["type"] == "text").strip()
                       for row in messages if row["type"] == "assistant"]
            require(replies == expected, f"exact worker reply check failed on turn {len(expected)}")
            require([row["type"] for row in messages] == ["user", "assistant", "idle"] * len(expected)
                    and all(row["rawFinish"] == "stop" for row in messages if row["type"] == "assistant"),
                    "the native transcript did not contain exactly the expected completed turns")
            return sid

        sid = observe([START_REPLY])
        require(body(rpc(local, spawn_call)[0]) == applied, "spawn replay changed the applied receipt")
        first = worker_report(controller, name, 2, spawn_id, reference, START_REPLY, START_REPLY)

        def observed_controller(command, *args, **kwargs):
            result = controller(command, *args, **kwargs)
            if command in {"handback-stage", "handback-claim"} and not kwargs.get("expect"):
                require(marker_ready(same_worker()), "native worker was unavailable during a handback transition")
            return result

        claim = handback(root, worker, env, native, observed_controller, attempt, pending_report=first)
        generation = claim["claimed_generation"]
        native("keys", "--json", parent["address"], "ctrl+x", "q")
        wait_for(lambda: native("get", parent["address"], "--json")["state"] == "finished",
                 "retired local supervisor did not exit")
        retired = native("get", parent["address"], "--json")
        require(retired["reason"] == "exited" and retired["exit_code"] == 0
                and marker_ready(same_worker()) and gateway.replies == [True],
                "native worker did not remain ready after its parent exited")
        cloud = {**actor(env, CLOUD, generation), "HOS_MCP_PROJECT_ROOT": parent["cwd"]}
        send_id = "fixture-live-worker-continuation"
        send = ("hos_send", {"action_id": send_id, "spawn_action_id": spawn_id, "text": FOLLOWUP})
        digest = sha(json_bytes({"spawn_action_id": spawn_id, "reference": reference,
                                 "message_sha256": sha(FOLLOWUP.encode())}))
        controller("action-approve", send_id, "--holder", CLOUD, "--generation", str(generation), "--kind", "send",
                   "--target", f"terminal:{reference}", "--payload-sha256", digest)
        require(fenced(rpc(local, send)[0]) and gateway.replies == [True], "retired local owner could still deliver")
        gateway.allowed = 2
        receipt = body(rpc(cloud, send)[0])
        require(receipt["state"] == "applied" and receipt["reference"].startswith(reference + ":turn:")
                and receipt["delivery"]["submitted"] is True, "cloud scope did not deliver the exact approved Send")
        require(observe([START_REPLY, self.code]) == sid, "model recall came from a different OpenCode session")
        require(body(rpc(cloud, send)[0]) == receipt and gateway.replies == [True, True]
                and not sp.check_output([*git, "status", "--porcelain"], env=env, timeout=5).strip(),
                "approved continuation replayed or the read-only checkout changed")
        final = worker_report(controller, name, generation, send_id, reference, self.code, self.code)
        require(body(rpc(cloud, ("hos_ack", {"id": final["id"]}))[0]) == {"id": final["id"], "acked": True}
                and not controller("inbox", "--unacked"), "the second worker receipt was not acknowledged")
        return {**claim, "same_worker_session_after_handback": True, "native_session_sha256": sha(sid.encode()),
                "exact_context_recall": True,
                "worker_survived_retired_parent": True, "one_approved_continuation": True,
                "both_worker_receipts_acknowledged": True, "model_posts": len(gateway.replies)}


def live_fixture(command):
    with reserved_gufo() as (hos, epoch, floor), tempfile.TemporaryDirectory(prefix="hos-worker-relay-") as directory:
        relay_path = Path(directory) / "gufo.sock"
        relay_cls = runpy.run_path(str(SCRIPTS / "hos-managed-chat-sandbox"))["GatewayRelay"]
        require(gpu_drained(hos), "managed Gufo must be idle before handback qualification")
        with ExitStack() as cleanup:
            relay = cleanup.enter_context(relay_cls(str(relay_path), hos["PORTS"]["gpu"], MODEL))
            thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": .03}, daemon=True)
            thread.start()
            cleanup.callback(thread.join, 2)
            cleanup.callback(relay.shutdown)
            boundary = command.index("--")
            child = sp.Popen([*command[:boundary], "--ro-bind", str(relay_path), str(SOCKET),
                              *command[boundary:], "--live"], stdout=sp.PIPE, text=True)
            cleanup.callback(child.stdout.close)
            cleanup.callback(terminate, child)
            deadline, memory = time.monotonic() + 115, float("inf")
            while child.poll() is None:
                require(time.monotonic() < deadline and hos["gufo_service_epoch"]() == ("active", epoch),
                        "native handback benchmark timed out or changed Gufo invocation")
                memory = min(memory, hos["mem_available_gib"]())
                require(memory >= floor, "handback benchmark crossed the memory floor")
                time.sleep(.15)
            require(child.returncode == 0, "private native live handback failed")
            result = json.loads(child.stdout.read())
            require(gpu_drained(hos) and hos["gufo_service_epoch"]() == ("active", epoch)
                    and result["running_worker_handback"]["model_posts"] == 2, "live Gufo requests did not drain")
            result.update(live_profile="Q4/MTP 128K single slot", gpu_invocation=epoch,
                          available_memory_minimum_gib=memory, gufo_drained=True)
    print(json.dumps({**result, "managed_gpu_released": True}, indent=2))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--live", action="store_true", help="use installed Gufo under an exclusive HOS experiment")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.scoped = True
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute installed executable paths")
    if args.outside_netns:
        if args.live:
            require(SOCKET.is_socket(), "live worker needs the private Gufo relay")
        trial = WorkerTrial(args)
        result = probe(args, before_activation=trial.setup, after_activation=trial.verify, expect_model_turn=True,
                       evidence_key="running_worker_handback", gateway_handler=WorkerGateway)
        result["worker_gateway_posts"] = result.pop("synthetic_gateway_posts")
        print(json.dumps(result, indent=2))
        return 0 if result["verified"] else 1
    sandbox = shutil.which("bwrap")
    if sandbox is None:
        parser.error("Bubblewrap is required")
    checkout = SCRIPTS.parent
    command = [sandbox, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
               "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
               "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
               "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(checkout), "/hos-src",
               "--ro-bind", str(Path(args.hc).resolve(strict=True)), "/hc",
               "--ro-bind", str(Path(args.opencode).resolve(strict=True)), "/opencode",
               "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
               "--chdir", "/tmp", "--", "/usr/bin/python3", "-B", f"/hos-src/tests/fixtures/{Path(__file__).name}",
               "--hc", "/hc", "--opencode", "/opencode", "--outside-netns", os.readlink("/proc/self/ns/net")]
    if args.live:
        signals = (signal.SIGTERM, signal.SIGHUP)
        previous = {sig: signal.signal(sig, interrupted) for sig in signals}
        try:
            return live_fixture(command)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    return sp.run(command, timeout=115).returncode


if __name__ == "__main__":
    sys.exit(main())
