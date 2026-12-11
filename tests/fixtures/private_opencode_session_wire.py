#!/usr/bin/env python3
"""Compare installed OpenCode session identity on a private native HOS gateway wire."""

import argparse
from contextlib import ExitStack, closing
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from native_opencode_readiness import fixture_env
from private_hos_recovery import fail_unless
from private_opencode_prefill import listen


ROOT = Path(__file__).resolve().parents[2]
MODEL = "hos-qwen4"
ROUTE = "/v1/chat/completions"
PROMPT = "Reply with the synthetic cache receipt."
REPLY = "Private cache receipt."
CACHE_RECEIPTS = (0, 11, 13, 17, None, 19)
SESSION_HEADERS = ("x-opencode-session", "x-opencode-session-id", "x-session-affinity", "x-session-id")
DIGEST_FIELD = "reported_opencode_session_sha256"


def header_values(headers):
    return {key.lower(): tuple(headers.get_all(key)) for key in headers.keys()}


class CacheProvider(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if self.path != ROUTE or not 1 <= length <= 128 * 1024 or len(self.server.observed) >= len(CACHE_RECEIPTS):
            return self.send_error(400)
        request = json.loads(self.rfile.read(length))
        if request.get("model") != MODEL or request.get("stream") is not True:
            return self.send_error(400)
        cached = CACHE_RECEIPTS[len(self.server.observed)]
        self.server.observed.append((header_values(self.headers), {key: value for key, value in request.items()
                                    if key not in ("messages", "tools")}))
        base = {"id": "chatcmpl-cache-fixture", "object": "chat.completion.chunk", "created": 1, "model": MODEL}
        final = {"choices": [], "usage": {"prompt_tokens": 30, "completion_tokens": 6, "total_tokens": 36}}
        if cached is not None:
            final["usage"]["prompt_tokens_details"] = {"cached_tokens": cached}
            final["timings"] = {"cache_n": cached}
        events = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": REPLY}, "finish_reason": None}]},
                  {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}, final]
        data = b"".join(b"data: " + json.dumps({**base, **event}).encode() + b"\n\n" for event in events) + b"data: [DONE]\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def turn(opencode, checkout, env, session, *, prompt=PROMPT, reply=REPLY, timeout=15):
    command = [opencode, "run", "--standalone", "--format", "json", "--archived", "--title", "Private cache session",
               *(["--session", session] if session else []), prompt]
    result = subprocess.run(command, cwd=checkout, env=env, capture_output=True, text=True, timeout=timeout, check=True)
    events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
    session_ids = {row["sessionID"] for row in events if row.get("sessionID")}
    visible = "".join(row["part"]["text"] for row in events if row["type"] == "text")
    stops = [row["part"] for row in events if row["type"] == "step_finish"]
    fail_unless(len(session_ids) == 1 and len(stops) == 1 and stops[0]["reason"] == "stop" and visible == reply,
                "the native CLI did not expose one completed session turn")
    return session_ids.pop(), stops[0]["tokens"]["cache"]["read"]


def analyze(observed, known_session_ids):
    keys = sorted(set().union(*(row.keys() for row in observed)))
    matched = [key for key in keys if all(row.get(key) in (sid, (sid,)) for row, sid in zip(observed, known_session_ids, strict=True))]
    identity_like = [key for key in keys if any(term in key.lower() for term in ("request", "session", "thread", "cache", "location", "project"))]
    return {"keys": keys, "exact_native_session_fields": matched,
            "identity_like_value_counts": {key: len({json.dumps(row[key], sort_keys=True) for row in observed if key in row})
                                            for key in identity_like}}


def send_conflicting_aliases(port, a, b):
    headers = dict.fromkeys(SESSION_HEADERS, a)
    headers["x-session-id"] = b
    body = {"model": MODEL, "stream": True, "messages": [{"role": "user", "content": "Private ambiguous identity"}]}
    with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as client:
        client.request("POST", ROUTE, json.dumps(body), {**headers, "Content-Type": "application/json"})
        with client.getresponse() as response:
            fail_unless(response.status == 200 and b"data: [DONE]" in response.read(16384),
                        "conflicting caller attribution impaired the inference request")


def run(opencode, root):
    gateway = runpy.run_path(str(ROOT / "scripts/hos-gateway"))
    inbound = []

    class ObservedGateway(gateway["Handler"]):
        def do_POST(self):
            inbound.append(header_values(self.headers))
            return super().do_POST()

    with ExitStack() as stack:
        upstream = stack.enter_context(listen(CacheProvider))
        upstream.observed = []
        hos = SimpleNamespace(PORTS={"gpu": upstream.server_port}, METRICS=root / "metrics.jsonl",
                              MODELS={"gpu": MODEL}, preempt_requested=lambda _: False)
        lane = gateway["Lane"](hos, "gpu")
        lane.owner_running = lambda: True  # Private scripted provider; no accelerator or service start.
        ObservedGateway.lane = lane
        proxy = stack.enter_context(listen(ObservedGateway))
        env = fixture_env(root, proxy.server_port)
        config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        config["model"], config["small_model"] = "hos-gpu/worker", "hos-gpu/small"
        config["providers"]["hos-gpu"] = config["providers"].pop("fixture")
        config["providers"]["hos-gpu"]["models"]["worker"]["modelID"] = MODEL
        config["policies"][-1]["resource"] = "hos-gpu"
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
        checkout = root / "checkout"
        checkout.mkdir()
        cold_a, cold_b = turn(opencode, checkout, env, None), turn(opencode, checkout, env, None)
        warm_a, warm_b = turn(opencode, checkout, env, cold_a[0]), turn(opencode, checkout, env, cold_b[0])
        no_cache_a = turn(opencode, checkout, env, cold_a[0])
        ids, cached = zip(cold_a, cold_b, warm_a, warm_b, no_cache_a, strict=True)
        a, b = ids[:2]
        fail_unless(a != b and ids == (a, b, a, b, a) and cached[:4] == CACHE_RECEIPTS[:4],
                    "two native sessions did not preserve resumed identity and per-turn synthetic cache evidence")
        send_conflicting_aliases(proxy.server_port, a, b)
        fail_unless(len(inbound) == len(upstream.observed) == len(CACHE_RECEIPTS), "unexpected provider request count")
    receipts = [json.loads(line) for line in hos.METRICS.read_text().splitlines()]
    measured = [row.get("cached_tokens") for row in receipts]
    associated = [row.get(DIGEST_FIELD) for row in receipts]
    fail_unless(tuple(measured) == CACHE_RECEIPTS and "cached_tokens" not in receipts[4]
                and all(row["status"] == 200 for row in receipts)
                and associated == [*(hashlib.sha256(sid.encode("ascii")).hexdigest() for sid in ids), None]
                and DIGEST_FIELD not in receipts[-1] and not any(sid in json.dumps(receipts) for sid in ids),
                "gateway metrics lost cache provenance or recorded an ambiguous or raw session ID")
    version = subprocess.check_output([opencode, "--version"], env=env, text=True, timeout=5).strip()
    headers, bodies = zip(*upstream.observed[:-1], strict=True)
    inbound_analysis, upstream_analysis = analyze(inbound[:-1], ids), analyze(headers, ids)
    fail_unless(inbound_analysis["exact_native_session_fields"] == upstream_analysis["exact_native_session_fields"]
                == sorted(SESSION_HEADERS), "native session headers differed across gateway transport")
    return {"verified": True, "opencode": version, "sessions": 2, "native_turns": len(ids),
            "same_checkout_and_profile": True, "provider": "private_scripted_sse",
            "gateway_inbound_headers": inbound_analysis, "upstream_headers": upstream_analysis,
            "upstream_body_without_prompt_or_tools": analyze(bodies, ids),
            "native_cache_reads": cached, "attributed_gateway_cache_reads": measured[:-1],
            "reported_session_order": ["A", "B", "A", "B", "A"], "raw_session_ids_persisted": False,
            "ambiguous_request": {"status": receipts[-1]["status"], "cache_reads": measured[-1], "attributed": False},
            "gateway_metric_fields": sorted(set().union(*(row.keys() for row in receipts)))}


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
                               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run/user",
                               "--", sys.executable, "-B", str(Path(__file__).resolve()), "--opencode", args.opencode,
                               "--outside-netns", os.readlink("/proc/self/ns/net")], timeout=35).returncode
    if (args.outside_netns == os.readlink("/proc/self/ns/net") or {name for _, name in socket.if_nameindex()} != {"lo"}
            or any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))):
        raise ValueError("session wire fixture requires private loopback and no accelerator nodes")
    with tempfile.TemporaryDirectory(prefix="hos-native-session-wire-") as temp:
        print(json.dumps(run(args.opencode, Path(temp)), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
