"""CPU verification of strict native Mac Pi continuation benchmark scoring."""

import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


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


if __name__ == "__main__":
    unittest.main()
