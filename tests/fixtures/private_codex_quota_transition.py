#!/usr/bin/env python3
"""Replay Codex quota input via a native app-server in private loopback."""
import importlib.machinery
import importlib.util
import json
import os
import selectors
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

MODEL = "gpt-5.3-codex"
HOLDER = "codex:quota-fixture"
SCRIPTS = Path("/hos")
SCRATCH = Path("/scratch")


def require(ok, description):
    if not ok:
        raise RuntimeError(description)


def until(probe, description, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = probe()
        if result:
            return result
        time.sleep(0.05)
    raise RuntimeError(description)


@contextmanager
def process(args, *, proxy=False):
    stream = subprocess.PIPE if proxy else subprocess.DEVNULL
    with subprocess.Popen(args, stdin=stream, stdout=stream, stderr=subprocess.PIPE) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)


class Client:
    def __init__(self, proxy):
        loader = importlib.machinery.SourceFileLoader("hos_quota_hook", str(SCRIPTS / "hos-quota-hook"))
        hook = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(hook)
        self.source = proxy.stdout
        self.transport = hook.CodexSocket(proxy)
        self.messages = []
        with selectors.DefaultSelector() as selector:
            selector.register(self.source, selectors.EVENT_READ)
            self.transport.connect(selector)
        self.sequence = 0
        self.events = []
        require("result" in self.request("initialize", {
            "clientInfo": {"name": "hos_quota_fixture", "version": "1"},
        }), "native initialization failed")
        self.send({"method": "initialized"})

    def send(self, message):
        self.transport.send(message)

    def wait(self, predicate):
        deadline = time.monotonic() + 15
        with selectors.DefaultSelector() as selector:
            selector.register(self.source, selectors.EVENT_READ)
            while time.monotonic() < deadline:
                if not self.messages:
                    if not selector.select(max(0, deadline - time.monotonic())):
                        break
                    raw = self.source.read1(8192)
                    require(raw, "native connection closed unexpectedly")
                    self.messages.extend(self.transport.feed(raw))
                while self.messages:
                    event = self.messages.pop(0)
                    if "method" in event:
                        self.events.append(event)
                    if predicate(event):
                        return event
        raise RuntimeError("native response deadline expired")

    def request(self, method, params=None):
        self.sequence += 1
        self.send({"id": self.sequence, "method": method, "params": params})
        return self.wait(lambda row: row.get("id") == self.sequence)

    def turn(self, thread_id, prompt):
        started = self.request("turn/start", {"threadId": thread_id, "input": [
            {"type": "text", "text": prompt, "text_elements": []},
        ]})["result"]["turn"]["id"]
        completed = self.wait(lambda row: row.get("method") == "turn/completed"
                              and row["params"]["turn"]["id"] == started)
        return completed["params"]["turn"]["status"]


@contextmanager
def app_server(home):
    home.mkdir(exist_ok=True)
    os.environ["CODEX_HOME"] = str(home)
    with process(["codex", "app-server", "--listen", "unix://"]) as daemon:
        def find_socket():
            if daemon.poll() is not None:
                raise RuntimeError(f"app-server exited: {daemon.stderr.read().decode()}")
            return next((path for path in home.rglob("*") if path.is_socket()), None)
        until(find_socket, "native default control socket did not appear")
        with process(["codex", "app-server", "proxy"], proxy=True) as proxy:
            yield Client(proxy)


def supervisor(*args):
    return json.loads(subprocess.check_output([sys.executable, "-B", SCRIPTS / "hos-supervisor", *args],
                                             timeout=10))


def quota():
    return supervisor("quota-status", "--source", "codex", "--include-signal")


def replay():
    require({name for _, name in socket.if_nameindex()} == {"lo"}, "private loopback required")
    require(os.readlink("/proc/self/ns/net") != sys.argv[1], "the network namespace must differ from the host")
    require(not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")), "unexpected accelerator")
    os.environ["CODEX_HOME"] = str(SCRATCH)
    version = subprocess.check_output(["codex", "--version"], text=True, timeout=5).strip()
    require(version == "codex-cli 0.177.3", f"expected Codex 0.177.3, got {version}")

    os.environ.update(HOS_SUPERVISOR_PROJECT="private-codex-quota",
                      HOS_SUPERVISOR_STATE_DIR=str(SCRATCH / "ledger"),
                      HOS_SUPERVISOR_ID=HOLDER, HOS_SUPERVISOR_GEN="1")
    project = SCRATCH / "project"
    project.mkdir()
    supervisor("init", "--holder", HOLDER)
    with app_server(SCRATCH / "plain") as client:
        unauthenticated = client.request("account/rateLimits/read")["error"]
        require(unauthenticated["code"] == -32600 and "authentication required" in unauthenticated["message"],
                f"unexpected unauthenticated result: {unauthenticated}")
        control = subprocess.run([sys.executable, "-B", SCRIPTS / "hos-quota-hook", "codex", "--watch"],
                                 capture_output=True, timeout=10)
        require((control.returncode, control.stderr) ==
                (1, b"hos-quota-hook: codex watch app-server request failed\n"),
                "unauthenticated native watcher did not exit with a redacted diagnostic")
        home = SCRATCH / "plain"
        control_path = next(path.resolve(strict=True) for path in home.rglob("*") if path.is_socket())
        expected_file = SCRATCH / "scope.json"
        with os.fdopen(os.open(expected_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as scope:
            json.dump({"userId": "fixture-user", "workspaceAccountId": "fixture-workspace"}, scope)
        scoped = subprocess.run([sys.executable, "-B", SCRIPTS / "hos-quota-hook", "codex", "--watch-account",
                                 "--socket", str(control_path), "--expected-scope-file", str(expected_file)],
                                capture_output=True, timeout=10)
        require((scoped.returncode, scoped.stderr) ==
                (1, b"hos-quota-hook: codex watch-account account_unavailable\n"),
                f"scoped native watcher did not reject missing account: {scoped.stderr.decode()}")
        require(quota()["status"] == "unknown", "unauthenticated watcher changed Codex quota")

    reset = int(time.time()) + 3600
    traffic = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, status, content_type, payload, used_percent=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            if used_percent is not None:
                self.send_header("x-codex-primary-used-percent", str(used_percent))
                self.send_header("x-codex-primary-window-minutes", "300")
                self.send_header("x-codex-primary-reset-at", str(reset))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path != "/v1/usage/me" or "Authorization" in self.headers:
                self.send_error(400)
                return
            traffic.append("usage")
            payload = {"reached": False, "usage_periods": [{
                "period": "month", "period_start": reset - 30 * 86400, "period_end": reset,
                "current_usage_amount": {"amount": "0.00", "unit": "usd"},
                "effective_usage_limit": {"amount": "10.00", "unit": "usd"},
            }]}
            self.respond(200, "application/json", json.dumps(payload).encode())

        def do_POST(self):
            size = int(self.headers["Content-Length"])
            if self.path != "/v1/responses" or "Authorization" in self.headers or not 1 <= size <= 2_000_000:
                self.send_error(400)
                return
            body = json.loads(self.rfile.read(size))
            prompt = [part["text"] for item in body["input"] if item.get("role") == "user"
                      for part in item["content"] if part["type"] == "input_text"][-1]
            if body["model"] != MODEL or prompt not in ("fixture exhausted", "fixture healthy"):
                self.send_error(400)
                return
            traffic.append(prompt)
            if prompt == "fixture exhausted":
                payload = {"error": {"type": "usage_limit_reached", "message": "synthetic quota limit",
                                     "resets_at": reset}}
                self.respond(429, "application/json", json.dumps(payload).encode(), 100)
                return
            message = {"type": "message", "id": "msg_fixture", "role": "assistant", "status": "completed",
                       "content": [{"type": "output_text", "text": "Fixture complete.", "annotations": []}]}
            response = {"id": "resp_fixture", "object": "response", "created_at": 0, "status": "completed",
                        "model": MODEL, "output": [message],
                        "usage": {"input_tokens": 40, "output_tokens": 6, "total_tokens": 46}}
            events = [{"type": "response.created", "response": {**response, "status": "in_progress",
                                                                "output": [], "usage": None}},
                      {"type": "response.output_item.done", "output_index": 0, "item": message},
                      {"type": "response.completed", "response": response}]
            payload = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
            self.respond(200, "text/event-stream", payload.encode(), 20)

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
        Thread(target=provider.serve_forever, daemon=True).start()
        home = SCRATCH / "usage"
        home.mkdir()
        (home / "config.toml").write_text(f"""
model = "{MODEL}"
model_provider = "private_fixture"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
check_for_update_on_startup = false
[model_providers.private_fixture]
name = "HOS loopback fixture"
base_url = "http://127.0.0.1:{provider.server_port}/v1"
usage_url = "http://127.0.0.1:{provider.server_port}/v1/usage/me"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""")
        try:
            observe(home, project, traffic, reset, version, unauthenticated)
        finally:
            provider.shutdown()


def observe(home, project, traffic, reset, version, unauthenticated):
    with app_server(home) as client:
        read = client.request("account/rateLimits/read")
        require("result" in read, f"provider usage read failed: {read}")
        initial = read["result"]
        snapshot = initial["rateLimits"]
        require(snapshot["limitId"] == "private_fixture" and snapshot["primary"] is None
                and snapshot["secondary"] is None and initial["ordinaryUsageAllowed"] is None
                and snapshot["individualLimit"]["unit"] == "usd", f"unexpected provider snapshot: {initial}")
        thread = client.request("thread/start", {"cwd": str(project)})["result"]["thread"]["id"]
        with process([sys.executable, "-B", SCRIPTS / "hos-quota-hook", "codex", "--watch"]) as watcher:
            until(lambda: traffic.count("usage") == 2, "default watcher did not read the native account snapshot")
            require(quota()["status"] == "unknown", "spend-only snapshot changed Codex quota")
            with process(["codex", "app-server", "proxy"], proxy=True) as observer_proxy:
                idle = Client(observer_proxy)
                require(client.turn(thread, "fixture exhausted") == "failed", "native 429 turn did not fail")
                require(client.turn(thread, "fixture healthy") == "completed", "native healthy turn did not finish")
                read = idle.request("account/rateLimits/read")
                require(read.get("result") == initial, "native account refresh changed the spend-only result")
            updates = quota_updates(client)
            windows = [event["primary"] for event in updates]
            require([event["limitId"] for event in updates] == ["codex", "codex"]
                    and windows == [{"usedPercent": used, "windowDurationMins": 300, "resetsAt": reset}
                                    for used in (100, 20)],
                    f"thread listener received unexpected native quota windows: {updates}")
            require(not quota_updates(idle), "native quota frame was unexpectedly broadcast to idle client")
            require(watcher.poll() is None, "watcher stopped before observing both turns")
            require(traffic == ["usage", "usage", "fixture exhausted", "fixture healthy", "usage"],
                    f"unexpected provider requests: {traffic}")
            require(quota()["status"] == "unknown" and not supervisor("signals"),
                    "watcher recorded quota evidence from another thread or from provider spend")
            print(json.dumps({"codex": version, "no_account_error": unauthenticated["code"],
                              "no_account_diagnostic": "app-server request failed",
                              "scoped_no_account_diagnostic": "account_unavailable",
                              "provider_account": {"limit_id": snapshot["limitId"],
                                                   "ordinary_usage_allowed": initial["ordinaryUsageAllowed"],
                                                   "primary": snapshot["primary"], "secondary": snapshot["secondary"]},
                              "usage_reads": traffic.count("usage"),
                              "turn_statuses": ["failed", "completed"],
                              "thread_primary_percent": [window["usedPercent"] for window in windows],
                              "idle_notifications": len(quota_updates(idle)), "watcher_status": "unknown",
                              "watcher_signals": 0, "network": "private-loopback"}, indent=2))


def quota_updates(client):
    return [event["params"]["rateLimits"] for event in client.events
            if event["method"] == "account/rateLimits/updated"]


def main():
    if len(sys.argv) > 1:
        replay()
        return
    repo = Path(__file__).resolve().parents[2]
    codex = Path(shutil.which("codex")).resolve()
    with tempfile.TemporaryDirectory(prefix="hos-codex-quota-") as scratch:
        subprocess.run(["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net",
                        "--unshare-ipc", "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                        "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                        "--symlink", "usr/lib64", "/lib64", "--ro-bind", codex, "/runtime/codex",
                        "--ro-bind", Path(__file__).resolve(), "/fixture.py",
                        "--ro-bind", repo / "scripts", "/hos", "--bind", scratch, "/scratch",
                        "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/runtime:/usr/bin:/bin",
                        "--setenv", "LANG", "C.UTF-8", "--chdir", "/scratch", "--",
                        "/usr/bin/python3", "-B", "/fixture.py", os.readlink("/proc/self/ns/net")],
                       check=True, timeout=75)


if __name__ == "__main__":
    main()
