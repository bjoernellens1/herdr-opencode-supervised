"""Provider-free checks for the Mac MLKV smoke's admission and evidence boundaries."""

import hashlib
import importlib.util
import json
from pathlib import Path
import signal
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "docs/bench/mac-mlkv-smoke.py"
SPEC = importlib.util.spec_from_file_location("mac_mlkv_smoke", SCRIPT)
MAC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MAC)


class MacMLKVSmoke(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_native_pressure_refusal_precedes_artifact_access(self):
        for value in ("", "2", "4", "1\n2"):
            with self.subTest(value=value), \
                 patch.object(MAC, "sys", SimpleNamespace(platform="darwin")), \
                 patch.object(MAC.platform, "machine", return_value="arm64"), \
                 patch.object(MAC.subprocess, "check_output", return_value=value), \
                 patch.object(MAC, "stage_files") as stage:
                with self.assertRaises(MAC.PressureStop):
                    MAC.smoke(SimpleNamespace())
                stage.assert_not_called()

    def test_exact_stage_and_wrong_artifact_rejection(self):
        payload = b"abc"
        for method in ("git", "lfs"):
            with self.subTest(method=method), patch.object(MAC, "require_normal_pressure"):
                root = self.root / method
                source = root / "source"
                source.mkdir(parents=True)
                path = source / "weight"
                path.write_bytes(payload)
                spec = {"path": "weight", "size_bytes": 3,
                        "git_blob_sha1": hashlib.sha1(b"blob 3\0abc").hexdigest()}
                if method == "lfs":
                    spec["lfs_sha256"] = hashlib.sha256(payload).hexdigest()

                MAC.stage_files(source, root / "working", [spec])
                self.assertEqual((root / "working" / "weight").read_bytes(), payload)
                path.write_bytes(b"bad")
                with self.assertRaisesRegex(ValueError, "digest or size mismatch"):
                    MAC.stage_files(source, root / "wrong-digest", [spec])
                path.unlink()
                outside = root / "outside"
                outside.write_bytes(payload)
                path.symlink_to(outside)
                with self.assertRaisesRegex(ValueError, "regular pinned file"):
                    MAC.stage_files(source, root / "symlink", [spec])

    def test_pressure_change_after_start_reaps_only_owned_group(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        evidence = self.root / "evidence"
        evidence.mkdir()
        binary = self.root / "native"
        binary.write_bytes(b"synthetic executable")
        receipt = {}
        child = MagicMock(pid=91051)
        child.__enter__.return_value = child
        child.poll.side_effect = [None, None, -signal.SIGTERM]
        with patch.object(MAC, "require_normal_pressure",
                          side_effect=[None, MAC.PressureStop("warning")]), \
             patch.object(MAC.subprocess, "Popen", return_value=child) as started, \
             patch.object(MAC.os, "killpg") as stopped:
            with self.assertRaisesRegex(MAC.PressureStop, "warning"):
                MAC.run_child(binary, scratch, evidence, receipt)
        self.assertTrue(receipt["child_started"])
        self.assertTrue(receipt["child_reaped"])
        self.assertTrue(started.call_args.kwargs["start_new_session"])
        profile = started.call_args.args[0][2]
        self.assertIn("(deny network*)", profile)
        self.assertIn("Documents", profile)
        stopped.assert_called_once_with(child.pid, signal.SIGTERM)
        child.wait.assert_called_once_with(timeout=3)

    def test_staging_failure_removes_scratch_without_launch(self):
        binary = self.root / "trusted-runner"
        binary.touch(mode=0o700)
        evidence = self.root / "evidence"

        def fail(source, destination, files):
            destination.mkdir()
            (destination / "unfinished").touch()
            raise ValueError("artifact rejected")

        args = SimpleNamespace(runner=binary, evidence_dir=evidence,
                               model_dir=self.root, tokenizer_dir=self.root)
        with patch.object(MAC, "require_normal_pressure"), \
             patch.object(MAC, "stage_files", side_effect=fail) as stage, \
             patch.object(MAC, "run_child") as launched:
            with self.assertRaisesRegex(ValueError, "artifact rejected"):
                MAC.smoke(args)
        launched.assert_not_called()
        self.assertFalse(stage.call_args.args[1].parent.exists())
        receipt = json.loads((evidence / "receipt.json").read_text())
        self.assertFalse(receipt["accepted"])
        self.assertFalse(receipt["child_started"])

    def test_mixed_or_oversized_output_does_not_pass(self):
        result = {"token_ids": [15, 248045], "prompt_tokens": 40, "answer": "LIME"}

        def native_line(data):
            return "HOS_MLKV_RESULT " + json.dumps(data)

        self.assertEqual(MAC.score(native_line(result)), result)
        for changed in ({"answer": "PLUM"}, {"answer": "LIME or PLUM"}, {"token_ids": [1] * 17},
                        {"token_ids": [True]}, {"prompt_tokens": 129}):
            with self.subTest(changed=changed), \
                 self.assertRaisesRegex(ValueError, "exact answer or token checks"):
                MAC.score(native_line(result | changed))
        with self.assertRaisesRegex(ValueError, "one native generation result"):
            MAC.score("\n".join([native_line(result), native_line(result)]))

    def test_manifest_has_only_the_selected_payload(self):
        pins = json.loads(MAC.PINS.read_text())
        for name, count, size in (("model", 13, 1261991992), ("tokenizer", 3, 12827598)):
            with self.subTest(name=name):
                files = pins[name]["files"]
                self.assertEqual(len({file["path"] for file in files}), count)
                self.assertEqual(sum(file["size_bytes"] for file in files), size)
