from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "docs/bench/npu-qualification.py"
SPEC = importlib.util.spec_from_file_location("npu_qualification", PATH)
PROBE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(PROBE)


class VisibleNpuHoldersTests(unittest.TestCase):
    def test_device_probe_distinguishes_busy_empty_and_failed(self):
        device = Path("/dev/null")
        for code, stdout, stderr, state, count in (
                (0, b" 17 21 21", b"/dev/null: mm\n", "busy", 2),
                (1, b"", b"", "no_visible_holders", 0),
                (1, b"", b"cannot stat", "unavailable", None),
                (2, b"", b"", "unavailable", None),
                (0, b"", b"", "unavailable", None),
                (0, b"unexpected", b"", "unavailable", None)):
            with self.subTest(state=state, stdout=stdout, stderr=stderr), \
                    patch.object(PROBE, "NPU_DEVICE", device), patch.object(PROBE.subprocess, "run") as run:
                run.return_value = SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)
                result = PROBE.visible_npu_holders()
                self.assertEqual((result["state"], result["holder_count"]), (state, count))
                self.assertEqual(run.call_args.args, (["fuser", str(device)],))
                self.assertEqual(run.call_args.kwargs["timeout"], 5)
                self.assertNotIn("pids", result)

    def test_missing_device_and_probe_failure_never_look_empty(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(PROBE, "NPU_DEVICE", Path(temp) / "missing"), \
                patch.object(PROBE.subprocess, "run") as run:
            self.assertEqual(PROBE.visible_npu_holders()["reason"], "device_unavailable")
            run.assert_not_called()
        with patch.object(PROBE, "NPU_DEVICE", Path("/dev/null")), patch.object(PROBE.subprocess, "run") as run:
            for error, reason in ((FileNotFoundError(), "probe_unavailable"),
                                  (subprocess.TimeoutExpired("fuser", 5), "probe_timeout")):
                with self.subTest(reason=reason):
                    run.side_effect = error
                    result = PROBE.visible_npu_holders()
                    self.assertEqual((result["state"], result["reason"]), ("unavailable", reason))


class NpuQualificationTests(unittest.TestCase):
    def setUp(self):
        self.clear = {"device": str(PROBE.NPU_DEVICE), "state": "no_visible_holders", "holder_count": 0}
        self.holders = self.enterContext(patch.object(PROBE, "visible_npu_holders", return_value=self.clear))

    def test_preflight_validates_installed_profiles_and_model_dependency(self):
        hos = PROBE.load_script("npu_qualification_test_hos", ROOT / "scripts/hos")
        manifest, config = PROBE.read_json(PROBE.MANIFEST), PROBE.read_json(ROOT / "config/opencode.json")
        inventory = PROBE.catalog("  - qwen3.5:4b ✅\n  - inkling-2:mini ⏬\n"
                                  "  - inkling-2-dflash2:mini ✅ (requires inkling-2:mini)\n")
        result = PROBE.preflight(hos, manifest, config, config, inventory)
        self.assertEqual(len(result["initial_trials"]), 4)
        self.assertTrue(result["profiles"]["light"]["model_listed_installed"])
        self.assertTrue(result["profiles"]["light"]["installed_config_matches"])
        self.assertFalse(result["profiles"]["fast"]["dependency_listed_installed"])
        self.assertIsNone(result["profiles"]["quality"]["model_listed_installed"])
        self.assertEqual(result["profiles"]["quality"]["limit"]["context"], 32768)
        config["providers"]["hos-npu"]["models"]["light"]["modelID"] = "wrong"
        with self.assertRaisesRegex(ValueError, "model or context mismatch"):
            PROBE.preflight(hos, manifest, config)

    def test_scoring_links_cold_and_warm_native_evidence_and_checks_actual_scope(self):
        hos = PROBE.load_script("npu_score_test_hos", ROOT / "scripts/hos")
        manifest, config = PROBE.read_json(PROBE.MANIFEST), PROBE.read_json(ROOT / "config/opencode.json")
        profiles = PROBE.preflight(hos, manifest, config)["profiles"]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "run"
            with redirect_stdout(io.StringIO()):
                PROBE.prepare(root, manifest)
            self.assertEqual(len(list(root.glob("*/turn1.txt"))), 4)
            task = manifest["tasks"]["light-editor"]
            self.assertIn(task["continuation_key"], (root / "light/turn1.txt").read_text())
            self.assertNotIn(task["continuation_key"], (root / "light/turn2.txt").read_text())
            checkout = root / "light/source"
            (checkout / "policy.txt").write_text(task["expected_edit"]["text"])
            native = root / "light/native"
            native.mkdir()
            turns = []
            for turn in (1, 2):
                identity = {"session_id": "same-session", "service_epoch": "same-epoch", "wall_s": 2.0,
                            "identity_source": f"fixture-turn{turn}"}
                PROBE.write_json(native / f"turn{turn}-identity.json", dict(identity, exit_code=0,
                                                                            tracked_diff_sha256="same-diff"))
                turns.append(identity)
            first = dict(turns[0], answer=task["answer"])
            warm = dict(turns[1], answer={"continuation_key": task["continuation_key"]}, tool_calls=0,
                        cached_tokens=7, prompt_tokens=8, usage_source="fixture-provider-usage")
            obs = {"light": {"role": "light-editor", "model": "qwen3.5:4b", "reviewer": "fixture-checker",
                             "first": first, "warm": warm}}
            report = PROBE.score(root, manifest, profiles, obs)
            self.assertTrue(report["light"]["accepted"])
            self.assertEqual(report["light"]["first_cache"]["status"], "unavailable")
            self.assertEqual(report["light"]["warm_cache"]["status"], "reuse_reported")
            self.assertEqual(report["quality"]["status"], "unrecorded")
            warm["session_id"] = "wrong-session"
            with self.assertRaisesRegex(ValueError, "differs from the native turn"):
                PROBE.score(root, manifest, profiles, obs)
            warm["session_id"] = "same-session"
            (checkout / "src/router.py").write_text("unrelated change")
            self.assertFalse(PROBE.score(root, manifest, profiles, obs)["light"]["scope_passed"])

    def test_native_launch_refuses_before_service_calls_without_lease_or_local_model(self):
        host = Mock()
        with self.assertRaisesRegex(ValueError, "requires the fast documenter trial"):
            PROBE.run_one(host, "light", "light-editor", Path("/unused"), "opencode", {}, lean_documenter=True)
        self.assertEqual(host.mock_calls, [])
        host.require_exclusive_experiment_fds.side_effect = RuntimeError("no inherited leases")
        with self.assertRaisesRegex(RuntimeError, "no inherited leases"):
            PROBE.run_one(host, "light", "light-editor", Path("/unused"), "opencode", {})
        host.ctl.assert_not_called()
        host.select_npu_model.assert_not_called()
        host.require_exclusive_experiment_fds.side_effect = None
        with self.assertRaisesRegex(RuntimeError, "required local models"):
            PROBE.run_one(host, "fast", "documenter", Path("/unused"), "opencode",
                          {"model_listed_installed": True, "dependency": "inkling-2:mini",
                           "dependency_listed_installed": False})
        host.ctl.assert_not_called()

    def test_holder_guards_leave_trial_unused_and_restore_selection(self):
        manifest = PROBE.read_json(PROBE.MANIFEST)
        busy = {**self.clear, "state": "busy", "holder_count": 2}
        unavailable = {**self.clear, "state": "unavailable", "holder_count": None, "reason": "probe_error"}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "run"
            with redirect_stdout(io.StringIO()):
                PROBE.prepare(root, manifest)
            for name, observations, error in (("initial", [busy], "2 visible holder"),
                                              ("recheck-busy", [self.clear, busy], "2 visible holder"),
                                              ("recheck-unavailable", [self.clear, unavailable], "holder check unavailable")):
                with self.subTest(name=name):
                    host, _ = self.managed_host(Path(temp) / name)
                    host.NPU_PROFILES = {"quality": "qwen4:35b-a3b"}
                    host.local_env.return_value = {}
                    host.local_opencode_config.return_value = {"model": "hos-npu/quality"}
                    selection = host.STATE / "npu.env"
                    selection.write_bytes(b"FLM_MODEL=qwen3.5:4b\r\n")
                    selection.chmod(0o640)
                    self.holders.reset_mock(side_effect=True)
                    self.holders.side_effect = observations
                    with self.assertRaisesRegex(RuntimeError, error):
                        PROBE.run_one(host, "quality", "explorer", root, "opencode",
                                      {"model_listed_installed": True, "dependency": None})
                    self.assertEqual(self.holders.call_count, len(observations))
                    self.assertEqual(host.select_npu_model.call_count, len(observations) - 1)
                    self.assertFalse(any(call.args[0] != "show" for call in host.ctl.call_args_list))
                    host.run_child.assert_not_called()
                    host.stop.assert_not_called()
                    self.assertFalse((root / "quality/native").exists())
                    self.assertEqual(selection.read_bytes(), b"FLM_MODEL=qwen3.5:4b\r\n")
                    self.assertEqual(selection.stat().st_mode & 0o777, 0o640)

    def test_cache_distinguishes_explicit_zero_and_missing(self):
        self.assertEqual(PROBE.cache_evidence({"cached_tokens": 0, "prompt_tokens": 19,
                                               "usage_source": "provider"})["status"], "zero_reported")
        self.assertEqual(PROBE.cache_evidence({})["status"], "unavailable")
        with self.assertRaisesRegex(ValueError, "native counts"):
            PROBE.cache_evidence({"cached_tokens": 0, "prompt_tokens": 5})

    def test_native_session_rejects_mixed_sessions(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fixture.jsonl"
            path.write_text("\n".join(json.dumps({"sessionID": session}) for session in ("same", "same")))
            self.assertEqual(PROBE.native_session(path), "same")
            with path.open("a") as stream:
                stream.write('\n{"sessionID":"other"}\n')
            with self.assertRaisesRegex(ValueError, "Exactly one native"):
                PROBE.native_session(path)

    def managed_host(self, state_dir, start_error=None):
        host = Mock()
        host.STATE = state_dir
        state_dir.mkdir()
        host.assert_off = Mock()
        host.unit.return_value = "hos-npu.service"
        state = {"activity": "inactive", "epoch": ""}

        def ctl(operation, *args):
            if operation == "show":
                return SimpleNamespace(stdout=f"ActiveState={state['activity']}\nInvocationID={state['epoch']}\n")
            self.assertEqual((operation, *args), ("start", "hos-npu.service"))
            state.update(activity="active", epoch="a" * 32)
            if start_error:
                raise start_error

        def select(model):
            selection = host.STATE / "npu.env"
            selection.write_text(f"FLM_MODEL={model}\n")
            selection.chmod(0o600)

        def stop(backend):
            self.assertEqual(backend, "npu")
            self.assertEqual(state["epoch"], "a" * 32)
            state.update(activity="inactive", epoch="")

        host.ctl.side_effect = ctl
        host.select_npu_model.side_effect = select
        host.stop.side_effect = stop
        return host, state

    def test_native_runner_reuses_session_and_owns_only_selected_npu_service(self):
        manifest = PROBE.read_json(PROBE.MANIFEST)
        for profile, role, model, lean in (("quality", "explorer", "qwen4:35b-a3b", False),
                                            ("fast", "documenter", "inkling-2-dflash2:mini", True)):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as temp:
                self.holders.reset_mock()
                self.verify_two_turn_trial(Path(temp), manifest, profile, role, model, lean)

    def verify_two_turn_trial(self, temp, manifest, profile, role, model, lean):
        host, _ = self.managed_host(temp / "runtime")
        host.NPU_PROFILES = {profile: model}
        host.local_env.return_value = {}
        host.local_opencode_config.return_value = {"model": f"hos-npu/{profile}"}
        host.load_base_agent.return_value = {"permissions": [{"action": "read", "resource": "*", "effect": "allow"}]}
        host.require_opencode_v2.return_value = "opencode v2.5.1"

        def fake_child(args, *, stdout, **kwargs):
            stdout.write('{"sessionID":"observed-session"}\n')
            return 0

        host.run_child.side_effect = fake_child
        root = temp / "run"
        with redirect_stdout(io.StringIO()):
            PROBE.prepare(root, manifest)
        result = PROBE.run_one(host, profile, role, root, "opencode",
                               {"model_listed_installed": True, "dependency": None}, lean_documenter=lean)
        first, warm = host.run_child.call_args_list
        self.assertNotIn("--session", first.args[0])
        self.assertEqual(warm.args[0][-3:-1], ["--session", "observed-session"])
        isolated = PROBE.read_json(root / profile / "native/config/opencode/opencode.json")
        self.assertEqual(list(isolated["providers"]), ["hos-npu"])
        for call in (first, warm):
            overlay = json.loads(call.kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(call.kwargs["timeout"], 180 if lean else 600)
            if lean:
                self.assertEqual(overlay["agents"]["hos-documenter"]["permissions"], [
                    {"action": "read", "resource": "*", "effect": "allow"},
                    {"action": "shell", "resource": "*", "effect": "deny"},
                ])
                self.assertEqual(overlay["agents"]["hos-documenter"]["system"], PROBE.LEAN_DOCUMENTER_SYSTEM)
            else:
                self.assertNotIn("agents", overlay)
        self.assertEqual({row["service_epoch"] for row in result["turns"]}, {"a" * 32})
        self.assertEqual(self.holders.call_count, 2)
        host.require_exclusive_experiment_fds.assert_called_once()
        host.select_npu_model.assert_called_once_with(model)
        host.ready.assert_called_once_with("npu", model)
        host.stop.assert_called_once_with("npu")

        self.assertFalse((host.STATE / "npu.env").exists())

    def test_selection_bytes_and_mode_restore_after_readiness_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            host, _ = self.managed_host(Path(temp) / "runtime")
            selection = host.STATE / "npu.env"
            original = b"# selecting qwen on the original test\r\nFLM_MODEL=qwen3.5:4b\r\n# no trailing newline"
            selection.write_bytes(original)
            selection.chmod(0o640)
            host.ready.side_effect = RuntimeError("initialization failed")
            with self.assertRaisesRegex(RuntimeError, "initialization failed"):
                with PROBE.owned_npu_invocation(host, "qwen4:35b-a3b"):
                    self.fail("failed readiness reached inference")
            host.stop.assert_called_once_with("npu")
            self.assertEqual(selection.read_bytes(), original)
            self.assertEqual(selection.stat().st_mode & 0o777, 0o640)

    def test_start_timeout_cleans_up_own_new_session_and_restores_absence(self):
        with tempfile.TemporaryDirectory() as temp:
            host, _ = self.managed_host(Path(temp) / "runtime", subprocess.TimeoutExpired("systemctl", 90))
            with self.assertRaises(subprocess.TimeoutExpired):
                with PROBE.owned_npu_invocation(host, "qwen4:35b-a3b"):
                    self.fail("start timeout reached inference")
            host.ready.assert_not_called()
            host.stop.assert_called_once_with("npu")
            self.assertFalse((host.STATE / "npu.env").exists())

    def test_cleanup_refuses_replaced_service_and_restores_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            host, systemd = self.managed_host(Path(temp) / "runtime")
            original = b"FLM_MODEL=qwen3.5:4b\n"
            selection = host.STATE / "npu.env"
            selection.write_bytes(original)
            with self.assertRaisesRegex(RuntimeError, "another service invocation"):
                with PROBE.owned_npu_invocation(host, "qwen4:35b-a3b"):
                    systemd.update(activity="active", epoch="b" * 32)
                    PROBE.require_invocation(host, "a" * 32)
            host.stop.assert_not_called()
            self.assertEqual(selection.read_bytes(), original)

    def test_preexisting_active_service_refused_without_touching_selection(self):
        with tempfile.TemporaryDirectory() as temp:
            host, systemd = self.managed_host(Path(temp) / "runtime")
            systemd.update(activity="active", epoch="b" * 32)
            with self.assertRaisesRegex(RuntimeError, "became active before the trial"):
                with PROBE.owned_npu_invocation(host, "qwen4:35b-a3b"):
                    self.fail("foreign invocation reached inference")
            host.stop.assert_not_called()
            host.select_npu_model.assert_not_called()
