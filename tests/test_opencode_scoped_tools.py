import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("opencode_scoped_tools", ROOT / "docs/bench/opencode-scoped-tools.py")
FIXTURE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(FIXTURE)


class ScopedToolFixtureTests(unittest.TestCase):
    def test_overlay_extends_the_role_with_exact_direct_mcp_actions(self):
        base = json.loads((ROOT / "config/opencode.json").read_text())
        original = base["agents"]["hos-local-supervisor"]["permissions"]
        result = FIXTURE.overlay(8123, Path("/tmp/unused-canary"))
        self.assertEqual(result["agents"]["hos-local-supervisor"]["permissions"], original + [
            {"action": f"hos-scope_hos_{tool}", "resource": "*", "effect": "allow"}
            for tool in ("spawn", "send", "cancel", "rebind")
        ])
        self.assertEqual(result["policies"], base["policies"])
        self.assertEqual(set(result["mcp"]["servers"]), {"hos-scope", "unrelated"})
        self.assertIs(result["mcp"]["servers"]["hos-scope"]["codemode"], False)
        self.assertEqual(result["providers"]["hos-gpu"]["settings"]["baseURL"], "http://127.0.0.1:8123/v1")

    def test_setup_seeds_one_pinned_terminal_and_one_exact_approval(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env, project = FIXTURE.prepare(root)
            parent = FIXTURE.fake_hc(root, ["get", env["HC_TERMINAL_ID"]])
            self.assertEqual(Path(parent["cwd"]), project)
            self.assertEqual(parent["labels"]["hos-activation"], env["HOS_SUPERVISOR_ACTIVATION_ID"])
            worker = FIXTURE.fake_hc(root, ["get", "t2"])
            self.assertEqual(worker["labels"]["hos-worktree"], hashlib.sha256(str(root / "worker").encode()).hexdigest())
            action = FIXTURE.controller(env, "action-status", FIXTURE.ACTION["spawn_action_id"])
            self.assertEqual((action["state"], action["reference"]), ("applied", FIXTURE.CORE + ":t2"))
            with self.assertRaises(ValueError):
                FIXTURE.fake_native(root, "terminal.send", {"terminal": "t1", "caller": "t1", "text": FIXTURE.TASK})
            self.assertFalse((root / "native-effects").exists())

    def test_fake_provider_prescribes_the_call_and_then_stops(self):
        with FIXTURE.provider() as server:
            server.call, server.observations = ("hos-scope_hos_send", FIXTURE.ACTION), []
            body = {"model": "worker", "messages": [{"role": "user", "content": "fixture"}],
                    "tools": [{"function": {"name": "hos-scope_hos_send"}}]}
            req = Request(f"http://127.0.0.1:{server.server_port}/v1/chat/completions", json.dumps(body).encode())
            with urlopen(req, timeout=1) as first:
                call = json.loads(first.read().splitlines()[0].removeprefix(b"data: "))["choices"][0]["delta"]["tool_calls"][0]
            self.assertEqual(call["function"], {"name": "hos-scope_hos_send", "arguments": json.dumps(FIXTURE.ACTION)})
            with urlopen(req, timeout=1) as second:
                self.assertIn(b"fixture completed", second.read())
            self.assertEqual(server.observations[0]["offered"], ["hos-scope_hos_send"])
