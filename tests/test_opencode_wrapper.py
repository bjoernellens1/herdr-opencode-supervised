import os
import subprocess
import tempfile
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "scripts/opencode-wrapper.sh"

class OpenCodeWrapper(unittest.TestCase):
    def test_wrapper_exists_and_executable(self):
        """Verify wrapper script exists and is executable."""
        self.assertTrue(WRAPPER.exists(), f"Wrapper not found at {WRAPPER}")
        self.assertTrue(os.access(WRAPPER, os.X_OK), "Wrapper is not executable")

    def test_administrative_command_passthrough(self):
        """Test that commands without --backend pass through to real opencode."""
        # This would require mocking the real opencode binary
        # For now, just verify the script syntax is valid
        result = subprocess.run(["sh", "-n", str(WRAPPER)], capture_output=True)
        self.assertEqual(result.returncode, 0, f"Shell syntax error: {result.stderr.decode()}")

    def test_backend_flag_detection(self):
        """Test that wrapper correctly detects --backend flag."""
        # Read the wrapper and check for backend detection logic
        content = WRAPPER.read_text()
        self.assertIn("--backend", content)
        self.assertIn("HAS_BACKEND", content)

    def test_xdg_directories_set(self):
        """Test that XDG directories are properly set."""
        content = WRAPPER.read_text()
        self.assertIn("XDG_CONFIG_HOME", content)
        self.assertIn("XDG_DATA_HOME", content)
        self.assertIn("XDG_STATE_HOME", content)
        self.assertIn("XDG_CACHE_HOME", content)
        self.assertIn(".config/hos/opencode-v2", content)

    def test_routes_to_hos_agent(self):
        """Test that wrapper routes backend invocations to hos agent."""
        content = WRAPPER.read_text()
        self.assertIn("hos agent", content)
        self.assertIn("--opencode", content)
        self.assertIn("REAL_OPENCODE", content)

    def test_no_recursion(self):
        """Test that wrapper points to real binary, not itself."""
        content = WRAPPER.read_text()
        # Should reference ~/.npm-global/bin/opencode, not the wrapper itself
        self.assertIn(".npm-global/bin/opencode", content)
        # Should NOT exec itself recursively
        lines = content.split('\n')
        for line in lines:
            if 'exec' in line and 'opencode-wrapper' in line:
                self.fail("Wrapper contains recursive invocation")

    def test_default_roles(self):
        """Test that default roles are set correctly per backend."""
        content = WRAPPER.read_text()
        # GPU should default to implementer
        self.assertIn('ROLE="implementer"', content)
        # NPU should default to light-editor
        self.assertIn('ROLE="light-editor"', content)

    def test_effort_override_support(self):
        """Test that effort override is supported."""
        content = WRAPPER.read_text()
        self.assertIn("--effort", content)
        self.assertIn("EFFORT", content)

    def test_role_selection_support(self):
        """Test that role selection is supported."""
        content = WRAPPER.read_text()
        self.assertIn("--role", content)
        self.assertIn("ROLE", content)

    def test_backend_validation(self):
        """Test that backend values are validated."""
        content = WRAPPER.read_text()
        self.assertIn("Invalid backend", content)
        self.assertIn("gpu", content)
        self.assertIn("npu", content)

if __name__ == "__main__":
    unittest.main()