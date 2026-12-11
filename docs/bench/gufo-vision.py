#!/usr/bin/env python3
"""Score public HOS visual fixtures against a reserved, already-ready managed Gufo service."""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time


HERE = Path(__file__).resolve().parent
MODEL = "hos-qwen4"
GUFO = ("127.0.0.1", 18080)
ROUTE = "/v1/chat/completions"
WIRE_LIMIT = 256 << 10
WORKING_WIRE_LIMIT = 768 << 10
WORKING_TOKEN_RANGE = (95000, 110000)
HIGH_CONTEXT = 524288
WORKING_PROFILES = {
    262144: {"cases": ("working_image_seed", "working_visual_recall"), "token_range": WORKING_TOKEN_RANGE,
             "wire_limit": WORKING_WIRE_LIMIT, "generation_timeout": 85, "client_timeout": 105},
    HIGH_CONTEXT: {"cases": ("working_image_seed", "working_high_visual_recall"), "token_range": (300000, 350000),
                   "wire_limit": 2 << 20, "generation_timeout": 360, "client_timeout": 405},
}
PROJECTOR_SHA256 = "db3ccef727493272bd338ca87a3e186caaf5fe442118de1c561f7e07ac15a70e"
IMAGES = {
    "dashboard": ("6cc54d64c4ccd1966bc0162d94bce571e30b319e23244bce727f6c4fdfe458cf", (960, 540)),
    "routing": ("fd16a615113a921c144284ff5fd974c1b2e8826b723388b5a154fa89dab94b1f", (960, 540)),
    "latency": ("89337871e1fc0f739c541108ce916477e29f1f3588a1183ab8d15f578853ce74", (960, 600)),
}
CASES = {
    "text": ((), "For this text-only control set status to the exact string route-ok.", {"status": "route-ok"}),
    "screenshot": (("dashboard",), "Read the exact run receipt as receipt. Give the number of active slots as "
                   "active, the number of queued requests as queued, and the backend status as status.",
                   {"receipt": "HOS-VS-27", "active": 1, "queued": 3, "status": "READY"}),
    "diagram": (("routing",), "Follow the arrows. Give the label immediately after OpenCode as first_hop, the "
                "label whose outgoing arrow directly enters SSD Cache as cache_upstream, and the inactive "
                "lane's label as inactive.", {"first_hop": "Gateway", "cache_upstream": "Gufo", "inactive": "NPU"}),
    "plot": (("latency",), "Read Cold as cold_ms, Warm as warm_ms, and subtract Warm from Cold as savings_ms. "
             "Use integer milliseconds.", {"cold_ms": 900, "warm_ms": 300, "savings_ms": 600}),
    "mixed": (("dashboard", "latency"), "Read the receipt and queued requests from the dashboard as receipt "
              "and queued, and compute Cold minus Mixed from the chart as mixed_savings_ms. The order of the "
              "images can vary.", {"receipt": "HOS-VS-27", "queued": 3, "mixed_savings_ms": 300}),
}
FOLLOWUPS = {
    "mixed_followup": ((), "Using earlier evidence, report the dashboard queue length as queued and whether Mixed "
                        "saved at least 250 milliseconds compared with Cold as the boolean met_target.",
                        {"queued": 3, "met_target": True}),
    "screenshot_followup": ((), "Using earlier evidence, combine the dashboard receipt and its backend status with a slash "
                             "and give the combined string as run_status.", {"run_status": "HOS-VS-27/READY"}),
    "diagram_followup": ((), "Using earlier evidence, join the first routing hop and the dashboard status with a slash "
                          "and give the combined string as route_status.", {"route_status": "Gateway/READY"}),
}
SUSTAINED_PAIRS = (("mixed", "mixed_followup"), ("screenshot", "screenshot_followup"), ("diagram", "diagram_followup"))
DUAL_RECALL = "working_peer_visual_recall"
WORKING_RECALL_QUESTION = ("Use the two earlier images. Give the dashboard receipt as receipt and the plotted "
                           "Warm latency in integer milliseconds as warm_ms. Give the audit_batch value from "
                           "the archive as batch.")
WORKING_CASES = {
    "working_image_seed": (("dashboard", "latency"), "Keep these two images available for the next turn. Set status to "
                           "the exact string acknowledged. Do not transcribe or describe either image.",
                           {"status": "acknowledged"}),
    "working_visual_recall": ((), WORKING_RECALL_QUESTION, {"receipt": "HOS-VS-27", "warm_ms": 300, "batch": "cobalt-693"}),
    DUAL_RECALL: ((), WORKING_RECALL_QUESTION, {"receipt": "HOS-VS-27", "warm_ms": 300, "batch": "vermilion-408"}),
    "working_high_visual_recall": ((), "Use the two earlier images. Give the dashboard receipt as receipt and the "
                                    "plotted Warm latency in integer milliseconds as warm_ms. Give the distinct "
                                    "audit_region and archive_batch values from the archive.",
                                   {"receipt": "HOS-VS-27", "warm_ms": 300,
                                    "audit_region": "amber-472", "archive_batch": "indigo-825"}),
}
SAMPLING = {"reasoning_effort": "high", "temperature": 1.0, "top_p": 0.95, "top_k": 20,
            "max_completion_tokens": 2048, "stream": False, "response_format": {"type": "json_object"}}


def load_images():
    parts = {}
    for name, (digest, dimensions) in IMAGES.items():
        path = HERE / "vision-fixtures" / (name + ".png")
        with path.open("rb") as stream:
            raw = stream.read((64 << 10) + 1)
        if (len(raw) > 64 << 10 or not raw.startswith(b"\x89PNG\r\n\x1a\n")
                or hashlib.sha256(raw).hexdigest() != digest or struct.unpack(">II", raw[16:24]) != dimensions):
            raise ValueError(f"fixture image failed its digest or dimension check: {name}")
        parts[name] = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(raw).decode()}}
    return parts


def request(name, images, index):
    image_names, question, expected = (CASES | FOLLOWUPS | WORKING_CASES)[name]
    if index % 2:
        image_names = tuple(reversed(image_names))
    prompt = (question + " Only use the provided evidence. Return one JSON object with exactly these keys: "
              + ", ".join(expected) + ". Use label capitalization as shown, integers without units, and null if unknown.")
    if name in ("working_visual_recall", DUAL_RECALL):
        chunk = " note" * 50000
        prompt = "[archive]" + chunk + f"\naudit_batch={expected['batch']}\n" + chunk + "\n[/archive]\n" + prompt
    elif name == "working_high_visual_recall":
        chunk = " note" * 80000
        prompt = ("[archive]" + chunk + "\naudit_region=amber-472\n" + chunk * 2
                  + "\narchive_batch=indigo-825\n" + chunk + "\n[/archive]\n" + prompt)
    content = [{"type": "text", "text": prompt}, *(images[key] for key in image_names)] if image_names else prompt
    payload = {"model": MODEL, "messages": [{"role": "user", "content": content}], "seed": 41731 + index, **SAMPLING}
    if name == "working_image_seed":
        payload["reasoning_effort"] = "none"
    return payload


def score(text, expected):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate key")
        return result

    try:
        answer = json.loads(text, object_pairs_hook=unique) if isinstance(text, str) and len(text) <= 4096 else None
    except (ValueError, RecursionError):
        answer = None
    valid = isinstance(answer, dict) and answer.keys() == expected.keys()
    checks = {key: bool(valid and type(answer[key]) is type(value) and answer[key] == value)
              for key, value in expected.items()}
    return {"format_valid": valid, "facts": checks, "earned": sum(checks.values()), "possible": len(expected)}


def score_response(name, reply):
    choices = reply.get("choices") if isinstance(reply, dict) and reply.get("error") is None else None
    choice = choices[0] if isinstance(choices, list) and len(choices) == 1 and isinstance(choices[0], dict) else {}
    message = choice.get("message")
    answer = message.get("content") if isinstance(message, dict) and choice.get("finish_reason") == "stop" else None
    result = score(answer, (CASES | FOLLOWUPS | WORKING_CASES)[name][2])
    usage = reply.get("usage", {}) if isinstance(reply, dict) else {}
    usage = usage if isinstance(usage, dict) else {}
    for key in ("prompt_tokens", "completion_tokens"):
        value = usage.get(key)
        result[key] = value if type(value) is int and value >= 0 else None
    return result


def load_hos():
    loader = importlib.machinery.SourceFileLoader("hos_vision_bench", str(HERE.parents[1] / "scripts/hos"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def validate_props(props, context, slots, model_path):
    if not isinstance(props, dict):
        raise ValueError("invalid managed Gufo properties")
    settings, modalities = props.get("default_generation_settings"), props.get("modalities")
    if (props.get("model_alias") != MODEL or props.get("model_path") != model_path
            or type(props.get("total_slots")) is not int or props["total_slots"] != slots
            or not isinstance(settings, dict) or type(settings.get("n_ctx")) is not int or settings["n_ctx"] != context
            or not isinstance(modalities, dict) or modalities.get("vision") is not True
            or not re.search(r"\b0\.41\.0\b", str(props.get("build_info", "")))):
        raise ValueError("running Gufo properties do not match the pinned Q8 vision candidate")


def validate_launch(argv, speculative, projector, *, caches_disabled=False):
    for flag, value in ((b"--speculative", speculative.encode()), (b"--mmproj", projector.encode())):
        if argv.count(flag) != 1 or argv[argv.index(flag) + 1:argv.index(flag) + 2] != [value]:
            raise ValueError("managed GPU command does not match the configured vision and speculation profile")
    if caches_disabled and (argv.count(b"--cache-ram-bytes") != 1
                            or argv[argv.index(b"--cache-ram-bytes") + 1:][:1] != [b"off"]
                            or any(flag in argv for flag in (b"--cache-ram-reserve-bytes", b"--cache-disk", b"--cache-disk-bytes"))):
        raise ValueError("512K working-context vision requires disabled RAM and SSD checkpoints")


def verify_candidate(hos, args):
    try:
        hos.require_exclusive_experiment_fds()
    except RuntimeError as exc:
        raise ValueError("live vision requires inherited HOS exclusive experiment leases") from exc
    profile = os.environ.get("HOS_HOST_ENV", "")
    if not Path(profile).is_absolute():
        raise ValueError("live vision requires the absolute HOS_HOST_ENV of the managed candidate")
    runtime = subprocess.check_output(["systemctl", "--user", "show", "hos-gpu.service",
                                       "--property=ActiveState,InvocationID,MainPID"], text=True, timeout=5)
    fields = dict(line.split("=", 1) for line in runtime.splitlines() if "=" in line)
    pid = int(fields.get("MainPID", "0"))
    if fields.get("ActiveState") != "active" or fields.get("InvocationID") != args.invocation or pid <= 0:
        raise ValueError("specified managed GPU service invocation is not active")
    process = Path(f"/proc/{pid}")
    if os.fsencode("HOS_HOST_ENV=" + profile) not in (process / "environ").read_bytes().split(b"\0"):
        raise ValueError("managed GPU invocation was started with a different host profile")
    env = hos.host_env()
    if (hos.gpu_quantization(env), hos.gpu_context(env), hos.gpu_sessions(env), hos.gpu_speculative(env)) != (
            "q8", args.context, args.slots, args.speculative):
        raise ValueError("private HOS profile does not match the requested Q8 arm")
    high = args.working_context and args.context == HIGH_CONTEXT
    if high and (hos.gpu_cache_ram_gib(env) != 0 or hos.gpu_cache_disk_gib(env) != 0
                 or hos.gpu_cache_ram_reserve_gib(env) is not None):
        raise ValueError("512K working-context vision requires disabled RAM and SSD checkpoints")
    projector = hos.gpu_vision_projector(env)
    if projector is None or projector.stat().st_size != 902822144:
        raise ValueError("candidate needs the verified Qwen4 BF16 projector")
    with projector.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != PROJECTOR_SHA256:
            raise ValueError("candidate projector SHA-256 does not match the verified Qwen4 BF16 file")
    validate_launch((process / "cmdline").read_bytes().split(b"\0"), args.speculative,
                    "/models/" + env["GUFO_MMPROJ_REL"], caches_disabled=high)
    ready, _ = hos.gufo_probe("/ready")
    status, data = hos.gufo_probe("/props")
    if ready != 200 or status != 200 or data is None:
        raise ValueError("managed Gufo must already be ready on the native loopback route")
    validate_props(json.loads(data), args.context, args.slots, "/models/" + env["GUFO_MODEL_REL"])
    return max(16, hos.mem_floor_gib(env))


def post(payload, timeout=90):
    encoded = json.dumps(payload).encode()
    if len(encoded) > 256 << 10:
        raise ValueError("request exceeds the visual fixture bound")
    with closing(HTTPConnection(*GUFO, timeout=timeout)) as conn:
        conn.connect()
        sock = conn.sock
        expired = threading.Event()

        def abort():
            expired.set()
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        clock = threading.Timer(timeout, abort)
        clock.daemon = True
        clock.start()
        try:
            conn.request("POST", ROUTE, body=encoded, headers={"Content-Type": "application/json"})
            with conn.getresponse() as res:
                body = res.read((256 << 10) + 1) if res.status == 200 else b""
                if expired.is_set():
                    raise TimeoutError("visual request exceeded its deadline")
                if res.status != 200 or len(body) > 256 << 10:
                    return res.status, None
                return res.status, json.loads(body)
        finally:
            clock.cancel()


def load_wire_tools():
    spec = importlib.util.spec_from_file_location("vision_chat_wire", HERE / "gufo-token-count.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


WIRE = load_wire_tools()


def user_parts(content):
    if isinstance(content, str):
        return [content], []
    texts, images = [], []
    for part in content:
        if part["type"] == "text":
            texts.append(part["text"])
        elif part["type"] == "image_url":
            images.append(part["image_url"]["url"])
        else:
            raise ValueError("unsupported user part")
    return texts, images


def validate_chat(payload, expected):
    cap = expected["max_completion_tokens"]
    for key in ("max_tokens", "max_completion_tokens"):
        if key in payload and (type(payload[key]) is not int or payload[key] != cap):
            raise ValueError("unexpected effective token limit")
    if not any(key in payload for key in ("max_tokens", "max_completion_tokens")):
        raise ValueError("missing completion limit")
    settings = ("temperature", "top_p", "top_k", "seed", "reasoning_effort", "response_format", "reasoning_budget_tokens")
    if (payload.get("model") != MODEL or payload.get("stream") is not True
            or payload.get("stream_options", {}).get("include_usage") is not True
            or payload.get("tools") or any(payload.get(key) != expected.get(key) for key in settings)):
        raise ValueError("unexpected chat settings")
    messages = payload["messages"]
    if not isinstance(messages, list) or not messages or messages[-1]["role"] != "user" or any(
            row["role"] not in ("system", "developer", "user", "assistant") or row.get("tool_calls") for row in messages):
        raise ValueError("unexpected chat history")
    received = [user_parts(row["content"]) for row in messages if row["role"] == "user"]
    sent = [user_parts(row["content"]) for row in expected["messages"] if row["role"] == "user"]
    if received != sent:
        raise ValueError("unexpected fixture prompts or attachments")


def validate_working_history(payload, expected):
    history = [row for row in payload["messages"] if row["role"] in ("user", "assistant")]
    if [row["role"] for row in history] != ["user", "assistant", "user"]:
        raise ValueError("unexpected working vision history roles")
    assistant = history[1]
    texts, images = user_parts(assistant["content"])
    if (images or "".join(texts) != expected["messages"][1]["content"] or any(
            value for key, value in assistant.items() if key not in ("role", "content"))):
        raise ValueError("unexpected working vision history reply")


def native_terminal(raw, cap, evidence):
    content = []
    finishes = ("stop", "length", "tool_calls", "content_filter", "function_call")
    for event in WIRE.stream_events(raw):
        usage = event.get("usage")
        if usage is not None:
            if evidence["completion_tokens"] is not None or not isinstance(usage, dict):
                raise WIRE.ProbeFailure("native_usage_malformed")
            prompt, completion, total = (usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens"))
            if any(type(value) is not int or value < 0 for value in (prompt, completion, total)) or (
                    prompt + completion != total or completion > cap):
                raise WIRE.ProbeFailure("native_usage_malformed")
            evidence.update(prompt_tokens=prompt, completion_tokens=completion)
        choices = event.get("choices", [])
        if choices == []:
            continue
        if (not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)
                or type(choices[0].get("index")) is not int or choices[0]["index"] != 0
                or evidence["finish_reason"] is not None):
            raise WIRE.ProbeFailure("native_choice_malformed")
        choice = choices[0]
        delta = choice.get("delta", {})
        text = delta.get("content")
        if delta.get("tool_calls") or delta.get("function_call") or (text is not None and not isinstance(text, str)):
            raise WIRE.ProbeFailure("native_delta_malformed")
        if text:
            content.append(text)
        finish = choice.get("finish_reason")
        if finish is not None:
            evidence["finish_reason"] = finish if finish in finishes else "other"
    evidence["stream_done"] = True
    if evidence["finish_reason"] is None:
        raise WIRE.ProbeFailure("native_finish_missing")
    if evidence["completion_tokens"] is None:
        raise WIRE.ProbeFailure("native_usage_missing")
    text = "".join(content).strip()
    evidence["visible_chars"] = len(text)
    return hashlib.sha256(text.encode()).hexdigest()


class VisionChatRelay(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *_):
        pass

    def send_body(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        self.send_body(200, "application/json", json.dumps({"object": "list", "data": [{"id": MODEL, "object": "model"}]}).encode())

    def do_POST(self):
        turn, expected = self.server.evidence, self.server.expected
        context = self.server.count_context
        working = WORKING_PROFILES.get(context)
        limit = working["wire_limit"] if working else WIRE_LIMIT
        turn["attempted_posts"] += 1
        if turn["attempted_posts"] != 1:
            turn["duplicate_request"] = True
            return self.send_error(409)
        if self.path != ROUTE:
            turn["error"] = "request_route_mismatch"
            return self.send_error(404)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= limit:
                raise ValueError("invalid request size")
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("incomplete request")
            payload = WIRE.decode(raw)
            validate_chat(payload, expected)
            if context is not None:
                validate_working_history(payload, expected)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, WIRE.ProbeFailure):
            turn["error"] = "request_scope_mismatch"
            return self.send_error(400)
        cap = expected["max_completion_tokens"]
        turn.update(request_sha256=hashlib.sha256(raw).hexdigest(), request_body_bytes=length, completion_cap=cap)
        if context is not None:
            try:
                count = WIRE.rendered_count(WIRE.post(self.server.upstream_port, WIRE.COUNT_ROUTE, raw, 10,
                                                      max_request=limit))
            except WIRE.ProbeFailure as exc:
                turn.update(error=exc.outcome, count_http_status=exc.status)
                return self.send_error(502)
            turn.update(count_http_status=200, counted_prompt_tokens=count, context_headroom_tokens=context - count)
            low, high = working["token_range"]
            if not low <= count <= high or context - count < cap:
                turn["error"] = "working_context_out_of_range"
                return self.send_error(400)
        turn["native_requests"] = 1
        try:
            timeout = working["generation_timeout"] if working else 85
            result = WIRE.post(self.server.upstream_port, ROUTE, raw, timeout, max_request=limit)
        except WIRE.ProbeFailure as exc:
            turn.update(error=exc.outcome, http_status=exc.status)
            return self.send_error(502)
        turn["http_status"] = 200
        try:
            self.server.reply_digest = native_terminal(result, cap, turn)
        except WIRE.ProbeFailure as exc:
            turn["error"] = exc.outcome
            return self.send_error(502)
        except (TypeError, AttributeError, RecursionError):
            turn["error"] = "native_stream_malformed"
            return self.send_error(502)
        if turn["finish_reason"] != "stop":
            turn["error"] = "native_finish_length" if turn["finish_reason"] == "length" else "native_finish_mismatch"
        elif context is not None and count != turn["prompt_tokens"]:
            turn["error"] = "working_context_count_mismatch"
            return self.send_error(502)
        self.send_body(200, "text/event-stream", result)


@contextmanager
def vision_relay(port, expected, *, count_context=None):
    if count_context is not None and count_context not in WORKING_PROFILES:
        raise ValueError("unsupported counted vision context")
    with HTTPServer(("127.0.0.1", 0), VisionChatRelay) as server:
        server.upstream_port, server.expected = port, expected
        server.count_context = count_context
        server.evidence = {"attempted_posts": 0, "native_requests": 0, "duplicate_request": False, "http_status": None,
                           "finish_reason": None, "stream_done": False, "prompt_tokens": None, "completion_tokens": None,
                           "error": None}
        server.reply_digest = None
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def opencode_receipt(raw, previous_session):
    if len(raw) > 256 << 10:
        raise ValueError("OpenCode receipt exceeds the fixture bound")
    events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    kinds = [event["type"] for event in events]
    if not kinds or kinds[0] != "step_start" or kinds[-1] != "step_finish" or set(kinds[1:-1]) != {"text"}:
        raise ValueError("OpenCode did not deliver one completed text reply")
    session = events[0]["sessionID"]
    if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session) or any(
            event["sessionID"] != session for event in events) or previous_session not in (None, session):
        raise ValueError("OpenCode session changed during continuation")
    finish = events[-1]["part"]
    tokens = finish.get("tokens", {})
    return session, {"choices": [{"finish_reason": finish.get("reason"), "message": {
        "content": "".join(event["part"]["text"] for event in events[1:-1])}}],
        "usage": {"prompt_tokens": tokens.get("input"), "completion_tokens": tokens.get("output")}}


class OpenCodeSession:
    def __init__(self, path, root, port, context, *, working_context=False):
        self.path, self.root, self.port, self.session = path, root, port, None
        self.context = context
        self.high_occupancy = working_context and context == HIGH_CONTEXT
        self.env = {"PATH": "/usr/bin:/bin", "TERM": "dumb", "LANG": "C.UTF-8", "HOME": str(root / "home")}
        for name in ("CONFIG_HOME", "CACHE_HOME", "DATA_HOME", "STATE_HOME", "RUNTIME_DIR"):
            self.env["XDG_" + name] = str(root / name.lower())
        for directory in (self.env["HOME"], *(value for key, value in self.env.items() if key.startswith("XDG_"))):
            Path(directory).mkdir(mode=0o700)
        for feature in ("AUTOUPDATE", "MODELS_FETCH", "FREE_MODELS", "PROJECT_CONFIG", "CLAUDE_CODE"):
            self.env["OPENCODE_DISABLE_" + feature] = "1"

    def reply(self, payload, *, count_prompt=False):
        self.last_native = None
        with vision_relay(self.port, payload, count_context=self.context if count_prompt else None) as relay:
            self.last_native = relay.evidence
            return self.request_relayed(payload, relay)

    def request_relayed(self, payload, relay):
        counted = WORKING_PROFILES.get(relay.count_context)
        model = {"modelID": MODEL, "name": "Private HOS vision qualification",
                 "capabilities": {"input": ["text", "image"], "output": ["text"], "tools": False},
                 "limit": {"context": self.context, "output": payload["max_completion_tokens"]},
                 "body": {key: payload[key] for key in (
                     "reasoning_effort", "temperature", "top_p", "top_k", "seed", "response_format", "reasoning_budget_tokens")
                          if key in payload}}
        model["body"]["stream_options"] = {"include_usage": True}
        settings = {"baseURL": f"http://127.0.0.1:{relay.server_port}/v1", "apiKey": "local-unused"}
        if relay.count_context == HIGH_CONTEXT:
            # The relay validates the complete stream before returning headers.
            settings["headerTimeout"] = (counted["client_timeout"] - 15) * 1000
        config = {"model": "hos-gpu/worker", "small_model": "hos-gpu/worker", "default_agent": "vision-check",
                  "providers": {"hos-gpu": {"name": "Private HOS Gufo", "package": "@opencode/ai/providers/openai-compatible",
                                           "settings": settings,
                                           "models": {"worker": model}}},
                  "agents": {"vision-check": {"mode": "primary", "steps": 2,
                                              "permissions": [{"action": "*", "resource": "*", "effect": "deny"}]}},
                  "policies": [{"action": "provider.use", "resource": "*", "effect": "deny"},
                               {"action": "provider.use", "resource": "hos-gpu", "effect": "allow"}]}
        if self.high_occupancy:
            # Use the managed 512K compaction settings for the private session.
            # The generic standalone defaults requested a summary at ~322K.
            model["limit"]["input"] = self.context - payload["max_completion_tokens"]
            config["compaction"] = {"auto": True, "background": False, "buffer": "15%", "keep": {"tokens": 32000}}
        argv = [str(self.path), "run", "--standalone", "--format", "json", "--title", "HOS Vision Qualification"]
        if self.session is not None:
            argv += ["--session", self.session]
        content = payload["messages"][-1]["content"]
        if isinstance(content, list):
            prompt = content[0]["text"]
            for image in content[1:]:
                url = image["image_url"]["url"]
                raw = base64.b64decode(url.removeprefix("data:image/png;base64,"), validate=True)
                attachment = self.root / (hashlib.sha256(raw).hexdigest() + ".png")
                if not attachment.exists():
                    attachment.write_bytes(raw)
                argv += ["--file", str(attachment)]
        else:
            prompt = content
        argv += ["--"]
        if not counted:
            argv.append(prompt)
        result = subprocess.run(argv, input=prompt.encode() if counted else None, cwd=self.root,
                                timeout=counted["client_timeout"] if counted else 95, capture_output=True,
                                env={**self.env, "OPENCODE_CONFIG_CONTENT": json.dumps(config)})
        if relay.evidence["duplicate_request"] or relay.evidence["error"] or relay.evidence["native_requests"] != 1:
            return None, None
        if result.returncode:
            return None, None
        session, reply = opencode_receipt(result.stdout, self.session)
        choice = reply["choices"][0]
        visible_digest = hashlib.sha256(choice["message"]["content"].strip().encode()).hexdigest()
        if choice["finish_reason"] != "stop" or visible_digest != relay.reply_digest:
            relay.evidence["error"] = "opencode_native_reply_mismatch"
            return None, None
        self.session = session
        return None, reply


def working_slot_counts(hos, expected_slots=1):
    slot_status, slot_body = hos.gufo_probe("/slots")
    metric_status, metric_body = hos.gufo_probe("/metrics")
    slots, metrics = hos.gufo_slot_totals(slot_body), hos.gufo_metric_totals(metric_body)
    if ((slot_status, metric_status) != (200, 200) or slots["slots"] != expected_slots
            or slots["processing_slots"] is None or metrics["queued_requests"] is None):
        raise ValueError("working-context arm requires matching slot and native queue telemetry")
    return {"processing": slots["processing_slots"], "queued": metrics["queued_requests"]}


def run(hos, args, images, floor, opencode=None, *, peer=None):
    working = WORKING_PROFILES[args.context] if getattr(args, "working_context", False) else None
    concurrent = peer is not None
    readings = [hos.mem_available_gib()]
    done = threading.Event()
    recalling = threading.Event()
    sample_failed = threading.Event()
    processing = []

    def sample():
        try:
            while not done.wait(0.25):
                readings.append(hos.mem_available_gib())
                if recalling.is_set():
                    processing.append(working_slot_counts(hos, args.slots)["processing"])
        except (OSError, ValueError, RuntimeError):
            sample_failed.set()

    def attempt(name, index, history=None, session=None):
        readings.append(hos.mem_available_gib())
        if hos.gufo_service_epoch() != ("active", args.invocation) or sample_failed.is_set() or min(readings) < floor:
            raise RuntimeError("candidate or HOS memory floor check failed")
        payload = request(name, images, index)
        budget = getattr(args, "reasoning_budget_tokens", None)
        if budget is not None and payload["reasoning_effort"] != "none":
            payload["reasoning_budget_tokens"] = budget
        if history is not None:
            payload["messages"] = [*history, *payload["messages"]]
        t0 = time.monotonic()
        try:
            if session is None:
                status, reply = post(payload)
            elif working and name in (working["cases"][-1], DUAL_RECALL):
                status, reply = session.reply(payload, count_prompt=True)
            else:
                status, reply = session.reply(payload)
            delivered = reply is not None and (status == 200 or session is not None)
            failure = "invalid_http_response" if session is None else "no_completed_reply"
            error = None if delivered else failure
        except (OSError, HTTPException, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError):
            status, reply, error = None, None, "transport_or_decode_error"
        result = {"case": name, "round": index + 1, "status": status, "error": error,
                  "wall_seconds": round(time.monotonic() - t0, 3), **score_response(name, reply)}
        if session is not None:
            native = session.last_native
            result["native_chat"] = native
            if native and native["duplicate_request"]:
                result["error"] = "duplicate_opencode_request"
            elif native and native["error"]:
                result["error"] = native["error"]
        if history is not None:
            user = payload["messages"][-1]
            result.update(history_messages=len(history), new_images=len(user["content"]) - 1
                          if isinstance(user["content"], list) else 0)
            if error is None and result["earned"] == result["possible"]:
                history.extend([user, {"role": "assistant", "content": reply["choices"][0]["message"]["content"]}])
        return result

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    sustained = getattr(args, "sustained", False)
    t0 = time.monotonic()
    initial_slots = final_slots = None
    try:
        results = []
        if working:
            initial_slots = working_slot_counts(hos, args.slots)
            if any(initial_slots.values()):
                raise ValueError("working-context arm requires an idle backend")
        if concurrent:
            histories = ([], [])
            clients = (opencode, peer)
            seed, recall = working["cases"]
            for label, (session, history) in enumerate(zip(clients, histories), 1):
                result = attempt(seed, label - 1, history, session)
                results.append({**result, "session": label})
                if result["error"] is not None or result["earned"] != result["possible"]:
                    break
            if len(results) == 2 and all(row["error"] is None and row["earned"] == row["possible"] for row in results):
                recalling.set()
                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(attempt, name, 1, history, session)
                               for name, history, session in zip((recall, DUAL_RECALL), histories, clients)]
                    results.extend({**future.result(), "session": label}
                                   for label, future in enumerate(futures, 1))
                recalling.clear()
        elif working or sustained:
            names = working["cases"] if working else [name for pair in SUSTAINED_PAIRS for name in pair]
            history = []
            for index, name in enumerate(names):
                result = attempt(name, index, history, opencode)
                results.append(result)
                if result["error"] is not None or result["earned"] != result["possible"]:
                    break
        else:
            for index in range(args.rounds):
                results.extend(attempt(name, index) for name in ("screenshot", "diagram", "plot"))
                if args.slots == 2:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        futures = [pool.submit(attempt, name, index) for name in ("text", "mixed")]
                        results.extend(future.result() for future in futures)
                else:
                    results.extend(attempt(name, index) for name in ("text", "mixed"))
        if working:
            deadline = time.monotonic() + 5
            final_slots = working_slot_counts(hos, args.slots)
            while any(final_slots.values()) and time.monotonic() < deadline:
                time.sleep(.25)
                final_slots = working_slot_counts(hos, args.slots)
    finally:
        done.set()
        sampler.join()
    readings.append(hos.mem_available_gib())
    if hos.gufo_service_epoch() != ("active", args.invocation):
        raise RuntimeError("managed GPU service changed during the fixture")
    expected_turns = len(working["cases"]) if working else len(SUSTAINED_PAIRS) * 2 if sustained else args.rounds * 5
    if concurrent:
        expected_turns *= 2
    passed = len(results) == expected_turns and not sample_failed.is_set() and min(readings) >= floor and all(
        result["error"] is None and result["earned"] == result["possible"] for result in results)
    working_receipt = {}
    if working:
        passed = passed and not any(final_slots.values())
        working_receipt = {"working_context": True, "initial_slots": initial_slots, "final_slots": final_slots,
                           "count_target_tokens": working["token_range"]}
    if concurrent:
        distinct = bool(opencode.session and peer.session and opencode.session != peer.session)
        peak_processing = max(processing, default=0)
        passed = passed and distinct and peak_processing == 2
        working_receipt.update(distinct_sessions=distinct, peak_processing_slots=peak_processing)
    return {"executed": True, "passed": passed, "invocation": args.invocation, "context": args.context,
            "slots": args.slots, "speculative": args.speculative, "minimum_host_mem_available_gib": min(readings),
            "memory_floor_gib": floor, "memory_sampling_failed": sample_failed.is_set(), "memory_samples": len(readings),
            "sustained": sustained, "transport": "opencode" if opencode is not None else "native_gufo",
            "expected_turns": expected_turns, "wall_seconds": round(time.monotonic() - t0, 3),
            "results": results, **working_receipt}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="use the already-reserved managed candidate")
    parser.add_argument("--invocation", help="active systemd InvocationID, required for --live")
    parser.add_argument("--context", type=int, choices=(262144, 524288), default=262144)
    parser.add_argument("--slots", type=int, choices=(1, 2), default=1)
    parser.add_argument("--speculative", choices=("dflash2", "mtp"), default="dflash2")
    parser.add_argument("--rounds", type=int, choices=range(1, 5))
    sessions = parser.add_mutually_exclusive_group()
    sessions.add_argument("--sustained", action="store_true", help="run three image and text pairs in one session")
    sessions.add_argument("--working-context", action="store_true",
                          help="counted visual continuations at 95–110K (256K MTP) or 300–350K (512K MTP)")
    parser.add_argument("--opencode", type=Path, help="absolute OpenCode V2 executable for a session workload")
    parser.add_argument("--reasoning-budget-tokens", type=int, help="cap reasoning in the selected session benchmark")
    args = parser.parse_args(argv)
    budget = args.reasoning_budget_tokens
    session_mode = args.sustained or args.working_context
    if budget is not None and (not session_mode or not 0 <= budget <= SAMPLING["max_completion_tokens"] - 128):
        parser.error("--reasoning-budget-tokens requires a session workload and at least 128 remaining completion tokens")
    if args.live != bool(args.invocation) or (args.invocation and not re.fullmatch(r"[a-f0-9]{32}", args.invocation)):
        parser.error("--live requires the already-running managed service --invocation")
    if session_mode and args.rounds is not None:
        parser.error("session workloads run once")
    if args.opencode is not None and (not args.live or not session_mode or not args.opencode.is_absolute()):
        parser.error("--opencode requires --live, a session workload and an absolute executable path")
    dual = args.working_context and args.slots == 2
    if args.working_context and (args.speculative != "mtp" or (dual and args.context != 262144)
                                 or (args.live and args.opencode is None)):
        parser.error("--working-context requires MTP and OpenCode for live execution; two slots require 256K")
    args.rounds = args.rounds or 2
    images = load_images()
    if args.live:
        hos = load_hos()
        floor = verify_candidate(hos, args)
        if args.opencode is None:
            result = run(hos, args, images, floor)
        else:
            with tempfile.TemporaryDirectory(prefix="hos-vision-opencode-") as temp:
                session = OpenCodeSession(args.opencode, Path(temp), GUFO[1], args.context,
                                          working_context=args.working_context)
                peer = None
                if dual:
                    peer_root = Path(temp, "peer")
                    peer_root.mkdir(mode=0o700)
                    peer = OpenCodeSession(args.opencode, peer_root, GUFO[1], args.context, working_context=True)
                result = run(hos, args, images, floor, session, peer=peer)
    else:
        selected = WORKING_CASES if args.working_context else CASES | FOLLOWUPS
        names = [name for pair in SUSTAINED_PAIRS for name in pair] if args.sustained else (
            WORKING_PROFILES[args.context]["cases"] if args.working_context else CASES)
        if dual:
            names = (*names, DUAL_RECALL)
        cases = {name: selected[name][2] for name in names}
        result = {"executed": False, "sustained": args.sustained, "cases": cases}
        if args.working_context:
            result.update(working_context=True, count_target_tokens=WORKING_PROFILES[args.context]["token_range"])
    sampling = {**SAMPLING, "stream": args.opencode is not None}
    if args.working_context:
        sampling["image_seed_reasoning_effort"] = "none"
    if budget is not None:
        sampling["reasoning_budget_tokens"] = budget
    print(json.dumps({"images": IMAGES, "sampling": sampling, **result}, indent=2))
    return 0 if result.get("passed", True) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"vision fixture: {exc}", file=sys.stderr)
        raise SystemExit(2)
