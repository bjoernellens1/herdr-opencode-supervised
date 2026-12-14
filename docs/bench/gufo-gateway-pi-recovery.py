#!/usr/bin/env python3
"""Bounded private registered worker recovery across Gufo scheduler or HIP loss."""

import argparse
from contextlib import ExitStack, closing, nullcontext
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/fixtures"))
from private_hos_pi_launcher import (HC, HOS, INITIAL_LEAD, MODEL, MODEL_REL, PHYSICAL_SOCKET, RESUME_LEAD, SELF,
                                    WORKER_SCOPE, HostFixture, gateway_call, message_text, physical_backend,
                                    private_gateway, require, run, wait_for)


from private_hos_opencode_scheduler_worker import OPENCODE, TITLE, OpenCodeWorker, check_turn, session_id, wait_disconnect
from private_hos_continuation import scripted_stream


PI_RECOVERY = runpy.run_path(str(ROOT / "docs/bench/gufo-managed-worker-restart.py"))
NAME = "scheduler-pi-recovery"
KEY = "HOS-PI-SCHEDULER-43"
TASK = f"Remember the exact key {KEY}. Return only that key and do not call any tools."
HOLD = "Begin a new draft and do not call any tools."
RECALL = "Return only the exact key from my first message. Do not call any tools."
OPENCODE_PROMPTS = [TASK, HOLD, RECALL]
PROMPTS = [INITIAL_LEAD + WORKER_SCOPE + TASK, RESUME_LEAD + WORKER_SCOPE + HOLD,
           RESUME_LEAD + WORKER_SCOPE + RECALL]
NATIVE_SESSION = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
CHAT = "/v1/chat/completions"


def bridge_call(path, *, method="GET"):
    with closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=110)) as conn:
        conn.request(method, path)
        with conn.getresponse() as response:
            data = response.read(8193)
            require(response.status == 200 and len(data) <= 8192, f"private scheduler transport refused {path}")
            return json.loads(data)


def bind_native_backend(hos, lane):
    def gpu_only(backend, route, *, method="GET"):
        require(backend == "gpu", "private scheduler benchmark only owns GPU")
        return bridge_call(route, method=method)

    # The capsule's fixed socket adapter stays open across Gufo invocations.
    # Real hardware liveness and lifecycle evidence come from the owned host scope.
    hos.port_open = lambda backend: gpu_only(backend, "/fixture/state")["running"]
    hos.assert_off = lambda backend: gpu_only(backend, "/fixture/off")
    hos.stop = lambda backend: gpu_only(backend, "/fixture/stop", method="POST")
    lane._start_model = lambda profile: gpu_only("gpu", "/fixture/start", method="POST")


def native(*argv):
    return json.loads(run(HC, *argv).stdout)


class Worker:
    def __init__(self, host, hos, checkout, *, physical=False, close_delimited_loss=False, hip_fault=False):
        self.host, self.hos, self.checkout = host, hos, checkout
        self.physical = physical
        self.close_delimited_loss = close_delimited_loss
        self.hip_fault = hip_fault
        self.ingress = []
        self.old = hos.pi_shared_owner()
        self.fresh = None
        self.core = native("server", "status", "--json")["core"]["id"]

    def observe_request(self, handler, data):
        if handler.command != "POST":
            return
        require(handler.path == self.hos.PI_SHARED_CHAT and handler.headers.get("X-HOS-Shared-Worker") == NAME
                and handler.headers.get("X-HOS-Shared-Registration") and len(self.ingress) < 3,
                "unexpected request on the registered Pi HIP lane")
        self.ingress.append(hashlib.sha256(data).hexdigest())

    def record(self):
        path = self.hos.ASSIGNMENTS / f"{NAME}.json"
        row = json.loads(path.read_bytes())
        require((row["harness"], row["share"], row["worktree"], row["pi_core"]) ==
                ("pi", True, str(self.checkout), self.core), "wrong native assignment scope")
        return row

    def terminal(self, record):
        row = native("get", record["pi_terminal"], "--json")
        require((row["address"], row["pid"], row["cwd"], row["name"], row["labels"].get("hos-pi-turn")) ==
                (record["pi_terminal"], record["pi_native_pid"], str(self.checkout), NAME, record["pi_turn"]),
                "the Pi terminal is outside the private assignment")
        return row

    def finished(self, steer):
        def terminal_record():
            require(not self.host.errors, f"private Gufo relay refused the assignment: {self.host.errors}")
            record = self.record()
            require(record["steers"] == steer, "unexpected private Pi turn")
            if record["state"] not in {"done", "failed", "cancelled", "busy"}:
                return None
            terminal = self.terminal(record)
            if terminal["state"] == "finished":
                return record, terminal

        timeout = (115 if steer == 1 else 30) if self.physical else 20
        return wait_for(terminal_record, f"private Pi turn {steer} did not finish", timeout=timeout)

    def model_state(self):
        if self.physical:
            return bridge_call("/fixture/state")
        return {"running": self.host.gpu is not None, "starts": self.host.transitions.count("start"),
                "requests": self.host.requests}

    def transcript(self, record):
        session, job = record["session"], record["pi_job_id"]
        require(NATIVE_SESSION.fullmatch(session) and re.fullmatch(r"[a-f0-9]{32}", job), "invalid native Pi identity")
        (path,) = (self.hos.ASSIGNMENTS / ".pi" / job / "sessions").iterdir()
        data = path.read_bytes()
        require(path.name.endswith(f"_{session}.jsonl") and json.loads(data.splitlines()[0])["id"] == session,
                "native transcript and assignment disagree")
        return data

    @staticmethod
    def reply(record, offset=0):
        return PI_RECOVERY["native_pi_reply"](Path(record["log"]).read_bytes()[offset:], record["session"])

    def pi_reply(self, handler, body, session):
        step = len(self.host.requests)
        expect = self.old if step < 2 else self.fresh
        users = [message_text(row["content"]) for row in body["messages"] if row["role"] == "user"]
        records = self.hos.shared_registry()
        require(step < 3 and NATIVE_SESSION.fullmatch(session) and users[0] == PROMPTS[0]
                and users[-1] == PROMPTS[step] and len(records) == 1, "unexpected provider turn or registration")
        require(not step or self.host.requests[0]["session"] == session, "Pi changed its session during recovery")
        record = self.record()
        registration = records[0]
        require(registration["name"] == NAME and registration["pid"] == self.terminal(record)["pid"]
                and registration["pi"]["owner"] == expect == self.hos.pi_shared_owner(), "wrong signed Pi owner or native terminal")
        self.host.requests.append({"turn": step, "session": session, "invocation": expect["unit"][0]})
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        if step == 1:
            if self.close_delimited_loss:
                # The model can produce a stop reason before emitting its terminal SSE event.
                handler.emit("Uncommitted draft.", "stop")
                handler.close_connection = True
            else:
                error = {"error": {"message": "Fixture scheduler stopped making progress", "type": "server_error",
                                    "code": "device_lost"}}
                handler.wfile.write(f"data: {json.dumps(error)}\n\n".encode())
            handler.wfile.flush()
            self.host.stop_gpu()
            return
        handler.emit(KEY, "stop")
        handler.wfile.write(b"data: [DONE]\n\n")

    def exercise(self, lane, task):
        run(HOS, "assign", "explorer", "--backend", "gpu", "--share", "--harness", "pi", "--pi-package", "/package",
            "--effort", "off", "--timeout", "130" if self.physical else "25", "--name", NAME,
            "--worktree", self.checkout, "--task", task)
        seed, seed_terminal = self.finished(0)
        original = self.transcript(seed)
        require(seed["state"] == "done" and seed_terminal["exit_code"] == 0 and self.reply(seed) == KEY
                and not self.hos.shared_registry(), "the private seed did not persist and release its registration")
        offset = Path(seed["log"]).stat().st_size
        run(HOS, "steer", NAME, HOLD)
        lost, lost_terminal = self.finished(1)
        require(lost["state"] == "failed" and lost_terminal["exit_code"] != 0 and lost["session"] == seed["session"]
                and self.transcript(lost).startswith(original) and not self.reply(lost, offset),
                "the failed turn replaced the committed seed or reported success")
        model = self.model_state()
        fault_evidence = {}
        if self.hip_fault:
            require(model["fault_ready"] and model["fault_closed"]
                    and model["native_hip_http_status"] in (200, 503)
                    and self.ingress == [entry["body_sha256"] for entry in model["requests"]],
                    "the registered Pi failure did not match the physical HIP response")
            fault_evidence = {"fault_delivered_to_pi": True, "native_hip_http_status": model["native_hip_http_status"]}
        require(lane.held and lane.pi_epoch == self.old["lease"] and lane.active == lane.passthrough_active == 0
                and not model["running"] and not self.hos.shared_registry() and len(model["requests"]) == 2,
                "faulted request did not drain before replacement")
        with ExitStack() as reservation:
            self.hos.acquire(reservation, [self.hos.experiment_lock("gpu")])
            code, refusal = gateway_call("/ready")
            require(code == 503 and b"reserved for an experiment" in refusal and self.model_state()["starts"] == 1,
                    "reservation did not fence the replacement")
        # A cold native replacement can need substantially more than the default fixture GET bound.
        with closing(http.client.HTTPConnection("127.0.0.1", 18090, timeout=105 if self.physical else 10)) as conn:
            conn.request("GET", "/ready")
            with conn.getresponse() as ready:
                require(len(ready.read(8193)) <= 8192 and ready.status == 200 and len(self.model_state()["requests"]) == 2,
                        "fresh readiness replayed the failed request")
        self.fresh = self.hos.pi_shared_owner()
        require(self.fresh["lease"] == self.old["lease"] and self.fresh["unit"][0] != self.old["unit"][0]
                and self.fresh["gufo"][0] != self.old["gufo"][0] and self.model_state()["starts"] == 2,
                "private replacement changed lease or reused the failed owner")
        offset = Path(lost["log"]).stat().st_size
        run(HOS, "steer", NAME, RECALL)
        resumed, terminal = self.finished(2)
        require(resumed["state"] == "done" and terminal["exit_code"] == 0 and resumed["session"] == seed["session"]
                and resumed["pi_job_id"] == seed["pi_job_id"] and terminal["address"] != lost_terminal["address"]
                and self.transcript(resumed).startswith(original) and self.reply(resumed, offset) == KEY
                and [entry["invocation"] for entry in self.model_state()["requests"]] ==
                [self.old["unit"][0]] * 2 + [self.fresh["unit"][0]]
                and not self.hos.shared_registry() and lane.active == lane.passthrough_active == 0
                and not run("git", "-C", self.checkout, "status", "--porcelain").stdout,
                "replacement did not recall the exact committed Pi seed")
        return {"verified": True, "backend": "native Gufo" if self.physical else "scripted CPU", "pi_session": resumed["session"],
                "seed_sha256": hashlib.sha256(original).hexdigest(), "old_requests": 2, "replacement_requests": 1,
                "failed_turn_preserved_session": True, "reservation_refused_replacement": True,
                "same_gateway_lease": True, "replayed_failed_turn": False,
                **({**fault_evidence, "pi_ingress_body_sha256": self.ingress} if self.hip_fault else {})}


def capsule(outside_netns, *, physical=False, close_delimited_loss=False, opencode=False, deliver_fault=False, hip_fault=False):
    require(outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path(path).exists() for path in ("/home", "/dev/dri", "/dev/kfd", "/dev/accel", "/run/user")),
            "private CPU-only namespace was not established")
    with tempfile.TemporaryDirectory(prefix="pi-scheduler-replay-") as temporary:
        root = Path(temporary)
        host = HostFixture(root, shared=True, physical=physical)
        home, bin_dir, repo, checkout = (root / part for part in ("home", "bin", "repo", "checkout"))
        for path in (home, bin_dir, repo):
            path.mkdir(mode=0o700)
        profile = root / "host.env"
        profile.write_text(f"HOS_MEM_FLOOR_GIB=0\nGUFO_MODEL_REL={MODEL_REL}\n")
        os.environ.update(HOME=str(home), PATH=f"{bin_dir}:/usr/bin:/bin", XDG_RUNTIME_DIR=str(host.runtime),
                          HOS_HOST_ENV=str(profile), HOS_HC=HC, HC_SOCKET=str(root / "herdr.sock"),
                          FIXTURE_SYSTEMD_SOCKET=str(host.address))
        for binary, mode in (("systemctl", "--unit-shim"), ("podman", "--podman-shim")):
            shim = bin_dir / binary
            shim.write_text(f'#!/bin/sh\nexec /usr/bin/python3 -B {SELF} {mode} "$@"\n')
            shim.chmod(0o700)
        run("git", "init", "-q", cwd=repo)
        run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty",
            "-qm", "private scheduler recovery fixture", cwd=repo)
        run("git", "worktree", "add", "--detach", checkout, cwd=repo)
        host.lease_names = ("gpu", "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16])
        task = root / "task.txt"
        task.write_text(TASK)
        if opencode:
            config = json.loads((ROOT / "config/opencode.json").read_bytes())
            config["small_model"] = "hos-gpu/recovery-title"
            config["providers"]["hos-gpu"]["models"]["recovery-title"] = {
                "modelID": TITLE, "name": "Private OpenCode scheduler recovery title",
                "limit": {"context": 4096, "output": 128},
            }
            config_dir = home / ".config/opencode"
            config_dir.mkdir(parents=True, mode=0o700)
            (config_dir / "opencode.json").write_text(json.dumps(config))
        worker = None

        def observe_request(handler, data):
            if worker is not None:
                worker.observe_request(handler, data)

        transport = physical_backend(host) if physical else nullcontext()
        observer = observe_request if opencode or hip_fault else None
        with host.service(), transport, private_gateway(host, physical=physical, observe_request=observer) as (hos, lane):
            if physical:
                bind_native_backend(hos, lane)
            with closing(http.client.HTTPConnection("127.0.0.1", 18090, timeout=105 if physical else 10)) as conn:
                conn.request("GET", "/ready")
                with conn.getresponse() as ready:
                    require(len(ready.read(8193)) <= 8192 and ready.status == 200 and host.held("gpu"),
                            "private Q4 gateway did not acquire its lease")
            native("server", "start", "--json")
            try:
                if opencode:
                    worker = OpenCodeWorker(host, hos, checkout, physical=physical, env=os.environ.copy(),
                                            prompts=OPENCODE_PROMPTS, key=KEY, hold=HOLD, recall=RECALL, bridge=bridge_call,
                                            deliver_fault=deliver_fault)
                    host.provider_reply = worker.provider_reply
                else:
                    worker = host.native_scope = Worker(host, hos, checkout, physical=physical,
                                                       close_delimited_loss=close_delimited_loss, hip_fault=hip_fault)
                receipt = worker.exercise(lane, task)
            finally:
                native("server", "stop", "--json")
        require(host.gpu is None and not any(host.held(lease) for lease in host.lease_names), "private leases survived cleanup")
        return {**receipt, "private_cleanup_verified": True, "close_delimited_loss": close_delimited_loss}


class NativeBackend:
    def __init__(self, checks, unit, hos, markers, floor, *, opencode=False, deliver_fault=False, response_class=None,
                 hip_loss=None):
        self.checks, self.unit, self.hos, self.markers, self.floor = checks, unit, hos, markers, floor
        self.opencode = opencode
        self.deliver_fault = deliver_fault
        self.response_class = response_class
        self.hip_loss = hip_loss
        self.fault_closed = threading.Event()
        self.titles = []
        self.stall = checks["STALL"]
        self.owners, self.requests, self.errors = [], [], []
        self.fault = None
        self.fault_http = None
        self.lock = threading.Lock()

    def guard(self):
        self.unit.staged()
        require(self.hos.mem_available_gib() >= self.floor, "physical Gufo crossed the admission floor")

    def identity(self, *, profile=False):
        self.guard()
        require(self.owners, "the fixture has no active attested native owner")
        phase = "fault" if len(self.owners) == 1 else "fresh"
        observed = self.owner(self.unit.verify_running(phase), profile=profile)
        require(self.owners[-1] == observed, "native Gufo owner changed outside the fixture lifecycle")
        return observed

    def owner(self, verified, *, profile=False):
        unit = list(self.hos.overlap_systemd_invocation("gpu"))
        require(unit[:2] == [verified["invocation"], verified["pid"]], "wrong native Gufo service identity")
        row = self.unit.effects.container()
        require(row is not None and row["Id"] == verified["container_id"] and row["State"]["Running"] is True,
                "wrong live Gufo container")
        cid, pid = row["Id"], row["State"]["Pid"]
        group, start = self.hos.overlap_process_group(pid), self.hos.proc_start(pid)
        path = Path(group)
        require(start is not None and ({f"libpod-{cid}.scope", f"libpod-{cid}"}.intersection(path.parts)
                                      or (path.is_relative_to(Path(unit[3])) and f"libpod-payload-{cid}" in path.parts)),
                "Gufo PID is outside the pinned container cgroup")
        if profile:
            code, raw = self.hos.gufo_probe("/props")
            props = self.hos.telemetry_json(raw)
            require(code == 200 and props["model_path"] == f"/models/{self.hos.pi_gpu_settings()}"
                    and self.hos.gufo_model_info(raw) == {"model": MODEL, "context_per_slot_tokens": 131072,
                                                         "configured_slots": 1, "vision": False},
                    "owned native Gufo does not match the reviewed Q4 profile")
        return {"unit": unit, "gufo": [cid, pid, start, group]}

    def off(self):
        self.unit.staged()
        self.unit.effects.assert_off("gpu")
        require(self.unit.effects.container() is None, "owned native Gufo container did not disappear")
        return {"off": True}

    def control(self, path):
        if path in {"/fixture/identity", "/fixture/profile"}:
            return self.identity(profile=path == "/fixture/profile")
        if path == "/fixture/state":
            self.guard()
            state = {"running": self.hos.port_open("gpu"), "starts": len(self.owners), "requests": list(self.requests),
                     "fault_ready": self.fault is not None, "fault_closed": self.fault_closed.is_set()}
            if self.hip_loss is not None and self.fault is not None:
                state["native_hip_http_status"] = self.fault_http["status"]
            return state
        if path == "/fixture/off":
            return self.off()
        if path == "/ready":
            self.identity()
            require(self.hos.gufo_probe("/ready")[0] == 200, "owned native Gufo readiness failed")
            return {"status": "ok"}
        if path == "/v1/models":
            # HOS readiness checks the model inventory before it registers Pi.
            self.identity(profile=True)
            return {"data": [{"id": MODEL}]}
        raise ValueError("unsupported native scheduler bridge read")

    def transition(self, path):
        with self.lock:
            if path == "/fixture/stop":
                self.unit.staged()
                state = self.unit.effects.service(timeout=5)
                if state["ActiveState"] not in self.checks["SCOPE"]["OFF"]:
                    owner = self.identity()
                    require((state["InvocationID"], int(state["MainPID"])) == tuple(owner["unit"][:2]),
                            "the native Gufo owner changed before the fixture stop")
                    self.unit.ctl("stop", self.checks["SCOPE"]["UNIT"])
                return self.off()
            require(path == "/fixture/start" and len(self.owners) < 2, "unsupported native scheduler bridge start")
            self.guard()
            self.off()
            phase = "fresh" if self.owners else "fault"
            require(not self.owners or (self.fault is not None and len(self.requests) == 2),
                    "replacement requires the drained native backend failure")
            with ExitStack() as locks:
                self.hos.start_admission(locks)
                self.hos.check_memory("gpu", self.hos.host_env())
                self.hos.require_local_gpu_model()
                self.unit.ctl("start", self.checks["SCOPE"]["UNIT"])
                self.hos.ready("gpu")
                self.owners.append(self.owner(self.unit.attest(phase), profile=True))
        return {"started": phase}

    def forward(self, payload, session):
        with self.lock:
            step = len(self.requests)
            body = json.loads(payload)
            if self.opencode:
                if body.get("model") == TITLE:
                    require(not self.titles and step <= 1, "unexpected OpenCode title retry")
                    self.titles.append(session)
                    return 200, "text/event-stream", scripted_stream(TITLE, {"content": "Private recovery"}, "stop")
                check_turn(body, OPENCODE_PROMPTS, KEY, step)
                require(not step or self.requests[0]["session"] == session, "OpenCode changed native session")
            else:
                users = [message_text(row["content"]) for row in body["messages"] if row["role"] == "user"]
                require(step < 3 and NATIVE_SESSION.fullmatch(session) and body["model"] == MODEL and body["stream"] is True
                        and body["reasoning_effort"] == "none" and users[0] == PROMPTS[0] and users[-1] == PROMPTS[step]
                        and all(row["role"] in {"system", "user", "assistant"} and not row.get("tool_calls") for row in body["messages"])
                        and (not step or self.requests[0]["session"] == session), "native scheduler relay refused an unexpected Pi turn")
            owner = self.identity()
            require(self.owners[step // 2] == owner, "the Pi turn reached the wrong native invocation")
            with closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=105 if step == 1 else 25)) as upstream:
                if self.deliver_fault and self.response_class is not None:
                    upstream.response_class = self.response_class
                upstream.connect()
                require(self.identity() == owner, "native scheduler owner changed before request forwarding")
                if step == 1:
                    PI_RECOVERY["no_unrelated_hip_holders"](vars(self.hos), owner["gufo"])
                    require(self.identity() == owner, "native Gufo owner changed before arming the fault")
                    if self.hip_loss is None:
                        (self.markers / "stall.arm").touch(exist_ok=False)
                    else:
                        self.hip_loss["arm_fault"](self.markers)
                upstream.request("POST", CHAT, payload, {"Content-Type": "application/json", "X-Session-Id": session})
                held = None
                if step == 1 and self.hip_loss is None:
                    held = self.stall["wait_hold"]("stall", self.markers, owner["unit"][0], vars(self.hos))
                    self.stall["wait_exit"](owner["unit"][0], held, vars(self.hos), self.floor)
                with upstream.getresponse() as response:
                    kind = response.getheader("Content-Type", "")
                    status = response.status
                    require((status == 200 and "text/event-stream" in kind) or
                            (step == 1 and status == 503 and "application/json" in kind), "unexpected native Pi response")
                    request_id = self.stall["response_id"](response)
                    if step == 1 and self.hip_loss is not None:
                        raw, self.fault_http = read_hip_response(response, kind)
                        # Keep a bounded private wire receipt even if the native witness or client gate fails later.
                        (self.markers.parent / "fault-response.body").write_bytes(raw)
                        (self.markers.parent / "fault-response.json").write_text(json.dumps(self.fault_http, indent=2) + "\n")
                        if status == 503:
                            truncated = self.fault_http["truncated"]
                            require_typed_hip_loss(status, kind, raw, truncated)
                            require(response.getheader("Retry-After") is None,
                                    "native terminal HIP loss unexpectedly advised retry")
                        else:
                            require(kind.partition(";")[0].strip().lower() == "text/event-stream",
                                    "native HTTP 200 HIP loss must be an event stream")
                            if not self.opencode:
                                require_hip_loss_stream(raw, self.fault_http)
                    else:
                        truncated = False
                        try:
                            raw = response.read((1 << 20) + 1)
                            if response.length and len(raw) < (1 << 20) + 1:
                                raise http.client.IncompleteRead(raw, response.length)
                        except http.client.IncompleteRead as incomplete:
                            require(step == 1 and (not self.deliver_fault or status == 200),
                                    "the native fault response framing was incomplete")
                            raw = incomplete.partial
                            truncated = True
                        if step == 1 and self.deliver_fault:
                            if status == 503:
                                require(json.loads(raw)["error"]["code"] == "device_lost",
                                        "physical HTTP error was not Gufo device_lost")
                            self.fault_http = {"status": status, "content_type": kind,
                                               "truncated": truncated, "body_sha256": hashlib.sha256(raw).hexdigest(),
                                               "bytes": len(raw)}
                    require(len(raw) <= 1 << 20, "private native Pi stream exceeded its bound")
            self.requests.append({"turn": step, "session": session, "invocation": owner["unit"][0],
                                  "request_id": request_id, "body_bytes": len(payload),
                                  **({"body_sha256": hashlib.sha256(payload).hexdigest()} if self.hip_loss is not None else {})})
            if step == 1:
                self.fault = self.verify_old(held, request_id)
                self.unit.allow_fresh()
            return status, kind, raw

    def verify_old(self, held, request_id):
        invocation = self.owners[0]["unit"][0]
        if self.hip_loss is not None:
            fault = self.hip_loss["NATIVE"]["loss_receipt"](invocation, request_id, self.markers,
                                                           route=CHAT, status=self.fault_http["status"])
            self.verify_posts(self.checks["journal"](invocation), self.requests[:2])
            return fault
        rows = self.checks["journal"](invocation)
        self.verify_posts(rows, self.requests[:2])
        require(not any((self.markers / f"stall.{suffix}").exists() for suffix in ("release", "released", "expired")),
                "the scheduler resumed before the native watchdog exit")
        # Check the real Chat route above, then reuse the existing scheduler-log
        # checker with its expected data route for the mechanical log parsing.
        original = ' method=POST path=' + CHAT + ' body_bytes='
        normalized = [dict(row, MESSAGE=row["MESSAGE"].replace(original, " method=POST path=/v1/completions body_bytes="))
                      for row in rows if isinstance(row.get("MESSAGE"), str)]
        return self.stall["native_stall_events"](normalized, self.requests[:2], held)

    def verify_posts(self, rows, expected):
        pattern = self.stall["BASE"]["RECEIVED_POST"]
        lines = dict.fromkeys(row["MESSAGE"].rstrip("\r\n") for row in rows if isinstance(row.get("MESSAGE"), str))
        actual = [match.groups() for line in lines if (match := pattern.search(line))]
        require(actual == [(row["request_id"], CHAT, str(row["body_bytes"])) for row in expected],
                "native journal shows an unexpected request or replay")


def require_typed_hip_loss(status, kind, raw, truncated):
    require(status == 503 and kind.partition(";")[0].strip().lower() == "application/json" and not truncated,
            "expected complete native HTTP 503 device_lost for the registered worker turn")
    body = json.loads(raw)
    error = body.get("error") if isinstance(body, dict) else None
    require(isinstance(error, dict) and error.get("code") == "device_lost",
            "native HTTP error was not Gufo device_lost")


def require_hip_loss_stream(raw, framing):
    require(not framing["truncated"] and framing["sse_done"], "incomplete native HIP event stream")
    for line in raw.splitlines():
        if line.startswith(b"data:") and (payload := line[5:].strip()) and payload != b"[DONE]":
            body = json.loads(payload)
            error = body.get("error") if isinstance(body, dict) else None
            if isinstance(error, dict) and error.get("code") == "device_lost":
                return
    raise RuntimeError("native HIP event stream did not contain device_lost")


def read_hip_response(response, kind):
    length = response.length
    framing = "chunked" if response.chunked else "content-length" if length is not None else "close-delimited"
    raw = bytearray()
    truncated = False
    try:
        while chunk := response.read1(min(8192, (1 << 20) + 1 - len(raw))):
            raw.extend(chunk)
            require(len(raw) <= 1 << 20, "private native HIP response exceeded its bound")
    except http.client.IncompleteRead as incomplete:
        raw.extend(incomplete.partial)
        truncated = True
    require(len(raw) <= 1 << 20, "private native HIP response exceeded its bound")
    body = bytes(raw)
    sample = {"status": response.status, "content_type": kind, "http_framing": framing,
              "http_content_length": length, "truncated": truncated or bool(response.length),
              "body_sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
    if kind.partition(";")[0].strip().lower() == "text/event-stream":
        sample["sse_done"] = bool(re.search(rb"^data:[ \t]*\[DONE\][ \t]*\r?\n\r?\n", body, re.MULTILINE))
    return body, sample


class Bridge(BaseHTTPRequestHandler):
    timeout = 8

    def log_message(self, *_):
        pass

    def respond(self, status, kind, content):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        self.dispatch(lambda: self.reply_json(self.server.backend.control(self.path)))

    def reply_json(self, value):
        self.respond(200, "application/json", json.dumps(value).encode())

    def respond_hip_fault(self, response, framing):
        status, kind, body = response
        self.send_response(status)
        self.send_header("Content-Type", kind)
        mode = framing["http_framing"]
        if mode == "chunked":
            self.send_header("Transfer-Encoding", "chunked")
        elif mode == "content-length":
            self.send_header("Content-Length", str(framing["http_content_length"]))
        else:
            self.send_header("Connection", "close")
        self.end_headers()
        if mode == "chunked":
            if body:
                self.wfile.write(b"%x\r\n" % len(body) + body + b"\r\n")
            if not framing["truncated"]:
                self.wfile.write(b"0\r\n\r\n")
        else:
            self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True

    def do_POST(self):
        def post():
            auth = self.headers.get("Authorization")
            require(not self.headers.get("Transfer-Encoding") and
                    (auth is None or self.server.backend.opencode and self.path == CHAT and auth == "Bearer local-unused"),
                    "unexpected private scheduler relay framing or credentials")
            if self.path in {"/fixture/start", "/fixture/stop"}:
                require(self.headers.get("Content-Length") == "0", "private scheduler control must have no body")
                return self.reply_json(self.server.backend.transition(self.path))
            length = int(self.headers.get("Content-Length", "0"))
            require(self.path == CHAT and 0 < length <= 65536 and not self.headers.get("X-HOS-Shared-Registration")
                    and not self.headers.get("X-HOS-Shared-Worker"), "unexpected private scheduler relay route or registration leak")
            data = self.rfile.read(length)
            require(len(data) == length, "truncated private Pi request")
            backend = self.server.backend
            session = session_id(self.headers) if backend.opencode else self.headers["X-Session-Id"]
            response = backend.forward(data, session)
            if ((backend.opencode or backend.hip_loss is not None) and len(backend.requests) == 2
                    and backend.fault is not None and not backend.fault_closed.is_set()):
                if backend.hip_loss is not None:
                    self.respond_hip_fault(response, backend.fault_http)
                elif backend.deliver_fault:
                    status, kind, body = response
                    if backend.fault_http["truncated"]:
                        # Preserve the physical truncation, including the missing final chunk.
                        self.send_response(status)
                        self.send_header("Content-Type", kind)
                        self.send_header("Transfer-Encoding", "chunked")
                        self.end_headers()
                        if body:
                            self.wfile.write(b"%x\r\n" % len(body) + body + b"\r\n")
                            self.wfile.flush()
                        self.close_connection = True
                    else:
                        self.respond(status, kind, body)
                else:
                    # Hold the reply while the explicit cancellation arm retires its worker.
                    wait_disconnect(self)
                backend.fault_closed.set()
                return
            self.respond(*response)

        self.dispatch(post)

    def dispatch(self, action):
        try:
            action()
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError, http.client.HTTPException, subprocess.SubprocessError) as error:
            self.server.backend.errors.append(f"{self.path}: {error}")
            self.send_error(503)


def native_run(output, argv, *, opencode, deliver_fault, hip_loss_args=None):
    checks = runpy.run_path(str(ROOT / "docs/bench/gufo-gateway-scheduler-recovery.py"))
    hip_loss = (runpy.run_path(str(ROOT / "docs/bench/gufo-gateway-hip-recovery.py"))
                if hip_loss_args is not None else None)

    def exercise(unit, gateway, hos, markers, floor):
        backend = NativeBackend(checks, unit, hos, markers, floor, opencode=opencode,
                                deliver_fault=deliver_fault, response_class=gateway["PiHTTPResponse"],
                                hip_loss=hip_loss)
        with tempfile.TemporaryDirectory(prefix="pi-scheduler-bridge-") as temp, ExitStack() as lifetime:
            path = Path(temp) / "gufo.sock"
            server = lifetime.enter_context(socketserver.ThreadingUnixStreamServer(str(path), Bridge))
            server.backend = backend
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            worker.start()
            lifetime.callback(worker.join, 3)
            lifetime.callback(server.shutdown)
            split = argv.index("--")
            command = [*argv[:split], "--ro-bind", str(path), PHYSICAL_SOCKET, *argv[split:], "--native-child"]
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
                try:
                    stdout, stderr = child.communicate(timeout=365)
                finally:
                    if child.poll() is None:
                        child.terminate()
                        try:
                            child.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait(timeout=5)
            require(child.returncode == 0 and not backend.errors,
                    f"private native Pi composition failed: {backend.errors}, {stderr[-4800:]}")
            receipt = json.loads(stdout)
            require(receipt["verified"] is True and len(backend.owners) == 2 and backend.fault is not None
                    and len(backend.requests) == 3 and {row["session"] for row in backend.requests} == {receipt["opencode_session" if opencode else "pi_session"]},
                    "private receipt and native Pi journals disagree")
            backend.verify_posts(checks["journal"](backend.owners[1]["unit"][0]), backend.requests[2:])
            require(backend.off()["off"], "native Pi composition left a Gufo owner active")
            if hip_loss is not None:
                harness = "opencode" if opencode else "pi"
                require(receipt[f"fault_delivered_to_{harness}"]
                        and receipt["native_hip_http_status"] == backend.fault_http["status"]
                        and receipt[f"{harness}_ingress_body_sha256"] == [row["body_sha256"] for row in backend.requests],
                        "the registered worker did not verify the native HIP response and unchanged request bodies")
            fault_key = "native_hip_loss" if hip_loss is not None else "native_scheduler_loss"
            return {**receipt, fault_key: backend.fault, "native_requests": backend.requests,
                    **({"native_fault_http": backend.fault_http} if deliver_fault else {})}

    if hip_loss is not None:
        hip_loss["run"](hip_loss_args, probe=exercise)
        return
    # Keep the reviewed scheduler runner's image, lease, memory, staged launch,
    # exact cleanup and receipt gates. Replace only its disposable HTTP client.
    checks["run"].__globals__["exercise"] = exercise
    checks["run"](output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--replay", action="store_true", help="private provider-free CPU replay")
    mode.add_argument("--live", action="store_true", help="native bounded Gufo scheduler run under exclusive experiment leases")
    parser.add_argument("--close-delimited-loss", action="store_true",
                        help="use an interrupted close-delimited stream in the private CPU replay")
    parser.add_argument("--hc", type=Path)
    harness = parser.add_mutually_exclusive_group()
    harness.add_argument("--pi-prefix", type=Path)
    harness.add_argument("--opencode", type=Path, help="absolute installed OpenCode binary")
    parser.add_argument("--output", type=Path, help="new private directory for the live receipt")
    parser.add_argument("--deliver-opencode-fault", action="store_true",
                        help="deliver the native Gufo fault and require a failed turn before explicit recovery")
    parser.add_argument("--hip-loss-library", type=Path,
                        help="absolute reviewed process-local HIP loss helper for the live worker")
    parser.add_argument("--hip-loss-sha256", help="SHA-256 of the reviewed process-local HIP loss helper")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--native-child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--opencode-child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--pi-hip-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.close_delimited_loss and not args.replay:
        parser.error("--close-delimited-loss requires --replay")
    if args.deliver_opencode_fault and not (args.opencode or args.opencode_child):
        parser.error("--deliver-opencode-fault requires --opencode")
    hip_loss_args = None
    if args.hip_loss_library is not None or args.hip_loss_sha256 is not None:
        if (not args.live or not (args.opencode or args.pi_prefix) or args.outside_netns is not None
                or args.hip_loss_library is None or not args.hip_loss_library.is_absolute()
                or not re.fullmatch(r"[a-f0-9]{64}", args.hip_loss_sha256 or "")):
            parser.error("HIP loss requires a live worker, an absolute --hip-loss-library and --hip-loss-sha256")
        hip_loss_args = argparse.Namespace(library=args.hip_loss_library, sha256=args.hip_loss_sha256, output=args.output)
    deliver_fault = args.deliver_opencode_fault or hip_loss_args is not None
    if args.pi_hip_child and (not args.outside_netns or not args.native_child or args.opencode_child):
        parser.error("the Pi HIP bridge requires a private native Pi child")
    if args.outside_netns:
        require(not (args.native_child and args.close_delimited_loss), "close-delimited loss is a scripted CPU case")
        print(json.dumps(capsule(args.outside_netns, physical=args.native_child,
                                 close_delimited_loss=args.close_delimited_loss, opencode=args.opencode_child,
                                 deliver_fault=args.deliver_opencode_fault, hip_fault=args.pi_hip_child), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    worker = args.opencode or args.pi_prefix
    if not bwrap or not (args.replay or args.live) or not all(path is not None and path.is_absolute() for path in (args.hc, worker)):
        parser.error("use --replay or --live with Bubblewrap, absolute --hc and one of --pi-prefix or --opencode")
    if args.opencode and args.close_delimited_loss:
        parser.error("--close-delimited-loss only supports Pi")
    if args.live and (not shutil.which("socat") or args.output is None or not args.output.is_absolute()):
        parser.error("--live needs socat and an absolute --output directory")
    files = {"/hos": ROOT, SELF: ROOT / "tests/fixtures/private_hos_pi_launcher.py", HC: args.hc.resolve(strict=True),
             (OPENCODE if args.opencode else "/package"): worker.resolve(strict=True), HOS: ROOT / "scripts/hos",
             "/candidate/lib/hos-gateway": ROOT / "scripts/hos-gateway",
             "/candidate/lib/hos_pi_worker.py": ROOT / "scripts/hos_pi_worker.py",
             "/candidate/lib/hos-numbered-read.mjs": ROOT / "pi-extensions/hos-numbered-read.mjs",
             "/candidate/lib/context/managed-chat-opencode.json": ROOT / "config/opencode.json"}
    argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--clearenv",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--ro-bind", "/usr", "/usr", "--tmpfs", "/usr/local",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8", "--chdir", "/tmp"]
    for target, source in files.items():
        argv.extend(("--ro-bind", str(source), target))
    argv.extend(("--", "/usr/bin/python3", "-B", f"/hos/docs/bench/{Path(__file__).name}",
                 "--outside-netns", os.readlink("/proc/self/ns/net")))
    if args.opencode:
        argv.append("--opencode-child")
    if deliver_fault and args.opencode:
        argv.append("--deliver-opencode-fault")
    if hip_loss_args is not None and args.pi_prefix:
        argv.append("--pi-hip-child")
    if args.close_delimited_loss:
        argv.extend(("--replay", "--close-delimited-loss"))
    if args.live:
        def interrupt(_signum, _frame):
            raise KeyboardInterrupt

        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, interrupt)
        os.umask(0o077)
        native_run(args.output, argv, opencode=args.opencode is not None, deliver_fault=deliver_fault,
                   hip_loss_args=hip_loss_args)
        return 0
    return subprocess.run(argv, timeout=85).returncode


if __name__ == "__main__":
    sys.exit(main())
