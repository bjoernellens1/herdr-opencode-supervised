import argparse
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("hos_reasoning_profiles", str(ROOT / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec); loader.exec_module(hos)

class ReasoningProfiles(unittest.TestCase):
    def test_all_seven_gpu_role_defaults(self):
        """Verify all seven GPU roles have correct default reasoning effort and output tokens."""
        expected = {
            "implementer": ("medium", 16384),
            "tester": ("high", 24576),
            "reviewer": ("xhigh", 32768),
            "explorer": ("medium", 16384),
            "triage": ("xhigh", 32768),
            "documenter": ("medium", 16384),
            "light-editor": ("off", 8192),
        }
        for role, (effort, output) in expected.items():
            with self.subTest(role=role):
                actual_effort, actual_output = hos.gpu_reasoning(role)
                self.assertEqual(actual_effort, effort)
                self.assertEqual(actual_output, output)

    def test_explicit_reasoning_overrides(self):
        """Test that explicit effort overrides work correctly."""
        # Override to different effort levels
        for override in hos.VALID_EFFORTS:
            with self.subTest(override=override):
                effort, output = hos.gpu_reasoning("implementer", override)
                self.assertEqual(effort, override)
                # Output should match the override's standard mapping
                expected_outputs = {"off": 8192, "low": 12288, "medium": 16384, "high": 24576, "xhigh": 32768}
                self.assertEqual(output, expected_outputs[override])

    def test_invalid_effort_rejection(self):
        """Test that invalid effort values are rejected."""
        invalid_values = ["invalid", "none", "MAX", "", "high ", " high"]
        for invalid in invalid_values:
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    hos.gpu_reasoning("implementer", invalid)

    def test_npu_settings_preserved(self):
        """Test that NPU configuration remains unchanged and rejects GPU effort overrides."""
        cfg = hos.local_opencode_config("npu", "explorer", "hos-npu/quality", True, {})
        # NPU should not have agents or compaction sections
        self.assertNotIn("compaction", cfg)
        self.assertNotIn("agents", cfg)
        
        # NPU should reject effort overrides
        with self.assertRaises(ValueError):
            hos.local_opencode_config("npu", "explorer", "hos-npu/quality", True, {}, effort_override="high")

    def test_input_output_context_consistency(self):
        """Test that input + output <= context at all context sizes."""
        for context in [131072, 262144, 524288, 1048576]:
            with self.subTest(context=context):
                env = {"HOS_GPU_CONTEXT": str(context), "HOS_GPU_FOOTPRINT_GIB": "34"}
                cfg = hos.local_opencode_config("gpu", "implementer", "hos-gpu/worker", False, env)
                limit = cfg["providers"]["hos-gpu"]["models"]["worker"]["limit"]
                self.assertLessEqual(limit["input"] + limit["output"], limit["context"])
                self.assertEqual(limit["context"], context)

    def test_assignment_effort_persistence(self):
        """Test that effort is persisted in assignment records for session continuation."""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            assignments_dir = path / "assignments"
            assignments_dir.mkdir()
            
            with patch.object(hos, "ASSIGNMENTS", assignments_dir):
                # Create a mock assignment record with effort
                rec = {
                    "name": "test-agent",
                    "role": "implementer",
                    "backend": "gpu",
                    "worktree": str(path),
                    "task_file": str(path / "task.md"),
                    "timeout": 1800,
                    "opencode": "opencode",
                    "log": str(path / "test.log"),
                    "state": "starting",
                    "created": 1234567890.0,
                    "steers": 0,
                    "pid": None,
                    "start": None,
                    "session": None,
                    "effort": "xhigh"
                }
                hos.save_record(rec)
                
                # Load it back and verify effort is preserved
                loaded = hos.load_record("test-agent")
                self.assertEqual(loaded["effort"], "xhigh")

    def test_existing_permissions_unchanged(self):
        """Test that existing permission rules remain unchanged."""
        from test_permissions import rules_for, shell_effect
        
        # Test that base permissions still work
        rules = rules_for("reviewer")
        self.assertIsInstance(rules, list)
        
        # Test that GPU PR rules overlay works
        env = {"HOS_GH_READ_REPOS": "owner/repo"}
        gpu_rules = hos.gpu_pr_rules(env)
        combined = rules + gpu_rules
        
        # Verify allow rule exists
        self.assertIn({"action": "shell", "resource": "hos pr-read owner/repo * diff", "effect": "allow"}, gpu_rules)

    def test_generated_configuration_consistency(self):
        """Test that generated configuration is consistent across calls."""
        env = {"HOS_GPU_CONTEXT": "131072", "HOS_GPU_FOOTPRINT_GIB": "34"}
        
        # Generate config twice
        cfg1 = hos.local_opencode_config("gpu", "implementer", "hos-gpu/worker", True, env)
        cfg2 = hos.local_opencode_config("gpu", "implementer", "hos-gpu/worker", True, env)
        
        # Should be identical
        self.assertEqual(cfg1, cfg2)
        
        # Verify structure
        self.assertIn("providers", cfg1)
        self.assertIn("hos-gpu", cfg1["providers"])
        self.assertIn("models", cfg1["providers"]["hos-gpu"])
        self.assertIn("worker", cfg1["providers"]["hos-gpu"]["models"])
        self.assertIn("body", cfg1["providers"]["hos-gpu"]["models"]["worker"])
        self.assertIn("reasoning_effort", cfg1["providers"]["hos-gpu"]["models"]["worker"]["body"])

    def test_gpu_profile_includes_reasoning(self):
        """Test that gpu-profile command includes reasoning information."""
        with patch.object(hos, "host_env", return_value={"HOS_GPU_CONTEXT": "131072"}):
            args = argparse.Namespace(role="tester")
            with patch("builtins.print") as mock_print:
                hos.gpu_profile(args)
                
                # Verify print was called with JSON containing reasoning info
                call_args = mock_print.call_args[0][0]
                profile_data = json.loads(call_args)
                
                self.assertIn("reasoning", profile_data)
                self.assertEqual(profile_data["reasoning"]["role"], "tester")
                self.assertEqual(profile_data["reasoning"]["effort"], "high")
                self.assertEqual(profile_data["reasoning"]["output_tokens"], 24576)

if __name__ == "__main__":
    unittest.main()
