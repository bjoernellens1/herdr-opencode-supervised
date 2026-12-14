import json, os, runpy, stat, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"

class Mcp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        log = Path(self.tmp.name) / "calls.log"
        fake = Path(self.tmp.name) / "hc"
        fake.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\necho ok-$1\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.log = log
        self.slots = Path(self.tmp.name) / "slots.json"
        self.slots.write_text(json.dumps({"gpu": "free", "npu": "free"}))
        fake_hos = Path(self.tmp.name) / "hos"
        fake_hos.write_text("import json, sys, os\nargs = sys.argv[1:]\n"
                            "if args[:2] == ['agents', '--json']:\n"
                            f"    print(json.dumps({{'agent_slots': json.load(open({str(self.slots)!r}))}}))\n"
                            "elif args[:1] == ['result']:\n    print('saved answer for ' + args[1])\n")
        self.env = dict(os.environ, HOS_HC=str(fake), HC_TERMINAL_ID="t3", HOS_BIN=str(fake_hos))
        self.env.pop("HOS_MCP_LOCAL_SUPERVISOR", None)

    def rpc(self, *msgs):
        data = "".join(json.dumps(m) + "\n" for m in msgs)
        out = subprocess.run([sys.executable, str(SCRIPTS / "hos-mcp")], input=data, capture_output=True, text=True,
                             env=self.env, timeout=30).stdout
        return [json.loads(line) for line in out.splitlines()]

    def call(self, tool, **args):
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        res = self.rpc(init, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                       {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": args}})
        self.assertEqual(len(res), 2)  # the notification gets no reply
        return res[1]["result"]

    def listed_tools(self):
        reply, = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        return {tool["name"]: tool for tool in reply["result"]["tools"]}

    def test_lists_tools(self):
        res = self.rpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})[0]["result"]["tools"]
        names = {t["name"] for t in res}
        self.assertEqual(names, {"hos_agents", "hos_spawn", "hos_send", "hos_wait", "hos_read", "hos_cancel", "hos_resources",
                                 "hos_result", "hos_inbox", "hos_handover", "hos_ack", "hos_claim"})
        spawn = next(t for t in res if t["name"] == "hos_spawn")
        self.assertEqual(spawn["inputSchema"]["required"], ["role", "name", "task"])

    def test_strict_discovery_omits_default_spawn_and_keeps_other_tools(self):
        mixed = self.listed_tools()
        profile = Path(self.tmp.name) / "host.env"
        profile.write_text("HOS_WORKER_HARNESS_POLICY=pi-only\n")
        self.env.update(HOS_HOST_ENV=str(profile), HOS_SUPERVISOR_PROJECT="default")
        self.assertEqual(self.listed_tools(), {name: tool for name, tool in mixed.items() if name != "hos_spawn"})
        self.assertFalse(self.log.exists())

    def test_strict_named_discovery_matches_scoped_pi_package_and_requires_harness(self):
        package = Path(self.tmp.name) / "pi"
        package.mkdir()
        profile = Path(self.tmp.name) / "host.env"
        profile.write_text("HOS_WORKER_HARNESS_POLICY=pi-only\n")
        self.env.update(HOS_HOST_ENV=str(profile), HOS_SUPERVISOR_PROJECT="named", HOS_SUPERVISOR_ID="codex",
                        HOS_SUPERVISOR_GEN="1", HOS_PI_PACKAGE=str(package), HOS_MCP_PI_PACKAGE="",
                        HOS_MCP_NATIVE_NPU_OPENCODE="/opt/opencode")
        self.assertNotIn("hos_spawn", self.listed_tools())
        self.env["HOS_MCP_PI_PACKAGE"] = str(package / "missing")
        self.assertNotIn("hos_spawn", self.listed_tools())
        self.env["HOS_MCP_PI_PACKAGE"] = str(package)
        tools = self.listed_tools()
        schema = tools["hos_spawn"]["inputSchema"]
        self.assertEqual(set(schema["required"]), {"action_id", "role", "name", "task", "expected_head", "harness"})
        self.assertEqual(schema["properties"]["harness"]["enum"], ["pi"])
        self.assertIn("resume_action_id", schema["properties"])
        self.assertNotIn("native_report", schema["properties"])
        self.assertIn("hos_cancel", tools)
        self.assertFalse(self.log.exists())

    def test_strict_resume_discovery_uses_existing_approval_mode(self):
        handle = runpy.run_path(str(SCRIPTS / "hos-mcp"))["handle"]
        stubs = {"resume_mode": lambda: True, "resume_environment": lambda: (None, {"provider": "codex"}),
                 "native_herdr_transport": lambda: {"worker_harness_policy": lambda: "pi-only"}}
        for mode, expected in (("Pi", True), ("NPU", False)):
            with self.subTest(mode=mode), patch.dict(os.environ, {"HOS_MCP_PI_PACKAGE": "", "HOS_MCP_LOCAL_SUPERVISOR": "0"}), \
                    patch.dict(handle.__globals__, stubs | {"resume_delegation_mode": lambda: mode}):
                reply = handle({"id": 1, "method": "tools/list"})
                tools = {tool["name"] for tool in reply["tools"]}
                self.assertEqual("hos_spawn" in tools, expected)
                self.assertIn("hos_handover", tools)

    def test_spawn_uses_template_and_reports_to_parent(self):
        r = self.call("hos_spawn", role="implementer", name="impl", task="do it", cwd="/wt")
        self.assertFalse(r["isError"])
        argv = self.log.read_text().split()
        self.assertEqual(argv[:6], ["run", "--bg", "--name", "impl", "--cwd", "/wt"])
        self.assertIn("implementer", argv)
        self.assertIn("hos report", self.log.read_text())
        self.assertNotIn("hc send t3", self.log.read_text())

    def test_spawn_checks_expected_head_before_launch(self):
        repo = Path(self.tmp.name) / "repo"
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=HOS test",
                                            "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                                            "-c", "core.hooksPath=/dev/null", *args],
                                           text=True, stderr=subprocess.DEVNULL, timeout=15).strip()
        git("init")
        git("commit", "--allow-empty", "-m", "fixture")
        sha = git("rev-parse", "HEAD")
        bad = "a" * 40 if sha != "a" * 40 else "b" * 40
        result = self.call("hos_spawn", role="reviewer", name="review", task="review", cwd=str(repo), expected_head=bad)
        self.assertTrue(result["isError"])
        self.assertIn("checkout mismatch", result["content"][0]["text"])
        self.assertFalse(self.log.exists())
        result = self.call("hos_spawn", role="reviewer", name="review", task="review", cwd=str(repo), expected_head=sha)
        self.assertFalse(result["isError"])
        self.assertIn(sha, self.log.read_text())

    def test_spawn_refused_when_the_accelerator_slot_is_taken(self):
        self.slots.write_text(json.dumps({"gpu": "held", "npu": "free"}))
        r = self.call("hos_spawn", role="implementer", name="impl", task="do it")
        self.assertTrue(r["isError"])
        self.assertIn("one per accelerator", r["content"][0]["text"])
        self.assertFalse(self.log.exists())  # nothing was started
        self.assertFalse(self.call("hos_spawn", role="explorer", name="exp", task="look")["isError"])  # NPU is free

    def test_result_tool(self):
        r = self.call("hos_result", name="impl")
        self.assertEqual(r["content"][0]["text"], "saved answer for impl")

    def test_send_and_validation(self):
        self.assertFalse(self.call("hos_send", name="impl", text="hi")["isError"])
        self.assertIn("send impl hi", self.log.read_text())
        self.assertTrue(self.call("hos_send", name="Bad Name", text="x")["isError"])
        self.assertTrue(self.call("hos_spawn", role="root", name="x", task="t")["isError"])
        self.assertTrue(self.call("hos_spawn", role="tester", name="x", task=" ")["isError"])

    def test_cancel_interrupt_vs_kill(self):
        self.call("hos_cancel", name="impl", interrupt_only=True)
        self.call("hos_cancel", name="impl")
        lines = self.log.read_text().splitlines()
        self.assertEqual([l.split()[0] for l in lines], ["interrupt", "kill"])

    def test_unknown_method_errors(self):
        r = self.rpc({"jsonrpc": "2.0", "id": 9, "method": "nope"})[0]
        self.assertEqual(r["error"]["code"], -32601)

    def test_local_supervisor_profile_cannot_use_legacy_mcp_tools(self):
        self.env.update(HOS_MCP_LOCAL_SUPERVISOR="1", HOS_SUPERVISOR_ID="local-qwen4", HOS_SUPERVISOR_GEN="8",
                        HOS_SUPERVISOR_STATE_DIR=self.tmp.name)
        tools = ("hos_agents", "hos_spawn", "hos_send", "hos_wait", "hos_read", "hos_cancel", "hos_resources",
                 "hos_result", "hos_inbox", "hos_ack", "hos_claim")
        replies = self.rpc({"jsonrpc": "2.0", "id": 0, "method": "tools/list"}, *(
            {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
            for i, tool in enumerate(tools, 1)))
        self.assertEqual(replies[0]["result"]["tools"], [])
        self.assertEqual([reply["error"]["code"] for reply in replies[1:]], [-32601] * len(tools))
        self.assertFalse(self.log.exists())
        self.assertFalse((Path(self.tmp.name) / "supervisor.db").exists())

class Fence(unittest.TestCase):
    """Supervisor fence: HOS_SUPERVISOR_GEN pins the generation, owner row is adopted once, garbage fails closed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        log = root / "calls.log"
        fake = root / "hc"
        fake.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\necho ok-$1\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.log = log
        self.slots = root / "slots.json"
        self.slots.write_text(json.dumps({"gpu": "free", "npu": "free"}))
        fake_hos = root / "fake-hos"
        fake_hos.write_text("import json, sys, os\nargs = sys.argv[1:]\n"
                            "if args[:2] == ['agents', '--json']:\n"
                            f"    print(json.dumps({{'agent_slots': json.load(open({str(self.slots)!r}))}}))\n"
                            "elif args[:1] == ['result']:\n    print('saved answer for ' + args[1])\n")
        # hos-mcp resolves its sibling hos-supervisor next to its own file: run a COPY in the tempdir
        # so the fake below (not the real one) answers every supervisor call.
        self.mcp = root / "hos-mcp"
        self.mcp.write_text((SCRIPTS / "hos-mcp").read_text())
        (root / "hos").write_text((SCRIPTS / "hos").read_text())
        profile = root / "host.env"
        profile.touch()
        self.state = root / "supervisor-state.json"
        self.suplog = root / "supervisor-calls.log"
        (root / "hos-supervisor").write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "root = Path(__file__).resolve().parent\n"
            "args = sys.argv[1:]\n"
            "with open(root / 'supervisor-calls.log', 'a') as f:\n"
            "    f.write(json.dumps(args) + '\\n')\n"
            "state = root / 'supervisor-state.json'\n"
            "row = json.loads(state.read_text()).get('row') if state.exists() else None\n"
            "if args[:1] == ['owner']:\n"
            "    if row is None:\n        sys.exit(1)\n"
            "    print(json.dumps(row))\n"
            "elif args[:1] == ['check']:\n"
            "    if row is None:\n"
            "        print(json.dumps({'managed': False}))\n"
            "    elif row['holder'] == args[args.index('--holder') + 1] and row['generation'] == int(args[args.index('--generation') + 1]):\n"
            "        print(json.dumps({'managed': True}))\n"
            "    else:\n"
            "        print('FENCED: not the current holder/generation', file=sys.stderr)\n"
            "        sys.exit(1)\n")
        self.env = {k: v for k, v in os.environ.items() if k not in ("HOS_SUPERVISOR_ID", "HOS_SUPERVISOR_GEN")}
        self.env.update(HOS_HC=str(fake), HC_TERMINAL_ID="t3", HOS_BIN=str(fake_hos),
                        HOS_HOST_ENV=str(profile), HOS_WORKER_HARNESS_POLICY="mixed")

    def row(self, holder, generation):
        self.state.write_text(json.dumps({"row": {"holder": holder, "generation": generation}}))

    def sup_calls(self):
        return [json.loads(line) for line in self.suplog.read_text().splitlines()] if self.suplog.exists() else []

    def managed(self, **env):
        self.env.update(env)  # fresh server subprocess per call: GEN is adopted at startup
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}
        data = "".join(json.dumps(m) + "\n" for m in
                       [init, {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "hos_spawn", "arguments": {"role": "implementer", "name": "impl", "task": "do it"}}}])
        out = subprocess.run([sys.executable, str(self.mcp)], input=data, capture_output=True, text=True,
                             env=self.env, timeout=30).stdout
        res = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(len(res), 2)  # the notification gets no reply
        return res[1]["result"]

    def test_pin_is_honored(self):
        self.row("claude", 7)
        r = self.managed(HOS_SUPERVISOR_ID="claude", HOS_SUPERVISOR_GEN="7")
        self.assertFalse(r["isError"])
        self.assertIn("run --bg", self.log.read_text())  # hc was called
        self.assertIn(["check", "--holder", "claude", "--generation", "7"], self.sup_calls())

    def test_pin_mismatch_is_fenced(self):
        self.row("claude", 8)
        r = self.managed(HOS_SUPERVISOR_ID="claude", HOS_SUPERVISOR_GEN="7")
        self.assertTrue(r["isError"])
        self.assertIn("FENCED", r["content"][0]["text"])
        self.assertFalse(self.log.exists())  # hc never called

    def test_adopted_from_owner_row_when_no_pin(self):
        self.row("claude", 5)
        r = self.managed(HOS_SUPERVISOR_ID="claude")
        self.assertFalse(r["isError"])
        self.assertIn("run --bg", self.log.read_text())
        self.assertIn(["check", "--holder", "claude", "--generation", "5"], self.sup_calls())

    def test_not_holder_is_fenced(self):
        self.row("codex", 5)
        r = self.managed(HOS_SUPERVISOR_ID="claude")
        self.assertTrue(r["isError"])
        self.assertIn("FENCED", r["content"][0]["text"])
        self.assertFalse(self.log.exists())  # hc never called

    def test_garbage_pin_fails_closed(self):
        self.row("claude", 5)
        r = self.managed(HOS_SUPERVISOR_ID="claude", HOS_SUPERVISOR_GEN="abc")
        self.assertTrue(r["isError"])
        self.assertIn("FENCED", r["content"][0]["text"])
        self.assertFalse(self.log.exists())  # hc never called

    def test_unmanaged_never_calls_supervisor(self):
        self.row("claude", 5)
        r = self.managed()  # no HOS_SUPERVISOR_ID
        self.assertFalse(r["isError"])
        self.assertIn("run --bg", self.log.read_text())
        self.assertEqual(self.sup_calls(), [])  # the fake supervisor was never invoked

    def test_pi_only_legacy_dispatch_cannot_start_an_opencode_template(self):
        r = self.managed(HOS_WORKER_HARNESS_POLICY="pi-only")
        self.assertTrue(r["isError"])
        self.assertIn("requires an approved named-project Pi spawn", r["content"][0]["text"])
        self.assertFalse(self.log.exists())

if __name__ == "__main__":
    unittest.main()
