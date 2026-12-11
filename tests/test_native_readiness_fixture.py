"""CPU-only checks of the isolated startup probe's acceptance rules."""
import importlib.util
from pathlib import Path
import unittest


FIXTURE = Path(__file__).with_name("fixtures") / "native_opencode_readiness.py"
spec = importlib.util.spec_from_file_location("native_readiness_fixture", FIXTURE)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


class NativeReadinessRules(unittest.TestCase):
    def test_only_live_native_opencode_idle_or_done_is_ready(self):
        valid = {"state": "live", "reported": True, "status": {"state": "idle", "app": "opencode"}}
        self.assertTrue(probe.marker_ready(valid))
        self.assertTrue(probe.marker_ready(dict(valid, status={"state": "done", "app": "OpenCode"})))
        for change in ({"reported": False}, {"state": "finished"}, {"status": None},
                       {"status": {"state": "idle", "app": "hos"}}, {"status": {"state": "blocked", "app": "opencode"}}):
            with self.subTest(change=change):
                self.assertFalse(probe.marker_ready(dict(valid, **change)))

    def test_native_idle_is_neither_a_dispatch_receipt_nor_a_rendered_reply(self):
        primary, helper = {"kind": "primary", "matched": True}, {"kind": "small", "matched": True}
        valid = {"launch_ready_gate": True, "startup_provider_posts": [], "conditional_send": {
            "returncode": 0, "receipt": {"started": True, "turn": 0}}, "provider_posts": [primary, helper],
            "static_reply_visible": True}
        self.assertTrue(probe.dispatch_verified(valid))
        for change in ({"launch_ready_gate": False}, {"startup_provider_posts": [primary]},
                       {"provider_posts": [helper]}, {"provider_posts": [primary, primary]},
                       {"provider_posts": [primary, helper, helper]}, {"conditional_send": {"returncode": 0}},
                       {"static_reply_visible": False}):
            with self.subTest(change=change):
                self.assertFalse(probe.dispatch_verified(dict(valid, **change)))

    def test_primary_prompt_matching_is_exact(self):
        self.assertTrue(probe.is_prompt("one", "one"))
        self.assertTrue(probe.is_prompt([{"type": "text", "text": "one"}], "one"))
        self.assertFalse(probe.is_prompt("one extra", "one"))
