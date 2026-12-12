"""Private service shim and an ordinary native foreground worker for the observer fixture."""

from contextlib import contextmanager, closing
import hashlib
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import socket
import socketserver
import subprocess as sp
import sys
import threading
from types import SimpleNamespace

from observer import (
    BUILD_LOG, MARKER, MODEL, ROOT, SCRIPTS, TITLE, ScriptedProvider, invoke,
    native_observer_counts, native_worker, observe, observer_metrics, observer_request,
    observations, require, wait_for,
)


API_PORT, GATEWAY_PORT = 18081, 18091
LIGHT = "qwen3.5:4b"
TASK = "Return the synthetic ordinary-worker completion."
REPLY = "Ordinary private foreground completed."
SOCKET = ROOT / "ordinary-unit.sock"
UNIT = "hos-npu.service"


class Provider(ScriptedProvider):
    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        body = json.dumps({"data": [{"id": self.server.model}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.server.model == MODEL:
            return super().do_POST()
        size = int(self.headers.get("Content-Length", "0"))
        if self.path != "/v1/chat/completions" or not 1 <= size <= 512 * 1024:
            return self.send_error(400)
        payload = json.loads(self.rfile.read(size))
        wire = json.dumps(payload.get("messages", []))
        if payload.get("model") != LIGHT or TASK not in wire or payload.get("stream") is not True:
            self.server.foreground.append("unexpected")
            return self.send_error(400)
        title = any(row.get("role") == "system" and str(row.get("content", "")).startswith("You name conversations")
                    for row in payload["messages"])
        self.server.foreground.append("title" if title else "primary")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def chunk(text, finish):
            delta = {"role": "assistant", "content": text} if text else {}
            row = {"id": "ordinary-fixture", "object": "chat.completion.chunk", "created": 1, "model": LIGHT,
                   "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(("data: " + json.dumps(row) + "\n\n").encode())
            self.wfile.flush()

        if title:
            chunk("Private fixture", "stop")
        else:
            chunk(REPLY, None)
            self.server.entered.set()
            require(self.server.release.wait(12), "ordinary scripted generation did not release")
            chunk("", "stop")
        self.wfile.write(b"data: [DONE]\n\n")


class UnitCommand(socketserver.StreamRequestHandler):
    def handle(self):
        unit = self.server.unit
        args = json.loads(self.rfile.readline())
        try:
            if args == ["--user", "show", "-p", "ActiveState", "--value", UNIT]:
                output = "active\n" if unit.provider else "inactive\n"
            elif args == ["--user", "start", UNIT]:
                unit.start()
                output = ""
            else:
                require(args == ["--user", "stop", UNIT], f"unexpected private NPU service command: {args}")
                unit.stop()
                output = ""
            result = {"status": 0, "output": output}
        except (OSError, RuntimeError) as error:
            result = {"status": 1, "output": str(error)}
        self.wfile.write((json.dumps(result) + "\n").encode())


class PrivateUnit:
    def __init__(self, state):
        self.selector = state / "npu.env"
        self.lifecycle = []
        self.requests = []
        self.foreground = []
        self.entered, self.release = threading.Event(), threading.Event()
        self.provider = self.thread = None

    def start(self):
        require(self.provider is None, "private NPU service was already active")
        selector = self.selector.read_text()
        model = {f"FLM_MODEL={tag}\n": tag for tag in (LIGHT, MODEL)}.get(selector)
        require(model is not None, "unexpected model selection by HOS")
        self.provider = ThreadingHTTPServer(("127.0.0.1", API_PORT), Provider)
        self.provider.model, self.provider.requests = model, self.requests
        self.provider.foreground = self.foreground
        self.provider.entered, self.provider.release = self.entered, self.release
        self.thread = threading.Thread(target=self.provider.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        self.thread.start()
        self.lifecycle.append(("start", model))

    def stop(self):
        if self.provider is None:
            return
        model = self.provider.model
        self.provider.shutdown()
        self.provider.server_close()
        self.thread.join(2)
        require(not self.thread.is_alive(), "private NPU service did not retire")
        self.provider = self.thread = None
        self.lifecycle.append(("stop", model))

    @contextmanager
    def serve(self):
        with socketserver.UnixStreamServer(str(SOCKET), UnitCommand) as server:
            server.unit = self
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
            thread.start()
            try:
                yield
            finally:
                self.release.set()
                server.shutdown()
                thread.join(2)
                self.stop()


def unit_cli():
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(4)
        connection.connect(str(SOCKET))
        connection.sendall((json.dumps(sys.argv[1:]) + "\n").encode())
        with connection.makefile() as stream:
            result = json.loads(stream.readline())
    print(result["output"], end="", file=sys.stdout if result["status"] == 0 else sys.stderr)
    return result["status"]


@contextmanager
def process(argv, env, scratch_log, *, cwd=ROOT, stop_signal=signal.SIGTERM):
    with scratch_log.open("wb") as stream, sp.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=sp.STDOUT) as child:
        try:
            yield child
        except BaseException:
            print(scratch_log.read_text(errors="replace")[-2000:], file=sys.stderr)
            raise
        finally:
            if child.poll() is None:
                child.send_signal(stop_signal)
                try:
                    child.wait(timeout=4)
                except sp.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=4)


def ready():
    try:
        with closing(HTTPConnection("127.0.0.1", GATEWAY_PORT, timeout=.5)) as connection:
            connection.request("GET", "/hos/status")
            with connection.getresponse() as response:
                return response.status == 200 and json.load(response)["backend"] == "npu"
    except (OSError, KeyError):
        return False


def ordinary_worker_probe(alpha, settings, env, version):
    home = ROOT / "ordinary-home"
    config = home / ".config"
    runtime = ROOT / "ordinary-runtime"
    state = runtime / "hos"
    data = ROOT / "ordinary-memory"
    repository = ROOT / "ordinary-project"
    checkout = ROOT / "ordinary-checkout"
    bin_dir = ROOT / "ordinary-bin"
    for path in (config, runtime, data, repository, bin_dir):
        path.mkdir(mode=0o700, parents=True)
    (config / "opencode").mkdir()
    shutil.copyfile("/fixture/opencode.json", config / "opencode/opencode.json")
    systemctl = bin_dir / "systemctl"
    systemctl.write_text("#!/bin/sh\nexec /usr/bin/python3 -B /fixture/private_claude_mem_ordinary_worker.py \"$@\"\n")
    systemctl.chmod(0o700)
    env = dict(env, HOME=str(home), XDG_CONFIG_HOME=str(config), XDG_RUNTIME_DIR=str(runtime),
               PATH=f"{bin_dir}:/runtime:/usr/bin:/bin", CLAUDE_MEM_DATA_DIR=str(data),
               **{f"OPENCODE_DISABLE_{name}": "1" for name in ("AUTOUPDATE", "MODELS_FETCH", "FREE_MODELS", "PROJECT_CONFIG", "CLAUDE_CODE")})
    (data / "settings.json").write_text(json.dumps({**settings, "CLAUDE_MEM_OPENAI_COMPAT_BASE_URL":
                                                    f"http://127.0.0.1:{GATEWAY_PORT}/observer/v1"}))
    host_env = ROOT / "ordinary.host.env"
    env["HOS_HOST_ENV"] = str(host_env)
    base = "HOS_WARM_TTL=4\nHOS_MEM_FLOOR_GIB=0\n"
    host_env.write_text(base)
    invoke(["git", "init", "-q"], cwd=repository, env=env)
    invoke(["git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--allow-empty", "-qm", "ordinary worker seed"], cwd=repository, env=env)
    invoke(["git", "worktree", "add", "--detach", str(checkout)], cwd=repository, env=env)
    task = ROOT / "ordinary.task"
    task.write_text(TASK)
    unit = PrivateUnit(state)
    gateway = [sys.executable, "-B", str(SCRIPTS / "hos-gateway")]
    worker = [sys.executable, "-B", str(SCRIPTS / "hos"), "worker", "--backend", "npu", "--npu-profile", "light",
              "--role", "light-editor", "--worktree", str(checkout), "--task", str(task), "--timeout", "20",
              "--opencode", "/runtime/opencode"]
    holds = runpy.run_path(str(SCRIPTS / "hos"))["lease_status"]
    holds.__globals__["STATE"] = state
    metrics = home / ".local/state/hos/metrics.jsonl"

    def statuses():
        return [row["status"] for row in observer_metrics(SimpleNamespace(METRICS=metrics))
                if row["source"] == "observer"]

    lease_names = ("npu", "agent-npu", "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16])

    with unit.serve():
        with process(gateway, env, ROOT / "ordinary-disabled.log", stop_signal=signal.SIGINT):
            wait_for(ready, "default private gateway did not start")
            require(b"observer disabled" in observer_request(GATEWAY_PORT, 503)
                    and not unit.lifecycle, "default production config admitted an observer")
        host_env.write_text(base + "HOS_CONTEXT_OBSERVER=1\nHOS_CONTEXT_OBSERVER_PROFILE=balanced\n")
        with process(gateway, env, ROOT / "ordinary-gateway.log", stop_signal=signal.SIGINT):
            wait_for(ready, "opt-in private gateway did not start")
            with native_worker(env, version, gateway_port=GATEWAY_PORT), \
                    process(worker, env, ROOT / "ordinary-worker.log", cwd=checkout) as child:
                try:
                    require(unit.entered.wait(12), "ordinary native OpenCode did not reach the private provider")
                    require(all(holds(name) == "held" for name in lease_names) and child.poll() is None
                            and holds("experiment-npu") == "free" and holds("gpu") == "free",
                            "ordinary worker does not own its three private leases")
                    original = unit.provider
                    observe("alpha-ordinary", alpha, env)
                    wait_for(lambda: len(statuses()) >= 2, "native observer did not defer during ordinary foreground")
                    require(set(statuses()) == {503} and unit.provider is original
                            and unit.lifecycle == [("start", LIGHT)] and not unit.requests and not observations(data)
                            and native_observer_counts("alpha-ordinary", env)["pending"] == 1,
                            "observer forwarded, replaced the foreground service, or lost its event")
                finally:
                    unit.release.set()
                require(child.wait(timeout=9) == 0 and REPLY in (ROOT / "ordinary-worker.log").read_text(),
                        "ordinary foreground did not finish through its normal harness")
                require(holds(lease_names[-1]) == "free"
                        and unit.lifecycle[:2] == [("start", LIGHT), ("stop", LIGHT)],
                        "ordinary foreground did not release its model and leases")
                rows = wait_for(lambda: observations(data), "native observer did not retry after worker exit", seconds=14)
                require(len(rows) == 1 and rows[0][1:3] == (TITLE, "fixture/alpha") and MARKER in rows[0][3]
                        and str(BUILD_LOG) in rows[0][4] and unit.requests == [(MODEL, True, False)],
                        "observer did not persist exactly one scoped original observation")
                wait_for(lambda: unit.provider is None and all(holds(name) == "free" for name in lease_names),
                         "normal warm TTL did not release the observer's private model")
                counts = native_observer_counts("alpha-ordinary", env)
                codes = statuses()
                require(len(codes) >= 3 and codes[-1] == 200 and set(codes[:-1]) == {503}
                        and unit.lifecycle == [("start", LIGHT), ("stop", LIGHT), ("start", MODEL), ("stop", MODEL)]
                        and unit.foreground.count("primary") == 1 and "unexpected" not in unit.foreground
                        and counts["committed"] == sum(counts.values()) == 1,
                        f"unexpected status, model lifecycle or foreground calls: "
                        f"{statuses()!r}, {unit.lifecycle!r}, {unit.foreground!r}")
    return {"default_observer_disabled": True, "actual_ordinary_worker_and_gateway": True,
            "foreground_stream_continued": True, "observer_persisted_after_worker_exit": True,
            "gateway_statuses": statuses(), "foreground_requests": unit.foreground,
            "ordinary_warm_ttl_cleanup": True, "leases_released": True}


if __name__ == "__main__":
    sys.exit(unit_cli())
