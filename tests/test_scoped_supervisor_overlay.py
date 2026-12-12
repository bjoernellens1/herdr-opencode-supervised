"""CPU-only checks of the managed role's exact opt-in MCP overlay."""
import argparse
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

from test_agent import hos
from test_supervisor import SCRIPTS, SupBase


class ScopedSupervisorOverlay(SupBase):
    project = "hos-overlay"
    holder = "local-fixture"

    def setUp(self):
        super().setUp()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.supervisor = self.root / "supervisor"
        self.worker = self.root / "worker checkout"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q")
        self.git(self.repo, "commit", "--allow-empty", "-m", "fixture")
        self.git(self.repo, "worktree", "add", "--detach", str(self.supervisor))
        self.git(self.repo, "worktree", "add", "--detach", str(self.worker))
        self.env.update(HOS_SUPERVISOR_POLICY="auto-failover", HOS_SUPERVISOR_PROJECT=self.project,
                        HOS_SUPERVISOR_ID=self.holder, HOS_SUPERVISOR_GEN="2", HC_TERMINAL_ID="t1",
                        HOS_MCP_DELEGATION_WORKTREE=str(self.worker))
        self.call("init", "--holder", "codex:main")
        signal = self.call("signal", "--source", "codex", "--kind", "quota_exhausted")
        attempt = self.call("activation-reserve", "--source", "codex", "--cloud-holder", "codex:main",
                            "--local-holder", self.holder, "--generation", "1", "--signal-id", str(signal["id"]),
                            "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')["attempt"]
        self.env["HOS_SUPERVISOR_ACTIVATION_ID"] = attempt["id"]
        self.attempt = attempt
        self.args = argparse.Namespace(dir=str(self.supervisor), role="local-supervisor", backend="gpu",
                                       name=attempt["launch_name"], opencode="fixture-opencode", npu_profile=None)
        self.child_envs = []
        self.preflights = []
        self.colliding_server = None
        self.extra_rule = None
        self.extra_sources = []
        self.host_settings = {"HOS_GPU_QUANTIZATION": "q8"}
        self.plugin = self.root / "installed/hos-strict-scoped-gpu"

    def git(self, root, *args):
        return subprocess.check_output(["git", "-C", root, "-c", "user.name=HOS fixture", "-c",
                                        "user.email=test@example.invalid", "-c", "commit.gpgsign=false", *args],
                                       text=True, stderr=subprocess.DEVNULL, timeout=5).strip()

    def call(self, *args):
        return self.sup_json("--project", self.project, *args)

    def fake_run(self, command, **kwargs):
        if command[0] != self.args.opencode:
            return subprocess.run(command, **kwargs)
        kind = command[2]
        self.preflights.append(kind)
        overlay = json.loads(kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
        if kind == "config":
            servers = {"unrelated": {"type": "local", "command": ["other"]}}
            if self.colliding_server:
                servers[self.colliding_server] = {"type": "local", "command": ["foreign"],
                                                  "environment": {"PATH": "elsewhere"}}
            data = [{"type": "document", "path": "user.json", "info": {"mcp": {"servers": servers}}},
                    *self.extra_sources, {"type": "document", "info": overlay}]
        elif kind == "agents":
            expected_servers = {"unrelated", "hos-handover"}
            if "HOS_MCP_DELEGATION_WORKTREE" in self.env:
                expected_servers.add("hos-scope")
            self.assertEqual(set(overlay["mcp"]["servers"]), expected_servers)
            self.assertTrue(all(server["disabled"] for server in overlay["mcp"]["servers"].values()))
            self.assertEqual(overlay["policies"][-2:], [
                {"action": action, "resource": "*", "effect": "deny"} for action in ("mcp.use", "plugin.use")
            ])
            rules = [{"action": "*", "resource": "*", "effect": "allow"},
                     *overlay["agents"]["hos-local-supervisor"]["permissions"],
                     {"action": "browser", "resource": "*", "effect": "deny"}]
            if self.extra_rule:
                rules.append(self.extra_rule)
            data = [{"id": "hos-local-supervisor", "permissions": rules}]
        else:
            self.fail(f"unexpected config preflight {kind}")
        return SimpleNamespace(returncode=0, stdout=json.dumps(data))

    def fake_child(self, _command, **kwargs):
        self.child_envs.append(kwargs["env"])
        return SimpleNamespace(pid=os.getpid(), wait=lambda: 0)

    def run_agent(self):
        process = SimpleNamespace(run=self.fake_run, check_output=subprocess.check_output, Popen=self.fake_child,
                                  SubprocessError=subprocess.SubprocessError)
        with patch.dict(os.environ, self.env, clear=True), patch.object(hos, "sp", process), \
             patch.object(hos, "STATE", self.root / "runtime"), patch.object(hos, "ASSIGNMENTS", self.root / "assignments"), \
             patch.object(hos, "host_env", return_value=self.host_settings), patch.object(hos, "STRICT_SCOPED_PLUGIN", self.plugin), \
             patch.object(hos, "require_opencode_v2", return_value="2.5.1"), patch.object(hos, "ensure_gateway"):
            return hos.agent(self.args)

    def test_exact_overlay_with_canonical_worktree_and_independent_mcp_fence(self):
        symlink = self.root / "worker-alias"
        symlink.symlink_to(self.worker, target_is_directory=True)
        self.env.update(HOS_MCP_DELEGATION_WORKTREE=str(symlink), GIT_DIR=str(self.root / "invalid.git"))
        self.assertEqual(self.run_agent(), 0)
        self.assertEqual(self.preflights, ["config", "agents"])
        env, = self.child_envs
        self.assertEqual(env["HOS_MCP_DELEGATION_WORKTREE"], str(self.worker))
        config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        server = {"type": "local", "command": [sys.executable, str(SCRIPTS / "hos-mcp")], "codemode": False}
        self.assertEqual(set(config["mcp"]["servers"]), {"hos-handover", "hos-scope"})
        self.assertEqual(config["mcp"]["servers"]["hos-scope"], server)
        rules = config["agents"]["hos-local-supervisor"]["permissions"]
        initial = hos.load_base_agent("local-supervisor")["permissions"]
        actions = ("hos-handover_hos_handover", *(f"hos-scope_{tool}"
                    for tool in ("hos_spawn", "hos_send", "hos_cancel", "hos_rebind")))
        self.assertEqual(rules, initial + [dict(action=action, effect="allow", resource="*") for action in actions])

        messages = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "hos_spawn", "arguments": {}}}]
        native_mcp = subprocess.run(server["command"], input="\n".join(map(json.dumps, messages)) + "\n", env=env,
                                    capture_output=True, text=True, timeout=10, check=True)
        listed, blocked = [json.loads(row)["result"] for row in native_mcp.stdout.splitlines()]
        self.assertEqual({row["name"] for row in listed["tools"]}, {"hos_spawn", "hos_send", "hos_cancel", "hos_rebind"})
        self.assertTrue(blocked["isError"])
        self.assertIn("FENCED", blocked["content"][0]["text"])

    def test_default_local_role_preflights_only_read_only_handover(self):
        self.env.pop("HOS_MCP_DELEGATION_WORKTREE")
        self.env[hos.STRICT_SCOPED_MANIFEST] = "caller-supplied"
        self.assertEqual(self.run_agent(), 0)
        self.assertEqual(self.preflights, ["config", "agents"])
        config = json.loads(self.child_envs[0]["OPENCODE_CONFIG_CONTENT"])
        self.assertNotIn("plugins", config)
        self.assertNotIn(hos.STRICT_SCOPED_MANIFEST, self.child_envs[0])
        self.assertEqual(set(config["mcp"]["servers"]), {"hos-handover"})
        self.assertEqual(config["agents"]["hos-local-supervisor"]["permissions"],
                         hos.load_base_agent("local-supervisor")["permissions"] + [
                             {"action": "hos-handover_hos_handover", "effect": "allow", "resource": "*"}])

    def test_native_npu_opt_in_comes_from_qualified_non_strict_host_config(self):
        executable = self.root / "native-opencode"
        executable.touch(mode=0o700)
        key = hos.LOCAL_GPU_NPU_OPENCODE
        self.env[key] = "/ambient-wrong-opencode"
        self.assertEqual(self.run_agent(), 0)
        self.assertNotIn(key, self.child_envs[-1])

        self.host_settings[key] = str(executable)
        self.assertEqual(self.run_agent(), 0)
        self.assertNotIn(key, self.child_envs[-1])
        self.host_settings["HOS_FAILOVER_GPU_QUALIFIED"] = "1"
        self.assertEqual(self.run_agent(), 0)
        self.assertEqual(self.child_envs[-1][key], str(executable))
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
        for enabled, env in zip((False, False, True), self.child_envs):
            reply = subprocess.run([sys.executable, str(SCRIPTS / "hos-mcp")], input=request,
                                   env=env, capture_output=True, text=True, timeout=10, check=True)
            tools = json.loads(reply.stdout)["result"]["tools"]
            spawn, = [tool for tool in tools if tool["name"] == "hos_spawn"]
            self.assertEqual("native_report" in spawn["inputSchema"]["properties"], enabled)

        self.host_settings[hos.STRICT_SCOPED_SETTING] = "1"
        with self.assertRaisesRegex(ValueError, "cannot be combined with HOS_OPENCODE_STRICT_SCOPED_GPU"):
            self.run_agent()
        self.assertEqual(len(self.child_envs), 3)

    def test_native_npu_setting_does_not_change_q4_or_handover_only_activation(self):
        settings = {hos.LOCAL_GPU_NPU_OPENCODE: "/configured-opencode", "HOS_FAILOVER_GPU_QUALIFIED": "1"}
        self.assertIsNone(hos.local_gpu_npu_opencode(settings, "q4", False, self.supervisor, self.worker))
        self.assertIsNone(hos.local_gpu_npu_opencode(settings, "q8", False, self.supervisor, None))
        with patch.dict(os.environ, {"HOS_MCP_HANDOVER_ONLY": "1"}):
            self.assertIsNone(hos.local_gpu_npu_opencode(settings, "q8", False, self.supervisor, self.worker))

    def test_native_npu_opt_in_is_not_read_from_an_ambient_variable(self):
        config = self.root / "host.env"
        config.write_text("")
        key = hos.LOCAL_GPU_NPU_OPENCODE
        with patch.dict(os.environ, {"HOS_HOST_ENV": str(config), key: "/ambient-opencode"}):
            self.assertNotIn(key, hos.host_env())
            config.write_text(f"{key}=/configured-opencode\n")
            self.assertEqual(hos.host_env()[key], "/configured-opencode")

    def test_invalid_or_unregistered_worktrees_refuse_launch(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.git(outside, "init", "-q")
        self.git(outside, "commit", "--allow-empty", "-m", "other project")
        foreign = self.root / "foreign-linked"
        self.git(outside, "worktree", "add", "--detach", str(foreign))
        duplicate = self.root / "unregistered"
        duplicate.mkdir()
        (duplicate / ".git").write_bytes((self.worker / ".git").read_bytes())
        for path in ("", "relative", self.supervisor, self.root / "missing", outside, foreign, duplicate):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "HOS_MCP_DELEGATION_WORKTREE"):
                self.env["HOS_MCP_DELEGATION_WORKTREE"] = str(path)
                self.run_agent()
        self.assertEqual(self.child_envs, [])

    def stage_strict_launch(self):
        launcher = runpy.run_path(str(SCRIPTS / "hos-activate"))
        with patch.dict(os.environ, self.env, clear=True):
            argv = launcher["launch_argv"](self.attempt, str(self.supervisor), self.call("policy"), str(self.worker))
        self.native = {"address": "t1", "state": "live", "name": self.args.name, "cwd": str(self.supervisor),
                       "labels": {"hos-activation": self.attempt["id"]}, "argv": argv, "keep": False}
        self.core = "a" * 32
        self.intent = self.state / "launches" / f"{self.attempt['id']}.json"
        self.intent.parent.mkdir()
        launcher["save_intent"](self.intent, {**self.attempt, "root": str(self.supervisor), "argv": argv,
                                              "core": self.core, "phase": "submitted", "terminal": "t1"})
        self.fake_hc = self.root / "fake-hc"
        self.write_hc()
        self.env["HOS_HC"] = str(self.fake_hc)
        self.host_settings[hos.STRICT_SCOPED_SETTING] = "1"
        self.plugin.mkdir(parents=True, mode=0o700)
        (self.plugin / "index.js").write_bytes((SCRIPTS.parent / "opencode-plugins/hos-strict-scoped-gpu/index.js").read_bytes())

    def write_hc(self):
        replies = {"server": {"core": {"id": self.core}}, "ls": {"terminals": [{
            "address": "t1", "state": "live", "name": self.args.name}]}, "get": self.native}
        self.fake_hc.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps({replies!r}[sys.argv[1]]))\n")
        self.fake_hc.chmod(0o700)

    def test_strict_manifest_follows_submitted_native_launch_and_real_mcp_schema(self):
        self.stage_strict_launch()
        self.assertEqual(self.run_agent(), 0)
        env, = self.child_envs
        config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(config["plugins"], [str(self.plugin)])
        manifest = json.loads(env[hos.STRICT_SCOPED_MANIFEST])
        self.assertEqual(manifest["pins"], {"project": self.project, "holder": self.holder, "generation": "2",
                                           "activation": self.attempt["id"], "terminal": "t1", "policy": "auto-failover",
                                           "supervisorWorktree": str(self.supervisor), "workerWorktree": str(self.worker)})
        self.assertEqual(set(manifest["schemas"]), set(hos.SCOPED_MCP_ACTIONS))
        self.assertEqual(manifest["schemas"]["hos-scope_hos_rebind"]["properties"], {"generation": {"type": "integer"}})

    def test_strict_rejects_mismatched_native_terminal_or_worker_intent(self):
        self.stage_strict_launch()
        original = self.native.copy()
        for field, value in (("cwd", str(self.worker)), ("labels", {}), ("address", "t2"), ("state", "finished"), ("argv", [])):
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, "exact submitted Herdr activation"):
                self.native = {**original, field: value}
                self.write_hc()
                self.run_agent()
        self.assertEqual(self.child_envs, [])

    def test_strict_rejects_foreign_plugin_sources_and_unsafe_installed_files(self):
        self.stage_strict_launch()
        auto = self.root / "opencode"
        (auto / "plugin").mkdir(parents=True)
        for source in ({"type": "document", "path": str(auto / "opencode.json"), "info": {"plugins": [str(self.plugin)]}},
                       {"type": "directory", "path": str(auto)}):
            self.extra_sources = [source]
            with self.subTest(source=source), self.assertRaisesRegex(RuntimeError, "Unexpected OpenCode"):
                self.run_agent()
        self.extra_sources = []
        cli = self.supervisor / "cli.json"
        cli.write_text('{"plugins": ["unexpected-tui-plugin"]}')
        with self.assertRaisesRegex(RuntimeError, "plugin-free OpenCode CLI settings"):
            self.run_agent()
        cli.unlink()
        (self.plugin / "package.json").write_text('{}')
        with self.assertRaisesRegex(RuntimeError, "trusted HOS plugin"):
            self.run_agent()
        self.assertEqual(self.child_envs, [])

    def test_strict_rejects_malformed_gpu_flag_or_no_delegation(self):
        self.host_settings[hos.STRICT_SCOPED_SETTING] = "true"
        with self.assertRaisesRegex(ValueError, "must be 0 or 1"):
            self.run_agent()
        self.host_settings[hos.STRICT_SCOPED_SETTING] = "1"
        self.env.pop("HOS_MCP_DELEGATION_WORKTREE")
        with self.assertRaisesRegex(ValueError, "approved worker checkout"):
            self.run_agent()
        self.assertEqual(self.child_envs, [])
        self.assertEqual(self.preflights, [])

    def test_stale_pending_owner_refuses_before_config_preflight(self):
        with sqlite3.connect(self.state / "supervisor.db") as db:
            db.execute("UPDATE owner SET generation=3 WHERE project=?", (self.project,))
        with self.assertRaisesRegex(RuntimeError, "reserved supervisor owner generation"):
            self.run_agent()
        self.assertEqual(self.child_envs, [])
        self.assertEqual(self.preflights, [])

    def test_namespace_collision_and_merged_permission_widening_refuse_launch(self):
        names = ("hos-scope", "hos-scope_hos", "hos-scope.hos", "hos-handover", "hos-handover.hos")
        for name in names:
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "already defined or overridden"):
                self.colliding_server = name
                self.run_agent()
        self.assertEqual(self.preflights, ["config"] * len(names))
        self.colliding_server = None
        self.extra_rule = {"action": "shell", "resource": "*", "effect": "allow"}
        with self.assertRaisesRegex(RuntimeError, "changed the scoped permissions"):
            self.run_agent()
        self.assertEqual(self.child_envs, [])
