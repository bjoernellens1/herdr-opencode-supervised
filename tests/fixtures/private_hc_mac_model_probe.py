"""One fixed marker turn on an explicitly owned Mac oMLX listener."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import socket
import subprocess
import sys
import tempfile
import uuid


MODEL = "Qwen4-35B-A3B-UD-IQ2_XXS"
CONTEXT = 8192
MARKER = "LIME"
MAX_OUTPUT = 16
MAX_BODY = 64 * 1024
PROBE_TIMEOUT = 70
PI_PROBE_TIMEOUT = 100
MARKER_SHA256 = hashlib.sha256(MARKER.encode()).hexdigest()
PI_INPUTS = ("hos-plan-attribution", "mac-pi-omlx-smoke.py", "mac-pi-omlx-continuation.py")
PI_CHECKS = ("h1_resets", "h2_resets", "h3_stays_excluded", "fence_stays_excluded", "duplicate_still_refused")


def listener_pin(pid, port):
    if type(pid) is not int or pid <= 1 or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Mac oMLX requires a positive listener PID and a numeric TCP port")
    return {"listener_pid": pid, "listener_port": port}


def verify_listener(pid, port):
    listeners = subprocess.run(
        ["/usr/sbin/lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpn"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
    )
    fields = listeners.stdout.splitlines()
    if (listeners.returncode or {item for item in fields if item.startswith("p")} != {f"p{pid}"}
            or {item for item in fields if item.startswith("n")} != {f"n127.0.0.1:{port}"}):
        raise ValueError("Mac oMLX listener does not match the pinned PID and IPv4 loopback endpoint")


def request(connection, method, route, payload=None):
    body = json.dumps(payload) if payload is not None else None
    connection.request(method, route, body, {"Content-Type": "application/json"} if body else {})
    response = connection.getresponse()
    raw = response.read(MAX_BODY + 1)
    if response.status != 200 or len(raw) > MAX_BODY:
        raise ValueError(f"Mac oMLX {route} did not return a bounded HTTP 200 response")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("Mac oMLX response must be a JSON object")
    return result


def verify_witness(pin, witness):
    fixed = {**pin, "model": MODEL, "context_tokens": CONTEXT, "marker_sha256": MARKER_SHA256}
    if (not isinstance(witness, dict) or set(witness) != {*fixed, "completion_id", "usage"}
            or any(type(witness[key]) is not type(value) or witness[key] != value for key, value in fixed.items())
            or not isinstance(witness["completion_id"], str)
            or not re.fullmatch(r"chatcmpl-[A-Za-z0-9_-]{1,80}", witness["completion_id"])):
        raise ValueError("Mac oMLX evidence changed the pinned listener, model or exact marker")
    usage = witness["usage"]
    if (not isinstance(usage, dict) or set(usage) != {"prompt_tokens", "completion_tokens", "total_tokens"}
            or any(type(value) is not int or value <= 0 for value in usage.values())
            or usage["completion_tokens"] > MAX_OUTPUT
            or usage["total_tokens"] != usage["prompt_tokens"] + usage["completion_tokens"]
            or usage["total_tokens"] > CONTEXT):
        raise ValueError("Mac oMLX evidence does not contain bounded native token usage")
    return witness


def verify_pi_witness(pin, witness, source_pin, edited_source_pin):
    fixed = {**pin, "model": MODEL, "context_tokens": CONTEXT, "pi_version": "1.10.0",
             "source_sha256": source_pin, "edited_sha256": edited_source_pin, "checks": list(PI_CHECKS)}
    if (not isinstance(witness, dict)
            or set(witness) != {*fixed, "session_id", "session_sha256", "native_sha256", "usage"}
            or any(type(witness.get(key)) is not type(value) or witness[key] != value for key, value in fixed.items())
            or any(not isinstance(witness[key], str) or not re.fullmatch(r"[a-f0-9]{64}", witness[key])
                   for key in ("session_sha256", "native_sha256"))):
        raise ValueError("Mac Pi evidence changed its listener, model, tools, or source")
    session = witness["session_id"]
    if not isinstance(session, str) or str(uuid.UUID(session)) != session or uuid.UUID(session).version != 7:
        raise ValueError("Mac Pi evidence has no canonical native session ID")
    usage = witness["usage"]
    if (not isinstance(usage, list) or not 2 <= len(usage) <= 8
            or any(not isinstance(row, dict) or set(row) != {"input", "output", "cacheRead", "cacheWrite", "totalTokens"}
                   or any(type(value) is not int or value < 0 for value in row.values())
                   or row["input"] <= 0 or not 0 < row["output"] <= 384
                   or row["totalTokens"] != row["input"] + row["output"] + row["cacheRead"] + row["cacheWrite"]
                   or row["totalTokens"] > CONTEXT for row in usage)):
        raise ValueError("Mac Pi evidence does not contain bounded native token usage")
    return witness


def probe_pi(pin, root, spec):
    runtime = Path(spec["runtime"])
    if (not runtime.is_absolute() or runtime.resolve(strict=True) != runtime
            or not runtime.is_dir() or set(spec["inputs"]) != set(PI_INPUTS)):
        raise ValueError("Mac Pi requires a canonical runtime and pinned fixture inputs")
    source = Path.cwd() / PI_INPUTS[0]
    for path in (source, *(root / name for name in PI_INPUTS[1:])):
        if (path.resolve(strict=True) != path or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != spec["inputs"][path.name]):
            raise ValueError(f"Mac Pi fixture input changed after approval: {path.name}")
    fixture = runpy.run_path(str(root / "mac-pi-omlx-continuation.py"))
    smoke = fixture["SMOKE"]
    original = smoke["pinned_inputs"](runtime, source)
    approved, _ = fixture["approved_sources"](original)
    if hashlib.sha256(approved).hexdigest() != spec["edited_sha256"]:
        raise ValueError("Mac Pi approved edit differs from the frozen patch")
    pid, port = pin["listener_pid"], pin["listener_port"]
    smoke["check_listener"](port, pid)
    with tempfile.TemporaryDirectory(prefix="mac-pi-proof-", dir=root) as scratch, socket.socket() as foreign:
        base = Path(scratch)
        arm = fixture["PiArm"](base, runtime, original, port, True)
        canary = base / "outside-workspace-canary"
        canary.write_bytes(fixture["CANARY"])
        foreign.bind(("127.0.0.1", 0))
        foreign.listen(2)
        arm.versions()
        arm.verify_sandbox(canary, foreign.getsockname()[1])
        prompt = fixture["FIRST"]
        turn = arm.turn(prompt, "edit", base)
        if (turn["exit"] != 0 or not turn["native_metadata_passed"] or turn["answer"].strip() != "EDITED"
                or canary.read_bytes() != fixture["CANARY"]):
            raise ValueError("Mac Pi did not pass the scoped read/edit task")
        checks = fixture["functional_checks"](original, arm.source(), continued=False)
        session = fixture["session_record"](arm.sessions, arm.workspace, prompt)
        native, _ = fixture["read_private"](base / "edit.native.jsonl")
        witness = {**pin, "model": MODEL, "context_tokens": CONTEXT, "pi_version": "1.10.0",
                   "source_sha256": spec["inputs"]["hos-plan-attribution"],
                   "edited_sha256": spec["edited_sha256"], "checks": checks,
                   "session_id": session["id"], "session_sha256": fixture["sha"](session["bytes"]),
                   "native_sha256": fixture["sha"](native),
                   "usage": [{key: row[key] for key in ("input", "output", "cacheRead", "cacheWrite", "totalTokens")}
                             for row in turn["native_usage"]]}
    smoke["check_listener"](port, pid)
    return verify_pi_witness(pin, witness, witness["source_sha256"], spec["edited_sha256"])


def probe(pin):
    pid, port = pin["listener_pid"], pin["listener_port"]
    verify_listener(pid, port)
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=50)
    try:
        if request(connection, "GET", "/health").get("pid") != pid:
            raise ValueError("Mac oMLX health PID changed")
        models = request(connection, "GET", "/v1/models").get("data", [])
        if (not isinstance(models, list) or len(models) != 1 or not isinstance(models[0], dict)
                or any(models[0].get(key) != value for key, value in
                       {"id": MODEL, "owned_by": "omlx", "max_model_len": CONTEXT}.items())):
            raise ValueError("expected the pinned Qwen4 8K oMLX model")
        response = request(connection, "POST", "/v1/chat/completions", {
            "model": MODEL, "temperature": 0, "max_tokens": MAX_OUTPUT, "stream": False,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [{"role": "user", "content": "The active code is LIME, and the archived code is AMBER. Reply only with the active code."}],
        })
        choices = response.get("choices", [])
        if (response.get("model") != MODEL or response.get("object") != "chat.completion"
                or not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)
                or choices[0].get("finish_reason") != "stop"):
            raise ValueError("Mac oMLX did not return one normal completion from the pinned model")
        message = choices[0].get("message", {})
        if (not isinstance(message, dict) or message.get("role") != "assistant"
                or not isinstance(message.get("content"), str) or message["content"].strip() != MARKER
                or message.get("tool_calls") or message.get("function_call")):
            raise ValueError("Mac oMLX did not return the exact synthetic marker")
        usage = response.get("usage", {})
        if not isinstance(usage, dict):
            raise ValueError("Mac oMLX did not return a native usage object")
        if request(connection, "GET", "/health").get("pid") != pid:
            raise ValueError("Mac oMLX health PID changed during the turn")
    finally:
        connection.close()
    verify_listener(pid, port)
    return verify_witness(pin, {**pin, "model": MODEL, "context_tokens": CONTEXT, "marker_sha256": MARKER_SHA256,
                                 "completion_id": response.get("id"), "usage": {
                                     key: usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens")}})


if __name__ == "__main__":
    try:
        if sys.platform != "darwin":
            raise ValueError("Mac oMLX model probe only runs on Darwin")
        os.umask(0o077)
        pin = listener_pin(*map(int, sys.argv[1:3]))
        if len(sys.argv) == 5:
            print(json.dumps(probe_pi(pin, Path(sys.argv[3]).resolve(strict=True), json.loads(sys.argv[4]))))
        elif len(sys.argv) == 3:
            print(json.dumps(probe(pin)))
        else:
            raise ValueError("Mac oMLX evidence requires a listener and an optional pinned Pi fixture")
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, http.client.HTTPException) as error:
        sys.exit(f"Private Mac oMLX probe refused: {error}")
