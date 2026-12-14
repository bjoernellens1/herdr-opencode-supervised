"""CPU checks for the fixed, operator-owned Mac GPU service."""

import contextlib
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import stat
import tarfile
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/hos-mac-gpu"
LOADER = importlib.machinery.SourceFileLoader("hos_mac_gpu", str(SCRIPT))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
MAC = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(MAC)


class MacGpuLifecycle(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.agent = MAC.LaunchAgent(self.state)
        self.image = self.fake_file(self.root / "image", b"image")
        self.archive = self.fake_file(self.root / "splash.tgz", b"archive")
        self.model = self.root / "model"
        self.model.mkdir()
        self.draft = self.root / "draft"
        self.draft.mkdir()
        self.args = SimpleNamespace(image=self.image, splash_archive=self.archive, model_dir=self.model,
                                    draft_dir=self.draft, port=17929, idle_seconds=None)
        self.weights = self.fake_file(self.draft / "model.safetensors", b"draft")
        draft_config = b"{}"
        self.fake_file(self.draft / "config.json", draft_config)
        self.gguf = {name: self.fake_file(self.model / name, name.encode()) for name in MAC.GGUF}
        pins = patch.multiple(MAC, IMAGE_SHA=MAC.digest(self.image), SPLASH_SHA=MAC.digest(self.archive),
                              DRAFT_SHA=MAC.digest(self.weights),
                              GGUF={name: MAC.digest(path) for name, path in self.gguf.items()},
                              DRAFT_CONFIG=hashlib.sha1(b"blob 2\0" + draft_config).hexdigest())
        pins.start()
        self.addCleanup(pins.stop)

    def fake_file(self, path, value):
        path.write_bytes(value)
        path.chmod(0o600)
        return path

    def prepare(self):
        with patch.object(self.agent, "job", return_value=None):
            self.agent.prepare(self.args)
        return self.agent.prepared()

    @staticmethod
    def output(stdout="", stderr="", returncode=0):
        return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)

    @staticmethod
    def identity(pid, _name):
        return (pid, 412 if pid == 437 else 1, "birth")

    def recovery_fixture(self):
        profile = self.prepare()
        generation = "38b62135-ef43-4af4-989f-e3686f8279b0"
        scratch = self.state / "run-pinned"
        scratch.mkdir(mode=0o700)
        (scratch / "image").mkdir(mode=0o700)
        native = self.root / "native-mac-accelerator.lease"
        lease = patch.object(MAC, "benchmark_lease", return_value=native)
        lease.start()
        self.addCleanup(lease.stop)
        active = {"supervisor_pid": 412, "port": profile["port"]}
        MAC.write_json(self.agent.active_file, active)
        MAC.write_json(self.agent.ready_file, {**active, "pid": 437})
        born = "2026-12-14T01:53:13"
        processes = [
            {"pid": 412, "parent": 1, "born": born, "executable": "/pinned/python"},
            {"pid": 437, "parent": 412, "born": born, "executable": str(scratch / "image" / MAC.OMLX_EXECUTABLE)},
        ]
        with patch.object(MAC, "process_stamp", side_effect=processes), \
                patch.object(MAC, "image_attachment", return_value="/dev/disk99s1"), \
                patch.object(self.agent, "job", return_value={"pid": 412, "runs": 1}), \
                self.assertRaises(MAC.CleanupFailed), MAC.mac_leases(self.model, generation=generation) as claims:
            self.agent.record_ready_generation(profile, active, scratch, 437, generation, claims)
            raise MAC.CleanupFailed("fixture retains the verified generation")
        return profile, generation, scratch

    @contextlib.contextmanager
    def dead_generation(self, *, pids=True, workers=None, socket_closed=True, runs=1):
        with patch.object(self.agent, "job", return_value={"pid": None, "runs": runs}), \
                patch.object(MAC, "pid_is_absent", return_value=pids), \
                patch.object(MAC, "live_runtime_processes", return_value=workers or []), \
                patch.object(MAC, "listener_is_absent", return_value=socket_closed), patch.object(MAC.time, "sleep"):
            yield

    def interrupted_preparing_fixture(self, *, staging=False):
        profile = self.prepare()
        native = self.root / "native-mac-accelerator.lease"
        lease = patch.object(MAC, "benchmark_lease", return_value=native)
        lease.start()
        self.addCleanup(lease.stop)
        pid = os.getpid()
        owner = {"pid": pid, "parent": 1, "born": "2026-12-14T01:53:13", "executable": "/pinned/python"}

        def verify_hashes(*_, **options):
            self.assertTrue(options["hashes"])
            record = MAC.read_json(self.agent.recovery_file)
            self.assertEqual((record["phase"], record["supervisor"], record["runs"]), ("preparing", owner, 1))
            for claim, path in zip(record["leases"], MAC.lease_paths(self.model), strict=True):
                MAC.verify_lease(claim, path, record["generation"])
            if not staging:
                raise MAC.CleanupFailed("fixture interrupts before the pinned input hashes finish")

        def create_scratch(*_, **__):
            self.assertEqual(MAC.read_json(self.agent.recovery_file)["phase"], "staging")
            raise MAC.CleanupFailed("fixture interrupts before scratch creation")

        def running_job(*, with_runs=False):
            return {"pid": pid, "runs": 1} if with_runs else {"pid": pid}

        with patch.object(self.agent, "job", side_effect=running_job), patch.object(MAC.signal, "signal"), \
                patch.object(MAC, "memory_pressure", return_value=1), \
                patch.object(MAC, "process_stamp", return_value=owner), \
                patch.object(MAC, "validate_inputs", side_effect=verify_hashes), \
                patch.object(MAC.tempfile, "mkdtemp", side_effect=create_scratch) as make_scratch:
            with self.assertRaisesRegex(MAC.CleanupFailed, "fixture interrupts"):
                self.agent.serve(profile)
            self.assertEqual(make_scratch.call_count, int(staging))
        return profile, MAC.read_json(self.agent.recovery_file)

    def interrupted_mount_fixture(self, boundary):
        profile = self.prepare()
        native = self.root / "native-mac-accelerator.lease"
        lease = patch.object(MAC, "benchmark_lease", return_value=native)
        lease.start()
        self.addCleanup(lease.stop)
        pid = os.getpid()
        signer_pid = pid + 1
        scratch = None

        def image_command(*args, **kwargs):
            nonlocal scratch
            self.assertEqual(args[:2], (MAC.HDIUTIL, "attach"))
            scratch = Path(args[args.index("-mountpoint") + 1]).parent
            self.assertEqual(MAC.read_json(self.agent.recovery_file)["phase"], "staging")
            if boundary == "attach":
                raise MAC.sp.TimeoutExpired(args, 25)

        def process(pid_to_observe, _name):
            if pid_to_observe == signer_pid and boundary == "signer-unverified":
                raise MAC.NativeProcessWait("fixture cannot identify the signer")
            parent, executable = (1, "/pinned/python") if pid_to_observe == pid else (pid, MAC.CODESIGN)
            return {"pid": pid_to_observe, "parent": parent, "born": "2026-12-14T01:53:13", "executable": executable}

        def verify_signature(_app, _stopping, *, witness):
            expected = "staging" if boundary == "signer-unverified" else "mounted-signing"
            self.assertEqual(witness(signer_pid), boundary != "signer-unverified")
            self.assertEqual(MAC.read_json(self.agent.recovery_file)["phase"], expected)
            if boundary in ("signer-unverified", "mounted-signing"):
                raise MAC.CleanupFailed("fixture interrupts signature verification")
            return True

        def settings(*_args):
            record = MAC.read_json(self.agent.recovery_file)
            self.assertEqual((record["phase"], record["signer"]), ("mounted", None))
            if boundary == "mounted":
                raise MAC.CleanupFailed("fixture interrupts the verified mount")

        def launch(*_args, **_kwargs):
            self.assertEqual(MAC.read_json(self.agent.recovery_file)["phase"], "spawn-pending")
            raise MAC.CleanupFailed("fixture interrupts model spawn")

        def running_job(*, with_runs=False):
            return {"pid": pid, "runs": 1} if with_runs else {"pid": pid}

        with patch.object(self.agent, "job", side_effect=running_job), patch.object(MAC.signal, "signal"), \
                patch.object(MAC, "memory_pressure", return_value=1), patch.object(MAC, "stage_splash"), \
                patch.object(MAC, "command", side_effect=image_command) as command, \
                patch.object(MAC, "image_attachment", return_value="/dev/disk99s1") as identify_mount, \
                patch.object(MAC, "process_stamp", side_effect=process), \
                patch.object(MAC, "verify_signature", side_effect=verify_signature), \
                patch.object(MAC, "write_settings", side_effect=settings), patch.object(MAC.sp, "Popen", side_effect=launch):
            with self.assertRaises(MAC.CleanupFailed):
                self.agent.serve(profile)
            command.assert_called_once()
            if boundary == "attach":
                identify_mount.assert_not_called()
        self.assertTrue(scratch.is_dir())
        return profile, MAC.read_json(self.agent.recovery_file), scratch

    def test_prepare_pins_private_job_and_is_idempotent(self):
        profile = self.prepare()
        self.assertEqual(self.prepare(), profile)
        self.assertNotIn("idle_seconds", profile)
        self.assertEqual(profile["adapter"], str(SCRIPT))
        agent = plistlib.loads(self.agent.plist.read_bytes())
        self.assertTrue(agent["Label"].startswith("local.hos.mac-gpu."))
        self.assertFalse(agent["RunAtLoad"])
        self.assertFalse(agent["KeepAlive"])
        self.assertEqual(agent["ProgramArguments"][1:],
                         ["-I", "-B", str(SCRIPT), "--state", str(self.state), "_serve"])
        self.assertEqual(agent["EnvironmentVariables"], MAC.SYSTEM_ENV)
        self.assertEqual(self.agent.snapshot(profile, None),
                         {"state": "stopped", "model": MAC.MODEL, "context": MAC.CONTEXT})
        for file in (self.agent.profile_file, self.agent.plist):
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)

        self.args.port += 1
        with patch.object(self.agent, "job", return_value=None), self.assertRaisesRegex(ValueError, "existing profile differs"):
            self.agent.prepare(self.args)
        self.assertEqual(self.agent.prepared(), profile)

    def test_checked_runtime_assets_and_unexpected_model_refused(self):
        profile = self.prepare()
        MAC.validate_inputs(profile, hashes=True)
        self.fake_file(self.image, b"wrong")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            MAC.validate_inputs(profile, hashes=True)
        self.fake_file(self.model / "extra.gguf", b"unapproved")
        with self.assertRaisesRegex(ValueError, "exactly the two pinned GGUF"):
            MAC.validate_inputs(profile, hashes=False)

    def test_idle_period_is_bound_to_prepared_profile_job_and_native_model(self):
        argv = ["--state", str(self.state), "prepare", "--image", str(self.image),
                "--splash-archive", str(self.archive), "--model-dir", str(self.model),
                "--draft-dir", str(self.draft), "--idle-seconds", "300"]
        with patch.object(MAC.platform, "system", return_value="Darwin"), \
                patch.object(MAC.platform, "machine", return_value="arm64"), \
                patch.object(MAC.os, "umask"), \
                patch.object(MAC.LaunchAgent, "job", return_value=None):
            MAC.main(argv)
        profile = self.agent.prepared()
        self.assertEqual(profile["idle_seconds"], 300)
        self.assertEqual(plistlib.loads(self.agent.plist.read_bytes())["EnvironmentVariables"],
                         {**MAC.SYSTEM_ENV, MAC.IDLE_ENV: "300"})
        MAC.write_settings(self.state, self.root / "splash-launcher", self.draft, profile["idle_seconds"])
        settings = MAC.read_json(self.state / "model_settings.json")
        self.assertEqual(settings["models"][MAC.MODEL]["ttl_seconds"], 300)
        self.assertNotIn("is_pinned", settings["models"][MAC.MODEL])
        self.assertEqual(self.agent.snapshot(profile, None)["idle_seconds"], 300)
        self.args.idle_seconds = 301
        with patch.object(self.agent, "job", return_value=None), self.assertRaisesRegex(ValueError, "existing profile differs"):
            self.agent.prepare(self.args)
        MAC.write_json(self.agent.profile_file, {**profile, "idle_seconds": 302})
        with self.assertRaisesRegex(ValueError, "plist does not match"):
            self.agent.prepared()

    def test_private_profile_rejects_bad_idle_types_bounds_and_unknown_keys(self):
        profile = self.prepare()
        for invalid in (True, False, None, "1", 1.0, 0, -1, MAC.MAX_IDLE_SECONDS + 1):
            with self.subTest(idle_seconds=invalid):
                MAC.write_json(self.agent.profile_file, {**profile, "idle_seconds": invalid})
                with self.assertRaisesRegex(ValueError, "invalid private Mac GPU profile"):
                    self.agent.prepared()
        MAC.write_json(self.agent.profile_file, {**profile, "ttl_seconds": 1})
        with self.assertRaisesRegex(ValueError, "invalid private Mac GPU profile"):
            self.agent.prepared()
        duplicate = json.dumps(profile)[:-1] + ', "idle_seconds": 1, "idle_seconds": 2}'
        self.agent.profile_file.write_text(duplicate)
        with self.assertRaisesRegex(ValueError, "repeats a JSON field"):
            self.agent.prepared()

    def test_opt_in_ready_receipt_must_keep_the_exact_idle_period(self):
        self.args.idle_seconds = 1
        profile = self.prepare()
        active = {"supervisor_pid": 412, "port": profile["port"], "idle_seconds": 1}
        MAC.write_json(self.agent.active_file, active)
        MAC.write_json(self.agent.ready_file, {**active, "pid": 437, "idle_seconds": True})
        with patch.object(MAC, "runnable_process", side_effect=self.identity), \
                self.assertRaisesRegex(ValueError, "stale Mac GPU"):
            self.agent.snapshot(profile, {"pid": 412})
        MAC.write_json(self.agent.ready_file, {**active, "pid": 437})
        with patch.object(MAC, "runnable_process", side_effect=self.identity), \
                patch.object(self.agent, "job", return_value={"pid": 412}), patch.object(MAC, "verify_listener"):
            self.assertEqual(self.agent.snapshot(profile, {"pid": 412})["idle_seconds"], 1)

    def test_opt_in_service_checks_launchd_idle_period_before_acquiring_a_lease(self):
        self.args.idle_seconds = 5
        profile = self.prepare()
        with patch.object(self.agent, "job", return_value={"pid": os.getpid()}), \
                patch.dict(os.environ, {MAC.IDLE_ENV: "2"}), patch.object(MAC, "mac_leases") as lease:
            with self.assertRaisesRegex(ValueError, "launchd did not supply the prepared Mac GPU idle period"):
                self.agent.serve(profile)
            lease.assert_not_called()
        with patch.object(self.agent, "job", return_value={"pid": os.getpid()}), \
                patch.dict(os.environ, {MAC.IDLE_ENV: "5"}), patch.object(MAC.signal, "signal"), \
                patch.object(MAC, "memory_pressure", return_value=1), \
                patch.object(MAC, "mac_leases", return_value=contextlib.nullcontext()), \
                patch.object(self.agent, "run_model") as run:
            self.agent.serve(profile)
            self.assertEqual(run.call_args.args[1]["idle_seconds"], 5)

    def test_scrubbed_local_launch_matches_measured_settings(self):
        launcher = self.root / "splash"
        args = MAC.launch_arguments(self.root, self.state, self.model, self.args.port)
        self.assertEqual(args[:3], ["/usr/bin/sandbox-exec", "-p", MAC.SANDBOX])
        self.assertIn("(deny network*)", args[2])
        self.assertIn('(allow network-outbound (remote ip "localhost:*"))', args[2])
        self.assertIn("--no-cache", args)
        self.assertEqual(args[args.index("--host") + 1], "127.0.0.1")
        self.assertEqual(args[args.index("--max-concurrent-requests") + 1], "1")
        self.assertEqual(args[args.index("--memory-guard-gb") + 1], "16")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key", "HTTPS_PROXY": "http://example.test"}):
            env = MAC.child_environment(self.state)
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertEqual(env["HF_HUB_OFFLINE"], "1")
        self.assertEqual(env["HOME"], str(self.state / "home"))

        MAC.write_settings(self.state, launcher, self.draft)
        settings = MAC.read_json(self.state / "settings.json")
        self.assertEqual(settings["sampling"]["max_context_window_policy"], 8192)
        self.assertEqual(settings["integrations"], {
            "splash_path": str(launcher), "splash_max_concurrent_requests": 1, "splash_kv_format": "int8",
            "splash_ssd_cache_gb": 0, "splash_ane_prefill": False, "splash_max_memory_gb": 15})
        model = MAC.read_json(self.state / "model_settings.json")["models"]
        self.assertEqual(model, {MAC.MODEL: {"external_engine": "splash", "dflash_draft_model": str(self.draft),
                                           "max_context_window": 8192, "enable_thinking": False}})

    def test_splash_launcher_leaves_omlx_staging_directory_available(self):
        source = self.root / MAC.SPLASH_ROOT
        bundled = source / "python/bin/python3.13"
        bundled.parent.mkdir(parents=True)
        bundled.write_text("#!/bin/sh\n")
        bundled.chmod(0o700)
        (source / "install").mkdir()
        (source / "install/launcher.py").write_text("# launcher fixture\n")
        with tarfile.open(self.archive, "w:gz") as archive:
            archive.add(source, arcname=source.name)
        launcher = MAC.stage_splash(self.archive, self.state)
        hub = self.state / "splash/hub"
        hub.mkdir(parents=True)
        self.assertTrue(hub.is_dir())
        self.assertEqual(launcher, self.state / "splash-launcher")
        self.assertTrue(os.access(launcher, os.X_OK))

    def test_launchctl_job_accepts_only_the_exact_plist(self):
        target = self.agent.target
        absent = self.output(stderr=f'Could not find service "{self.agent.label}" in domain for user', returncode=113)
        with patch.object(MAC, "command", return_value=absent) as run:
            self.assertIsNone(self.agent.job())
            run.assert_called_once_with(MAC.LAUNCHCTL, "print", target, check=False)
        for other in ("/tmp/unrelated.plist", str(self.agent.plist) + ".copy"):
            with patch.object(MAC, "command", return_value=self.output(f"\tpath = {other}\n\tpid = 412\n")):
                with self.assertRaisesRegex(ValueError, "different service"):
                    self.agent.job()
        with patch.object(MAC, "command", return_value=self.output(f"\tpath = {self.agent.plist}\n\tpid = 412\n")):
            self.assertEqual(self.agent.job(), {"pid": 412})

    def test_snapshot_rejects_stale_supervisor_or_adopted_child(self):
        profile = self.prepare()
        active = {"supervisor_pid": 412, "port": profile["port"]}
        MAC.write_json(self.agent.active_file, active)
        MAC.write_json(self.agent.ready_file, {**active, "pid": 437})
        with patch.object(MAC, "runnable_process", side_effect=self.identity), \
                self.assertRaisesRegex(ValueError, "stale Mac GPU"):
            self.agent.snapshot(profile, {"pid": 413})
        with patch.object(MAC, "runnable_process", side_effect=[(412, 1, "birth"), (437, 813, "birth")]):
            with self.assertRaisesRegex(ValueError, "does not belong"):
                self.agent.snapshot(profile, {"pid": 412})
        with patch.object(MAC, "runnable_process", side_effect=self.identity), \
                patch.object(self.agent, "job", return_value={"pid": 412}), patch.object(MAC, "verify_listener") as probe:
            self.assertEqual(self.agent.snapshot(profile, {"pid": 412})["pid"], 437)
            probe.assert_called_once_with(437, profile["port"])

    def test_native_identity_refuses_stopped_dead_ambiguous_or_foreign_process(self):
        for state, error in (("T+", "suspended"), ("t", "suspended"), ("Z", "not runnable"),
                             ("U", "not runnable"), ("?", "ambiguous")):
            with self.subTest(state=state), patch.object(MAC, "command", return_value=self.output(
                    f"412 1 {os.getuid()} {state} Mon Dec 14 01:53:13 2026\n")):
                with self.assertRaisesRegex(ValueError, error):
                    MAC.runnable_process(412, "Mac GPU supervisor")
        for output in (f"412 1 {os.getuid() + 1} S Mon Dec 14 01:53:13 2026\n",
                       f"412 1 {os.getuid()} S Mon Dec 14 01:53:13 2026\n" * 2):
            with patch.object(MAC, "command", return_value=self.output(output)):
                with self.assertRaisesRegex(ValueError, "ambiguous"):
                    MAC.runnable_process(412, "Mac GPU supervisor")
        with patch.object(MAC, "command", side_effect=MAC.sp.CalledProcessError(1, "/bin/ps")):
            with self.assertRaisesRegex(ValueError, "unavailable"):
                MAC.runnable_process(412, "Mac GPU supervisor")

    def test_suspended_supervisor_cannot_reuse_readiness_or_receive_bootout(self):
        profile = self.prepare()
        active = {"supervisor_pid": 412, "port": profile["port"]}
        MAC.write_json(self.agent.active_file, active)
        MAC.write_json(self.agent.ready_file, {**active, "pid": 437})
        ready = self.agent.ready_file.read_bytes()
        stopped = self.output(f"412 1 {os.getuid()} T+ Mon Dec 14 01:53:13 2026\n")
        with patch.object(self.agent, "job", return_value={"pid": 412}), \
                patch.object(MAC, "command", return_value=stopped) as command, \
                patch.object(MAC, "verify_listener") as probe:
            for action in (lambda: self.agent.snapshot(profile, {"pid": 412}),
                           lambda: self.agent.start(profile), self.agent.stop, self.agent.rollback):
                with self.assertRaisesRegex(ValueError, "Mac GPU supervisor is suspended"):
                    action()
            probe.assert_not_called()
        self.assertEqual([call.args[0] for call in command.call_args_list], ["/bin/ps"] * 4)
        self.assertEqual(self.agent.ready_file.read_bytes(), ready)
        self.assertEqual(MAC.read_json(self.agent.active_file), active)

    def test_snapshot_rejects_birth_change_after_native_health(self):
        profile = self.prepare()
        active = {"supervisor_pid": 412, "port": profile["port"]}
        MAC.write_json(self.agent.active_file, active)
        MAC.write_json(self.agent.ready_file, {**active, "pid": 437})
        for final_supervisor, final_child in (
            ((412, 1, "reused"), (437, 412, "birth")),
            ((412, 1, "birth"), (437, 412, "reused")),
        ):
            with patch.object(self.agent, "job", return_value={"pid": 412}), \
                    patch.object(MAC, "runnable_process", side_effect=[
                        (412, 1, "birth"), (437, 412, "birth"), final_supervisor, final_child]), \
                    patch.object(MAC, "verify_listener") as probe:
                with self.assertRaisesRegex(ValueError, "identity changed during readiness"):
                    self.agent.snapshot(profile, {"pid": 412})
                probe.assert_called_once_with(437, profile["port"])

    def test_owned_loopback_listener_rejects_wildcard_or_wrong_model(self):
        port = self.args.port
        with patch.object(MAC, "command", return_value=self.output(f"p412\nn*:{port}\n")), patch.object(MAC, "get_json") as query:
            with self.assertRaisesRegex(ValueError, "owned IPv4 loopback"):
                MAC.verify_listener(412, port)
            query.assert_not_called()
        models = {"data": [{"id": MAC.MODEL, "owned_by": "omlx", "max_model_len": 4096}]}
        with patch.object(MAC, "command", return_value=self.output(f"p412\nn127.0.0.1:{port}\n")), \
                patch.object(MAC, "get_json", side_effect=[{"pid": 412}, models]):
            with self.assertRaisesRegex(ValueError, "model identity"):
                MAC.verify_listener(412, port)

    def test_running_start_is_idempotent(self):
        profile = self.prepare()
        with patch.object(self.agent, "job", return_value={"pid": 412}), \
                patch.object(self.agent, "snapshot", return_value={"state": "ready"}), patch.object(MAC, "command") as run:
            self.assertEqual(self.agent.start(profile), {"state": "ready"})
            run.assert_not_called()

    def test_explicit_kickstart_waits_for_receipt_and_retries_native_io_wait(self):
        profile = self.prepare()
        active = {"supervisor_pid": 412, "port": profile["port"]}
        process_reads = []
        sleeps = []

        def run(*args, **kwargs):
            if args[0] != "/bin/ps":
                return self.output()
            self.assertTrue(self.agent.ready_file.is_file())
            pid = int(args[args.index("-p") + 1])
            process_reads.append(pid)
            state = "U" if len(process_reads) == 1 else "S"
            parent = 412 if pid == 437 else 1
            return self.output(f"{pid} {parent} {os.getuid()} {state} Mon Dec 14 01:53:13 2026\n")

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 1:
                MAC.write_json(self.agent.active_file, active)
                MAC.write_json(self.agent.ready_file, {**active, "pid": 437})

        running = {"pid": 412}
        with patch.object(self.agent, "job", side_effect=[None, {"pid": None}, *[running] * 4]), \
                patch.object(MAC, "command", side_effect=run) as command, \
                patch.object(MAC.time, "sleep", side_effect=sleep), patch.object(MAC, "verify_listener") as probe:
            self.assertEqual(self.agent.start(profile)["pid"], 437)
        self.assertEqual(sleeps, [0.25, 0.25])
        self.assertEqual(process_reads, [412, 412, 437, 412, 437])
        probe.assert_called_once_with(437, profile["port"])
        self.assertEqual([call.args for call in command.call_args_list if call.args[0] == MAC.LAUNCHCTL], [
            (MAC.LAUNCHCTL, "bootstrap", self.agent.domain, str(self.agent.plist)),
            (MAC.LAUNCHCTL, "kickstart", self.agent.target)])
        self.assertEqual(command.call_args_list[1].kwargs, {"timeout": MAC.KICKSTART_SECONDS})

    def test_kickstart_uses_the_remaining_readiness_budget(self):
        profile = self.prepare()
        with patch.object(self.agent, "job", return_value={"pid": None}), \
                patch.object(MAC.time, "monotonic", side_effect=[100, 325, 340, 340]), \
                patch.object(MAC, "command") as command, patch.object(self.agent, "snapshot") as snapshot:
            with self.assertRaisesRegex(RuntimeError, "readiness timed out"):
                self.agent.start(profile)
            command.assert_called_once_with(MAC.LAUNCHCTL, "kickstart", self.agent.target, timeout=15)
            snapshot.assert_not_called()

    def test_existing_unverified_job_does_not_get_startup_wait_or_launchd_mutation(self):
        profile = self.prepare()
        running = {"pid": 412}
        for state, error in (("U", "not runnable"), ("T+", "suspended")):
            with self.subTest(state=state), patch.object(self.agent, "job", return_value=running), \
                    patch.object(MAC, "command", return_value=self.output(
                        f"412 1 {os.getuid()} {state} Mon Dec 14 01:53:13 2026\n")) as command, \
                    patch.object(MAC.time, "sleep") as sleep, patch.object(MAC, "verify_listener") as probe:
                with self.assertRaisesRegex(ValueError, error):
                    self.agent.start(profile)
                with self.assertRaisesRegex(ValueError, error):
                    self.agent.snapshot(profile, running)
                self.assertEqual([call.args[0] for call in command.call_args_list], ["/bin/ps", "/bin/ps"])
                sleep.assert_not_called()
                probe.assert_not_called()

    def test_start_failure_boots_out_only_new_service(self):
        profile = self.prepare()
        with patch.object(self.agent, "job", side_effect=[None, {"pid": None}, None]), \
                patch.object(self.agent, "stop") as stop, patch.object(MAC, "command"):
            with self.assertRaisesRegex(RuntimeError, "exited before readiness"):
                self.agent.start(profile)
            stop.assert_called_once_with()

    def test_stop_and_rollback_refuse_stale_or_altered_records(self):
        self.prepare()
        MAC.write_json(self.agent.active_file, {"unresolved": True})
        with patch.object(self.agent, "job", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "unresolved prior state"):
                self.agent.rollback()
        with patch.object(self.agent, "job", return_value={"pid": None}), patch.object(MAC, "command") as run:
            with self.assertRaisesRegex(RuntimeError, "unresolved prior state"):
                self.agent.stop()
            run.assert_not_called()
        self.assertTrue(self.agent.plist.exists())
        self.agent.active_file.unlink()
        self.fake_file(self.agent.plist, plistlib.dumps({"Label": self.agent.label}))
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.agent.rollback()
        self.assertTrue(self.agent.profile_file.exists())

    def test_stop_uses_job_target_and_rollback_is_idempotent(self):
        self.prepare()
        keep = self.fake_file(self.state / "saved.txt", b"keep")
        with patch.object(self.agent, "job", side_effect=[{"pid": 412}, None, None]), \
                patch.object(MAC, "runnable_process"), patch.object(MAC, "command") as run:
            self.agent.rollback()
            self.agent.rollback()
            run.assert_called_once_with(MAC.LAUNCHCTL, "bootout", self.agent.target, timeout=MAC.EXIT_SECONDS + 10)
        self.assertFalse(self.agent.plist.exists())
        self.assertFalse(self.agent.profile_file.exists())
        self.assertEqual(keep.read_bytes(), b"keep")

    def test_stop_waits_for_both_receipts_after_bootout_returns(self):
        self.prepare()
        MAC.write_json(self.agent.active_file, {"supervisor_pid": 412})
        MAC.write_json(self.agent.ready_file, {"pid": 437})

        def finish_teardown(_):
            if self.agent.ready_file.exists():
                self.agent.ready_file.unlink()
            else:
                self.agent.active_file.unlink()

        with patch.object(self.agent, "job", side_effect=[{"pid": 412}, None]), \
                patch.object(MAC, "command") as run, \
                patch.object(MAC, "runnable_process"), \
                patch.object(MAC.time, "monotonic", side_effect=[100, 109, 113]), \
                patch.object(MAC.time, "sleep", side_effect=finish_teardown) as sleep:
            self.agent.stop()
        self.assertEqual(sleep.call_count, 2)
        run.assert_called_once_with(MAC.LAUNCHCTL, "bootout", self.agent.target, timeout=MAC.EXIT_SECONDS + 10)

    def test_stop_retains_unresolved_receipt_at_the_exit_budget(self):
        self.prepare()
        MAC.write_json(self.agent.active_file, {"supervisor_pid": 412})
        with patch.object(self.agent, "job", return_value={"pid": 412}), \
                patch.object(MAC, "command"), \
                patch.object(MAC, "runnable_process"), \
                patch.object(MAC.time, "monotonic", side_effect=[100, 100 + MAC.EXIT_SECONDS]):
            with self.assertRaisesRegex(RuntimeError, "without a clean exit receipt"):
                self.agent.stop()
        self.assertEqual(MAC.read_json(self.agent.active_file), {"supervisor_pid": 412})

    def test_exact_ready_generation_previews_then_detaches_and_releases_only_its_resources(self):
        profile, generation, scratch = self.recovery_fixture()
        evidence = self.agent.recovery_file.read_bytes()
        native, compat = MAC.lease_paths(self.model)
        unrelated = self.state / "unrelated.txt"
        unrelated.write_bytes(b"keep")
        attached = True

        def detach(*args, **kwargs):
            nonlocal attached
            self.assertEqual(args, (MAC.HDIUTIL, "detach", str(scratch / "image")))
            attached = False

        def mount(*_):
            return "/dev/disk99s1" if attached else None

        with self.dead_generation(), patch.object(MAC, "image_attachment", side_effect=mount), \
                patch.object(MAC, "command", side_effect=detach) as effects:
            self.assertEqual(self.agent.reconcile(profile, None), {"state": "reconcilable", "generation": generation})
            effects.assert_not_called()
            self.assertEqual(self.agent.recovery_file.read_bytes(), evidence)
            self.assertTrue(scratch.is_dir() and native.is_dir() and compat.is_dir())
            self.assertEqual(self.agent.reconcile(profile, generation), {"state": "reconciled", "generation": generation})
            effects.assert_called_once()
        self.assertFalse(any(path.exists() for path in (scratch, native, compat, *self.agent.run_records())))
        self.assertTrue(self.agent.profile_file.exists() and self.agent.plist.exists())
        self.assertEqual(unrelated.read_bytes(), b"keep")

    def test_preparing_generation_requires_two_absence_samples_and_exact_apply(self):
        profile, record = self.interrupted_preparing_fixture()
        generation = record["generation"]
        leases = MAC.lease_paths(self.model)
        self.assertFalse(self.agent.ready_file.exists())
        with self.dead_generation(), patch.object(MAC, "pid_is_absent", return_value=True) as inspect, \
                patch.object(MAC, "image_attachment") as mount, patch.object(MAC, "command") as effects:
            self.assertEqual(self.agent.reconcile(profile, None), {"state": "reconcilable", "generation": generation})
            self.assertEqual(inspect.call_count, 2)
            self.assertTrue(all(path.is_dir() for path in leases))
            self.assertEqual(MAC.read_json(self.agent.recovery_file), record)
            with self.assertRaisesRegex(ValueError, "explicitly approved"):
                self.agent.reconcile(profile, "da0d603a-93bd-4a2d-b2af-caf8ae047ff6")
            self.assertEqual(self.agent.reconcile(profile, generation), {"state": "reconciled", "generation": generation})
            self.assertEqual([call.args for call in inspect.call_args_list], [(record["supervisor"]["pid"],)] * 5)
            mount.assert_not_called()
            effects.assert_not_called()
        self.assertFalse(any(path.exists() for path in (*leases, *self.agent.run_records())))
        self.assertEqual(self.agent.prepared(), profile)

    def test_preparing_reconcile_can_retry_after_releasing_one_owned_lease(self):
        profile, record = self.interrupted_preparing_fixture()
        generation = record["generation"]
        native, compat = MAC.lease_paths(self.model)
        real_release = MAC.release_lease

        def release(claim):
            self.assertEqual(MAC.read_json(self.agent.recovery_file)["phase"], "preparing-reconciling")
            if claim["path"] == str(native):
                raise MAC.CleanupFailed("fixture interrupts after one lease release")
            real_release(claim)

        with self.dead_generation(), patch.object(MAC, "command") as effects:
            with patch.object(MAC, "release_lease", side_effect=release):
                with self.assertRaisesRegex(MAC.CleanupFailed, "fixture interrupts"):
                    self.agent.reconcile(profile, generation)
            self.assertTrue(native.is_dir())
            self.assertFalse(compat.exists())
            self.assertEqual(self.agent.reconcile(profile, generation), {"state": "reconciled", "generation": generation})
            effects.assert_not_called()
        self.assertFalse(any(path.exists() for path in (native, compat, *self.agent.run_records())))

    def test_preparing_generation_refuses_ambiguous_runtime_or_lock(self):
        profile, record = self.interrupted_preparing_fixture()
        generation = record["generation"]
        native, compat = MAC.lease_paths(self.model)
        receipts = {path: path.read_bytes() for path in (self.agent.active_file, self.agent.recovery_file)}

        def blocked(message):
            preview = self.agent.reconcile(profile, None)
            self.assertEqual((preview["state"], preview["generation"]), ("blocked", generation))
            with self.assertRaisesRegex(ValueError, message):
                self.agent.reconcile(profile, generation)

        with self.dead_generation(), patch.object(MAC, "command") as effects:
            with patch.object(self.agent, "job", return_value=None):
                blocked("live, absent or replaced")
            with patch.object(MAC, "pid_is_absent", side_effect=[True, False, True, False]):
                blocked("process has not been proven absent")
            with patch.object(MAC, "listener_is_absent", return_value=False):
                blocked("private-port listener")
            unknown = self.state / "run-unowned"
            unknown.mkdir(mode=0o700)
            blocked("unexpected readiness receipt or runtime scratch")
            unknown.rmdir()
            self.agent.ready_file.symlink_to(self.state / "missing")
            blocked("unexpected readiness receipt or runtime scratch")
            self.agent.ready_file.unlink()
            marker = MAC.read_json(compat / "owner.json")
            MAC.write_json(compat / "owner.json", {**marker, "token": "da0d603a-93bd-4a2d-b2af-caf8ae047ff6"})
            blocked("lease does not belong")
            effects.assert_not_called()
        self.assertEqual({path: path.read_bytes() for path in receipts}, receipts)
        self.assertTrue(native.is_dir() and compat.is_dir())

    def test_staging_generation_remains_blocked_before_any_witness(self):
        profile, record = self.interrupted_preparing_fixture(staging=True)
        generation = record["generation"]
        with self.dead_generation(), patch.object(MAC, "command") as effects:
            preview = self.agent.reconcile(profile, None)
            self.assertEqual((preview["state"], preview["generation"]), ("blocked", generation))
            with self.assertRaisesRegex(ValueError, "staging began without a complete runtime witness"):
                self.agent.reconcile(profile, generation)
            effects.assert_not_called()
        self.assertEqual(MAC.read_json(self.agent.recovery_file), record)
        with patch.object(self.agent, "job", return_value={"pid": os.getpid()}), patch.object(self.agent, "run_model") as run:
            with self.assertRaisesRegex(RuntimeError, "previous Mac GPU run has unresolved state"):
                self.agent.serve(profile)
        run.assert_not_called()
        self.assertEqual(MAC.read_json(self.agent.recovery_file), {**record, "phase": "conflict"})
        self.assertTrue(all(path.is_dir() for path in MAC.lease_paths(self.model)))

    def test_exact_mounted_signer_blocks_then_reconciles_then_allows_explicit_restart(self):
        profile, record, scratch = self.interrupted_mount_fixture("mounted-signing")
        generation, signer = record["generation"], record["signer"]["pid"]
        mounted = True

        def detach(*args, **kwargs):
            nonlocal mounted
            self.assertEqual(args, (MAC.HDIUTIL, "detach", str(scratch / "image")))
            self.assertEqual(MAC.read_json(self.agent.recovery_file)["phase"], "mounted-reconciling")
            mounted = False

        with self.dead_generation(), patch.object(MAC, "image_attachment", side_effect=lambda *_: record["mount_device"] if mounted else None), \
                patch.object(MAC, "command", side_effect=detach) as effects, patch.object(MAC.os, "kill") as signals:
            # A stopped signer and an unrelated process that reused its PID both look
            # present to the absence check. Neither permits cleanup or signaling.
            with patch.object(MAC, "pid_is_absent", side_effect=lambda pid: pid != signer) as inspect:
                self.assertEqual(self.agent.reconcile(profile, None)["state"], "blocked")
                with self.assertRaisesRegex(ValueError, "signature verifier process has not been proven absent"):
                    self.agent.reconcile(profile, generation)
                self.assertEqual(inspect.call_args.args, (signer,))
                effects.assert_not_called()
                self.assertTrue(all(path.is_dir() for path in MAC.lease_paths(self.model)))
                self.assertEqual(MAC.read_json(self.agent.recovery_file), record)
            self.assertEqual(self.agent.reconcile(profile, None), {"state": "reconcilable", "generation": generation})
            self.assertEqual(self.agent.reconcile(profile, generation), {"state": "reconciled", "generation": generation})
            effects.assert_called_once()
            signals.assert_not_called()
        self.assertFalse(any(path.exists() for path in (scratch, *MAC.lease_paths(self.model), *self.agent.run_records())))
        self.assertEqual(self.agent.prepared(), profile)

        replacement = signer + 1

        def kickstart(*_args, **_kwargs):
            MAC.write_json(self.agent.ready_file, {"pid": replacement})

        with patch.object(self.agent, "job", side_effect=[{"pid": None}, {"pid": replacement}]), \
                patch.object(self.agent, "snapshot", return_value={"state": "ready"}), \
                patch.object(MAC, "command", side_effect=kickstart) as command:
            self.assertEqual(self.agent.start(profile), {"state": "ready"})
            command.assert_called_once_with(MAC.LAUNCHCTL, "kickstart", self.agent.target, timeout=MAC.KICKSTART_SECONDS)

    def test_completed_signature_mount_without_a_child_reconciles_only_exact_device(self):
        profile, record, scratch = self.interrupted_mount_fixture("mounted")
        generation = record["generation"]
        self.assertEqual((record["phase"], record["listener"], record["signer"]), ("mounted", None, None))
        with self.dead_generation(), patch.object(MAC, "image_attachment", return_value="/dev/disk100s1"), \
                patch.object(MAC, "command") as effects:
            self.assertEqual(self.agent.reconcile(profile, None)["state"], "blocked")
            with self.assertRaisesRegex(ValueError, "changed device"):
                self.agent.reconcile(profile, generation)
            effects.assert_not_called()
        with self.dead_generation(), patch.object(MAC, "image_attachment", side_effect=[record["mount_device"], record["mount_device"], None]), \
                patch.object(MAC, "command") as effects:
            self.assertEqual(self.agent.reconcile(profile, generation), {"state": "reconciled", "generation": generation})
            effects.assert_called_once_with(MAC.HDIUTIL, "detach", str(scratch / "image"), timeout=20)

    def assert_mount_boundary_is_blocked(self, boundary, phase, message):
        profile, record, scratch = self.interrupted_mount_fixture(boundary)
        self.assertEqual(record["phase"], phase)
        with self.dead_generation(), patch.object(MAC, "image_attachment") as inspect, patch.object(MAC, "command") as effects:
            preview = self.agent.reconcile(profile, None)
            self.assertEqual((preview["state"], preview["generation"]), ("blocked", record["generation"]))
            with self.assertRaisesRegex(ValueError, message):
                self.agent.reconcile(profile, record["generation"])
            inspect.assert_not_called()
            effects.assert_not_called()
        self.assertTrue(scratch.is_dir() and all(path.is_dir() for path in MAC.lease_paths(self.model)))
        self.assertEqual(MAC.read_json(self.agent.recovery_file), record)

    def test_attach_timeout_leaves_the_potential_inflight_image_fenced(self):
        self.assert_mount_boundary_is_blocked("attach", "staging", "staging began without")

    def test_signer_without_native_identity_leaves_staging_fenced(self):
        self.assert_mount_boundary_is_blocked("signer-unverified", "staging", "staging began without")

    def test_spawn_pending_fences_cleanup_even_when_the_private_port_is_empty(self):
        self.assert_mount_boundary_is_blocked("spawn-pending", "spawn-pending", "model spawn began without")

    def test_reconciliation_refuses_live_mismatched_or_unapproved_generations_without_mutation(self):
        profile, generation, scratch = self.recovery_fixture()
        evidence = self.agent.recovery_file.read_bytes()
        native, compat = MAC.lease_paths(self.model)
        for condition, reason in (({"pids": False}, "not been proven absent"), ({"workers": [243]}, "runtime process"),
                                  ({"socket_closed": False}, "private-port listener"), ({"runs": 2}, "live, absent or replaced")):
            with self.subTest(condition=condition), self.dead_generation(**condition), \
                    patch.object(MAC, "image_attachment", return_value="/dev/disk99s1"), \
                    patch.object(MAC, "command") as effects, patch.object(MAC.os, "kill") as signals:
                preview = self.agent.reconcile(profile, None)
                self.assertEqual(preview["state"], "blocked")
                self.assertIn(reason, preview["reason"])
                with self.assertRaisesRegex(ValueError, reason):
                    self.agent.reconcile(profile, generation)
                effects.assert_not_called()
                signals.assert_not_called()
            self.assertEqual(evidence, self.agent.recovery_file.read_bytes())
            self.assertTrue(scratch.is_dir() and native.is_dir() and compat.is_dir())
        with patch.object(MAC, "image_attachment") as inspect:
            with self.assertRaisesRegex(ValueError, "explicitly approved"):
                self.agent.reconcile(profile, "da0d603a-93bd-4a2d-b2af-caf8ae047ff6")
        inspect.assert_not_called()

    def test_partial_initial_receipt_or_unmarked_lease_never_authorizes_cleanup(self):
        profile, generation, scratch = self.recovery_fixture()
        native, compat = MAC.lease_paths(self.model)
        (native / "owner.json").unlink()
        with self.dead_generation(), patch.object(MAC, "image_attachment", return_value="/dev/disk99s1"), \
                patch.object(MAC, "command") as effects:
            self.assertEqual(self.agent.reconcile(profile, None)["state"], "blocked")
            with self.assertRaises(OSError):
                self.agent.reconcile(profile, generation)
            self.agent.ready_file.unlink()
            self.assertEqual(self.agent.reconcile(profile, None)["state"], "blocked")
            with self.assertRaises(OSError):
                self.agent.reconcile(profile, generation)
            effects.assert_not_called()
        self.assertTrue(scratch.is_dir() and native.is_dir() and compat.is_dir())

    def test_exact_generation_does_not_detach_a_replaced_device_or_delete_rebound_scratch(self):
        profile, generation, scratch = self.recovery_fixture()
        native, compat = MAC.lease_paths(self.model)
        with self.dead_generation(), patch.object(MAC, "image_attachment", return_value="/dev/disk100s1"), \
                patch.object(MAC, "command") as effects:
            with self.assertRaisesRegex(ValueError, "changed device"):
                self.agent.reconcile(profile, generation)
            effects.assert_not_called()
        previous = scratch.with_name("preserved-run")
        scratch.rename(previous)
        scratch.mkdir(mode=0o700)
        with self.dead_generation(), patch.object(MAC, "image_attachment") as inspect:
            with self.assertRaisesRegex(ValueError, "changed identity"):
                self.agent.reconcile(profile, generation)
            inspect.assert_not_called()
        self.assertTrue(native.is_dir() and compat.is_dir() and scratch.is_dir() and previous.is_dir())

    def test_explicit_cleanup_can_resume_after_its_own_scratch_and_one_lease_are_gone(self):
        profile, generation, scratch = self.recovery_fixture()
        record = MAC.read_json(self.agent.recovery_file)
        native, compat = MAC.lease_paths(self.model)
        record["phase"] = "reconciling"
        MAC.write_json(self.agent.recovery_file, record)
        (scratch / "image").rmdir()
        scratch.rmdir()
        MAC.release_lease(record["leases"][1])
        with self.dead_generation(), patch.object(MAC, "image_attachment", return_value=None), \
                patch.object(MAC, "command") as effects:
            self.assertEqual(self.agent.reconcile(profile, generation)["state"], "reconciled")
        effects.assert_not_called()
        self.assertFalse(any(path.exists() for path in (native, compat, *self.agent.run_records())))

    def test_native_retirement_checkpoint_allows_reconcile_after_late_lease_failure(self):
        profile = self.prepare()
        native = self.root / "native-mac-accelerator.lease"
        compat = self.root / ".qwen4-ane-coexistence-lock"
        foreign_lock = self.root / "foreign-lock"
        foreign_lock.mkdir(mode=0o700)
        foreign_scratch = self.root / "foreign-scratch"
        foreign_scratch.mkdir(mode=0o700)
        proc = SimpleNamespace(pid=437)
        owner_pid = os.getpid()
        mount = None
        attached = False
        real_release = MAC.release_lease
        stopped = []

        def image_command(*args, **kwargs):
            nonlocal mount, attached
            if args[:2] == (MAC.HDIUTIL, "attach"):
                mount = Path(args[args.index("-mountpoint") + 1])
                attached = True
            else:
                self.assertEqual(args, (MAC.HDIUTIL, "detach", str(mount)))
                self.assertEqual(stopped, [proc, (mount.parent, proc.pid)])
                self.assertEqual(MAC.read_json(self.agent.recovery_file)["phase"], "retiring")
                self.assertTrue(mount.is_dir() and native.is_dir() and compat.is_dir())
                attached = False
            return self.output()

        def stamp(pid, _):
            return {"pid": pid, "parent": 1 if pid == owner_pid else owner_pid,
                    "born": "2026-12-14T01:53:13", "executable": "/pinned/python" if pid == owner_pid else
                    str(mount / MAC.OMLX_EXECUTABLE)}

        def watch(_proc, active, _stopping, *, attest):
            attest()
            MAC.write_json(self.agent.ready_file, {**active, "pid": proc.pid})
            raise RuntimeError("simulated oMLX exit after readiness")

        def release(claim):
            if claim["path"] == str(native):
                self.assertFalse(attached or mount.parent.exists() or compat.exists())
                raise MAC.CleanupFailed("simulated failure releasing the native lease")
            real_release(claim)

        def running_job(*, with_runs=False):
            return {"pid": owner_pid, "runs": 1} if with_runs else {"pid": owner_pid}

        with patch.object(MAC, "benchmark_lease", return_value=native), \
                patch.object(MAC, "image_attachment", side_effect=lambda *_: "/dev/disk99s1" if attached else None):
            with patch.object(self.agent, "job", side_effect=running_job), \
                    patch.object(MAC.signal, "signal"), patch.object(MAC, "memory_pressure", return_value=1), \
                    patch.object(MAC, "command", side_effect=image_command), patch.object(MAC, "stage_splash"), \
                    patch.object(MAC, "verify_signature", return_value=True), patch.object(MAC, "write_settings"), \
                    patch.object(MAC.sp, "Popen", return_value=proc), patch.object(MAC, "process_stamp", side_effect=stamp), \
                    patch.object(self.agent, "watch_model", side_effect=watch), \
                    patch.object(MAC, "stop_child", side_effect=stopped.append), \
                    patch.object(MAC, "verify_runtime_stopped", side_effect=lambda *args: stopped.append(args)), \
                    patch.object(MAC, "listener_is_absent", return_value=True), \
                    patch.object(MAC, "release_lease", side_effect=release):
                with self.assertRaisesRegex(MAC.CleanupFailed, "failure releasing the native lease"):
                    self.agent.serve(profile)

            evidence = self.agent.recovery_file.read_bytes()
            generation = json.loads(evidence)["generation"]
            self.assertTrue(native.is_dir())
            with self.dead_generation(), patch.object(MAC, "command") as effects:
                for other_job in (None, {"pid": None, "runs": 2}):
                    with patch.object(self.agent, "job", return_value=other_job):
                        self.assertEqual(self.agent.reconcile(profile, None)["state"], "blocked")
                        with self.assertRaisesRegex(ValueError, "absent or replaced"):
                            self.agent.reconcile(profile, generation)
                foreign_lock.rename(compat)
                self.assertEqual(self.agent.reconcile(profile, None)["state"], "blocked")
                with self.assertRaisesRegex(ValueError, "lease does not belong"):
                    self.agent.reconcile(profile, generation)
                compat.rename(foreign_lock)
                foreign_scratch.rename(mount.parent)
                with self.assertRaisesRegex(ValueError, "scratch directory changed identity"):
                    self.agent.reconcile(profile, generation)
                mount.parent.rename(foreign_scratch)
                self.assertEqual(self.agent.recovery_file.read_bytes(), evidence)
                self.assertEqual(self.agent.reconcile(profile, None), {"state": "reconcilable", "generation": generation})
                self.assertEqual(self.agent.reconcile(profile, generation), {"state": "reconciled", "generation": generation})
                effects.assert_not_called()
        self.assertFalse(any(path.exists() for path in (native, compat, *self.agent.run_records())))
        self.assertTrue(foreign_lock.is_dir() and foreign_scratch.is_dir())
        self.assertEqual(self.agent.prepared(), profile)

    def test_conflicting_native_launch_invalidates_stale_journal_and_keeps_old_ownership(self):
        profile, generation, scratch = self.recovery_fixture()
        native, compat = MAC.lease_paths(self.model)
        with patch.object(self.agent, "job", return_value={"pid": os.getpid()}), patch.object(self.agent, "run_model") as run:
            with self.assertRaisesRegex(RuntimeError, "previous Mac GPU run has unresolved state"):
                self.agent.serve(profile)
        run.assert_not_called()
        self.assertEqual(MAC.read_json(self.agent.recovery_file)["phase"], "conflict")
        with self.dead_generation():
            with self.assertRaisesRegex(ValueError, "receipt is incomplete or changed"):
                self.agent.reconcile(profile, generation)
        self.assertTrue(scratch.is_dir() and native.is_dir() and compat.is_dir())

    def test_failed_claim_only_recovers_its_own_empty_lock_directory(self):
        native = self.root / "native-mac-accelerator.lease"
        renamed = self.root / "old-lock"
        generation = "38b62135-ef43-4af4-989f-e3686f8279b0"
        with patch.object(MAC, "benchmark_lease", return_value=native), \
                patch.object(MAC, "write_json", side_effect=OSError("cannot write marker")):
            with self.assertRaisesRegex(OSError, "cannot write marker"), MAC.mac_leases(self.model, generation=generation):
                self.fail("unowned lock should not admit a worker")
        self.assertFalse(native.exists())

        def replaced(*_args, **_kwargs):
            native.rename(renamed)
            native.mkdir(mode=0o700)
            raise OSError("cannot write marker")

        with patch.object(MAC, "benchmark_lease", return_value=native), patch.object(MAC, "write_json", side_effect=replaced):
            with self.assertRaisesRegex(MAC.CleanupFailed, "failed Mac accelerator claim"), \
                    MAC.mac_leases(self.model, generation=generation):
                self.fail("replacement lock should not admit a worker")
        self.assertTrue(native.is_dir() and renamed.is_dir())

    def test_unproven_native_or_lease_teardown_preserves_the_complete_ready_journal(self):
        for result in ("native-failure", "lease-failure"):
            with self.subTest(result=result):
                profile = self.prepare()
                native = self.root / f"{result}.lease"
                compat = self.model.parent / ".qwen4-ane-coexistence-lock"
                expected_blobs = {}

                def leave_receipt(profile, active, stopping, generation, leases):
                    scratch = self.state / f"run-{result}"
                    scratch.mkdir(mode=0o700)
                    (scratch / "image").mkdir(mode=0o700)
                    self.agent.record_ready_generation(profile, active, scratch, 437, generation, leases)
                    MAC.write_json(self.agent.ready_file, {**active, "pid": 437})
                    for path in self.agent.run_records():
                        expected_blobs[path] = path.read_bytes()
                    if result == "native-failure":
                        raise MAC.CleanupFailed("unable to prove the native runtime exited")
                    token = MAC.read_json(compat / "owner.json")
                    MAC.write_json(compat / "owner.json", {**token, "token": "da0d603a-93bd-4a2d-b2af-caf8ae047ff6"})

                def stamp(pid, _name):
                    executable = "/pinned/python" if pid != 437 else str(
                        self.state / f"run-{result}" / "image" / MAC.OMLX_EXECUTABLE)
                    return {"pid": pid, "parent": 1 if pid != 437 else os.getpid(),
                            "born": "2026-12-14T01:53:13", "executable": executable}

                def job(*, with_runs=False):
                    return {"pid": os.getpid(), "runs": 1} if with_runs else {"pid": os.getpid()}

                with patch.object(self.agent, "job", side_effect=job), patch.object(MAC.signal, "signal"), \
                        patch.object(MAC, "memory_pressure", return_value=1), \
                        patch.object(MAC, "benchmark_lease", return_value=native), \
                        patch.object(MAC, "process_stamp", side_effect=stamp), \
                        patch.object(MAC, "image_attachment", return_value="/dev/disk99s1"), \
                        patch.object(self.agent, "run_model", side_effect=leave_receipt), \
                        self.assertRaises(MAC.CleanupFailed):
                    self.agent.serve(profile)
                self.assertEqual(len(expected_blobs), 3)
                self.assertEqual({path: path.read_bytes() for path in expected_blobs}, expected_blobs)
                self.assertTrue(native.is_dir() and compat.is_dir())
                for path in expected_blobs:
                    path.unlink()
                (compat / "owner.json").unlink()
                compat.rmdir()

    def test_lease_collision_preserves_other_owner_and_native_cleanup_failure_retains_locks(self):
        native = self.root / "native-mac-accelerator.lease"
        compat = self.root / ".qwen4-ane-coexistence-lock"
        compat.mkdir()
        with patch.object(MAC, "benchmark_lease", return_value=native):
            with self.assertRaises(FileExistsError), MAC.mac_leases(self.model):
                self.fail("compatibility lease should already be held")
            self.assertFalse(native.exists())
            self.assertTrue(compat.is_dir())
            compat.rmdir()
            with self.assertRaises(MAC.CleanupFailed), MAC.mac_leases(self.model):
                raise MAC.CleanupFailed("owned process is not reaped")
        self.assertTrue(native.is_dir())
        self.assertTrue(compat.is_dir())

    def test_manager_owns_serving_and_refuses_warning_pressure(self):
        profile = self.prepare()
        with patch.object(self.agent, "job", return_value={"pid": os.getpid() + 1}), \
                self.assertRaisesRegex(ValueError, "requires the exact launchd job"):
            self.agent.serve(profile)
        with patch.object(self.agent, "job", return_value={"pid": os.getpid()}), \
                patch.object(MAC.signal, "signal"), patch.object(MAC, "memory_pressure", return_value=2), \
                patch.object(MAC, "mac_leases", return_value=contextlib.nullcontext()), \
                patch.object(self.agent, "run_model") as run:
            with self.assertRaisesRegex(RuntimeError, "requires normal native memory pressure"):
                self.agent.serve(profile)
            run.assert_not_called()
        self.assertFalse(self.agent.active_file.exists())
        self.assertFalse(self.agent.ready_file.exists())

    def test_critical_pressure_stops_before_publishing_readiness(self):
        proc = SimpleNamespace(pid=437, poll=lambda: None)
        with patch.object(MAC, "memory_pressure", return_value=4), patch.object(MAC, "verify_listener") as probe:
            with self.assertRaisesRegex(RuntimeError, "critical native memory pressure"):
                self.agent.watch_model(proc, {"port": self.args.port}, threading.Event())
            probe.assert_not_called()
        self.assertFalse(self.agent.ready_file.exists())

    def test_native_signature_check_reaps_verifier_when_the_service_is_stopped(self):
        stopping = threading.Event()
        with patch.object(MAC.sp, "Popen") as start:
            process = start.return_value
            process.poll.return_value = None

            def cancel_on_wait(timeout):
                if stopping.is_set():
                    self.assertEqual(timeout, 6)
                    return None, ""
                self.assertLessEqual(timeout, 0.25)
                stopping.set()
                raise MAC.sp.TimeoutExpired("codesign", timeout)

            process.communicate.side_effect = cancel_on_wait
            self.assertFalse(MAC.verify_signature(self.root / "oMLX.app", stopping))
            process.kill.assert_called_once_with()
        with patch.object(MAC.sp, "Popen") as start:
            self.assertFalse(MAC.verify_signature(self.root / "oMLX.app", stopping))
            start.assert_not_called()

    def test_native_signature_check_retains_ownership_when_verifier_cannot_be_reaped(self):
        stopping = threading.Event()
        with patch.object(MAC.sp, "Popen") as start, patch.object(
                MAC.time, "monotonic", side_effect=[0, MAC.SIGNATURE_SECONDS + 1]):
            process = start.return_value
            process.poll.return_value = None
            process.communicate.side_effect = MAC.sp.TimeoutExpired("codesign", 6)
            with self.assertRaisesRegex(MAC.CleanupFailed, "owned signature verifier"):
                MAC.verify_signature(self.root / "oMLX.app", stopping)
            process.kill.assert_called_once_with()

    def test_splash_teardown_matches_only_this_native_runtime_and_watchdog(self):
        scratch = self.root / "run-private with spaces"
        package = scratch / MAC.SPLASH_ROOT
        out = self.output("\n".join([
            f"{os.getpid()} S /opt/homebrew/bin/python3 service",
            f"900001 S {package}/python/bin/python3.13 runner",
            f"900002 Z {package}/python/bin/python3.13 runner",
            f"900003 S /usr/bin/tail {package}/server/debug.log",
            f"900004 S /bin/sh -c while true; sleep 1; done splash-watchdog 412 {scratch}/splash-launcher serve --port 8",
            f"900005 S /bin/sh -c other splash-watchdog 999 {scratch}/splash-launcher serve --port 9",
            f"900006 S /bin/sh {scratch}/splash-launcher serve --port 8",
        ]))
        with patch.object(MAC, "command", return_value=out):
            self.assertEqual(MAC.live_runtime_processes(scratch, 412), [900001, 900004, 900006])

    def test_splash_teardown_requires_consecutive_clean_native_observations(self):
        with patch.object(MAC, "live_runtime_processes", side_effect=[[], [900001], [], []]) as probe, \
                patch.object(MAC.time, "sleep"):
            MAC.verify_runtime_stopped(self.root, 412)
        self.assertEqual(probe.call_count, 4)
        with patch.object(MAC, "command", return_value=self.output("stale or empty snapshot")):
            with self.assertRaisesRegex(MAC.CleanupFailed, "inspect owned Splash teardown"):
                MAC.verify_runtime_stopped(self.root, 412)


if __name__ == "__main__":
    unittest.main()
