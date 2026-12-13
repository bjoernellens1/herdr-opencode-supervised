"""One fixed marker turn on an explicitly owned Mac oMLX listener."""

import hashlib
import http.client
import json
import re
import subprocess
import sys


MODEL = "Qwen4-35B-A3B-UD-IQ2_XXS"
CONTEXT = 8192
MARKER = "LIME"
MAX_OUTPUT = 16
MAX_BODY = 64 * 1024
PROBE_TIMEOUT = 70
MARKER_SHA256 = hashlib.sha256(MARKER.encode()).hexdigest()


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
        print(json.dumps(probe(listener_pin(*map(int, sys.argv[1:])))))
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, http.client.HTTPException) as error:
        sys.exit(f"Private Mac oMLX probe refused: {error}")
