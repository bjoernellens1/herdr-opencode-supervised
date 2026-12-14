"""Bound the approved native resume launch and exercise its session lease."""

from contextlib import redirect_stderr
import hashlib
import io
import json
from pathlib import Path
import os
import runpy
import stat
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
LAUNCH = runpy.run_path(str(ROOT / "scripts/hos-cloud-resume"))


class ResumeLauncherTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.state = Path(scratch.name).resolve()
        self.approved = {"project": "fixture", "holder": "claude:private", "provider": "claude", "generation": 3,
                         "checkpoint_sequence": 4, "attempt": "a" * 32, "original_generation": 1,
                         "session": "550e8400-e29b-41d4-a716-446655440000", "enrollment": "c" * 32,
                         "worktree": str(self.state), "revision": "b" * 40}
        self.env = {"HOS_SUPERVISOR_STATE_DIR": str(self.state), "HOS_HANDOVER_ARTIFACT_ROOT": str(self.state)}

    def test_operator_preflight_checks_the_actual_checkpoint_branch(self):
        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
                cwd=self.state, text=True, stderr=subprocess.PIPE).strip()

        git("init", "--initial-branch=approved", "--quiet")
        git("commit", "--allow-empty", "--message=fixture", "--quiet")
        revision = git("rev-parse", "HEAD")
        git("branch", "alias")
        approved = dict(self.approved, revision=revision)
        args = SimpleNamespace(project=approved["project"], holder=approved["holder"], generation=approved["generation"],
                               attempt=approved["attempt"], expect_sequence=approved["checkpoint_sequence"])
        preflight = LAUNCH["resume_preflight"]
        checkpoint = {"revision": revision, "branch": "refs/heads/approved"}
        verified = {"project": args.project, "owner": {"holder": args.holder, "generation": args.generation,
                                                         "state": "active"},
                    "handover": {"project": args.project, "checkpoint": checkpoint},
                    "verification": {"plan": {"status": "verified"}}}

        def check(*, switch_during_verification=False):
            def controller(*_args):
                if _args[1][2] == "cloud-session-resume-check":
                    return approved
                if switch_during_verification:
                    git("switch", "--quiet", "alias")
                return verified

            with patch.dict(preflight.__globals__, helper_json=controller):
                return preflight(args, self.env)

        self.assertEqual(check(), approved)
        with self.assertRaisesRegex(ValueError, "changed during handback verification"):
            check(switch_during_verification=True)
        with self.assertRaisesRegex(RuntimeError, "branch does not match"):
            check()
        git("switch", "--detach", "--quiet", revision)
        with self.assertRaisesRegex(RuntimeError, "branch does not match"):
            check()
        del checkpoint["branch"]
        self.assertEqual(check(), approved)

    def test_pi_flags_are_jointly_required_before_any_launch_work(self):
        main = LAUNCH["main"]
        common = ("--project", "fixture", "--holder", "codex:private", "--generation", "3",
                  "--attempt", "a" * 32, "--expect-sequence", "4", "--approve", "--artifact-root", str(self.state))
        switches = (("--pi-action", "chosen"), ("--pi-worktree", str(self.state)), ("--pi-package", str(self.state)))
        for omitted in range(len(switches)):
            partial = tuple(value for i, pair in enumerate(switches) if i != omitted for value in pair)
            with self.subTest(omitted=omitted), redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as result:
                    main([*common, *partial])
                self.assertEqual(result.exception.code, 2)
                self.assertIn("must be supplied together", stderr.getvalue())

    def test_native_npu_requires_complete_and_exclusive_operator_flags(self):
        main = LAUNCH["main"]
        common = ("--project", "fixture", "--holder", "claude:private", "--generation", "3",
                  "--attempt", "a" * 32, "--expect-sequence", "4", "--approve", "--artifact-root", str(self.state))
        pi = ("--pi-action", "other", "--pi-worktree", str(self.state), "--pi-package", str(self.state))
        npu = (("--npu-action", "chosen"), ("--npu-worktree", str(self.state)), ("--npu-opencode", "/opencode"))
        for omitted in range(len(npu) + 1):
            flags = tuple(value for i, pair in enumerate(npu) if i != omitted for value in pair)
            mixed = omitted == len(npu)
            with self.subTest(omitted=omitted), redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as result:
                    main([*common, *flags, *(pi if mixed else ())])
                self.assertEqual(result.exception.code, 2)
                self.assertIn("each resume can enable one worker route" if mixed else "must be supplied together",
                              stderr.getvalue())

    def test_pi_checkout_pin_is_the_exact_current_registered_linked_checkout(self):
        def git(root, *args):
            return subprocess.check_output(
                ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
                text=True, stderr=subprocess.PIPE, timeout=5).strip()

        checkout, worker, package, foreign, fake = (self.state / name for name in
                                                    ("approved", "worker", "pi-package", "foreign", "unregistered"))
        for path in (checkout, package, foreign, fake):
            path.mkdir()
        for path in (checkout, foreign):
            git(path, "init", "--quiet")
            git(path, "commit", "--allow-empty", "--message=fixture", "--quiet")
        git(checkout, "worktree", "add", "--detach", "--quiet", str(worker))
        git(worker, "commit", "--allow-empty", "--message=different-worker-head", "--quiet")
        head = git(worker, "rev-parse", "HEAD")
        (fake / ".git").write_bytes((worker / ".git").read_bytes())
        approved = dict(self.approved, worktree=str(checkout), revision=git(checkout, "rev-parse", "HEAD"))
        self.assertNotEqual(head, approved["revision"])
        pin = LAUNCH["pin_pi_delegation"]
        identity = worker.stat()
        self.assertEqual(pin(approved, "chosen:pi-1", worker, package),
                         {"action_id": "chosen:pi-1", "worktree": str(worker), "package": str(package),
                          "expected_head": head, "worktree_identity": [identity.st_dev, identity.st_ino]})

        worker_link, package_link = self.state / "worker-link", self.state / "package-link"
        worker_link.symlink_to(worker)
        package_link.symlink_to(package)
        nested = worker / "package"
        nested.mkdir()
        foreign_worker = self.state / "foreign-worker"
        git(foreign, "worktree", "add", "--detach", "--quiet", str(foreign_worker))
        for bad_action, bad_worker, bad_package in (
                ("bad action", worker, package), ("chosen", checkout, package), ("chosen", fake, package),
                ("chosen", worker_link, package), ("chosen", foreign_worker, package),
                ("chosen", worker, package_link), ("chosen", worker, nested), ("chosen", worker, self.state)):
            with self.subTest(action=bad_action, worktree=bad_worker, package=bad_package):
                with self.assertRaises(ValueError):
                    pin(approved, bad_action, bad_worker, bad_package)

    def test_only_one_launcher_holds_the_same_native_session(self):
        guard = LAUNCH["session_guard"]
        session = self.approved["session"]
        with guard(self.state, session):
            with self.assertRaisesRegex(RuntimeError, "already resuming"), guard(self.state, session):
                self.fail("second launch acquired the session lock")
            with guard(self.state, "other-session"):
                pass
        with guard(self.state, session):
            pass

    def test_one_shot_requires_headless_prompt_explicit_executable_and_no_delegation(self):
        main = LAUNCH["main"]
        common = ("--project", "fixture", "--holder", "claude:private", "--generation", "3",
                  "--attempt", "a" * 32, "--expect-sequence", "4", "--approve", "--artifact-root", str(self.state),
                  "--once")
        npu = ("--npu-action", "other", "--npu-worktree", str(self.state), "--npu-opencode", "/opencode")
        pi = ("--pi-action", "other", "--pi-worktree", str(self.state), "--pi-package", str(self.state))
        for extra in (("--prompt", "Review"), ("--claude", "/cli"), ("--claude", "relative", "--prompt", "Review"),
                      ("--claude", "/cli", "--prompt", "  "), ("--claude", "/cli", "--prompt", "Review", *pi),
                      ("--claude", "/cli", "--prompt", "Review", *npu)):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as result:
                    main([*common, *extra])
                self.assertEqual(result.exception.code, 2)
                self.assertIn("--once requires", stderr.getvalue())

    def test_one_shot_checks_native_profile_and_reserves_before_effect(self):
        main = LAUNCH["main"]
        executable = self.state / "claude"
        executable.write_text("private CLI fixture")
        executable.chmod(0o700)
        common = ("--project", "fixture", "--holder", "claude:private", "--generation", "3",
                  "--attempt", "a" * 32, "--expect-sequence", "4", "--approve", "--artifact-root", str(self.state),
                  "--claude", str(executable), "--model", "fixture", "--once")
        reservation = self.state / "reserved"
        events, digests = [], []
        valid = False

        def preflight(*_args):
            events.append("preflight")
            return self.approved

        def helper(program, argv, env, **_kwargs):
            if program == "hos-cloud-session-hook":
                events.append("profile")
                if not valid:
                    raise ValueError("unapproved profile fixture")
                return {"hooks": {}}
            events.append("reserve")
            self.assertEqual(argv[2], "cloud-session-resume-reserve")
            self.assertNotIn("Private prompt", argv)
            with self.assertRaisesRegex(RuntimeError, "already resuming"), \
                    LAUNCH["session_guard"](self.state, self.approved["session"]):
                self.fail("reservation was written outside the native session guard")
            approval, digest = argv[-3], argv[-1]
            digests.append(digest)
            if reservation.exists():
                raise RuntimeError("already reserved")
            reservation.write_text(digest)
            return dict(self.approved, approval_sha256=approval, launch_sha256=digest)

        def run(command, **_kwargs):
            if command[-1] == "--version":
                events.append("version")
                return SimpleNamespace(returncode=0, stdout=LAUNCH["CLAUDE_VERSION"])
            events.append("native")
            self.assertTrue(reservation.exists())
            self.assertEqual(command[-1], "Private prompt")
            return SimpleNamespace(returncode=75)

        with patch.dict(os.environ, self.env, clear=True), patch.dict(main.__globals__, resume_preflight=preflight,
                                                                      helper_json=helper), \
                patch.object(main.__globals__["subprocess"], "run", side_effect=run):
            with redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(main([*common, "--prompt", "Private prompt"]), 1)
            self.assertFalse(reservation.exists())
            self.assertIn("unapproved profile", stderr.getvalue())
            self.assertEqual(events, ["preflight", "version", "profile"])
            events.clear()
            valid = True
            with redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(main([*common, "--prompt", "Private prompt"]), 75)
            self.assertIn("No automatic retry", stderr.getvalue())
            self.assertEqual(events, ["preflight", "version", "profile", "preflight", "reserve", "native"])
            events.clear()
            for prompt in ("Private prompt", "Changed prompt"):
                with redirect_stderr(io.StringIO()) as stderr:
                    self.assertEqual(main([*common, "--prompt", prompt]), 1)
                self.assertIn("reservation was refused", stderr.getvalue())
            self.assertNotIn("native", events)
            self.assertEqual(digests[0], digests[1])
            self.assertNotEqual(digests[0], digests[2])

    def test_one_shot_codex_binds_and_rechecks_profile_and_hook(self):
        launch = LAUNCH["launch"]
        executable = self.state / "codex"
        executable.write_text("private CLI fixture")
        executable.chmod(0o700)
        config = self.state / "config.toml"
        self.assertEqual(LAUNCH["codex_user_config_pin"]({"CODEX_HOME": str(self.state)}), (str(config), None))
        config.write_text("")
        args = SimpleNamespace(project="fixture", holder="codex:private", generation=3, attempt="a" * 32,
                               expect_sequence=4, model="fixture", prompt="Review once")
        approved = dict(self.approved, holder=args.holder, provider="codex")
        env = dict(self.env, CODEX_HOME=str(self.state))
        identity = LAUNCH["executable_identity"](executable)
        file_pin = (1, 2, b"a" * 32)
        hook_scope = ("scope", "sha256:fixture", self.state / "hooks.json", file_pin, file_pin)
        events, digests = [], []

        def reserve(_program, argv, _env):
            events.append("reserved")
            digests.append(argv[-1])
            self.assertNotIn("fixture-model-policy", " ".join(argv))
            if change == "config":
                config.write_text("fixture-model-policy=2")
            return dict(approved, approval_sha256=argv[-3], launch_sha256=argv[-1])

        def native(*_args, **_kwargs):
            events.append("native")
            return SimpleNamespace(returncode=75)

        def hook(*_args):
            events.append("hook")
            return (*hook_scope[:-1], (1, 2, b"b" * 32)) if change == "hook" else hook_scope

        def command(*_args):
            if change == "preflight":
                config.write_text("fixture-model-policy=1")
            return [executable, "exec", "resume", args.prompt], env, None, hook_scope

        callbacks = {"helper_json": reserve, "resume_preflight": lambda *_args: approved, "codex_command": command,
                     "codex_hook_scope": hook}
        with patch.dict(launch.__globals__, callbacks), patch.object(launch.__globals__["subprocess"], "run", native), \
                LAUNCH["session_guard"](self.state, approved["session"], "codex") as fd:
            change = "preflight"
            with self.assertRaisesRegex(ValueError, "changed during launch verification"):
                launch(args, approved, executable, env, fd, once_identity=identity)
            self.assertEqual(events, [])
            for change in ("config", "hook"):
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "changed after reserving"):
                    launch(args, approved, executable, env, fd, once_identity=identity)
            self.assertEqual(events, ["reserved", "hook", "reserved", "hook"])
            self.assertNotEqual(digests[0], digests[1])  # Same command under different profiles.
            change = None
            with redirect_stderr(io.StringIO()):
                self.assertEqual(launch(args, approved, executable, env, fd, once_identity=identity), 75)
            self.assertEqual(events[-3:], ["reserved", "hook", "native"])
            self.assertEqual(digests[1], digests[2])

    def test_watch_waits_for_exact_claim_and_aborts_if_withdrawn_before_debit(self):
        main = LAUNCH["main"]
        executable = self.state / "claude"
        executable.write_text("private CLI fixture")
        executable.chmod(0o700)
        args = ("--project", "fixture", "--holder", "claude:private", "--generation", "3",
                "--attempt", "a" * 32, "--expect-sequence", "4", "--approve", "--artifact-root", str(self.state),
                "--claude", str(executable), "--model", "fixture", "--watch-claim", "--watch-timeout", "10",
                "--poll-interval", "1", "--prompt", "Review once")

        def preflight(*_args, staged=False):
            events.append("staged-preflight" if staged else "claimed-preflight")
            return self.approved

        def helper(program, argv, _env, **_kwargs):
            if program == "hos-cloud-session-hook":
                return {"hooks": {}}
            action = argv[2].removeprefix("cloud-session-resume-")
            intent = argv[argv.index("--intent") + 1]
            events.append(action)
            if action == "arm":
                self.assertNotIn("Review once", " ".join(argv))
                with LAUNCH["session_guard"](self.state, self.approved["session"]):
                    pass
                return dict(self.approved, intent=intent, approval_sha256=argv[-3], launch_sha256=argv[-1], state="armed")
            if action == "watch-status":
                return {"intent": intent, "state": next(statuses)}
            if action == "withdraw":
                return {"intent": intent, "state": "withdrawn" if cancelled else "consumed"}
            self.assertEqual(action, "reserve")
            with self.assertRaisesRegex(RuntimeError, "already resuming"), \
                    LAUNCH["session_guard"](self.state, self.approved["session"]):
                self.fail("watched reservation was written outside the native session guard")
            if cancelled:
                raise RuntimeError("concurrent withdrawal won")
            return dict(self.approved, intent=intent, approval_sha256=argv[-3], launch_sha256=argv[-1])

        def run(command, **_kwargs):
            if command[-1] == "--version":
                return SimpleNamespace(returncode=0, stdout=LAUNCH["CLAUDE_VERSION"])
            events.append("native")
            self.assertEqual(command[-1], "Review once")
            return SimpleNamespace(returncode=75)

        with patch.dict(os.environ, self.env, clear=True), patch.dict(main.__globals__, resume_preflight=preflight,
                                                                      helper_json=helper), \
                patch.object(main.__globals__["subprocess"], "run", side_effect=run), \
                patch.object(main.__globals__["time"], "sleep"), redirect_stderr(io.StringIO()):
            events = []
            self.state.chmod(0o770)
            try:
                self.assertEqual(main(args), 1)
                self.assertEqual(events, [])
            finally:
                self.state.chmod(0o700)
            for cancelled, state in ((False, "claimed"), (True, "claimed"), (True, "withdrawn")):
                events = []
                statuses = iter(("staged", state))
                self.assertEqual(main(args), 1 if cancelled else 75)
                self.assertEqual(events[:4], ["staged-preflight", "arm", "watch-status", "watch-status"])
                following = ["claimed-preflight", "reserve"] if state == "claimed" else []
                self.assertEqual(events[4:], [*following, *(("native",) if not cancelled else ()), "withdraw"])

    def test_launch_passes_exact_scope_and_inherits_the_session_lock(self):
        with LAUNCH["session_guard"](self.state, self.approved["session"]) as guard_fd:
            pi = {"action_id": "chosen:pi-1", "worktree": "/private/linked", "package": "/private/pi",
                  "expected_head": "b" * 40, "worktree_identity": [10, 20]}
            for scope in (None, pi):
                for record_receipt in (True, False):
                    with self.subTest(pi=bool(scope), record_receipt=record_receipt):
                        self.check_launch(guard_fd, record_receipt, scope)

    def test_codex_uses_exact_session_and_preserves_native_approval_and_hook_configuration(self):
        build = LAUNCH["codex_command"]
        env = {"CODEX_HOME": str(self.state)}
        scope = {"HOS_MCP_CLOUD_RESUME_NONCE": "a" * 32}
        manifest = self.state / "manifest.json"
        config = ["-c", 'mcp_servers.hos.enabled=true']
        inspect = {"codex_expected_hook": lambda *args: "expected",
                   "codex_hook_scope": lambda *args: "sealed", "codex_scope": lambda *args: config}
        for prompt in (None, "--literal prompt"):
            with self.subTest(prompt=prompt), patch.dict(build.__globals__, inspect):
                command, selected_env, expected, hook = build(SimpleNamespace(model=None, prompt=prompt), Path("/codex"),
                                                               self.approved, self.state, env, scope, manifest)
                if prompt is None:
                    self.assertEqual(command[1:5], ["resume", "--no-daemon", "--cd", str(self.state)])
                    self.assertEqual(command[5:], [*config, "--", self.approved["session"]])
                else:
                    self.assertEqual(command[1:4], ["exec", "resume", "--json"])
                    self.assertEqual(command[4:], [*config, "--", self.approved["session"], prompt])
                self.assertEqual(selected_env, dict(env, **scope, HOS_CODEX_RESUME_MANIFEST=str(manifest)))
                self.assertEqual((expected, hook), ("expected", "sealed"))

    def test_codex_worker_pins_are_mcp_only_and_resolved_tools_and_env_must_match(self):
        for route in ("PI", "NPU"):
            with self.subTest(route=route):
                self.check_codex_worker_pins(route)

    def check_codex_worker_pins(self, route):
        build, scope = LAUNCH["codex_command"], LAUNCH["codex_scope"]
        expected_names = ["hos_handover", "hos_inbox", "hos_ack", "hos_spawn"]
        enable_key = f"HOS_MCP_CLOUD_RESUME_{route}"
        digest_key = f"{enable_key}_SHA256"
        pins = {enable_key: "1", digest_key: "b" * 64}
        manifest = self.state / "manifest.json"
        mcp_env = {"HOS_MCP_CLOUD_RESUME_NONCE": "a" * 32, **pins}
        observed = {}

        def expected_scope(executable, checkout, env, mcp):
            observed.update(mcp)
            self.assertEqual(mcp["enabled_tools"], expected_names)
            self.assertEqual(mcp["env"], pins)
            self.assertEqual(mcp["env_vars"], ["HOS_MCP_CLOUD_RESUME_NONCE"])
            self.assertFalse(pins.keys() & env.keys())
            return []

        hooks = {"codex_expected_hook": lambda *args: "expected",
                 "codex_hook_scope": lambda *args: "sealed", "codex_scope": expected_scope}
        with patch.dict(build.__globals__, hooks):
            build(SimpleNamespace(model=None, prompt=None), Path("/codex"), self.approved,
                  self.state, self.env, mcp_env, manifest)
        transport = {"type": "stdio", **{key: observed[key] for key in ("command", "args", "cwd", "env_vars")}}
        live = {"enabled": True, "enabled_tools": expected_names, "transport": dict(transport, env=pins)}

        def inspect(resolved, config):
            stdout = [SimpleNamespace(returncode=0, stdout=json.dumps(value).encode())
                      for value in ([{"name": "hos", "enabled": True}], resolved)]
            with patch.object(scope.__globals__["subprocess"], "run", side_effect=stdout):
                return scope(Path("/codex"), self.state, self.env, config)

        config = inspect(live, observed)
        self.assertIn(f'mcp_servers.hos.env.{enable_key}="1"', config)
        self.assertIn(f"mcp_servers.hos.env.{digest_key}={json.dumps(pins[digest_key])}", config)
        for invalid in (dict(live, enabled_tools=expected_names[:-1]),
                        dict(live, transport=dict(transport, env={})),
                        dict(live, transport=dict(transport, env=dict(pins, **{digest_key: "c" * 64}))),
                        dict(live, transport=dict(transport, env=dict(pins, HOS_HC="/unexpected")))):
            with self.assertRaisesRegex(ValueError, "exact scoped"):
                inspect(invalid, observed)

        default = dict(observed, enabled_tools=expected_names[:-1])
        del default["env"]
        default_live = dict(live, enabled_tools=expected_names[:-1], transport=transport)
        self.assertFalse(any("mcp_servers.hos.env." in arg for arg in inspect(default_live, default)))
        with self.assertRaisesRegex(ValueError, "exact scoped"):
            inspect(dict(default_live, transport=dict(transport, env=pins)), default)

    def test_codex_hook_has_to_stay_trusted_and_come_from_an_on_disk_source(self):
        scope = LAUNCH["codex_hook_scope"]
        source = self.state / "hooks.json"
        source.write_text("{}")
        expected = {"command": "fixed-command", "timeout": 3}
        native = {"key": "hook", "currentHash": "sha256:" + "a" * 64, "sourcePath": str(source),
                  "eventName": "sessionStart", "matcher": "resume", "command": "fixed-command",
                  "handlerType": "command", "timeoutSec": 3, "enabled": True, "source": "user",
                  "trustStatus": "trusted", "isManaged": False}

        def verify(configured):
            result = {"data": [{"cwd": str(self.state), "errors": [], "hooks": configured}]}
            with patch.dict(scope.__globals__, codex_inspect=lambda *args: result):
                return scope(Path("/codex"), self.state, self.env, expected)

        self.assertEqual(verify([native])[2], source)
        for changed in ({"trustStatus": "untrusted"}, {"trustStatus": "modified"}, {"source": "sessionFlags"},
                        {"enabled": False}, {"timeoutSec": 4}, {"async": True}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "prior native review"):
                verify([{**native, **changed}])
        with self.assertRaisesRegex(ValueError, "exactly one"):
            verify([native, native])

    def test_codex_hook_scope_drift_after_mcp_check_stops_launch(self):
        build = LAUNCH["codex_command"]
        scopes = iter(("original", "changed"))
        checks = {"codex_expected_hook": lambda *args: "expected", "codex_hook_scope": lambda *args: next(scopes),
                  "codex_scope": lambda *args: []}
        with patch.dict(build.__globals__, checks), self.assertRaisesRegex(ValueError, "scope changed"):
            build(SimpleNamespace(model=None, prompt=None), Path("/codex"), self.approved, self.state,
                  self.env, {}, self.state / "manifest.json")

    def check_launch(self, guard_fd, record_receipt, pi):
        launch = LAUNCH["launch"]
        captured = {}
        args = SimpleNamespace(model="fixture-model", prompt="fixture prompt")

        def native(command, *, cwd, env, pass_fds):
            self.assertEqual(cwd, self.state)
            self.assertEqual(env, self.env)
            self.assertEqual(pass_fds, (guard_fd,))
            self.assertEqual(command[command.index("--resume") + 1], self.approved["session"])
            self.assertEqual(command[command.index("--tools") + 1], "")
            allowed = ["mcp__hos__hos_handover", "mcp__hos__hos_inbox", "mcp__hos__hos_ack"]
            if pi is not None:
                allowed.append("mcp__hos__hos_spawn")
            self.assertEqual(command[command.index("--allowedTools") + 1].split(","), allowed)
            self.assertIn("--strict-mcp-config", command)
            self.assertEqual(command[-2:], ["--", args.prompt])
            mcp_path = command[command.index("--mcp-config") + 1]
            captured["directory"] = mcp_path.parent
            mcp, = json.loads(mcp_path.read_bytes())["mcpServers"].values()
            pins = mcp["env"]
            self.assertEqual((pins["HOS_SUPERVISOR_ID"], pins["HOS_SUPERVISOR_GEN"]), ("claude:private", "3"))
            manifest = Path(pins["HOS_MCP_CLOUD_RESUME_MANIFEST"])
            launch_data = json.loads(manifest.read_bytes())
            self.assertEqual(launch_data["nonce"], pins["HOS_MCP_CLOUD_RESUME_NONCE"])
            expected = dict(self.approved, nonce=launch_data["nonce"], state_dir=str(self.state))
            del expected["original_generation"]
            self.assertEqual(launch_data, expected)
            self.assertEqual((stat.S_IMODE(manifest.stat().st_mode), stat.S_IMODE(mcp_path.parent.stat().st_mode)),
                             (0o600, 0o700))
            sidecar = manifest.with_name("pi-delegation.json")
            if pi is None:
                self.assertNotIn("HOS_MCP_CLOUD_RESUME_PI", pins)
                self.assertNotIn("HOS_MCP_CLOUD_RESUME_PI_SHA256", pins)
                self.assertFalse(sidecar.exists())
            else:
                self.assertEqual(pins["HOS_MCP_CLOUD_RESUME_PI"], "1")
                self.assertEqual(stat.S_IMODE(sidecar.stat().st_mode), 0o600)
                raw = sidecar.read_bytes()
                self.assertEqual(json.loads(raw), dict(pi, nonce=launch_data["nonce"]))
                self.assertEqual(pins["HOS_MCP_CLOUD_RESUME_PI_SHA256"], hashlib.sha256(raw).hexdigest())
            if record_receipt:
                LAUNCH["private_json"](manifest.with_name("resume-attestation.json"),
                                       dict(self.approved, nonce=launch_data["nonce"]))
            return SimpleNamespace(returncode=0)

        with patch.dict(launch.__globals__, helper_json=lambda *_args, **_kwargs: {"hooks": {}}), \
                patch.object(launch.__globals__["subprocess"], "run", side_effect=native):
            # Neither ambient key can opt in or replace the digest of the bytes the launcher wrote.
            env = dict(self.env, HOS_MCP_CLOUD_RESUME_PI="1", HOS_MCP_CLOUD_RESUME_PI_SHA256="f" * 64)
            if record_receipt:
                self.assertEqual(launch(args, self.approved, Path("/claude"), env, guard_fd, pi=pi), 0)
            else:
                with self.assertRaisesRegex(RuntimeError, "without a launch attestation"):
                    launch(args, self.approved, Path("/claude"), env, guard_fd, pi=pi)
        self.assertFalse(captured["directory"].exists())
