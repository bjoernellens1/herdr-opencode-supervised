"""Verify the high-occupancy oMLX fixture's native API evidence in memory."""

import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROBE = runpy.run_path(str(ROOT / "docs/bench/mac-omlx-context-probe.py"))
MODEL = "fixture-model"


def completion(turn, message, *, reason="stop", prompt=6800, output=4):
    return {
        "id": f"chatcmpl-fixture-{turn}", "object": "chat.completion", "model": MODEL,
        "usage": {"prompt_tokens": prompt, "completion_tokens": output, "total_tokens": prompt + output},
        "choices": [{"message": {"role": "assistant", **message}, "finish_reason": reason}],
    }


def tool_call(arguments='{"alias":"HARBOR"}'):
    return {"id": "call_fixture", "type": "function",
            "function": {"name": "lookup_alias", "arguments": arguments}}


class MacOmlxContextProbeTest(unittest.TestCase):
    def setUp(self):
        self.payloads = []
        self.report = {"turns": []}
        self.child = SimpleNamespace(pid=123)
        self.native = ("supervisor", self.child, "leases")
        self.replies = [
            completion(1, {"content": "LOGGED"}),
            completion(2, {"content": None, "tool_calls": [tool_call()]},
                       reason="tool_calls", prompt=6990, output=30),
            completion(3, {"content": "BRONZE MINT-482"}, prompt=7040),
        ]

    def measure(self, *, tool_round_trip=True):
        def request(connection, method, path, payload=None):
            if method == "GET":
                self.assertEqual(path, "/health")
                return {"pid": self.child.pid}
            self.assertEqual((method, path), ("POST", "/v1/chat/completions"))
            self.payloads.append(payload)
            return self.replies[len(self.payloads) - 1]

        fixture = SimpleNamespace(probe={"request": request}, model=MODEL, context=8192,
                                  runtime=lambda *_: self.native, loaded=lambda: True)
        PROBE["measure_history"](fixture, self.native, {}, {}, None, self.report,
                                 tool_round_trip=tool_round_trip)

    def test_seed_and_native_round_trip_use_exact_history_and_call_binding(self):
        self.measure()
        seed, request, final = self.payloads
        self.assertIn("uses alias HARBOR", seed["messages"][0]["content"])
        self.assertNotIn("tools", seed)
        self.assertEqual([payload["max_tokens"] for payload in self.payloads], [16, 96, 16])
        self.assertEqual(request["messages"][:2], seed["messages"] + [{"role": "assistant", "content": "LOGGED"}])
        self.assertNotIn("HARBOR", request["messages"][-1]["content"])
        self.assertEqual(request["tools"], final["tools"])
        self.assertEqual((request["tool_choice"], final["tool_choice"]), ("auto", "auto"))
        self.assertEqual(final["messages"][:-2], request["messages"])
        self.assertEqual(final["messages"][-2], self.replies[1]["choices"][0]["message"])
        receipt = self.report["tool_receipt"]
        self.assertEqual(receipt, final["messages"][-1])
        self.assertEqual((receipt["name"], receipt["tool_call_id"]), ("lookup_alias", "call_fixture"))
        self.assertEqual(json.loads(receipt["content"]), {"receipt": "MINT-482"})
        self.assertEqual(self.report["turns"][1]["tool_call"]["arguments_json"], '{"alias":"HARBOR"}')
        self.assertTrue(all(turn["wall_seconds"] >= 0 for turn in self.report["turns"]))

    def test_default_still_runs_two_plain_turns(self):
        self.replies[1:] = [completion(2, {"content": "BRONZE"}, prompt=6900)]
        self.measure(tool_round_trip=False)
        self.assertEqual(len(self.payloads), 2)
        self.assertTrue(all("tools" not in payload and payload["max_tokens"] == 16 for payload in self.payloads))
        self.assertNotIn("tool_receipt", self.report)

    def test_wrong_duplicate_or_multiple_tool_arguments_stop_before_receipt(self):
        for calls in ([tool_call('{"alias":"ORCHARD"}')], [tool_call('{"alias":"ORCHARD","alias":"HARBOR"}')],
                      [tool_call(), tool_call()]):
            with self.subTest(calls=calls):
                self.payloads.clear()
                self.report = {"turns": []}
                self.replies[1]["choices"][0]["message"]["tool_calls"] = calls
                with self.assertRaisesRegex(ValueError, "exactly one native tool call|archived routing index"):
                    self.measure()
                self.assertEqual(len(self.payloads), 2)
                self.assertNotIn("tool_receipt", self.report)

    def test_final_turn_refuses_wrong_answer_further_calls_and_out_of_bound_usage(self):
        for reply, error in (
            (completion(3, {"content": "IVORY MINT-482"}, prompt=7040), "fixed marker"),
            (completion(3, {"content": "BRONZE MINT-482", "tool_calls": [tool_call()]}, prompt=7040), "plain-text"),
            (completion(3, {"content": "BRONZE MINT-482"}, prompt=5799), "approved cap"),
            (completion(3, {"content": "BRONZE MINT-482"}, prompt=8191), "approved cap"),
        ):
            with self.subTest(error=error, reply=reply):
                self.payloads.clear()
                self.report = {"turns": []}
                self.replies[2] = reply
                with self.assertRaisesRegex(ValueError, error):
                    self.measure()
                self.assertEqual(len(self.payloads), 3)


if __name__ == "__main__":
    unittest.main()
