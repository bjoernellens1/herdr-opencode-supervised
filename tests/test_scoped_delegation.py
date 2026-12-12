import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_agent import hos
from test_supervisor import SupBase, SCRIPTS


NATIVE = '''
import json
import sys
from pathlib import Path

root = Path(__file__).parent
args = sys.argv[1:]
if args[:2] == ['server', 'status']:
    print(json.dumps({'core': {'id': '0' * 32}}))
elif args[0] == 'run':
    row = {'address': 't42', 'name': args[args.index('--name') + 1], 'cwd': args[args.index('--cwd') + 1],
           'argv': args[args.index('--') + 1:],
           'parent': args[args.index('--parent') + 1] if '--parent' in args else None,
           'labels': dict(args[i + 1].split('=', 1) for i in range(len(args)) if args[i] == '--label')}
    with (root / 'runs').open('a') as log:
        log.write(json.dumps(args) + '\\n')
    (root / 't42.json').write_text(json.dumps(row))
    if (root / 'lost-reply').exists():
        sys.exit(1)
    print(json.dumps({'address': 't42'}))
elif args[0] == 'get':
    print((root / (args[1] + '.json')).read_text())
else:
    sys.exit(2)
'''


class ScopedDelegation(SupBase):
    project = "hos-scoped"
    holder = "codex:default"

    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name)
        self.checkout = self.root / "main"
        self.worktree = self.root / "approved-worktree"
        self.other_worktree = self.root / "unapproved-worktree"
        self.checkout.mkdir()
        self.git(self.checkout, "init", "-q")
        self.git(self.checkout, "commit", "--allow-empty", "-m", "fixture")
        self.git(self.checkout, "worktree", "add", "--detach", str(self.worktree))
        self.git(self.checkout, "worktree", "add", "--detach", str(self.other_worktree))
        self.head = self.git(self.worktree, "rev-parse", "HEAD")
        native = self.root / "hc"
        native.write_text("#!" + sys.executable + "\n" + NATIVE)
        native.chmod(0o700)
        self.env.update(HOS_HC=str(native), HOS_SUPERVISOR_PROJECT=self.project,
                        HOS_SUPERVISOR_ID=self.holder, HOS_SUPERVISOR_GEN="1",
                        HOS_MCP_PROJECT_ROOT=str(self.checkout), HOS_MCP_DELEGATION_WORKTREE=str(self.worktree))
        self.env.pop("HOS_MCP_LOCAL_SUPERVISOR", None)
        self.arguments = {"action_id": "spawn-0001", "role": "reviewer", "name": "review",
                          "task": "Review the checkout.", "expected_head": self.head}
        self.sup("init", "--holder", self.holder)

    def git(self, root, *args):
        command = ["git", "-C", str(root), "-c", "user.name=HOS test", "-c", "user.email=test@example.invalid",
                   "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args]
        return subprocess.check_output(command, stderr=subprocess.DEVNULL, text=True, timeout=5).strip()

    def tools(self, method, params, env=None):
        req = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        result = subprocess.run([sys.executable, str(SCRIPTS / "hos-mcp")], input=json.dumps(req) + "\n",
                                env=env or self.env, capture_output=True, text=True, timeout=15, check=True)
        return json.loads(result.stdout)

    def call(self, tool="hos_spawn", args=None, env=None):
        return self.tools("tools/call", {"name": tool, "arguments": self.arguments if args is None else args}, env)

    def approve(self, holder=None, generation=1, mode=None, **fields):
        args = dict(self.arguments)
        command_id = args.pop("action_id")
        args.update(cwd=str(self.worktree), git_common_dir=str(self.checkout / ".git"))
        if mode:
            args["mode"] = mode
        args.update(fields)
        digest = hashlib.sha256(json.dumps(args, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        target = "worktree:" + "0" * 32 + ":" + hashlib.sha256(str(self.worktree).encode()).hexdigest()
        self.sup("action-approve", command_id, "--holder", holder or self.holder, "--generation", str(generation),
                 "--kind", "spawn", "--target", target, "--payload-sha256", digest)

    def runs(self):
        log = self.root / "runs"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_scoped_tool_registry_excludes_global_name_operations(self):
        tools = self.tools("tools/list", {})["result"]["tools"]
        self.assertEqual({tool["name"] for tool in tools},
                         {"hos_spawn", "hos_cancel", "hos_send", "hos_claim", "hos_inbox", "hos_handover", "hos_ack"})
        spawn = next(tool for tool in tools if tool["name"] == "hos_spawn")
        self.assertNotIn("cwd", spawn["inputSchema"]["properties"])
        for tool in ("hos_read", "hos_wait", "hos_agents", "hos_result"):
            self.assertEqual(self.call(tool, {"name": "another-project"})["error"]["code"], -32601)
        self.assertTrue(self.call("hos_cancel", {"name": "another-project"})["result"]["isError"])
        self.assertTrue(self.call("hos_send", {"name": "another-project", "text": "unsafe scope"})["result"]["isError"])
        self.assertEqual(self.runs(), [])

    def test_approval_scope_and_exact_request_precede_any_native_dispatch(self):
        result = self.call()["result"]
        self.assertTrue(result["isError"])
        self.assertIn("requires a matching approval", result["content"][0]["text"])
        self.approve()
        for change in ({"cwd": str(self.other_worktree)}, {"task": "Review a different assignment."},
                       {"expected_head": "a" * 40}, {"role": "local-chat"}):
            with self.subTest(change=change):
                self.assertTrue(self.call(args=dict(self.arguments, **change))["result"]["isError"])
        bad_env = dict(self.env, HOS_MCP_DELEGATION_WORKTREE=str(self.other_worktree))
        self.assertTrue(self.call(env=bad_env)["result"]["isError"])
        outside = self.root / "another-project"
        outside.mkdir()
        self.git(outside, "init", "-q")
        changed_project = dict(self.env, HOS_MCP_PROJECT_ROOT=str(outside))
        error = self.call(env=changed_project)["result"]
        self.assertTrue(error["isError"])
        self.assertIn("outside the configured project", error["content"][0]["text"])
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.sup_json("action-status", self.arguments["action_id"])["state"], "approved")

    def test_parallel_retries_dispatch_one_native_terminal_and_store_identity(self):
        self.approve()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.call()["result"], range(2)))
        self.assertTrue(all(not result["isError"] for result in results))
        self.assertEqual(len(self.runs()), 1)
        argv = self.runs()[0]
        self.assertEqual(argv[argv.index("--cwd") + 1], str(self.worktree))
        self.assertIn("hos-project=" + self.project, argv)
        self.assertIn("hos-action=" + self.arguments["action_id"], argv)
        self.assertIn("Required checkout HEAD: " + self.head, argv[-1])
        self.assertEqual(self.sup_json("action-status", self.arguments["action_id"])["reference"], "0" * 32 + ":t42")
        self.assertFalse(self.call()["result"]["isError"])
        self.assertEqual(len(self.runs()), 1)

    def test_lost_native_response_is_uncertain_and_never_redispatched(self):
        self.approve()
        (self.root / "lost-reply").touch()
        result = self.call()["result"]
        self.assertTrue(result["isError"])
        self.assertIn("outcome is uncertain", result["content"][0]["text"])
        self.assertEqual(self.sup_json("action-status")["state"], "uncertain")
        self.sup("transfer", "--to", "claude", expect=4)
        replay = self.call()["result"]
        self.assertEqual(json.loads(replay["content"][0]["text"])["state"], "uncertain")
        self.assertEqual(len(self.runs()), 1)

    def test_local_scope_requires_finalized_activation_and_exact_native_parent(self):
        self.env["HOS_SUPERVISOR_AUTO_FAILOVER"] = "1"
        signal = self.sup_json("signal", "--source", "codex", "--kind", "quota_exhausted")
        local = "local-supervisor"
        attempt = self.sup_json("activation-reserve", "--source", "codex", "--cloud-holder", self.holder,
                                "--generation", "1", "--local-holder", local, "--signal-id", str(signal["id"]),
                                "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')["attempt"]
        native_id = "t7"
        local_env = dict(self.env, HOS_MCP_LOCAL_SUPERVISOR="1", HOS_SUPERVISOR_ID=local, HOS_SUPERVISOR_GEN="2",
                         HOS_SUPERVISOR_ACTIVATION_ID=attempt["id"], HC_TERMINAL_ID=native_id)
        self.assertTrue(self.call(env=local_env)["result"]["isError"])
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.sup("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal=native_id)))
        self.approve(holder=local, generation=2, mode="shared-gpu-q8")
        self.assertTrue(self.call(env=dict(local_env, HC_TERMINAL_ID="t8"))["result"]["isError"])
        parent = {"address": native_id, "state": "live", "cwd": str(self.checkout), "labels": {"hos-activation": "other"}}
        (self.root / (native_id + ".json")).write_text(json.dumps(parent))
        self.assertTrue(self.call(env=local_env)["result"]["isError"])
        self.assertEqual(self.runs(), [])
        parent["labels"]["hos-activation"] = attempt["id"]
        (self.root / (native_id + ".json")).write_text(json.dumps(parent))
        launch = self.call(env=local_env)["result"]
        self.assertFalse(launch["isError"], launch)
        argv = self.runs()[0]
        self.assertEqual(argv[argv.index("--parent") + 1], native_id)
        self.assertIn("_managed-worker", argv)
        request = json.loads(argv[-1].removeprefix("--request="))
        self.assertEqual((request["mode"], request["expected_head"], request["activation_id"]),
                         ("shared-gpu-q8", self.head, attempt["id"]))

    def native_npu_parent(self, lane):
        self.env["HOS_SUPERVISOR_AUTO_FAILOVER"] = "1"
        signal = self.sup_json("signal", "--source", "codex", "--kind", "quota_exhausted")
        local = "local-supervisor"
        profile = "q8" if lane == "gpu" else "light"
        lanes = {lane: {"state": "ready", "profile": profile, "qualified": True}}
        attempt = self.sup_json("activation-reserve", "--source", "codex", "--cloud-holder", self.holder,
                                "--generation", "1", "--local-holder", local, "--signal-id", str(signal["id"]),
                                "--lanes", json.dumps(lanes))["attempt"]
        terminal = "t7"
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.sup("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal=terminal)))
        parent = {"address": terminal, "state": "live", "cwd": str(self.checkout), "name": attempt["launch_name"],
                  "keep": False, "pid": os.getpid(), "labels": {"hos-activation": attempt["id"]},
                  "argv": ["/usr/bin/fixture-supervisor"]}
        parent_path = self.root / (terminal + ".json")
        parent_path.write_text(json.dumps(parent))
        candidate = self.root / "native-opencode"
        candidate.write_text("fixture, never executed")
        candidate.chmod(0o700)
        env = dict(self.env, HOS_MCP_LOCAL_SUPERVISOR="1", HOS_SUPERVISOR_ID=local, HOS_SUPERVISOR_GEN="2",
                   HOS_SUPERVISOR_ACTIVATION_ID=attempt["id"], HC_TERMINAL_ID=terminal,
                   HOS_MCP_LOCAL_GPU_NATIVE_NPU_OPENCODE=str(candidate))
        pin = {"activation_id": attempt["id"], "terminal": terminal,
               "pid": parent["pid"], "start": hos.proc_start(parent["pid"], live=True)}
        return env, parent_path, parent, pin, candidate

    def test_native_npu_report_approval_binds_exact_local_q8_parent(self):
        env, parent_path, parent, pin, candidate = self.native_npu_parent("gpu")
        self.arguments.update(action_id="unbound-spawn", role="explorer")
        args = dict(self.arguments, native_report=True)
        off = dict(env)
        off.pop("HOS_MCP_LOCAL_GPU_NATIVE_NPU_OPENCODE")
        self.assertTrue(self.call(args=args, env=off)["result"]["isError"])
        fields = {"mode": "native-npu-report", "opencode": str(candidate), "profile": "light"}
        self.approve(holder=env["HOS_SUPERVISOR_ID"], generation=2, **fields)
        unbound = self.call(args=args, env=env)["result"]
        self.assertTrue(unbound["isError"])
        self.assertIn("bound to another owner generation, target or payload", unbound["content"][0]["text"])
        self.assertEqual(self.runs(), [])

        self.arguments["action_id"] = "bound-spawn"
        args["action_id"] = self.arguments["action_id"]
        self.approve(holder=env["HOS_SUPERVISOR_ID"], generation=2, local_parent=pin, **fields)
        received = self.call(args=args, env=env)["result"]
        self.assertFalse(received["isError"], received)
        argv, = self.runs()
        request = json.loads(argv[-1].removeprefix("--request="))
        self.assertEqual(request["local_parent"], pin)
        self.assertEqual(argv[argv.index("--parent") + 1], pin["terminal"])
        action = self.sup_json("action-status", args["action_id"])
        self.assertEqual(action["reference"], "0" * 32 + ":t42")
        self.assertEqual(hos.managed_worker_payload_digest(request), action["payload_sha256"])
        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(hos, "managed_native_npu_worker", return_value=0) as worker,
        ):
            self.assertEqual(hos.managed_worker(json.dumps(request)), 0)
            for drift in (dict(request, local_parent={**pin, "terminal": "t8"}),
                          {key: value for key, value in request.items() if key != "local_parent"}):
                with self.assertRaisesRegex(ValueError, "local native NPU supervisor pin"):
                    hos.managed_worker(json.dumps(drift))
            worker.assert_called_once_with(request)
        activation = {"launch_name": parent["name"]}
        with patch.object(hos, "hc", return_value=SimpleNamespace(stdout=json.dumps(parent))):
            hos.verify_managed_parent(request, activation, 2)
            with patch.object(hos, "proc_start", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "pinned local supervisor process changed"):
                    hos.verify_managed_parent(request, activation, 2)
        parent_path.write_text(json.dumps({**parent, "pid": os.getppid()}))
        self.assertTrue(self.call(args=args, env=env)["result"]["isError"])
        self.assertEqual(self.runs(), [argv])

    def test_native_npu_report_refuses_an_active_npu_parent(self):
        env, _, _, _, _ = self.native_npu_parent("npu")
        result = self.call(args=dict(self.arguments, role="explorer", native_report=True), env=env)["result"]
        self.assertTrue(result["isError"])
        self.assertIn("active qualified Q8 GPU supervisor", result["content"][0]["text"])
        self.assertEqual(self.runs(), [])
