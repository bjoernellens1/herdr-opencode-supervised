import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest


FIXTURE = Path(__file__).resolve().parents[1] / "docs" / "bench" / "gufo-stall-pack.py"
PACK = runpy.run_path(str(FIXTURE))


class GufoStallPack(unittest.TestCase):
    def test_historical_evidence_has_only_the_eight_observed_completions(self):
        evidence = PACK["historical_evidence"]()
        completed = [row for row in evidence["requests"] if row["completion"] is not None]
        self.assertEqual([row["request"] for row in completed], [f"r{i}" for i in range(3, 11)])
        self.assertEqual(completed[-1]["completion"]["cached_tokens"], 19823)
        self.assertEqual(completed[-1]["completion"]["prompt_tokens"], 25276)
        last = evidence["requests"][-1]
        self.assertEqual((last["request"], last["body_bytes"], last["completion"]), ("r11", 91414, None))
        events = evidence["adjacent_unattributed_cache_events"]
        self.assertEqual((events[0]["selected_tokens"], events[1]["to"]), (25500, 25874))
        self.assertEqual(events[-2]["reason"], "min_step")
        self.assertEqual(events[-1]["payload_bytes"], 671490832)

    def test_pack_sizes_append_only_history_and_one_field_controls(self):
        build = PACK["synthetic_requests"]
        baseline = dict(build("same-fixture", 100000, "baseline"))
        for control, field in (("no-persist", "cache_persist"), ("no-reuse", "cache_prompt")):
            changed = dict(build("same-fixture", 100000, control))
            for case, body in baseline.items():
                with self.subTest(case=case, control=control):
                    self.assertEqual(changed[case], {**body, field: False})
        previous = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "pack"
            self.assertEqual(PACK["main"](["--run-id", "same-fixture", "--cold-bytes", "100000", "--out", str(root)]), 0)
            manifest = json.loads((root / "manifest.json").read_text())
            expected = {row["request"]: row["body_bytes"] for row in manifest["observed"]["requests"]}
            for row in manifest["files"]:
                case = row["case"]
                raw = (root / row["path"]).read_bytes()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), row["sha256"])
                self.assertEqual(baseline[case], json.loads(raw))
                self.assertEqual(len(raw), expected.get(case, 100000))
                if case != "cold-progress":
                    messages = baseline[case]["messages"]
                    self.assertEqual(messages[:len(previous)], previous)
                    previous = messages

    def test_runtime_requires_one_slot_q4_and_exact_control_flags(self):
        model = "q4/Qwen4-UD-Q4_K_XL-00001-of-00002.gguf"
        props = {"model_alias": "hos-qwen4", "model_path": "/models/" + model, "total_slots": 1,
                 "default_generation_settings": {"n_ctx": 524288}, "modalities": {"vision": False},
                 "build_info": "gufo 0.41.0"}
        common = ["--model", "/models/" + model, "--served-model-name", "hos-qwen4", "--context", "524288",
                  "--sessions", "1", "--think", "off", "--speculative", "mtp",
                  "--cache-ram-bytes", str(12 << 30)]
        disk = ["--cache-disk", "/cache", "--cache-disk-bytes", str(64 << 30)]
        validate = PACK["validate_runtime"]
        validate("baseline", model, common + disk, props)
        validate("disk-off", model, common, props)
        validate("watchdog", model, common + disk + ["--stall-timeout-ms", "300000"], props)
        for arm, args in (("disk-off", common + disk), ("watchdog", common + disk),
                          ("mtp-off", common + disk), ("baseline", common + disk + ["--mmproj", "unused"])):
            with self.subTest(arm=arm), self.assertRaises(ValueError):
                validate(arm, model, args, props)
        with self.assertRaisesRegex(ValueError, "/props"):
            validate("baseline", model, common + disk, {**props, "total_slots": 2})

    def test_preflight_refuses_before_service_access_without_inherited_leases(self):
        with tempfile.TemporaryDirectory() as runtime:
            env = {"PATH": os.environ["PATH"], "XDG_RUNTIME_DIR": runtime}
            result = subprocess.run([sys.executable, str(FIXTURE), "--verify-arm", "baseline",
                                     "--invocation", "a" * 32], env=env, text=True,
                                    capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn("requires inherited hos experiment --exclusive leases", result.stderr)

    def test_stream_summary_separates_cold_progress_and_heartbeat_only_stall(self):
        summarize = PACK["summarize_stream"]
        cold = io.BytesIO(
            b': keepalive\n\n'
            b'data: {"prompt_progress":{"processed":500}}\n\n'
            b'data: {"prompt_progress":{"processed":500}}\n\n'
            b'data: {"prompt_progress":{"processed":1000}}\n\n'
            b'data: {"choices":[{"delta":{"reasoning_content":"private fixture reasoning"}}]}\n\n'
            b'data: {"timings":{"cache_n":0,"prompt_n":1000,"predicted_n":12}}\n\n'
            b'data: [DONE]\n\n')
        summary = summarize(cold)
        self.assertTrue(summary["complete"])
        self.assertEqual((summary["heartbeats"], summary["prefill_updates"], summary["last_prefill_tokens"]),
                         (1, 2, 1000))
        self.assertEqual(summary["timings"]["cache_n"], 0)
        self.assertNotIn("private", json.dumps(summary))
        stalled = io.BytesIO(
            b': keepalive\n\n: keepalive\n\ndata: {"error":{"code":"device_lost","message":"private"}}\n\n')
        summary = summarize(stalled)
        self.assertFalse(summary["complete"])
        self.assertIsNone(summary["last_progress_s"])
        self.assertEqual(summary["error_code"], "device_lost")
        self.assertNotIn("private", json.dumps(summary))

    def test_native_prefill_high_water_uses_elapsed_time_from_advancing_valid_frames(self):
        def progress(processed, elapsed, **fields):
            return b"data: " + json.dumps({"prompt_progress": {
                "total": 216000, "cache": 0, "processed": processed, "time_ms": elapsed, **fields,
            }}).encode() + b"\n\n"

        rows = (progress(0, 0), progress(1024, 410), progress(1024, 69000), progress(2048, 68000, cache=1024),
                progress(216001, 71000), progress(216000, 74991),
                b'data: {"choices":[{"delta":{"content":"synthetic private output"}}]}\n\n',
                progress(216000, 95000), b"data: [DONE]\n\n")
        result = PACK["summarize_stream"](io.BytesIO(b"".join(rows)))
        self.assertTrue(result["complete"])
        self.assertEqual(result["native_prefill"], {"total": 216000, "cache": 0, "processed": 216000,
                                                   "first_ms": 410, "last_ms": 74991, "updates": 2})
        self.assertNotIn("synthetic private output", json.dumps(result))
