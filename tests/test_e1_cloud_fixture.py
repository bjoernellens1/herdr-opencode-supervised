import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_codex_context_usage as native


FIXTURE = Path(__file__).with_name("fixtures") / "private_hos_e1_cloud.py"


class CloudE1LaunchBoundary(unittest.TestCase):
    def test_explicit_live_approval_identity_and_private_output_required(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "not-started"
            live = ["--live", "--approve-live", "--auth-file", "/unavailable", "--output", str(output)]
            for omitted in (("--approve-live",), ("--auth-file", "/unavailable"), ("--output", str(output))):
                with self.subTest(omitted=omitted[0]):
                    result = subprocess.run([sys.executable, "-B", FIXTURE,
                                             *(arg for arg in live if arg not in omitted)],
                                            capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("requires --approve-live", result.stderr)
                    self.assertFalse(output.exists())

    def test_private_modes_refuse_identity_and_live_approval(self):
        for mode in ("--check-only", "--scripted"):
            for flags in (("--approve-live",), ("--auth-file", "/unavailable")):
                with self.subTest(mode=mode, flags=flags[0]):
                    result = subprocess.run([sys.executable, "-B", FIXTURE, mode, *flags],
                                            capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("take no live approval or identity", result.stderr)

    def test_completed_native_use_with_mismatched_enrollment_retains_failed_attempt(self):
        source = native.CodexUsageIngest()
        self.addCleanup(source.doCleanups)
        source.setUp()
        raw = source.encoded(source.events(source.usage))
        with patch.object(sys, "path", [str(FIXTURE.parent), *sys.path]):
            execute = runpy.run_path(str(FIXTURE))["execute"]

        def finish(_argv, *, stdout, **_kwargs):
            stdout.write(raw)
            (source.root / "result").write_bytes(source.result)
            return subprocess.CompletedProcess([], 0)

        candidate = {"completed": False, "native_usage": None, "native_turns": None}
        enrollment = Mock(return_value={"session": "foreign-thread"})
        with patch.object(subprocess, "run", side_effect=finish), patch.dict(
                execute.__globals__, SCRIPTS=FIXTURE.parents[2] / "scripts"):
            execute(source.root, source.root, source.root / "manifest", candidate, {}, ("cloud-session-enroll",),
                    enrollment, lambda: "unchanged", "unchanged", None)
        enrollment.assert_called_once_with("cloud-session-enroll")
        self.assertEqual(candidate["failure_stage"], "outcome_verification")
        self.assertEqual(candidate["exit_code"], 0)
        self.assertGreater(candidate["wall_seconds"], 0)
        self.assertFalse(candidate["completed"])
        self.assertIsNone(candidate["native_usage"])
