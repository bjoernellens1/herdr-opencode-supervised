#!/usr/bin/env python3
"""Check native-style Gufo progress across the HOS gateway and installed OpenCode V2."""

import argparse
from contextlib import contextmanager
from http.client import HTTPConnection, IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from queue import Empty, Queue
import runpy
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from native_opencode_readiness import fixture_env, is_prompt
from private_hos_recovery import fail_unless


ROOT = Path(__file__).resolve().parents[2]
PROMPT = "Run the private HOS native progress fixture."
REPLY = "HOS prefill fixture complete."
ROUTE = "/v1/chat/completions"
MODEL = "fixture-primary"
DEADLINES = {"first_output": 1.0, "idle_output": 0.75, "total": 4.0}
PROGRESS = ((0.6, 48), (1.2, 80), (1.8, 128))


class FakeGufo(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def chunk(self, data):
        self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
        self.wfile.flush()

    def do_POST(self):
        state = self.server.state
        length = int(self.headers.get("Content-Length", 0))
        if self.path != ROUTE or not 0 < length <= 64 << 10:
            return self.send_error(400)
        request = json.loads(self.rfile.read(length))
        users = [row.get("content") for row in request["messages"] if row["role"] == "user"]
        opted_in = request.get("return_progress") is True
        state.requests.append(opted_in)
        if (len(state.requests) != 1 or opted_in != state.opt_in or request.get("model") != MODEL
                or request.get("stream") is not True or len(users) != 1 or not is_prompt(users[0], PROMPT)
                or request.get("tools")):
            return self.send_error(400)
        base = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1, "model": MODEL}

        def frame(delta=None, finish=None, **extra):
            choices = [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]
            self.chunk(b"data: " + json.dumps({**base, "choices": choices, **extra}).encode() + b"\n\n")

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            if not state.streaming.wait(2):
                state.error = "gateway_did_not_open_sse"
                return
            frame({"role": "assistant"})
            for at, tokens in PROGRESS:
                state.now = at
                frame({}, prompt_progress={"total": 128, "cache": 16, "processed": tokens, "time_ms": int(at * 1000)})
                if not state.opt_in:
                    # Even a bare progress frame may not extend a request that did not opt in.
                    state.now = 1.2
                    if not state.watchdog_done.wait(2):
                        state.error = "watchdog_did_not_time_out_control"
                    return
                if state.prefill_marks.get(timeout=2) != at:
                    state.error = "watchdog_mark_did_not_match_progress"
                    return
            state.now = 2.2  # Output starts after the original first-output budget.
            frame({"reasoning_content": "Private fixture reasoning."})
            frame({"content": REPLY})
            frame({}, "stop")
            frame(usage={"prompt_tokens": 128, "completion_tokens": 8, "total_tokens": 136})
            self.chunk(b"data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (Empty, OSError):
            state.error = "scripted_stream_interrupted"
        finally:
            self.close_connection = True


@contextmanager
def listen(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def run_trial(opencode, root, *, opt_in):
    root.mkdir()
    gateway = runpy.run_path(str(ROOT / "scripts/hos-gateway"))
    state = SimpleNamespace(now=0.0, opt_in=opt_in, requests=[], marks=[], output_at=None, error=None,
                            watchdog_done=threading.Event(), streaming=threading.Event(), prefill_marks=Queue())

    class ObservedWatchdog(gateway["RequestWatchdog"]):
        def __init__(self, *args):
            super().__init__(*args, clock=lambda: state.now)

        def set_streaming(self, streaming):
            super().set_streaming(streaming)
            if streaming:
                state.streaming.set()

        def mark_prefill(self):
            previous = self.last_prefill
            super().mark_prefill()
            if self.last_prefill != previous:
                state.marks.append(self.last_prefill)
                state.prefill_marks.put(self.last_prefill)

        def mark(self):
            if not self.first_seen:
                state.output_at = state.now
            super().mark()

        def _run(self):
            try:
                super()._run()
            finally:
                state.watchdog_done.set()

    with listen(FakeGufo) as upstream:
        upstream.state = state
        hos = SimpleNamespace(PORTS={"gpu": upstream.server_port}, METRICS=root / "metrics.jsonl",
                              preempt_requested=lambda _: False)
        lane = gateway["Lane"](hos, "gpu")
        lane.owner_running = lambda: True  # Private fake upstream; never start a model service.
        handler = type("PrivatePrefillGateway", (gateway["Handler"],), {"lane": lane, "watchdog_config": DEADLINES})
        with patch.dict(gateway["Handler"].proxy.__globals__, RequestWatchdog=ObservedWatchdog), listen(handler) as proxy:
            if opt_in:
                env = fixture_env(root, proxy.server_port)
                config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
                config["providers"]["fixture"]["models"]["worker"]["body"] = {"return_progress": True}
                env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
                result = subprocess.run([opencode, "run", "--standalone", "--format", "json", "--title", "HOS prefill", PROMPT],
                                        cwd=root, env=env, capture_output=True, text=True, timeout=15)
                fail_unless(result.returncode == 0, "OpenCode did not complete the private prefill turn")
                events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
                finishes = [event["part"]["reason"] for event in events if event["type"] == "step_finish"]
                visible = "".join(event["part"]["text"] for event in events if event["type"] == "text")
                fail_unless(finishes == ["stop"] and visible == REPLY, "OpenCode did not show the exact completed reply")
            else:
                control = HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
                try:
                    control.request("POST", ROUTE, json.dumps({"model": MODEL, "stream": True,
                                                              "messages": [{"role": "user", "content": PROMPT}]}),
                                    {"Content-Type": "application/json"})
                    with control.getresponse() as response:
                        fail_unless(response.status == 200, "the control did not start a stream")
                        try:
                            response.read()
                        except IncompleteRead as exc:
                            fail_unless(b'"phase": "first_output"' in exc.partial, "wrong watchdog terminal reason")
                        else:
                            raise RuntimeError("the control stream did not fail closed")
                finally:
                    control.close()
            deadline = time.monotonic() + 2
            while lane.passthrough_active and time.monotonic() < deadline:
                time.sleep(.01)
            fail_unless(not lane.passthrough_active and state.error is None and state.requests == [opt_in],
                        f"scripted gateway request did not settle: {state.error or 'scope or request count'}")
    metric, = map(json.loads, hos.METRICS.read_text().splitlines())
    if opt_in:
        fail_unless(state.marks == [at for at, _ in PROGRESS] and state.output_at > DEADLINES["first_output"]
                    and metric["status"] == 200 and metric["prompt_tokens"] == 128 and metric["completion_tokens"] == 8
                    and "watchdog_phase" not in metric, "real watchdog did not extend and finish the opted-in turn")
        return {"native_requests": 1, "prefill_marks_s": state.marks, "first_output_s": state.output_at,
                "exact_visible_reply": True, "terminal_usage": [metric["prompt_tokens"], metric["completion_tokens"]]}
    fail_unless(state.marks == [] and state.output_at is None and metric["status"] == 504
                and metric["watchdog_phase"] == "first_output", "control received an unapproved progress extension")
    return {"native_requests": 1, "prefill_marks_s": [], "watchdog_phase": "first_output"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not Path(args.opencode).is_absolute():
        parser.error("use the absolute installed OpenCode V2 executable")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return subprocess.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                               "--tmpfs", "/run/user", "--", sys.executable, str(Path(__file__).resolve()),
                               "--opencode", args.opencode, "--outside-netns", os.readlink("/proc/self/ns/net")],
                              timeout=30).returncode
    if (args.outside_netns == os.readlink("/proc/self/ns/net") or {name for _, name in socket.if_nameindex()} != {"lo"}
            or any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))):
        raise ValueError("private prefill fixture needs loopback-only networking and no accelerator nodes")
    with tempfile.TemporaryDirectory(prefix="hos-opencode-prefill-") as temp:
        root = Path(temp)
        version_env = fixture_env(root, 1)
        version = subprocess.check_output([args.opencode, "--version"], env=version_env, cwd=root, text=True, timeout=5).strip()
        fail_unless(version.startswith("opencode v2."), "fixture requires native OpenCode V2")
        evidence = {"opencode": version, "provider": "scripted_cpu_gufo", "first_output_deadline_s": DEADLINES["first_output"],
                    "opted_in_opencode": run_trial(args.opencode, root / "opted-in", opt_in=True),
                    "unopted_http_control": run_trial(args.opencode, root / "control", opt_in=False)}
    print(json.dumps({"verified": True, **evidence}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
