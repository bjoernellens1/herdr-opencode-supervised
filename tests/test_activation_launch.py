"""CPU-only launch fixtures with the actual SQLite activation controller."""
import contextlib
import errno
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from test_supervisor import SupBase

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hos-activate"
RECOVERY_CHILD = Path(__file__).with_name("fixtures") / "recovery_process.py"
loader = importlib.machinery.SourceFileLoader("hos_activate_test", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
launcher = importlib.util.module_from_spec(spec)
loader.exec_module(launcher)
delegation_worktree = launcher.load_hos().delegation_worktree


class FakeBusy(Exception):
    pass


class NativeActivation(SupBase):
    project = "hos-test"

    def setUp(self):
        super().setUp()
        self.env["HOS_SUPERVISOR_AUTO_FAILOVER"] = "1"
        self.env.pop("HC_TERMINAL_ID", None)
        self.env.pop(launcher.DELEGATION_SCOPE, None)
        self.root = Path(self.tmp.name)
        self.calls = []
        self.run_calls = []
        self.candidate = None
        self.other = {"address": "t2", "name": "existing-worker", "state": "live", "labels": {}}
        self.parent = {"address": "t4", "name": "native-parent", "state": "live", "labels": {},
                       "pid": 129, "created_ms": 4321}
        self.lock_held = False
        self.blocked = False
        self.block_after_reservation = False
        self.gpu_flag = "1"
        self.child_alive = True
        self.run_lost = False
        self.run_invisible = False
        self.wrong_slot = False
        self.wrong_get = False
        self.wrong_record = False
        self.app = "opencode"
        self.core = "b" * 32
        self.cancel_calls = []
        self.cancel_core = None
        self.cancel_reply_lost = False
        self.cancel_row_changes = {}
        self.cancel_other_rows = []
        self.cancel_connection = None
        self.bootstrap_revision = "a" * 40
        self.agent_lock = self.root / "agent-gpu.lock"
        self.fd = self.agent_lock.open("wb")
        self.addCleanup(self.fd.close)
        self.record = self.root / "record.json"
        self.hos = SimpleNamespace(
            Busy=FakeBusy, STATE=self.root, NPU_PROFILES={"quality": "qwen"},
            host_env=lambda: {"HOS_FAILOVER_GPU_QUALIFIED": self.gpu_flag}, gpu_quantization=lambda _env: "q8",
            worker_harness_policy=lambda _env: "mixed",
            check_worktree=lambda _root: self.root, worktree_lock=lambda _locks, _root: None,
            delegation_worktree=delegation_worktree,
            git=lambda _root, *_args: self.bootstrap_revision,
            preempt_requested=lambda _backend: self.blocked,
            lease_status=lambda name: "held" if name == "agent-gpu" and self.lock_held else "free",
            acquire=self.acquire_test_leases,
            port_open=lambda _backend: False, check_memory=lambda _profile, _env: None,
            require_local_gpu_model=lambda: None, record_path=lambda _name: self.record,
            proc_start=lambda _pid: "7" if self.child_alive else None,
            authenticated_herdr_connection=self.cancellation_connection, herdr_status_call=self.cancellation_rpc,
            herdr_source_core=lambda connection, deadline: self.hos.herdr_status_call(connection, "server.status", {}, deadline)["core"]["id"],
        )
        self.call("init", "--holder", "codex:main")
        self.call("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "fixture")

    def acquire_test_leases(self, _guards, names):
        if any(self.hos.lease_status(name) != "free" for name in names):
            raise FakeBusy("fixture lease busy")

    def call(self, *args):
        return self.sup_json("--project", self.project, *args)

    def native(self, *argv):
        self.calls.append(argv)
        command = argv[0]
        if command == "server":
            payload = {"core": {"id": self.core}}
        elif command == "ls":
            if self.block_after_reservation:
                self.blocked = any((self.state / "launches").glob("*.json"))
            rows = [self.other] + ([self.candidate] if self.candidate else [])
            if "--label" in argv:
                label, expected = argv[argv.index("--label") + 1].split("=", 1)
                rows = [row for row in rows if row["labels"].get(label) == expected]
            payload = {"terminals": [{key: row[key] for key in ("address", "name", "state")} for row in rows]}
        elif command == "get":
            self.assertEqual(argv[1], "t9")
            payload = dict(self.candidate, address="t8") if self.wrong_get else self.candidate
        else:
            self.fail(f"unexpected native command {argv}")
        return subprocess.CompletedProcess(["hc", *argv], 0, json.dumps(payload), "")

    def run_terminal(self, params):
        self.run_calls.append(params)
        name, labels, child = (params[key] for key in ("name", "labels", "argv"))
        label = labels[launcher.LABEL]
        self.assertEqual(labels, {launcher.LABEL: label})
        expected = {"name", "labels", "argv", "cwd", "no_notify"}
        if params.get("no_parent") is True:
            self.assertEqual(params.keys(), expected | {"no_parent"})
        else:
            self.assertEqual(params.keys(), expected | {"parent", "caller", "outlive_parent"})
            self.assertEqual((params["parent"], params["caller"], params["outlive_parent"]), ("t4", "t4", True))
        self.assertIs(params["no_notify"], True)
        self.assertEqual(params["cwd"], str(self.root))
        variables = dict(item.split("=", 1) for item in child if item.startswith("HOS_SUPERVISOR_") and "=" in item)
        self.assertEqual(variables["HOS_SUPERVISOR_ACTIVATION_ID"], label)
        self.assertEqual(variables["HOS_SUPERVISOR_POLICY"], self.env.get("HOS_SUPERVISOR_POLICY", "auto-failover"))
        legacy = "1" if "HOS_SUPERVISOR_POLICY" not in self.env else None
        self.assertEqual(variables.get("HOS_SUPERVISOR_AUTO_FAILOVER"), legacy)
        self.assertEqual(child[-1], str(self.root))
        self.assertIn("--exit-after-idle", child)
        if self.run_invisible:
            raise OSError("fixture lost the launch response and inventory")
        self.candidate = {"address": "t9", "name": name, "state": "live", "labels": labels,
                          "argv": list(child), "cwd": str(self.root), "keep": False, "parent": params.get("parent"),
                          "pid": os.getpid() + int(self.wrong_slot), "created_ms": 1234,
                          "reported": True, "status": {"app": self.app, "state": "idle"}}
        record = {"name": name, "role": "local-supervisor", "worktree": str(self.root),
                  "interactive": True, "state": "running", "pid": 129, "start": "7", "backend": "gpu",
                  "supervisor": {"project": self.project, "holder": "local-supervisor",
                                 "generation": int(variables["HOS_SUPERVISOR_GEN"]),
                                 "attempt": label, "profile": "q8", "terminal": "t8" if self.wrong_record else "t9"}}
        if "--harness" in child:
            record["harness"] = child[child.index("--harness") + 1]
        self.record.write_text(json.dumps(record))
        fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.lock_held = True
        if self.run_lost:
            raise OSError("fixture lost the native launch response")
        return {"address": self.candidate["address"]}

    @contextlib.contextmanager
    def cancellation_connection(self, timeout):
        self.assertGreater(timeout, 0)
        self.assertIsNone(self.cancel_connection)
        self.cancel_connection = object()
        try:
            yield self.cancel_connection, time.monotonic() + timeout
        finally:
            self.cancel_connection = None

    def cancellation_rpc(self, connection, method, params, deadline, *, request_id=1):
        self.assertIs(connection, self.cancel_connection)
        self.assertGreater(deadline, time.monotonic())
        self.cancel_calls.append((method, params, request_id))
        if method == "server.status":
            return {"core": {"id": self.cancel_core or self.core}}
        if method == "terminal.list":
            if self.block_after_reservation:
                self.blocked = any((self.state / "launches").glob("*.json"))
            rows = [self.other, self.parent, *self.cancel_other_rows] + ([self.candidate] if self.candidate else [])
            return {"terminals": [row.copy() for row in rows]}
        if method == "terminal.run":
            return self.run_terminal(params)
        if method == "terminal.get" and params == {"terminal": "t4"}:
            return self.parent.copy()
        self.assertEqual(params, {"terminal": "t9"})
        if method == "terminal.get":
            row = {**self.candidate, **self.cancel_row_changes}
            return dict(row, address="t8") if self.wrong_get else row
        self.assertEqual(method, "terminal.kill")
        self.finish("killed")
        if self.cancel_reply_lost:
            raise OSError("fixture lost the cancellation reply")
        return self.candidate.copy()

    def finish(self, reason="exited"):
        self.candidate.update(state="finished", reason=reason, pid=None)
        self.child_alive = False
        self.lock_held = False
        fcntl.flock(self.fd, fcntl.LOCK_UN)

    def command(self, *argv, status=0, wait=0):
        with patch.dict(os.environ, self.env, clear=True), patch.object(launcher, "hc", self.native), \
                patch.object(launcher, "load_hos", return_value=self.hos), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(launcher.main(["--project", self.project, *argv, "--wait", str(wait)]), status, err.getvalue())
        return err.getvalue() if status else json.loads(out.getvalue())

    def start(self, *, status=0, linux_scope=False):
        return self.command("launch", "--source", "codex", "--cloud-holder", "codex:main", "--generation", "1",
                            "--local-holder", "local-supervisor", "--worktree", str(self.root),
                            *(("--linux-scope",) if linux_scope else ()), status=status)

    def watch(self, *, status=0, timeout=6, wait=0, after_sleep=None, intercept=None):
        controller = launcher.controller
        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds
            if after_sleep:
                after_sleep()

        def verified_controller(project, command, *args):
            if command in {"activation-plan", "activation-reserve"}:
                self.assertEqual(args.count("--verified-feed"), 1)
                # This launcher fixture verifies the flag and exercises the real reservation transaction.
                # The verified feed itself has independent controller and native acceptance coverage.
                args = tuple(arg for arg in args if arg != "--verified-feed")
            if intercept:
                return intercept(controller, project, command, *args)
            return controller(project, command, *args)

        self.hos.git = lambda _root, *_args, **options: self.bootstrap_revision
        with patch.object(launcher, "controller", side_effect=verified_controller), \
                patch.object(launcher, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)):
            return self.command("watch", "--source", "codex", "--cloud-holder", "codex:main", "--generation", "1",
                                "--local-holder", "local-supervisor", "--worktree", str(self.root), "--revision", "a" * 40,
                                "--watch-timeout", str(timeout), "--poll-interval", "1", status=status, wait=wait)

    def test_watch_waits_for_evidence_and_lane_then_launches_one_private_candidate(self):
        self.env[launcher.DELEGATION_SCOPE] = str(self.root / "unapproved-worker")
        self.env["HC_TERMINAL_ID"] = "t4"
        self.blocked = True
        self.app = "hos"
        polls, reservations, sleeps = [], [], []
        lock = self.state / "launches" / (hashlib.sha256(self.project.encode()).hexdigest() + ".lock")

        def intercept(controller, project, command, *args):
            if command == "activation-plan":
                polls.append(command)
                if len(polls) <= 2:
                    return {"status": "idle", "reason": ("no_current_exhaustion", "unverified_quota_feed")[len(polls) - 1]}
            if command == "activation-reserve":
                reservations.append(args)
            return controller(project, command, *args)

        def wake():
            with launcher.launch_lock(lock) as acquired:
                self.assertTrue(acquired, "watch must release its project lock while it sleeps")
            sleeps.append(self.call("owner")["state"])
            if len(sleeps) == 3:
                self.blocked = False
            if self.candidate is not None:
                self.candidate["status"]["app"] = "opencode"

        attempt = self.watch(after_sleep=wake, intercept=intercept, wait=2)
        self.assertEqual(attempt["state"], "active")
        self.assertEqual(sleeps, ["active", "active", "active", "activation_pending"])
        self.assertEqual(len(reservations), 1)
        launch, = self.run_calls
        self.assertIs(launch["no_parent"], True)
        intent = json.loads(self.intent_path(attempt).read_text())
        self.assertTrue(intent["verified_feed"])
        self.assertEqual((intent["core"], intent["revision"]), (self.core, "a" * 40))
        self.assertEqual(intent["argv"][1:3], ["-u", launcher.DELEGATION_SCOPE])
        self.assertEqual(self.watch(), {"status": "idle", "reason": "owner_changed"})

    def test_watch_timeout_retains_queued_status_and_leaves_cloud_active(self):
        self.blocked = True
        decision = self.watch(timeout=2)
        self.assertEqual((decision["status"], decision["watch_timed_out"]), ("queued", True))
        self.assertIn("signal_id", decision)
        self.assertIsNone(self.call("activation-status"))
        self.assertEqual(self.call("owner")["generation"], 1)
        self.assertEqual(self.run_calls, [])

    def test_watch_stops_when_owner_rotates_or_policy_is_revoked(self):
        self.blocked = True
        for reason in ("policy_changed", "owner_changed"):
            with self.subTest(reason=reason):
                def wake():
                    if reason == "policy_changed":
                        os.environ["HOS_SUPERVISOR_POLICY"] = "local-first"
                    else:
                        self.call("transfer", "--from", "codex:main", "--to", "codex:other")
                self.assertEqual(self.watch(after_sleep=wake), {"status": "idle", "reason": reason})
        self.assertIsNone(self.call("activation-status"))
        self.assertEqual(self.run_calls, [])

    def test_watch_requires_auto_failover_and_approved_head_before_polling(self):
        self.env["HOS_SUPERVISOR_POLICY"] = "local-first"
        with self.assertRaises(SystemExit) as exc:
            self.watch()
        self.assertEqual(exc.exception.code, 2)
        self.env["HOS_SUPERVISOR_POLICY"] = "auto-failover"
        self.bootstrap_revision = "b" * 40
        self.assertIn("operator-approved full Git HEAD", self.watch(status=1))
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.call("activation-status"))

    def test_watch_rechecks_head_after_reserve_and_rolls_back_only_verified_absence(self):
        def intercept(controller, project, command, *args):
            result = controller(project, command, *args)
            if command == "activation-reserve":
                self.bootstrap_revision = "b" * 40
            return result

        attempt = self.watch(intercept=intercept)
        self.assertEqual(attempt["state"], "rolled_back")
        self.assertEqual(json.loads(self.intent_path(attempt).read_text())["phase"], "prepared")
        self.assertEqual(self.call("owner")["generation"], 3)
        self.assertEqual(self.run_calls, [])

    def test_watch_refuses_a_replaced_core_before_reserve(self):
        self.blocked = True

        def wake():
            self.core = "different-native-core"
            self.blocked = False

        self.assertIn("Herdr server does not match", self.watch(status=1, after_sleep=wake))
        self.assertIsNone(self.call("activation-status"))
        self.assertEqual(self.run_calls, [])

    def test_watch_preserves_lost_reserve_without_automatic_retry(self):
        def intercept(controller, project, command, *args):
            result = controller(project, command, *args)
            if command == "activation-reserve":
                raise RuntimeError("lost reserve reply")
            return result

        self.assertIn("lost reserve reply", self.watch(status=1, intercept=intercept))
        attempt = self.call("activation-status")
        self.assertEqual(attempt["state"], "reserved")
        self.assertEqual(json.loads(self.intent_path(attempt).read_text())["phase"], "prepared")
        self.assertEqual(self.watch(), {"status": "idle", "reason": "owner_changed"})
        self.assertEqual(self.run_calls, [])

    def worker_checkout(self, repository):
        def git(*args):
            subprocess.run(["git", "-C", repository, "-c", "user.name=HOS fixture", "-c",
                            "user.email=test@example.invalid", "-c", "commit.gpgsign=false", *args],
                           capture_output=True, check=True, timeout=5)

        git("init", "-q")
        git("commit", "--allow-empty", "-m", "fixture")
        worker = self.root / (repository.name + " scoped worker")
        git("worktree", "add", "--detach", str(worker))
        return worker

    def intent_path(self, attempt):
        return self.state / "launches" / f"{attempt['id']}.json"

    def bootstrap(self):
        return self.command("bootstrap", "--request-id", "operator-approved", "--generation", "0",
                            "--local-holder", "local-supervisor", "--worktree", str(self.root), "--revision", "a" * 40,
                            "--backend", "gpu", "--profile", "q8", "--approve")

    def test_proactive_local_launch_reuses_native_ready_or_reconciliation(self):
        self.project = "fresh-local"
        self.env["HOS_SUPERVISOR_POLICY"] = "local-only"
        self.app = "hos"
        attempt = self.bootstrap()
        self.assertEqual((attempt["trigger"], attempt["state"]), ("bootstrap", "needs_reconciliation"))
        self.assertEqual(self.call("signals"), [])
        self.assertEqual(self.bootstrap()["status"], "already_attempted")
        self.candidate["status"]["app"] = "opencode"
        self.bootstrap_revision = "b" * 40
        self.assertEqual(self.command("reconcile", "--attempt", attempt["id"])["state"], "needs_reconciliation")
        self.bootstrap_revision = "a" * 40
        self.assertEqual(self.command("reconcile", "--attempt", attempt["id"])["state"], "active")
        self.assertEqual(self.call("owner")["holder"], "local-supervisor")
        self.assertEqual(len(self.run_calls), 1)

    def test_proactive_local_launch_queues_unqualified_lane_without_grant(self):
        self.project = "fresh-unqualified"
        self.env["HOS_SUPERVISOR_POLICY"] = "local-first"
        self.gpu_flag = "0"
        self.assertEqual(self.bootstrap(), {"status": "queued", "reason": "no_compatible_lane"})
        self.assertIsNone(self.call("activation-status"))
        self.assertEqual(self.calls, [])

    def test_native_ready_and_ordinary_slot_grant_once(self):
        result = self.start()
        self.assertEqual((result["state"], result["terminal"]), ("active", "t9"))
        self.assertEqual(self.call("owner")["holder"], "local-supervisor")
        self.assertEqual(self.start()["reason"], "owner_changed")
        self.assertEqual(self.command("reconcile", "--attempt", result["id"]), result)
        self.assertEqual(len(self.run_calls), 1)

    def strict_pi_assets(self):
        source = launcher.HERE
        assets = self.root / "installed"
        assets.mkdir()
        package = self.root / "pi-package"
        package.mkdir()
        (assets / "hos-supervisor").symlink_to(source / "hos-supervisor")
        (assets / "hos-supervisor.mjs").write_bytes((source.parent / "pi-extensions/hos-supervisor.mjs").read_bytes())
        runtime = launcher.load_hos()
        settings = {"HOS_WORKER_HARNESS_POLICY": "pi-only", "HOS_FAILOVER_GPU_QUALIFIED": "1",
                    "HOS_FAILOVER_NPU_PROFILE": "quality", "HOS_PI_PACKAGE": str(package),
                    "HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CONTEXT": "262144",
                    "GUFO_MODEL_REL": "qwen4-35b-a3b-ud-q8_k_xl-00001-of-00002.gguf"}
        self.hos.host_env = lambda: dict(settings)
        self.hos.worker_harness_policy = runtime.worker_harness_policy
        self.hos.pi_chat_gpu_profile = runtime.pi_chat_gpu_profile
        self.hos.MODELS = runtime.MODELS
        self.enterContext(patch.object(launcher, "HERE", assets))
        return assets, package, settings

    def test_strict_pi_qualification_refuses_missing_assets_and_ineligible_lanes(self):
        assets, package, settings = self.strict_pi_assets()
        self.assertEqual(launcher.qualified_lanes(self.hos)[1], {})
        (assets / "hos-pi-supervisor").write_text("private fixture asset")
        self.assertEqual(launcher.qualified_lanes(self.hos)[1], {})
        (assets / "hos-pi-supervisor-bridge").write_text("private fixture asset")
        self.assertEqual(launcher.qualified_lanes(self.hos), (settings, {"gpu": "q8"}))
        for key, value in (("HOS_FAILOVER_GPU_QUALIFIED", "0"), ("HOS_PI_PACKAGE", str(package / "missing")),
                           ("HOS_PI_PACKAGE", "relative"), ("HOS_GPU_CONTEXT", "131072"),
                           ("GUFO_SPECULATIVE", "dflash2"), ("HOS_GPU_SESSIONS", "2")):
            with self.subTest(key=key, value=value):
                original = self.hos.host_env
                with patch.object(self.hos, "host_env", lambda: {**original(), key: value}):
                    self.assertEqual(launcher.qualified_lanes(self.hos)[1], {})
        settings.update(HOS_GPU_QUANTIZATION="q4", HOS_GPU_CONTEXT="131072",
                        GUFO_MODEL_REL="qwen4-35b-a3b-ud-q4_k_xl-00001-of-00002.gguf")
        queued = self.start()
        self.assertEqual((queued["status"], queued["reason"]), ("queued", "no_compatible_lane"))
        self.assertIsNone(self.call("activation-status"))
        self.assertEqual(self.run_calls, [])

    def test_strict_pi_cannot_handoff_until_the_exact_native_receipt_is_ready(self):
        assets, package, settings = self.strict_pi_assets()
        (assets / "hos-pi-supervisor").write_text("private fixture asset")
        (assets / "hos-pi-supervisor-bridge").write_text("private fixture asset")
        self.app = "pi"
        starts = {129: "7", 141: "17", 159: "19"}
        self.hos.proc_start = lambda pid, **_kw: starts.get(pid)
        self.hos.foreground_ancestry = lambda child, pid, start: child in (141, 159) and (pid, start) == (129, "7")
        pending = self.start()
        self.assertEqual((pending["state"], pending["terminal"]), ("needs_reconciliation", "t9"))
        attempt = pending["id"]
        argv = self.run_calls[0]["argv"]
        index = argv.index("--harness")
        self.assertEqual(argv[index:index + 4], ["--harness", "pi", "--pi-package", str(package)])
        intent = json.loads((self.state / "launches" / (attempt + ".json")).read_text())
        self.assertEqual(intent["harness"], "pi")
        session = self.hos.STATE / "pi-supervisors" / attempt / "session"
        session.mkdir(parents=True, mode=0o700)
        marker = session / "ready.json"
        exact = {"version": 1, "id": attempt, "project": self.project, "local_holder": "local-supervisor",
                 "generation": 2, "terminal": "t9", "harness": "pi", "backend": "gpu", "profile": "q8",
                 "provider": "hos", "model": self.hos.MODELS["gpu"], "effort": "xhigh",
                 "launcher": {"pid": 129, "start": "7"},
                 "session_id": "01a2731e-117a-7773-ace9-23a468303a27",
                 "extension_sha256": hashlib.sha256((assets / "hos-supervisor.mjs").read_bytes()).hexdigest(),
                 "sandbox": {"pid": 141, "start": "17"}, "native": {"pid": 159, "start": "19"}}
        reconcile = ("reconcile", "--attempt", attempt)

        def fenced():
            self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
            owner = self.call("owner")
            self.assertEqual((owner["holder"], owner["state"]), ("codex:main", "activation_pending"))

        def publish(data, mode=0o600):
            marker.write_text(json.dumps(data))
            marker.chmod(mode)

        fenced()
        for key, value in (("generation", 1), ("terminal", "t8"), ("model", "different-model"),
                           ("launcher", {"pid": 129, "start": "6"}), ("native", {"pid": 159, "start": "18"}),
                           ("extension_sha256", "0" * 64), ("session_id", None), ("version", True),
                           ("effort", "low"), ("native", exact["sandbox"])):
            with self.subTest(key=key):
                publish({**exact, key: value})
                fenced()
        publish(exact, mode=0o644)
        fenced()
        publish(exact)
        self.candidate["status"]["app"] = "opencode"
        fenced()
        self.candidate["status"]["app"] = "pi"
        with patch.object(self.hos, "foreground_ancestry", return_value=False):
            fenced()
        settings["HOS_GPU_CONTEXT"] = "131072"
        fenced()
        settings["HOS_GPU_CONTEXT"] = "262144"
        active = self.command(*reconcile)
        self.assertEqual((active["state"], active["terminal"]), ("active", "t9"))
        self.assertEqual(self.call("owner")["holder"], "local-supervisor")
        self.assertEqual(len(self.run_calls), 1)

    def test_strict_pi_does_not_handoff_to_an_incomplete_old_opencode_launch(self):
        self.app = "hos"
        pending = self.start()
        self.assertEqual(pending["state"], "needs_reconciliation")
        self.candidate["status"]["app"] = "opencode"
        assets, _, settings = self.strict_pi_assets()
        for name in ("hos-pi-supervisor", "hos-pi-supervisor-bridge"):
            (assets / name).write_text("private fixture asset")
        reconcile = ("reconcile", "--attempt", pending["id"])
        self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
        self.assertEqual(self.call("owner")["holder"], "codex:main")
        settings["HOS_WORKER_HARNESS_POLICY"] = "mixed"
        self.assertEqual(self.command(*reconcile)["state"], "active")
        self.assertEqual(len(self.run_calls), 1)

    def test_scoped_launch_attests_canonical_worker_and_reconcile_uses_saved_argv(self):
        worker = self.worker_checkout(self.root)
        symlink = self.root / "alias"
        symlink.symlink_to(worker, target_is_directory=True)
        self.env[launcher.DELEGATION_SCOPE] = str(symlink)
        self.env["GIT_DIR"] = str(self.root / "incorrect-git-dir")
        self.app = "hos"
        result = self.start()
        self.assertEqual(result["state"], "needs_reconciliation")
        saved = json.loads(self.intent_path(result).read_text())
        self.assertEqual(saved["argv"], self.candidate["argv"])
        self.assertIn(f"{launcher.DELEGATION_SCOPE}={worker}", saved["argv"])
        self.assertNotIn(f"{launcher.DELEGATION_SCOPE}={symlink}", saved["argv"])
        self.env[launcher.DELEGATION_SCOPE] = "an unrelated now-invalid value"
        self.candidate["status"]["app"] = "opencode"
        slot = saved["argv"].index(f"{launcher.DELEGATION_SCOPE}={worker}")
        self.candidate["argv"][slot] = f"{launcher.DELEGATION_SCOPE}=/different-worktree"
        self.assertEqual(self.command("reconcile", "--attempt", result["id"])["state"], "needs_reconciliation")
        self.candidate["argv"] = saved["argv"]
        self.assertEqual(self.command("reconcile", "--attempt", result["id"])["state"], "active")
        self.assertEqual(len(self.run_calls), 1)

    def test_absent_scope_clears_native_environment_and_old_intent_still_reconciles(self):
        signal_id = self.call("quota-status", "--source", "codex")["signal_id"]
        attempt = self.call("activation-reserve", "--source", "codex", "--cloud-holder", "codex:main",
                            "--local-holder", "local-supervisor", "--generation", "1", "--signal-id", str(signal_id),
                            "--lanes", '{"gpu":{"profile":"q8","state":"ready","qualified":true}}')["attempt"]
        path = self.intent_path(attempt)
        with patch.dict(os.environ, self.env, clear=True):
            argv = launcher.launch_argv(attempt, str(self.root), self.call("policy"), None)
        self.assertEqual(argv[:3], ["/usr/bin/env", "-u", launcher.DELEGATION_SCOPE])
        check = subprocess.run([*argv[:3], sys.executable, "-c",
                                f"import os; assert {launcher.DELEGATION_SCOPE!r} not in os.environ"],
                               env={**self.env, launcher.DELEGATION_SCOPE: "/inherited-by-herdr"},
                               capture_output=True, check=True, timeout=5)
        self.assertEqual(check.stdout, b"")
        del argv[1:3]
        old = {key: attempt[key] for key in launcher.IDENTITY}
        old.update(core=self.core, root=str(self.root), argv=argv, phase="submitted", terminal="t9")
        self.run_terminal({"name": attempt["launch_name"], "cwd": str(self.root), "argv": argv,
                           "labels": {launcher.LABEL: attempt["id"]}, "no_parent": True, "no_notify": True})
        path.parent.mkdir(mode=0o700)
        launcher.save_intent(path, old)
        self.assertIsNone(self.call("activation-launch-status", "--attempt", attempt["id"]))
        self.assertEqual(self.command("reconcile", "--attempt", attempt["id"])["state"], "active")

    def test_invalid_scope_refuses_before_native_launch_or_ownership_change(self):
        worker = self.worker_checkout(self.root)
        other = self.root / "other"
        other.mkdir()
        foreign = self.worker_checkout(other)
        duplicate = self.root / "unregistered"
        duplicate.mkdir()
        (duplicate / ".git").write_bytes((worker / ".git").read_bytes())
        for value in ("", "relative/path", self.root / "missing", self.root, foreign, duplicate):
            with self.subTest(value=value):
                self.env[launcher.DELEGATION_SCOPE] = str(value)
                self.assertIn(launcher.DELEGATION_SCOPE, self.start(status=1))
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.call("activation-status"))
        self.assertEqual(self.call("owner")["generation"], 1)

    def test_blocked_lane_does_not_fence_or_stop_other_work(self):
        self.blocked = True
        self.assertEqual(self.start()["status"], "queued")
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.call("activation-status"))
        self.assertEqual(self.call("owner")["generation"], 1)

    def test_lane_blocks_after_reservation_and_verified_absence_rolls_back(self):
        self.block_after_reservation = True
        self.assertEqual(self.start()["state"], "rolled_back")
        self.assertEqual((self.call("owner")["holder"], self.call("owner")["generation"]), ("codex:main", 3))
        self.assertTrue(all(call[0] in ("server", "ls") for call in self.calls))

    def test_disabled_flag_prevents_activity(self):
        self.env["HOS_SUPERVISOR_AUTO_FAILOVER"] = "0"
        with self.assertRaises(SystemExit) as exc, contextlib.redirect_stderr(io.StringIO()):
            self.start()
        self.assertEqual(exc.exception.code, 2)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.call("owner")["generation"], 1)

    def private_scope(self):
        boot = "12345678-9999-4444-aaaa-123456789012"
        fake_root = self.root / "cgroup2"
        fake_root.mkdir()
        groups = {}

        def systemd(unit):
            if self.candidate is None:
                return {"LoadState": "not-found"}
            return {"Id": unit, "LoadState": "loaded", "ActiveState": "active", "Transient": "yes",
                    "Delegate": "no", "KillMode": "control-group", "ControlGroup": f"/private.slice/{unit}",
                    "InvocationID": "b" * 32}

        stack = contextlib.ExitStack()
        stack.enter_context(patch.multiple(launcher, CGROUP_ROOT=fake_root, scope_host=lambda: None,
                                          scope_properties=systemd, current_boot=lambda: boot,
                                          scope_process=lambda pid: groups[pid]))
        stack.enter_context(patch.object(launcher.shutil, "which", return_value="/usr/bin/true"))
        self.addCleanup(stack.close)
        return fake_root, groups

    def fill_private_scope(self, attempt, fake_root, groups):
        path = self.intent_path(attempt)
        intent = launcher.scoped_json(path)
        unit = intent["scope"]["unit"]
        self.assertEqual(unit, f"hos-activation-{attempt['id']}.scope")
        self.assertIn("--property=Delegate=no", intent["argv"])
        self.assertEqual(intent["argv"], self.candidate["argv"])
        group = f"/private.slice/{unit}"
        directory = fake_root / group.lstrip("/")
        directory.mkdir(parents=True)
        listing = directory / "cgroup.procs"
        groups[self.candidate["pid"]] = ("10", group)
        listing.write_text(f"{self.candidate['pid']}\n")
        return path.resolve(), intent, listing

    def test_scope_readiness_requires_unchanged_witness_and_open_code_membership(self):
        fake_root, groups = self.private_scope()
        attempt = self.start(linux_scope=True)
        self.assertEqual(attempt["state"], "needs_reconciliation")
        path, intent, listing = self.fill_private_scope(attempt, fake_root, groups)
        witness = launcher.scope_identity(intent, self.candidate)
        proof = launcher.scope_witness_path(path)
        launcher.save_scope_witness(proof, witness)
        group = witness["cgroup"]
        child = json.loads(self.record.read_text())["pid"]
        listing.write_text(f"{self.candidate['pid']}\n{child}\n")
        reconcile = ("reconcile", "--attempt", attempt["id"])
        groups[child] = ("7", "/unrelated.scope")
        self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
        groups[child] = ("7", group)
        for change in ({"invocation": "c" * 32}, {"core": "replacement-core"}, {"start": "11"},
                       {"cgroup_inode": witness["cgroup_inode"] + 1}, {"version": True}):
            with self.subTest(change=change):
                proof.write_text(json.dumps({**witness, **change}))
                self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
        proof.write_text(json.dumps(witness))
        launcher.save_intent(path, {key: value for key, value in intent.items() if key != "scope"})
        self.assertIn("does not match the durable launch intent", self.command(*reconcile, status=1))
        self.assertEqual(self.call("owner")["state"], "activation_pending")
        launcher.save_intent(path, intent)
        self.assertEqual(self.command(*reconcile, "--cancel-scope")["state"], "needs_reconciliation")
        self.assertEqual(self.command(*reconcile)["state"], "active")
        self.assertEqual(len(self.run_calls), 1)

    def finished_private_scope(self):
        fake_root, groups = self.private_scope()
        attempt = self.start(linux_scope=True)
        path, intent, listing = self.fill_private_scope(attempt, fake_root, groups)
        witness = launcher.scope_identity(intent, self.candidate)
        launcher.save_scope_witness(launcher.scope_witness_path(path), witness)
        self.finish("holder_lost")
        events = listing.parent / "cgroup.events"
        events.write_text("populated 1\nfrozen 0\n")
        kill = listing.parent / "cgroup.kill"
        kill.write_bytes(b"")
        return attempt, path, events, kill

    def test_explicit_scope_cancel_records_positive_exit_once(self):
        attempt, path, events, kill = self.finished_private_scope()
        reconcile = ("reconcile", "--attempt", attempt["id"])
        receipt = launcher.scope_exit_path(path)
        self.assertEqual(self.command(*reconcile, "--cancel")["state"], "needs_reconciliation")
        self.assertFalse(receipt.exists())
        self.assertEqual(kill.read_bytes(), b"")
        write = os.write

        def finish(fd, payload):
            self.assertEqual(os.fstat(fd).st_ino, kill.stat().st_ino)
            self.assertFalse(receipt.exists())
            cancellation = self.call("activation-cancel-status", "--attempt", attempt["id"])
            self.assertEqual((cancellation["state"], cancellation["terminal"]), ("reserved", "t9"))
            events.write_text("populated 0\nfrozen 0\n")
            return write(fd, payload)

        with patch.object(launcher.os, "write", side_effect=finish) as stop:
            rolled_back = self.command(*reconcile, "--cancel-scope")
            self.assertEqual(self.command(*reconcile, "--cancel-scope"), rolled_back)
            stop.assert_called_once()
        self.assertEqual(rolled_back["state"], "rolled_back")
        self.assertEqual(self.call("owner")["generation"], 3)
        self.assertEqual(launcher.scoped_json(receipt)["observation"], "anchored_recursive_population_zero")
        self.assertEqual(len(self.run_calls), 1)
        self.assertNotIn("kill", [call[0] for call in self.calls])

    def test_scope_cancel_leaves_busy_missing_or_indeterminate_scope_pending(self):
        attempt, path, events, kill = self.finished_private_scope()
        reconcile = ("reconcile", "--attempt", attempt["id"], "--cancel-scope")
        self.lock_held = True
        self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
        self.assertEqual(kill.read_bytes(), b"")
        self.lock_held = False
        self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
        self.assertEqual(kill.read_bytes(), b"1")
        events.parent.rename(events.parent.with_name("old-scope"))
        self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
        self.assertFalse(launcher.scope_exit_path(path).exists())
        self.assertEqual(self.call("owner")["generation"], 2)

    def test_scope_exit_receipt_survives_unload_during_final_recheck(self):
        attempt, path, events, kill = self.finished_private_scope()
        reconcile = ("reconcile", "--attempt", attempt["id"])
        receipt = launcher.scope_exit_path(path)
        write, manager = os.write, launcher.exit_scope_manager
        unloaded = False

        def finish(fd, payload):
            self.assertEqual(os.fstat(fd).st_ino, kill.stat().st_ino)
            events.write_text("populated 0\nfrozen 0\n")
            return write(fd, payload)

        def remove_after_manager_read(witness, *, active=False):
            nonlocal unloaded
            if unloaded:
                return False
            observed = manager(witness, active=active)
            if not active:
                self.assertEqual(self.command(*reconcile, "--cancel-scope"),
                                 {"status": "idle", "reason": "launcher_busy"})
                events.with_name("cgroup.procs").unlink()
                kill.unlink()
                events.unlink()
                events.parent.rmdir()
                unloaded = True
            return observed

        with patch.object(launcher.os, "write", side_effect=finish) as stop, \
                patch.object(launcher, "exit_scope_manager", side_effect=remove_after_manager_read):
            self.assertEqual(self.command(*reconcile, "--cancel-scope")["state"], "needs_reconciliation")
            proof = receipt.read_bytes()
            self.assertTrue(unloaded)
            self.assertEqual(self.call("owner")["generation"], 2)
            self.sup("--project", self.project, "transfer", "--from", "codex:main", "--to", "codex:other", expect=4)
            rolled_back = self.command(*reconcile)
            self.assertEqual(rolled_back["state"], "rolled_back")
            self.assertEqual(self.command(*reconcile), rolled_back)
            stop.assert_called_once()
        self.assertEqual(self.call("owner")["generation"], 3)
        self.assertEqual(receipt.read_bytes(), proof)
        witness = launcher.scoped_json(launcher.scope_witness_path(path))
        digest = hashlib.sha256(launcher.scope_json(witness).encode()).hexdigest()
        self.assertEqual(proof, json.dumps({"version": 1, "observation": "anchored_recursive_population_zero",
                                           "witness_sha256": digest}).encode())

    def test_scope_missing_path_and_manager_without_exit_receipt_keep_transfer_fenced(self):
        attempt, path, events, kill = self.finished_private_scope()
        reconcile = ("reconcile", "--attempt", attempt["id"])
        unobserved = events.parent.rename(events.parent.with_name("unobserved-scope"))
        with patch.object(launcher, "scope_properties", return_value={"LoadState": "not-found", "ActiveState": "inactive"}), \
                patch.object(launcher.os, "write") as stop:
            self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
            self.assertEqual(self.command(*reconcile, "--cancel-scope")["state"], "needs_reconciliation")
            stop.assert_not_called()
        self.assertEqual((unobserved / kill.name).read_bytes(), b"")
        self.assertFalse(launcher.scope_exit_path(path).exists())
        self.assertEqual(self.call("owner")["generation"], 2)
        self.sup("--project", self.project, "transfer", "--from", "codex:main", "--to", "codex:other", expect=4)

    def test_scoped_kill_unlink_receipt_allows_replay_after_unload(self):
        attempt, path, events, kill = self.finished_private_scope()
        reconcile = ("reconcile", "--attempt", attempt["id"])
        receipt = launcher.scope_exit_path(path)
        reached_unload = False
        native_write, native_empty = os.write, launcher.scope_empty
        native_properties = launcher.scope_properties

        def finish(fd, payload):
            nonlocal reached_unload
            self.assertEqual(os.fstat(fd).st_ino, kill.stat().st_ino)
            result = native_write(fd, payload)
            for entry in events.parent.iterdir():
                entry.unlink()
            events.parent.rmdir()
            reached_unload = True
            return result

        def empty(fd):
            if reached_unload:
                raise OSError(errno.ENODEV, "fixture kernfs revoked the events file")
            return native_empty(fd)

        def properties(unit):
            if reached_unload:
                return {"LoadState": "not-found", "ActiveState": "inactive"}
            return native_properties(unit)

        def interrupt_finalization(current, cancellation, evidence):
            self.assertEqual(current["id"], attempt["id"])
            self.assertEqual(cancellation["state"], "reserved")
            self.assertEqual(evidence["observation"], launcher.SCOPE_EXIT_REMOVED)
            self.assertEqual(launcher.scoped_json(receipt)["observation"], launcher.SCOPE_EXIT_REMOVED)
            raise RuntimeError("fixture interrupted before controller finalization")

        with patch.object(launcher.os, "write", side_effect=finish) as stop, \
                patch.object(launcher, "scope_empty", side_effect=empty), \
                patch.object(launcher, "scope_properties", side_effect=properties):
            with patch.object(launcher, "resolve_cancellation", side_effect=interrupt_finalization):
                self.assertEqual(self.command(*reconcile, "--cancel-scope")["state"], "needs_reconciliation")
            self.assertEqual(self.call("activation-cancel-status", "--attempt", attempt["id"])["state"], "reserved")
            self.assertEqual(self.command(*reconcile)["state"], "rolled_back")
            stop.assert_called_once()
        self.assertEqual(self.call("owner")["generation"], 3)

    def test_scope_enrollment_publishes_one_exact_proof_before_agent_exec(self):
        fake_root, groups = self.private_scope()
        with patch.object(launcher, "reconcile", side_effect=lambda _hos, attempt, _intent, _wait: attempt):
            attempt = self.start(linux_scope=True)
        path, intent, _ = self.fill_private_scope(attempt, fake_root, groups)
        argv = launcher.scoped_argv(intent, path)
        proof = launcher.scope_witness_path(path)
        native_hc = self.root / "herdr.sock"
        with socket.socket(socket.AF_UNIX) as listening:
            listening.bind(str(native_hc))
            env = dict(self.env, HC_TERMINAL_ID=self.candidate["address"], HC_TERMINAL_SOCKET=str(native_hc))
            with patch.dict(os.environ, env, clear=True), patch.object(Path, "cwd", return_value=self.root), \
                    patch.object(launcher, "hc", self.native), patch.object(launcher, "load_hos", return_value=self.hos), \
                    patch.object(os, "execv") as execute:
                def inspect_witness(executable, command):
                    self.assertEqual((executable, command), (argv[0], argv))
                    self.assertEqual(launcher.scoped_json(proof), launcher.scope_identity(intent, self.candidate))
                    self.assertEqual(os.environ[launcher.SCOPE_PIN], attempt["id"])
                    policy = self.call("policy")
                    self.assertEqual(launcher.launch_argv(attempt, str(self.root), policy, None), intent["argv"])

                execute.side_effect = inspect_witness
                native_pid = self.candidate["pid"]
                self.candidate["pid"] = native_pid + 1
                with self.assertRaisesRegex(RuntimeError, "exact terminal process"):
                    launcher.enroll_scope(path, argv)
                self.assertFalse(proof.exists())
                execute.assert_not_called()
                self.candidate["pid"] = native_pid
                launcher.enroll_scope(path, argv)
                witness = proof.read_bytes()
                with self.assertRaises(FileExistsError):
                    launcher.enroll_scope(path, argv)
                self.assertEqual(proof.read_bytes(), witness)
                execute.assert_called_once()

    def test_scoped_normal_terminal_exit_does_not_prove_candidate_absence(self):
        self.private_scope()
        attempt = self.start(linux_scope=True)
        self.finish("exited")
        again = self.command("reconcile", "--attempt", attempt["id"])
        self.assertEqual((again["state"], again["terminal"]), ("needs_reconciliation", "t9"))
        owner = self.call("owner")
        self.assertEqual((owner["generation"], owner["state"]), (2, "activation_pending"))

    def test_scope_bus_requires_local_peer_uid_and_exact_pid_namespace_view(self):
        pid, uid = os.getpid(), os.getuid()
        peer = 50
        for candidate, owner, caller_ids, peer_ids, allowed in (
                (peer, uid, (pid,), (peer,), True),
                (0, uid, (pid,), (peer,), False),
                (peer, uid + 1, (pid,), (peer,), False),
                (peer, uid, (pid + 1, pid), (peer,), False),
                (peer, uid, (pid,), (peer, 1), False),
                (peer, uid, (pid,), (peer + 1,), False)):
            with self.subTest(candidate=candidate, owner=owner, caller_ids=caller_ids, peer_ids=peer_ids):
                connection = MagicMock()
                connection.__enter__.return_value = connection
                connection.getsockopt.return_value = struct.pack("3i", candidate, owner, 0)
                with patch.object(launcher.socket, "socket", return_value=connection), \
                        patch.object(launcher, "scope_namespace_pids", side_effect={"self": caller_ids, peer: peer_ids}.__getitem__):
                    if allowed:
                        launcher.same_scope_bus_namespace()
                        connection.connect.assert_called_once_with(str(launcher.scope_bus_path()))
                    else:
                        with self.assertRaisesRegex(RuntimeError, "different PID namespace"):
                            launcher.same_scope_bus_namespace()

    def test_scope_manager_uses_canonical_runtime_without_mutating_the_agent_environment(self):
        manager_bus = Path("/run/user/42/bus")
        with patch.object(launcher, "scope_bus_path", return_value=manager_bus), \
                patch.dict(os.environ, {"XDG_RUNTIME_DIR": "/private/agent", "DBUS_SESSION_BUS_ADDRESS": "private"}):
            control = launcher.scope_manager_env()
            self.assertEqual(control["DBUS_SESSION_BUS_ADDRESS"], "unix:path=/run/user/42/bus")
            self.assertEqual(control["XDG_RUNTIME_DIR"], "/run/user/42")
            self.assertEqual(os.environ["XDG_RUNTIME_DIR"], "/private/agent")
            self.assertEqual(os.environ["DBUS_SESSION_BUS_ADDRESS"], "private")

    def test_scope_start_checks_native_process_namespace_before_systemd_exec(self):
        fake_root, groups = self.private_scope()
        with patch.object(launcher, "reconcile", side_effect=lambda _hos, attempt, _intent, _wait: attempt):
            attempt = self.start(linux_scope=True)
        path, intent, _ = self.fill_private_scope(attempt, fake_root, groups)
        command = intent["argv"][len(launcher.scope_start_prefix(path)):]
        native_hc = self.root / "herdr.sock"
        with socket.socket(socket.AF_UNIX) as listening:
            listening.bind(str(native_hc))
            env = dict(self.env, HC_TERMINAL_ID=self.candidate["address"], HC_TERMINAL_SOCKET=str(native_hc))
            with patch.dict(os.environ, env, clear=True), patch.object(Path, "cwd", return_value=self.root), \
                    patch.object(launcher, "hc", self.native), patch.object(launcher, "load_hos", return_value=self.hos), \
                    patch.object(os, "execve") as execute:
                with patch.object(launcher, "same_scope_bus_namespace", side_effect=RuntimeError("different PID namespace")):
                    with self.assertRaisesRegex(RuntimeError, "different PID namespace"):
                        launcher.start_scope(path, command)
                execute.assert_not_called()
                with patch.object(launcher, "same_scope_bus_namespace"), \
                        patch.object(launcher, "scope_properties", return_value={"LoadState": "not-found"}):
                    launcher.start_scope(path, command)
                executed, raw, context = execute.call_args.args
                self.assertEqual((executed, raw), (launcher.SCOPE_RUN, command))
                self.assertIn("--property=Delegate=no", raw)
                self.assertEqual(context["DBUS_SESSION_BUS_ADDRESS"], f"unix:path={launcher.scope_bus_path()}")
                self.assertFalse(launcher.scope_witness_path(path).exists())

    def test_scope_preflight_refusal_leaves_cloud_authority_unchanged(self):
        with patch.object(launcher, "scope_host", side_effect=RuntimeError("no unified scope")):
            self.assertIn("no unified scope", self.start(status=1, linux_scope=True))
        self.assertIsNone(self.call("activation-status"))
        self.assertEqual(self.call("owner")["generation"], 1)
        self.assertEqual(self.calls, [])

    def test_explicit_local_first_reaches_native_launch_with_pin(self):
        self.env.update(HOS_SUPERVISOR_POLICY="local-first", HOS_SUPERVISOR_AUTO_FAILOVER="0")
        self.assertEqual(self.start()["state"], "active")
        self.assertEqual(len(self.run_calls), 1)

    def test_explicit_cloud_only_overrides_legacy_and_keeps_reconciliation_available(self):
        self.app = "hos"
        attempt = self.start()
        self.env["HOS_SUPERVISOR_POLICY"] = "cloud-only"
        count = len(self.calls)
        with self.assertRaises(SystemExit) as exc, contextlib.redirect_stderr(io.StringIO()):
            self.start()
        self.assertEqual(exc.exception.code, 2)
        self.assertEqual(len(self.calls), count)
        result = self.command("reconcile", "--attempt", attempt["id"], "--cancel")
        self.assertEqual(result["state"], "rolled_back")
        self.assertEqual(self.call("owner")["holder"], "codex:main")

    def test_lost_launch_reply_and_hos_idle_do_not_grant_then_native_readiness_reconciles(self):
        self.run_lost = True
        self.app = "hos"
        result = self.start()
        self.assertEqual((result["state"], result["terminal"]), ("needs_reconciliation", "t9"))
        self.assertEqual(self.call("owner")["state"], "activation_pending")
        self.assertEqual(self.start()["reason"], "activation_pending")
        self.candidate["status"]["app"] = "opencode"
        active = self.command("reconcile", "--attempt", result["id"])
        self.assertEqual(active["state"], "active")
        self.assertEqual(len(self.run_calls), 1)

    def test_native_launch_uses_exact_grant_and_held_core_and_parent(self):
        self.env["HC_TERMINAL_ID"] = self.parent["address"]
        rpc, wire = self.hos.herdr_status_call, []

        def verify_delivery(connection, method, params, deadline, *, request_id=1):
            wire.append((connection, method, params))
            if method == "terminal.run":
                attempt = self.call("activation-status")
                intent = json.loads(self.intent_path(attempt).read_text())
                pin = launcher.launch_pin(attempt, intent)
                launch = self.call("activation-launch-status", "--attempt", attempt["id"])
                self.assertEqual(launch, {**pin, "state": "submitted", "submission_id": launch["submission_id"]})
                self.assertRegex(launch["submission_id"], launcher.ATTEMPT_ID)
                self.assertEqual(intent["phase"], "submitted")
                self.assertIsNone(intent["terminal"])
                self.assertEqual(intent["native_launch"]["parent"],
                                 {key: self.parent[key] for key in ("address", "pid", "created_ms")})
                self.assertEqual((params["argv"], params["labels"]), (intent["argv"], {launcher.LABEL: attempt["id"]}))
                self.assertEqual([(name, args) for owner, name, args in wire if owner is connection],
                                 [("server.status", {}), ("terminal.list", {"all": True}),
                                  ("terminal.get", {"terminal": "t4"}), ("terminal.list", {"all": True}),
                                  ("terminal.get", {"terminal": "t4"}), ("terminal.run", params)])
                identity = {key: attempt[key] for key in launcher.IDENTITY}
                for outcome, terminal in (("ready", "t9"), ("absent", None)):
                    receipt = json.dumps(dict(identity, outcome=outcome, terminal=terminal))
                    self.sup("--project", self.project, "activation-finalize", "--receipt", receipt, expect=4)
            return rpc(connection, method, params, deadline, request_id=request_id)

        with patch.object(self.hos, "herdr_status_call", side_effect=verify_delivery):
            active = self.start()
        self.assertEqual((active["state"], active["terminal"]), ("active", "t9"))
        self.assertEqual(self.call("activation-launch-status", "--attempt", active["id"])["state"], "ready")
        self.assertEqual(len(self.run_calls), 1)

    def test_lost_committed_native_grant_does_not_dispatch_or_roll_back_from_empty_inventory(self):
        real_controller = launcher.controller

        def lose_reply(project, action, *argv):
            value = real_controller(project, action, *argv)
            if action == "activation-launch-grant":
                self.assertIs(value["granted"], True)
                raise RuntimeError("fixture lost the committed native launch grant")
            return value

        with patch.object(launcher, "controller", side_effect=lose_reply):
            self.assertIn("lost the committed native launch grant", self.start(status=1))
        attempt = self.call("activation-status")
        intent = json.loads(self.intent_path(attempt).read_text())
        self.assertEqual(intent["phase"], "submitted")
        stored = self.call("activation-launch-status", "--attempt", attempt["id"])
        self.assertEqual(stored["state"], "submitted")
        self.assertIsNotNone(stored["submission_id"])
        self.assertEqual(self.call("activation-launch-grant", "--receipt", json.dumps(launcher.launch_pin(attempt, intent))),
                         {"granted": False, "launch": stored})
        self.assertEqual(self.start(), {"status": "idle", "reason": "activation_pending"})
        self.assertEqual(self.command("reconcile", "--attempt", attempt["id"], "--cancel")["state"], "needs_reconciliation")
        self.assertEqual(self.call("owner")["generation"], 2)
        self.assertEqual(self.run_calls, [])

    def test_prepared_launch_with_staged_local_phase_can_roll_back_without_a_grant(self):
        real_controller = launcher.controller

        def stop_before_grant(project, action, *argv):
            if action == "activation-launch-grant":
                raise RuntimeError("fixture stopped before reserving native submission")
            return real_controller(project, action, *argv)

        with patch.object(launcher, "controller", side_effect=stop_before_grant):
            self.assertIn("stopped before reserving native submission", self.start(status=1))
        attempt = self.call("activation-status")
        self.assertEqual(json.loads(self.intent_path(attempt).read_text())["phase"], "submitted")
        prepared = self.call("activation-launch-status", "--attempt", attempt["id"])
        self.assertEqual((prepared["state"], prepared["submission_id"]), ("prepared", None))
        self.assertEqual(self.command("reconcile", "--attempt", attempt["id"])["state"], "rolled_back")
        self.assertEqual(self.call("owner")["generation"], 3)
        self.assertEqual(self.run_calls, [])

    def test_native_launch_requires_exact_parent_or_independently_observed_parent_exit(self):
        self.env["HC_TERMINAL_ID"] = self.parent["address"]
        native_run = self.run_terminal

        def unexpected_parent(params):
            receipt = native_run(params)
            self.candidate["parent"] = self.other["address"]
            return receipt

        with patch.object(self, "run_terminal", side_effect=unexpected_parent):
            pending = self.start()
        self.assertEqual((pending["state"], pending["terminal"]), ("needs_reconciliation", None))
        self.assertIsNone(json.loads(self.intent_path(pending).read_text())["terminal"])
        reconcile = ("reconcile", "--attempt", pending["id"])
        self.candidate["parent"] = None
        self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
        self.parent.update(state="finished", pid=None)
        self.assertEqual(self.command(*reconcile)["state"], "active")
        self.assertEqual(len(self.run_calls), 1)

    def test_changed_native_core_after_preparation_never_receives_launch(self):
        real_controller = launcher.controller

        def replace_core(project, action, *argv):
            value = real_controller(project, action, *argv)
            if action == "activation-reserve":
                self.cancel_core = "c" * 32
            if action == "activation-launch-grant":
                self.fail("a replacement core must never reach the submission grant")
            return value

        with patch.object(launcher, "controller", side_effect=replace_core):
            attempt = self.start()
        self.assertEqual(attempt["state"], "needs_reconciliation")
        self.assertEqual(self.call("activation-launch-status", "--attempt", attempt["id"])["state"], "prepared")
        self.assertEqual(self.run_calls, [])
        self.cancel_core = None
        self.assertEqual(self.command("reconcile", "--attempt", attempt["id"])["state"], "rolled_back")

    def test_lost_reserve_reply_keeps_prepared_intent_for_verified_rollback(self):
        controller = launcher.controller
        reservations = []

        def reserve_and_lose_reply(project, command, *args):
            if command != "activation-reserve":
                return controller(project, command, *args)
            attempt_id = args[args.index("--attempt-id") + 1]
            intent = json.loads(self.intent_path({"id": attempt_id}).read_text())
            self.assertEqual((intent["id"], intent["phase"], intent["core"], intent["root"], intent["terminal"]),
                             (attempt_id, "prepared", self.core, str(self.root), None))
            invoke = [sys.executable, "-B", "-u", str(RECOVERY_CHILD), "after-commit", str(self.root),
                      "--project", project, command, *args]
            with subprocess.Popen(invoke, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) as process:
                try:
                    self.assertTrue(select.select([process.stdout], [], [], 10)[0],
                                    "reservation did not reach its post-commit boundary")
                    line = process.stdout.readline()
                    self.assertTrue(line, "reservation exited before the post-commit boundary")
                    boundary = json.loads(line)
                    self.assertEqual(boundary["boundary"], "after-commit")
                    self.assertEqual(boundary["value"]["status"], "reserved")
                    committed = boundary["value"]["attempt"]
                    self.assertEqual({key: committed[key] for key in launcher.IDENTITY},
                                     {key: intent[key] for key in launcher.IDENTITY})
                    reservations.append((args, committed))
                    process.kill()
                    self.assertEqual(process.wait(timeout=5), -signal.SIGKILL)
                    self.assertEqual(process.stdout.read(), "")
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=5)
            raise RuntimeError("reservation controller exited before its reply")

        with patch.object(launcher, "controller", side_effect=reserve_and_lose_reply):
            self.assertIn("controller exited before its reply", self.start(status=1))
        (args, attempt), = reservations
        self.assertEqual(self.call("activation-status", "--attempt", attempt["id"]), attempt)
        self.assertEqual(self.call("activation-reserve", *args), {"status": "already_attempted", "attempt": attempt})
        self.assertEqual(self.start(), {"status": "idle", "reason": "activation_pending"})
        self.assertEqual(self.call("owner")["state"], "activation_pending")
        for holder, generation in (("codex:main", "1"), ("local-supervisor", "2")):
            self.sup("--project", self.project, "check", "--holder", holder, "--generation", generation, expect=3)
        self.assertEqual([row["event"] for row in self.call("journal")].count("activation_reserved"), 1)
        self.assertEqual(json.loads(self.intent_path(attempt).read_text())["phase"], "prepared")

        previous_core, self.core = self.core, "different-core"
        self.assertEqual(self.command("reconcile", "--attempt", attempt["id"])["state"], "needs_reconciliation")
        self.assertEqual(self.call("owner")["state"], "activation_pending")
        self.core = previous_core
        self.assertEqual(self.command("reconcile", "--attempt", attempt["id"])["state"], "rolled_back")
        owner = self.call("owner")
        self.assertEqual((owner["holder"], owner["generation"], owner["state"]), ("codex:main", 3, "active"))
        self.assertIsNone(self.candidate)
        self.assertFalse(self.record.exists())
        self.assertEqual(self.run_calls, [])
        self.assertFalse(any(call[0] == "kill" for call in self.calls))

    def test_conflicting_reservation_reply_cannot_submit_native_launch(self):
        controller = launcher.controller

        def reserve_with_conflicting_reply(project, command, *args):
            result = controller(project, command, *args)
            if command == "activation-reserve":
                result["attempt"]["launch_name"] = "unapproved-name"
            return result

        with patch.object(launcher, "controller", side_effect=reserve_with_conflicting_reply):
            self.assertIn("does not match the prepared launch intent", self.start(status=1))
        attempt = self.call("activation-status")
        self.assertEqual(json.loads(self.intent_path(attempt).read_text())["phase"], "prepared")
        self.assertEqual(self.call("owner")["state"], "activation_pending")
        self.assertEqual(self.run_calls, [])
        self.assertFalse(any(call[0] == "kill" for call in self.calls))

    def test_unrecognized_reservation_status_retains_prepared_intent(self):
        controller = launcher.controller

        def reserve_with_unrecognized_status(project, command, *args):
            result = controller(project, command, *args)
            return {"status": "unrecognized"} if command == "activation-reserve" else result

        with patch.object(launcher, "controller", side_effect=reserve_with_unrecognized_status):
            self.assertIn("prepared launch intent retained", self.start(status=1))
        attempt = self.call("activation-status")
        self.assertEqual(json.loads(self.intent_path(attempt).read_text())["phase"], "prepared")
        self.assertEqual(self.call("owner")["state"], "activation_pending")
        self.assertEqual(self.run_calls, [])
        self.assertFalse(any(call[0] == "kill" for call in self.calls))

    def test_prepared_attempt_id_cannot_be_reused_across_reservation_tables(self):
        project = self.project
        signal_id = self.call("quota-status", "--source", "codex")["signal_id"]
        attempt_id = "a" * 32
        lanes = json.dumps({"gpu": {"state": "ready", "qualified": True, "profile": "q8"}})
        quota = self.call("activation-reserve", "--source", "codex", "--cloud-holder", "codex:main",
                          "--generation", "1", "--local-holder", "local-supervisor", "--lanes", lanes,
                          "--signal-id", str(signal_id), "--attempt-id", attempt_id)
        self.assertEqual((quota["status"], quota["attempt"]["id"]), ("reserved", attempt_id))

        self.project = "local-bootstrap"
        self.env["HOS_SUPERVISOR_POLICY"] = "local-only"
        failure = self.sup("--project", self.project, "bootstrap-reserve", "--request-id", "approved",
                           "--generation", "0", "--local-holder", "local-supervisor", "--lanes", lanes,
                           "--worktree", str(self.root), "--revision", self.bootstrap_revision, "--backend", "gpu",
                           "--profile", "q8", "--approve", "--attempt-id", attempt_id, expect=4)
        self.assertIn("attempt ID is already in use", failure.stderr)
        self.assertEqual(self.call("activation-status"), None)
        self.sup("--project", self.project, "owner", expect=2)
        self.assertEqual(self.sup_json("--project", project, "activation-status", "--attempt", attempt_id), quota["attempt"])

    def test_scoped_cancel_rolls_back_after_finished_and_released(self):
        self.app = "hos"
        pending = self.start()
        self.cancel_other_rows = [{"address": "peer/t9", "state": "starting", "name": "unrelated"}]
        self.cancel_calls.clear()
        observed = []
        real_controller = launcher.controller

        def controller(project, action, *argv):
            if action in ("activation-status", "activation-cancel-reserve"):
                observed.append((action, [method for method, *_ in self.cancel_calls]))
            return real_controller(project, action, *argv)

        with patch.object(launcher, "controller", side_effect=controller):
            rolled_back = self.command("reconcile", "--attempt", pending["id"], "--cancel")
        observation = ["server.status", "terminal.list", "terminal.get"]
        self.assertEqual(observed[:2], [("activation-status", []), ("activation-cancel-reserve", observation)])
        self.assertEqual(rolled_back["state"], "rolled_back")
        self.assertEqual(self.call("owner")["generation"], 3)
        self.assertEqual(self.call("owner")["holder"], "codex:main")
        self.assertEqual(self.cancel_calls, [("server.status", {}, 1), ("terminal.list", {"all": True}, 2),
                                             ("terminal.get", {"terminal": "t9"}, 3), ("terminal.get", {"terminal": "t9"}, 4),
                                             ("terminal.kill", {"terminal": "t9"}, 5),
                                             ("server.status", {}, 1), ("terminal.list", {"all": True}, 2),
                                             ("terminal.get", {"terminal": "t9"}, 3),
                                             ("server.status", {}, 1), ("terminal.get", {"terminal": "t9"}, 2)])
        self.assertFalse(any(call[0] == "kill" for call in self.calls))
        self.assertEqual(self.other["state"], "live")

    def test_cancel_lost_authenticated_reply_observes_exit_without_retry(self):
        self.app = "hos"
        pending = self.start()
        self.cancel_reply_lost = True
        reconcile = ("reconcile", "--attempt", pending["id"], "--cancel")
        rolled_back = self.command(*reconcile)
        self.assertEqual(rolled_back["state"], "rolled_back")
        self.assertEqual(self.command(*reconcile), rolled_back)
        self.assertEqual([row for row in self.cancel_calls if row[0] == "terminal.kill"],
                         [("terminal.kill", {"terminal": "t9"}, 5)])

    def test_cancel_refuses_changed_core_or_process_before_dispatch(self):
        self.app = "hos"
        pending = self.start()
        self.cancel_calls.clear()
        reconcile = ("reconcile", "--attempt", pending["id"], "--cancel")
        with patch.object(self.hos, "authenticated_herdr_connection", side_effect=OSError("socket identity changed")):
            self.assertIn("socket identity changed", self.command(*reconcile, status=1))
        self.assertEqual(self.cancel_calls, [])
        self.cancel_core = "replacement-core"
        self.assertIn("recorded launch", self.command(*reconcile, status=1))
        self.assertEqual(self.cancel_calls, [("server.status", {}, 1)])
        self.cancel_core = None
        for changes in ({"pid": self.candidate["pid"] + 1}, {"created_ms": self.candidate["created_ms"] + 1}):
            with self.subTest(changes=changes):
                self.cancel_row_changes = changes
                self.assertIn("changed before cancellation", self.command(*reconcile, status=1))
        self.assertFalse(any(row[0] == "terminal.kill" for row in self.cancel_calls))
        self.assertEqual(self.candidate["state"], "live")
        self.assertEqual(self.call("owner")["state"], "activation_pending")

    def test_cancel_refuses_corrupt_grant_or_changed_assignment(self):
        self.app = "hos"
        pending = self.start()
        reconcile = ("reconcile", "--attempt", pending["id"], "--cancel")
        real_controller = launcher.controller
        def controller(project, action, *argv):
            value = real_controller(project, action, *argv)
            if action == "activation-cancel-reserve":
                value["cancellation"]["pid"] += 1
            return value

        with patch.object(launcher, "controller", side_effect=controller):
            self.assertIn("reserved a different cancellation", self.command(*reconcile, status=1))
        record = json.loads(self.record.read_text())
        record["supervisor"]["terminal"] = "t8"
        self.record.write_text(json.dumps(record))
        self.assertIn("assignment changed", self.command(*reconcile, status=1))
        self.assertFalse(any(row[0] == "terminal.kill" for row in self.cancel_calls))
        self.assertEqual(self.candidate["state"], "live")
        self.assertEqual(self.call("owner")["state"], "activation_pending")

    def test_cancel_reserves_before_effect_and_fences_direct_finalization(self):
        self.app = "hos"
        pending = self.start()
        identity = {key: pending[key] for key in launcher.IDENTITY}
        rpc = self.hos.herdr_status_call

        def check_reserved(connection, method, params, deadline, *, request_id=1):
            if method == "terminal.kill":
                cancellation = self.call("activation-cancel-status", "--attempt", pending["id"])
                self.assertEqual((cancellation["state"], cancellation["terminal"]), ("reserved", "t9"))
                for outcome, terminal in (("ready", "t9"), ("absent", None)):
                    receipt = json.dumps(dict(identity, outcome=outcome, terminal=terminal))
                    self.sup("--project", self.project, "activation-finalize", "--receipt", receipt, expect=4)
            return rpc(connection, method, params, deadline, request_id=request_id)

        with patch.object(self.hos, "herdr_status_call", side_effect=check_reserved):
            rolled_back = self.command("reconcile", "--attempt", pending["id"], "--cancel")
        self.assertEqual(rolled_back["state"], "rolled_back")
        self.assertEqual(self.call("activation-cancel-status", "--attempt", pending["id"])["state"], "resolved")

    def test_cancel_lost_grant_never_dispatches_and_requires_exact_exit(self):
        self.app = "hos"
        pending = self.start()
        real_controller = launcher.controller

        def controller(project, action, *argv):
            value = real_controller(project, action, *argv)
            if action == "activation-cancel-reserve":
                self.assertTrue(value["granted"])
                raise RuntimeError("fixture lost the committed cancellation grant")
            return value

        reconcile = ("reconcile", "--attempt", pending["id"])
        with patch.object(launcher, "controller", side_effect=controller):
            self.assertIn("lost the committed cancellation grant", self.command(*reconcile, "--cancel", status=1))
        self.assertEqual(self.command(*reconcile, "--cancel")["state"], "needs_reconciliation")
        self.assertFalse(any(row[0] == "terminal.kill" for row in self.cancel_calls))
        created = self.candidate["created_ms"]
        self.finish("holder_lost")
        self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
        self.candidate["reason"] = "exited"
        self.cancel_row_changes = {"created_ms": created + 1}
        self.assertEqual(self.command(*reconcile)["state"], "needs_reconciliation")
        self.assertEqual(self.call("owner")["state"], "activation_pending")
        self.cancel_row_changes = {}
        self.assertEqual(self.command(*reconcile)["state"], "rolled_back")
        self.assertFalse(any(row[0] == "terminal.kill" for row in self.cancel_calls))

    def test_native_address_conflict_fences_both_without_killing(self):
        self.wrong_get = True
        result = self.start()
        self.assertEqual(result["state"], "needs_reconciliation")
        self.assertIsNone(result["terminal"])
        self.assertEqual(self.call("owner")["state"], "activation_pending")
        self.assertNotIn("kill", [call[0] for call in self.calls])

    def test_assignment_terminal_conflict_stays_fenced(self):
        self.wrong_record = True
        self.assertEqual(self.start()["state"], "needs_reconciliation")
        self.assertEqual(self.call("owner")["holder"], "codex:main")

    def test_ready_status_without_owned_agent_lock_keeps_both_fenced(self):
        self.wrong_slot = True
        self.assertEqual(self.start()["state"], "needs_reconciliation")
        self.assertEqual(self.call("owner")["state"], "activation_pending")

    def test_empty_inventory_after_lost_launch_rpc_is_ambiguous(self):
        self.run_invisible = True
        pending = self.start()
        self.assertEqual(pending["state"], "needs_reconciliation")
        self.assertEqual(self.command("reconcile", "--attempt", pending["id"])["state"], "needs_reconciliation")
        self.assertEqual(len(self.run_calls), 1)
