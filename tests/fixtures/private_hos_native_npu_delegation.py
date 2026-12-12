#!/usr/bin/env python3
"""Verify one approved private native worker and its exact durable NPU receipt."""

import argparse
from contextlib import closing, ExitStack
from http.client import HTTPException
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess as sp
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid

from native_opencode_readiness import is_prompt
from private_codex_native_worker import (CLOUD, LOCAL, PROJECT, REPOSITORY, ROOT, SCRIPTS, STATE,
                                         WORKTREE, digest, inner, require)
from private_hos_continuation import scripted_stream
from private_hos_live_worker_handback import WorkerGateway
from private_hos_managed_chat import stream_evidence, UnixHTTPConnection
from private_hos_managed_chat_panel import interrupted, reserved_npu, terminate
from private_hos_running_worker_handback import json_bytes


MODEL = "qwen3.5:4b"
RELAY = Path("/fastflow.sock")
TIMEOUT = 80
MAX_STREAM = 128 * 1024
FIXTURE = Path(__file__).resolve()


def provider_evidence(gateway):
    if gateway.live:
        return {"worker_provider": "FastFlowLM light", "request_interval_ns": [gateway.started, gateway.ended]}
    return {"worker_provider": "scripted CPU"}


class NpuGateway(WorkerGateway):
    def do_POST(self):
        state = self.server
        try:
            length = int(self.headers.get("Content-Length", 0))
            require(self.path == "/v1/chat/completions" and 0 < length < 32768
                    and not self.headers.get("Transfer-Encoding"), "unexpected provider route")
            payload = json.loads(self.rfile.read(length))
            users = [row["content"] for row in payload["messages"] if row["role"] == "user"]
            require(payload.get("stream") is True and not payload.get("tools") and len(users) == 1,
                    "unexpected worker prompt structure")
            if payload["model"] == "fixture-small":
                require(state.allowed and state.start in json.dumps(users[0]), "unexpected title prompt")
                with state.lock:
                    require("title" not in state.posts, "unexpected second title prompt")
                    state.posts.append("title")
                return self.respond(scripted_stream("fixture-small", {"content": "Private NPU trial"}, "stop"))
            require(payload["model"] == MODEL and is_prompt(users[0], state.start), "unexpected worker model or task")
            session = self.headers.get("x-opencode-session-id")
            with state.lock:
                require(state.allowed == 1 and not state.replies and session, "expected one approved worker call")
                state.session = session
                state.replies.append(False)
            if state.live:
                # The native harness requested a text-only turn. Pin the FastFlowLM budget explicitly.
                payload.pop("reasoning_effort", None)
                payload.update(chat_template_kwargs={"enable_thinking": False}, max_tokens=128, temperature=0)
                state.started = time.monotonic_ns()
                with closing(UnixHTTPConnection(RELAY)) as relay:
                    relay.timeout = 45
                    relay.request("POST", self.path, json_bytes(payload), {"Content-Type": "application/json"})
                    with relay.getresponse() as response:
                        require(response.status == 200 and "text/event-stream" in response.getheader("Content-Type", ""),
                                "FastFlowLM refused the approved turn")
                        data = response.read(MAX_STREAM + 1)
                state.ended = time.monotonic_ns()
                require(len(data) <= MAX_STREAM and data.rstrip().endswith(b"data: [DONE]")
                        and any(stream_evidence(row)[0] for row in data.splitlines()), "incomplete FastFlowLM stream")
            else:
                data = scripted_stream(MODEL, {"content": state.first_reply}, "stop")
            self.respond(data)
            state.replies[0] = True
        except (HTTPException, OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
            state.errors.append(str(error))
            self.send_error(400)


def publish(controller, worker, generation, action, reference, marker, visible, *, project):
    body = json_bytes({"origin": "private-native-verifier", "action": action, "reference": reference,
                       "answer_sha256": digest(visible.encode())}).decode()
    report_id = digest(json_bytes([project, action, reference, marker]))[:32]
    args = ("report", "--worker", worker, "--text", body, "--id", report_id, "--spawn", action, "--holder", LOCAL)
    wrong_reference = reference.split(":")[0] + ":twrong"
    for candidate_generation, candidate_reference in ((generation, wrong_reference), (generation - 1, reference)):
        try:
            controller(*args, "--generation", str(candidate_generation), "--reference", candidate_reference)
        except RuntimeError:
            require(controller("inbox", "--unacked") == [], "incorrectly scoped report changed the inbox")
        else:
            raise RuntimeError("durable ledger accepted a foreign terminal or stale generation")
    command = (*args, "--generation", str(generation), "--reference", reference)
    require(controller(*command) == {"id": report_id, "duplicate": False}
            and controller(*command) == {"id": report_id, "duplicate": True}, "report did not replay idempotently")
    report, = controller("inbox", "--unacked")
    require(all(report.get(key) == value for key, value in {
        "id": report_id, "worker": worker, "project": project, "generation": generation, "body": body,
    }.items()), "durable report readback did not match the approved spawn")
    return report


def capsule(outside_netns, live):
    require(os.readlink("/proc/self/ns/net") != outside_netns, "the worker requires the private network namespace")
    REPOSITORY.mkdir()
    STATE.mkdir(mode=0o700)
    env = dict(os.environ, HOS_SUPERVISOR_STATE_DIR=str(STATE), HOS_SUPERVISOR_POLICY="auto-failover",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")

    def call(*args):
        return sp.check_output(args, cwd=REPOSITORY, env=env, text=True, timeout=10).strip()

    def control(*args):
        return json.loads(call(sys.executable, "-B", str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, *args))

    (REPOSITORY / "README.md").write_text("# Synthetic NPU delegation checkout\n")
    call("git", "init", "-q")
    call("git", "add", "README.md")
    call("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
    call("git", "worktree", "add", "-q", "--detach", str(WORKTREE), "HEAD")
    control("init", "--holder", CLOUD)
    exhausted = control("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "fixture-npu")
    activation = control("activation-reserve", "--source", "codex", "--cloud-holder", CLOUD, "--generation", "1",
                         "--local-holder", LOCAL, "--signal-id", str(exhausted["id"]), "--lanes",
                         '{"gpu":{"state":"ready","qualified":true,"profile":"q8"}}')["attempt"]

    args = SimpleNamespace(activation=activation["id"], marker="HOS-" + uuid.uuid4().hex[:8].upper(),
                           outside_netns=outside_netns, live=live)
    result = inner(args, handler=NpuGateway, model=MODEL, publisher=publish, provider_evidence=provider_evidence,
                   completion_timeout=50)
    require(call("git", "-C", str(WORKTREE), "status", "--porcelain") == "", "worker checkout changed")
    return result


def physical(command, *, attempt_path=None):
    samples, readings = [], []
    with reserved_npu() as (hos, model, epoch, floor, sample), \
            tempfile.TemporaryDirectory(prefix="hos-npu-delegation-relay-") as temporary, ExitStack() as stack:
        require(model == MODEL, "the reserved NPU model changed")
        relay_path = Path(temporary) / "fastflow.sock"
        relay_factory = runpy.run_path(str(SCRIPTS / "hos-managed-chat-sandbox"))["GatewayRelay"]
        relay = stack.enter_context(relay_factory(str(relay_path), hos.PORTS["npu"], model))
        server = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": .03})
        server.start()
        stack.callback(server.join, 2)
        stack.callback(relay.shutdown)
        boundary = command.index("--")
        argv = [*command[:boundary], "--ro-bind", str(relay_path), str(RELAY), *command[boundary:], "--live"]
        child = sp.Popen(argv, stdout=sp.PIPE, text=True)
        stack.callback(child.stdout.close)
        stack.callback(terminate, child)
        deadline = time.monotonic() + TIMEOUT
        while child.poll() is None:
            samples.append(sample())
            readings.append(hos.mem_available_gib())
            require(time.monotonic() < deadline and readings[-1] >= floor, "NPU trial exceeded time or memory guard")
            time.sleep(.035)
        accepted = child.returncode == 0
        if attempt_path is None:
            require(accepted, "private FastFlowLM fixture failed")
        sample()  # Reconfirm ownership before the controlled service teardown.
        if accepted:
            result = json.loads(child.stdout.read())
        elif attempt_path.is_file():
            result = json.loads(attempt_path.read_text())
        else:
            result = {"attempt_stage": "native-launch-before-relay"}
        active = []
        if interval := result.get("request_interval_ns"):
            started, ended = interval
            active = [row["completed"] for row in samples if started <= row["started_ns"] <= row["ended_ns"] <= ended]
        deltas = [right[key] - left[key] for left, right in zip(active, active[1:]) for key in left.keys() & right.keys()]
        scored = bool(deltas) and all(delta >= 0 for delta in deltas)
        progressed = scored and sum(deltas) > 0
        if attempt_path is None:
            require(progressed, f"no valid XDNA progress in the worker turn ({len(active)} samples)")
        else:
            if accepted and not progressed:
                result["attempt_stage"] = "native-xdna-progress-unverified"
            elif not accepted and result.get("attempt_stage") == "native-tool-matched":
                result["attempt_stage"] = "native-worker-receipt-failed"
            result["accepted"] = accepted and progressed
        result.update(native_xdna_completions=sum(deltas) if scored else None, npu_invocation=epoch,
                      minimum_available_gib=min(readings) if readings else hos.mem_available_gib(),
                      memory_floor_gib=floor, native_xdna_samples_in_request=len(active))
    return dict(result, managed_npu_released_and_selector_restored=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", type=Path)
    parser.add_argument("--opencode", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--live", action="store_true", help="requires hos experiment --exclusive")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        result = capsule(args.outside_netns, args.live)
        print(json.dumps(result))
        return
    require(all(path and path.is_absolute() for path in (args.hc, args.opencode, args.output)),
            "supply absolute native Herdr, OpenCode and new private receipt paths")
    require(not args.output.exists(), "receipt path already exists")
    with tempfile.TemporaryDirectory(prefix="hos-native-npu-delegation-") as temporary:
        command = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-net",
                   "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                   "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                   "--symlink", "usr/lib64", "/lib64", "--ro-bind", "/etc/passwd", "/etc/passwd",
                   "--bind", temporary, str(ROOT), "--ro-bind", str(SCRIPTS), "/hos/scripts",
                   "--ro-bind", str(FIXTURE.parent), "/hos/tests/fixtures", "--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
                   "--ro-bind", str(args.opencode.resolve(strict=True)), "/opencode", "--setenv", "HOME", "/tmp",
                   "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8", "--chdir", str(ROOT), "--",
                   "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{FIXTURE.name}",
                   "--outside-netns", os.readlink("/proc/self/ns/net")]
        if args.live:
            previous = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGHUP, signal.SIGTERM)}
            try:
                result = physical(command)
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
        else:
            result = json.loads(sp.check_output(command, timeout=TIMEOUT, text=True))
    with os.fdopen(os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as output:
        output.write(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
