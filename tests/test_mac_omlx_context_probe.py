"""Verify the high-occupancy oMLX fixture's native API evidence in memory."""

import json
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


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

    def measure(self, *, tool_round_trip=True, context=8192):
        def request(connection, method, path, payload=None):
            if method == "GET":
                self.assertEqual(path, "/health")
                return {"pid": self.child.pid}
            self.assertEqual((method, path), ("POST", "/v1/chat/completions"))
            self.payloads.append(payload)
            return self.replies[len(self.payloads) - 1]

        fixture = SimpleNamespace(probe={"request": request}, model=MODEL, context=context,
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

    def test_16k_tool_round_trip_requires_native_occupancy_within_the_exact_cap(self):
        for prompts, passed in (((12000, 12982, 13010), True),
                                ((11999, 12982, 13010), False),
                                ((12000, 12982, 16381), False)):
            with self.subTest(prompts=prompts):
                self.payloads.clear()
                self.report = {"turns": []}
                self.replies = [
                    completion(1, {"content": "LOGGED"}, prompt=prompts[0]),
                    completion(2, {"content": None, "tool_calls": [tool_call()]},
                               reason="tool_calls", prompt=prompts[1], output=30),
                    completion(3, {"content": "BRONZE MINT-482"}, prompt=prompts[2]),
                ]
                if passed:
                    self.measure(context=16384)
                    self.assertEqual([turn["usage"]["prompt_tokens"] for turn in self.report["turns"]], list(prompts))
                    self.assertEqual(len(self.payloads), 3)
                else:
                    with self.assertRaisesRegex(ValueError, "approved cap"):
                        self.measure(context=16384)
                self.assertEqual(self.payloads[0]["messages"][0]["content"].count("Archive "), 800)

    def test_16k_requires_normal_pressure_and_flat_swap_through_cleanup(self):
        for case, levels, swap, cleanup_failure in (
            ("normal", [1] * 5, [20] * 5, False),
            ("warning", [1, 2, 1], [20] * 3, False),
            ("swap-growth", [1] * 5, [20, 20, 20, 20, 21], False),
            ("cleanup-failure", [1] * 4, [20] * 4, True),
        ):
            with self.subTest(case=case):
                args = SimpleNamespace(context_limit=16384, port=19717, tool_round_trip=False)
                fixture = Mock()
                fixture.loaded.return_value = False
                if cleanup_failure:
                    fixture.rollback.side_effect = ValueError("the private registration remains")
                native = object()
                samples = [dict(level=level, swap_mib=used) for level, used in zip(levels, swap)]
                report = {"accepted": False, "cleanup": False}

                def measure(*_, tool_round_trip, memory_guard):
                    self.assertTrue(tool_round_trip)
                    for _ in range(3):
                        memory_guard()

                namespace = PROBE["exercise"].__globals__
                monitor = Mock()
                monitor.is_alive.return_value = False
                with patch.dict(namespace, attest_runtime=Mock(return_value=native), measure_history=measure,
                                sample_memory=Mock(side_effect=samples)), \
                        patch.object(namespace["threading"], "Thread", return_value=monitor), \
                        patch.object(namespace["http"].client, "HTTPConnection", return_value=Mock()):
                    PROBE["exercise"](args, {"Fixture": Mock(return_value=fixture)}, {}, {}, report)

                fixture.rollback.assert_called_once_with()
                self.assertEqual(report["cleanup"], not cleanup_failure)
                self.assertEqual(report["accepted"], case == "normal")
                if case == "warning":
                    self.assertIn("normal memory pressure", report["failure"])
                    fixture.resources_gone.assert_not_called()
                else:
                    fixture.resources_gone.assert_called_once_with(native)
                if case == "swap-growth":
                    self.assertEqual(report["memory"]["peak_swap_growth_mib"], 1)

    def test_16k_opt_in_refuses_mismatched_reviewed_caps(self):
        namespace = PROBE["main"].__globals__
        digest = "a" * 64
        model = PROBE["QWEN4_GGUF"]
        with tempfile.TemporaryDirectory() as directory:
            paths = [Path(directory) / name for name in ("adapter", "lifecycle", "probe", "image", "splash-archive",
                                                         "model-dir", "draft-dir", "state", "out")]
            adapter, lifecycle, marker, *_, out = paths
            switches = ["context-probe", "--approved-private-16k-window", "--port", "19717"]
            switches.extend(f"--{path.name}={path}" for path in paths)
            switches.extend(f"--{path.name}-sha256={digest}" for path in (adapter, lifecycle, marker))
            fresh = Mock()
            exercise = Mock(side_effect=lambda *inputs: inputs[-1].update(accepted=True, cleanup=True))
            modules = {adapter: {"MODEL": model, "CONTEXT": 16384},
                       marker: {"MODEL": model, "CONTEXT": 8192},
                       lifecycle: {"fresh_path": fresh}}
            with patch.object(sys, "argv", switches), patch.object(namespace["platform"], "system", return_value="Darwin"), \
                    patch.object(namespace["platform"], "machine", return_value="arm64"), \
                    patch.object(namespace["os"], "getuid", return_value=501), \
                    patch.dict(namespace, checked_module=lambda path, _: modules[path], exercise=exercise), \
                    patch.dict(namespace, print=Mock()):
                with self.assertRaisesRegex(ValueError, "16384-token cap"):
                    PROBE["main"]()
                exercise.assert_not_called()
                modules[marker]["CONTEXT"] = 16384
                self.assertEqual(PROBE["main"](), 0)
            receipt = json.loads(out.read_bytes())
            self.assertTrue(receipt["tool_round_trip"])
            self.assertEqual((receipt["context_limit"], receipt["minimum_native_prompt_tokens"]), (16384, 12000))
            self.assertEqual(receipt["probe_sha256"], digest)


if __name__ == "__main__":
    unittest.main()
