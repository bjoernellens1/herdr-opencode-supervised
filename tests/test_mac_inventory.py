"""Synthetic Apple Silicon inventory probes, runnable on Linux."""

import importlib.util
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "docs/bench/mac-inventory.py"
SPEC = importlib.util.spec_from_file_location("mac_inventory", SCRIPT)
MAC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MAC)


class MacInventory(unittest.TestCase):
    def setUp(self):
        self.fields = {
            "architecture": "arm64", "macos_version": "26.6", "macos_build": "25G410",
            "model_identifier": "Mac17,7", "chip": "Apple M5 Pro", "unified_memory_bytes": "25769803776",
        }

    def collect(self, *, platform="darwin", revision=None, recorded=()):
        expected = {command: self.fields[field] for field, (command, _) in MAC.PROBES.items()}

        def fake_probe(command, **kwargs):
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(kwargs["timeout"], 5)
            return expected[command] + "\n"

        def fake_version(name):
            if name == "coremltools":
                raise MAC.PackageNotFoundError(name)
            return {"mlx": "0.28.0", "omlx": "0.8.6rc1", "mlx-lm": "0.31.0\n/Users/private"}[name]

        with patch.object(MAC, "sys", SimpleNamespace(platform=platform)), \
             patch.object(MAC.subprocess, "check_output", side_effect=fake_probe), \
             patch.object(MAC.shutil, "which", side_effect=lambda name: f"/Users/private/bin/{name}" if name == "hc" else None), \
             patch.object(MAC, "version", side_effect=fake_version):
            return MAC.inventory(revision, recorded)

    def test_inventory_contains_only_shareable_values(self):
        revision = "a" * 40
        outcome = self.collect(revision=revision, recorded=(("hc", "0.1.23"), ("coreml-llm", "b" * 40)))
        self.assertEqual(outcome["schema_version"], 1)
        self.assertEqual(outcome["hos_revision"], revision)
        self.assertEqual(outcome["hardware"], {**self.fields, "unified_memory_bytes": 25769803776})
        self.assertTrue(outcome["executables_on_path"]["hc"])
        self.assertFalse(outcome["executables_on_path"]["opencode"])
        self.assertEqual(outcome["recorded_runtime_versions"], {"hc": "0.1.23", "coreml-llm": "b" * 40})
        self.assertEqual(outcome["python_package_versions"], {"mlx": "0.28.0", "omlx": "0.8.6rc1",
                                                             "coremltools": None, "mlx-lm": None})
        self.assertNotIn("/Users/private", json.dumps(outcome))

    def test_rejects_non_native_and_unexpected_stock_probe_results(self):
        with self.assertRaisesRegex(ValueError, "Apple Silicon macOS"):
            self.collect(platform="linux")
        for field, invalid in (("architecture", "x86_64"), ("model_identifier", "Mac17,7\nSerial: private"),
                               ("unified_memory_bytes", "0"), ("chip", "Apple M5 Pro private")):
            with self.subTest(field=field), patch.dict(self.fields, {field: invalid}):
                with self.assertRaisesRegex(ValueError, f"Unexpected macOS {field}") as raised:
                    self.collect()
                self.assertNotIn("private", str(raised.exception))

    def test_rejects_duplicate_or_unstructured_optional_metadata(self):
        with self.assertRaisesRegex(ValueError, "full Git object ID"):
            self.collect(revision="short")
        for versions in (("other", "1.0"), ("hc", "/Users/private/bin/hc")):
            with self.subTest(versions=versions), self.assertRaisesRegex(ValueError, "one known runtime"):
                self.collect(recorded=(versions,))
        with self.assertRaisesRegex(ValueError, "one known runtime"):
            self.collect(recorded=(("hc", "0.1.23"), ("hc", "0.1.24")))
