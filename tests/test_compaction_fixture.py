import fcntl
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


FIXTURE = Path(__file__).resolve().parents[1] / "scripts" / "hos-bench-compaction"
NATIVE = os.environ.get("HOS_TEST_OPENCODE")


class FixtureQualification(unittest.TestCase):
    def test_recall_diagnostics_distinguish_format_and_content_without_recording_text(self):
        fixture = runpy.run_path(str(FIXTURE))
        score, expected = fixture["recall_result"], fixture["EXPECTED"]
        exact = json.dumps(expected)
        self.assertEqual(score(exact)["status"], "exact")
        self.assertEqual(score(f"```json\n{exact}\n```"), {"facts_present": 5, "status": "code_fence"})
        self.assertEqual(score(" ")["status"], "empty")
        mismatch = score(json.dumps({**expected, "revision": "fake-revision", "additional": "private value"}))
        self.assertEqual(mismatch, {"facts_present": 4, "status": "mismatch",
                                    "mismatched_fields": ["revision"], "unexpected_field_count": 1})

    def test_experiment_lease_requires_both_inherited_lock_files(self):
        verify = runpy.run_path(str(FIXTURE))["verify_experiment_lease"]
        with tempfile.TemporaryDirectory() as runtime, patch.dict(os.environ, XDG_RUNTIME_DIR=runtime):
            state = Path(runtime) / "hos"
            state.mkdir()
            with (state / "gpu.lock").open("w") as gpu, (state / "experiment-gpu.lock").open("w") as experiment:
                with self.assertRaisesRegex(ValueError, "inherited HOS GPU experiment"):
                    verify()
                fcntl.flock(gpu.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(ValueError, "inherited HOS GPU experiment"):
                    verify()
                fcntl.flock(experiment.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                verify()

    def test_candidate_requires_actual_pinned_model_properties(self):
        verify = runpy.run_path(str(FIXTURE))["validate_candidate_props"]
        props = {"model_alias": "hos-qwen4", "total_slots": 1, "modalities": {"vision": False},
                 "model_path": "/models/Qwen4-UD-Q8_K_XL.gguf", "build_info": "gufo 0.41.0",
                 "default_generation_settings": {"n_ctx": 524288}}
        verify(props)
        for fields in ({"total_slots": 2}, {"modalities": {"vision": True}}, {"build_info": "gufo 0.40.0"},
                       {"default_generation_settings": {"n_ctx": 262144}}, {"model_path": "Q4.gguf"}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "pinned Q8 512K"):
                verify({**props, **fields})

    def test_managed_invocation_needs_the_requested_effective_speculation(self):
        verify = runpy.run_path(str(FIXTURE))["verify_managed_speculation"]
        invocation = "a" * 32
        profile = "/private/candidate.env"
        unit = f"ActiveState=active\nInvocationID={invocation}\nMainPID=101\n"
        mtp = b"podman\0--speculative\0mtp\0"
        dflash = b"podman\0--speculative\0dflash2\0--dflash-model\0/models/drafter.gguf\0"
        for expected, argv, valid in (
                ("mtp", mtp, True), ("dflash2", dflash, True), ("mtp", dflash, False),
                ("dflash2", mtp, False), ("mtp", mtp + b"--speculative\0mtp\0", False),
                ("mtp", mtp + b"--dflash-model\0/models/drafter.gguf\0", False),
                ("dflash2", b"podman\0--speculative\0dflash2\0", False)):
            with self.subTest(expected=expected, argv=argv), patch.dict(os.environ, HOS_HOST_ENV=profile), \
                    patch.object(subprocess, "check_output", return_value=unit), \
                    patch.object(Path, "read_bytes", side_effect=[os.fsencode(f"HOS_HOST_ENV={profile}\0"), argv]):
                if valid:
                    verify(invocation, expected)
                else:
                    with self.assertRaisesRegex(ValueError, "requested .* speculation"):
                        verify(invocation, expected)

    def test_long_prompt_must_be_measured_on_successful_fill_before_compaction(self):
        qualifies = runpy.run_path(str(FIXTURE))["long_fill_before_compaction"]
        fill = {"phase": "fill", "upstream_status": 200, "prompt_tokens": 110001}
        compact = {**fill, "phase": "compact"}
        self.assertTrue(qualifies([fill, compact]))
        for rows in ([compact, fill], [compact], [{**fill, "upstream_status": 429}],
                     [{**fill, "prompt_tokens": 100000}], [{**fill, "prompt_tokens": "110001"}],
                     [{**fill, "upstream_status": None}]):
            with self.subTest(rows=rows):
                self.assertFalse(qualifies(rows))

    @unittest.skipUnless(NATIVE, "set HOS_TEST_OPENCODE to the actual OpenCode V2 executable")
    def test_native_512k_stages_reach_provider_before_compaction(self):
        fixture = runpy.run_path(str(FIXTURE))
        profile = {"opencode": {
            "providers": {"hos-gpu": {"models": {"worker": {
                "limit": {"context": 524288, "input": 507904, "output": 16384},
            }}, "settings": {}}},
            "compaction": {"auto": True, "background": False, "buffer": "15%", "keep": {"tokens": 32000}},
        }}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            projects = state / "project"
            projects.mkdir()
            with fixture["ThreadingHTTPServer"](("127.0.0.1", 0), fixture["FixtureProvider"]) as provider:
                provider.live, provider.fault, provider.requests = False, None, []
                thread = threading.Thread(target=provider.serve_forever)
                thread.start()
                try:
                    result = fixture["run_fixture"](NATIVE, state, projects, provider, profile, 445000)
                finally:
                    provider.shutdown()
                    thread.join()
        self.assertEqual(result["mode"], "offline")
        self.assertTrue(result["passed"], result)
        self.assertNotIn("real_prompt_above_100k", result["gates"])
        self.assertEqual(result["compaction_count"], 1)
        fills = []
        for request in result["requests"]:
            if request["phase"] == "compact":
                break
            if request["phase"] == "fill":
                fills.append(request["fill_words_on_wire"])
        self.assertEqual(fills, [110000, 220000, 330000])

    @unittest.skipUnless(NATIVE, "set HOS_TEST_OPENCODE to the actual OpenCode V2 executable")
    def test_native_compaction_fixture(self):
        for fault in (None, "drop-revision", "bad-template"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                result = Path(tmp) / "result.json"
                flags = ["--fault", fault] if fault else []
                proc = subprocess.run([sys.executable, str(FIXTURE), "--opencode", NATIVE,
                                       "--out", str(result), *flags], text=True, capture_output=True, timeout=100)
                self.assertEqual(proc.returncode, 1 if fault else 0, proc.stderr or proc.stdout)
                data = json.loads(result.read_text())
                self.assertEqual(data, json.loads(proc.stdout))
                self.assertEqual(data["mode"], "offline")
                self.assertIs(data["passed"], fault is None)
                if fault == "drop-revision":
                    self.assertTrue(data["gates"]["native_auto_compaction"])
                    self.assertTrue(data["gates"]["recall_uses_checkpoint"])
                    self.assertFalse(data["gates"]["checkpoint_retains_exact_facts"])
                    self.assertFalse(data["gates"]["final_answer_matches"])
                elif fault == "bad-template":
                    self.assertIn("compaction.failed", data["errors"])
                    self.assertFalse(data["gates"]["native_auto_compaction"])
                else:
                    self.assertEqual(data["compaction_count"], 1)
                    self.assertEqual([row["phase"] for row in data["requests"]], ["initial", "fill", "compact", "recall"])
                    self.assertTrue(all(data["gates"].values()))
