"""Bound the approved native resume launch and exercise its session lease."""

import json
from pathlib import Path
import runpy
import stat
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
