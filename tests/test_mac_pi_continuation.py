"""CPU verification of strict native Mac Pi continuation benchmark scoring."""

import json
import os
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = runpy.run_path(str(ROOT / "docs/bench/mac-pi-omlx-continuation.py"))
SOURCE = ROOT / "scripts/hos-plan-attribution"
SESSION = "01a269f8-6f84-719e-930f-a4c5803ba2c4"


def lines(*records):
    return "".join(json.dumps(record) + "\n" for record in records).encode()


def user(prompt):
    return {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": prompt}]}}


def assistant(answer):
    return {"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": answer}]}}


class MacPiContinuationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "source"
        self.workspace.mkdir()
        self.sessions = self.root / "sessions"
        self.sessions.mkdir()
        self.record = self.sessions / f"native_{SESSION}.jsonl"
        self.first = lines(
            {"type": "session", "id": SESSION, "version": 3, "cwd": str(self.workspace)},
            user("repair"), assistant("EDITED"),
        )
        self.tail = lines(user("continue"), assistant("CONTINUED"))
        self.record.write_bytes(self.first)
        self.record.chmod(0o600)

    def test_pinned_functional_edits_and_safe_code_execution_boundary(self):
        original = SOURCE.read_bytes()
        first, final = FIXTURE["approved_sources"](original)
        check = FIXTURE["functional_checks"]
        self.assertEqual(len(check(original, first, continued=False)), 5)
        self.assertEqual(len(check(original, final, continued=True)), 7)
        with patch("builtins.exec", side_effect=AssertionError("unapproved code ran")):
            with self.assertRaisesRegex(ValueError, "approved immutable-source edit"):
                check(original, final + b"\nraise SystemExit(4)\n", continued=True)
            with self.assertRaisesRegex(ValueError, "approved immutable-source edit"):
                check(original, first, continued=True)

    def test_continuation_requires_exact_old_bytes_inode_session_and_prompt(self):
        capture = FIXTURE["session_record"]
        previous = capture(self.sessions, self.workspace, "repair")
        with self.record.open("ab") as stream:
            stream.write(self.tail)
        advanced = capture(self.sessions, self.workspace, "continue", previous)
        self.assertEqual(advanced["id"], SESSION)
        self.assertEqual(advanced["bytes"], self.first + self.tail)
        self.record.write_bytes(self.first.replace(b"repair", b"edited") + self.tail)
        with self.assertRaisesRegex(ValueError, "complete prefix"):
            capture(self.sessions, self.workspace, "continue", previous)

        self.record.write_bytes(self.first + self.tail + lines(user("unexpected")))
        with self.assertRaisesRegex(ValueError, "exactly the requested turn"):
            capture(self.sessions, self.workspace, "continue", previous)

        replacement = self.sessions / "replacement"
        replacement.write_bytes(self.first + self.tail)
        replacement.chmod(0o600)
        os.replace(replacement, self.record)
        with self.assertRaisesRegex(ValueError, "complete prefix"):
            capture(self.sessions, self.workspace, "continue", previous)

    def test_provider_usage_and_tools_are_scored_per_native_turn(self):
        usage = {"input": 312, "output": 4, "cacheRead": 101, "cacheWrite": 0, "totalTokens": 417}
        answer = {"type": "message_end", "message": {"role": "assistant", "provider": "hos",
                   "model": FIXTURE["MODEL"], "api": "openai-completions",
                   "usage": usage, "stopReason": "stop", "content": [{"type": "text", "text": "EDITED"}]}}
        results = [{"type": "tool_execution_end", "toolName": tool, "isError": False} for tool in ("read", "edit")]
        score = FIXTURE["parse_turn"](lines(*results, answer), ["read", "edit"])
        self.assertTrue(score["native_metadata_passed"])
        self.assertEqual(score["native_usage"], [usage])
        self.assertEqual(score["answer"], "EDITED")
        mismatched = {**answer, "message": {**answer["message"], "provider": "unknown"}}
        self.assertFalse(FIXTURE["parse_turn"](lines(*results, mismatched), ["read", "edit"])["native_metadata_passed"])
        self.assertFalse(FIXTURE["parse_turn"](lines(*results, answer), ["read"])["native_metadata_passed"])

    def test_optional_ls_preserves_required_read_and_fails_on_any_tool_error(self):
        usage = {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0, "totalTokens": 2}
        answer = {"type": "message_end", "message": {"role": "assistant", "provider": "hos", "model": FIXTURE["MODEL"],
                  "api": "openai-completions", "usage": usage, "stopReason": "stop",
                  "content": [{"type": "text", "text": "yes no yes no no"}]}}
        read = {"type": "tool_execution_end", "toolName": "read", "isError": False}
        ls = {"type": "tool_execution_end", "toolName": "ls", "isError": False}
        parse = FIXTURE["parse_turn"]
        for events, passed in (((ls, read), True), ((read,), True), ((ls,), False), (({**ls, "isError": True}, read), False)):
            with self.subTest(events=events):
                turn = parse(lines(*events, answer), ("read",), allowed_tools=("read", "ls"))
                self.assertEqual(turn["native_metadata_passed"], passed)

    def test_review_checks_exact_file_and_result_covering_requested_lines(self):
        target = self.workspace / "hos-plan-attribution"
        source = ("\n".join(f"  row {number}" for number in range(1, 60)) + "\n").encode()
        selected = "\n".join(source.decode().split("\n")[13:55])
        selected += "\n\n[5 more lines in file. Use offset=56 to continue.]"

        def call(token, path, text, failed=False):
            return ({"type": "tool_execution_start", "toolName": "read", "toolCallId": token,
                     "args": {"path": str(path), "offset": 14, "limit": 42}},
                    {"type": "tool_execution_end", "toolName": "read", "toolCallId": token, "isError": failed,
                     "result": {"content": [{"type": "text", "text": text}]}})

        trace = FIXTURE["review_reads"](lines(*call("1", target.name, selected), *call("2", ".", "EISDIR: directory", True),
                                             *call("3", "..", "EPERM: protected", True),
                                             *call("4", target.parent / "other", selected),
                                             *call("5", target, selected.replace("  row 35", "row 35"))), target, source)
        self.assertEqual(trace["read_errors"], {"directory": 1, "protected": 1, "other": 0})
        self.assertEqual(trace["paired_tool_calls"], 5)
        self.assertEqual(trace["unpaired_tool_calls"], 0)
        self.assertEqual(trace["verified_reads"], [{"first_line": 14, "last_line": 55,
                                                    "result_sha256": FIXTURE["sha"](selected.encode())}])

    def test_frozen_review_runs_both_arms_with_same_workspace_and_strict_receipts(self):
        evidence = self.root / "evidence"
        evidence.mkdir()
        created = []

        def fake_arm(base, runtime, original, port, editable, *, review_discovery):
            self.assertFalse(editable)
            self.assertEqual(original, b"immutable")
            base.mkdir()
            workspace = base / "source"
            target = workspace / "hos-plan-attribution"
            created.append((base, workspace, review_discovery))

            def turn(prompt, label, directory, *, required_tools):
                self.assertEqual(prompt, FIXTURE["REVIEW"])
                self.assertEqual(required_tools, ("read",))
                (directory / f"{label}.native.jsonl").write_bytes(label.encode())
                return {"exit": 0, "answer": "yes no yes no no" if review_discovery else "yes no no no no",
                        "native_metadata_passed": True, "native_usage": [{"input": 1, "output": 1}]}

            return SimpleNamespace(workspace=workspace, target=target, sessions=base / "sessions",
                                   tools=["read", "ls"] if review_discovery else ["read"],
                                   verify_sandbox=Mock(), versions=Mock(), turn=turn, source=lambda: original)

        namespace = FIXTURE["compare_review_tools"].__globals__
        native = Mock(side_effect=({"id": "stock", "bytes": b"stock"}, {"id": "candidate", "bytes": b"candidate"}))
        check_listener = Mock()
        proof = {"verified_reads": [{}], "unpaired_tool_calls": 0}
        with patch.dict(namespace, PiArm=fake_arm, sample_memory=lambda: {"level": 1},
                        session_record=native, review_reads=lambda *_: proof), \
                patch.dict(namespace["SMOKE"], check_listener=check_listener):
            result = FIXTURE["compare_review_tools"](SimpleNamespace(approved_local_listener=True, listener_pid=123),
                                                     self.root, b"immutable", evidence, self.root / "canary", 19990, 18990)
        self.assertEqual(created[0][:2], created[1][:2])
        self.assertEqual([arm[2] for arm in created], [False, True])
        self.assertEqual(check_listener.call_count, 2)
        self.assertTrue(result["review-read"]["measurement_valid"])
        self.assertFalse(result["review-read"]["accepted"])
        self.assertTrue(result["review-read-ls"]["accepted"])
        for label, receipt in result.items():
            saved = json.loads((evidence / f"{label}.receipt.json").read_bytes())
            self.assertEqual(saved, receipt)
            digest = saved.pop("receipt_sha256")
            self.assertEqual(digest, FIXTURE["sha"](json.dumps(saved, sort_keys=True, separators=(",", ":")).encode()))


if __name__ == "__main__":
    unittest.main()
