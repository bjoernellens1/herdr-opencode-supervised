import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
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

    def test_dynamic_ram_cache_is_headroom_and_managed_admission_refuses_it(self):
        env = {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CONTEXT": "262144", "GUFO_SPECULATIVE": "dflash2",
               "HOS_GPU_CACHE_RAM_RESERVE_GIB": "16"}
        self.assertEqual(hos.gpu_cache_ram_reserve_gib(env), 16)
        self.assertIsNone(hos.gpu_cache_ram_gib(env))
        self.assertEqual(hos.footprint_gib("gpu", env), 68.0)
        with self.assertRaisesRegex(ValueError, "hos experiment --exclusive"):
            hos.check_memory("gpu", env)
        with patch.object(hos, "require_exclusive_experiment_fds"), patch.object(hos, "assert_off") as off, \
             patch.object(hos, "shared_registry", return_value=[]), patch.object(hos, "mem_available_gib") as available:
            for free, passes in ((83.99, False), (84.0, True), (90.0, True)):
                available.return_value = free
                with self.subTest(free=free):
                    if passes:
                        hos.admit_dynamic_cache(env)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "below 16 GiB reserve"):
                            hos.admit_dynamic_cache(env)
        self.assertEqual([call.args for call in off.call_args_list], [("gpu",), ("npu",)] * 3)
        for overrides in ({"HOS_GPU_CACHE_RAM_GIB": "0"}, {"HOS_GPU_CACHE_RAM_GIB": "8"},
                          {"HOS_MEM_FLOOR_GIB": "16.1"}, {"HOS_GPU_CACHE_RAM_RESERVE_GIB": "15"},
                          {"HOS_GPU_CACHE_RAM_RESERVE_GIB": "16GiB"}, {"HOS_GPU_CACHE_RAM_RESERVE_GIB": "1025"}):
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                hos.gpu_cache_ram_reserve_gib(dict(env, **overrides))

    def test_dynamic_ram_cache_requires_inherited_exclusive_experiment_locks(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(hos, "STATE", Path(temp)), contextlib.ExitStack() as locks:
            names = ("gpu", "npu", "experiment-gpu", "experiment-npu")
            fds = hos.acquire(locks, names)
            hos.require_exclusive_experiment_fds()
            loader = """
import importlib.machinery, importlib.util, sys
from pathlib import Path
loader = importlib.machinery.SourceFileLoader('hos_lock_fixture', sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)
hos.STATE = Path(sys.argv[2])
hos.require_exclusive_experiment_fds()
"""
            unlocked = os.open(Path(temp) / "experiment-npu.lock", os.O_RDONLY)
            locks.callback(os.close, unlocked)
            for label, inherited, passes in (("exclusive", fds, True), ("one missing", fds[:-1], False),
                                              ("unlocked duplicate", [*fds[:-1], unlocked], False),
                                              ("unrelated caller", [], False)):
                with self.subTest(label=label):
                    result = subprocess.run(["bash", "-c", '"$@"', "_", sys.executable, "-c", loader,
                                             str(ROOT / "scripts/hos"), temp],
                                            capture_output=True, text=True, timeout=5, pass_fds=inherited)
                    self.assertEqual(result.returncode == 0, passes, result.stderr)
                    if not passes:
                        self.assertIn("requires inherited hos experiment --exclusive leases", result.stderr)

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
                    {"GUFO_SPECULATIVE": "turbo"}, {"HOS_GPU_STALL_TIMEOUT_MS": "59999"}):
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

class VisionProfile(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "models"
        projector = self.root / "qwen4-vision/mmproj-BF16.gguf"
        projector.parent.mkdir(parents=True)
        projector.write_bytes(b"fixture")
        self.env = {
            "GUFO_MODEL_DIR": str(self.root),
            "GUFO_MODEL_REL": "UD-Q8_K_XL/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf",
            "HOS_GPU_QUANTIZATION": "q8",
            "HOS_GPU_VISION": "1",
            "GUFO_MMPROJ_REL": "qwen4-vision/mmproj-BF16.gguf",
        }

    def test_explicit_projector_admission_reserves_a_minimum(self):
        for slots, allowance in (("1", 8.0), ("2", 8.0), ("3", 12.0)):
            with self.subTest(slots=slots):
                env = dict(self.env, HOS_GPU_CONTEXT="262144", HOS_GPU_SESSIONS=slots,
                           GUFO_SPECULATIVE="dflash2")
                text = hos.footprint_gib("gpu", dict(env, HOS_GPU_VISION="0"))
                self.assertEqual(hos.footprint_gib("gpu", env), text + allowance)
        self.assertIsNone(hos.gpu_vision_projector(dict(self.env, HOS_GPU_VISION="0",
                                                      GUFO_MMPROJ_REL="missing")))

    def test_only_qualified_profile_defaults_to_provisioned_vision(self):
        vision = dict(self.env, HOS_GPU_CONTEXT="262144")
        del vision["HOS_GPU_VISION"]
        self.assertTrue(hos.gpu_vision(vision))
        self.assertTrue(hos.gpu_vision(dict(vision, HOS_GPU_SESSIONS="01")))
        for overrides in ({"HOS_GPU_QUANTIZATION": "q4"}, {"HOS_GPU_CONTEXT": "131072"},
                          {"HOS_GPU_CONTEXT": "524288"}, {"HOS_GPU_SESSIONS": "2"},
                          {"GUFO_SPECULATIVE": "dflash2"}, {"GUFO_SPECULATIVE": "off"},
                          {"GUFO_MMPROJ_REL": ""}, {"HOS_GPU_VISION": "0"}, {"HOS_GPU_VISION": ""}):
            with self.subTest(overrides=overrides):
                self.assertIsNone(hos.gpu_vision_projector(dict(vision, **overrides)))
        self.assertIsNone(hos.gpu_vision_projector({key: value for key, value in vision.items()
                                                 if key != "GUFO_MMPROJ_REL"}))
        self.assertEqual(hos.footprint_gib("gpu", vision), 74.0)
        with patch.object(hos, "shared_registry", return_value=[]), patch.object(hos, "mem_available_gib") as memory:
            memory.return_value = 89.99
            with self.assertRaisesRegex(RuntimeError, "footprint 74.0 GiB"):
                hos.check_memory("gpu", vision)
            memory.return_value = 90.0
            hos.check_memory("gpu", vision)
        with self.assertRaisesRegex(ValueError, "missing or unreadable Vision projector"):
            hos.footprint_gib("gpu", dict(vision, GUFO_MMPROJ_REL="missing/mmproj-BF16.gguf"))

    def test_one_slot_512k_projector_admission_boundary(self):
        env = dict(self.env, HOS_GPU_CONTEXT="524288", HOS_GPU_SESSIONS="1",
                   HOS_GPU_CACHE_RAM_GIB="0", HOS_MEM_FLOOR_GIB="16", GUFO_SPECULATIVE="mtp")
        text = dict(env, HOS_GPU_VISION="0")
        self.assertEqual(hos.footprint_gib("gpu", text), 74.0)
        self.assertEqual(hos.footprint_gib("gpu", env), 82.0)
        with patch.object(hos, "shared_registry", return_value=[]):
            with patch.object(hos, "mem_available_gib", return_value=94.0):
                hos.check_memory("gpu", text)
            with patch.object(hos, "mem_available_gib", return_value=97.99):
                with self.assertRaisesRegex(RuntimeError, "footprint 82.0 GiB"):
                    hos.check_memory("gpu", env)
            with patch.object(hos, "mem_available_gib", return_value=98.0):
                hos.check_memory("gpu", env)

    def test_invalid_profiles_are_refused(self):
        external = self.root.parent / "mmproj-BF16.gguf"
        external.write_bytes(b"external fixture")
        (self.root / "escaped").symlink_to(self.root.parent, target_is_directory=True)
        for override in (
            {"HOS_GPU_VISION": "yes"},
            {"HOS_GPU_QUANTIZATION": "q4"},
            {"GUFO_MMPROJ_REL": ""},
            {"GUFO_MMPROJ_REL": "qwen4-vision/wrong-name.gguf"},
            {"GUFO_MMPROJ_REL": "missing/mmproj-BF16.gguf"},
            {"GUFO_MMPROJ_REL": "../mmproj-BF16.gguf"},
            {"GUFO_MMPROJ_REL": "escaped/mmproj-BF16.gguf"},
            {"GUFO_MMPROJ_REL": str(external)},
        ):
            with self.subTest(override), self.assertRaises(ValueError):
                hos.footprint_gib("gpu", dict(self.env, **override))

    def test_open_code_only_advertises_images_for_the_loaded_vision_model(self):
        def modalities(env):
            cfg = hos.local_opencode_config("gpu", "implementer", "hos-gpu/worker", env=env)
            return cfg["providers"]["hos-gpu"]["models"]["worker"]["capabilities"]["input"]

        model = "/models/" + self.env["GUFO_MODEL_REL"]
        loaded = {"model_alias": hos.MODELS["gpu"], "model_path": model, "modalities": {"vision": True}}
        implicit = dict(self.env, HOS_GPU_CONTEXT="262144")
        del implicit["HOS_GPU_VISION"]
        with patch.object(hos.http.client, "HTTPConnection") as connector:
            response = connector.return_value.getresponse.return_value
            response.status = 200
            for props in (None, {}, dict(loaded, model_alias="unrelated"),
                          dict(loaded, model_path="/models/wrong.gguf"),
                          dict(loaded, modalities={"vision": "true"}),
                          dict(loaded, modalities={"vision": False})):
                response.read.return_value = json.dumps(props).encode()
                with self.subTest(props):
                    self.assertEqual(modalities(self.env), ["text"])
                    self.assertEqual(modalities(implicit), ["text"])
            response.read.return_value = json.dumps(loaded).encode()
            self.assertEqual(modalities(self.env), ["text", "image"])
            self.assertEqual(modalities(implicit), ["text", "image"])
            connector.assert_called_with("127.0.0.1", hos.PORTS["gpu"], timeout=1)
            connector.return_value.request.assert_called_with("GET", "/props")
            response.status = 503
            self.assertEqual(modalities(self.env), ["text"])
            self.assertEqual(modalities(implicit), ["text"])
            connector.reset_mock()
            self.assertEqual(modalities(dict(self.env, HOS_GPU_VISION="0")), ["text"])
            connector.assert_not_called()


class GpuServerValidation(unittest.TestCase):
    """Run the launcher against an argv-only Podman stub."""

    SHARD1 = "qwen4-35b-a3b-UD-Q8_K_XL-00001-of-00002.gguf"
    SHARD2 = "qwen4-35b-a3b-UD-Q8_K_XL-00002-of-00002.gguf"
    Q4_SHARD1 = "qwen4-35b-a3b-UD-Q4_K_XL-00001-of-00002.gguf"
    Q4_SHARD2 = "qwen4-35b-a3b-UD-Q4_K_XL-00002-of-00002.gguf"

    def run_script(self, model_rel, shards=(), extra_env=None, speculative="mtp", draft_rel="", second_env=None,
                   options=(), admit_script=None, image="img:test", podman_script=None, guard_script=None):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            home, model_dir = root / "home", root / "models"
            (home / ".config" / "hos").mkdir(parents=True)
            (model_dir / "Daily").mkdir(parents=True)
            for name in shards:
                path = model_dir / "Daily" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
            (home / ".config" / "hos" / "host.env").write_text(
                f'GUFO_IMAGE="{image}"\nGUFO_MODEL_DIR="{model_dir}"\nGUFO_MODEL_REL="{model_rel}"\n'
                f'GUFO_SPECULATIVE="{speculative}"\nGUFO_DRAFT_REL="{draft_rel}"\n')
            (root / "outside.gguf").write_bytes(b"x")  # exists outside GUFO_MODEL_DIR for the containment test
            env = {k: v for k, v in os.environ.items()
                   if k != "HOS_HOST_ENV" and not k.startswith(("HOS_GPU_", "GUFO_"))}
            env.update({"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")})
            env.update(extra_env or {})
            stub = root / "podman"
            stub.write_text(podman_script or
                            "#!/bin/sh\nif [ \"$1\" = image ]; then echo fixture-image; else printf '%s\\n' \"$@\"; fi\n")
            stub.chmod(0o700)
            launcher = root / "gpu-server"
            launcher.write_text((ROOT / "scripts/gpu-server").read_text().replace("/usr/bin/podman", str(stub)))
            if admit_script is not None:
                (root / "hos").write_text(admit_script)
            if guard_script is not None:
                trace_dir = root / "trace dir"
                trace_dir.mkdir(mode=0o700)
                (trace_dir / ".owner").touch(mode=0o600)
                (root / "hos_rocp_session.py").write_text(guard_script)
                options = tuple(str(trace_dir) if part == "TRACE_DIR" else part for part in options)
            command = ["bash", str(launcher), *options]
            first = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
            if second_env is None:
                return first
            second = subprocess.run(command, env=dict(env, **second_env),
                                    capture_output=True, text=True, timeout=30)
            return first, second

    RUNTIME_DIGEST = "sha256:d7dd91fb093320dd655deaf8bf8a6c58ae38e383aaf5272c774ccf6a6a0a15c3"
    PROFILER_DIGEST = "sha256:1e28365e3d4ad9b763670f7fb7206aeb8fc05d0efe47f53355b1ba7c13a3e777"
    ENGINE_REVISION = "06aea4c2a05a199eb053e10a14ec6ee4b858673f"

    def run_profiler(self, extra_env=None, *, image=None, options=("--overlap-profiler", "TRACE_DIR", "10:20:30")):
        podman_script = f"""#!/bin/sh
set -eu
if [ "$1" = image ]; then
    test "$2" = inspect
    test "$3" = --format
    test "$4" = '{{{{.Digest}}}} {{{{index .Labels "org.gufo.engine.revision"}}}}'
    case "$5" in
      ghcr.io/gufo-org/toolboxes/gufo-runtime@{self.RUNTIME_DIGEST})
        echo "{self.RUNTIME_DIGEST} {self.ENGINE_REVISION}"
        test "${{FIXTURE_FAIL_RUNTIME_INSPECT:-0}}" = 0
        ;;
      ghcr.io/gufo-org/toolboxes/gufo-dev@{self.PROFILER_DIGEST})
        echo "${{FIXTURE_PROFILER_DIGEST:-{self.PROFILER_DIGEST}}} ${{FIXTURE_PROFILER_REVISION:-{self.ENGINE_REVISION}}}"
        ;;
      *) exit 99 ;;
    esac
else
    test "$1" = run
    shift
    test "$3" = --cidfile
    test "$(stat -c '%a' "${{4%/cid}}/output")" = 700
    test -f "${{4%/cid}}/.owner"
    test ! -e "$4"
    printf '%s\n' "$@"
fi
"""
        guard_script = """
import os
from pathlib import Path
import sys

assert sys.argv[1:3] == ["check-guard", "10:20:30"]
trace_dir = Path(sys.argv[3])
assert sorted(path.name for path in trace_dir.iterdir()) == [".owner"]
if os.environ.get("FIXTURE_DENY_GUARD"):
    raise SystemExit(75)
if os.environ.get("FIXTURE_EXISTING_OUTPUT"):
    (trace_dir / "output").mkdir(mode=0o700)
"""
        return self.run_script(
            "Daily/" + self.SHARD1,
            (self.SHARD1, self.SHARD2, "vision/mmproj-BF16.gguf", "drafter.gguf"),
            {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_VISION": "1",
             "GUFO_MMPROJ_REL": "Daily/vision/mmproj-BF16.gguf", "HOS_GPU_SESSIONS": "2",
             "HOS_GPU_CONTEXT": "262144", "HOS_GPU_THINK": "on", "HOS_GPU_CACHE_RAM_GIB": "8",
             "HOS_GPU_MAX_PENDING": "9", "HOS_GPU_STALL_TIMEOUT_MS": "60000", **(extra_env or {})},
            speculative="dflash2", draft_rel="Daily/drafter.gguf", options=options,
            image=image or f"ghcr.io/gufo-org/toolboxes/gufo-runtime@{self.RUNTIME_DIGEST}",
            podman_script=podman_script, guard_script=guard_script,
        )

    def test_overlap_profiler_mounts_only_trace_output_and_preserves_model_settings(self):
        result = self.run_profiler()
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = result.stdout.splitlines()
        trace_dir = Path(argv[argv.index("--cidfile") + 1]).parent
        for flag in ("--init", "--read-only", "--entrypoint=/bin/rocprofv3", "--kernel-trace"):
            self.assertIn(flag, argv)
        self.assertNotIn("--rm", argv)
        self.assertEqual([argv[index + 1] for index, value in enumerate(argv) if value == "--device"],
                         ["/dev/kfd", "/dev/dri/renderD128"])
        self.assertEqual(argv[argv.index("--label") + 1], "io.hos.overlap-profile=1")
        self.assertEqual(argv[argv.index("--env") + 1], "ROCPROF_AGENT_INDEX=relative")
        self.assertEqual(argv[argv.index("-p") + 1], "127.0.0.1:18080:8080")
        binds = [argv[index + 1] for index, value in enumerate(argv) if value == "-v"]
        self.assertEqual(binds, [f"{trace_dir.parent}/models:/models:ro,Z", f"{trace_dir}/output:/trace:rw,Z"])
        self.assertIn("/home/gufo:rw,nosuid,nodev,size=512m,mode=1777", argv)
        self.assertIn(f"ghcr.io/gufo-org/toolboxes/gufo-dev@{self.PROFILER_DIGEST}", argv)
        self.assertEqual(argv[argv.index("--") + 1:argv.index("llm") + 1],
                         ["gufo", "serve", "--host", "0.0.0.0", "--port", "8080", "llm"])
        for option, value in {
            "--model": f"/models/Daily/{self.SHARD1}",
            "--context": "262144", "--sessions": "2", "--think": "on",
            "--speculative": "dflash2", "--dflash-model": "/models/Daily/drafter.gguf",
            "--mmproj": "/models/Daily/vision/mmproj-BF16.gguf",
            "--max-pending": "9", "--stall-timeout-ms": "60000", "--cache-ram-bytes": str(8 * 1024**3),
        }.items():
            self.assertEqual(argv[argv.index(option) + 1], value)
        self.assertNotIn("--cache-disk", argv)

    def test_overlap_profiler_rejects_untrusted_inputs_without_container_launch(self):
        for env, message in (
            ({"FIXTURE_FAIL_RUNTIME_INSPECT": "1"}, "verified Gufo engine revision"),
            ({"FIXTURE_PROFILER_DIGEST": "sha256:wrong"}, "verified Gufo engine revision"),
            ({"FIXTURE_PROFILER_REVISION": "wrong"}, "verified Gufo engine revision"),
            ({"FIXTURE_DENY_GUARD": "1"}, ""),
            ({"FIXTURE_EXISTING_OUTPUT": "1"}, "File exists"),
            ({"HOS_GPU_CACHE_DISK_GIB": "1"}, "persistent disk cache"),
            ({"HOS_GPU_CACHE_RAM_RESERVE_GIB": "16", "HOS_GPU_CACHE_RAM_GIB": ""}, "Dynamic RAM cache"),
        ):
            with self.subTest(env=env):
                result = self.run_profiler(env)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(message, result.stderr)
        tag_only = self.run_profiler(image="ghcr.io/gufo-org/toolboxes/gufo-runtime:0.41.0")
        self.assertEqual(tag_only.returncode, 2)
        self.assertIn("runtime image digest", tag_only.stderr)
        for trace, guard in (("relative/path", "10:20:30"), ("/unsafe:bind", "10:20:30"),
                             ("/trace\npath", "10:20:30"), ("TRACE_DIR", "10:20")):
            with self.subTest(trace=trace, guard=guard):
                result = self.run_profiler(options=("--overlap-profiler", trace, guard))
                self.assertEqual(result.returncode, 2)
                self.assertIn("PID:START:FD", result.stderr)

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

    def test_dynamic_cache_is_experiment_only_and_never_uses_fixed_flag(self):
        args = ("Daily/" + self.SHARD1, (self.SHARD1, self.SHARD2))
        env = {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CACHE_RAM_RESERVE_GIB": "16"}
        managed = self.run_script(*args, env)
        self.assertEqual(managed.returncode, 2)
        self.assertIn("hos experiment --exclusive", managed.stderr)
        opts = ("--dynamic-cache-experiment",)
        admit = ("import os, sys\n"
                 "assert sys.argv[1:] == ['_admit-dynamic-cache']\n"
                 "assert os.environ['HOS_GPU_CACHE_RAM_RESERVE_GIB'] == '16'\n"
                 "assert os.environ['HOS_GPU_CACHE_RAM_GIB'] == ''\n")
        result = self.run_script(*args, env, options=opts, admit_script=admit)
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = result.stdout.splitlines()
        self.assertEqual(argv[argv.index("--cache-ram-reserve-bytes") + 1], str(16 * 1024**3))
        self.assertNotIn("--cache-ram-bytes", argv)
        denied = self.run_script(*args, env, options=opts, admit_script="raise SystemExit(1)\n")
        self.assertEqual(denied.returncode, 1)
        self.assertEqual(denied.stdout, "")
        for override in ({"HOS_GPU_CACHE_RAM_GIB": "0"}, {"HOS_GPU_CACHE_RAM_RESERVE_GIB": "15"},
                         {"HOS_GPU_CACHE_RAM_RESERVE_GIB": "-16"}, {"HOS_GPU_CACHE_RAM_RESERVE_GIB": "1025"},
                         {"HOS_GPU_CACHE_RAM_RESERVE_GIB": ""}):
            with self.subTest(override=override):
                bad = self.run_script(*args, dict(env, **override), options=opts, admit_script=admit)
                self.assertEqual(bad.returncode, 2, bad.stderr)
                self.assertEqual(bad.stdout, "")
        fixed = self.run_script(*args, {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CACHE_RAM_GIB": "8"})
        self.assertEqual(fixed.returncode, 0, fixed.stderr)
        argv = fixed.stdout.splitlines()
        self.assertEqual(argv[argv.index("--cache-ram-bytes") + 1], str(8 * 1024**3))
        self.assertNotIn("--cache-ram-reserve-bytes", argv)

    def test_native_stall_timeout_opt_in(self):
        name = "HOS_GPU_STALL_TIMEOUT_MS"
        option = "--stall-timeout-ms"
        for raw, expected in ((None, 0), ("", 0), ("0", 0), ("060000", 60000),
                              ("300000", 300000), ("2147483647", 2147483647)):
            env = {} if raw is None else {name: raw}
            with self.subTest(raw=raw):
                result = self.run_script("Daily/" + self.Q4_SHARD1, (self.Q4_SHARD1, self.Q4_SHARD2), env)
                self.assertEqual(result.returncode, 0, result.stderr)
                argv = result.stdout.splitlines()
                if expected:
                    self.assertEqual(argv[argv.index(option) + 1], str(expected))
                else:
                    self.assertNotIn(option, argv)
                with patch.object(hos, "host_env", return_value=env), contextlib.redirect_stdout(io.StringIO()) as out:
                    hos.gpu_profile()
                self.assertEqual(json.loads(out.getvalue())["stall_timeout_ms"], expected)

    def test_native_stall_timeout_rejects_bad_values(self):
        name = "HOS_GPU_STALL_TIMEOUT_MS"
        for raw in ("1", "59999", "-60000", "+60000", " 60000", "60e3", "60_000", "60000.0", "off",
                    "2147483648", "18446744073709551616"):
            with self.subTest(raw=raw):
                env = {name: raw}
                with self.assertRaisesRegex(ValueError, name):
                    hos.gpu_stall_timeout_ms(env)
                result = self.run_script("Daily/" + self.Q4_SHARD1, (self.Q4_SHARD1, self.Q4_SHARD2), env)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(name, result.stderr)

    def test_native_pending_limit_is_opt_in(self):
        name, option = "HOS_GPU_MAX_PENDING", "--max-pending"
        for raw, expected in ((None, None), ("1", 1), ("01", 1), ("16", 16)):
            with self.subTest(raw=raw):
                env = {} if raw is None else {name: raw}
                result = self.run_script("Daily/" + self.Q4_SHARD1, (self.Q4_SHARD1, self.Q4_SHARD2), env)
                self.assertEqual(result.returncode, 0, result.stderr)
                argv = result.stdout.splitlines()
                if expected is None:
                    self.assertNotIn(option, argv)
                else:
                    self.assertEqual(argv.count(option), 1)
                    self.assertGreater(argv.index(option), argv.index("llm"))
                    self.assertEqual(argv[argv.index(option) + 1], str(expected))
                self.assertNotIn("--max-pending-per-client", argv)
                self.assertNotIn("--request-timeout-ms", argv)
                with patch.object(hos, "host_env", return_value=env), contextlib.redirect_stdout(io.StringIO()) as out:
                    hos.gpu_profile()
                self.assertEqual(json.loads(out.getvalue())["max_pending"], expected)

    def test_invalid_native_pending_limit_fails_before_container_launch(self):
        name = "HOS_GPU_MAX_PENDING"
        for raw in ("", "0", "00", "17", "-1", "+1", " 1", "1\n", "1.0", "off", "١", "18446744073709551616"):
            with self.subTest(raw=raw):
                env = {name: raw}
                with patch.object(hos, "host_env", return_value=env), self.assertRaisesRegex(ValueError, name):
                    hos.gpu_profile()
                result = self.run_script("Daily/" + self.Q4_SHARD1, (self.Q4_SHARD1, self.Q4_SHARD2), env)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn(name, result.stderr)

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

    def test_opt_in_launch_passes_explicit_projector(self):
        shards = (self.SHARD1, self.SHARD2, "vision/mmproj-BF16.gguf")
        env = {"HOS_GPU_QUANTIZATION": "q8", "GUFO_MMPROJ_REL": "Daily/vision/mmproj-BF16.gguf",
               "HOS_GPU_CACHE_DISK_GIB": "1"}
        text_only, vision = self.run_script("Daily/" + self.SHARD1, shards, env,
                                           second_env={"HOS_GPU_VISION": "1"})
        self.assertEqual(text_only.returncode, 0, text_only.stderr)
        text_argv = text_only.stdout.splitlines()
        self.assertNotIn("--mmproj", text_argv)
        self.assertEqual(vision.returncode, 0, vision.stderr)
        vision_argv = vision.stdout.splitlines()
        self.assertEqual(vision_argv[vision_argv.index("--mmproj") + 1], "/models/Daily/vision/mmproj-BF16.gguf")
        self.assertNotEqual(next(arg for arg in text_argv if arg.endswith(":/cache:Z")),
                            next(arg for arg in vision_argv if arg.endswith(":/cache:Z")))

    def test_qualified_launch_defaults_to_configured_projector_only(self):
        projector = "Daily/vision/mmproj-BF16.gguf"
        for quant, context, slots, spec, path, vision, expect_projector in (
                ("q8", "262144", "1", "mtp", projector, None, True),
                ("q8", "262144", "01", "mtp", projector, None, True),
                ("q8", "262144", "1", "mtp", projector, "0", False),
                ("q8", "262144", "1", "mtp", projector, "", False),
                ("q8", "262144", "1", "mtp", "", None, False),
                ("q8", "262144", "1", "off", projector, None, False),
                ("q8", "262144", "1", "dflash2", projector, None, False),
                ("q8", "262144", "2", "mtp", projector, None, False),
                ("q8", "524288", "1", "mtp", projector, None, False),
                ("q4", "262144", "1", "mtp", projector, None, False)):
            with self.subTest(quant=quant, context=context, slots=slots, spec=spec, path=path, vision=vision):
                env = {"HOS_GPU_QUANTIZATION": quant, "HOS_GPU_CONTEXT": context, "HOS_GPU_SESSIONS": slots,
                       "GUFO_MMPROJ_REL": path}
                if vision is not None:
                    env["HOS_GPU_VISION"] = vision
                first, second = (self.SHARD1, self.SHARD2) if quant == "q8" else (self.Q4_SHARD1, self.Q4_SHARD2)
                result = self.run_script("Daily/" + first, (first, second, "vision/mmproj-BF16.gguf", "drafter.gguf"),
                                         env, speculative=spec, draft_rel="Daily/drafter.gguf")
                self.assertEqual(result.returncode, 0, result.stderr)
                argv = result.stdout.splitlines()
                self.assertEqual("--mmproj" in argv, expect_projector)
                if expect_projector:
                    self.assertEqual(argv[argv.index("--mmproj") + 1], "/models/" + projector)
        missing = self.run_script("Daily/" + self.SHARD1, (self.SHARD1, self.SHARD2),
                                  {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CONTEXT": "262144",
                                   "GUFO_MMPROJ_REL": projector})
        self.assertEqual(missing.returncode, 2, missing.stderr)
        self.assertEqual(missing.stdout, "")
        self.assertIn("Vision projector missing", missing.stderr)

    def test_text_profile_refuses_implicit_projector(self):
        for sidecar in ("mmproj-BF16.gguf", "../mmproj-BF16.gguf"):
            with self.subTest(sidecar):
                res = self.run_script("Daily/" + self.Q4_SHARD1, (self.Q4_SHARD1, self.Q4_SHARD2, sidecar))
                self.assertEqual(res.returncode, 2)
                self.assertIn("auto-discovered projector", res.stderr)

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
