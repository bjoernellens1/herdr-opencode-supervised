import json
import os
import subprocess
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch, MagicMock

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts/opencode-wrapper.sh"
HOS_SCRIPT = ROOT / "scripts/hos"

class WrapperRouting(unittest.TestCase):
    def setUp(self):
        """Create temporary directory structure for testing."""
        self.test_dir = tempfile.TemporaryDirectory()
        self.test_path = Path(self.test_dir.name)
        
        # Create fake binaries
        self.fake_opencode = self.test_path / "fake-opencode"
        self.fake_opencode.write_text("#!/bin/sh\necho 'FAKE_OPENCODE_CALLED'\nexit 0\n")
        self.fake_opencode.chmod(0o755)
        
        self.fake_hos = self.test_path / "fake-hos"
        self.fake_hos.write_text("#!/bin/sh\necho \"HOS_ARGS: $@\"\nexit 0\n")
        self.fake_hos.chmod(0o755)

    def tearDown(self):
        self.test_dir.cleanup()

    def test_gpu_default_routes_to_hos_agent(self):
        """Test that opencode --backend gpu routes to hos agent with implementer role."""
        # Create modified wrapper that uses our fake binaries
        wrapper_content = WRAPPER.read_text()
        wrapper_content = wrapper_content.replace(
            'REAL_OPENCODE="$HOME/.npm-global/bin/opencode"',
            f'REAL_OPENCODE="{self.fake_opencode}"'
        )
        wrapper_content = wrapper_content.replace(
            'HOS_CMD="$HOME/.local/bin/hos"',
            f'HOS_CMD="{self.fake_hos}"'
        )
        
        temp_wrapper = self.test_path / "test-wrapper.sh"
        temp_wrapper.write_text(wrapper_content)
        temp_wrapper.chmod(0o755)
        
        result = subprocess.run(
            ["sh", str(temp_wrapper), "--backend", "gpu"],
            capture_output=True,
            text=True
        )
        
        self.assertEqual(result.returncode, 0)
        self.assertIn("HOS_ARGS:", result.stdout)
        self.assertIn("--role implementer", result.stdout)
        self.assertIn("--backend gpu", result.stdout)
        self.assertIn("--opencode", result.stdout)

    def test_gpu_reviewer_role_selection(self):
        """Test that explicit role selection works."""
        wrapper_content = WRAPPER.read_text()
        wrapper_content = wrapper_content.replace(
            'REAL_OPENCODE="$HOME/.npm-global/bin/opencode"',
            f'REAL_OPENCODE="{self.fake_opencode}"'
        )
        wrapper_content = wrapper_content.replace(
            'HOS_CMD="$HOME/.local/bin/hos"',
            f'HOS_CMD="{self.fake_hos}"'
        )
        
        temp_wrapper = self.test_path / "test-wrapper.sh"
        temp_wrapper.write_text(wrapper_content)
        temp_wrapper.chmod(0o755)
        
        result = subprocess.run(
            ["sh", str(temp_wrapper), "--backend", "gpu", "--role", "reviewer"],
            capture_output=True,
            text=True
        )
        
        self.assertEqual(result.returncode, 0)
        self.assertIn("--role reviewer", result.stdout)
        self.assertIn("--backend gpu", result.stdout)

    def test_effort_override_passes_through(self):
        """Test that effort override is passed to hos agent."""
        wrapper_content = WRAPPER.read_text()
        wrapper_content = wrapper_content.replace(
            'REAL_OPENCODE="$HOME/.npm-global/bin/opencode"',
            f'REAL_OPENCODE="{self.fake_opencode}"'
        )
        wrapper_content = wrapper_content.replace(
            'HOS_CMD="$HOME/.local/bin/hos"',
            f'HOS_CMD="{self.fake_hos}"'
        )
        
        temp_wrapper = self.test_path / "test-wrapper.sh"
        temp_wrapper.write_text(wrapper_content)
        temp_wrapper.chmod(0o755)
        
        result = subprocess.run(
            ["sh", str(temp_wrapper), "--backend", "gpu", "--effort", "off"],
            capture_output=True,
            text=True
        )
        
        self.assertEqual(result.returncode, 0)
        self.assertIn("--effort off", result.stdout)

    def test_npu_default_routes_correctly(self):
        """Test that NPU backend defaults to light-editor role."""
        wrapper_content = WRAPPER.read_text()
        wrapper_content = wrapper_content.replace(
            'REAL_OPENCODE="$HOME/.npm-global/bin/opencode"',
            f'REAL_OPENCODE="{self.fake_opencode}"'
        )
        wrapper_content = wrapper_content.replace(
            'HOS_CMD="$HOME/.local/bin/hos"',
            f'HOS_CMD="{self.fake_hos}"'
        )
        
        temp_wrapper = self.test_path / "test-wrapper.sh"
        temp_wrapper.write_text(wrapper_content)
        temp_wrapper.chmod(0o755)
        
        result = subprocess.run(
            ["sh", str(temp_wrapper), "--backend", "npu"],
            capture_output=True,
            text=True
        )
        
        self.assertEqual(result.returncode, 0)
        self.assertIn("--role light-editor", result.stdout)
        self.assertIn("--backend npu", result.stdout)

    def test_administrative_command_passthrough(self):
        """Test that commands without --backend pass through to real opencode."""
        wrapper_content = WRAPPER.read_text()
        wrapper_content = wrapper_content.replace(
            'REAL_OPENCODE="$HOME/.npm-global/bin/opencode"',
            f'REAL_OPENCODE="{self.fake_opencode}"'
        )
        
        temp_wrapper = self.test_path / "test-wrapper.sh"
        temp_wrapper.write_text(wrapper_content)
        temp_wrapper.chmod(0o755)
        
        result = subprocess.run(
            ["sh", str(temp_wrapper), "--version"],
            capture_output=True,
            text=True
        )
        
        self.assertEqual(result.returncode, 0)
        self.assertIn("FAKE_OPENCODE_CALLED", result.stdout)
        # Should NOT contain HOS_ARGS since it didn't go through hos
        self.assertNotIn("HOS_ARGS:", result.stdout)

    def test_invalid_backend_rejected(self):
        """Test that invalid backend values are rejected."""
        wrapper_content = WRAPPER.read_text()
        wrapper_content = wrapper_content.replace(
            'REAL_OPENCODE="$HOME/.npm-global/bin/opencode"',
            f'REAL_OPENCODE="{self.fake_opencode}"'
        )
        wrapper_content = wrapper_content.replace(
            'HOS_CMD="$HOME/.local/bin/hos"',
            f'HOS_CMD="{self.fake_hos}"'
        )
        
        temp_wrapper = self.test_path / "test-wrapper.sh"
        temp_wrapper.write_text(wrapper_content)
        temp_wrapper.chmod(0o755)
        
        result = subprocess.run(
            ["sh", str(temp_wrapper), "--backend", "invalid"],
            capture_output=True,
            text=True
        )
        
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Invalid backend", result.stderr)

    def test_directory_argument_preserved(self):
        """Test that directory argument is passed through."""
        wrapper_content = WRAPPER.read_text()
        wrapper_content = wrapper_content.replace(
            'REAL_OPENCODE="$HOME/.npm-global/bin/opencode"',
            f'REAL_OPENCODE="{self.fake_opencode}"'
        )
        wrapper_content = wrapper_content.replace(
            'HOS_CMD="$HOME/.local/bin/hos"',
            f'HOS_CMD="{self.fake_hos}"'
        )
        
        temp_wrapper = self.test_path / "test-wrapper.sh"
        temp_wrapper.write_text(wrapper_content)
        temp_wrapper.chmod(0o755)
        
        test_dir = str(self.test_path)
        result = subprocess.run(
            ["sh", str(temp_wrapper), "--backend", "gpu", test_dir],
            capture_output=True,
            text=True
        )
        
        self.assertEqual(result.returncode, 0)
        self.assertIn(test_dir, result.stdout)

if __name__ == "__main__":
    unittest.main()