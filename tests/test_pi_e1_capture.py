import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CAPTURE = runpy.run_path(str(ROOT / "docs/bench/hos-local-first-e1-pi-capture.py"))


class PiE1Capture(unittest.TestCase):
    def test_append_only_seals_exact_original_prefix_and_inode(self):
        prefix, full = b'{"past":true}\n', b'{"past":true}\n{"new":true}\n'
        earlier, later = ((1, 2), prefix), ((1, 2), full)
        expected = {"before": CAPTURE["boundary"](prefix), "after": CAPTURE["boundary"](full)}
        self.assertEqual(CAPTURE["append_only"](earlier, later), expected)
        for invalid in (((1, 3), full), ((1, 2), b'{"rewritten":true}\n'), ((1, 2), full[:-1])):
            with self.subTest(invalid=invalid), self.assertRaises(RuntimeError):
                CAPTURE["append_only"](earlier, invalid)

    def test_evidence_snapshot_requires_private_regular_file_and_exclusive_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            raw = b'{"fixture":true}\n'
            CAPTURE["save"](root, Path("evidence.jsonl"), raw)
            path = root / "evidence.jsonl"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(CAPTURE["snapshot"](path, 8192)[1], raw)
            with self.assertRaises(FileExistsError):
                CAPTURE["save"](root, Path("evidence.jsonl"), b"new")
            alias = root / "alias"
            alias.symlink_to(path)
            with self.assertRaises(OSError):
                CAPTURE["snapshot"](alias, 8192)
            path.chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, "unsafe"):
                CAPTURE["snapshot"](path, 8192)

    def test_approval_is_the_exact_read_only_sibling_payload(self):
        calls = []

        def controller(*argv, data=None):
            calls.append((argv, data))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "README.md").write_text("Tracked E1 source\n")
            task = b"Frozen read-only E1.\n"
            payload = CAPTURE["approved_payload"](root / "worker", root / "common", Path("/pi"), task)
            approval = CAPTURE["approve"](controller, root, "a" * 32, payload)
            digest = CAPTURE["sha"](json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
            expected_target = "worktree:" + "a" * 32 + ":" + CAPTURE["sha"](os.fsencode(root / "worker"))
            self.assertEqual(payload["task"].encode(), task[:-1])
            self.assertEqual(payload["pi"], {"package": "/pi", "writable_files": [], "resume_action_id": None,
                                             "session_id": None})
            checkpoint = json.loads(calls[0][1])
            self.assertEqual(checkpoint["plan"]["sha256"], CAPTURE["sha"]((root / "README.md").read_bytes()))
            self.assertEqual(calls[1][0], ("action-approve", CAPTURE["ACTION"], "--holder", CAPTURE["LOCAL"],
                                          "--generation", "1", "--kind", "spawn", "--target", expected_target,
                                          "--payload-sha256", digest))
            self.assertEqual(approval["payload_sha256"], digest)

    def test_answer_only_uses_final_visible_stop(self):
        entry = {"type": "message", "message": {"role": "assistant", "stopReason": "stop",
                 "content": [{"type": "thinking", "thinking": "private reasoning"},
                             {"type": "text", "text": "exact answer"}]}}
        source = CAPTURE["encoded"]({"type": "session"}) + CAPTURE["encoded"](entry)
        self.assertEqual(CAPTURE["final_answer"](source), b"exact answer")
        entry["message"]["stopReason"] = "error"
        with self.assertRaisesRegex(RuntimeError, "did not finish"):
            CAPTURE["final_answer"](CAPTURE["encoded"](entry))


if __name__ == "__main__":
    unittest.main()
