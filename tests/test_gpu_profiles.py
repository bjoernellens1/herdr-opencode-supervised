import argparse
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("hos_gpu_profiles", str(ROOT / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec); loader.exec_module(hos)

class Profiles(unittest.TestCase):
    def test_context_limit_output_and_memory(self):
        for context, (base, old_output, keep, timeout, ram) in hos.GPU_CONTEXT_PROFILES.items():
            env = {"HOS_GPU_CONTEXT": str(context), "HOS_GPU_FOOTPRINT_GIB": "34"}
            for gateway in (False, True):
                cfg = hos.local_opencode_config("gpu", "implementer", "hos-gpu/worker", gateway, env)
                p = cfg["providers"]["hos-gpu"]
                # Now uses role-specific output (implementer = 16384), not the old context-profile output
                expected_output = min(16384, context)  # implementer default
                self.assertEqual(p["models"]["worker"]["limit"],
                               {"context": context, "input": context - expected_output, "output": expected_output})
                self.assertEqual(p["settings"]["headerTimeout"], timeout)
                self.assertEqual(cfg["compaction"]["keep"]["tokens"], keep)
                self.assertEqual(cfg["agents"]["hos-implementer"]["steps"], 200)
                self.assertEqual(p["settings"]["baseURL"], "http://127.0.0.1:" + ("18090" if gateway else "18080") + "/v1")
            self.assertEqual(hos.footprint_gib("gpu", env), base + (ram or 0))
        cfg = hos.local_opencode_config("npu", "explorer", "hos-npu/quality", True, {})
        self.assertNotIn("compaction", cfg)
        self.assertNotIn("agents", cfg)

    def test_configurable_and_invalid_budgets(self):
        self.assertEqual(hos.gpu_step_limits({"HOS_GPU_STEPS":"implementer=300 reviewer=250"})["reviewer"], 250)
        for value in ("reviewer=0", "other=8", "implementer=200 implementer=300", "tester=1001"):
            with self.assertRaises(ValueError):
                hos.gpu_step_limits({"HOS_GPU_STEPS":value})
        with self.assertRaises(ValueError):
            hos.gpu_context({"HOS_GPU_CONTEXT":"1000000"})
        self.assertEqual(hos.footprint_gib("gpu", {"HOS_GPU_CONTEXT":"524288","HOS_GPU_CACHE_RAM_GIB":"0"}), 48)
        self.assertEqual(hos.footprint_gib("gpu", {"HOS_GPU_CONTEXT":"524288","HOS_GPU_CACHE_RAM_GIB":"16"}), 64)
        with self.assertRaises(ValueError):
            hos.gpu_cache_disk_gib({"HOS_GPU_CACHE_DISK_GIB":"-1"})
        with patch.object(hos, "mem_available_gib", return_value=90.0):
            with self.assertRaises(RuntimeError):
                hos.check_memory("gpu", {"HOS_GPU_CONTEXT":"1048576"})

    def test_pr_reader_is_repo_and_operation_scoped(self):
        env = {"HOS_GH_READ_REPOS":"owner/repo"}
        args = argparse.Namespace(repository="owner/repo", number=114, kind="diff")
        with patch.object(hos, "host_env", return_value=env), patch.object(hos.sp, "run") as run:
            run.return_value.returncode = 0
            self.assertEqual(hos.pr_read(args), 0)
            self.assertEqual(run.call_args.args[0], ["gh","pr","diff","114","--repo","github.com/owner/repo","--color","never"])
            self.assertFalse(run.call_args.kwargs.get("shell", False))
            for bad in ({"repository":"other/repo"}, {"kind":"merge"}, {"number":0}):
                with self.assertRaises(ValueError):
                    hos.pr_read(argparse.Namespace(**{**vars(args), **bad}))
            self.assertEqual(run.call_count, 1)
        self.assertEqual(hos.gpu_pr_rules({}), [])

    def test_pr_role_prompt_names_command_and_repos(self):
        env = {"HOS_GH_READ_REPOS": "owner/repo"}
        base = {"system": "BASE PROMPT", "permissions": [{"action": "*", "resource": "*", "effect": "deny"}]}
        with patch.object(hos, "load_base_agent", return_value=base), patch.object(hos, "load_base_permissions", return_value=base["permissions"]):
            agent = hos.local_opencode_config("gpu", "reviewer", "hos-gpu/worker", env=env)["agents"]["hos-reviewer"]
        self.assertTrue(agent["system"].startswith("BASE PROMPT"))
        for kind in ("metadata", "files", "checks"): self.assertIn(f"hos pr-read OWNER/REPO NUMBER {kind}", agent["system"])
        self.assertIn("Approved repositories: owner/repo.", agent["system"])
        plain = hos.local_opencode_config("gpu", "reviewer", "hos-gpu/worker", env={})["agents"]["hos-reviewer"]
        self.assertNotIn("system", plain)
        rules = hos.gpu_pr_rules(env)
        self.assertIn({"action":"shell","resource":"hos pr-read owner/repo * diff","effect":"allow"}, rules)
        self.assertFalse(any("gh " in r["resource"] for r in rules))
        self.assertNotIn("agents", hos.local_opencode_config("npu", "explorer", "hos-npu/quality", False, env))

    def test_pr_permission_overlay_keeps_denials(self):
        from test_permissions import rules_for, shell_effect
        rules = rules_for("reviewer") + hos.gpu_pr_rules({"HOS_GH_READ_REPOS":"owner/repo"})
        self.assertEqual(shell_effect(rules, "hos pr-read owner/repo 114 metadata"), "allow")
        for cmd in ("hos pr-read other/repo 114 diff", "hos pr-read owner/repo 114 merge",
                    "hos pr-read owner/repo 114 diff; git push", "hos pr-read owner/repo 114 diff > /tmp/log",
                    "gh pr merge 114", "git fetch origin", "hos experiment -- true"):
            self.assertEqual(shell_effect(rules, cmd), "deny", cmd)

    def test_worktree_prepares_explicit_revision(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            with patch.object(hos,"git",side_effect=[str(path), "a"*40]) as git, patch.object(hos.sp,"run") as run:
                hos.make_worktree(path,"pr114","refs/pull/114/head")
                self.assertEqual(git.call_args.args[-1],"refs/pull/114/head^{commit}")
                self.assertEqual(run.call_args.args[0][-1],"a"*40)

if __name__ == "__main__":
    unittest.main()
