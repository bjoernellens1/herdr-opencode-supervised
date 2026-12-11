import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


HOOK_PATH = Path(__file__).resolve().parents[1] / "scripts/hos-cloud-session-hook"
LOADER = importlib.machinery.SourceFileLoader("hos_resume_hook", str(HOOK_PATH))
HOOK = importlib.util.module_from_spec(importlib.util.spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(HOOK)


class ClaudeResumeHookTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.worktree = self.root / "checkout"
        self.state = self.root / "status"
        self.launch = self.root / "launch"
        for directory in (self.worktree, self.state, self.launch):
            directory.mkdir(mode=0o700)
        self.path = self.launch / "Claude launch '$one'.json"
        self.data = {
            "project": "smoke-project", "holder": "claude:private", "provider": "claude", "generation": 3,
            "state_dir": str(self.state), "worktree": str(self.worktree), "attempt": "a" * 32,
            "checkpoint_sequence": 1, "nonce": "b" * 32, "session": "11111111-2222-4333-a444-555555555555",
            "enrollment": "c" * 32, "revision": "d" * 40,
        }
        self.write_manifest()
        self.receipt = {key: value for key, value in self.data.items() if key != "state_dir"}
        self.receipt["original_generation"] = 1
        self.artifact = self.launch / "resume-attestation.json"
        self.event = {"hook_event_name": "SessionStart", "source": "resume", "cwd": str(self.worktree),
                      "session_id": self.data["session"], "transcript_path": str(self.root / "transcript.jsonl")}
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.worktree)

    def write_manifest(self, **changes):
        self.path.write_text(json.dumps({**self.data, **changes}))
        self.path.chmod(0o600)

    def invoke(self, *args, event=None, raw=None, expect=0, settings=False):
        raw = json.dumps(self.event if event is None else event).encode() if raw is None else raw
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw))), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = HOOK.main(["--resume-manifest", str(self.path), *args])
        self.assertEqual((result, stderr.getvalue()), (expect, ""))
        if not settings:
            self.assertEqual(stdout.getvalue(), "")
        return stdout.getvalue()

    def helper(self, receipt=None, *, status=0, raw=None):
        stdout = json.dumps(self.receipt if receipt is None else receipt).encode() if raw is None else raw
        return patch.object(HOOK, "run_child", return_value=subprocess.CompletedProcess([], status, stdout))

    def test_gates_exact_controller_receipt_and_sends_only_bounded_event_fields(self):
        self.event["reviewed_payload"] = "ignored fixture data"
        with self.helper() as helper:
            self.invoke()
        binary, command, authority, env, _, event = helper.call_args.args
        self.assertEqual((binary, command), ("hos-supervisor", ("--project", "smoke-project", "cloud-session-resume-attest")))
        self.assertEqual(authority, ("--approve", "--attempt", "a" * 32, "--holder", "claude:private",
                                    "--source", "claude", "--generation", "3", "--expect-sequence", "1",
                                    "--nonce", "b" * 32))
        self.assertEqual(env["HOS_SUPERVISOR_STATE_DIR"], str(self.state))
        self.assertEqual(json.loads(event), {key: value for key, value in self.event.items() if key != "reviewed_payload"})
        self.assertEqual(stat.S_IMODE(self.artifact.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.artifact.read_bytes()), self.receipt)
        self.assertEqual(set(self.launch.iterdir()), {self.path, self.artifact})

    def test_add_only_publication_refuses_conflict_and_keeps_equal_receipt(self):
        with self.helper():
            self.invoke()
            first = self.artifact.stat()
            self.invoke()
            self.assertEqual((self.artifact.stat().st_ino, self.artifact.stat().st_mtime_ns),
                             (first.st_ino, first.st_mtime_ns))
            self.artifact.write_text("existing private receipt")
            self.invoke(expect=1)
            self.assertEqual(self.artifact.read_text(), "existing private receipt")
            self.artifact.unlink()
            target = self.root / "existing"
            target.write_text("unrelated content")
            self.artifact.symlink_to(target)
            self.invoke(expect=1)
            self.assertTrue(self.artifact.is_symlink())
            self.assertEqual(target.read_text(), "unrelated content")

    def test_resume_settings_are_read_only_and_emit_only_one_resume_hook(self):
        with self.helper() as helper:
            result = self.invoke("--claude-resume-settings", raw=b"settings do not read stdin", settings=True)
            os.chdir(self.root)
            self.invoke("--claude-resume-settings", expect=1)
        helper.assert_not_called()
        hooks = json.loads(result)["hooks"]
        self.assertEqual(set(hooks), {"SessionStart"})
        matcher, = hooks["SessionStart"]
        self.assertEqual(matcher["matcher"], "resume")
        hook, = matcher["hooks"]
        self.assertEqual((hook["type"], hook["timeout"]), ("command", 3))
        self.assertEqual(shlex.split(hook["command"]),
                         [sys.executable, "-I", "-B", str(HOOK_PATH), "--resume-manifest", str(self.path)])
        self.assertEqual(set(self.launch.iterdir()), {self.path})
        self.artifact.write_text("existing launch receipt")
        self.invoke("--claude-resume-settings", expect=1)

    def test_unrelated_or_malformed_events_never_reach_controller(self):
        with self.helper() as helper:
            for changes in ({"source": "startup"}, {"source": "compact"}, {"agent_id": "worker"},
                            {"is_sidechain": True}, {"hook_event_name": "SessionEnd"}, {"cwd": str(self.root)},
                            {"session_id": "ffffffff-ffff-4fff-afff-ffffffffffff"}):
                with self.subTest(changes=changes):
                    self.invoke(event={**self.event, **changes})
            self.invoke(event={**self.event, "transcript_path": None}, expect=1)
            self.invoke(raw=b"x" * (HOOK.EVENT_BYTES + 1), expect=1)
        helper.assert_not_called()
        self.assertFalse(self.artifact.exists())

    def test_untrusted_manifests_and_directories_never_reach_controller(self):
        with self.helper() as helper:
            self.launch.chmod(0o750)
            self.invoke(expect=1)
            self.launch.chmod(0o700)
            self.path.chmod(0o644)
            self.invoke(expect=1)
            self.path.chmod(0o400)
            self.invoke(expect=1)
            self.path.chmod(0o600)
            for changes in ({"nonce": "A" * 32}, {"checkpoint_sequence": True}, {"generation": 2},
                            {"provider": "codex"}, {"capture_on_close": False}):
                with self.subTest(changes=changes):
                    self.write_manifest(**changes)
                    self.invoke(expect=1)
            self.write_manifest()
            original = self.path.rename(self.launch / "real-manifest.json")
            self.path.symlink_to(original)
            self.invoke(expect=1)
        helper.assert_not_called()
        self.assertFalse(self.artifact.exists())

    def test_fenced_or_mismatched_controller_output_is_private_and_never_published(self):
        for changes in ({"session": "wrong"}, {"checkpoint_sequence": True}, {"nonce": "f" * 32},
                        {"worktree": str(self.root)}, {"original_generation": 2}, {"unexpected": "private data"}):
            with self.subTest(changes=changes), self.helper({**self.receipt, **changes}):
                self.invoke(expect=1)
        with self.helper(status=4):
            self.invoke(expect=1)
        with self.helper(raw=b"x" * (HOOK.EVENT_BYTES + 1)):
            self.invoke(expect=1)
        self.assertFalse(self.artifact.exists())

    def test_manifest_replacement_during_attestation_is_refused(self):
        def mutate(*args):
            self.write_manifest(nonce="f" * 32)
            return subprocess.CompletedProcess(args, 0, json.dumps(self.receipt).encode())

        with patch.object(HOOK, "run_child", side_effect=mutate):
            self.invoke(expect=1)
        self.assertFalse(self.artifact.exists())


if __name__ == "__main__":
    unittest.main()
