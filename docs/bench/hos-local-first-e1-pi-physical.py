#!/usr/bin/env python3
"""Run frozen Pi E1 through one exclusive, privately owned Q8 Gufo."""

import argparse
from contextlib import ExitStack, closing, suppress
from http.server import BaseHTTPRequestHandler
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import signal
import socket
import socketserver
import subprocess as sp
import sys
import threading
import time
from types import SimpleNamespace
import uuid

ROOT = Path(__file__).resolve().parents[2]
CAPTURE = runpy.run_path(str(ROOT / "docs/bench/hos-local-first-e1-pi-capture.py"))
require = CAPTURE["require"]
sha = CAPTURE["sha"]
sys.path.insert(0, str(ROOT / "tests/fixtures"))
from private_hos_physical_native_chain_host import Host, output
import private_hos_pi_launcher as replay

CHAT = "/v1/chat/completions"
PROBES = {"/ready", "/v1/models", "/props", "/slots"}
SESSIONS = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-7[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")
REQUESTS = re.compile(r"r[1-9][0-9]{0,11}")
NATIVE_POST = re.compile(r"\brequest=(r[1-9][0-9]{0,11}) event=received method=POST path=(\S+) body_bytes=([0-9]+)\b")
NATIVE_DONE = re.compile(r"\brequest=(r[1-9][0-9]{0,11}) event=completed method=POST path=(\S+) status=([0-9]+)\b")
PARENT_TOOLS = {"hos_handover", "hos_rebind", "hos_spawn", "hos_cancel", "hos_send", "hos_worker_result"}
WORKER_PREFIX = ("Execute the bounded task below; return a short evidence report. Do not launch GPU/NPU jobs "
                 "or background processes (accelerators are hidden from your shell).\n\n")
MAX_REQUESTS = 20
MAX_BODY = 512 << 10
MAX_REPLY = 4 << 20
MAX_JOURNAL = 8 << 20


def request_role(raw, prompt):
    data = json.loads(raw)
    require(data["model"] == replay.MODEL and data["stream"] is True
            and data["stream_options"] == {"include_usage": True}, "private request left the pinned model and usage route")
    require(all(row.get("role") in {"system", "user", "assistant", "tool"} for row in data["messages"]),
            "private request included an unexpected message role")
    users = [replay.message_text(row["content"]) for row in data["messages"] if row["role"] == "user"]
    if users == [prompt]:
        effort, limit, permitted, role = "xhigh", 32768, PARENT_TOOLS, "supervisor"
    elif users == [WORKER_PREFIX + prompt.removesuffix("\n")]:
        effort, limit, permitted, role = "medium", 16384, {"read", "grep", "find", "ls", "bash"}, "explorer"
    else:
        raise RuntimeError("private request does not match the frozen supervisor or explorer text")
    functions = data.get("tools") or []
    names = {row["function"]["name"] for row in functions if row["type"] == "function"}
    require(data["reasoning_effort"] == effort and data["max_tokens"] == limit
            and names and names <= permitted and len(names) == len(functions),
            "private request left the role-specific tool or generation envelope")
    return role


def physical_journal(raw, identity, records):
    bound = {row["request_id"]: row["request_bytes"] for row in records}
    received, done = {}, set()
    require(0 < len(raw) <= MAX_JOURNAL and raw.endswith(b"\n"), "native container journal unavailable")
    for line in raw.splitlines():
        row = json.loads(line)
        require(row.get("CONTAINER_ID_FULL") == identity["cid"]
                and row.get("CONTAINER_NAME") == row.get("SYSLOG_IDENTIFIER") == identity["container_name"]
                and row.get("_TRANSPORT") == "journal" and row.get("_UID") == str(identity["uid"])
                and row.get("_BOOT_ID") == identity["boot_id"], "native container journal identity changed")
        for request, route, size in NATIVE_POST.findall(row["MESSAGE"]):
            require(route == CHAT and request not in received, "extra or duplicate POST in native journal")
            received[request] = int(size)
        for request, route, code in NATIVE_DONE.findall(row["MESSAGE"]):
            require(route == CHAT and code == "200" and "outcome=completed" in row["MESSAGE"]
                    and request not in done, "Gufo logged an unfinished or duplicate request")
            done.add(request)
    require(bound == received and done == bound.keys() and list(received) == list(bound),
            "native journal does not contain every exact relayed request and only those requests")


class UnixConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/physical-gufo.sock")


class PhysicalState:
    def __init__(self, host, prompt):
        self.host, self.prompt = host, prompt
        self.armed, self.ready = threading.Event(), threading.Event()
        self.lock = threading.Lock()
        self.owned, self.verify, self.failure, self.evidence = None, None, None, None
        self.sessions, self.requests = {}, []

    def authorize(self, raw, session):
        require(SESSIONS.fullmatch(session or "") and not self.evidence and len(self.requests) < MAX_REQUESTS,
                "private relay exceeded its request or session bound")
        role = request_role(raw, self.prompt)
        if not self.sessions:
            require(role == "supervisor", "approved explorer has no enclosing supervisor")
        require(self.sessions.setdefault(role, session) == session
                and len(set(self.sessions.values())) == len(self.sessions),
                "private relay received a changed session or a second explorer")

    def seal(self):
        require(not self.evidence and set(self.sessions) == {"supervisor", "explorer"} and not self.failure,
                "private relay did not see exactly one supervisor and explorer")
        self.verify()
        slots = self.host.hos["gufo_probe"]("/slots")
        require(slots[0] == 200 and self.host.hos["gufo_slot_totals"](slots[1])["processing_slots"] == 0,
                "native slot failed to drain")
        deadline = time.monotonic() + 5
        while True:
            raw = sp.check_output(("/usr/bin/journalctl", "--user", "--quiet", "--no-pager", "-o", "json",
                                   "CONTAINER_ID_FULL=" + self.owned["cid"]), timeout=5)
            try:
                physical_journal(raw, self.owned, self.requests)
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.15)
        self.verify()
        self.evidence = {"version": 1, "identity": self.owned, "requests": self.requests,
                         "slot_drained": True, "journal_sha256": sha(raw)}
        return CAPTURE["encoded"]({"receipt": self.evidence, "gufo_journal": raw.decode()})


class Relay(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(8)
        return super().setup()

    def log_message(self, *_):
        pass

    def reply(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def rejected(self, error):
        state = self.server.state
        state.failure = str(error) if type(error) is RuntimeError else type(error).__name__
        with suppress(OSError):
            self.send_error(503, "private Q8 relay refused")

    def do_GET(self):
        state = self.server.state
        try:
            if self.path == "/arm":
                require(not state.armed.is_set(), "the private relay may be armed only once")
                state.armed.set()
                return self.reply(CAPTURE["encoded"]({"armed": True}))
            if self.path == "/ready" and state.armed.is_set() and not state.ready.is_set() and not state.failure:
                # The private gateway has admitted the load. Its normal readiness
                # poll must wait for the real lease owner's cold startup.
                return self.send_error(503, "private owned GPU is starting")
            require(state.ready.is_set() and state.owned and not state.failure, "private GPU relay is unavailable")
            if self.path == "/identity":
                return self.reply(CAPTURE["encoded"]({"cid": state.owned["cid"]}))
            if self.path == "/evidence":
                with state.lock:
                    return self.reply(state.seal())
            require(self.path in PROBES and not state.evidence, "unexpected physical probe route")
            with closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=3)) as conn:
                conn.request("GET", self.path)
                with conn.getresponse() as probe:
                    body = probe.read(65537)
                    require(probe.status == 200 and len(body) <= 65536, "owned Gufo probe failed")
            self.reply(body)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, http.client.HTTPException, sp.SubprocessError) as error:
            self.rejected(error)

    def do_POST(self):
        state = self.server.state
        try:
            framing = self.headers.get_all("Content-Length", [])
            sessions = self.headers.get_all("X-Session-Id", [])
            require(self.path == CHAT and len(framing) == len(sessions) == 1
                    and re.fullmatch(r"[1-9][0-9]{0,5}", framing[0]) and int(framing[0]) <= MAX_BODY
                    and not any(self.headers.get_all(key) for key in ("Authorization", "X-Api-Key",
                        "Cookie", "Transfer-Encoding", "Content-Encoding", "Expect")),
                    "private relay refused the HTTP route, framing or credentials")
            raw = self.rfile.read(int(framing[0]))
            require(len(raw) == int(framing[0]), "private relay received a short request")
            with state.lock:
                require(state.ready.is_set() and state.owned and not state.failure, "private GPU relay is unavailable")
                state.authorize(raw, sessions[0])
                state.verify()
                started = time.monotonic()
                with closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=70)) as conn:
                    conn.request("POST", CHAT, raw, {"Content-Type": "application/json", "X-Session-Id": sessions[0]})
                    with conn.getresponse() as response:
                        request = response.getheader("X-Request-ID")
                        require(response.status == 200 and "text/event-stream" in response.getheader("Content-Type", "")
                                and REQUESTS.fullmatch(request or "") and all(
                                    row["request_id"] != request for row in state.requests),
                                "the owned Gufo request failed or lacked its unique native ID")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("X-Request-ID", request)
                        self.end_headers()
                        stream = hashlib.sha256()
                        size, last = 0, b""
                        while block := response.read1(8192):
                            state.host.memory()
                            size += len(block)
                            require(size <= MAX_REPLY and time.monotonic() - started <= 110,
                                    "native SSE stream exceeded its byte or time bound")
                            stream.update(block)
                            last = (last + block)[-80:]
                            self.wfile.write(block)
                            self.wfile.flush()
                state.verify()
                require(last.rstrip().endswith(b"data: [DONE]"), "owned Gufo did not finish its native stream")
                state.requests.append({"request_id": request, "request_bytes": len(raw), "request_sha256": sha(raw),
                                       "response_sha256": stream.hexdigest()})
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError,
                http.client.HTTPException, sp.SubprocessError) as error:
            self.rejected(error)


def relay_get(route, timeout=15):
    with closing(UnixConnection("localhost", timeout=timeout)) as client:
        client.request("GET", route)
        with client.getresponse() as reply:
            require(reply.status == 200, f"physical transport refused {route}")
            body = reply.read(2 * MAX_JOURNAL + 1)
            require(len(body) <= 2 * MAX_JOURNAL, "physical transport receipt exceeds its bound")
            return json.loads(body)


def capsule_wire(handler, method):
    headers = {"Content-Type": "application/json"}
    raw = None
    if method == "POST":
        size = int(handler.headers["Content-Length"])
        require(0 < size <= MAX_BODY, "private gateway exceeded the approved POST body")
        raw = handler.rfile.read(size)
        headers["X-Session-Id"] = handler.headers["X-Session-Id"]
    with closing(UnixConnection("localhost", timeout=120)) as client:
        client.request(method, handler.path, raw, headers)
        with client.getresponse() as answer:
            handler.send_response(answer.status)
            for name in ("Content-Type", "Content-Length", "X-Request-ID"):
                if value := answer.getheader(name):
                    handler.send_header(name, value)
            handler.end_headers()
            while block := answer.read1(8192):
                handler.wfile.write(block)
                handler.wfile.flush()


def preserve_capsule_failure(directory, failure, fixture, hos, events):
    root = fixture.runtime / "hos/pi-supervisors"
    files = []
    for session in sorted(root.glob("*/session"))[:2]:
        files.append((session / "ready.json", 65536, True))
        files.extend((path, 8 << 20, True) for path in sorted(session.glob("sessions/*.jsonl"))[:2])
    files.append((hos.METRICS, 8 << 20, False))
    copies = {}
    for path, limit, private in files:
        try:
            identity, raw = CAPTURE["snapshot"](path, limit, missing=True, private=private)
            if identity is not None:
                relative = Path("capsule") / path.name
                copies[str(relative)] = CAPTURE["save"](directory, relative, raw)
        except (OSError, RuntimeError) as error:
            copies[path.name] = {"snapshot_error": type(error).__name__}
    receipt = {"state": "capsule_failed", "reason": str(failure), "transitions": fixture.transitions,
               "fixture_errors": fixture.errors, "events": events, "files": copies}
    CAPTURE["save"](directory, "capsule.json", CAPTURE["encoded"](receipt))


def capsule(args):
    require({name for _, name in socket.if_nameindex()} == {"lo"} and not any(
        Path("/dev", name).exists() for name in ("dri", "kfd", "accel")), "private capsule exposed host network or devices")
    scratch = Path("/scratch")
    fixture = replay.HostFixture(scratch, shared=True)
    home, shim = scratch / "home", scratch / "shim"
    for folder in (home, shim):
        folder.mkdir(mode=0o700)
    for name in ("systemctl", "podman"):
        preamble = 'if [ "$2" = daemon-reload ]; then exit 0; fi\n' if name == "systemctl" else ""
        mode = "unit" if name == "systemctl" else "podman"
        target = shim / name
        target.write_text("#!/bin/sh\n" + preamble + f'exec /usr/bin/python3 -B '
                          f'/candidate/tests/fixtures/private_hos_pi_launcher.py --{mode}-shim "$@"\n')
        target.chmod(0o700)
    env = {"HOME": str(home), "PATH": f"{shim}:/usr/bin:/bin", "TERM": "xterm-256color", "LANG": "C.UTF-8",
           "PYTHONDONTWRITEBYTECODE": "1", "HOS_HC": "/hc", "HC_SOCKET": str(scratch / "hc.sock"),
           "HC_SESSION": "private-pi-e1", "HC_DRAFT_MS": "0", "FIXTURE_SYSTEMD_SOCKET": str(fixture.address),
           "HOS_SUPERVISOR_POLICY": "local-first", "HOS_SUPERVISOR_STATE_DIR": str(scratch / "controller"),
           "HOS_MCP_DELEGATION_WORKTREE": str(args.worker)}
    for name in ("CONFIG_HOME", "DATA_HOME", "CACHE_HOME", "STATE_HOME", "RUNTIME_DIR"):
        folder = fixture.runtime if name == "RUNTIME_DIR" else scratch / name.lower()
        folder.mkdir(mode=0o700, exist_ok=True)
        env["XDG_" + name] = str(folder)
    os.environ.update(env)
    sp.run(("/usr/bin/bash", ROOT / "scripts/install.sh"), cwd=ROOT, check=True, timeout=20)
    lib = home / ".local/lib/herdr-opencode-supervised"
    config = home / ".config/hos/host.env"
    config.write_text("HOS_WORKER_HARNESS_POLICY=pi-only\nHOS_FAILOVER_GPU_QUALIFIED=1\nHOS_GPU_QUANTIZATION=q8\n"
                      "HOS_GPU_CONTEXT=262144\nGUFO_SPECULATIVE=mtp\nHOS_GPU_SESSIONS=1\nHOS_GPU_VISION=0\n"
                      f"GUFO_MODEL_REL={args.model_relative}\nHOS_PI_PACKAGE=/pi-package\nHOS_MEM_FLOOR_GIB=1\n")
    env["HOS_HOST_ENV"] = str(config)
    os.environ.update(env)
    native = SimpleNamespace(installed=lib, worktree=args.parent, worker=args.worker, assignment=args.assignment,
        output=args.output, hc=Path("/hc"), pi_prefix=Path("/pi-package"), request_id="physical-e1-pi",
        turn_seconds=args.turn_seconds)
    inputs = CAPTURE["frozen_inputs"](native)
    CAPTURE["verify_assets"](lib, native.hc, native.pi_prefix)
    replay.GATEWAY = str(lib / "hos-gateway")

    def witnesses():
        # Called by the gateway's systemd start shim after its memory admission.
        # The real exclusive host still independently admits and owns the load.
        require(relay_get("/arm", timeout=5) == {"armed": True}, "private physical start was not armed")
        fixture.invocation = uuid.uuid4().hex
        fixture.unit_process = sp.Popen(("/usr/bin/python3", "-c", "import time; time.sleep(360)",
            "--speculative", "mtp", "--context", "262144", "--sessions", "1",
            "--served-model-name", replay.MODEL, "--model", "/models/" + args.model_relative))
        fixture.replace_container()

    fixture.start_witnesses = witnesses
    replay.GufoFixture.do_GET = lambda handler: capsule_wire(handler, "GET")
    replay.GufoFixture.do_POST = lambda handler: capsule_wire(handler, "POST")
    evidence = {}
    events = []

    def observe(handler, data):
        if len(events) < 48:
            events.append({"kind": "gateway", "method": handler.command, "route": handler.path.split("?", 1)[0],
                           "bytes": len(data or b"")})

    class Lane:
        runtime = fixture.runtime
        epoch = None

        def __init__(self, hos, lane):
            self.hos, self.lane = vars(hos), lane
            self.private_invocation = None

        def cold(self, agent_slot="free"):
            require(not self.lane.held and fixture.gpu is None and not fixture.held("gpu")
                    and fixture.held("agent-gpu") == (agent_slot == "held"), "private lease not cold")

        def verify_running(self):
            if not self.lane.mutex.acquire(blocking=False):
                return False
            try:
                if not fixture.gpu or not self.lane.held:
                    return False
                require(fixture.held("gpu") and fixture.held("agent-gpu") and self.private_invocation in (
                    None, fixture.invocation), "private runtime GPU or parent scope changed")
                self.private_invocation = fixture.invocation
                if self.epoch is None:
                    self.epoch = relay_get("/identity")["cid"]
                    require(re.fullmatch(r"[a-f0-9]{64}", self.epoch), "invalid private physical Gufo identity")
                return True
            finally:
                self.lane.mutex.release()

        def status(self):
            return self.lane.status()

        def close(self):
            with self.lane.mutex:
                if self.lane.held:
                    self.lane._release()
            require(not any(fixture.held(lease) for lease in ("agent-gpu", "gpu")),
                    "private runtime GPU or assignment lease survived cleanup")

    def journal(_):
        evidence.update(relay_get("/evidence"))
        return evidence["gufo_journal"].encode()

    with fixture.service(), replay.private_gateway(fixture, observe_request=observe) as (hos, lane):
        check_memory = hos.check_memory

        def observed_admission(key, settings):
            event = {"kind": "memory-admission", "key": key, "available_gib": round(hos.mem_available_gib(), 2),
                     "footprint_gib": hos.footprint_gib(key, settings), "floor_gib": hos.mem_floor_gib(settings)}
            events.append(event)
            try:
                check_memory(key, settings)
            except Exception as error:
                event["error"] = str(error)
                raise
            event["passed"] = True

        hos.check_memory = observed_admission
        try:
            result = CAPTURE["collect"](native, Lane(hos, lane), env, inputs, journal,
                                        physical_receipt=lambda: evidence["receipt"])
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, sp.SubprocessError) as error:
            preserve_capsule_failure(args.output / "failure", error, fixture, hos, events)
            raise
    require(not fixture.errors, "private gateway host shim raised during capture")
    print(json.dumps(result), flush=True)


def stop_child(child):
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=5)
        except sp.TimeoutExpired:
            child.kill()
            child.wait(timeout=3)


def run_host(args):
    CAPTURE["frozen_inputs"](SimpleNamespace(worktree=args.parent, worker=args.worker, assignment=args.assignment))
    for path in (args.output, args.scratch):
        require(path.is_absolute() and path.resolve(strict=True) == path and path.is_dir()
                and path.stat().st_uid == os.geteuid() and path.stat().st_mode & 0o777 == 0o700
                and not any(path.iterdir()), "output and scratch must be distinct empty canonical 0700 folders")
    require(args.output != args.scratch, "use separate host and capture roots")
    stopped = threading.Event()

    def interrupt(*_):
        stopped.set()
        raise KeyboardInterrupt("physical E1 trial interrupted")

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupt)
    config = Path.home() / ".config/hos/host.env"
    before = sha(config.read_bytes())
    host = Host(args.scratch, args.gpu_profile, args.flm, stopped)
    state = PhysicalState(host, CAPTURE["FROZEN"]["frozen_input"](args.assignment).decode())
    succeeded = False

    def failed_relay():
        if not succeeded:
            receipt = {"state": "physical_capture_failed", "armed": state.armed.is_set(),
                       "ready": state.ready.is_set(), "identity": state.owned, "relay_error": state.failure,
                       "completed_requests": state.requests}
            CAPTURE["save"](args.scratch, "failure.json", CAPTURE["encoded"](receipt))

    with ExitStack() as stack:
        stack.callback(failed_relay)
        sock = args.scratch / "relay.sock"
        server = stack.enter_context(socketserver.ThreadingUnixStreamServer(str(sock), Relay))
        sock.chmod(0o600)
        server.state, server.daemon_threads = state, True
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .03}, daemon=True)
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(server.shutdown)
        hc, pi = (path.resolve(strict=True) for path in (args.hc, args.pi_prefix))
        argv = ["bwrap", "--clearenv", "--unshare-net", "--unshare-pid", "--unshare-ipc", "--die-with-parent",
                "--new-session", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
                "--tmpfs", "/scratch", "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(ROOT),
                "/candidate", "--ro-bind", str(hc), "/hc", "--ro-bind", str(pi), "/pi-package",
                "--ro-bind", str(sock), "/physical-gufo.sock"]
        common = Path(os.fsdecode(CAPTURE["FROZEN"]["command"](
            ("git", "rev-parse", "--path-format=absolute", "--git-common-dir"), CAPTURE["GIT_ENV"], args.parent
        )).strip()).resolve(strict=True)
        for path in (common, args.parent, args.worker, args.assignment):
            argv.extend(("--ro-bind", str(path), str(path)))
        argv.extend(("--bind", str(args.output), str(args.output), "--chdir", "/scratch", "--",
                     "/usr/bin/python3", "-B", "/candidate/docs/bench/hos-local-first-e1-pi-physical.py",
                     "--capsule", "--parent", str(args.parent), "--worker", str(args.worker),
                     "--assignment", str(args.assignment), "--output", str(args.output),
                     "--model-relative", host.gpu["GUFO_MODEL_REL"], "--turn-seconds", str(args.turn_seconds)))
        child = sp.Popen(argv, stdout=sp.PIPE, stderr=sp.PIPE)
        stack.callback(stop_child, child)
        deadline = time.monotonic() + 28
        while not state.armed.wait(.1):
            if child.poll() is not None:
                _, error = child.communicate()
                raise RuntimeError("private capsule bootstrap failed: " + error.decode(errors="replace")[-1400:])
            require(time.monotonic() < deadline, "private Pi bootstrap did not arm the owned accelerator")
        started = time.monotonic()
        with host.owned("gpu") as (owned, verify):
            verify()
            cid = owned["cid"]
            name = output("/usr/bin/podman", "container", "inspect", "--format", "{{.Name}}", cid)
            require(re.fullmatch(r"hos-gufo-native-chain-[a-f0-9]{12}", name), "private Gufo name changed")
            state.owned = {**owned, "container_name": name, "uid": os.geteuid(),
                           "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")}
            state.verify = verify
            state.ready.set()
            load_time = round(time.monotonic() - started, 3)
            native, error = child.communicate(timeout=args.turn_seconds + 55)
            require(child.returncode == 0 and state.evidence and not state.failure,
                    "private physical capsule rejected: " + (state.failure or error.decode(errors="replace")[-1400:]))
            verify()
        require(sha(config.read_bytes()) == before, "installed HOS profile changed during private run")
        succeeded = True
    report = {"state": "private_physical_capture", "container_id": cid, "requests": len(state.requests),
              "window_sha256": sha((args.output / "window.json").read_bytes()),
              "host_owned_sha256": sha((args.output / "host-owned.json").read_bytes()),
              "physical_ready_seconds": load_time, "minimum_available_gib": host.minimum,
              "container_released": True, "installed_profile_unchanged": True, "capsule": json.loads(native.splitlines()[-1])}
    CAPTURE["save"](args.output, "host-completion.json", CAPTURE["encoded"](report))
    print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capsule", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--model-relative", help=argparse.SUPPRESS)
    for name in ("parent", "worker", "assignment", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("scratch", "gpu-profile", "flm", "hc", "pi-prefix"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--turn-seconds", type=int, default=190)
    args = parser.parse_args()
    require(0 < args.turn_seconds <= 240, "native turn budget must be within 240 seconds")
    if args.capsule:
        return capsule(args)
    require(all((args.scratch, args.gpu_profile, args.flm, args.hc, args.pi_prefix)),
            "physical execution requires all host pins and explicit private paths")
    return run_host(args)


if __name__ == "__main__":
    main()
