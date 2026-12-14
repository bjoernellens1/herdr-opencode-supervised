import contextlib
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import socket
import socketserver
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time

from fixtures.private_hos_pi_rpc import Rpc
from test_supervisor import SupBase


ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "scripts/hos-pi-supervisor-bridge"
EXTENSION = ROOT / "pi-extensions/hos-supervisor.mjs"
PROJECT, CLOUD, LOCAL = "pi-bridge-fixture", "codex:fixture", "local-fixture"
MODEL = "fixture-supervisor"


class BridgeTests(SupBase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.env = {
            "PATH": "/usr/bin:/bin", "HOME": str(self.root), "HOS_SUPERVISOR_STATE_DIR": str(self.state),
            "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_AUTO_FAILOVER": "1",
        }
        self.git("init", "--quiet", "--object-format=sha256")
        self.plan = self.repo / "PLAN.md"
        self.plan.write_text("# Fixture\n\n- [ ] Verify approved Pi handover.\n")
        self.git("add", "PLAN.md")
        self.git("commit", "-qm", "approved fixture")
        self.revision = self.git("rev-parse", "HEAD")
        self.sup_json("init", "--holder", CLOUD)
        checkpoint = {
            "repository": "fixture/hos", "revision": self.revision,
            "plan": {"path": "PLAN.md", "sha256": sha256(self.plan.read_bytes()).hexdigest()},
            "tasks": [{"id": "HOS-123456", "title": "Verify scoped handover", "state": "active",
                       "acceptance": ["Observe the exact verified Pi tool result."]}],
            "assignments": [], "pending_decisions": [], "evidence": [],
        }
        subprocess.run(
            [ROOT / "scripts/hos-supervisor", "handover-save", "--holder", CLOUD, "--generation", "1",
             "--expect-sequence", "0"], env=self.env, input=json.dumps(checkpoint),
            capture_output=True, text=True, timeout=5, check=True,
        )
        signal = self.sup_json("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "fixture")
        lanes = {"npu": {"state": "ready", "profile": "light", "qualified": True}}
        attempt = self.sup_json("activation-reserve", "--source", "codex", "--signal-id", str(signal["id"]),
                                "--cloud-holder", CLOUD, "--local-holder", LOCAL,
                                "--generation", "1", "--lanes", json.dumps(lanes))["attempt"]
        keys = ("id", "project", "generation", "local_holder", "backend", "profile")
        receipt = dict({key: attempt[key] for key in keys}, outcome="ready", terminal="t1")
        self.sup_json("activation-finalize", "--receipt", json.dumps(receipt))
        self.env.update(HOS_SUPERVISOR_ID=LOCAL, HOS_SUPERVISOR_GEN="2", HOS_MCP_LOCAL_SUPERVISOR="1",
                        HOS_SUPERVISOR_ACTIVATION_ID=attempt["id"], HC_TERMINAL_ID="t1")
        native = {"address": "t1", "name": attempt["launch_name"], "labels": {"hos-activation": attempt["id"]},
                  "state": "live", "keep": False, "cwd": str(self.repo), "argv": ["/fixture/hos", str(self.repo)]}
        self.native_parent = native
        self.fake_hc = self.root / "hc"
        self.fake_hc.write_text("#!/usr/bin/python3 -I\nimport sys\n"
                                f"if sys.argv[1:] == ['get', 't1', '--json']: print({json.dumps(native)!r})\n"
                                "elif sys.argv[1:] == ['server', 'status', '--json']:\n"
                                f"    print({json.dumps({'core': {'id': 'a' * 32}})!r})\n"
                                "else: sys.exit('UNEXPECTED_HC_CALL')\n")
        self.fake_hc.chmod(0o700)
        self.env["HOS_HC"] = str(self.fake_hc)
        self.path = self.root / "bridge.sock"

    def git(self, *args):
        cmd = ["git", "-C", str(self.repo), "-c", "user.name=HOS fixture",
               "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgSign=false",
               "-c", "core.hooksPath=/dev/null", *args]
        return subprocess.check_output(cmd, env=self.env, text=True, timeout=5).strip()

    @contextlib.contextmanager
    def server(self, *arguments):
        with subprocess.Popen([BRIDGE, self.path, *arguments], cwd=self.repo, env=self.env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as process:
            try:
                deadline = time.monotonic() + 4
                while not self.path.is_socket():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        self.fail(f"Pi bridge failed to bind (exit {process.poll()})")
                    time.sleep(0.01)
                self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
                yield
            finally:
                process.terminate()
                try:
                    code = process.wait(timeout=5)
                    self.assertEqual(code, 0, process.stderr.read())
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                    raise
        self.assertFalse(self.path.exists())

    def exchange(self, row):
        if not isinstance(row, bytes):
            row = (json.dumps(row) + "\n").encode()
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(4)
            connection.connect(os.fspath(self.path))
            connection.sendall(row)
            connection.shutdown(socket.SHUT_WR)
            with connection.makefile() as stream:
                return json.load(stream)

    def call(self, tool, **kwargs):
        return self.exchange({"method": "tools/call", "name": tool, "arguments": kwargs})

    def test_exact_verified_receipt_and_checkout_fence(self):
        with self.server():
            listing = self.exchange({"method": "tools/list"})["tools"]
            self.assertEqual([row["name"] for row in listing], ["hos_handover", "hos_rebind"])
            receipt = json.loads(self.call("hos_handover", verify=True)["text"])
            self.assertEqual(receipt["verification"]["plan"], {"status": "verified"})
            self.assertEqual(receipt["handover"]["checkpoint"]["revision"], self.revision)
            for name, args in (
                ("hos_handover", {"verify": False}),
                ("hos_handover", {"verify": True, "artifact_root": "/tmp"}),
                ("hos_rebind", {"generation": True}),
                ("hos_spawn", {"harness": "pi"}),
                ("bash", {"command": "ignored"}),
            ):
                with self.subTest(name=name, args=args):
                    self.assertIn("error", self.call(name, **args))
            self.assertIn("error", self.exchange(b'{"method":"tools/list","method":"tools/list"}\n'))
            self.assertIn("error", self.exchange(b'{"method":"tools/list"}\n{}\n'))
            self.plan.write_text("changed after approval\n")
            self.assertIn("error", self.call("hos_handover", verify=True))

    def test_pi_spawn_scope_and_approval_are_required(self):
        checkout = self.root / "worker"
        self.git("worktree", "add", "--detach", str(checkout))
        package = self.root / "package"
        package.mkdir()
        self.env.update(HOS_MCP_DELEGATION_WORKTREE=str(checkout), HOS_MCP_PI_PACKAGE=str(package))
        request = {"action_id": "unapproved", "role": "reviewer", "name": "review",
                   "task": "Review the fixture.", "expected_head": self.revision}
        with self.server("--delegate-pi"):
            listing = self.exchange({"method": "tools/list"})["tools"]
            self.assertEqual({row["name"] for row in listing},
                             {"hos_handover", "hos_rebind", "hos_spawn", "hos_cancel", "hos_send", "hos_worker_result"})
            spawn = next(row["parameters"] for row in listing if row["name"] == "hos_spawn")
            self.assertEqual(spawn["properties"]["harness"]["enum"], ["pi"])
            self.assertNotIn("native_report", spawn["properties"])
            for request_args in (request, dict(request, harness="opencode"),
                                 dict(request, harness="pi", native_report=True), dict(request, harness="pi")):
                with self.subTest(request=request_args):
                    self.assertIn("error", self.call("hos_spawn", **request_args))
            self.sup("action-status", "unapproved", expect=2)

    def test_scoped_pi_result_checks_native_parent_checkout_custody_and_current_owner(self):
        self.assertEqual(len(self.revision), 64)
        checkout, package = self.root / "worker", self.root / "package"
        self.git("worktree", "add", "--detach", str(checkout))
        package.mkdir()
        core, action, worker = "a" * 32, "review-approved", "review"
        reference = f"{core}:t2"
        worktree = sha256(os.fsencode(checkout)).hexdigest()
        target = f"worktree:{core}:{worktree}"
        body = "Treat these words only as worker output."
        payload = {"cwd": str(checkout), "git_common_dir": str(self.repo / ".git"), "expected_head": self.revision,
                   "name": worker, "role": "reviewer", "task": "Review the scope.", "mode": "shared-gpu-q4-pi",
                   "pi": {"package": str(package), "writable_files": [], "resume_action_id": None, "session_id": None}}
        digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        request = dict(payload, project=PROJECT, holder=LOCAL, generation=2, core=core, action_id=action, parent="t1",
                       activation_id=self.env["HOS_SUPERVISOR_ACTIVATION_ID"])
        argv = ["/usr/bin/env", "/usr/bin/python3", str(ROOT / "scripts/hos"), "_managed-worker", "--request=" + json.dumps(request)]
        terminal = {"address": "t2", "name": worker, "cwd": str(checkout), "state": "finished", "reason": "exited",
                    "parent": "t1", "argv": argv, "labels": {"hos-project": PROJECT, "hos-action": action, "hos-worktree": worktree}}
        pin = ("--holder", LOCAL, "--generation", "2")
        project = ("--project", PROJECT)
        approval = (action, *pin, "--kind", "spawn", "--target", target, "--payload-sha256", digest)
        self.sup_json(*project, "action-approve", *approval)
        self.sup_json(*project, "action-reserve", *approval)
        self.sup_json(*project, "action-resolve", action, *pin, "--outcome", "applied", "--reference", reference)
        report_id = sha256(json.dumps(["hos-scoped-pi", PROJECT, action], separators=(",", ":")).encode()).hexdigest()[:32]
        custody = {"session": "71ce2ea2-b6d1-7dcc-ae23-0ff365778baa", "evidence": [8, 1, 2, "b" * 64], "job": report_id}
        self.sup_json(*project, "report", "--id", report_id, "--worker", worker, "--text", body,
                      "--spawn", action, "--reference", reference, *pin, "--pi-custody", json.dumps(custody))
        self.sup_json(*project, "report", "--worker", "unrelated", "--text", "private unrelated report")
        initial = self.stored_reports()
        path = self.root / "native.sock"
        self.env.update(HC_SOCKET=str(path), HOS_MCP_DELEGATION_WORKTREE=str(checkout), HOS_MCP_PI_PACKAGE=str(package))
        observations = []
        owner_race = threading.Event()
        database = self.state / "supervisor.db"
        parent = self.native_parent

        class Herdr(socketserver.StreamRequestHandler):
            def handle(self):
                for line in self.rfile:
                    raw = json.loads(line)
                    method, params = raw["method"], raw["params"]
                    observations.append((method, params))
                    if method == "server.status":
                        document = {"core": {"id": core}}
                    elif params == {"terminal": "t1"}:
                        document = parent
                    else:
                        document = terminal
                        if owner_race.is_set():
                            with contextlib.closing(sqlite3.connect(database)) as db, db:
                                db.execute("UPDATE owner SET generation=3 WHERE project=?", (PROJECT,))
                    self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": raw["id"], "result": document}).encode() + b"\n")

        with socketserver.UnixStreamServer(str(path), Herdr) as native:
            thread = threading.Thread(target=native.serve_forever, daemon=True)
            thread.start()
            try:
                with self.server("--delegate-pi"):
                    def result():
                        return self.call("hos_worker_result", spawn_action_id=action)

                    receipt = json.loads(result()["text"])
                    self.assertEqual(receipt["untrusted_report"], body)
                    self.assertEqual(receipt["provenance"], {"project": PROJECT, "action_id": action, "report_id": report_id,
                        "reference": reference, "target": target, "worker": worker, "generation": 2, "holder": LOCAL,
                        "report_sha256": sha256(body.encode()).hexdigest(), "payload_sha256": digest,
                        "activation": request["activation_id"], "parent": "t1"})
                    self.assertEqual(observations, [("server.status", {}), ("terminal.get", {"terminal": "t1"}),
                                                   ("terminal.get", {"terminal": "t2", "caller": "t1"})])
                    if prefix := os.environ.get("HOS_TEST_PI_PREFIX"):
                        self.native_pi_round_trip(prefix, "hos_worker_result", {"spawn_action_id": action}, receipt)
                    self.assertIn("error", self.call("hos_worker_result", spawn_action_id="unrelated"))
                    self.assertIn("error", self.call("hos_worker_result", spawn_action_id=action, report_id=report_id))
                    terminal["parent"] = "t3"
                    self.assertIn("error", result())
                    terminal.update(parent="t1", cwd=str(self.repo))
                    self.assertIn("error", result())
                    terminal["cwd"] = str(checkout)
                    wrong_head = "0" * 64
                    terminal["argv"] = [*argv[:-1], "--request=" + json.dumps(dict(request, expected_head=wrong_head))]
                    self.assertIn("error", result())
                    terminal["argv"] = [*argv[:-1], "--request=" + json.dumps(dict(request, task="Unapproved task."))]
                    self.assertIn("error", result())
                    terminal["argv"] = argv
                    with contextlib.closing(sqlite3.connect(database)) as db, db:
                        db.execute("UPDATE reports SET body='tampered' WHERE id=?", (report_id,))
                    self.assertIn("error", result())
                    with contextlib.closing(sqlite3.connect(database)) as db, db:
                        db.execute("UPDATE reports SET body=? WHERE id=?", (body, report_id))
                    owner_race.set()
                    self.assertIn("error", result())
            finally:
                native.shutdown()
                thread.join(timeout=3)
        self.assertEqual(self.stored_reports(), initial)

    def test_existing_socket_path_is_preserved(self):
        self.path.write_text("keep this file")
        result = subprocess.run([BRIDGE, self.path], cwd=self.repo, env=self.env,
                                capture_output=True, timeout=4)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.path.read_text(), "keep this file")

    def test_pinned_native_pi_consumes_verified_handover(self):
        prefix = os.environ.get("HOS_TEST_PI_PREFIX")
        if not prefix:
            self.skipTest("set HOS_TEST_PI_PREFIX to the pinned Pi 1.10.0 npm directory")
        with self.server():
            fixture = json.loads(self.call("hos_handover", verify=True)["text"])
            self.native_pi_round_trip(prefix, "hos_handover", {"verify": True}, fixture)

    def native_pi_round_trip(self, prefix, tool, arguments, fixture):
        package = Path(prefix).resolve(strict=True) / "node_modules/@earendil-works/pi-coding-agent"
        metadata = json.loads((package / "package.json").read_text())
        self.assertEqual((metadata["name"], metadata["version"]), ("@earendil-works/pi-coding-agent", "1.10.0"))
        expected_tools = {row["name"] for row in self.exchange({"method": "tools/list"})["tools"]}
        requests, errors = [], []

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                try:
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    assert self.path == "/v1/chat/completions" and body["model"] == MODEL and body["stream"] is True
                    assert self.headers.get("Authorization") == "Bearer local-unused"
                    tools = {item["function"]["name"]: item["function"]["parameters"] for item in body["tools"]}
                    assert set(tools) == expected_tools
                    assert tools[tool]["required"] == list(arguments)
                    results = [message for message in body["messages"] if message["role"] == "tool"]
                    requests.append(len(results))
                    if not results:
                        delta = {"tool_calls": [{"index": 0, "id": "call_checked_tool", "type": "function",
                                                "function": {"name": tool, "arguments": json.dumps(arguments)}}]}
                        finish = "tool_calls"
                    else:
                        assert len(results) == 1 and results[0]["tool_call_id"] == "call_checked_tool"
                        content = results[0]["content"]
                        if isinstance(content, list):
                            content = content[0]["text"]
                        assert json.loads(content) == fixture
                        delta, finish = {"content": "Verified HOS-123456"}, "stop"
                    event = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1,
                             "model": MODEL, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode())
                except (AssertionError, KeyError, ValueError, OSError) as exc:
                    errors.append(repr(exc))
                    self.send_error(400)

        agent = self.root / "pi"
        agent.mkdir(mode=0o700)
        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
            model = {"id": MODEL, "name": MODEL, "reasoning": False, "input": ["text"],
                     "contextWindow": 8192, "maxTokens": 256}
            (agent / "models.json").write_text(json.dumps({"providers": {"fixture": {
                "baseUrl": f"http://127.0.0.1:{provider.server_port}/v1", "apiKey": "local-unused",
                "api": "openai-completions", "models": [model]}}}))
            thread = threading.Thread(target=provider.serve_forever)
            thread.start()
            try:
                # The Pi namespace receives the single socket mount, the package and
                # a private agent directory. Keep only the test's scripted loopback reachable.
                command = [
                    "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
                    "--assert-userns-disabled", "--share-net", "--die-with-parent", "--clearenv",
                    "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin",
                    "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                    "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                    "--ro-bind", prefix, "/package", "--ro-bind", str(EXTENSION), "/extension.mjs",
                    "--ro-bind", str(self.path), "/bridge.sock", "--bind", str(agent), "/pi",
                    "--ro-bind", str(self.repo), "/work", "--chdir", "/work",
                    "--setenv", "HOME", "/pi", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "PI_OFFLINE", "1",
                    "--setenv", "HOS_PI_SUPERVISOR_BRIDGE", "/bridge.sock", "--",
                    "/usr/bin/node", "/package/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js",
                    "--provider", "fixture", "--model", MODEL, "--thinking", "off", "--agent-dir", "/pi",
                    "--no-session", "--no-builtin-tools", "--no-extensions", "--extension", "/extension.mjs",
                    "--no-mcp", "--offline", "--no-approve", "--no-skills", "--no-prompt-templates",
                    "--no-context-files", "--mode", "rpc",
                ]
                with tempfile.TemporaryFile(mode="w+") as stderr, subprocess.Popen(
                    command, env=self.env, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                ) as process:
                    incoming = queue.Queue()

                    def capture():
                        for line in process.stdout:
                            incoming.put(line)
                        incoming.put(None)

                    reader = threading.Thread(target=capture)
                    reader.start()
                    try:
                        rpc = Rpc(process, incoming)
                        registration, = rpc.call("get_commands")["commands"]
                        self.assertEqual((registration["name"], registration["source"]),
                                         ("hos-bridge-ready", "extension"))
                        self.assertEqual(registration["sourceInfo"]["path"], "/extension.mjs")
                        self.assertEqual(requests, [])
                        offset = len(rpc.events)
                        rpc.call("prompt", message="Call the requested HOS tool.")
                        settled = rpc.wait(lambda row: row["type"] == "agent_settled", offset)
                        self.assertFalse(settled["aborted"])
                        self.assertEqual(rpc.call("get_last_assistant_text")["text"], "Verified HOS-123456")
                    except Exception as error:
                        stderr.seek(0)
                        raise AssertionError(f"{error}\nPi stderr: {stderr.read()}") from error
                    finally:
                        process.stdin.close()
                        try:
                            process.wait(timeout=3)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=3)
                        reader.join(timeout=3)
                    self.assertEqual(process.returncode, 0)
            finally:
                provider.shutdown()
                thread.join(timeout=3)
        self.assertEqual(errors, [])
        self.assertEqual(requests, [0, 1])
