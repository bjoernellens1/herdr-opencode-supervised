"""CPU-only checks of the project-scoped Herdr cancellation action."""
import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from test_supervisor import SCRIPTS, SupBase


NATIVE = '''
import json
import sys
from pathlib import Path

root = Path(__file__).parent
args = sys.argv[1:]
with (root / 'calls').open('a') as log:
    log.write(json.dumps(args) + '\\n')
terminal = root / 'terminal.json'
if args[:2] == ['server', 'status']:
    print(json.dumps({'core': {'id': (root / 'core').read_text()}}))
elif args[:2] == ['get', 't42']:
    print(terminal.read_text())
elif args == ['kill', 't42', '--json']:
    row = json.loads(terminal.read_text())
    row.update(state='finished', reason='killed')
    terminal.write_text(json.dumps(row))
    if (root / 'lost-reply').exists():
        sys.exit(1)
    print(json.dumps(row))
else:
    sys.exit(2)
'''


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
                         "labels": {"hos-project": self.project, "hos-action": self.spawn, "hos-worktree": self.hash}}
        self.save_terminal()
        (self.root / "core").write_text(self.core)
        fake = self.root / "hc"
        fake.write_text("#!" + sys.executable + "\n" + NATIVE)
        fake.chmod(0o700)
        self.env.update(HOS_HC=str(fake), HOS_SUPERVISOR_PROJECT=self.project,
                        HOS_SUPERVISOR_ID=self.holder, HOS_SUPERVISOR_GEN="1")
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

    def command(self, args=None, env=None):
        params = {"action_id": self.cancellation, "spawn_action_id": self.spawn} if args is None else args
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "hos_cancel", "arguments": params}}
        result = subprocess.run([sys.executable, str(SCRIPTS / "hos-mcp")], input=json.dumps(msg) + "\n",
                                env=env or self.env, capture_output=True, text=True, timeout=15, check=True)
        return json.loads(result.stdout)["result"]

    def action_state(self):
        return self.sup_json("action-status", self.cancellation)["state"]

    def calls(self):
        log = self.root / "calls"
        return [json.loads(row) for row in log.read_text().splitlines()] if log.exists() else []

    def kills(self):
        return [args for args in self.calls() if args[0] == "kill"]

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
        self.assertEqual(self.kills(), [["kill", "t42", "--json"]])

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
        self.assertEqual(self.kills(), [["kill", "t42", "--json"]])

    def test_timed_out_native_delivery_is_uncertain(self):
        self.approve()
        loader = importlib.machinery.SourceFileLoader("cancel_mcp", str(SCRIPTS / "hos-mcp"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mcp = importlib.util.module_from_spec(spec)
        loader.exec_module(mcp)
        hc = mcp.hc

        def timed_out(*args, **kwargs):
            if args[0] == "kill":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return hc(*args, **kwargs)

        with patch.dict("os.environ", self.env, clear=True), patch.object(mcp, "hc", side_effect=timed_out):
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
        self.assertEqual(self.kills(), [["kill", "t42", "--json"]])
