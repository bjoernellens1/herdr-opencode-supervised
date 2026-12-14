"""CPU-only checks of project-scoped Herdr cancellation and send."""
import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import socketserver
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_supervisor import SCRIPTS, SupBase


class WorkerActionPeer(socketserver.StreamRequestHandler):
    def handle(self):
        root = self.server.root
        terminal = root / "terminal.json"
        checked = False
        while raw := self.rfile.readline():
            request = json.loads(raw)
            method, params = request["method"], request["params"]
            with (root / "calls").open("a") as log:
                print(json.dumps([method, params]), file=log)
            if method == "server.status":
                result = {"core": {"id": (root / "core").read_text()}}
                checked = True
            elif checked and params.get("terminal") == "t42":
                if method in {"terminal.get", "terminal.kill"}:
                    result = json.loads(terminal.read_text())
                    if method == "terminal.kill":
                        result.update(state="finished", reason="killed")
                        terminal.write_text(json.dumps(result))
                elif method == "terminal.send":
                    result = {"started": True}
                    if not (root / "malformed-receipt").exists():
                        result.update(turn=17, status="working")
                else:
                    raise AssertionError(f"unexpected Herdr method {method}")
                if method in {"terminal.kill", "terminal.send"} and (root / "lost-reply").exists():
                    return
            else:
                raise AssertionError("worker operation did not use the checked local connection")
            self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode() + b"\n")


class ScopedCancel(SupBase):
    project = "hos-cancel-test"
    holder = "codex:main"
    spawn = "spawn-42"
    cancellation = "cancel-42"
    core = "a" * 32
    reference = core + ":t42"

    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "recorded-worktree"
        self.hash = hashlib.sha256(str(self.cwd).encode()).hexdigest()
        self.terminal = {"address": "t42", "state": "live", "name": "review", "cwd": str(self.cwd), "keep": False,
                         "template": "reviewer",
                         "labels": {"hos-project": self.project, "hos-action": self.spawn, "hos-worktree": self.hash}}
        self.save_terminal()
        (self.root / "core").write_text(self.core)
        endpoint = self.root / "core.sock"
        peer = socketserver.ThreadingUnixStreamServer(str(endpoint), WorkerActionPeer)
        peer.root = self.root
        self.addCleanup(peer.server_close)
        self.addCleanup(peer.shutdown)
        threading.Thread(target=peer.serve_forever, kwargs={"poll_interval": .02}, daemon=True).start()
        self.env.update(HC_SOCKET=str(endpoint), HOS_SUPERVISOR_PROJECT=self.project,
                        HOS_SUPERVISOR_ID=self.holder, HOS_SUPERVISOR_GEN="1", HC_TERMINAL_ID="t1")
        self.env.pop("HOS_MCP_LOCAL_SUPERVISOR", None)
        self.sup("init", "--holder", self.holder)
        args = (self.spawn, *self.pin(), "--kind", "spawn", "--target", f"worktree:{self.core}:{self.hash}",
                "--payload-sha256", "b" * 64)
        self.sup("action-approve", *args)
        self.sup("action-reserve", *args)
        self.sup("action-resolve", self.spawn, *self.pin(), "--outcome", "applied", "--reference", self.reference)

    def pin(self):
        return "--holder", self.env["HOS_SUPERVISOR_ID"], "--generation", self.env["HOS_SUPERVISOR_GEN"]

    def save_terminal(self, **fields):
        self.terminal.update(fields)
        (self.root / "terminal.json").write_text(json.dumps(self.terminal))

    def approve(self):
        payload = {"spawn_action_id": self.spawn, "reference": self.reference}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.sup("action-approve", self.cancellation, *self.pin(), "--kind", "cancel", "--target",
                 "terminal:" + self.reference, "--payload-sha256", digest)

    def command(self, args=None, env=None, tool="hos_cancel"):
        params = {"action_id": self.cancellation, "spawn_action_id": self.spawn} if args is None else args
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": tool, "arguments": params}}
        result = subprocess.run([sys.executable, str(SCRIPTS / "hos-mcp")], input=json.dumps(msg) + "\n",
                                env=env or self.env, capture_output=True, text=True, timeout=15, check=True)
        return json.loads(result.stdout)["result"]

    def action_state(self, action_id=None):
        return self.sup_json("action-status", action_id or self.cancellation)["state"]

    def calls(self):
        log = self.root / "calls"
        return [json.loads(row) for row in log.read_text().splitlines()] if log.exists() else []

    def kills(self):
        return [params for method, params in self.calls() if method == "terminal.kill"]

    def prepare_send(self, text, action_id="send-42"):
        payload = {"spawn_action_id": self.spawn, "reference": self.reference,
                   "message_sha256": hashlib.sha256(text.encode()).hexdigest()}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.sup("action-approve", action_id, *self.pin(), "--kind", "send", "--target",
                 "terminal:" + self.reference, "--payload-sha256", digest)
        return {"action_id": action_id, "spawn_action_id": self.spawn, "text": text}

    def sends(self):
        return [params for method, params in self.calls() if method == "terminal.send"]

    def test_requires_matching_approval_and_rejects_names(self):
        self.assertTrue(self.command()["isError"])
        self.assertTrue(self.command({"name": "review"})["isError"])
        self.assertTrue(self.command({"action_id": self.cancellation, "spawn_action_id": "another-project"})["isError"])
        self.assertEqual(self.calls(), [])

    def test_one_native_kill_under_parallel_retries(self):
        self.approve()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.command(), range(2)))
        self.assertTrue(all(not result["isError"] for result in results))
        self.assertEqual(self.action_state(), "applied")
        self.assertEqual(self.kills(), [{"terminal": "t42", "caller": "t1"}])

    def test_matching_finished_worker_needs_no_kill_and_retry_survives_pruning(self):
        self.approve()
        self.save_terminal(state="finished", reason="exited")
        self.assertFalse(self.command()["isError"])
        (self.root / "terminal.json").unlink()
        self.assertFalse(self.command()["isError"])
        self.assertEqual(self.action_state(), "applied")
        self.assertEqual(self.kills(), [])

    def test_native_scope_mismatch_prevents_delivery(self):
        cases = ({"cwd": str(self.root)}, {"address": "t12"}, {"labels": {"hos-project": "other"}},
                 {"state": "finished", "reason": "spawn_pending"})
        for index, wrong in enumerate(cases):
            with self.subTest(wrong=wrong):
                old = dict(self.terminal)
                self.cancellation = f"scope-mismatch-{index}"
                self.save_terminal(**wrong)
                self.approve()
                self.assertTrue(self.command()["isError"])
                self.assertEqual(self.action_state(), "absent")
                self.terminal = old
                self.save_terminal()
        self.cancellation = "core-mismatch"
        (self.root / "core").write_text("b" * 32)
        self.approve()
        self.assertTrue(self.command()["isError"])
        self.assertEqual(self.action_state(), "absent")
        self.assertEqual(self.kills(), [])

    def test_lost_native_reply_is_uncertain_and_never_redispatched(self):
        self.approve()
        (self.root / "lost-reply").touch()
        result = self.command()
        self.assertTrue(result["isError"])
        self.assertIn("uncertain", result["content"][0]["text"])
        self.assertEqual(self.action_state(), "uncertain")
        self.assertFalse(self.command()["isError"])
        self.assertEqual(self.kills(), [{"terminal": "t42", "caller": "t1"}])

    def test_wrong_connected_core_refuses_stop_before_any_mutation(self):
        self.approve()
        (self.root / "core").write_text("b" * 32)
        result = self.command()
        self.assertIn("connected Herdr core differs", result["content"][0]["text"])
        self.assertEqual(self.action_state(), "absent")
        self.assertEqual(self.calls(), [["server.status", {}]])
        self.assertEqual(json.loads((self.root / "terminal.json").read_text())["state"], "live")

    def test_wrong_connected_core_refuses_send_before_any_mutation(self):
        request = self.prepare_send("original core only")
        (self.root / "core").write_text("b" * 32)
        result = self.command(request, tool="hos_send")
        self.assertIn("connected Herdr core differs", result["content"][0]["text"])
        self.assertEqual(self.action_state(request["action_id"]), "absent")
        self.assertEqual(self.calls(), [["server.status", {}]])

    def test_timed_out_native_delivery_is_uncertain(self):
        self.approve()
        loader = importlib.machinery.SourceFileLoader("cancel_mcp", str(SCRIPTS / "hos-mcp"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mcp = importlib.util.module_from_spec(spec)
        loader.exec_module(mcp)
        transport = mcp.native_herdr_transport()
        connect_call = transport["herdr_status_call"]

        def timed_out(connection, method, *args, **kwargs):
            if method == "terminal.kill":
                raise TimeoutError("private timeout")
            return connect_call(connection, method, *args, **kwargs)

        transport["herdr_status_call"] = timed_out
        with patch.dict("os.environ", self.env, clear=True), patch.object(mcp, "native_herdr_transport", return_value=transport):
            mcp.adopt_generation()
            with self.assertRaisesRegex(RuntimeError, "outcome is uncertain"):
                mcp.t_scoped_cancel({"action_id": self.cancellation, "spawn_action_id": self.spawn})
        self.assertEqual(self.action_state(), "uncertain")

    def test_new_holder_can_cancel_previous_generations_worker_with_its_own_approval(self):
        self.sup("transfer", "--to", "claude:new")
        self.assertTrue(self.command()["isError"])
        self.env.update(HOS_SUPERVISOR_ID="claude:new", HOS_SUPERVISOR_GEN="2")
        self.approve()
        self.assertFalse(self.command()["isError"])
        self.assertEqual(self.kills(), [{"terminal": "t42", "caller": "t1"}])

    def test_send_binds_exact_text_and_records_submission_once_without_claiming_activity(self):
        text = "--force is part of the message.\nPrüfe den Befund."
        request = self.prepare_send(text)
        changed = dict(request, text=text + " ")
        self.assertTrue(self.command(changed, tool="hos_send")["isError"])
        self.assertEqual(self.action_state("send-42"), "approved")
        self.assertEqual(self.sends(), [])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.command(request, tool="hos_send"), range(2)))
        self.assertTrue(all(not result["isError"] for result in results))
        observed = self.command(request, tool="hos_send")["content"][0]["text"]
        row = json.loads(observed)
        self.assertEqual(row["delivery"], {"submitted": True, "turn": 17})
        self.assertEqual(row["reference"], self.reference + ":turn:17")
        self.assertNotIn("started", row)
        durable = self.sup_json("action-status", "send-42")
        self.assertEqual((durable["state"], durable["reference"]), ("applied", row["reference"]))
        self.assertNotIn("Prüfe den Befund.", json.dumps(durable, ensure_ascii=False))
        self.assertEqual(self.sends(), [{"terminal": "t42", "caller": "t1", "text": text}])

    def test_send_refuses_finished_headless_and_wrong_project_before_delivery(self):
        cases = ({"template": None}, {"state": "finished", "reason": "exited"},
                 {"labels": dict(self.terminal["labels"], **{"hos-project": "different"})})
        for i, change in enumerate(cases):
            with self.subTest(change=change):
                old = dict(self.terminal)
                self.save_terminal(**change)
                action = f"send-refused-{i}"
                self.assertTrue(self.command(self.prepare_send("review", action), tool="hos_send")["isError"])
                self.assertEqual(self.action_state(action), "absent")
                self.terminal = old
                self.save_terminal()
        self.assertEqual(self.sends(), [])

    def test_send_with_unverifiable_ack_stays_uncertain_and_never_resubmits(self):
        request = self.prepare_send("Only once.")
        (self.root / "malformed-receipt").touch()
        result = self.command(request, tool="hos_send")
        self.assertTrue(result["isError"])
        self.assertIn("outcome is uncertain", result["content"][0]["text"])
        self.assertEqual(self.action_state("send-42"), "uncertain")
        result = self.command(request, tool="hos_send")
        self.assertFalse(result["isError"])
        self.assertNotIn("delivery", json.loads(result["content"][0]["text"]))
        self.sup("action-resolve", "send-42", *self.pin(), "--outcome", "applied",
                 "--reference", "native-transcript-evidence")
        observed = json.loads(self.command(request, tool="hos_send")["content"][0]["text"])
        self.assertEqual(observed["state"], "applied")
        self.assertNotIn("delivery", observed)
        self.assertEqual(len(self.sends()), 1)

    def test_timed_out_send_stays_uncertain(self):
        request = self.prepare_send("Only once.")
        loader = importlib.machinery.SourceFileLoader("send_mcp", str(SCRIPTS / "hos-mcp"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mcp = importlib.util.module_from_spec(spec)
        loader.exec_module(mcp)
        transport = mcp.native_herdr_transport()
        connect_call = transport["herdr_status_call"]

        def timed_out(connection, method, *args, **kwargs):
            if method == "terminal.send":
                raise TimeoutError("private timeout")
            return connect_call(connection, method, *args, **kwargs)

        transport["herdr_status_call"] = timed_out
        with patch.dict("os.environ", self.env, clear=True), patch.object(mcp, "native_herdr_transport", return_value=transport):
            mcp.adopt_generation()
            with self.assertRaisesRegex(RuntimeError, "send outcome is uncertain"):
                mcp.t_scoped_send(request)
        self.assertEqual(self.action_state("send-42"), "uncertain")
