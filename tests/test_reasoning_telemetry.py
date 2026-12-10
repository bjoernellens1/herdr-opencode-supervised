import importlib.machinery, importlib.util, json, tempfile, unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
def load(name, file):
    ld = importlib.machinery.SourceFileLoader(name, str(SCRIPTS / file)); m = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, ld)); ld.exec_module(m); return m
gw = load("hos_gateway_rt", "hos-gateway"); hos = load("hos_rt", "hos")

class WireEffort(unittest.TestCase):
    def body(self, role, override=None):
        return hos.local_opencode_config("gpu", role, "hos-gpu/worker", env={}, effort_override=override)["providers"]["hos-gpu"]["models"]["worker"]

    def test_off_is_sent_as_gufo_none(self):
        self.assertEqual(self.body("light-editor")["body"], {"reasoning_effort": "none"})
        self.assertEqual(self.body("implementer", "off")["body"], {"reasoning_effort": "none"})
        self.assertEqual(self.body("implementer", "off")["limit"]["output"], 8192)

    def test_other_efforts_pass_through_with_role_budgets(self):
        for role, override, effort, out in (("implementer", None, "medium", 16384), ("tester", None, "high", 24576),
                                            ("reviewer", None, "xhigh", 32768), ("implementer", "low", "low", 12288),
                                            ("implementer", "xhigh", "xhigh", 32768)):
            m = self.body(role, override)
            self.assertEqual((m["body"]["reasoning_effort"], m["limit"]["output"]), (effort, out), (role, override))
            self.assertNotIn("variants", m)

    def test_local_env_disables_bytecode(self):
        self.assertEqual(hos.local_env()["PYTHONDONTWRITEBYTECODE"], "1")

class RequestTelemetry(unittest.TestCase):
    def test_chat_completions_fields(self):
        data = json.dumps({"model": "w", "reasoning_effort": "xhigh", "max_completion_tokens": 32768,
                           "messages": [{"role": "user", "content": "SECRET"}], "tools": [{"x": 1}]}).encode()
        self.assertEqual(gw.extract_request(data), {"req_reasoning_effort": "xhigh", "req_output_limit": 32768, "req_reasoning_budget": None})

    def test_other_shapes_and_garbage(self):
        self.assertEqual(gw.extract_request(json.dumps({"reasoning": {"effort": "low"}, "max_output_tokens": 5}).encode())["req_reasoning_effort"], "low")
        self.assertEqual(gw.extract_request(json.dumps({"thinking": {"type": "disabled"}, "max_tokens": 9}).encode()),
                         {"req_reasoning_effort": "none", "req_output_limit": 9, "req_reasoning_budget": None})
        self.assertEqual(gw.extract_request(json.dumps({"thinking": {"type": "enabled", "budget_tokens": 2048}}).encode())["req_reasoning_budget"], 2048)
        self.assertEqual(gw.extract_request(b"not json"), {})
        self.assertEqual(gw.extract_request(json.dumps({"reasoning_effort": {"nested": "x"}}).encode())["req_reasoning_effort"], None)

    def test_reasoning_tokens_only_when_reported(self):
        plain = b'data: {"usage": {"prompt_tokens": 3, "completion_tokens": 7}}\n\n'
        self.assertIsNone(gw.extract_usage(plain)["reasoning_tokens"])
        rep = b'data: {"usage": {"prompt_tokens": 3, "completion_tokens": 7, "completion_tokens_details": {"reasoning_tokens": 5}}}\n\n'
        self.assertEqual(gw.extract_usage(rep)["reasoning_tokens"], 5)

    def test_metric_row_never_contains_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            class H: METRICS = Path(d) / "m.jsonl"
            data = json.dumps({"reasoning_effort": "medium", "max_completion_tokens": 16384, "messages": [{"content": "SECRET"}]}).encode()
            gw.record_metric(H, "gpu", 1.0, 200, gw.extract_usage(b"x"), gw.extract_request(data))
            text = H.METRICS.read_text(); row = json.loads(text)
            self.assertNotIn("SECRET", text)
            self.assertEqual((row["req_reasoning_effort"], row["req_output_limit"], row["reasoning_tokens"]), ("medium", 16384, None))

if __name__ == "__main__":
    unittest.main()
