"""Bound the approved native resume launch and exercise its session lease."""

import json
from pathlib import Path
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

    def test_launch_passes_exact_scope_and_inherits_the_session_lock(self):
        with LAUNCH["session_guard"](self.state, self.approved["session"]) as guard_fd:
            for record_receipt in (True, False):
                with self.subTest(record_receipt=record_receipt):
                    self.check_launch(guard_fd, record_receipt)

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

    def check_launch(self, guard_fd, record_receipt):
        launch = LAUNCH["launch"]
        captured = {}
        args = SimpleNamespace(model="fixture-model", prompt="fixture prompt")

        def native(command, *, cwd, env, pass_fds):
            self.assertEqual(cwd, self.state)
            self.assertEqual(env, self.env)
            self.assertEqual(pass_fds, (guard_fd,))
            self.assertEqual(command[command.index("--resume") + 1], self.approved["session"])
            self.assertEqual(command[command.index("--tools") + 1], "")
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
            self.assertEqual((stat.S_IMODE(manifest.stat().st_mode), stat.S_IMODE(mcp_path.parent.stat().st_mode)),
                             (0o600, 0o700))
            if record_receipt:
                LAUNCH["private_json"](manifest.with_name("resume-attestation.json"),
                                       dict(self.approved, nonce=launch_data["nonce"]))
            return SimpleNamespace(returncode=0)

        with patch.dict(launch.__globals__, helper_json=lambda *_args, **_kwargs: {"hooks": {}}), \
                patch.object(launch.__globals__["subprocess"], "run", side_effect=native):
            if record_receipt:
                self.assertEqual(launch(args, self.approved, Path("/claude"), self.env, guard_fd), 0)
            else:
                with self.assertRaisesRegex(RuntimeError, "without a launch attestation"):
                    launch(args, self.approved, Path("/claude"), self.env, guard_fd)
        self.assertFalse(captured["directory"].exists())
