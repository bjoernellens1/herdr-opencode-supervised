"""Private OpenCode worker adapter for the owned Gufo scheduler-loss fixture."""

from contextlib import ExitStack, closing
import hashlib
from http.client import HTTPConnection
import json
import re
import select
import socket
import threading

from private_hos_continuation import scripted_stream
from private_hos_pi_launcher import HC, HOS, MODEL, gateway_call, message_text, require, run, wait_for
from private_hos_scoped_q8_worker import native_export


OPENCODE = "/opencode"
TITLE = "private-opencode-recovery-title"
SESSION = re.compile(r"ses_[0-9A-Za-z]{12,64}")
HEADERS = ("X-OpenCode-Session", "X-OpenCode-Session-Id", "X-Session-Affinity", "X-Session-Id")
ATTEMPT_HEADERS = ("X-HOS-OpenCode-Worker", "X-HOS-OpenCode-Attempt")
NAME = "scheduler-opencode-recovery"


def session_id(headers):
    values = [headers.get_all(name, []) for name in HEADERS]
    require(all(len(value) == 1 for value in values) and SESSION.fullmatch(values[0][0])
            and all(value == values[0] for value in values), "OpenCode request lacked one exact native session")
    return values[0][0]


def check_turn(body, prompts, key, step):
    messages = body["messages"]
    users = [message_text(row["content"]) for row in messages if row["role"] == "user"]
    require(0 <= step < 3 and body["model"] == MODEL and body["stream"] is True
            and body["reasoning_effort"] == "none" and len(users) == step + 1
            and all(isinstance(text, str) and text.rstrip().endswith(prompt)
                    for text, prompt in zip(users, prompts))
            and all(row["role"] in {"system", "user", "assistant"} and not row.get("tool_calls") for row in messages),
            f"OpenCode relay refused turn {step}: model={body.get('model')}, stream={body.get('stream')}, "
            f"effort={body.get('reasoning_effort')}, users={[text[-200:] for text in users]}, "
            f"roles={[row['role'] for row in messages]}")
    if step:
        require(any(row["role"] == "assistant" and (message_text(row["content"]) or "").strip() == key
                    for row in messages), "OpenCode request did not retain the committed seed response")


def wait_disconnect(handler, timeout=16):
    readable, _, _ = select.select([handler.connection], [], [], timeout)
    require(readable, "interrupted OpenCode transport did not disconnect")
    try:
        require(handler.connection.recv(1, socket.MSG_PEEK) == b"", "unexpected bytes on interrupted OpenCode transport")
    except ConnectionResetError:
        pass
    handler.close_connection = True


class OpenCodeWorker:
    def __init__(self, host, hos, checkout, *, physical, env, prompts, key, hold, recall, bridge, deliver_fault=False):
        self.host, self.hos, self.checkout, self.physical, self.env = host, hos, checkout, physical, env
        self.prompts, self.key, self.hold, self.recall, self.bridge = prompts, key, hold, recall, bridge
        self.deliver_fault = deliver_fault
        self.fault_ready, self.fault_closed = threading.Event(), threading.Event()
        self.titles = []
        self.ingress = []
        self.ingress_bodies = {}
        self.ingress_attempts = {}
        self.core = self.native("server", "status")["core"]["id"]
        self.revision = run("git", "-C", checkout, "rev-parse", "HEAD").stdout.strip()

    @staticmethod
    def native(*argv):
        return json.loads(run(HC, *argv, "--json").stdout)

    def record(self):
        row = json.loads((self.hos.ASSIGNMENTS / f"{NAME}.json").read_bytes())
        require((row["harness"], row["share"], row["worktree"]) == ("opencode", True, str(self.checkout)),
                "wrong private OpenCode assignment")
        return row

    def terminal(self, record):
        row = self.native("get", NAME)
        require((row["pid"], row["cwd"], row["name"], row["labels"].get("hos")) ==
                (record["pid"], str(self.checkout), NAME, "assignment"), "wrong private OpenCode terminal")
        return row

    def finished(self, steer):
        def observe():
            require(not self.host.errors, f"private OpenCode relay refused its turn: {self.host.errors}")
            record = self.record()
            if record["steers"] != steer or record["state"] not in {"done", "cancelled", "failed", "busy"}:
                return None
            row = self.terminal(record)
            return (record, row) if row["state"] == "finished" else None

        return wait_for(observe, f"OpenCode turn {steer} did not retire", timeout=45)

    def transcript(self):
        session, snapshot = native_export(OPENCODE, self.checkout, self.env)
        info = snapshot["info"]
        require(info["id"] == session and info["location"]["directory"] == str(self.checkout),
                "OpenCode export changed its assignment identity")
        return session, snapshot["messages"]

    def observe_request(self, handler, raw):
        if handler.command == "POST" and handler.path == "/v1/chat/completions" and raw:
            body = json.loads(raw)
            if body.get("model") == MODEL:
                step = sum(row["role"] == "user" for row in body["messages"]) - 1
                check_turn(body, self.prompts, self.key, step)
                self.ingress.append((session_id(handler.headers), step))
                self.ingress_bodies.setdefault(step, hashlib.sha256(raw).hexdigest())
                self.ingress_attempts.setdefault(step, tuple(handler.headers.get(name) for name in ATTEMPT_HEADERS))

    def provider_reply(self, handler, body, session):
        require(session_id(handler.headers) == session, "OpenCode worker session headers disagree")
        if body["model"] == TITLE:
            require(not self.titles and len(self.host.requests) <= 1, "unexpected OpenCode title retry")
            self.titles.append(session)
            payload = scripted_stream(TITLE, {"content": "Private OpenCode recovery"}, "stop")
        else:
            step = len(self.host.requests)
            check_turn(body, self.prompts, self.key, step)
            records = self.hos.shared_registry()
            require(len(records) == 1 and records[0]["name"] == NAME
                    and records[0]["pid"] == self.terminal(self.record())["pid"]
                    and (not step or self.host.requests[0]["session"] == session), "unexpected OpenCode registration")
            self.host.requests.append({"turn": step, "session": session, "invocation": self.host.invocation})
            if step == 1:
                self.host.stop_gpu()
                self.fault_ready.set()
                if self.deliver_fault:
                    handler.send_response(200)
                    handler.send_header("Content-Type", "text/event-stream")
                    handler.end_headers()
                    frame = b'data: {"choices":[{"index":0,"delta":{"content":"Unfinished draft."},"finish_reason":null}]}\n\n'
                    handler.wfile.write(frame)
                    handler.wfile.flush()
                    handler.close_connection = True
                else:
                    wait_disconnect(handler)
                self.fault_closed.set()
                return
            payload = scripted_stream(MODEL, {"content": self.key}, "stop")
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        handler.wfile.write(payload)

    def model_state(self):
        if self.physical:
            return self.bridge("/fixture/state")
        return {"running": self.host.gpu is not None, "starts": self.host.transitions.count("start"),
                "requests": self.host.requests, "fault_ready": self.fault_ready.is_set(),
                "fault_closed": self.fault_closed.is_set()}

    def completed(self, record, terminal):
        require(record["state"] == "done" and terminal["reason"] == "exited" and terminal["exit_code"] == 0
                and record.get("transcript_revision") == self.revision and not self.hos.shared_registry(),
                "OpenCode turn did not commit its session and release its registration")
        sid, messages = self.transcript()
        answer = [row for row in messages if row["type"] == "assistant"][-1]
        text = "".join(part["text"] for part in answer["content"] if part["type"] == "text")
        require(sid == record["session"] and answer["rawFinish"] == "stop" and text.strip() == self.key,
                "OpenCode did not commit or recall the exact seed")
        return sid, messages

    def exercise(self, lane, task):
        run(HOS, "assign", "explorer", "--backend", "gpu", "--share", "--harness", "opencode", "--opencode", OPENCODE,
            "--effort", "off", "--timeout", "130" if self.physical else "25", "--name", NAME,
            "--worktree", self.checkout, "--task", task)
        seed, first = self.finished(0)
        session, prefix = self.completed(seed, first)
        prefix = prefix[:-1]  # The trailing idle event is a view of the current status.
        original = self.model_state()["requests"][0]["invocation"]
        original_stack = lane.stack
        run(HOS, "steer", NAME, self.hold)
        def reached_fault():
            state = self.model_state()
            return state if state["fault_ready"] else None

        fault_state = wait_for(reached_fault, "private OpenCode fault was not reached",
                               timeout=105 if self.physical else 12)
        hip_status = fault_state.get("native_hip_http_status")
        if not self.deliver_fault:
            require(len(self.model_state()["requests"]) == 2 and lane.held and lane.active == 1
                    and len(self.hos.shared_registry()) == 1, "OpenCode interruption lost its exact in-flight scope")
            run(HOS, "cancel", NAME)
        stopped, interrupted = self.finished(1)
        if self.deliver_fault:
            failed_session, failed_messages = self.transcript()
            last = failed_messages[-1]
            error = last.get("error") or {}
            require(isinstance(error, dict) and error, "private OpenCode failed without an error receipt")
            status = error.get("status")
            try:
                body = json.loads((error.get("response") or {}).get("body", "null"))
            except (TypeError, ValueError):
                body = None                 # SSE errors may have no standalone JSON HTTP response.
            detail = body.get("error") if isinstance(body, dict) else None
            native_error = detail.get("code") if isinstance(detail, dict) else None
            require(interrupted["reason"] == "exited" and interrupted["exit_code"] != 0
                    and failed_session == session and last["type"] == "idle" and last["outcome"] == "failed",
                    "the native OpenCode transcript did not preserve the failed turn")
            if hip_status == 503:
                require(status == 503 and native_error == "device_lost",
                        "registered OpenCode did not record the exact typed Gufo fault without retry")
            elif hip_status != 200 or native_error == "opencode_attempt_failed":
                require(status == 503 and native_error in {"device_lost", "opencode_attempt_failed"},
                        "the native OpenCode transcript did not record device loss or the scoped retry refusal")
        else:
            native_error = None
        retry_refused = native_error == "opencode_attempt_failed"
        expected_ingress = [(session, 0), (session, 1)]
        if retry_refused:
            expected_ingress.append((session, 1))
        wait_for(lambda: self.model_state()["fault_closed"] and lane.active == lane.passthrough_active == 0,
                 "interrupted OpenCode gateway transport did not drain", timeout=8)
        faulted = self.model_state()
        expected = "failed" if self.deliver_fault else "cancelled"
        require(stopped["state"] == expected and stopped["session"] == session and not faulted["running"]
                and faulted["starts"] == 1 and len(faulted["requests"]) == 2 and not self.hos.shared_registry()
                and self.ingress == expected_ingress
                and self.transcript()[1][:len(prefix)] == prefix, "OpenCode interruption changed custody or attempted a retry")
        if hip_status is not None:
            with lane.mutex:
                require(self.ingress_attempts[1] in lane.failed_opencode_attempts,
                        "the registered OpenCode gateway did not fence the failed attempt")
        with ExitStack() as reservation:
            self.hos.acquire(reservation, [self.hos.experiment_lock("gpu")])
            code, refusal = gateway_call("/ready")
            require(code == 503 and b"reserved for an experiment" in refusal and self.model_state()["starts"] == 1,
                    "reservation did not fence the OpenCode replacement")
        with closing(HTTPConnection("127.0.0.1", 18090, timeout=105 if self.physical else 10)) as conn:
            conn.request("GET", "/ready")
            with conn.getresponse() as ready:
                require(len(ready.read(8193)) <= 8192 and ready.status == 200 and len(self.model_state()["requests"]) == 2,
                        "replacement readiness replayed the OpenCode request")
        run(HOS, "steer", NAME, self.recall)
        resumed, terminal = self.finished(2)
        sid, messages = self.completed(resumed, terminal)
        model = self.model_state()
        replacement = model["requests"][-1]["invocation"]
        require(sid == session and messages[:len(prefix)] == prefix and replacement != original and model["starts"] == 2
                and [row["invocation"] for row in model["requests"]] == [original, original, replacement]
                and all(row["session"] == session for row in model["requests"])
                and self.ingress == [*expected_ingress, (session, 2)]
                and all(resumed[key] == seed[key] for key in ("name", "created", "worktree", "log"))
                and terminal["address"] != interrupted["address"] and lane.stack is original_stack
                and lane.active == lane.passthrough_active == 0 and not self.host.errors
                and self.native("server", "status")["core"]["id"] == self.core
                and not run("git", "-C", self.checkout, "status", "--porcelain").stdout,
                "OpenCode replacement did not preserve the exact session, checkout and fresh request")
        return {"verified": True, "backend": "native Gufo" if self.physical else "scripted CPU",
                "opencode_session": session, "old_requests": 2, "replacement_requests": 1,
                "gateway_generation_posts": len(self.ingress), "automatic_retry_refused": retry_refused,
                "failed_turn_preserved_session": True, "reservation_refused_replacement": True,
                "same_gateway_lease": True, "replayed_failed_turn": False,
                "fault_delivered_to_opencode": self.deliver_fault,
                "opencode_terminal_error_code": native_error,
                **({"native_hip_http_status": hip_status, "opencode_terminal_http_status": status,
                    "failed_attempt_marked_before_replacement": True,
                    "opencode_ingress_body_sha256": [self.ingress_bodies[step] for step in (0, 1, 2)]}
                   if hip_status is not None else {}),
                "cancelled_before_fault_delivery": not self.deliver_fault}
