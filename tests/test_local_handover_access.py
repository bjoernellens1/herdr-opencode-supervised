import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch


ROOT = Path(__file__).resolve().parents[1]
PROJECT, HOLDER, REVISION = "fixture-verified", "local-holder", "a" * 40
ENV = {"HOS_MCP_LOCAL_SUPERVISOR": "1", "HOS_SUPERVISOR_PROJECT": PROJECT,
       "HOS_SUPERVISOR_ID": HOLDER, "HOS_MCP_HANDOVER_ONLY": "1"}
ACTION = "hos-handover_hos_handover"


def load(name):
    loader = importlib.machinery.SourceFileLoader("handover_qualification_" + name, str(ROOT / "scripts" / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class LocalHandoverAccess(unittest.TestCase):
    def test_only_local_gateway_overlay_has_one_read_only_mcp_action(self):
        hos = load("hos")
        original = hos.load_base_agent("local-supervisor")["permissions"]
        local = hos.local_opencode_config("gpu", "local-supervisor", "hos-gpu/worker", gateway=True, env={})
        self.assertEqual(local["agents"]["hos-local-supervisor"]["permissions"],
                         [*original, {"action": ACTION, "resource": "*", "effect": "allow"}])
        self.assertEqual(set(local["mcp"]["servers"]), {"hos-handover"})
        server = local["mcp"]["servers"]["hos-handover"]
        self.assertFalse(server["codemode"])
        self.assertEqual(server["command"][-3], "HOS_MCP_HANDOVER_ONLY=1")
        self.assertEqual(server["command"][-1], str(ROOT / "scripts/hos-mcp"))
        for role, gateway in (("local-supervisor", False), ("reviewer", True)):
            with self.subTest(role=role, gateway=gateway):
                self.assertNotIn("mcp", hos.local_opencode_config("gpu", role, "hos-gpu/worker", gateway=gateway, env={}))

    def test_dedicated_mcp_scope_exports_only_verified_handover(self):
        mcp = load("hos-mcp")
        with patch.dict(mcp.os.environ, ENV, clear=True):
            self.assertEqual(set(mcp.active_tools()), {"hos_handover"})
        for override in ({"HOS_MCP_LOCAL_SUPERVISOR": "0"}, {"HOS_SUPERVISOR_PROJECT": "default"}, {"HOS_SUPERVISOR_ID": ""}):
            with patch.dict(mcp.os.environ, {**ENV, **override}, clear=True):
                self.assertEqual(mcp.active_tools(), {})
        with patch.dict(mcp.os.environ, {**ENV, "HOS_MCP_HANDOVER_ONLY": "0"}, clear=True):
            self.assertNotIn("hos_handover", mcp.active_tools())

    def test_local_handover_preserves_fence_when_project_has_no_owner(self):
        mcp = load("hos-mcp")
        mcp.GEN = 1
        with tempfile.TemporaryDirectory() as state, patch.dict(os.environ, {
            **ENV, "PATH": os.defpath, "HOS_SUPERVISOR_STATE_DIR": state,
        }, clear=True):
            with self.assertRaisesRegex(RuntimeError, r"^FENCED:.*no owner row"):
                mcp.t_local_handover({"verify": True})

    def test_native_launch_argv_must_pin_the_same_git_checkout(self):
        mcp = load("hos-mcp")
        mcp.GEN = 2
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            activation = {"launch_name": "fixture-terminal", "generation": 2}
            native = {"name": "fixture-terminal", "keep": False, "cwd": str(root), "argv": ["hos", "agent", str(root)]}
            with patch.object(mcp, "local_native_activation", return_value=(activation, native)), \
                    patch.object(mcp, "git_value", return_value=str(root)):
                self.assertEqual(mcp.native_handover_root(PROJECT, HOLDER, 2), root)
                native["argv"][-1] = "/unrelated/checkout"
                with self.assertRaisesRegex(RuntimeError, "FENCED:.*activated Git checkout"):
                    mcp.native_handover_root(PROJECT, HOLDER, 2)

    def test_verified_lookup_is_pinned_and_rechecks_after_read(self):
        mcp = load("hos-mcp")
        mcp.GEN = 2
        with tempfile.TemporaryDirectory() as temp, patch.dict(mcp.os.environ, {**ENV, "HOS_HANDOVER_ARTIFACT_ROOT": "/other"}, clear=True):
            root = Path(temp)
            checkpoint = {"revision": REVISION, "evidence": [
                {"id": "approval", "kind": "artifact"},
                {"id": "native", "kind": "transcript"},
                {"id": "memory", "kind": "memory"},
            ]}
            verified = {"plan": {"status": "verified"}, "evidence": {
                "approval": {"status": "verified"}, "native": {"status": "verified"}, "memory": {"status": "missing"},
            }}
            receipt = {"project": PROJECT, "owner": {"holder": HOLDER, "generation": 2, "state": "active"},
                       "handover": {"project": PROJECT, "sequence": 3, "checkpoint": checkpoint}, "verification": verified}
            with patch.object(mcp, "native_handover_root", return_value=root) as native, \
                    patch.object(mcp, "git_value", return_value=REVISION), patch.object(mcp, "git_head_branch", return_value=None), \
                    patch.object(mcp, "require_current") as fence, \
                    patch.object(mcp, "supervisor", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(receipt))) as supervisor:
                self.assertEqual(json.loads(mcp.t_local_handover({"verify": True})), receipt)
                self.assertEqual(supervisor.call_args_list, [
                    call("handover-context", "--artifact-root", str(root)),
                    call("--project", PROJECT, "handover-read", "--holder", HOLDER, "--generation", "2",
                         "--expect-sequence", "3"),
                ])
                self.assertEqual(native.call_count, 2)
                fence.assert_called_once_with()
                for argument in ({}, {"verify": False}, {"verify": True, "artifact_root": "/other"}):
                    with self.assertRaisesRegex(ValueError, "requires verify=true"):
                        mcp.t_local_handover(argument)
                supervisor.side_effect = [supervisor.return_value, SimpleNamespace(returncode=3)]
                with self.assertRaisesRegex(RuntimeError, "FENCED: the local handover owner"):
                    mcp.t_local_handover({"verify": True})
                supervisor.side_effect = None
                for section, replacement in (("verification", {"plan": {"status": "conflicting"}}),
                                              ("handover", {**receipt["handover"], "checkpoint": {"revision": "b" * 40}})):
                    bad = {**receipt, section: replacement}
                    supervisor.return_value.stdout = json.dumps(bad)
                    with self.subTest(section=section), self.assertRaisesRegex(RuntimeError, "could not be verified"):
                        mcp.t_local_handover({"verify": True})
                for evidence_id, status in (("approval", "conflicting"), ("native", "stale"), ("memory", None)):
                    evidence = dict(verified["evidence"])
                    if status is None:
                        evidence.pop(evidence_id)
                    else:
                        evidence[evidence_id] = {"status": status}
                    bad = {**receipt, "verification": {**verified, "evidence": evidence}}
                    supervisor.return_value.stdout = json.dumps(bad)
                    with self.subTest(evidence=evidence_id), self.assertRaisesRegex(RuntimeError, "could not be verified"):
                        mcp.t_local_handover({"verify": True})

    def test_named_branch_bound_before_and_after_verified_read(self):
        mcp = load("hos-mcp")
        mcp.GEN = 2
        branch = "refs/heads/approved"
        alias = "refs/heads/same-head-alias"
        receipt = {"project": PROJECT, "owner": {"holder": HOLDER, "generation": 2, "state": "active"},
                   "handover": {"project": PROJECT, "sequence": 1, "checkpoint": {"revision": REVISION, "branch": branch}},
                   "verification": {"plan": {"status": "verified"}, "evidence": {}}}
        with tempfile.TemporaryDirectory() as temp, patch.dict(mcp.os.environ, ENV, clear=True), \
                patch.object(mcp, "native_handover_root", return_value=Path(temp)), \
                patch.object(mcp, "require_current"), patch.object(mcp, "supervisor",
                    return_value=SimpleNamespace(returncode=0, stdout=json.dumps(receipt))), \
                patch.object(mcp, "git_value", return_value=REVISION), \
                patch.object(mcp, "git_head_branch") as git:
            for first in (alias, None):
                git.side_effect = [first]
                with self.assertRaisesRegex(RuntimeError, "branch does not match"):
                    mcp.t_local_handover({"verify": True})
            git.side_effect = [branch, alias]
            with self.assertRaisesRegex(RuntimeError, "changed during handover verification"):
                mcp.t_local_handover({"verify": True})
            git.side_effect = [branch, branch]
            self.assertEqual(json.loads(mcp.t_local_handover({"verify": True})), receipt)

    def test_native_lookup_withholds_verified_checkpoint_if_current_holder_replaces_it(self):
        mcp = load("hos-mcp")
        mcp.GEN = 1
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "checkout"
            root.mkdir()
            env = {**ENV, "PATH": os.defpath, "HOS_SUPERVISOR_STATE_DIR": str(Path(temp) / "ledger"),
                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
            plan = b"# Verified handover fixture\n"
            (root / "PLAN.md").write_bytes(plan)

            def git(*args):
                return subprocess.check_output(["git", "-C", root, "-c", "user.name=HOS Fixture",
                                                "-c", "user.email=fixture@example.invalid", *args],
                                               env=env, text=True, timeout=5).strip()

            git("init", "-q", "--initial-branch=approved")
            git("add", "PLAN.md")
            git("commit", "-qm", "approved source")
            checkpoint = {"repository": "fixture/hos", "revision": git("rev-parse", "HEAD"),
                          "branch": "refs/heads/approved", "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan).hexdigest()},
                          "tasks": [{"id": "proof", "title": "Original decision", "state": "active",
                                     "acceptance": ["Verify the recorded task."]}],
                          "assignments": [], "pending_decisions": [], "evidence": []}
            controller = mcp.supervisor

            def ctl(*args, data=None):
                result = subprocess.run([ROOT / "scripts" / "hos-supervisor", "--project", PROJECT, *args], env=env,
                                        input=json.dumps(data) if data is not None else None, capture_output=True,
                                        text=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout)

            def save(sequence):
                return ctl("handover-save", "--holder", HOLDER, "--generation", "1",
                           "--expect-sequence", str(sequence), "--checkout", str(root), data=checkpoint)

            ctl("init", "--holder", HOLDER)
            self.assertEqual(save(0)["sequence"], 1)
            activation = {"launch_name": "fixture-terminal", "generation": 1}
            native = {"name": "fixture-terminal", "keep": False, "cwd": str(root), "argv": ["hos", "agent", str(root)]}

            def substitute_after_verification(*args):
                result = controller(*args)
                if args[0] == "handover-context":
                    self.assertEqual(json.loads(result.stdout)["verification"]["plan"], {"status": "verified"})
                    checkpoint["tasks"][0]["title"] = "Replacement decision"
                    self.assertEqual(save(1)["sequence"], 2)
                return result

            with (patch.dict(os.environ, env, clear=True),
                  patch.object(mcp, "local_native_activation", return_value=(activation, native))):
                with patch.object(mcp, "supervisor", side_effect=substitute_after_verification):
                    with self.assertRaisesRegex(RuntimeError, "approved checkpoint changed"):
                        mcp.t_local_handover({"verify": True})
                current = json.loads(mcp.t_local_handover({"verify": True}))
                self.assertEqual(current["handover"]["sequence"], 2)
                self.assertEqual(current["handover"]["checkpoint"], checkpoint)

                def transfer_after_verification(*args):
                    result = controller(*args)
                    if args[0] == "handover-context":
                        ctl("transfer", "--to", "local-next")
                    return result

                with patch.object(mcp, "supervisor", side_effect=transfer_after_verification):
                    with self.assertRaisesRegex(RuntimeError, "local handover owner"):
                        mcp.t_local_handover({"verify": True})
