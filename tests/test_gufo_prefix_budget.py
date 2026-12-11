import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
PROBE = runpy.run_path(str(ROOT / "docs/bench/gufo-prefix-budget.py"))
HOS = runpy.run_path(str(ROOT / "scripts/hos"))


def frozen_inputs(root):
    profiles = root / "profiles"
    profiles.mkdir(parents=True)
    common = {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CONTEXT": "262144", "HOS_GPU_SESSIONS": "1",
              "HOS_GPU_CACHE_RAM_GIB": "0", "HOS_GPU_CACHE_DISK_GIB": "0", "HOS_GPU_THINK": "auto",
              "HOS_GPU_VISION": "0", "GUFO_MODEL_REL": "Qwen4-UD-Q8_K_XL-00001-of-00002.gguf",
              "GUFO_MODEL_DIR": '"$HOME/.local/share/hos/models"', "GUFO_DRAFT_REL": "draft.gguf",
              "GUFO_IMAGE": "registry.invalid/gufo@sha256:" + "a" * 64}
    for name, mode in (("q8-mtp.env", "mtp"), ("q8.env", "dflash2")):
        (profiles / name).write_text('source "$HOME/.config/hos/host.env"\n' + "".join(
            f"{key}={value}\n" for key, value in dict(common, GUFO_SPECULATIVE=mode).items()))


def fake_result(arm, pair):
    admission = pair["profiles"][arm]["minimum_start_available_gib"]
    cases = [dict(identity, status="measured", rendered_input_tokens=200, prompt_tokens=200,
                  cache_n=0 if index == 0 else 170, prompt_n=200 if index == 0 else 30, elapsed_s=1,
                  native_ttft_ms=500 if arm == "fixed" else 420) for index, identity in enumerate(pair["input_plan"])]
    return {"arm": arm, "build": PROBE["BUILD"], "profile_sha256": pair["profiles"][arm]["sha256"],
            "cleanup_verified": True, "memory": {"start_gib": admission, "minimum_required_start_gib": admission,
                                                 "minimum_gib": 20, "ready_gib": 30, "after_unload_gib": 90,
                                                 "samples": 10, "error": None},
            "probe": {"fixture": pair["fixture"], "run_id": pair["run_id"], "cases": cases,
                      "gates": {"cold_bypass": True, "same_session_reuse": True}}}


class PrefixBudgetTests(unittest.TestCase):
    def test_prepare_freezes_cache_mode_only_for_each_supported_speculation_mode(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            frozen_inputs(base / "campaign")
            for mode, estimated in (("mtp", [90, 82]), ("dflash2", [92, 84])):
                with self.subTest(mode=mode):
                    root = base / mode
                    plan = PROBE["prepare"](HOS, base / "campaign", root, "fixed-id", 16, mode)
                    self.assertEqual(plan["speculative"], mode)
                    self.assertEqual(len(plan["input_plan"]), 4)
                    self.assertEqual(plan["input_plan"][1]["request_sha256"], plan["input_plan"][2]["request_sha256"])
                    fixed, dynamic = [dict(line.split("=", 1) for line in (root / f"{arm}.env").read_text().splitlines())
                                      for arm in ("fixed", "dynamic")]
                    self.assertEqual(fixed.pop("HOS_GPU_CACHE_RAM_GIB"), "8")
                    self.assertEqual(dynamic.pop("HOS_GPU_CACHE_RAM_RESERVE_GIB"), "16")
                    self.assertEqual(fixed, dynamic)
                    self.assertEqual(fixed["HOS_GPU_CACHE_DISK_GIB"], "0")
                    self.assertEqual([x["minimum_start_available_gib"] for x in plan["profiles"].values()], estimated)

    def test_complete_pair_rejects_input_or_memory_evidence_drift(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            frozen_inputs(base / "campaign")
            root = base / "pair"
            plan = PROBE["prepare"](HOS, base / "campaign", root, "fixed-id", 16, "mtp")
            fixed, dynamic = [fake_result(arm, plan) for arm in ("fixed", "dynamic")]
            PROBE["write_json"](root / "fixed.json", fixed)
            PROBE["write_json"](root / "dynamic.json", dynamic)
            self.assertEqual(PROBE["compare"](root)["cases"][0]["dynamic_minus_fixed_native_ttft_ms"], -80)
            dynamic["probe"]["cases"][0].update(rendered_input_tokens=201, prompt_tokens=201)
            (root / "dynamic.json").write_text(json.dumps(dynamic))
            with self.assertRaisesRegex(ValueError, "Rendered input size differs"):
                PROBE["compare"](root)
            dynamic["probe"]["cases"][0].update(rendered_input_tokens=200, prompt_tokens=200)
            dynamic["probe"]["cases"][0]["cache_n"] = 1
            (root / "dynamic.json").write_text(json.dumps(dynamic))
            with self.assertRaisesRegex(ValueError, "cold bypass unexpectedly reused"):
                PROBE["compare"](root)
            dynamic["probe"]["cases"][0]["cache_n"] = 0
            dynamic["memory"]["minimum_gib"] = 15.9
            (root / "dynamic.json").write_text(json.dumps(dynamic))
            with self.assertRaisesRegex(ValueError, "memory evidence"):
                PROBE["compare"](root)

    def test_live_arm_refuses_before_service_access_without_both_locks(self):
        lock_check = Mock(side_effect=RuntimeError("leases required"))
        with self.assertRaisesRegex(RuntimeError, "leases required"):
            PROBE["run_arm"]({"require_exclusive_experiment_fds": lock_check}, Path("/unused"), "dynamic")
        lock_check.assert_called_once()
