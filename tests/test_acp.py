from contextlib import contextmanager
import hashlib
import json, os, stat, subprocess, sys, tempfile, time, unittest
from pathlib import Path
import runpy
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import patch
import uuid

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

FAKE_HC = """#!/bin/sh
d="$FAKE_DIR"
echo "$@" >> "$d/calls.log"
case "$1" in
  run) shift; while [ "$1" != "" ]; do case "$1" in --bg) shift;; --name|--cwd) shift 2;; *) break;; esac; done
       role="$1"; shift; echo "[$role] started: $*" >> "$d/screen";;
  send) echo "[worker] got: $3" >> "$d/screen";;
  read) cat "$d/screen" 2>/dev/null;;
  get) [ -e "$d/gone" ] && exit 1
       if [ -s "$d/seq" ]; then s=$(head -1 "$d/seq"); sed -i 1d "$d/seq"; echo '{"state":"live","status":{"app":"hos","state":"'$s'"}}'; else echo '{"state":"live","status":{"app":"hos","state":"idle"}}'; fi;;
  interrupt) echo interrupted >> "$d/screen";;
  wait) :;;
esac
"""

class Acp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        fake = Path(self.tmp.name) / "hc"; fake.write_text(FAKE_HC); fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.host_env = Path(self.tmp.name) / "host.env"
        self.host_env.write_text("HOS_WORKER_HARNESS_POLICY=mixed\n")
        self.env = dict(os.environ, HOS_HC=str(fake), FAKE_DIR=self.tmp.name, HOS_ACP_POLL="0.05",
                        HOS_ACP_START_GRACE="0.2", HOS_HOST_ENV=str(self.host_env))
        self.log = Path(self.tmp.name) / "calls.log"

    def session(self, *msgs, wait=1.0):
        """Feed requests, collect every JSON line the agent writes."""
        proc = subprocess.Popen([sys.executable, str(SCRIPTS / "hos-acp")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, env=self.env)
        for m in msgs:
            proc.stdin.write(json.dumps(m) + "\n"); proc.stdin.flush(); time.sleep(0.05)
        proc.stdin.close()
        out = proc.stdout.read(); proc.wait(timeout=20)
        return [json.loads(l) for l in out.splitlines()]

    @staticmethod
    def rq(i, method, **params):
        return {"jsonrpc": "2.0", "id": i, "method": method, "params": params}

    def test_initialize_and_new_session(self):
        res = self.session(self.rq(1, "initialize", protocolVersion=1, clientCapabilities={}),
                           self.rq(2, "session/new", cwd="/wt", mcpServers=[]))
        self.assertEqual(res[0]["result"]["protocolVersion"], 1)
        self.assertTrue(res[0]["result"]["agentCapabilities"]["loadSession"])
        self.assertRegex(res[1]["result"]["sessionId"], r"^acp-[0-9a-f]{8}$")
        self.assertFalse(self.log.exists())  # nothing spawned until the first prompt

    def test_pi_only_advertises_read_only_pi_and_refuses_legacy_spawn_paths(self):
        self.host_env.write_text("HOS_WORKER_HARNESS_POLICY=pi-only\n")
        replies = self.session(self.rq(1, "initialize", protocolVersion=1),
                               self.rq(2, "session/new", cwd="/wt", _meta={"role": "implementer"}),
                               self.rq(3, "session/load", sessionId="acp-0123abcd"),
                               self.rq(4, "session/prompt", sessionId="acp-0123abcd",
                                       prompt=[{"type": "text", "text": "run"}]))
        by_id = {reply["id"]: reply for reply in replies}
        self.assertFalse(by_id[1]["result"]["agentCapabilities"]["loadSession"])
        self.assertEqual(by_id[1]["result"]["agentInfo"]["name"], "hos-acp-pi")
        self.assertIn("requires an explorer", by_id[2]["error"]["message"])
        self.assertIn("pi-only", by_id[3]["error"]["message"])
        self.assertIn("unknown session", by_id[4]["error"]["message"])
        self.assertFalse(self.log.exists())

    def test_existing_acp_connection_cannot_send_after_switching_to_pi_only(self):
        sid = "acp-0123abcd"
        with subprocess.Popen([sys.executable, str(SCRIPTS / "hos-acp")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, env=self.env) as proc:
            proc.stdin.write(json.dumps(self.rq(1, "session/load", sessionId=sid, cwd="/wt")) + "\n")
            proc.stdin.flush()
            self.assertIsNone(json.loads(proc.stdout.readline())["result"])
            self.host_env.write_text("HOS_WORKER_HARNESS_POLICY=pi-only\n")
            proc.stdin.write(json.dumps(self.rq(2, "session/prompt", sessionId=sid,
                                                prompt=[{"type": "text", "text": "run"}])) + "\n")
            proc.stdin.flush()
            self.assertIn("pi-only", json.loads(proc.stdout.readline())["error"]["message"])
            proc.stdin.close()
            proc.wait(timeout=20)
        self.assertEqual(self.log.read_text().splitlines(), [f"get {sid}"])

    def prompt_flow(self, role=None):
        extra = {"_meta": {"role": role}} if role else {}
        first = self.session(self.rq(1, "session/new", cwd="/wt", mcpServers=[], **extra))
        return first[0]["result"]["sessionId"]

    def test_prompt_spawns_template_then_sends_and_streams_update(self):
        # one process so the in-memory session survives
        proc = subprocess.Popen([sys.executable, str(SCRIPTS / "hos-acp")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, env=self.env)
        def call(msg):
            proc.stdin.write(json.dumps(msg) + "\n"); proc.stdin.flush()
        call(self.rq(1, "session/new", cwd="/wt", mcpServers=[], _meta={"role": "tester"}))
        sid = json.loads(proc.stdout.readline())["result"]["sessionId"]
        call(self.rq(2, "session/prompt", sessionId=sid, prompt=[{"type": "text", "text": "write tests"}]))
        update = json.loads(proc.stdout.readline())
        self.assertEqual(update["method"], "session/update")
        self.assertEqual(update["params"]["update"]["sessionUpdate"], "agent_message_chunk")
        self.assertIn("[tester] started: write tests", update["params"]["update"]["content"]["text"])
        self.assertEqual(json.loads(proc.stdout.readline())["result"], {"stopReason": "end_turn"})
        call(self.rq(3, "session/prompt", sessionId=sid, prompt=[{"type": "text", "text": "and one more"}]))
        update = json.loads(proc.stdout.readline())
        self.assertEqual(update["params"]["update"]["content"]["text"], "[worker] got: and one more")  # only the new output
        self.assertEqual(json.loads(proc.stdout.readline())["result"]["stopReason"], "end_turn")
        proc.stdin.close(); proc.wait(timeout=20)
        calls = self.log.read_text()
        self.assertIn(f"run --bg --name {sid} --cwd /wt tester write tests", calls)
        self.assertIn(f"send {sid} and one more", calls)

    def test_turn_waits_for_worker_to_start_and_finish(self):
        (Path(self.tmp.name) / "seq").write_text("idle\nidle\nworking\nworking\nidle\n")
        self.env["HOS_ACP_START_GRACE"] = "30"  # idle at the start must not end the turn
        proc = subprocess.Popen([sys.executable, str(SCRIPTS / "hos-acp")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, env=self.env)
        def call(msg):
            proc.stdin.write(json.dumps(msg) + "\n"); proc.stdin.flush()
        call(self.rq(1, "session/new", cwd="/wt"))
        sid = json.loads(proc.stdout.readline())["result"]["sessionId"]
        call(self.rq(2, "session/prompt", sessionId=sid, prompt=[{"type": "text", "text": "go"}]))
        json.loads(proc.stdout.readline())  # update
        self.assertEqual(json.loads(proc.stdout.readline())["result"]["stopReason"], "end_turn")
        proc.stdin.close(); proc.wait(timeout=20)
        gets = [l for l in self.log.read_text().splitlines() if l.startswith("get ")]
        self.assertGreaterEqual(len(gets), 5)
        self.assertEqual((Path(self.tmp.name) / "seq").read_text(), "")

    def test_cancel_interrupts(self):
        proc = subprocess.Popen([sys.executable, str(SCRIPTS / "hos-acp")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                text=True, env=self.env)
        proc.stdin.write(json.dumps(self.rq(1, "session/new", cwd="/wt")) + "\n"); proc.stdin.flush()
        sid = json.loads(proc.stdout.readline())["result"]["sessionId"]
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}}) + "\n")
        proc.stdin.close(); proc.stdout.read(); proc.wait(timeout=20)
        self.assertIn(f"interrupt {sid}", self.log.read_text())

    def test_clean_screen_drops_tui_chrome(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("hos_acp", str(SCRIPTS / "hos-acp"))
        spec = importlib.util.spec_from_loader("hos_acp", loader); mod = importlib.util.module_from_spec(spec); loader.exec_module(mod)
        screen = "  \u2503  Reply PONG\n\n     PONG\n     Hos-Explorer \u00b7 Qwen4 \u00b7 5.2s\n  \u2503\n  \u2579\u2580\u2580\u2580\u2580\u2580\u2580\n  /tmp/x   ctrl+p commands\n"
        self.assertEqual(mod.clean_screen(screen), "Reply PONG\n\n     PONG\n     Hos-Explorer \u00b7 Qwen4 \u00b7 5.2s")

    def test_errors(self):
        res = self.session(self.rq(1, "session/prompt", sessionId="nope", prompt=[{"type": "text", "text": "x"}]),
                           self.rq(2, "nope"), self.rq(3, "session/new", _meta={"role": "root"}),
                           self.rq(4, "session/load", sessionId="../etc"))
        by_id = {r["id"]: r for r in res}
        self.assertEqual(by_id[1]["error"]["code"], -32602)
        self.assertEqual(by_id[2]["error"]["code"], -32601)
        self.assertEqual(by_id[3]["error"]["code"], -32602)
        self.assertEqual(by_id[4]["error"]["code"], -32602)

    def test_load_existing_and_missing_terminal(self):
        res = self.session(self.rq(1, "session/load", sessionId="acp-0123abcd", cwd="/wt"))
        self.assertIsNone(res[0]["result"])
        (Path(self.tmp.name) / "gone").touch()
        res = self.session(self.rq(1, "session/load", sessionId="acp-0123abcd", cwd="/wt"))
        self.assertEqual(res[0]["error"]["code"], -32603)


class PiAcp(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.transcript = self.root / "transcript.jsonl"
        self.transcript.touch(mode=0o600)
        self.native = "019b0000-0000-7000-8000-000000000001"
        self.acp = runpy.run_path(str(SCRIPTS / "hos-acp"))
        self.agent = self.acp["Agent"]()
        self.record = None
        self.actions = []
        self.launch_marker = Event()
        self.locked = None
        self.agent.hos.update(check_worktree=self.check_checkout, record_path=lambda name: self.root / (name + ".json"),
                              assignment_operator=self.operator, select_new_worker_harness=self.select_harness,
                              pi_worker_options=lambda *_: {"writable_files": []}, prepare_pi_job=lambda *_: None,
                              assign_launch=self.launch, steer_assignment=self.steer, cancel_assignment=self.cancel,
                              load_record=lambda _: self.record.copy(), effective_state=lambda rec: rec["state"],
                              pi_driver=lambda: SimpleNamespace(MODEL="hos-qwen4", native_session=lambda *_: self.transcript),
                              pi_job_spec=lambda *_: SimpleNamespace(state_dir=self.root),
                              assignment_session=lambda rec: rec["session"], git=lambda *_, **__: "a" * 40)
        self.agent.worker_harness_policy = lambda: "pi-only"

    def check_checkout(self, cwd):
        self.assertEqual(Path(cwd), self.root)
        return self.root

    @contextmanager
    def operator(self, name):
        self.assertIsNone(self.locked)
        self.locked = name
        try:
            yield
        finally:
            self.locked = None

    def select_harness(self, args):
        self.assertEqual((args.harness, args.backend, args.share), ("pi", "gpu", False))

    def launch(self, args, checkout, text, harness, name, job, options):
        self.assertEqual((self.locked, checkout, harness, options["writable_files"]), (name, self.root, "pi", []))
        self.record = {"name": name, "harness": "pi", "pi_job_id": job, "worktree": str(checkout), "role": args.role,
                       "pi_options": options, "session": self.native}
        (self.root / (name + ".json")).touch()
        self.finish("assign", text)

    def steer(self, rec, text):
        self.assertEqual((self.locked, rec["session"]), (rec["name"], self.native))
        self.finish("steer", text)

    def finish(self, operation, text):
        self.actions.append((operation, text))
        self.record.update(pi_turn=uuid.uuid4().hex, state="running" if text == "wait" else "done")
        if text != "wait":
            message = dict(role="assistant", provider="hos", model="hos-qwen4", stopReason="stop",
                           content=[{"type": "text", "text": "reply to " + text}])
            with self.transcript.open("a") as stream:
                stream.write(json.dumps({"type": "message", "message": message}) + "\n")
            raw, info, root = self.transcript.read_bytes(), self.transcript.stat(), self.root.stat()
            self.record["pi_transcript"] = dict(session=self.native, revision="a" * 40, checkout=[root.st_dev, root.st_ino],
                                                evidence=[len(raw), info.st_dev, info.st_ino, hashlib.sha256(raw).hexdigest()])
        self.launch_marker.set()

    def cancel(self, rec):
        self.assertEqual(self.locked, rec["name"])
        self.actions.append(("cancel", rec["pi_job_id"]))
        self.record["state"] = "cancelled"

    def session(self):
        return self.agent.session_new({"cwd": str(self.root), "mcpServers": [], "_meta": {"role": "explorer"}})["sessionId"]

    def prompt(self, sid, text):
        params = {"sessionId": sid, "prompt": [{"type": "text", "text": text}]}
        pi = self.agent.reserve_prompt(params)
        try:
            return self.agent.prompt(params)
        finally:
            pi.running.release()

    def test_pi_returns_only_new_attested_text_and_continues_exact_session(self):
        sid = self.session()
        updates = []
        with patch.dict(self.agent.prompt.__globals__, send=updates.append):
            self.assertEqual(self.prompt(sid, "one"), {"stopReason": "end_turn"})
            self.assertEqual(self.prompt(sid, "two"), {"stopReason": "end_turn"})
        self.assertEqual(self.actions, [("assign", "one"), ("steer", "two")])
        self.assertEqual([msg["params"]["update"]["content"]["text"] for msg in updates], ["reply to one", "reply to two"])
        self.transcript.write_bytes(self.transcript.read_bytes().replace(b"reply to one", b"extra prefix"))
        with self.assertRaisesRegex(RuntimeError, "preceding transcript"):
            self.prompt(sid, "three")

    def test_pi_cancel_targets_the_owned_job_and_refuses_replaced_record(self):
        sid = self.session()
        results, errors = [], []

        def wait_prompt():
            try:
                results.append(self.prompt(sid, "wait"))
            except RuntimeError as error:
                errors.append(str(error))

        pi = self.agent.reserve_prompt({"sessionId": sid})
        try:
            pi.launch("wait")
            self.record["pi_job_id"] = uuid.uuid4().hex
            with self.assertRaisesRegex(RuntimeError, "assignment was replaced"):
                self.agent.cancel({"sessionId": sid})
        finally:
            pi.running.release()
        self.assertEqual(self.actions, [("assign", "wait")])
        # A fresh session exercises exact cancellation independently.
        sid = self.session()
        self.launch_marker.clear()
        thread = Thread(target=wait_prompt)
        thread.start()
        self.assertTrue(self.launch_marker.wait(3))
        owned_job = self.record["pi_job_id"]
        self.agent.cancel({"sessionId": sid})
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results, [{"stopReason": "cancelled"}])
        self.assertEqual(errors, [])
        self.assertEqual(self.actions[-1], ("cancel", owned_job))

if __name__ == "__main__":
    unittest.main()
