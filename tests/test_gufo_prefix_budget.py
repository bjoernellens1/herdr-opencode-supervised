import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import Mock, patch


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

    def test_pressure_fixture_freezes_disjoint_catalogs_and_exact_target_replays(self):
        cases = list(PROBE["pressure_cases"]("controlled"))
        self.assertEqual(len(cases), 29)
        wave = [(name, body) for name, _, body in cases if name.startswith("fill_")]
        self.assertEqual(len(wave), 24)
        self.assertEqual(len({body["messages"][0]["content"].split()[0] for _, body in wave}), 24)
        hashes = PROBE["planned_inputs"]("controlled", True)
        self.assertEqual(hashes[0]["request_sha256"], hashes[2]["request_sha256"])
        self.assertEqual(hashes[0]["request_sha256"], hashes[-1]["request_sha256"])
        self.assertEqual(len({row["request_sha256"] for row in hashes}), 27)
        self.assertTrue(all(not body["cache_persist"] for _, _, body in cases))

    def test_pressure_log_only_counts_byte_and_record_events_in_fill_window(self):
        row = b"[cache] schema=component-cache-v1 event="
        settings = row + b"configured capacity_bytes=8589934592 disk_capacity_bytes=0\n"
        outside = row + b"retention action=2 reason=1 unique_bytes_freed=999\n"
        head = settings + outside
        fill = (row + b"retention action=2 reason=1 unique_bytes_freed=123 ledger_bytes=1000\n"
                + row + b"retention action=2 reason=2 unique_bytes_freed=888\n"
                + row + b"retention action=1 reason=2 unique_bytes_freed=0\n"
                + row + b"retention action=2 reason=3 unique_bytes_freed=777\n"
                + row + b"capture_refused reason=byte_capacity tokens=2990\n")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fixture.log"
            path.write_bytes(head + fill + outside)
            result = PROBE["retention_pressure"](path, len(head), len(head) + len(fill))
        self.assertEqual(result, {"byte_evictions": 1, "byte_evicted_bytes": 123, "record_pressure_events": 2,
                                  "byte_refusals": 1, "configured_ram_bytes": 8 << 30, "configured_disk_bytes": 0})

    def test_pressure_probe_uses_counted_gufo_measurement_and_brackets_fill_before_replay(self):
        calls = []
        record = b"[cache] schema=component-cache-v1 event=retention action=2 reason=1 unique_bytes_freed=7\n"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fixture.log"
            path.touch()

            def measure(_port, _timeout, name, _peer, _body, counts, *, cache_details):
                self.assertTrue(cache_details)
                calls.append((name, counts))
                with path.open("ab") as stream:
                    stream.write(record)
                return {"status": "measured", "case": name}

            check = Mock()
            with patch.dict(PROBE["PREFIX"], measure=measure):
                result = PROBE["pressure_probe"](18080, "controlled", check, path)
            self.assertEqual(check.call_count, 29)
            self.assertEqual(len({id(counts) for _, counts in calls}), 1)
            self.assertEqual(result["pressure"]["byte_evictions"], 25)
            self.assertEqual(result["pressure"]["byte_evicted_bytes"], 175)

    def test_pressure_comparison_needs_reuse_difference_and_byte_limit_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            frozen_inputs(base / "campaign")
            root = base / "pair"
            plan = PROBE["prepare"](HOS, base / "campaign", root, "controlled", 16, "mtp", pressure=True)
            self.assertEqual(plan["fixture"], PROBE["PRESSURE_FIXTURE"])
            fixed, dynamic = [fake_result(arm, plan) for arm in ("fixed", "dynamic")]
            for run in (fixed, dynamic):
                arm = run["arm"]
                run["probe"]["pressure"] = {"byte_evictions": int(arm == "fixed"), "byte_evicted_bytes": 123 if arm == "fixed" else 0,
                                              "byte_refusals": 0, "record_pressure_events": 0,
                                              "configured_ram_bytes": (8 if arm == "fixed" else 36) << 30,
                                              "configured_disk_bytes": 0}
                for row in run["probe"]["cases"]:
                    name = row["case"]
                    warm = name == "target_warm" or (name == "target_probe" and arm == "dynamic")
                    tokens = 24 if name.endswith("displacement") else 2980
                    row.update(rendered_input_tokens=tokens, prompt_tokens=tokens,
                               cache_n=tokens - 4 if warm else 0, prompt_n=4 if warm else tokens,
                               cache_restore_bytes=4096 if warm else 0, cache_disk_hit=False)
                PROBE["write_json"](root / f"{arm}.json", run)
            measured = PROBE["compare"](root)["pressure"]
            self.assertEqual(measured["outcome"], "dynamic_restored_target_after_fixed_byte_eviction")
            fixed["probe"]["pressure"]["record_pressure_events"] = 1
            (root / "fixed.json").write_text(json.dumps(fixed))
            measured = PROBE["compare"](root)["pressure"]
            self.assertEqual(measured["outcome"], "inconclusive")
            self.assertFalse(measured["gates"]["no_record_limit_evidence"])
            fixed["probe"]["pressure"]["record_pressure_events"] = 0
            fixed["probe"]["pressure"]["byte_evicted_bytes"] = 0
            (root / "fixed.json").write_text(json.dumps(fixed))
            self.assertEqual(PROBE["compare"](root)["pressure"]["outcome"], "inconclusive")

    def test_native_terminal_collects_ram_restore_fields_only_when_requested(self):
        def frame(event):
            return b"data: " + json.dumps(event).encode() + b"\n\n"

        response = frame({"choices": [{"finish_reason": "stop"}]}) + frame({"choices": [],
            "timings": {"cache_n": 2980, "prompt_n": 0}, "usage": {"prompt_tokens": 2980, "completion_tokens": 8,
            "total_tokens": 2988, "gufo": {"cache_restore_bytes": 4096, "cache_disk_hit": False}}}) + b"data: [DONE]\n\n"
        parse = PROBE["PREFIX"]["read_native_timings"]
        self.assertNotIn("cache_restore_bytes", parse(response))
        actual = parse(response, cache_details=True)
        self.assertEqual(actual["cache_restore_bytes"], 4096)
        self.assertIs(actual["cache_disk_hit"], False)
