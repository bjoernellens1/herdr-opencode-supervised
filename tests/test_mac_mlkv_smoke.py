"""Provider-free checks for the Mac MLKV smoke's admission and evidence boundaries."""

from contextlib import redirect_stderr
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import runpy
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "docs/bench/mac-mlkv-smoke.py"
SPEC = importlib.util.spec_from_file_location("mac_mlkv_smoke", SCRIPT)
MAC = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MAC)
ANE_SPEC = importlib.util.spec_from_file_location("mac_ane_bench", SCRIPT.with_name("mac-ane-bench.py"))
ANE = importlib.util.module_from_spec(ANE_SPEC)
ANE_SPEC.loader.exec_module(ANE)
WARM_INSTANCE = "857060a2-537b-499e-9f7e-f2bf81a2b47a"


class MacMLKVSmoke(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.lease = self.root / "native-mac-accelerator.lease"
        lease_path = patch.object(MAC, "benchmark_lease", return_value=self.lease)
        lease_path.start()
        self.addCleanup(lease_path.stop)

    def test_native_pressure_refusal_precedes_artifact_access(self):
        for value in ("", "2", "4", "1\n2"):
            with self.subTest(value=value), \
                 patch.object(MAC, "sys", SimpleNamespace(platform="darwin")), \
                 patch.object(MAC.platform, "machine", return_value="arm64"), \
                 patch.object(MAC.subprocess, "check_output", return_value=value), \
                 patch.object(MAC, "stage_files") as stage:
                with self.assertRaises(MAC.PressureStop):
                    MAC.smoke(SimpleNamespace())
                stage.assert_not_called()

    def test_existing_gpu_owner_defers_ane_without_artifact_reads(self):
        adapter = runpy.run_path(str(SCRIPT.parents[2] / "scripts/hos-mac-gpu"))
        with patch.dict(adapter["mac_leases"].__wrapped__.__globals__, {"benchmark_lease": lambda: self.lease}), \
                patch.object(MAC, "require_normal_pressure"), patch.object(MAC, "stage_files") as stage, \
                patch.object(MAC, "run_child") as child:
            with adapter["mac_leases"](self.root / "model"):
                identity = self.lease.stat().st_ino
                with self.assertRaisesRegex(MAC.AcceleratorBusy, "already held"):
                    MAC.smoke(SimpleNamespace())
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as result:
                    MAC.main(["run", "--model-dir", "/missing", "--tokenizer-dir", "/missing",
                              "--runner", "/missing", "--evidence-dir", "/missing"])
                self.assertEqual(result.exception.code, 75)
                stage.assert_not_called()
                child.assert_not_called()
                self.assertEqual(self.lease.stat().st_ino, identity)
            self.assertFalse(self.lease.exists())
            with MAC.managed_admission():
                with self.assertRaises(FileExistsError), adapter["mac_leases"](self.root / "model"):
                    self.fail("GPU unexpectedly bypassed the ANE-held lease")
                self.assertTrue(self.lease.exists())
            self.assertFalse(self.lease.exists())

    def test_paired_ane_comparison_defers_before_reading_any_inputs(self):
        self.lease.mkdir()
        guard = {name: getattr(MAC, name) for name in ("managed_admission", "PressureStop", "AcceleratorBusy")}
        with patch.object(MAC, "require_normal_pressure"), patch.object(ANE.runpy, "run_path", return_value=guard), \
                patch.object(ANE, "run_comparison") as compare, redirect_stderr(io.StringIO()):
            self.assertEqual(ANE.run(SimpleNamespace()), 75)
            compare.assert_not_called()
        self.assertTrue(self.lease.is_dir())

    def test_scope_retains_unknown_child_or_replaced_owner(self):
        with patch.object(MAC.subprocess, "Popen", side_effect=KeyboardInterrupt):
            with self.assertRaisesRegex(ValueError, "child exit is unresolved"), MAC.accelerator_lease() as owner:
                owner.spawn("/unused")
        self.assertTrue(self.lease.is_dir())
        self.lease.rmdir()
        old = self.root / "former-lease"
        with self.assertRaisesRegex(ValueError, "changed owner"), MAC.accelerator_lease():
            self.lease.rename(old)
            self.lease.mkdir()
        self.assertTrue(old.is_dir())
        self.assertTrue(self.lease.is_dir())

    def test_exact_stage_and_wrong_artifact_rejection(self):
        payload = b"abc"
        for method in ("git", "lfs"):
            with self.subTest(method=method), patch.object(MAC, "require_normal_pressure"):
                root = self.root / method
                source = root / "source"
                source.mkdir(parents=True)
                path = source / "weight"
                path.write_bytes(payload)
                spec = {"path": "weight", "size_bytes": 3,
                        "git_blob_sha1": hashlib.sha1(b"blob 3\0abc").hexdigest()}
                if method == "lfs":
                    spec["lfs_sha256"] = hashlib.sha256(payload).hexdigest()

                MAC.stage_files(source, root / "working", [spec])
                self.assertEqual((root / "working" / "weight").read_bytes(), payload)
                path.write_bytes(b"bad")
                with self.assertRaisesRegex(ValueError, "digest or size mismatch"):
                    MAC.stage_files(source, root / "wrong-digest", [spec])
                path.unlink()
                outside = root / "outside"
                outside.write_bytes(payload)
                path.symlink_to(outside)
                with self.assertRaisesRegex(ValueError, "regular pinned file"):
                    MAC.stage_files(source, root / "symlink", [spec])

    def test_pressure_change_after_start_reaps_only_owned_group(self):
        scratch = self.root / "scratch"
        scratch.mkdir()
        evidence = self.root / "evidence"
        evidence.mkdir()
        binary = self.root / "native"
        binary.write_bytes(b"synthetic executable")
        receipt = {}
        child = MagicMock(pid=91051)
        child.__enter__.return_value = child
        child.poll.side_effect = [None, None, -signal.SIGTERM]
        with patch.object(MAC, "require_normal_pressure",
                          side_effect=[None, MAC.PressureStop("warning")]), \
             patch.object(MAC.subprocess, "Popen", return_value=child) as started, \
             patch.object(MAC.os, "killpg") as stopped:
            with self.assertRaisesRegex(MAC.PressureStop, "warning"):
                MAC.run_child(binary, scratch, evidence, receipt)
        self.assertTrue(receipt["child_started"])
        self.assertTrue(receipt["child_reaped"])
        self.assertTrue(started.call_args.kwargs["start_new_session"])
        profile = started.call_args.args[0][2]
        self.assertIn("(deny network*)", profile)
        self.assertIn("Documents", profile)
        stopped.assert_called_once_with(child.pid, signal.SIGTERM)
        child.wait.assert_called_once_with(timeout=3)

    def test_termination_reaps_ane_child_before_releasing_lease(self):
        scratch, evidence = self.root / "scratch", self.root / "evidence"
        scratch.mkdir()
        evidence.mkdir()
        binary = self.root / "native"
        binary.write_bytes(b"synthetic executable")
        receipt = {}
        child = MagicMock(pid=91051)
        child.__enter__.return_value = child
        child.poll.side_effect = [None, None, -signal.SIGTERM, -signal.SIGTERM]

        def terminate(_):
            self.assertTrue(self.lease.is_dir())
            signal.raise_signal(signal.SIGTERM)

        previous = signal.getsignal(signal.SIGTERM)
        with patch.object(MAC, "require_normal_pressure"), \
                patch.object(MAC.subprocess, "Popen", return_value=child), \
                patch.object(MAC.os, "killpg") as stopped:
            with self.assertRaises(KeyboardInterrupt), MAC.managed_admission() as admission:
                MAC.run_child(binary, scratch, evidence, receipt, observe=terminate, admission=admission)
        self.assertTrue(receipt["child_reaped"])
        self.assertFalse(self.lease.exists())
        self.assertEqual(previous, signal.getsignal(signal.SIGTERM))
        stopped.assert_called_once_with(child.pid, signal.SIGTERM)

    def test_staging_failure_removes_scratch_without_launch(self):
        binary = self.root / "trusted-runner"
        binary.touch(mode=0o700)
        evidence = self.root / "evidence"

        def fail(source, destination, files):
            destination.mkdir()
            (destination / "unfinished").touch()
            raise ValueError("artifact rejected")

        args = SimpleNamespace(runner=binary, evidence_dir=evidence,
                               model_dir=self.root, tokenizer_dir=self.root)
        with patch.object(MAC, "require_normal_pressure"), \
             patch.object(MAC, "stage_files", side_effect=fail) as stage, \
             patch.object(MAC, "run_child") as launched:
            with self.assertRaisesRegex(ValueError, "artifact rejected"):
                MAC.smoke(args)
        launched.assert_not_called()
        self.assertFalse(stage.call_args.args[1].parent.exists())
        receipt = json.loads((evidence / "receipt.json").read_text())
        self.assertFalse(receipt["accepted"])
        self.assertFalse(receipt["child_started"])
        self.assertFalse(self.lease.exists())

    def test_completed_standalone_smoke_releases_after_scoring(self):
        binary = self.root / "trusted-runner"
        binary.touch(mode=0o700)
        evidence = self.root / "evidence"

        def finish(_binary, _scratch, output, receipt, *, admission):
            self.assertTrue(self.lease.is_dir())
            self.assertIsNotNone(admission)
            (output / "runner.log").write_text(
                'HOS_MLKV_RESULT {"prompt_tokens": 40, "token_ids": [15], "answer": "LIME"}\n')
            receipt.update(child_started=True, child_reaped=True)

        args = SimpleNamespace(runner=binary, evidence_dir=evidence,
                               model_dir=self.root, tokenizer_dir=self.root)
        with patch.object(MAC, "require_normal_pressure"), patch.object(MAC, "stage_files"), \
                patch.object(MAC, "run_child", side_effect=finish):
            MAC.smoke(args)
        self.assertTrue(json.loads((evidence / "receipt.json").read_text())["accepted"])
        self.assertFalse(self.lease.exists())

    def test_mixed_or_oversized_output_does_not_pass(self):
        result = {"token_ids": [15, 248045], "prompt_tokens": 40, "answer": "LIME"}

        def native_line(data):
            return "HOS_MLKV_RESULT " + json.dumps(data)

        self.assertEqual(MAC.score(native_line(result)), result)
        for changed in ({"answer": "PLUM"}, {"answer": "LIME or PLUM"}, {"token_ids": [1] * 17},
                        {"token_ids": [True]}, {"prompt_tokens": 129}):
            with self.subTest(changed=changed), \
                 self.assertRaisesRegex(ValueError, "exact answer or token checks"):
                MAC.score(native_line(result | changed))
        with self.assertRaisesRegex(ValueError, "one native generation result"):
            MAC.score("\n".join([native_line(result), native_line(result)]))

    def test_warm_requests_require_one_instance_and_natural_idle_exit(self):
        warm = MAC.WarmMarkers()
        child = SimpleNamespace(pid=413, stdin=io.BytesIO())
        identity = {"pid": child.pid, "instance": WARM_INSTANCE}
        now = 100.0
        with tempfile.TemporaryFile() as log, patch.object(MAC.time, "monotonic", side_effect=lambda: now):
            def emit(tag, **row):
                log.write((f"HOS_MLKV_WARM_{tag} " + json.dumps({**identity, **row}) + "\n").encode())
                log.flush()

            emit("READY")
            warm.advance(log.fileno(), child)
            self.assertEqual(child.stdin.getvalue(), b"first\n")
            now += 1
            emit("RESULT", request="first", prompt_tokens=40, token_ids=[1], answer="LIME")
            warm.advance(log.fileno(), child)
            self.assertEqual(child.stdin.getvalue(), b"first\n")
            now += MAC.WARM_GAP_SECONDS
            warm.advance(log.fileno(), child)
            self.assertEqual(child.stdin.getvalue(), b"first\nsecond\n")
            now += 1
            emit("RESULT", request="second", prompt_tokens=41, token_ids=[2], answer="MINT")
            warm.advance(log.fileno(), child)
            with self.assertRaisesRegex(ValueError, "complete two-request"):
                warm.evidence()
            emit("IDLE", idle_ms=3001)
            warm.capture(log.fileno(), child.pid)
        receipt = warm.evidence()
        self.assertEqual((receipt["pid"], receipt["instance"], receipt["idle_ms"]), (413, WARM_INSTANCE, 3001))
        self.assertEqual([turn["answer"] for turn in receipt["requests"]], ["LIME", "MINT"])
        self.assertEqual([turn["request_wall_seconds"] for turn in receipt["requests"]], [1, 1])
        self.assertEqual(receipt["between_requests_seconds"], MAC.WARM_GAP_SECONDS)

    def test_warm_protocol_refuses_new_instance_wrong_answer_and_early_eviction(self):
        child = SimpleNamespace(pid=413, stdin=io.BytesIO())
        identity = {"pid": child.pid, "instance": WARM_INSTANCE}
        marker = {"request": "first", "prompt_tokens": 40, "token_ids": [1], "answer": "LIME"}
        cases = (
            ("READY", {}, "one exact native model instance"),
            ("RESULT", {**marker, "instance": "95383359-b1cc-4ceb-89d4-62ab00c7f87a"}, "changed model instance"),
            ("RESULT", {**marker, "answer": "MINT"}, "exact answer"),
            ("IDLE", {"idle_ms": 3001}, "expected native idle expiry"),
        )
        for tag, row, detail in cases:
            with self.subTest(tag=tag, row=row), tempfile.TemporaryFile() as log:
                warm = MAC.WarmMarkers()
                log.write(("HOS_MLKV_WARM_READY " + json.dumps(identity) + "\n").encode())
                log.flush()
                warm.advance(log.fileno(), child)
                log.write((f"HOS_MLKV_WARM_{tag} " + json.dumps({**identity, **row}) + "\n").encode())
                log.flush()
                with self.assertRaisesRegex(ValueError, detail):
                    warm.capture(log.fileno(), child.pid)

    def test_warm_lease_loss_reaps_original_child_without_admitting_next_request(self):
        scratch, evidence = self.root / "scratch", self.root / "evidence"
        scratch.mkdir()
        evidence.mkdir()
        binary = self.root / "native"
        runner_bytes = b"synthetic executable"
        binary.write_bytes(runner_bytes)
        receipt = {}
        child = MagicMock(pid=91051)
        child.__enter__.return_value = child
        child.poll.side_effect = [None, None, -signal.SIGTERM, -signal.SIGTERM]
        warm = Mock()
        previous = self.root / "old-lease"

        def replace_lease(pid):
            self.assertEqual(pid, child.pid)
            self.lease.rename(previous)
            self.lease.mkdir()

        with patch.object(MAC, "require_normal_pressure"), patch.object(MAC.subprocess, "Popen", return_value=child), \
                patch.object(MAC.os, "killpg") as stopped:
            with self.assertRaisesRegex(ValueError, "changed owner"), MAC.managed_admission() as admission:
                MAC.run_child(binary, scratch, evidence, receipt, observe=replace_lease, admission=admission,
                              warm=warm, runner_sha256=hashlib.sha256(runner_bytes).hexdigest())
        self.assertTrue(receipt["child_reaped"])
        self.assertTrue(self.lease.is_dir())
        self.assertTrue(previous.is_dir())
        warm.advance.assert_not_called()
        stopped.assert_called_once_with(child.pid, signal.SIGTERM)

    def test_warm_controller_reaps_its_private_scripted_runner_before_acceptance(self):
        sandbox, runner = self.root / "sandbox", self.root / "runner"
        sandbox.write_text(f"#!{sys.executable}\nimport os, sys\nos.execv(sys.argv[3], sys.argv[3:])\n")
        runner.write_text(f"""#!{sys.executable}
import json, os, sys, select
assert sys.argv[-1] == "--warm-markers"
identity = {{"pid": os.getpid(), "instance": "{WARM_INSTANCE}"}}
def emit(tag, **row):
    print("HOS_MLKV_WARM_" + tag, json.dumps(identity | row), flush=True)
emit("READY")
for request, answer in (("first", "LIME"), ("second", "MINT")):
    assert sys.stdin.readline().strip() == request
    emit("RESULT", request=request, answer=answer, prompt_tokens=40, token_ids=[1])
assert not select.select([sys.stdin], [], [], 0.1)[0]
emit("IDLE", idle_ms=3000)
""")
        sandbox.chmod(0o700)
        runner.chmod(0o700)
        args = SimpleNamespace(runner=runner, runner_sha256=hashlib.sha256(runner.read_bytes()).hexdigest(),
                               evidence_dir=self.root / "evidence", model_dir=self.root, tokenizer_dir=self.root)
        with patch.object(MAC, "SANDBOX", str(sandbox)), patch.object(MAC, "stage_files"), \
                patch.object(MAC, "require_normal_pressure"):
            MAC.warm_smoke(args)
        receipt = json.loads((args.evidence_dir / "receipt.json").read_bytes())
        self.assertTrue(all(receipt[key] for key in ("accepted", "child_reaped", "lease_released", "scratch_removed")))
        self.assertEqual(receipt["warm"]["pid"], receipt["child_pid"])
        self.assertEqual(receipt["warm"]["instance"], WARM_INSTANCE)
        self.assertFalse(self.lease.exists())

    def test_manifest_has_only_the_selected_payload(self):
        pins = json.loads(MAC.PINS.read_text())
        for name, count, size in (("model", 13, 1261991992), ("tokenizer", 3, 12827598)):
            with self.subTest(name=name):
                files = pins[name]["files"]
                self.assertEqual(len({file["path"] for file in files}), count)
                self.assertEqual(sum(file["size_bytes"] for file in files), size)
