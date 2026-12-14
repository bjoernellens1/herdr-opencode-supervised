import argparse, contextlib, json, importlib.machinery, importlib.util, os, tempfile, threading, unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_agent", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader("hos_agent", loader); hos = importlib.util.module_from_spec(spec); loader.exec_module(hos)

class Agent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        for name, value in (("STATE", Path(self.tmp.name)), ("ASSIGNMENTS", Path(self.tmp.name) / "assignments")):
            p = patch.object(hos, name, value); p.start(); self.addCleanup(p.stop)
        settings = patch.object(hos, "host_env", return_value={})
        settings.start()
        self.addCleanup(settings.stop)

    def run_agent(self, **kw):
        args = argparse.Namespace(dir=self.tmp.name, backend="auto", role="implementer", name="impl-1",
                                  npu_profile=None, opencode=None)
        vars(args).update(kw)
        seen = {}
        test = self
        class FakeChild:
            pid = os.getpid()
            def __init__(self, argv, **k):
                seen["argv"], seen["kw"] = argv, k
                self.args = argv
            def __enter__(self):
                return self
            def __exit__(self, exc_type, exc_val, exc_tb):
                pass
            def communicate(self, input=None, timeout=None):
                return (b"", b"")
            def poll(self):
                return 0
            def kill(self):
                pass
            def wait(self):
                # while the terminal is open the agent holds no accelerator and is registered as interactive
                test.assertEqual((hos.lease_status("gpu"), hos.lease_status("npu")), ("free", "free"))
                with hos.assignment_operator(args.name):
                    rec = hos.load_record(args.name)
                test.assertTrue(rec["interactive"])
                seen["agents"] = rec
                return 0
        with patch.object(hos, "require_opencode_v2", return_value="2.5.0"), patch.object(hos, "ensure_gateway"), \
             patch.object(hos.sp, "Popen", FakeChild):
            self.assertEqual(hos.agent(args), 0)
        return seen

    def test_gpu_agent_points_provider_at_gateway_and_holds_no_lease(self):
        seen = self.run_agent()
        self.assertEqual(seen["argv"], ["opencode", "--standalone", self.tmp.name])
        cfg = json.loads(seen["kw"]["env"]["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(cfg["model"], "hos-gpu/worker")
        self.assertEqual(cfg["default_agent"], "hos-implementer")
        self.assertEqual(cfg["agents"]["hos-implementer"]["steps"], 200)
        self.assertEqual(cfg["providers"]["hos-gpu"]["models"]["worker"]["limit"]["context"], 131072)
        self.assertEqual(cfg["providers"]["hos-gpu"]["settings"]["baseURL"], "http://127.0.0.1:18090/v1")
        self.assertEqual(seen["kw"]["env"]["HIP_VISIBLE_DEVICES"], "-1")
        self.assertEqual(hos.load_record("impl-1")["state"], "done")

    def test_npu_agent_cannot_replace_a_live_pi_assignment_on_the_gpu_lane(self):
        previous = {"name": "existing-pi", "backend": "gpu", "harness": "pi", "state": "running",
                    "session": None, "pi_job_id": "a" * 32}
        hos.save_record(previous)
        args = argparse.Namespace(dir=self.tmp.name, backend="npu", role="explorer", name=previous["name"],
                                  npu_profile=None, opencode=None)
        with contextlib.ExitStack() as locks, patch.object(hos, "ensure_gateway") as gateway, \
             patch.object(hos.sp, "Popen") as launch:
            hos.acquire(locks, ["gpu", "agent-gpu"])
            with self.assertRaisesRegex(ValueError, "belongs to Pi"):
                hos.agent(args)
            self.assertEqual(hos.lease_status("agent-npu"), "free")
        gateway.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(hos.load_record(previous["name"]), previous)

    def test_agent_rechecks_name_before_spawn_when_pi_is_assigned_during_preflight(self):
        replacement = {"name": "existing-pi", "backend": "gpu", "harness": "pi", "state": "starting",
                       "session": None, "pi_job_id": "a" * 32}
        args = argparse.Namespace(dir=self.tmp.name, backend="npu", role="explorer", name=replacement["name"],
                                  npu_profile=None, opencode=None)

        def claim_name(_backend):
            with hos.assignment_operator(replacement["name"]):
                hos.save_record(replacement)

        with patch.object(hos, "require_opencode_v2"), patch.object(hos, "host_env", return_value={}), \
             patch.object(hos, "ensure_gateway", side_effect=claim_name), \
             patch.object(hos.sp, "Popen") as launch, self.assertRaisesRegex(ValueError, "belongs to Pi"):
            hos.agent(args)
        launch.assert_not_called()
        self.assertEqual(hos.load_record(replacement["name"]), replacement)

    def test_finished_interactive_agent_can_reopen_its_name(self):
        self.run_agent()
        old = hos.load_record("impl-1")
        self.run_agent()
        reopened = hos.load_record("impl-1")
        self.assertEqual((reopened["state"], reopened["interactive"]), ("done", True))
        self.assertNotEqual(reopened["foreground"], old["foreground"])

    def test_auto_light_role_uses_npu_gateway(self):
        seen = self.run_agent(role="explorer", name="exp-1")
        cfg = json.loads(seen["kw"]["env"]["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(cfg["model"], "hos-npu/quality")
        self.assertNotIn("agents", cfg)
        self.assertEqual(cfg["providers"]["hos-npu"]["settings"]["baseURL"], "http://127.0.0.1:18091/v1")

    def test_strict_auto_foreground_uses_pi_gateway_on_gpu(self):
        settings = {"HOS_WORKER_HARNESS_POLICY": "pi-only", "HOS_PI_PACKAGE": "/opt/pi"}
        args = argparse.Namespace(dir=self.tmp.name, backend="auto", role="explorer", name="pi-chat",
                                  npu_profile=None, opencode=None, harness=None, exit_after_idle=0)
        with patch.object(hos, "host_env", return_value=settings), \
             patch.object(hos, "pi_driver") as driver, \
             patch.object(hos.Path, "resolve", lambda path, **_: path), \
             patch.object(hos, "require_opencode_v2") as opencode, \
             patch.object(hos, "run_pi_interactive", return_value=0) as start:
            self.assertEqual(hos.agent(args), 0)
        driver.return_value.package_cli.assert_called_once_with(Path("/opt/pi"))
        self.assertEqual(start.call_args.args[1:4], ("pi-chat", "explorer", Path("/opt/pi")))
        opencode.assert_not_called()

    def test_auto_closing_pi_worker_template_is_rejected_before_launch(self):
        for policy, harness in (("pi-only", None), ("mixed", "pi")):
            with self.subTest(policy=policy):
                settings = {"HOS_WORKER_HARNESS_POLICY": policy, "HOS_PI_PACKAGE": "/opt/pi"}
                args = argparse.Namespace(dir=self.tmp.name, backend="gpu", role="implementer", name=None,
                                          npu_profile=None, opencode=None, harness=harness, pi_package="/opt/pi",
                                          exit_after_idle=300)
                with patch.object(hos, "host_env", return_value=settings), \
                     patch.object(hos, "assignment_operator") as register, \
                     patch.object(hos, "acquire") as acquire, \
                     patch.object(hos.Path, "resolve", lambda path, **_: path), \
                     patch.object(hos, "pi_driver") as driver, \
                     patch.object(hos, "run_pi_interactive", return_value=0) as start:
                    with self.assertRaisesRegex(ValueError, "hos assign.*--harness pi.*--pi-writable-file"):
                        hos.agent(args)
                register.assert_not_called()
                acquire.assert_not_called()
                driver.assert_not_called()
                start.assert_not_called()

    def test_managed_chat_config_limits_provider_models_and_role(self):
        for backend, model, role, port in (
            ("gpu", "hos-gpu/worker", "implementer", 18090),
            ("npu", "hos-npu/quality", "explorer", 18091),
        ):
            with self.subTest(backend=backend):
                provider, profile = model.split("/")
                overlay = hos.local_opencode_config(backend, role, model, gateway=True, env={})
                settings = hos.managed_chat_config(backend, model, role, overlay)
                self.assertEqual(settings["model"], model)
                self.assertEqual(list(settings["providers"]), [provider])
                self.assertEqual(list(settings["providers"][provider]["models"]), [profile])
                self.assertEqual(list(settings["agents"]), ["hos-" + role])
                self.assertEqual(settings["providers"][provider]["settings"]["baseURL"],
                                 f"http://127.0.0.1:{port}/v1")
                self.assertNotIn("mcp", settings)
                self.assertNotIn("plugins", settings)
                overlay["providers"][provider]["settings"]["baseURL"] = "http://127.0.0.1:18080/v1"
                with self.assertRaisesRegex(RuntimeError, "selected HOS gateway"):
                    hos.managed_chat_config(backend, model, role, overlay)

    def test_managed_chat_rejects_an_unmanaged_owner_before_native_lookup(self):
        pinned = {"HOS_SUPERVISOR_PROJECT": "test", "HOS_SUPERVISOR_ID": "codex:test",
                  "HOS_SUPERVISOR_GEN": "1", "HC_TERMINAL_ID": "t2"}
        with patch.dict(os.environ, pinned, clear=True), \
             patch.object(hos.sp, "check_output", side_effect=[self.tmp.name, "1" * 40, '{"managed":false}']), \
             patch.object(hos, "herdr_status_socket") as socket_path:
            with self.assertRaisesRegex(RuntimeError, "current managed project owner"):
                hos.managed_chat_launch(Path(self.tmp.name), "gpu", "hos-gpu/worker", "implementer", "/opencode", {})
        socket_path.assert_not_called()

    def test_managed_chat_refuses_writable_runtime_and_supervisor_state(self):
        project = Path(self.tmp.name)
        pinned = {"HOS_SUPERVISOR_PROJECT": "test", "HOS_SUPERVISOR_ID": "codex:test",
                  "HOS_SUPERVISOR_GEN": "1", "HC_TERMINAL_ID": "t2"}
        with patch.dict(os.environ, pinned, clear=True), patch.object(hos.sp, "check_output") as child:
            with self.assertRaisesRegex(RuntimeError, "separate installed or trusted runtime"):
                hos.managed_chat_launch(Path(hos.__file__).resolve().parents[1], "gpu", "hos-gpu/worker",
                                        "implementer", "/opencode", {})
            with patch.dict(os.environ, {"HOS_SUPERVISOR_STATE_DIR": str(project / "ledger")}):
                with self.assertRaisesRegex(ValueError, "operator state and worktree must be separate"):
                    hos.managed_chat_launch(project, "gpu", "hos-gpu/worker", "implementer", "/opencode", {})
            with tempfile.TemporaryDirectory() as external:
                # The ledger directory alone is insufficient if SQLite files resolve inside the checkout.
                inside = project / "harmless-fixture"
                inside.touch()
                (Path(external) / "supervisor.db").symlink_to(inside)
                with patch.dict(os.environ, {"HOS_SUPERVISOR_STATE_DIR": external}):
                    with self.assertRaisesRegex(ValueError, "operator state and worktree must be separate"):
                        hos.managed_chat_launch(project, "gpu", "hos-gpu/worker", "implementer", "/opencode", {})
            child.assert_not_called()

    def test_cloud_keys_removed(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "x"}):
            seen = self.run_agent()
        self.assertNotIn("OPENAI_API_KEY", seen["kw"]["env"])

    def test_heavy_role_not_on_npu(self):
        with self.assertRaises(ValueError):
            self.run_agent(backend="npu")

    def test_local_supervisor_launch_pins_lane_and_gates_mcp(self):
        activation = "0123456789abcdef0123456789abcdef"
        env = {"HOS_SUPERVISOR_AUTO_FAILOVER": "1", "HOS_SUPERVISOR_PROJECT": "hos",
               "HOS_SUPERVISOR_ID": "local-qwen4", "HOS_SUPERVISOR_GEN": "8",
               "HOS_SUPERVISOR_ACTIVATION_ID": activation, "HC_TERMINAL_ID": "terminal-8"}
        holder = {"project": "hos", "holder": "local-qwen4", "generation": 8, "attempt": activation,
                  "terminal": "terminal-8"}
        name = "failover-0123456789"
        for backend, profile in (("gpu", "q8"), ("npu", "quality")):
            attempt = {"id": activation, "project": "hos", "local_holder": "local-qwen4", "generation": 8, "state": "reserved",
                       "profile": profile, "backend": backend, "launch_name": name}
            settings = {"HOS_GPU_QUANTIZATION": "q8"}
            if backend == "npu":
                settings[hos.STRICT_SCOPED_SETTING] = "1"
            with self.subTest(backend=backend), patch.dict(os.environ, env, clear=True), \
                 patch.object(hos, "host_env", return_value=settings), \
                 patch.object(hos, "git", return_value=self.tmp.name), \
                 patch.object(hos.sys.stdout, "isatty", return_value=True) as synthetic_status, \
                 patch.object(hos, "verify_scoped_opencode") as preflight, \
                 patch.object(hos.sp, "run", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(attempt))) as controller:
                seen = self.run_agent(role="local-supervisor", name=name, backend=backend)
            synthetic_status.assert_not_called()
            controller.assert_called_once()
            self.assertEqual(controller.call_args.args[0][2:], ["--project", "hos", "activation-status", "--attempt", activation])
            launch_env = seen["kw"]["env"]
            self.assertEqual(launch_env["HOS_MCP_LOCAL_SUPERVISOR"], "1")
            self.assertEqual(seen["agents"]["supervisor"], {**holder, "profile": profile})
            cfg = json.loads(launch_env["OPENCODE_CONFIG_CONTENT"])
            self.assertNotIn("plugins", cfg)
            self.assertNotIn(hos.STRICT_SCOPED_MANIFEST, launch_env)
            self.assertEqual(cfg["default_agent"], "hos-local-supervisor")
            self.assertEqual(cfg["agents"]["hos-local-supervisor"]["steps"], 300)
            preflight.assert_called_once()
            self.assertEqual(set(cfg["mcp"]["servers"]), {"hos-handover"})
            if backend == "gpu":
                model = cfg["providers"]["hos-gpu"]["models"]["worker"]
                self.assertEqual(model["body"]["reasoning_effort"], "xhigh")
                self.assertEqual(model["limit"]["output"], 32768)

    def test_local_supervisor_rejects_unmanaged_launch_before_gateway(self):
        args = argparse.Namespace(dir=self.tmp.name, backend="gpu", role="local-supervisor", name="failover-test",
                                  npu_profile=None, opencode=None)
        with patch.dict(os.environ, {}, clear=True), patch.object(hos, "host_env", return_value={}), \
             patch.object(hos, "ensure_gateway") as gateway, patch.object(hos.sp, "Popen") as launch:
            with self.assertRaisesRegex(ValueError, "explicit project"):
                hos.agent(args)
        gateway.assert_not_called()
        launch.assert_not_called()

    def test_explicit_supervisor_policy_is_checked_before_agent_slot(self):
        activation = "0123456789abcdef0123456789abcdef"
        env = {"HOS_SUPERVISOR_PROJECT": "hos", "HOS_SUPERVISOR_ID": "local-qwen4", "HOS_SUPERVISOR_GEN": "8",
               "HOS_SUPERVISOR_ACTIVATION_ID": activation, "HC_TERMINAL_ID": "terminal-8",
               "HOS_SUPERVISOR_POLICY": "local-first"}
        args = argparse.Namespace(dir=self.tmp.name, backend="gpu", role="local-supervisor", name="failover-test",
                                  npu_profile=None, opencode=None)
        attempt = {"id": activation, "project": "hos", "local_holder": "local-qwen4", "generation": 8,
                   "state": "reserved", "profile": "q8", "backend": "gpu", "launch_name": args.name}
        with patch.dict(os.environ, env, clear=True), patch.object(hos, "git", return_value=self.tmp.name):
            denial = SimpleNamespace(returncode=0, stdout=json.dumps(dict(policy="cloud-only", quota_activation=False)))
            with patch.object(hos.sp, "run", return_value=denial) as controller:
                with self.assertRaisesRegex(RuntimeError, "policy does not permit"):
                    hos.local_supervisor_reservation(args, "gpu", "q8", args.name, Path(self.tmp.name))
            self.assertEqual(controller.call_args.args[0][2:], ["--project", "hos", "policy"])
            allowed = SimpleNamespace(returncode=0, stdout=json.dumps(dict(policy="local-first", quota_activation=True)))
            found = SimpleNamespace(returncode=0, stdout=json.dumps(attempt))
            with patch.object(hos.sp, "run", side_effect=[allowed, found]) as controller:
                pin = hos.local_supervisor_reservation(args, "gpu", "q8", args.name, Path(self.tmp.name))
            self.assertEqual(pin["attempt"], activation)
            self.assertEqual([call.args[0][4] for call in controller.call_args_list], ["policy", "activation-status"])

    def test_proactive_local_bootstrap_checks_checkout_and_policy_before_start(self):
        activation = "0123456789abcdef0123456789abcdef"
        env = {"HOS_SUPERVISOR_PROJECT": "hos", "HOS_SUPERVISOR_ID": "local-qwen4", "HOS_SUPERVISOR_GEN": "1",
               "HOS_SUPERVISOR_ACTIVATION_ID": activation, "HC_TERMINAL_ID": "t7", "HOS_SUPERVISOR_POLICY": "local-only"}
        args = argparse.Namespace(dir=self.tmp.name, backend="gpu", role="local-supervisor", name="failover-test",
                                  npu_profile=None, opencode=None)
        path, revision = Path(self.tmp.name), "a" * 40
        attempt = {"id": activation, "project": "hos", "local_holder": "local-qwen4", "generation": 1,
                   "state": "reserved", "profile": "q8", "backend": "gpu", "launch_name": args.name,
                   "trigger": "bootstrap", "worktree": str(path), "revision": revision}
        policy = SimpleNamespace(returncode=0, stdout=json.dumps({"policy": "local-only", "local_bootstrap": True}))
        reply = SimpleNamespace(returncode=0, stdout=json.dumps(attempt))
        for head in (revision, "b" * 40):
            with self.subTest(head=head), patch.dict(os.environ, env, clear=True), \
                 patch.object(hos.sp, "run", side_effect=[policy, reply]), \
                 patch.object(hos, "git", side_effect=[str(path), head]):
                if head == revision:
                    self.assertEqual(hos.local_supervisor_reservation(args, "gpu", "q8", args.name, path)["attempt"], activation)
                else:
                    with self.assertRaisesRegex(RuntimeError, "approved checkout and Git HEAD"):
                        hos.local_supervisor_reservation(args, "gpu", "q8", args.name, path)

    def test_local_supervisor_rejects_wrong_reservation(self):
        activation = "0123456789abcdef0123456789abcdef"
        env = {"HOS_SUPERVISOR_AUTO_FAILOVER": "1", "HOS_SUPERVISOR_PROJECT": "hos",
               "HOS_SUPERVISOR_ID": "local-qwen4", "HOS_SUPERVISOR_GEN": "8",
               "HOS_SUPERVISOR_ACTIVATION_ID": activation, "HC_TERMINAL_ID": "terminal-8"}
        args = argparse.Namespace(dir=self.tmp.name, backend="gpu", role="local-supervisor", name="failover-test",
                                  npu_profile=None, opencode=None)
        attempt = {"id": activation, "project": "hos", "local_holder": "local-qwen4", "generation": 8, "state": "reserved",
                   "backend": "gpu", "profile": "q8", "launch_name": "failover-test"}
        for mismatch in ({"project": "other"}, {"local_holder": "another"}, {"generation": 7}, {"generation": "8"},
                         {"backend": "npu"}, {"profile": "q4"}, {"state": "active"}, {"launch_name": "other"},
                         {"id": "f" * 32}):
            response = SimpleNamespace(returncode=0, stdout=json.dumps({**attempt, **mismatch}))
            with self.subTest(mismatch=mismatch), patch.dict(os.environ, env, clear=True), \
                 patch.object(hos,"host_env", return_value={"HOS_GPU_QUANTIZATION": "q8"}), \
                 patch.object(hos, "git", return_value=self.tmp.name), patch.object(hos.sp, "run", return_value=response), \
                 patch.object(hos, "ensure_gateway") as gateway:
                with self.assertRaisesRegex(RuntimeError, "does not match"):
                    hos.agent(args)
                gateway.assert_not_called()

    def test_local_supervisor_never_gets_shell_pr_tools_or_lower_gpu_effort(self):
        role = "local-supervisor"
        with patch.object(hos, "gpu_pr_rules") as pr_rules:
            cfg = hos.local_opencode_config("gpu", role, "hos-gpu/worker", env={"HOS_GH_READ_REPOS": "owner/repo"})
        pr_rules.assert_not_called()
        rules = cfg["agents"]["hos-" + role]["permissions"]
        self.assertEqual({rule["action"] for rule in rules if rule["effect"] == "allow"}, {"read", "glob", "grep"})
        with self.assertRaisesRegex(ValueError, "requires xhigh"):
            hos.gpu_reasoning(role, "high")
        with patch.object(hos, "load_base_agent", return_value={}):
            with self.assertRaisesRegex(RuntimeError, "read-only local-supervisor profile"):
                hos.local_opencode_config("npu", role, "hos-npu/quality", env={})

    def test_second_agent_in_same_directory_refused(self):
        import contextlib
        with contextlib.ExitStack() as other:
            hos.worktree_lock(other, Path(self.tmp.name).resolve())
            with self.assertRaises(hos.Busy):
                self.run_agent()

    def test_agents_listing_does_not_claim_a_lease(self):
        hos.save_record({"name": "impl-2", "role": "implementer", "backend": "gpu", "worktree": "/x", "state": "running",
                         "created": 1.0, "steers": 0, "pid": os.getpid(), "start": hos.proc_start(os.getpid()),
                         "session": None, "log": "/x", "interactive": True})
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            hos.agents(argparse.Namespace(json=True))
        rows = json.loads(buf.getvalue())["assignments"]
        self.assertFalse(rows[0]["holds_lease"])

    def test_agents_enriched_with_herdr_inventory(self):
        hos.save_record({"name": "impl-4", "role": "implementer", "backend": "gpu", "worktree": "/x", "state": "running",
                         "created": 1.0, "steers": 0, "pid": os.getpid(), "start": hos.proc_start(os.getpid()),
                         "session": None, "log": "/x", "interactive": True})
        ls = json.dumps({"terminals": [
            {"name": "impl-4", "state": "live", "status": "working", "address": "t9", "parent": "t3"},
            {"name": "supervisor", "state": "live", "agent": "claude-code", "status": "idle", "address": "t3"},
            {"name": "plain", "state": "live", "agent": "bash", "address": "t5"},
            {"name": "bg-claude-x-1234", "state": "live", "agent": "bash", "address": "t6"},
            {"name": "gone", "state": "finished", "agent": "codex"}]})
        import io, contextlib
        class R: stdout = ls
        buf = io.StringIO()
        with patch.object(hos, "hc", return_value=R), contextlib.redirect_stdout(buf):
            hos.agents(argparse.Namespace(json=True))
        out = json.loads(buf.getvalue())
        self.assertEqual(out["assignments"][0]["terminal"], {"address": "t9", "status": "working", "parent": "t3"})
        self.assertEqual([t["name"] for t in out["terminals"]], ["supervisor"])  # no bash, no mirror followers, no finished
        buf = io.StringIO()
        with patch.object(hos, "hc", return_value=R), contextlib.redirect_stdout(buf):
            hos.agents(argparse.Namespace(json=False))
        self.assertIn("working", buf.getvalue()); self.assertIn("supervisor", buf.getvalue())

    def test_foreground_registration_pins_the_exact_native_process_ancestor(self):
        pid = os.getpid()
        core, parent_sock = "a" * 32, str(Path(self.tmp.name) / "fixture.sock")
        terminal = {"address": "t9", "pid": pid, "created_ms": 4500, "state": "live"}
        conn = object()
        with patch.dict(os.environ, {"HC_TERMINAL_ID": "t9", "HC_TERMINAL_SOCKET": parent_sock}, clear=True), \
                patch.object(hos, "authenticated_herdr_connection", return_value=contextlib.nullcontext((conn, 30))) as opened, \
                patch.object(hos, "herdr_source_core", return_value=core) as source, \
                patch.object(hos, "herdr_status_call", return_value=terminal) as request, \
                patch.object(hos.sp, "Popen", return_value=SimpleNamespace(pid=pid)):
            hos.start_foreground("foreground", "reviewer", "gpu", Path(self.tmp.name), ["worker"], {})
        pin = hos.load_record("foreground")["foreground_terminal"]
        opened.assert_called_once_with(5, path=parent_sock)
        source.assert_called_once_with(conn, 30)
        request.assert_called_once_with(conn, "terminal.get", {"terminal": "t9"}, 30, request_id=2)
        self.assertEqual(pin, {"core": core, "terminal": "t9", "pid": pid, "created_ms": 4500,
                               "start": hos.proc_start(pid, live=True)})

    def interactive_record(self, *, pinned=True):
        rec = {"name": "impl-3", "role": "implementer", "backend": "gpu", "worktree": "/x", "state": "running",
               "created": 1.0, "steers": 0, "pid": 101, "start": "401", "session": None, "log": "/x", "interactive": True}
        if pinned:
            rec["foreground_terminal"] = {"core": "a" * 32, "terminal": "t9", "pid": 100, "created_ms": 4500, "start": "400"}
        hos.save_record(rec)
        return rec

    def test_steer_and_cancel_use_attested_native_connection_for_interactive_agents(self):
        rec = self.interactive_record()
        conn, target = object(), {"terminal": "t9"}
        live = {"address": "t9", "pid": 100, "created_ms": 4500, "state": "live"}
        exited = {**live, "state": "finished", "reason": "killed"}
        with patch.dict(os.environ, {}, clear=True), patch.object(hos, "hc") as cli, \
                patch.object(hos, "authenticated_herdr_connection", return_value=contextlib.nullcontext((conn, 30))), \
                patch.object(hos, "herdr_source_core", return_value="a" * 32) as source, \
                patch.object(hos, "herdr_status_call", side_effect=[live, {"turn": 0}, live, exited, exited]) as request, \
                patch.object(hos, "proc_start", side_effect=["401", "401", None, None]), \
                patch.object(hos, "foreground_ancestry", return_value=True) as ancestry:
            hos.steer(argparse.Namespace(name=rec["name"], text="keep the API"))
            hos.cancel(argparse.Namespace(name=rec["name"]))
        self.assertEqual([call.args[:3] for call in request.call_args_list], [
            (conn, "terminal.get", target), (conn, "terminal.send", dict(target, text="keep the API")),
            (conn, "terminal.get", target), (conn, "terminal.kill", target), (conn, "terminal.get", target),
        ])
        self.assertEqual([call.args for call in source.call_args_list], [(conn, 30), (conn, 30)])
        self.assertEqual([call.args for call in ancestry.call_args_list], [(101, 100, "400"), (101, 100, "400")])
        cli.assert_not_called()
        saved = hos.load_record(rec["name"])
        self.assertEqual((saved["state"], saved["steers"]), ("cancelled", 1))

    def test_unpinned_foreground_assignments_never_use_display_names_to_mutate(self):
        rec = self.interactive_record(pinned=False)
        with patch.object(hos, "authenticated_herdr_connection") as opened, patch.object(hos, "hc") as cli:
            with self.assertRaisesRegex(RuntimeError, "no verified Herdr terminal"):
                hos.steer(argparse.Namespace(name=rec["name"], text="do not send"))
            with self.assertRaisesRegex(RuntimeError, "no verified Herdr terminal"):
                hos.cancel(argparse.Namespace(name=rec["name"]))
        opened.assert_not_called()
        cli.assert_not_called()
        self.assertEqual(hos.load_record(rec["name"]), rec)

    def test_wrong_core_or_stale_interactive_process_is_refused_before_mutation(self):
        rec = self.interactive_record()
        live = {"address": "t9", "pid": 100, "created_ms": 4500, "state": "live"}
        for core, row, ancestry, reads in (("b" * 32, live, True, 0), ("a" * 32, None, True, 1),
                                           ("a" * 32, dict(live, created_ms=4501), True, 1),
                                           ("a" * 32, dict(live, pid=102), True, 1), ("a" * 32, live, False, 1)):
            with self.subTest(core=core, row=row, ancestry=ancestry), \
                    patch.object(hos, "authenticated_herdr_connection", return_value=contextlib.nullcontext((object(), 30))), \
                    patch.object(hos, "herdr_source_core", return_value=core), \
                    patch.object(hos, "herdr_status_call", return_value=row) as request, \
                    patch.object(hos, "proc_start", return_value="401"), \
                    patch.object(hos, "foreground_ancestry", return_value=ancestry), patch.object(hos, "hc") as cli:
                with self.assertRaises(RuntimeError):
                    hos.cancel(argparse.Namespace(name=rec["name"]))
                self.assertEqual([call.args[1] for call in request.call_args_list], ["terminal.get"] * reads)
                cli.assert_not_called()
                self.assertEqual(hos.load_record(rec["name"]), rec)

    def test_interactive_mutation_requires_a_submission_receipt_or_verified_exit(self):
        rec = self.interactive_record()
        live = {"address": "t9", "pid": 100, "created_ms": 4500, "state": "live"}
        for text, responses, diagnostic in (("update", [live, {"turn": False}], "confirm the interactive Send"),
                                             (None, [live, None], "confirm the interactive Stop"),
                                             (None, [live, live, live], "verify exit")):
            with self.subTest(text=text, responses=responses), \
                    patch.object(hos, "authenticated_herdr_connection", return_value=contextlib.nullcontext((object(), 30))), \
                    patch.object(hos, "herdr_source_core", return_value="a" * 32), \
                    patch.object(hos, "herdr_status_call", side_effect=responses), \
                    patch.object(hos, "proc_start", return_value="401"), \
                    patch.object(hos, "foreground_ancestry", return_value=True):
                with self.assertRaisesRegex(RuntimeError, diagnostic):
                    if text is None:
                        hos.cancel(argparse.Namespace(name=rec["name"]))
                    else:
                        hos.steer(argparse.Namespace(name=rec["name"], text=text))
                self.assertEqual(hos.load_record(rec["name"]), rec)

    def test_interactive_stop_reconciles_exact_finished_terminal_without_another_kill(self):
        rec = self.interactive_record()
        conn = object()
        terminal = {"address": "t9", "pid": 100, "created_ms": 4500, "state": "finished", "reason": "holder_lost"}
        with patch.object(hos, "authenticated_herdr_connection", return_value=contextlib.nullcontext((conn, 30))), \
                patch.object(hos, "herdr_source_core", return_value="a" * 32), \
                patch.object(hos, "herdr_status_call", return_value=terminal) as request, \
                patch.object(hos, "proc_start", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "verify exit"):
                hos.cancel(argparse.Namespace(name=rec["name"]))
            self.assertEqual(hos.load_record(rec["name"]), rec)
            terminal["reason"] = "killed"
            hos.cancel(argparse.Namespace(name=rec["name"]))
        self.assertEqual([call.args[:3] for call in request.call_args_list], [(conn, "terminal.get", {"terminal": "t9"})] * 2)
        self.assertEqual(hos.load_record(rec["name"])["state"], "cancelled")

class ExitAndReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for name, value in (("STATE", root), ("ASSIGNMENTS", root / "assignments"), ("RESULTS", root / "results")):
            p = patch.object(hos, name, value); p.start(); self.addCleanup(p.stop)

    def test_one_local_agent_per_accelerator(self):
        import contextlib
        with contextlib.ExitStack() as other:
            hos.acquire(other, ["agent-gpu"])
            with self.assertRaises(hos.Busy):
                hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")   # headless workers respect the slot
            backend, _ = hos.worker_locks(other, "npu", "explorer")             # the other accelerator is independent
            self.assertEqual(backend, "npu")
            args = argparse.Namespace(dir=self.tmp.name, backend="gpu", role="implementer", name="a-1", npu_profile=None, opencode=None)
            with patch.object(hos, "require_opencode_v2", return_value="2.5.0"), patch.object(hos, "ensure_gateway"):
                with self.assertRaisesRegex(hos.Busy, "one per accelerator"):
                    hos.agent(args)

    def test_agents_lists_slots(self):
        import contextlib, io
        buf = io.StringIO()
        with contextlib.ExitStack() as other:
            hos.acquire(other, ["agent-npu"])
            with patch.object(hos, "hc_inventory", return_value={}), contextlib.redirect_stdout(buf):
                hos.agents(argparse.Namespace(json=True))
        self.assertEqual(json.loads(buf.getvalue())["agent_slots"], {"gpu": "free", "npu": "held"})

    def test_idle_watch_closes_only_after_work_and_the_full_grace(self):
        t = {"now": 0.0}
        seq = iter(["idle", "idle", "working", "idle", "idle", "idle", "idle"])
        closed = []
        def probe(_):
            return next(seq)
        class Stop:
            def is_set(self): return False
            def wait(self, s): t["now"] += 100.0   # each poll advances 100 s
        self.assertTrue(hos.idle_watch("gpu", 250, Stop(), lambda: closed.append(t["now"]), probe=probe, clock=lambda: t["now"]))
        # idle at 0/100 (never worked: no close), working at 200, idle since 300 -> closes once 250 s passed (at 600)
        self.assertEqual(closed, [600.0])

    def test_idle_watch_never_closes_an_agent_that_did_no_work(self):
        t = {"now": 0.0}
        n = {"polls": 0}
        class Stop:
            def is_set(self): return n["polls"] >= 50
            def wait(self, s): n["polls"] += 1; t["now"] += 100.0
        closed = []
        self.assertFalse(hos.idle_watch("gpu", 250, Stop(), lambda: closed.append(1), probe=lambda _: "idle", clock=lambda: t["now"]))
        self.assertEqual(closed, [])

    def run_closed_agent(self, text="final answer", replacement=None):
        import io, contextlib
        removed = []
        test = self
        class FakeChild:
            pid = os.getpid()
            def __init__(self, argv, **k): self.event = threading.Event(); self.terminated = False; self.args = argv
            def __enter__(self): return self
            def __exit__(self, exc_type, exc_val, exc_tb): pass
            def communicate(self, input=None, timeout=None):
                return (b"", b"")
            def poll(self): return -15 if self.terminated else None
            def kill(self): pass
            def terminate(self): self.terminated = True; self.event.set()
            def wait(self): self.event.wait(5); return -15
        def fake_watch(backend, seconds, stop, on_close, **kw):
            on_close(); return True
        def capture(*_):
            if replacement is not None:
                with hos.assignment_operator(replacement["name"]):
                    self.assertEqual(hos.load_record(replacement["name"])["state"], "done")
                    hos.save_record(replacement)
            return "ses_abc", text
        args = argparse.Namespace(dir=self.tmp.name, backend="npu", role="explorer", name="exp-1", npu_profile=None,
                                  opencode=None, exit_after_idle=300)
        out = io.StringIO()
        with patch.object(hos, "require_opencode_v2", return_value="2.5.0"), patch.object(hos, "ensure_gateway"), \
             patch.object(hos.sp, "Popen", FakeChild), patch.object(hos, "idle_watch", fake_watch), \
             patch.object(hos, "capture_result", side_effect=capture), \
             patch.object(hos, "schedule_terminal_removal", side_effect=lambda d: removed.append(d) or True), \
             contextlib.redirect_stdout(out):
            code = hos.agent(args)
        return code, out.getvalue(), removed

    def test_idle_close_saves_result_and_removes_terminal(self):
        code, out, removed = self.run_closed_agent()
        self.assertEqual(code, 0)
        rec = hos.load_record("exp-1")
        self.assertEqual((rec["state"], rec["closed"], rec["session"]), ("done", "idle", "ses_abc"))
        self.assertIn("hos result exp-1", out); self.assertIn("opencode -s ses_abc", out); self.assertIn("final answer", out)
        self.assertEqual(removed, [60])
        self.assertEqual(hos.lease_status("agent-npu"), "free")  # slot released with the terminal

    def test_idle_result_cannot_overwrite_replacement_pi_incarnation(self):
        replacement = {"name": "exp-1", "state": "starting", "harness": "pi", "backend": "gpu",
                       "pi_job_id": "a" * 32}
        _, out, removed = self.run_closed_agent(replacement=replacement)
        self.assertEqual(hos.load_record("exp-1"), replacement)
        self.assertFalse((hos.RESULTS / "exp-1.md").exists())
        self.assertNotIn("hos result exp-1", out)
        self.assertEqual(removed, [])

    def test_capture_result_picks_last_assistant_text(self):
        export = {"messages": [{"type": "user", "text": "task"},
                               {"type": "assistant", "content": [{"type": "reasoning", "text": "hmm"}, {"type": "text", "text": "first"}]},
                               {"type": "idle"},
                               {"type": "assistant", "content": [{"type": "text", "text": "the final report"}]}]}
        calls = []
        def run(argv, **k):
            calls.append(argv[1:3])
            class R: pass
            r = R(); r.stdout = "ses_zzz\ttitle\ttime\n" if argv[2] == "list" else json.dumps(export)
            return r
        with patch.object(hos.sp, "run", side_effect=run):
            sid, text = hos.capture_result("opencode", self.tmp.name, "exp-2")
        self.assertEqual((sid, text), ("ses_zzz", "the final report"))
        self.assertEqual((hos.RESULTS / "exp-2.md").read_text(), "the final report\n")
        self.assertEqual(calls, [["session", "list"], ["session", "export"]])
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            hos.result(argparse.Namespace(name="exp-2"))
        self.assertEqual(buf.getvalue(), "the final report\n")
        with self.assertRaises(ValueError):
            hos.result(argparse.Namespace(name="nobody"))

    def test_hos_report_messages_only_the_parent(self):
        calls = []
        def fake_hc(*a, **k):
            calls.append(a)
            class R: stdout = json.dumps({"parent": "t3", "name": "impl-1"})
            return R
        with patch.dict(os.environ, {"HC_TERMINAL_ID": "t9",
                                     "HOS_SUPERVISOR_STATE_DIR": str(Path(self.tmp.name) / "sup")}), \
             patch.object(hos, "hc", side_effect=fake_hc):
            hos.report(argparse.Namespace(text=["all", "done:", "3", "files"]))
        self.assertEqual(calls, [("get", "t9", "--json"), ("send", "t3", "[impl-1] all done: 3 files")])
        self.assertTrue((Path(self.tmp.name) / "sup" / "supervisor.db").exists())  # durable copy stored first

    def test_scoped_report_rechecks_owner_after_readback_even_after_lost_reply(self):
        root = Path(self.tmp.name)
        text = "approved synthetic report"
        request = dict(project="fixture", action_id="action", holder="codex:fixture", generation=2,
                       name="explorer", core="a" * 32, cwd=str(root), git_common_dir=str(root / ".git"),
                       expected_head="b" * 40, role="explorer", task="fixture", mode="native-npu-report",
                       opencode="/opt/opencode", profile="light")
        for lost_reply in (False, True):
            for stale_owner in (False, True):
                with self.subTest(lost_reply=lost_reply, stale_owner=stale_owner):
                    generation = [request["generation"]]
                    committed = {}

                    def controller(_request, operation, *args):
                        if operation == "report":
                            self.assertIn("--native-provenance", args)
                            report_id = args[args.index("--id") + 1]
                            committed.update(project="fixture", action_id="action", report_id=report_id,
                                             reference="a" * 32 + ":t2", holder="codex:fixture", generation=2,
                                             worker="explorer", target="worktree:" + "a" * 32 + ":"
                                             + hos.hashlib.sha256(os.fsencode(root)).hexdigest(),
                                             payload_sha256=hos.managed_worker_payload_digest(request),
                                             report_sha256=hos.hashlib.sha256(text.encode()).hexdigest())
                            if lost_reply:
                                raise RuntimeError("lost commit reply")
                            return {"id": report_id, "duplicate": False}
                        self.assertEqual((operation, *args), ("native-report-source", committed["report_id"]))
                        if stale_owner:
                            generation[0] += 1
                        return committed

                    def verify(_request, _root, *, applied):
                        self.assertTrue(applied)
                        if generation[0] != request["generation"]:
                            raise RuntimeError("stale owner")

                    with patch.dict(os.environ, {"HC_TERMINAL_ID": "t2"}), \
                            patch.object(hos, "managed_controller", side_effect=controller), \
                            patch.object(hos, "verify_managed_worker", side_effect=verify) as native:
                        if stale_owner:
                            with self.assertRaisesRegex(RuntimeError, "stale owner"):
                                hos.publish_native_worker_report(request, root, text, "retry")
                        else:
                            self.assertEqual(hos.publish_native_worker_report(request, root, text, "retry"),
                                             committed["report_id"])
                        self.assertEqual(native.call_count, 2)

    def test_hos_report_errors(self):
        def no_parent(*a, **k):
            class R: stdout = json.dumps({"name": "x"})
            return R
        import contextlib, io
        sup = str(Path(self.tmp.name) / "sup")
        with patch.dict(os.environ, {"HC_TERMINAL_ID": "t9", "HOS_SUPERVISOR_STATE_DIR": sup}), \
             patch.object(hos, "hc", side_effect=no_parent):
            # no parent: the durable copy is stored FIRST, so the report still succeeds
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                hos.report(argparse.Namespace(text=["hi"]))
            self.assertRegex(buf.getvalue(), r"^stored report [0-9a-f]{32}; no parent terminal$")
            with self.assertRaises(ValueError):
                hos.report(argparse.Namespace(text=["   "]))
            with self.assertRaises(ValueError):
                hos.report(argparse.Namespace(text=["x" * 5000]))
        blocker = Path(self.tmp.name) / "not-a-dir"; blocker.write_text("x")  # store down: makedirs fails
        with patch.dict(os.environ, {"HOS_SUPERVISOR_STATE_DIR": str(blocker)}):
            os.environ.pop("HC_TERMINAL_ID", None)
            with self.assertRaisesRegex(RuntimeError, "hc terminal"):
                hos.report(argparse.Namespace(text=["hi"]))

    def test_terminal_removal_is_scheduled_only_inside_a_terminal(self):
        with patch.dict(os.environ, {"HC_TERMINAL_ID": "t9", "HOS_HC": "hc"}), patch.object(hos.sp, "Popen") as popen:
            self.assertTrue(hos.schedule_terminal_removal(60))
        argv = popen.call_args.args[0]
        self.assertEqual(argv[-3:], ["60", "hc", "t9"])
        with patch.dict(os.environ, {}, clear=False), patch.object(hos.sp, "Popen") as popen:
            os.environ.pop("HC_TERMINAL_ID", None)
            self.assertFalse(hos.schedule_terminal_removal(60)); popen.assert_not_called()

class Status(unittest.TestCase):
    def test_osc_sequence(self):
        self.assertEqual(hos.osc_status("working"), b"\x1b]7501;state=working:app=hos\x1b\\")

    def test_loop_reports_changes_only_and_clears(self):
        out, stop = [], threading.Event()
        states = iter(["idle", "idle", "working", "working"])
        def probe(_):
            try:
                return next(states)
            except StopIteration:
                stop.set(); return "working"
        hos.status_loop("gpu", stop, out.append, interval=0, probe=probe)
        self.assertEqual(out, [hos.osc_status(s) for s in ("idle", "working", "clear")])

    def test_unreachable_gateway_is_idle(self):
        with patch.object(hos, "GATEWAY_PORTS", {"gpu": 1}):
            self.assertEqual(hos.lane_state("gpu", timeout=0.2), "idle")

if __name__ == "__main__":
    unittest.main()
