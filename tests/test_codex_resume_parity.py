"""CPU checks for Codex fixed resume hooks and scoped tool annotations."""

import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from test_local_handover_access import load


class CodexResumeParity(unittest.TestCase):
    def test_codex_override_is_stable_across_private_launches(self):
        hook = load("hos-cloud-session-hook")
        with tempfile.TemporaryDirectory() as temp:
            worktree = Path(temp)
            manifest = {"provider": "codex", "worktree": worktree}
            with patch.object(hook.Path, "cwd", return_value=worktree):
                declaration, = hook.codex_settings(manifest, resume=True)
            matcher, = tomllib.loads(declaration)["hooks"]["SessionStart"]
            self.assertEqual(matcher["matcher"], "resume")
            command, = matcher["hooks"]
            self.assertEqual(shlex.split(command["command"]),
                             [sys.executable, "-I", "-B", str(hook.HERE / "hos-cloud-session-hook"),
                              "--codex-resume-manifest-env"])
            self.assertNotIn(str(worktree), declaration)
        with patch.dict(os.environ, {}, clear=True), patch.object(hook, "resume_attestation") as attest, \
                contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(hook.main(["--codex-resume-manifest-env"]), 0)
        self.assertEqual(stdout.getvalue(), "")
        attest.assert_not_called()

    def test_codex_hook_rejects_claude_and_private_manifest_mode_mismatch(self):
        hook = load("hos-cloud-session-hook")
        with tempfile.TemporaryDirectory() as temp:
            worktree = Path(temp)
            path = worktree / "launch.json"
            manifest = {"project": "fixture", "holder": "codex:private", "provider": "codex", "generation": 3,
                        "state_dir": str(worktree), "worktree": str(worktree), "attempt": "a" * 32,
                        "checkpoint_sequence": 1, "nonce": "b" * 32, "session": "11111111-2222-4333-a444-555555555555",
                        "enrollment": "c" * 32, "revision": "d" * 40}
            for provider, file_mode, expected in (("codex", 0o600, 0), ("claude", 0o600, 1), ("codex", 0o644, 1)):
                with self.subTest(provider=provider, file_mode=file_mode):
                    path.write_text(json.dumps(dict(manifest, provider=provider, holder=f"{provider}:private")))
                    path.chmod(file_mode)
                    with patch.object(hook.Path, "cwd", return_value=worktree), contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(hook.main(["--resume-manifest", str(path), "--codex-resume-settings"]), expected)
            self.assertFalse((worktree / "resume-attestation.json").exists())

    def test_annotations_are_limited_to_scoped_resume_reads_and_provider_is_checked(self):
        mcp = load("hos-mcp")
        scope = {"HOS_SUPERVISOR_PROJECT": "fixture", "HOS_SUPERVISOR_ID": "codex:review", "HOS_SUPERVISOR_GEN": "3"}
        resume = {"HOS_MCP_CLOUD_RESUME_NONCE": "1" * 32, "HOS_MCP_CLOUD_RESUME_MANIFEST": "/private/manifest.json"}
        request = {"id": 1, "method": "tools/list"}
        with patch.dict(os.environ, dict(scope, **resume), clear=True):
            self.assertEqual(mcp.resume_environment()[1]["provider"], "codex")
            tools = {tool["name"]: tool for tool in mcp.handle(request)["tools"]}
            self.assertEqual(set(tools), {"hos_handover", "hos_inbox", "hos_ack"})
            for name in ("hos_handover", "hos_inbox"):
                self.assertEqual(tools[name]["annotations"], {"readOnlyHint": True, "idempotentHint": True,
                                                               "destructiveHint": False, "openWorldHint": False})
            self.assertNotIn("annotations", tools["hos_ack"])
        with patch.dict(os.environ, dict(scope, **resume, HOS_SUPERVISOR_ID="other:review"), clear=True):
            self.assertEqual(mcp.handle(request)["tools"], [])
        with patch.dict(os.environ, scope, clear=True):
            self.assertTrue(all("annotations" not in tool for tool in mcp.handle(request)["tools"]))
