"""Per-call attestation of the explicitly resumed Claude MCP connection."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
from contextlib import chdir, nullcontext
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
        profile = self.root / "host.env"
        profile.write_text("HOS_WORKER_HARNESS_POLICY=mixed\n")
        self.env = {"HOS_SUPERVISOR_PROJECT": "fixture", "HOS_SUPERVISOR_ID": "claude:private",
                    "HOS_SUPERVISOR_GEN": "3", "HOS_SUPERVISOR_STATE_DIR": str(self.root / "state"),
                    "HOS_HOST_ENV": str(profile),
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
        self.native_git_value = self.mcp.git_value
        self.native_git_branch = self.mcp.git_head_branch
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

    def test_revision_only_handover_rechecks_real_head_after_controller_read(self):
        checkout = self.root / "repository"
        checkout.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(checkout), "-c", "user.name=HOS fixture", "-c",
                 "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=/dev/null", *args], text=True, timeout=5).strip()

        git("init", "--quiet", "--initial-branch=approved")
        git("commit", "--quiet", "--allow-empty", "-m", "Approved checkout")
        approved = git("rev-parse", "HEAD")
        git("commit", "--quiet", "--allow-empty", "-m", "Unapproved later revision")
        changed = git("rev-parse", "HEAD")
        git("switch", "--quiet", "--detach", approved)
        git("branch", "alias", approved)
        receipt = dict(self.receipt, worktree=str(checkout), revision=approved)
        manifest = {key: value for key, value in receipt.items() if key != "original_generation"}
        self.write(self.manifest_path, dict(manifest, state_dir=self.env["HOS_SUPERVISOR_STATE_DIR"]))
        self.write(self.receipt_path, receipt)
        checkpoint = self.handover["handover"]["checkpoint"]
        checkpoint.update(revision=approved, pending_decisions=[{"question": "private checkpoint marker"}])
        result = SimpleNamespace(returncode=0, stdout=json.dumps(self.handover))

        def move_checkout(*_):
            git("switch", "--quiet", "--detach", changed)
            return result

        with chdir(checkout), patch.object(self.mcp, "git_value", side_effect=self.native_git_value), \
                patch.object(self.mcp, "git_head_branch", side_effect=self.native_git_branch), \
                patch.object(self.mcp, "supervisor", side_effect=move_checkout) as controller:
            reply = self.call("hos_handover", {"verify": True})
            self.assertTrue(reply["isError"], reply)
            self.assertNotIn("private checkpoint marker", reply["content"][0]["text"])
            self.assertEqual(git("rev-parse", "HEAD"), changed)
            git("switch", "--quiet", "alias")
            controller.side_effect = None
            controller.return_value = result
            allowed = self.call("hos_handover", {"verify": True})
            self.assertFalse(allowed["isError"], allowed)
            self.assertEqual(json.loads(allowed["content"][0]["text"]), self.handover)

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

    def test_resumed_ack_distinguishes_lost_outcome_from_definite_rejection(self):
        self.write(self.receipt_path, self.receipt)
        uncertain = "Acknowledgment outcome is unknown. Retry hos_ack with the same report ID."
        fenced = "FENCED: Claude resume ownership or approved checkpoint check failed"
        cases = ((-9, uncertain), (1, uncertain), (3, fenced), (4, fenced))
        for status, expected in cases:
            with self.subTest(status=status), patch.object(self.mcp, "supervisor", return_value=SimpleNamespace(
                    returncode=status, stdout="", stderr="private controller diagnostic")):
                result = self.call("hos_ack", {"id": "pending"})
                self.assertTrue(result["isError"])
                self.assertEqual(result["content"][0]["text"], expected)
        with patch.object(self.mcp, "supervisor", side_effect=subprocess.TimeoutExpired("private command", 1)):
            result = self.call("hos_ack", {"id": "pending"})
        self.assertTrue(result["isError"])
        self.assertEqual(result["content"][0]["text"], uncertain)

    def pi_scope(self):
        worktree, package = self.root / "worker", self.root / "pi"
        worktree.mkdir()
        package.mkdir()
        info = worktree.stat()
        delegation = {"nonce": self.nonce, "action_id": "pi-assignment", "worktree": str(worktree),
                      "package": str(package), "expected_head": self.revision,
                      "worktree_identity": [info.st_dev, info.st_ino]}
        sidecar = self.root / "pi-delegation.json"
        self.write(sidecar, delegation)
        self.pi_env = {"HOS_MCP_CLOUD_RESUME_PI": "1",
                       "HOS_MCP_CLOUD_RESUME_PI_SHA256": hashlib.sha256(sidecar.read_bytes()).hexdigest()}
        args = {"action_id": delegation["action_id"], "role": "explorer", "name": "resumed-pi",
                "task": "Review the private fixture.", "expected_head": self.revision, "harness": "pi"}
        return delegation, args

    def test_resume_pi_tool_uses_exact_launch_scope_and_native_attestation(self):
        delegation, args = self.pi_scope()
        result = SimpleNamespace(returncode=0, stdout=json.dumps(self.handover))
        with patch.dict(os.environ, self.pi_env), \
                patch.object(self.mcp, "supervisor", return_value=result) as supervisor, \
                patch.object(self.mcp, "hc") as hc:
            tools = {item["name"]: item for item in self.mcp.handle({"id": 1, "method": "tools/list"})["tools"]}
            self.assertEqual(set(tools), {"hos_handover", "hos_inbox", "hos_ack", "hos_spawn"})
            self.assertEqual(tools["hos_spawn"]["inputSchema"]["properties"]["harness"]["enum"], ["pi"])
            self.assertTrue(self.call("hos_spawn", args)["isError"])
            supervisor.assert_not_called()
            self.write(self.receipt_path, self.receipt)
            for overrides in ({"action_id": "other"}, {"harness": "opencode"}, {"native_report": True},
                              {"expected_head": "c" * 40}):
                reply = self.call("hos_spawn", {**args, **overrides})
                self.assertTrue(reply["isError"], reply)
                self.assertIn("does not match the approved launch", reply["content"][0]["text"])
            self.write(self.root / "pi-delegation.json", {**delegation, "nonce": "0" * 32})
            self.assertTrue(self.call("hos_spawn", args)["isError"])
            hc.assert_not_called()
            self.assertTrue(all(call.args[2] == "handover-context" for call in supervisor.call_args_list))

    def test_resume_pi_rechecks_launch_mode_before_dispatching_worker_profile(self):
        delegation, args = self.pi_scope()
        self.write(self.receipt_path, self.receipt)
        core, terminal = "a" * 32, "t1"
        native_calls = []
        resolutions = []
        terminal_row = {"address": terminal, "parent": None}

        def native_call(_connection, method, params, _deadline, *, request_id):
            native_calls.append(method)
            if method == "terminal.run":
                request = json.loads(params["argv"][-1].removeprefix("--request="))
                self.assertEqual(request["mode"], "shared-gpu-q4-pi")
                self.assertEqual(request["pi"]["package"], delegation["package"])
                terminal_row.update({key: params[key] for key in ("name", "cwd", "labels", "argv")})
            return terminal_row

        def action(project, command, action_id, *parameters):
            if command == "action-reserve":
                return {"granted": True, "action": {
                    "id": action_id, "project": project, "holder": self.receipt["holder"], "generation": 3,
                    "kind": "spawn", "state": "reserved", "target": parameters[parameters.index("--target") + 1],
                    "payload_sha256": parameters[-1], "checkpoint_sequence": 4,
                }}
            self.assertEqual(command, "action-resolve")
            resolutions.append(parameters[parameters.index("--outcome") + 1])
            return {"state": resolutions[-1]}

        transport = {"worker_harness_policy": lambda: "pi-only", "herdr_status_call": native_call,
                     "authenticated_herdr_connection": lambda _: nullcontext((object(), 0)),
                     "herdr_source_core": lambda *_: core}
        result = SimpleNamespace(returncode=0, stdout=json.dumps(self.handover))
        with patch.dict(os.environ, self.pi_env), \
                patch.object(self.mcp, "supervisor", return_value=result), \
                patch.object(self.mcp, "scoped_worktree", return_value=(delegation["worktree"], "/git/common")), \
                patch.object(self.mcp, "native_core", return_value=core), \
                patch.object(self.mcp, "native_herdr_transport", return_value=transport), \
                patch.object(self.mcp, "project_action", side_effect=action):
            reply = self.call("hos_spawn", args)
        self.assertFalse(reply.get("isError"), reply)
        self.assertEqual(native_calls, ["terminal.run", "terminal.get"])
        self.assertEqual(resolutions, ["applied"])

    def test_resume_pi_scope_change_after_sequence_bound_reserve_resolves_absent(self):
        delegation, args = self.pi_scope()
        self.write(self.receipt_path, self.receipt)
        core = "b" * 32
        outcome = []

        def action(project, command, action_id, *parameters):
            self.assertEqual((project, action_id), ("fixture", args["action_id"]))
            if command == "action-resolve":
                outcome.append(parameters[-1])
                return {"state": "absent"}
            self.assertEqual(command, "action-reserve")
            self.assertEqual(parameters[parameters.index("--expect-sequence") + 1], "4")
            self.write(self.root / "pi-delegation.json", {**delegation, "action_id": "other"})
            return {"granted": True, "action": {
                "id": action_id, "project": project, "holder": self.receipt["holder"], "generation": 3,
                "kind": "spawn", "state": "reserved", "target": parameters[parameters.index("--target") + 1],
                "payload_sha256": parameters[-1], "checkpoint_sequence": 4,
            }}

        result = SimpleNamespace(returncode=0, stdout=json.dumps(self.handover))
        with patch.dict(os.environ, self.pi_env), \
                patch.object(self.mcp, "supervisor", return_value=result), \
                patch.object(self.mcp, "scoped_worktree", return_value=(delegation["worktree"], "/git/common")) as tree, \
                patch.object(self.mcp, "native_core", return_value=core), \
                patch.object(self.mcp, "project_action", side_effect=action), patch.object(self.mcp, "hc") as hc:
            reply = self.call("hos_spawn", args)
            self.assertTrue(reply["isError"], reply)
            self.assertEqual(outcome, ["absent"])
            tree.assert_called_with(Path(self.checkout), self.revision, configured=delegation["worktree"])
            hc.assert_not_called()

    def npu_scope(self):
        worktree, executable = self.root / "worker", self.root / "opencode"
        worktree.mkdir()
        executable.write_bytes(b"\x7fELF synthetic test header")
        executable.chmod(0o700)
        info = worktree.stat()
        delegation = {"nonce": self.nonce, "action_id": "npu-assignment", "worktree": str(worktree),
                      "opencode": str(executable), "expected_head": self.revision,
                      "worktree_identity": [info.st_dev, info.st_ino], "opencode_identity":
                      self.mcp.resume_npu_executable_identity(executable, Path(self.checkout), worktree)}
        sidecar = self.root / "npu-delegation.json"
        self.write(sidecar, delegation)
        env = {"HOS_MCP_CLOUD_RESUME_NPU": "1",
               "HOS_MCP_CLOUD_RESUME_NPU_SHA256": hashlib.sha256(sidecar.read_bytes()).hexdigest()}
        args = {"action_id": delegation["action_id"], "role": "explorer", "name": "resumed-npu",
                "task": "Review the private fixture.", "expected_head": self.revision, "native_report": True}
        return env, delegation, args

    def test_resumed_npu_offer_and_refusals_never_fall_back_to_other_launch_modes(self):
        env, _, args = self.npu_scope()
        result = SimpleNamespace(returncode=0, stdout=json.dumps(self.handover))
        with patch.dict(os.environ, env), patch.object(self.mcp, "supervisor", return_value=result) as supervisor, \
                patch.object(self.mcp, "hc") as hc:
            tools = {item["name"]: item for item in self.mcp.handle({"id": 1, "method": "tools/list"})["tools"]}
            self.assertEqual(set(tools), {"hos_handover", "hos_inbox", "hos_ack", "hos_spawn"})
            schema = tools["hos_spawn"]["inputSchema"]
            self.assertEqual(set(schema["properties"]), set(schema["required"]))
            self.assertEqual(set(schema["required"]), set(args))
            self.assertTrue(self.call("hos_spawn", args)["isError"])
            supervisor.assert_not_called()
            self.write(self.receipt_path, self.receipt)
            for overrides in ({"action_id": "other"}, {"role": "reviewer"}, {"harness": "pi"},
                              {"native_report": False}, {"expected_head": "c" * 40}):
                with self.subTest(overrides=overrides):
                    reply = self.call("hos_spawn", {**args, **overrides})
                    self.assertTrue(reply["isError"], reply)
                    self.assertIn("does not match the approved launch", reply["content"][0]["text"])
            with patch.dict(os.environ, {"HOS_MCP_CLOUD_RESUME_PI": "1", "HOS_MCP_CLOUD_RESUME_PI_SHA256": "0" * 64}):
                self.assertNotIn("hos_spawn", self.mcp.active_tools())
            hc.assert_not_called()
            self.assertTrue(all(call.args[2] == "handover-context" for call in supervisor.call_args_list))

    def test_resumed_npu_binary_replace_after_reserve_resolves_absent(self):
        env, delegation, args = self.npu_scope()
        self.write(self.receipt_path, self.receipt)
        outcome = []

        def action(project, command, action_id, *parameters):
            self.assertEqual((project, action_id), ("fixture", args["action_id"]))
            if command == "action-resolve":
                outcome.append(parameters[-1])
                return {"state": "absent"}
            self.assertEqual(command, "action-reserve")
            self.assertEqual(parameters[parameters.index("--expect-sequence") + 1], "4")
            replacement = self.root / "replacement"
            replacement.write_bytes(b"\x7fELF different fixture")
            replacement.chmod(0o700)
            os.replace(replacement, delegation["opencode"])
            return {"granted": True, "action": {
                "id": action_id, "project": project, "holder": self.receipt["holder"], "generation": 3,
                "kind": "spawn", "state": "reserved", "target": parameters[parameters.index("--target") + 1],
                "payload_sha256": parameters[-1], "checkpoint_sequence": 4,
            }}

        result = SimpleNamespace(returncode=0, stdout=json.dumps(self.handover))
        with patch.dict(os.environ, env), patch.object(self.mcp, "supervisor", return_value=result), \
                patch.object(self.mcp, "scoped_worktree", return_value=(delegation["worktree"], "/git/common")), \
                patch.object(self.mcp, "native_core", return_value="b" * 32), \
                patch.object(self.mcp, "project_action", side_effect=action), patch.object(self.mcp, "hc") as hc:
            reply = self.call("hos_spawn", args)
            self.assertTrue(reply["isError"], reply)
            self.assertEqual(outcome, ["absent"])
            hc.assert_not_called()
