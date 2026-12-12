"""Per-call attestation of the explicitly resumed Claude MCP connection."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_local_handover_access import load


class CloudResumeTools(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manifest_path = self.root / "manifest.json"
        self.receipt_path = self.root / "resume-attestation.json"
        self.nonce = "a" * 32
        self.revision = "b" * 40
        self.checkout = str(Path.cwd())
        self.env = {"HOS_SUPERVISOR_PROJECT": "fixture", "HOS_SUPERVISOR_ID": "claude:private",
                    "HOS_SUPERVISOR_GEN": "3", "HOS_SUPERVISOR_STATE_DIR": str(self.root / "state"),
                    "HOS_MCP_CLOUD_RESUME_NONCE": self.nonce, "HOS_MCP_CLOUD_RESUME_MANIFEST": str(self.manifest_path)}
        self.receipt = {"project": "fixture", "holder": "claude:private", "provider": "claude", "generation": 3,
                        "checkpoint_sequence": 4, "attempt": "1" * 32, "nonce": self.nonce,
                        "session": "550e8400-e29b-41d4-a716-446655440000", "enrollment": "2" * 32,
                        "worktree": self.checkout, "revision": self.revision, "original_generation": 1}
        self.handover = {"project": "fixture", "owner": {"holder": "claude:private", "generation": 3, "state": "active"},
                         "handover": {"project": "fixture", "checkpoint": {"revision": self.revision}},
                         "verification": {"plan": {"status": "verified"}, "evidence": {}}}
        manifest = {key: value for key, value in self.receipt.items() if key != "original_generation"}
        self.write(self.manifest_path, dict(manifest, state_dir=self.env["HOS_SUPERVISOR_STATE_DIR"]))
        self.mcp = load("hos-mcp")
        env_patch = patch.dict(os.environ, self.env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        git_patch = patch.object(self.mcp, "git_value", side_effect=self.git)
        git_patch.start()
        self.addCleanup(git_patch.stop)
        branch_patch = patch.object(self.mcp, "git_head_branch", return_value=None)
        self.branch = branch_patch.start()
        self.addCleanup(branch_patch.stop)

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value))
        path.chmod(0o600)

    def git(self, _root, *args):
        return self.checkout if args == ("--show-toplevel",) else self.revision

    def call(self, name, arguments):
        return self.mcp.handle({"id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})

    def test_branch_bound_checkpoint_refuses_changed_branch_in_resumed_tool(self):
        self.write(self.receipt_path, self.receipt)
        branch, alias = "refs/heads/approved", "refs/heads/alias"
        checkpoint = self.handover["handover"]["checkpoint"]
        checkpoint["branch"] = branch
        result = SimpleNamespace(returncode=0, stdout=json.dumps(self.handover))
        with patch.object(self.mcp, "supervisor", return_value=result):
            self.branch.side_effect = [alias]
            self.assertTrue(self.call("hos_handover", {"verify": True})["isError"])
            self.branch.side_effect = [branch, alias]
            self.assertTrue(self.call("hos_handover", {"verify": True})["isError"])
            self.branch.side_effect = [branch, branch]
            self.assertFalse(self.call("hos_handover", {"verify": True}).get("isError", False))

    def test_receipt_is_required_each_time_on_the_same_mcp_instance(self):
        tools = self.mcp.handle({"id": 1, "method": "tools/list"})["tools"]
        self.assertEqual({tool["name"] for tool in tools}, {"hos_handover", "hos_inbox", "hos_ack"})
        result = SimpleNamespace(returncode=0, stdout=json.dumps(self.handover))
        with patch.object(self.mcp, "supervisor", return_value=result) as supervisor:
            self.assertTrue(self.call("hos_inbox", {"unacked": True})["isError"])
            supervisor.assert_not_called()
            self.write(self.receipt_path, self.receipt)
            for name, args, suffix in (("hos_handover", {"verify": True}, ("handover-context", ())),
                                       ("hos_inbox", {"unacked": True}, ("inbox", ("--unacked",))),
                                       ("hos_ack", {"id": "--pending"}, ("ack", ("--", "--pending")))):
                with self.subTest(name=name):
                    reply = self.call(name, args)
                    self.assertFalse(reply["isError"], reply)
                    supervisor.assert_called_with("--project", "fixture", suffix[0], "--holder", "claude:private",
                                                  "--generation", "3", "--expect-sequence", "4", *suffix[1])
            self.receipt_path.unlink()
            self.assertTrue(self.call("hos_ack", {"id": "pending"})["isError"])
            self.assertEqual(supervisor.call_count, 3)

    def test_different_launch_session_checkout_or_file_permissions_are_fenced(self):
        with patch.object(self.mcp, "supervisor") as supervisor:
            for field, changed in (("nonce", "c" * 32), ("session", "other-session"), ("checkpoint_sequence", 5)):
                with self.subTest(field=field):
                    self.write(self.receipt_path, {**self.receipt, field: changed})
                    self.assertTrue(self.call("hos_handover", {"verify": True})["isError"])
            self.write(self.receipt_path, self.receipt)
            self.revision = "d" * 40
            self.assertTrue(self.call("hos_inbox", {})["isError"])
            self.revision = self.receipt["revision"]
            self.receipt_path.chmod(0o644)
            self.assertTrue(self.call("hos_ack", {"id": "pending"})["isError"])
            self.receipt_path.unlink()
            other = self.root / "other.json"
            self.write(other, self.receipt)
            self.receipt_path.symlink_to(other)
            self.assertTrue(self.call("hos_ack", {"id": "pending"})["isError"])
            self.receipt_path.unlink()
            os.link(other, self.receipt_path)
            self.assertTrue(self.call("hos_ack", {"id": "pending"})["isError"])
            supervisor.assert_not_called()

    def test_stale_controller_failure_and_unverified_checkpoint_return_no_data(self):
        self.write(self.receipt_path, self.receipt)
        with patch.object(self.mcp, "supervisor", return_value=SimpleNamespace(returncode=3, stdout="private")) as supervisor:
            self.assertTrue(self.call("hos_handover", {"verify": 1})["isError"])
            supervisor.assert_not_called()
            reply = self.call("hos_inbox", {})
            self.assertTrue(reply["isError"])
            self.assertNotIn("private", reply["content"][0]["text"])
            supervisor.return_value = SimpleNamespace(returncode=0, stdout=json.dumps({
                **self.handover, "verification": {"plan": {"status": "conflicting"}, "evidence": {}}}))
            reply = self.call("hos_handover", {"verify": True})
            self.assertTrue(reply["isError"])
            self.assertNotIn(self.revision, reply["content"][0]["text"])

    def test_invalid_explicit_resume_configuration_cannot_fall_back_to_normal_tools(self):
        with patch.dict(os.environ, {"HOS_MCP_CLOUD_RESUME_NONCE": ""}):
            self.assertEqual(self.mcp.active_tools(), {})
        with patch.dict(os.environ, {"HOS_MCP_LOCAL_SUPERVISOR": "1"}):
            self.assertEqual(self.mcp.active_tools(), {})
        with self.assertRaises(KeyError):
            self.call("hos_spawn", {})
