#!/usr/bin/env python3
"""Run one private serial Q8 spawn and NPU native report under exclusive host leases."""

import argparse
from contextlib import closing, ExitStack, nullcontext, suppress
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import signal
import socketserver
import subprocess as sp
import sys
import tempfile
import threading
import time

from private_hos_continuation import scripted_stream
from private_hos_native_worker_reports import capsule_command
from private_hos_physical_native_chain_host import Host, MODELS, PORTS, require


CAPSULE = "private_hos_physical_native_chain_capsule.py"
TOOLS = {"gpu": "hos-scope_hos_spawn", "npu": "shell"}
CAPS = {"gpu": 2048, "npu": 256}
ROUTE = "/v1/chat/completions"
MAX_BODY = 512 * 1024
MAX_REPLY = 2 * 1024 * 1024
NPU_COMMAND = 'hos report --id fixture-retry "Approved synthetic NPU explorer report"'


def json_object(raw):
    def unique(pairs):
        value = dict(pairs)
        require(len(value) == len(pairs), "duplicate JSON field on the private relay")
        return value

    value = json.loads(raw, object_pairs_hook=unique)
    require(isinstance(value, dict), "the private relay requires a JSON object")
    return value


def request_contract(lane, raw):
    body = json_object(raw)
    tools = body.get("tools")
    tokens = body.get("max_tokens")
    require(body.get("model") == MODELS[lane] and body.get("stream") is True
            and type(tokens) is int and 0 < tokens <= CAPS[lane]
            and isinstance(tools, list) and len(tools) == 1 and tools[0].get("type") == "function"
            and tools[0]["function"].get("name") == TOOLS[lane]
            and type(body.get("temperature")) in (int, float) and body["temperature"] == 0,
            "private request differs from the frozen model or one-tool envelope")
    require(isinstance(body.get("messages"), list) and sum(
        item.get("role") == "user" for item in body["messages"]) == 1, "expected one bounded user turn")
    if lane == "npu":
        require(body.get("chat_template_kwargs", {}).get("enable_thinking") is False,
                "FastFlowLM request must use the validated thinking-disabled tool mode")
    return body


def model_request(host, lane, raw, *, owned=None):
    with (host.owned(lane) if owned is None else nullcontext(owned)) as owned:
        identity, verify = owned[:2]
        sample = owned[2] if lane == "npu" else None
        samples, errors = [], []
        stop_sampling = threading.Event()

        def sample_npu():
            try:
                while not stop_sampling.is_set():
                    samples.append(sample())
                    if stop_sampling.wait(.025):
                        return
            except (OSError, RuntimeError, ValueError, sp.SubprocessError) as error:
                errors.append(error)

        monitor = threading.Thread(target=sample_npu) if sample is not None else None
        if monitor is not None:
            monitor.start()
        try:
            verify()
            with closing(http.client.HTTPConnection("127.0.0.1", PORTS[lane], timeout=16)) as conn:
                started = time.monotonic_ns()
                conn.request("POST", ROUTE, raw, {"Content-Type": "application/json"})
                with conn.getresponse() as response:
                    require(response.status == 200 and "text/event-stream" in response.getheader("Content-Type", ""),
                            "owned model refused the exact private SSE request")
                    request_id = response.getheader("X-Request-ID")
                    if lane == "gpu":
                        require(isinstance(request_id, str) and re.fullmatch(r"r[1-9][0-9]{0,11}", request_id),
                                "the pinned Gufo invocation did not return a native request ID")
                    payload = bytearray()
                    while chunk := response.read1(min(65536, MAX_REPLY + 1 - len(payload))):
                        host.memory()
                        require(not errors and time.monotonic_ns() - started < 85_000_000_000,
                                "private request exceeded the time or attribution bound")
                        payload.extend(chunk)
                        require(len(payload) <= MAX_REPLY, "private SSE reply exceeded its byte limit")
                ended = time.monotonic_ns()
            verify()
        finally:
            stop_sampling.set()
            if monitor is not None:
                monitor.join()
        require(bytes(payload).rstrip().endswith(b"data: [DONE]"),
                "the private provider stream ended without a terminal receipt")
        require(not errors, "native accelerator sampling failed during the physical request")
        receipt = {"wire_interval_ns": [started, ended], "response_bytes": len(payload),
                   "response_sha256": hashlib.sha256(payload).hexdigest(), "identity": identity}
        if lane == "gpu":
            receipt["request_id"] = request_id
        else:
            active = [rows for before, after, rows in samples if started <= before <= after <= ended]
            deltas = [right[key] - left[key] for left, right in zip(active, active[1:])
                      for key in left.keys() & right.keys()]
            receipt["native_xdna_samples_in_request"] = len(active)
            receipt["native_xdna_completions"] = sum(deltas) if deltas and min(deltas) >= 0 else None
    return bytes(payload), receipt


def replay_request(lane, raw):
    prompt = next(item["content"] for item in json_object(raw)["messages"] if item.get("role") == "user")
    if isinstance(prompt, list):
        prompt = "".join(part["text"] for part in prompt if part.get("type") == "text")
    arguments = json_object(prompt.rsplit("\n", 1)[-1]) if lane == "gpu" else {"command": NPU_COMMAND}
    delta = {"tool_calls": [{"index": 0, "id": f"private-chain-{lane}", "type": "function",
                             "function": {"name": TOOLS[lane], "arguments": json.dumps(arguments)}}]}
    started = time.monotonic_ns()
    body = scripted_stream(MODELS[lane], delta, "tool_calls")
    return body, {"wire_interval_ns": [started, time.monotonic_ns()], "response_sha256": hashlib.sha256(body).hexdigest(),
                  "response_bytes": len(body), "replay": True}


class Chain:
    def __init__(self, submit, stopped):
        self.submit, self.stopped = submit, stopped
        self.lock = threading.Lock()
        self.attempts = []
        self.failure = None

    def request(self, lane, raw):
        require(self.lock.acquire(blocking=False), "two private relay requests overlapped")
        try:
            require(not self.stopped.is_set() and len(self.attempts) < 2
                    and lane == ("gpu", "npu")[len(self.attempts)], "private relay received an extra or out-of-order POST")
            record = {"lane": lane, "stage": "validate-request"}
            self.attempts.append(record)
            request_contract(lane, raw)
            record["request_sha256"] = hashlib.sha256(raw).hexdigest()
            record["stage"] = "run-owned-request"
            payload, evidence = self.submit(lane, raw)
            record.update(evidence)
            if lane == "npu" and not record.get("replay") and not (record.get("native_xdna_completions") or 0) > 0:
                record["stage"] = "released-xdna-progress-unverified"
                raise RuntimeError("the NPU interval did not prove positive owned XDNA completions")
            record["stage"] = "owned-request-released"
            return payload
        finally:
            self.lock.release()


class Relay(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        state = self.server.chain
        try:
            framing = self.headers.get_all("Content-Length", [])
            require(self.path == ROUTE and len(framing) == 1 and re.fullmatch(r"[1-9][0-9]{0,6}", framing[0])
                    and not any(self.headers.get_all(key) for key in (
                        "Authorization", "X-Api-Key", "Cookie", "Transfer-Encoding", "Content-Encoding", "Expect")),
                    "private relay refused the HTTP route, framing or credentials")
            length = int(framing[0])
            require(length <= MAX_BODY, "private relay request exceeds its byte limit")
            raw = self.rfile.read(length)
            require(len(raw) == length, "private relay received incomplete request body")
            reply = state.request(self.server.lane, raw)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError, http.client.HTTPException,
                sp.SubprocessError) as error:
            state.failure = str(error) if type(error) is RuntimeError else type(error).__name__
            state.stopped.set()
            with suppress(OSError):
                self.send_error(503, "private native chain refused")


class PrivateUnixServer(socketserver.UnixStreamServer):
    def get_request(self):
        conn, peer = super().get_request()
        conn.settimeout(8)
        return conn, peer


def add_relays(stack, root, chain, lanes=PORTS):
    mounts = []
    for lane in lanes:
        path = root / f"{lane}.sock"
        server = stack.enter_context(PrivateUnixServer(str(path), Relay))
        path.chmod(0o600)
        server.lane, server.chain = lane, chain
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025})
        thread.start()
        stack.callback(thread.join)
        stack.callback(server.shutdown)
        mounts.extend(("--ro-bind", str(path), f"/native-chain-{lane}.sock"))
    return mounts


def capsule_trial(args, capsule_root, mounts):
    command = capsule_command(args.hc, args.opencode, str(capsule_root), CAPSULE)
    boundary = command.index("--")
    result = sp.run([*command[:boundary], *mounts, *command[boundary:]], stdin=sp.DEVNULL,
                    stdout=sp.PIPE, stderr=sp.DEVNULL, timeout=360)
    require(result.returncode == 0, f"private Herdr/OpenCode capsule exited {result.returncode}")
    require(len(result.stdout) <= 64 * 1024, "private capsule receipt exceeds its byte limit")
    return json_object(result.stdout)


def verify_capsule(receipt, attempts):
    require(len(attempts) == 2 and [item["lane"] for item in attempts] == ["gpu", "npu"]
            and all(item["stage"] == "owned-request-released" for item in attempts),
            "the two exact relayed requests did not release in the required order")
    for item in attempts:
        lane = item["lane"]
        started, ended = item["wire_interval_ns"]
        capsule_start, capsule_end = receipt[f"{lane}_request_interval_ns"]
        require(receipt[f"{lane}_relayed_requests"] == 1 and capsule_start <= started < ended <= capsule_end
                and receipt[f"{lane}_tool_stream_sha256"] == item["response_sha256"],
                "the capsule interval or unchanged tool stream does not match the owned request")
    require(attempts[0]["wire_interval_ns"][1] <= attempts[1]["wire_interval_ns"][0],
            "the model request intervals overlapped")
    require(receipt["gpu_parent_slot_preserved"] is True and receipt["independent_npu_slot_released"] is True
            and receipt["report_generation"] == 2 and re.fullmatch(r"[a-f0-9]{32}", receipt["report_id"])
            and re.fullmatch(r"[a-f0-9]{32}:t[0-9a-z]+", receipt["spawn_reference"]),
            "native ancestor, applied spawn or exact durable report proof is missing")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true", help="use two synthetic serial Unix relays, without hardware")
    mode.add_argument("--live", action="store_true", help="requires inherited hos experiment --exclusive ownership")
    parser.add_argument("--hc", type=Path, required=True)
    parser.add_argument("--opencode", type=Path, required=True)
    parser.add_argument("--gpu-profile", type=Path)
    parser.add_argument("--flm", type=Path, default=Path.home() / ".local/lib/fastflowlm-1.0.15/flm")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    require(all(path.is_absolute() for path in (args.hc, args.opencode, args.flm, args.output))
            and (not args.live or args.gpu_profile and args.gpu_profile.is_absolute())
            and not args.output.exists(), "supply absolute binary, profile and unused receipt paths")

    stopped = threading.Event()

    def interrupt(_sig, _frame):
        stopped.set()
        raise KeyboardInterrupt

    previous = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    receipt = {"mode": "native-physical" if args.live else "scripted-replay", "accepted": False}
    try:
        with tempfile.TemporaryDirectory(prefix="hos-native-chain-") as directory, ExitStack() as stack:
            root = Path(directory)
            capsule_root = root / "capsule"
            capsule_root.mkdir(mode=0o700)
            host = Host(root, args.gpu_profile, args.flm, stopped) if args.live else None
            submit = (lambda lane, raw: model_request(host, lane, raw)) if host else replay_request
            chain = Chain(submit, stopped)
            receipt["host_attempts"] = chain.attempts
            mounts = add_relays(stack, root, chain)
            try:
                native = capsule_trial(args, capsule_root, mounts)
                require(not chain.failure and not stopped.is_set(), "the private relay did not complete successfully")
                verify_capsule(native, chain.attempts)
                if host:
                    host.check_cold()
                    receipt.update(minimum_available_gib=host.minimum, memory_floor_gib=host.floor,
                                   both_owned_backends_released=True, npu_selector_preserved=True)
                receipt["native"] = native
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, sp.SubprocessError) as error:
                receipt["failure"] = chain.failure or (str(error) if type(error) is RuntimeError else type(error).__name__)
            if any(row["stage"] == "released-xdna-progress-unverified" for row in chain.attempts):
                receipt["inconclusive"] = True
    except KeyboardInterrupt:
        receipt["failure"] = "interrupted"
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, sp.SubprocessError) as error:
        receipt["failure"] = str(error) if type(error) is RuntimeError else type(error).__name__
    finally:
        stopped.set()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    receipt["accepted"] = "native" in receipt and "failure" not in receipt
    with os.fdopen(os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        json.dump(receipt, stream, indent=2)
        stream.write("\n")
    print(json.dumps({key: receipt[key] for key in ("mode", "accepted", "failure") if key in receipt}))
    return 0 if receipt["accepted"] else 1


if __name__ == "__main__":
    sys.exit(main())
