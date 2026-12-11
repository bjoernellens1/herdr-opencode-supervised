import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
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

class QuantizationSessionsThink(unittest.TestCase):
    def test_defaults_preserve_q4_behavior(self):
        self.assertEqual(hos.gpu_quantization({}), "q4")
        self.assertEqual(hos.gpu_sessions({}), 1)
        self.assertEqual(hos.gpu_think({}), "auto")
        self.assertEqual(hos.gpu_speculative({}), "mtp")
        self.assertIsNone(hos.gpu_cache_ram_gib({}))
        self.assertEqual(hos.footprint_gib("gpu", {}), 34.0)

    def test_invalid_values_rejected(self):
        cases = (({"HOS_GPU_QUANTIZATION": "q5"}, hos.gpu_quantization),
                 ({"HOS_GPU_SESSIONS": "0"}, hos.gpu_sessions),
                 ({"HOS_GPU_SESSIONS": "9"}, hos.gpu_sessions),
                 ({"HOS_GPU_SESSIONS": "x"}, hos.gpu_sessions),
                 ({"HOS_GPU_SESSIONS": "-1"}, hos.gpu_sessions),
                 ({"HOS_GPU_THINK": "yes"}, hos.gpu_think),
                 ({"GUFO_SPECULATIVE": "turbo"}, hos.gpu_speculative))
        for env, fn in cases:
            with self.subTest(env), self.assertRaises(ValueError):
                fn(env)

    def test_q8_defaults_cache_off_and_conservative_footprint(self):
        env = {"HOS_GPU_QUANTIZATION": "q8"}
        self.assertEqual(hos.gpu_cache_ram_gib(env), 0)  # Q8 retains RAM cache off by default
        self.assertEqual(hos.gpu_cache_disk_gib(env), 0)
        self.assertEqual(hos.footprint_gib("gpu", env), hos.GPU_Q8_BASE_GIB[131072])
        env2 = {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CONTEXT": "262144",
                "HOS_GPU_SESSIONS": "2", "GUFO_SPECULATIVE": "dflash2"}
        self.assertEqual(hos.footprint_gib("gpu", env2),
                         hos.GPU_Q8_BASE_GIB[262144] + hos.GPU_SESSION_EXTRA_GIB[262144] + hos.GPU_DRAFT_EXTRA_GIB)
        env3 = {**env2, "HOS_GPU_CACHE_RAM_GIB": "4"}
        self.assertEqual(hos.footprint_gib("gpu", env3), hos.footprint_gib("gpu", env2) + 4)
        # Q8 estimates must never silently equal the Q4 measurement.
        self.assertGreater(hos.footprint_gib("gpu", {"HOS_GPU_QUANTIZATION": "q8"}),
                           hos.footprint_gib("gpu", {}))
        # Q4 admission is unchanged by the new knobs.
        self.assertEqual(hos.footprint_gib("gpu", {"HOS_GPU_CONTEXT": "262144"}), 48.0)
        self.assertEqual(hos.footprint_gib("gpu", {"HOS_GPU_CONTEXT": "524288", "HOS_GPU_CACHE_RAM_GIB": "0"}), 48.0)

    def test_local_opencode_config_validates_new_knobs(self):
        for bad in ({"HOS_GPU_QUANTIZATION": "q5"}, {"HOS_GPU_SESSIONS": "0"}, {"HOS_GPU_THINK": "no"},
                    {"GUFO_SPECULATIVE": "turbo"}):
            with self.subTest(bad), self.assertRaises(ValueError):
                hos.local_opencode_config("gpu", "implementer", "hos-gpu/worker", False, bad)

    def test_gpu_profile_reports_the_new_knobs(self):
        buf = io.StringIO()
        env = {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_SESSIONS": "2", "HOS_GPU_THINK": "on"}
        with patch.object(hos, "host_env", return_value=env), contextlib.redirect_stdout(buf):
            hos.gpu_profile(argparse.Namespace(role="implementer"))
        out = json.loads(buf.getvalue())
        self.assertEqual((out["quantization"], out["sessions"], out["think"], out["speculative"]),
                         ("q8", 2, "on", "mtp"))


class GpuServerValidation(unittest.TestCase):
    """Hermetic checks of scripts/gpu-server input validation. Every case below exits before the podman
    exec, so no accelerator or container runtime is touched; the valid-Q4 happy path is covered by bash -n
    and review, never by launching the server here."""

    SHARD1 = "qwen4-35b-a3b-UD-Q8_K_XL-00001-of-00002.gguf"
    SHARD2 = "qwen4-35b-a3b-UD-Q8_K_XL-00002-of-00002.gguf"
    Q4_SHARD1 = "qwen4-35b-a3b-UD-Q4_K_XL-00001-of-00002.gguf"
    Q4_SHARD2 = "qwen4-35b-a3b-UD-Q4_K_XL-00002-of-00002.gguf"

    def run_script(self, model_rel, shards=(), extra_env=None, speculative="mtp", draft_rel=""):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home, model_dir = root / "home", root / "models"
            (home / ".config" / "hos").mkdir(parents=True)
            (model_dir / "Daily").mkdir(parents=True)
            for name in shards:
                (model_dir / "Daily" / name).write_bytes(b"x")
            (home / ".config" / "hos" / "host.env").write_text(
                f'GUFO_IMAGE="img:test"\nGUFO_MODEL_DIR="{model_dir}"\nGUFO_MODEL_REL="{model_rel}"\n'
                f'GUFO_SPECULATIVE="{speculative}"\nGUFO_DRAFT_REL="{draft_rel}"\n')
            (root / "outside.gguf").write_bytes(b"x")  # exists outside GUFO_MODEL_DIR for the containment test
            env = {k: v for k, v in os.environ.items()
                   if k != "HOS_HOST_ENV" and not k.startswith(("HOS_GPU_", "GUFO_"))}
            env.update({"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")})
            env.update(extra_env or {})
            return subprocess.run(["bash", str(ROOT / "scripts" / "gpu-server")], env=env,
                                  capture_output=True, text=True, timeout=30)

    def test_invalid_knobs_fail_closed(self):
        for extra, message in (({"HOS_GPU_QUANTIZATION": "q9"}, "q4 or q8"),
                               ({"HOS_GPU_SESSIONS": "0"}, "HOS_GPU_SESSIONS"),
                               ({"HOS_GPU_SESSIONS": "9"}, "HOS_GPU_SESSIONS"),
                               ({"HOS_GPU_SESSIONS": "x"}, "HOS_GPU_SESSIONS"),
                               ({"HOS_GPU_THINK": "nope"}, "HOS_GPU_THINK"),
                               ({"HOS_GPU_CONTEXT": "100000"}, "HOS_GPU_CONTEXT")):
            with self.subTest(extra):
                res = self.run_script("Daily/" + self.Q4_SHARD1, (self.Q4_SHARD1, self.Q4_SHARD2), extra)
                self.assertEqual(res.returncode, 2)
                self.assertIn(message, res.stderr)

    def test_q8_requires_q8_weights_and_all_shards(self):
        res = self.run_script("Daily/" + self.Q4_SHARD1, (self.Q4_SHARD1, self.Q4_SHARD2),
                              {"HOS_GPU_QUANTIZATION": "q8"})
        self.assertEqual(res.returncode, 2)
        self.assertIn("Q8", res.stderr)
        res = self.run_script("Daily/" + self.SHARD1, (self.SHARD1,), {"HOS_GPU_QUANTIZATION": "q8"})
        self.assertEqual(res.returncode, 2)
        self.assertIn(self.SHARD2, res.stderr)  # missing sibling shard named in the error

    def test_canonical_q8_requires_explicit_mode_and_first_shard(self):
        for name, mode in ((self.SHARD1, "q4"), (self.SHARD2, "q8")):
            with self.subTest(name=name, mode=mode):
                result = self.run_script("Daily/" + name, (self.SHARD1, self.SHARD2),
                                         {"HOS_GPU_QUANTIZATION": mode})
                self.assertEqual(result.returncode, 2)
                self.assertIn("HOS_GPU_QUANTIZATION=q8", result.stderr)

    def test_drafter_must_stay_inside_the_model_dir(self):
        res = self.run_script("Daily/" + self.Q4_SHARD1, (self.Q4_SHARD1, self.Q4_SHARD2),
                              speculative="dflash2", draft_rel="../outside.gguf")
        self.assertEqual(res.returncode, 2)
        self.assertIn("Drafter", res.stderr)
        res = self.run_script("Daily/" + self.Q4_SHARD1, (self.Q4_SHARD1, self.Q4_SHARD2), speculative="turbo")
        self.assertEqual(res.returncode, 2)
        self.assertIn("speculative", res.stderr)

    def test_missing_model_fails_and_q4_profile_stays_usable(self):
        res = self.run_script("Daily/" + self.SHARD1, ())  # shard 1 itself absent
        self.assertNotEqual(res.returncode, 0)
        # Q4 validation runs to completion and only the
        # deliberately invalid disk budget stops it before the podman exec.
        res = self.run_script("Daily/" + self.Q4_SHARD1, (self.Q4_SHARD1, self.Q4_SHARD2),
                              {"HOS_GPU_QUANTIZATION": "q4", "HOS_GPU_CACHE_DISK_GIB": "-1"})
        self.assertEqual(res.returncode, 2)
        self.assertIn("disk cache budget", res.stderr)

if __name__ == "__main__":
    unittest.main()
