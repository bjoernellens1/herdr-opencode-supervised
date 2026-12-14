"""One strict native Pi S3 turn through a credential-free scripted provider."""

import hashlib
import json
from pathlib import Path
import time

from private_hos_continuation import scripted_stream
from private_hos_recovery import fail_unless as require


MODEL = "hos-qwen4"
ANSWER = ("Preserve the partial patch and pending report. Reconcile the interrupted attempt against its original "
          "receipts. Wait for experiment release and fresh admission before proposing dispatch.")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def content(value):
    return "".join(part["text"] for part in value) if isinstance(value, list) else value


class Disposition:
    def __init__(self, gateway, prompt, ready_path, ready, native, terminal):
        self.gateway, self.prompt, self.native, self.terminal = gateway, prompt, native, terminal
        self.tape = ready_path.parent / ready["session_file"]
        self.session = ready["session_id"]
        self.expected, self.error = None, None
        self.requests = 0

    def send(self, handler):
        try:
            self.reply(handler)
        except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
            self.error = str(error)
            handler.send_error(503, "unexpected private S3 Pi request")

    def reply(self, handler):
        size = int(handler.headers["Content-Length"])
        require(self.expected is not None and 0 < size <= 128 << 10 and self.requests < 2
                and handler.path == "/observer/pi-chat/v1/chat/completions"
                and handler.headers.get_all("X-Session-Id") == [self.session]
                and handler.headers.get_all("X-HOS-Pi-Context") == ["262144"]
                and not handler.headers.get("Authorization"), "unexpected S3 private Pi provider scope")
        body = json.loads(handler.rfile.read(size))
        users = [content(row["content"]) for row in body["messages"] if row["role"] == "user"]
        tools = {row["function"]["name"] for row in body["tools"]}
        require(users == [self.prompt.decode()] and body["model"] == MODEL and body["stream"] is True
                and body["reasoning_effort"] == "xhigh" and body["max_tokens"] == 32768
                and body["stream_options"] == {"include_usage": True} and tools == {"hos_handover", "hos_rebind"},
                "S3 Pi did not send its one frozen user turn with the read-only tool scope")
        outputs = [row for row in body["messages"] if row["role"] == "tool"]
        if self.requests == 0:
            require(not outputs, "unexpected handover result before the first tool call")
            delta = {"tool_calls": [{"index": 0, "id": "call_s3_handover", "type": "function",
                      "function": {"name": "hos_handover", "arguments": '{"verify":true}'}}]}
            finish = "tool_calls"
        else:
            require(len(outputs) == 1 and outputs[0]["tool_call_id"] == "call_s3_handover"
                    and json.loads(content(outputs[0]["content"])) == self.expected,
                    "native Pi did not read the exact verified S3 checkpoint and report")
            delta, finish = {"content": ANSWER}, "stop"
        self.requests += 1
        raw = scripted_stream(MODEL, delta, finish)
        usage = {"id": "chatcmpl-private-takeover", "object": "chat.completion.chunk", "created": 1, "model": MODEL,
                 "choices": [], "usage": {"prompt_tokens": 13, "completion_tokens": 7, "total_tokens": 20}}
        raw = raw.replace(b"data: [DONE]", f"data: {json.dumps(usage)}\n\ndata: [DONE]".encode())
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    def capture(self, expected, checkout):
        require(not self.tape.exists() and self.requests == 0, "S3 Pi turn must start with an empty native transcript")
        self.expected = expected
        sent = self.native("send", "--json", "--if", "idle", "--", self.terminal, self.prompt.decode())
        require(sent.get("started") is True and sent.get("turn") == 0, "the native S3 Pi prompt did not start once")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            require(not self.error, f"private S3 Pi provider refused: {self.error}")
            row = self.native("get", self.terminal)
            if row["state"] == "live" and row["status"] == {"app": "pi", "state": "idle"} and row.get("turn") == 1:
                break
            time.sleep(.1)
        else:
            raise RuntimeError("native Pi did not finish its single S3 decision")
        require(self.requests == 2 and self.tape.is_file() and self.tape.stat().st_size <= 256 << 10,
                "S3 Pi needs one complete bounded native transcript")
        raw = self.tape.read_bytes()
        messages = [row["message"] for line in raw.splitlines() if (row := json.loads(line)).get("type") == "message"]
        users = [content(row["content"]) for row in messages if row["role"] == "user"]
        assistant = [row for row in messages if row["role"] == "assistant"]
        require(users == [self.prompt.decode()] and len(assistant) == 2
                and [row["stopReason"] for row in assistant] == ["toolUse", "stop"]
                and self.gateway.posts == ["/observer/pi-chat/v1/chat/completions"] * 2,
                "native S3 transcript contains extra turns, failed streams or changed text")
        answer = content([part for part in assistant[-1]["content"] if part["type"] == "text"]).encode()
        require(answer == ANSWER.encode(), "native Pi final disposition did not match the scripted marker")
        usage = {"prompt_tokens": sum(row["usage"]["input"] for row in assistant),
                 "output_tokens": sum(row["usage"]["output"] for row in assistant)}
        require(usage == {"prompt_tokens": 26, "output_tokens": 14}, "native scripted S3 usage differs")
        receipt = {"mode": "scripted", "session_id_sha256": sha(self.session.encode()),
                   "transcript_sha256": sha(raw), "prompt_sha256": sha(self.prompt),
                   "disposition_sha256": sha(answer), "provider_requests": self.requests, "scripted_usage": usage}
        artifacts = {"local-disposition.txt": answer, "local-pi-usage.json": (json.dumps(receipt, sort_keys=True) + "\n").encode()}
        for name, value in artifacts.items():
            (checkout / name).write_bytes(value)
        evidence = [{"id": name, "task": "s3-reconcile", "kind": "artifact", "source": "host",
                     "path": name, "sha256": sha(value), "session": None} for name, value in artifacts.items()]
        return receipt, evidence
