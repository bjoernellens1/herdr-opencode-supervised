#!/usr/bin/env python3
"""Exercise the worker sandbox against a synthetic gateway on private loopback."""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


ROOT = Path(__file__).resolve().parents[2]
HELPER = ROOT / "scripts/hos-managed-chat-sandbox"
PORT = 18090


class Gateway(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.requests.append(("GET", self.path, None))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"data":[{"id":"test-local"}]}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(("POST", self.path, body["model"]))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b'data: {"fixture":true}\n\ndata: [DONE]\n\n')


def probe(outside_namespace):
    if (outside_namespace == os.readlink("/proc/self/ns/net")
            or {name for _, name in socket.if_nameindex()} != {"lo"}):
        raise RuntimeError("fixture must start in a private loopback namespace")
    with tempfile.TemporaryDirectory(prefix="hos-chat-sandbox-fixture-") as temporary:
        root = Path(temporary)
        checkout = root / "checkout"
        checkout.mkdir()
        metadata = checkout / ".git"
        metadata.mkdir()
        (metadata / "config").write_text("mock git credential URL")
        (root / "operator-ledger").write_text("synthetic approval records")
        state = root / "worker-data"
        state.mkdir(mode=0o700)
        worker = root / "mock-opencode"
        with (socket.socket() as sentinel, socket.socket(socket.AF_UNIX) as control,
              ThreadingHTTPServer(("127.0.0.1", PORT), Gateway) as gateway):
            sentinel.bind(("127.0.0.1", 0))
            sentinel.listen()
            control.bind(str(root / "operator.sock"))
            control.listen()
            worker.write_text(f'''#!/usr/bin/python3 -I
import json, os, socket, sys, urllib.error, urllib.request
from pathlib import Path
assert sys.argv[1:] == ['acp']
assert os.readlink('/proc/self/ns/net') != {os.readlink('/proc/self/ns/net')!r}
assert 'HOS_PRIVATE_TOKEN' not in os.environ and 'HC_SOCKET' not in os.environ
assert 'HOS_MANAGED_CHAT_STATE' not in os.environ
assert not Path({str(root / 'operator-ledger')!r}).exists()
assert not Path({str(root / 'operator.sock')!r}).exists()
assert not Path('.git/config').exists()
assert not Path('/dev/kfd').exists() and not Path('/dev/dri').exists()
for path in ('/hos/status', '/observer/v1/models', '/slots'):
    try:
        urllib.request.urlopen('http://127.0.0.1:{PORT}' + path, timeout=1)
    except urllib.error.HTTPError as error:
        assert error.code == 404
    else:
        raise AssertionError('non-inference route escaped')
for model in ('wrong-model', 'test-local'):
    request = urllib.request.Request('http://127.0.0.1:{PORT}/v1/chat/completions',
                                     data=json.dumps({{'model': model}}).encode())
    if model == 'wrong-model':
        try:
            urllib.request.urlopen(request, timeout=1)
        except urllib.error.HTTPError as error:
            assert error.code == 400
        else:
            raise AssertionError('wrong model escaped')
    else:
        with urllib.request.urlopen(request, timeout=1) as stream:
            assert stream.headers['Content-Type'] == 'text/event-stream'
            assert stream.read() == b'data: {{"fixture":true}}\\n\\ndata: [DONE]\\n\\n'
with urllib.request.urlopen('http://127.0.0.1:{PORT}/v1/models', timeout=1) as models:
    assert json.load(models)['data'][0]['id'] == 'test-local'
try:
    socket.create_connection(('127.0.0.1', {sentinel.getsockname()[1]}), timeout=1)
except OSError:
    pass
else:
    raise AssertionError('other host loopback listener was reachable')
Path('edited').write_text('workspace write succeeded')
data = Path(os.environ['XDG_DATA_HOME']) / 'saved'
stash = Path(os.environ['XDG_CONFIG_HOME'])
stash.mkdir(exist_ok=True)
assert not (stash / 'touched').exists()
(stash / 'touched').touch()
data.write_text((data.read_text() if data.exists() else '') + 'turn\\n')
print('verified')
''')
            worker.chmod(0o700)
            gateway.requests = []
            thread = threading.Thread(target=gateway.serve_forever, daemon=True)
            thread.start()
            config = {
                "providers": {"hos-gpu": {"package": "@opencode/ai/providers/openai-compatible",
                                          "settings": {"baseURL": f"http://127.0.0.1:{PORT}/v1"},
                                          "models": {"worker": {"modelID": "test-local"}}}},
                "model": "hos-gpu/worker", "default_agent": "hos-explorer", "agents": {"hos-explorer": {}},
            }
            env = dict(os.environ, HOS_MANAGED_CHAT_OPENCODE=str(worker), HOS_MANAGED_CHAT_WORKTREE=str(checkout),
                       HOS_MANAGED_CHAT_BACKEND="gpu", HOS_MANAGED_CHAT_STATE=str(state),
                       OPENCODE_CONFIG_CONTENT=json.dumps(config), HOS_PRIVATE_TOKEN="synthetic", HC_SOCKET=str(root / "operator.sock"))
            try:
                for _ in range(2):
                    result = subprocess.run([HELPER, "acp"], cwd=checkout, env=env, text=True, capture_output=True, timeout=12)
                    if result.returncode or result.stdout != "verified\n":
                        raise RuntimeError(f"sandbox worker fixture failed: {result.stderr}")
                socket_path = checkout / "host-socket"
                with socket.socket(socket.AF_UNIX) as unexpected:
                    unexpected.bind(str(socket_path))
                    rejected = subprocess.run([HELPER, "acp"], cwd=checkout, env=env, text=True, capture_output=True, timeout=12)
                    if rejected.returncode != 1 or "host Unix socket" not in rejected.stderr:
                        raise RuntimeError("sandbox accepted an existing socket in a writable mount")
                socket_path.unlink()
                sentinel_file = root / "unmounted-sentinel"
                sentinel_file.write_text("harmless fixture contents")
                for writable_root in (checkout, state):
                    alias = writable_root / "linked-sentinel"
                    os.link(sentinel_file, alias)
                    rejected = subprocess.run([HELPER, "acp"], cwd=checkout, env=env, text=True, capture_output=True, timeout=12)
                    if rejected.returncode != 1 or "multiply linked regular file" not in rejected.stderr:
                        raise RuntimeError("sandbox accepted a hard-link alias in a writable mount")
                    alias.unlink()
                assert gateway.requests == [("POST", "/v1/chat/completions", "test-local"), ("GET", "/v1/models", None)] * 2
                assert (state / "saved").read_text() == "turn\nturn\n" and (checkout / "edited").is_file()
                verify_broker_death(checkout, env, worker)
            finally:
                gateway.shutdown()
                thread.join()
    print(json.dumps({"gateway_requests": 4, "worker_edit_persisted": True, "private_worker_data_persisted": True,
                      "controller_path_and_socket_hidden": True, "non_model_gateway_routes_refused": True,
                      "other_loopback_listener_unreachable": True, "sandbox_restarts_verified": 2,
                      "broker_death_stopped_worker": True, "hard_link_alias_refused_in_both_mounts": True}))


def verify_broker_death(checkout, env, worker):
    worker.write_text('''#!/usr/bin/python3 -I
import time
from pathlib import Path
while True:
    Path('heartbeat').touch()
    time.sleep(.025)
''')
    heartbeat = checkout / "heartbeat"
    command = """import subprocess, sys
helper = subprocess.Popen([sys.argv[1], 'acp'], start_new_session=True)
print(helper.pid, flush=True)
helper.wait()
"""
    with subprocess.Popen([sys.executable, "-I", "-c", command, str(HELPER)], cwd=checkout, env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as broker:
        try:
            helper = Path(f"/proc/{int(broker.stdout.readline())}/stat")
            deadline = time.monotonic() + 5
            while not heartbeat.exists() and time.monotonic() < deadline:
                time.sleep(.025)
            assert heartbeat.is_file(), "sandbox worker never began its heartbeat"
        finally:
            broker.kill()
            broker.wait(timeout=3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                status = helper.read_text()
            except (FileNotFoundError, ProcessLookupError):
                break
            if status.rsplit(") ", 1)[1][0] == "Z":
                break
            time.sleep(.025)
        else:
            raise RuntimeError("sandbox helper survived the ACP broker")
        time.sleep(.15)
        last_touch = heartbeat.stat().st_mtime_ns
        time.sleep(.2)
        assert heartbeat.stat().st_mtime_ns == last_touch, "OpenCode descendant survived the ACP broker"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        probe(args.outside_netns)
        return 0
    command = ["/usr/bin/bwrap", "--unshare-user", "--unshare-net", "--unshare-pid", "--die-with-parent",
               "--ro-bind", "/", "/", "--tmpfs", "/tmp", "--proc", "/proc", "--dev", "/dev",
               "/usr/bin/python3", "-B", str(Path(__file__).resolve()), "--outside-netns", os.readlink("/proc/self/ns/net")]
    return subprocess.run(command, timeout=60, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
