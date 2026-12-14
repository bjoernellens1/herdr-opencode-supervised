"""CPU checks for the installed Pi handback acceptance boundary."""

import hashlib
import json
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


BENCH = Path(__file__).resolve().parents[1] / "docs/bench"
HANDOFF = runpy.run_path(str(BENCH / "gufo-managed-pi-handback.py"))
SHARING = runpy.run_path(str(BENCH / "gufo-managed-q4-sharing.py"))
RESTART = runpy.run_path(str(BENCH / "gufo-managed-worker-restart.py"))
CODEX_ACK = runpy.run_path(str(BENCH / "gufo-managed-codex-ack.py"))


class PhysicalHandbackGate(unittest.TestCase):
    def test_codex_dispatch_cli_selects_the_separate_installed_native_spawn_arm(self):
        codex, hc, pi = Path("/private/codex"), Path("/private/hc"), Path("/private/pi")
        flags = ["probe", "--approved-managed-window", "--pi-codex-dispatch", str(codex),
                 "--hc", str(hc), "--pi-prefix", str(pi)]
        probe = Mock(return_value={"passed": True})
        with patch.dict(SHARING["main"].__globals__, live_probe=probe), patch.object(SHARING["sys"], "argv", flags), \
                patch.object(SHARING["signal"], "signal"), patch("builtins.print"):
            self.assertEqual(SHARING["main"](), 0)
        probe.assert_called_once_with(None, False, False, process_loss=None, shared_pi=None, operator_default=False,
                                      codex_pi=(hc, pi, codex))

    def test_codex_ack_cli_selects_only_the_existing_scoped_inflight_arm(self):
        codex, hc, pi = Path("/private/codex"), Path("/private/hc"), Path("/private/pi")
        flags = ["probe", "--approved-managed-window", "--pi-codex-ack", str(codex), "--hc", str(hc), "--pi-prefix", str(pi)]
        probe = Mock(return_value={"passed": True})
        with patch.dict(SHARING["main"].__globals__, live_probe=probe), patch.object(SHARING["sys"], "argv", flags), \
                patch.object(SHARING["signal"], "signal"), patch("builtins.print"):
            self.assertEqual(SHARING["main"](), 0)
        probe.assert_called_once_with(None, False, False, process_loss=None, shared_pi=None, operator_default=False,
                                      inflight_pi=(hc, pi), codex_ack=codex)

    def test_codex_ack_rejects_replaced_native_seed_before_controller_or_launcher(self):
        root = Path(__file__).parent
        path = root / Path(__file__).name
        info = path.stat()
        command = Mock()
        request = {"seed": {"rollout": str(path), "inode": [info.st_dev, info.st_ino], "bytes": info.st_size,
                            "sha256": "0" * 64}}
        with self.assertRaisesRegex(RuntimeError, "original native Codex rollout changed"):
            CODEX_ACK["acknowledge"](root, root, root, SimpleNamespace(), request, command, "fixture", "reply", Mock())
        command.assert_not_called()

    def test_codex_ack_requires_official_one_shot_and_same_ledger_continuation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "rollout.jsonl"
            original = b'{"type":"session_meta"}\n'
            path.write_bytes(original)
            info = path.stat()
            seed = {"rollout": str(path), "inode": [info.st_dev, info.st_ino], "bytes": len(original),
                    "sha256": hashlib.sha256(original).hexdigest(), "session": "session", "scripted_requests": 1}
            request = {"seed": seed, "holder": "codex:private", "attempt": "attempt", "sequence": 2,
                       "project": "test", "enrollment": "enrollment", "pending_reports": [{"id": "seed"}, {"id": "pi"}]}
            server = SimpleNamespace(error=None)

            def command(*argv):
                if "cloud-session-resume-check" in argv:
                    return json.dumps({"session": "session", "enrollment": "enrollment"})
                self.assertIn(root / "hos-cloud-resume", argv)
                self.assertIn("--once", argv)
                self.assertIn("--approve", argv)
                server.posts = server.requests = server.step = 4
                server.operator_observed = ("scoped", "receipt")
                path.write_bytes(original + b'{"type":"resumed"}\n')
                return '\n'.join(map(json.dumps, [{"thread_id": "session"}, {"item": {"text": "acknowledged"}}]))

            with sqlite3.connect(root / "supervisor.db") as db:
                db.execute("CREATE TABLE cloud_session_continuations (project, generation, attempt, checkpoint_sequence,"
                           " enrollment, original_generation)")
                db.execute("INSERT INTO cloud_session_continuations VALUES ('test', 3, 'attempt', 2, 'enrollment', 1)")
            launches = Mock(return_value=[(3, "codex:private", "codex", "attempt", 2, "enrollment", "session", "a", "b")])
            result = CODEX_ACK["acknowledge"](root, root, root, server, request, command, "fixture", "acknowledged", launches)
            self.assertEqual(result["native_codex_acknowledged_report"], "pi")
            self.assertEqual(result["native_codex_scripted_requests"], 5)
            launches.assert_called_once_with(root, "test")

    def test_seed_diagnostic_keeps_exact_matching_and_hides_the_response(self):
        marker = "HOS-RESTART-1234ABCD"
        prompt = RESTART["seed_marker_prompt"](marker, padded=True)
        self.assertTrue(prompt.startswith(f"Remember verification key {marker}. \nSeed archive 0:"))
        self.assertTrue(prompt.endswith("Reply with only that key and use no tools.\n"))

        def append(answer):
            return (json.dumps({"type": "message", "message": {"role": "assistant", "stopReason": "stop",
                                "content": [{"type": "text", "text": answer}]}}) + "\n").encode()

        RESTART["committed_marker"](append(marker), marker, phase="handback seed")
        with self.assertRaisesRegex(RuntimeError, r"handback seed .* marker .*marker_offset=4, code_fence=True") as error:
            RESTART["committed_marker"](append(f"```\n{marker}\n```\nprivate fixture phrase"), marker, phase="handback seed")
        self.assertNotIn("private fixture phrase", str(error.exception))

    def test_requires_wrapper_before_gateway_access(self):
        run = SHARING["live_probe"]
        with patch.dict(os.environ, {"HOS_MANAGED_GATEWAY_EXPERIMENT_FD": ""}):
            del os.environ["HOS_MANAGED_GATEWAY_EXPERIMENT_FD"]
            with self.assertRaisesRegex(RuntimeError, "requires hos experiment --managed-gateway"):
                run(None, inflight_pi=(Path("/hc"), Path("/pi")))

    def test_requires_native_processing_and_a_valid_task(self):
        active = HANDOFF["active_task"]
        self.assertIsNone(active({"active": 1, "processing": 0, "pending": 0, "task_id": 7}))
        self.assertEqual(active({"active": 1, "processing": 1, "pending": 0, "task_id": 7}), 7)
        for row in ({"active": 2, "processing": 1, "pending": 0, "task_id": 7},
                    {"active": 1, "processing": 1, "pending": 1, "task_id": 7},
                    {"active": 1, "processing": 1, "pending": 0},
                    {"active": 1, "processing": 1, "pending": 0, "task_id": True}):
            with self.subTest(row=row), self.assertRaises(RuntimeError):
                active(row)

    def test_claim_requires_same_native_task_and_registration_on_both_sides(self):
        claim = HANDOFF["claim_in_flight"]
        original = (7, {"name": "retired", "pid": 42, "start": "123"})
        replies = ({"owner": {"state": "managed_handback_pending"}},
                   {"owner": {"holder": "cloud", "generation": 3, "state": "active"}})
        changed_task = (8, original[1])
        changed_pid = (7, dict(original[1], pid=43))
        for observed, expected_calls in (((None, original), 1), ((changed_task, original), 1),
                                         ((original, None), 2), ((original, changed_task), 2),
                                         ((original, changed_pid), 2)):
            with self.subTest(observed=observed):
                controller = Mock(side_effect=replies)
                with self.assertRaisesRegex(RuntimeError, "same .*Pi request"):
                    claim(controller, Mock(side_effect=observed), original, ("--approve",), 1, "local", "cloud")
                self.assertEqual(controller.call_count, expected_calls)
        controller = Mock(side_effect=replies)
        times = claim(controller, Mock(side_effect=(original, original)), original, ("--approve",), 1, "local", "cloud")
        self.assertLessEqual(*times)
        self.assertEqual([call.args[:2] for call in controller.call_args_list],
                         [("handback-stage", "--approve"), ("handback-claim", "--approve")])
