"""Shared-accelerator override (HOS_SHARE / --share): a worker can run alongside the accelerator's
current lease holder (e.g. hos chat) without taking the agent slot or the lease, reusing the running
model server instead of stopping/starting it. The lease holder keeps owning the server."""
import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import threading
import tempfile
import types
import unittest
import unittest.mock
from unittest.mock import patch

loader = importlib.machinery.SourceFileLoader("hos_share", str(Path(__file__).resolve().parents[1] / "scripts/hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)

class ShareBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("STATE", "CONFIG", "LOGS", "ASSIGNMENTS"):
            self.addCleanup(setattr, hos, name, getattr(hos, name))
        hos.STATE, hos.CONFIG, hos.LOGS = self.root / "locks", self.root, self.root / "logs"
        hos.ASSIGNMENTS = self.root / "assignments"
        patcher = patch.object(hos, "host_env", side_effect=lambda: {})
        patcher.start()
        self.addCleanup(patcher.stop)
        # hermetic: the operator's session env must not decide share mode or budgets inside a test
        envp = patch.dict(os.environ)
        envp.start()
        self.addCleanup(envp.stop)
        for key in ("HOS_SHARE", "HOS_SHARE_SESSION_GIB", "HOS_EXPERIMENT_DRAIN_SECS"):
            os.environ.pop(key, None)

    def worktree(self):
        (self.root / ".git").write_text("gitdir: fake")
        task = self.root / "task.md"
        task.write_text("bounded task")
        return task

    def _live(self, name, backend="gpu"):
        """A registry entry for this very process: alive by pid+start, like a real shared worker."""
        rec = {"name": name, "backend": backend, "pid": os.getpid(), "start": hos.proc_start(os.getpid()),
               "model": "worker", "created": 0.0}
        hos.STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        (hos.STATE / f"shared-{name}.json").write_text(json.dumps(rec))
        return rec

class ShareMode(ShareBase):
    def test_shared_worker_runs_while_accelerator_is_fully_held(self):
        with contextlib.ExitStack() as owner:
            hos.acquire(owner, ["gpu", "agent-gpu"])  # e.g. hos chat holds lease + slot
            self.assertEqual(hos.lease_status("gpu"), "held")
            with patch.dict(os.environ, {"HOS_SHARE": "gpu"}):
                backend, fds = hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")
            self.assertEqual((backend, fds), ("gpu", []))  # no slot, no lease: runs alongside the owner
            with self.assertRaises(hos.Busy):  # without the opt-in it is still exclusive
                hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")
            self.assertEqual(hos.lease_status("gpu"), "held")  # the shared worker disturbed nothing

    def test_share_is_scoped_to_its_backend(self):
        with contextlib.ExitStack() as owner:
            hos.acquire(owner, ["gpu", "agent-gpu"])
            with patch.dict(os.environ, {"HOS_SHARE": "npu"}):
                with self.assertRaises(hos.Busy):  # sharing npu does not unlock gpu
                    hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")
            with patch.dict(os.environ, {"HOS_SHARE": "all"}):
                self.assertEqual(hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")[1], [])

    def test_auto_preferred_backend_is_shared_first(self):
        with contextlib.ExitStack() as owner:
            hos.acquire(owner, ["npu", "agent-npu"])
            with patch.dict(os.environ, {"HOS_SHARE": "all"}):
                backend, fds = hos.worker_locks(contextlib.ExitStack(), "auto", "triage")  # triage is NPU-eligible
            self.assertEqual((backend, fds), ("npu", []))  # auto resolves to npu and shares it

    def test_invalid_share_value(self):
        with patch.dict(os.environ, {"HOS_SHARE": "maybe"}):
            with self.assertRaises(ValueError):
                hos.worker_locks(contextlib.ExitStack(), "gpu", "implementer")

class ManagedGpuWarmup(ShareBase):
    def test_gateway_warms_cold_and_exited_owned_service_only(self):
        cases = (
            (False, False, "free", True),
            (True, False, "held", True),
            (True, True, "held", False),
            (False, False, "held", None),
            (False, True, "free", None),
        )
        for held, listening, lease, warm in cases:
            with (
                self.subTest(held=held, listening=listening, lease=lease),
                patch.object(hos, "managed_gpu_model"),
                patch.object(hos, "ensure_gateway"),
                patch.object(hos, "managed_gpu_status", return_value={"held": held}),
                patch.object(hos, "port_open", return_value=listening),
                patch.object(hos, "preempt_requested", return_value=False),
                patch.object(hos, "lease_status", return_value=lease),
                patch.object(hos, "verify_managed_gpu") as verify,
                patch.object(hos.http.client, "HTTPConnection") as connect,
            ):
                connection = connect.return_value
                connection.getresponse.return_value.status = 200
                if warm is None:
                    with self.assertRaises(hos.Busy):
                        hos.warm_managed_gpu()
                    verify.assert_not_called()
                else:
                    hos.warm_managed_gpu()
                    verify.assert_called_once_with()
                if warm:
                    connect.assert_called_once_with("127.0.0.1", hos.GATEWAY_PORTS["gpu"], timeout=310)
                    connection.request.assert_called_once_with("GET", "/ready")
                else:
                    connect.assert_not_called()


class SharedWorker(ShareBase):
    def _args(self, task):
        return argparse.Namespace(worktree=str(self.root), task=str(task), backend="gpu", role="implementer",
                                  timeout=10, opencode=None, npu_profile=None)

    def test_shared_worker_reuses_server_and_never_stops_it(self):
        task = self.worktree()
        events = []
        ctl_calls = []
        ctl_active = types.SimpleNamespace(stdout="active\n")
        def run(argv, **kw):
            events.append("run")
            self.assertFalse(kw["fds"])  # the shared worker holds no lease fds
            cfg = json.loads(kw["env"]["OPENCODE_CONFIG_CONTENT"])
            self.assertIn("18090", cfg["providers"]["hos-gpu"]["settings"]["baseURL"])  # routed through the gateway
            Path(kw["stdout"].name).write_text("")
            return 0
        def fake_ctl(*args, **kw):
            ctl_calls.append(args[0])
            return ctl_active
        with contextlib.ExitStack() as owner, \
             patch.object(hos, "git", return_value=str(self.root)), \
             patch.object(hos, "require_opencode_v2", return_value="2.5.0"), \
             patch.object(hos, "require_local_gpu_model"), \
             patch.object(hos, "stop", side_effect=lambda b: events.append("stop")), \
             patch.object(hos, "assert_off"), \
             patch.object(hos, "ctl", side_effect=fake_ctl), \
             patch.object(hos, "port_open", return_value=True), \
             patch.object(hos, "ready", side_effect=lambda *a: events.append("ready")), \
             patch.object(hos, "check_memory", side_effect=lambda *a: events.append("check_memory")), \
             patch.object(hos, "ensure_gateway"), \
             patch.object(hos, "mem_available_gib", return_value=64.0), \
             patch.object(hos, "run_child", side_effect=run), \
             patch.dict(os.environ, {"HOS_SHARE": "gpu"}):
            hos.acquire(owner, ["gpu", "agent-gpu"])  # the owner (chat) keeps lease + slot for the whole turn
            self.assertEqual(hos.worker(self._args(task)), 0)
            self.assertEqual(hos.lease_status("gpu"), "held")  # ownership never moved to the worker
            self.assertEqual(list(hos.STATE.glob("shared-*.json")), [])  # registry entry removed on exit
        self.assertEqual(events, ["ready", "run"])  # no stop, no check_memory, no second ready
        self.assertNotIn("start", ctl_calls)  # the shared worker never starts the server

    def test_shared_worker_failure_before_opening_log_releases_registration(self):
        task = self.worktree()
        with patch.object(hos, "git", return_value=str(self.root)), \
             patch.object(hos, "require_opencode_v2", return_value="2.5.0"), \
             patch.object(hos, "require_shared_server"), patch.object(hos, "require_shared_owner"), \
             patch.object(hos, "ensure_gateway"), patch.object(hos, "mem_available_gib", return_value=64.0), \
             patch.object(hos, "require_local_gpu_model", side_effect=RuntimeError("weights unavailable")), \
             patch.object(hos, "stop") as stop, patch.dict(os.environ, {"HOS_SHARE": "gpu"}):
            with self.assertRaisesRegex(RuntimeError, "weights unavailable"):
                hos.worker(self._args(task))
            stop.assert_not_called()
        self.assertEqual(hos.shared_registry(), [])

    def test_shared_worker_fails_when_server_not_running(self):
        task = self.worktree()
        ctl_inactive = types.SimpleNamespace(stdout="inactive\n")
        with patch.object(hos, "git", return_value=str(self.root)), \
             patch.object(hos, "require_opencode_v2", return_value="2.5.0"), \
             patch.object(hos, "ctl", return_value=ctl_inactive), \
             patch.object(hos, "port_open", return_value=False), \
             patch.object(hos, "run_child") as run, \
             patch.dict(os.environ, {"HOS_SHARE": "gpu"}):
            with self.assertRaisesRegex(RuntimeError, "HOS_SHARE"):
                hos.worker(self._args(task))
            run.assert_not_called()

class SharedRegistry(ShareBase):
    def _args(self, task):
        return argparse.Namespace(worktree=str(self.root), task=str(task), backend="gpu", role="implementer",
                                  timeout=10, opencode=None, npu_profile=None)

    def test_attach_registers_accounting_and_gateway(self):
        with patch.object(hos, "require_shared_owner"), patch.object(hos, "mem_available_gib", return_value=64.0), \
             patch.object(hos, "ensure_gateway") as eg:
            identity = hos.shared_attach("gpu", argparse.Namespace(name="w1", log=None), "worker")
        self.assertEqual(identity, "w1")
        eg.assert_called_once_with("gpu")  # shared workers route through the gateway
        self.assertEqual(hos.shared_names("gpu"), ["w1"])
        self.assertTrue(hos.shared_active("gpu"))
        self.assertEqual(hos.shared_names("npu"), [])  # scoped to its backend
        rec = json.loads((hos.STATE / "shared-w1.json").read_text())
        self.assertEqual((rec["pid"], rec["backend"], rec["model"]), (os.getpid(), "gpu", "worker"))
        hos.shared_unregister("w1")
        self.assertFalse(hos.shared_active("gpu"))

    def test_failed_opencode_attempt_cannot_change_same_name_replacement(self):
        args = argparse.Namespace(name="worker", log=None)
        old, fresh = "a" * 32, "b" * 32
        gateway, replacement = "c" * 32, "d" * 32
        with (patch.object(hos, "require_shared_owner"), patch.object(hos, "ensure_gateway"),
              patch.object(hos, "mem_available_gib", return_value=64.0)):
            name = hos.shared_attach("gpu", args, "worker", opencode_token=old)
            self.assertFalse(hos.shared_opencode_attempt(name, old, gateway_epoch=gateway))
            self.assertIsNone(hos.shared_registry()[0]["opencode"]["gateway_epoch"])
            self.assertFalse(hos.shared_opencode_attempt(name, old, gateway_epoch=gateway, bind_gateway=True))
            self.assertTrue(hos.shared_opencode_attempt(name, old, gateway_epoch=replacement, bind_gateway=True))
            self.assertFalse(hos.shared_opencode_attempt(name, old, gateway_epoch=gateway))
            self.assertEqual(hos.shared_registry()[0]["opencode"]["gateway_epoch"], gateway)
            self.assertTrue(hos.shared_opencode_attempt(name, old, gateway_epoch=gateway, mark_failed=True))
            self.assertTrue(hos.shared_opencode_attempt(name, old, gateway_epoch=gateway))

            hos.shared_unregister(name, opencode_token=old)
            self.assertEqual(hos.shared_attach("gpu", args, "worker", opencode_token=fresh), name)
            with self.assertRaisesRegex(RuntimeError, "no longer live"):
                hos.shared_opencode_attempt(name, old, gateway_epoch=replacement)
            self.assertFalse(hos.shared_opencode_attempt(name, old, gateway_epoch=gateway, mark_failed=True))
            hos.shared_unregister(name, opencode_token=old)
            self.assertFalse(hos.shared_opencode_attempt(name, fresh, gateway_epoch=replacement, bind_gateway=True))
            self.assertEqual(hos.shared_registry()[0]["opencode"]["gateway_epoch"], replacement)

    def test_legacy_opencode_attempt_cannot_bind_to_a_replacement_gateway(self):
        args = argparse.Namespace(name="legacy-worker", log=None)
        token, gateway = "a" * 32, "b" * 32
        with (patch.object(hos, "require_shared_owner"), patch.object(hos, "ensure_gateway"),
              patch.object(hos, "mem_available_gib", return_value=64.0)):
            name = hos.shared_attach("gpu", args, "worker", opencode_token=token)
        record = hos.shared_registry()[0]
        del record["opencode"]["gateway_epoch"]
        hos.write_shared_registration(record)
        self.assertTrue(hos.shared_opencode_attempt(name, token, gateway_epoch=gateway, bind_gateway=True))
        self.assertEqual(hos.shared_registry()[0]["opencode"], record["opencode"])

    def test_attach_memory_admission_and_session_knob(self):
        args = argparse.Namespace(name="w1", log=None)
        with patch.object(hos, "require_shared_owner"), patch.object(hos, "mem_available_gib", return_value=4.0), patch.object(hos, "ensure_gateway") as eg:
            with self.assertRaisesRegex(RuntimeError, "Memory admission refused for shared session"):
                hos.shared_attach("gpu", args, "worker")
        eg.assert_not_called()  # refused before touching the gateway
        self.assertEqual(hos.shared_registry(), [])
        # default session budget is 2 GiB (floor 16): 20 GiB free admits it ...
        with patch.object(hos, "require_shared_owner"), patch.object(hos, "mem_available_gib", return_value=20.0), patch.object(hos, "ensure_gateway"):
            hos.shared_attach("gpu", args, "worker")
        hos.shared_unregister("w1")
        # ... but a large HOS_SHARE_SESSION_GIB is still refused against the same memory
        with patch.object(hos, "require_shared_owner"), patch.object(hos, "mem_available_gib", return_value=20.0), patch.object(hos, "ensure_gateway"), \
             patch.dict(os.environ, {"HOS_SHARE_SESSION_GIB": "64"}):
            with self.assertRaises(RuntimeError):
                hos.shared_attach("gpu", args, "worker")
        self.assertEqual(hos.shared_registry(), [])

    def test_attach_gateway_failure_leaves_no_entry(self):
        with patch.object(hos, "require_shared_owner"), patch.object(hos, "mem_available_gib", return_value=64.0), \
             patch.object(hos, "ensure_gateway", side_effect=RuntimeError("hos-gateway is not running")):
            with self.assertRaisesRegex(RuntimeError, "hos-gateway"):
                hos.shared_attach("gpu", argparse.Namespace(name="w1", log=None), "worker")
        self.assertEqual(hos.shared_registry(), [])

    def test_identity_falls_back_to_log_stem_then_uuid(self):
        with patch.object(hos, "require_shared_owner"), patch.object(hos, "mem_available_gib", return_value=64.0), patch.object(hos, "ensure_gateway"):
            self.assertEqual(hos.shared_attach("gpu", argparse.Namespace(name=None, log="/var/log/hos/y.log"), "worker"), "y")
            identity = hos.shared_attach("gpu", argparse.Namespace(name=None, log=None), "worker")
        self.assertRegex(identity, r"^[0-9a-f]{12}$")
        hos.shared_unregister(identity)

    def test_attach_requires_live_owner_and_respects_reservation(self):
        args = argparse.Namespace(name="w1")
        with contextlib.ExitStack() as owner, patch.object(hos, "mem_available_gib", return_value=64.0), \
             patch.object(hos, "ensure_gateway") as gateway:
            with self.assertRaisesRegex(RuntimeError, "no current lease holder"):
                hos.shared_attach("gpu", args, "worker")
            hos.acquire(owner, ["gpu", hos.experiment_lock("gpu")])
            with self.assertRaisesRegex(hos.Busy, "reserved for an experiment"):
                hos.shared_attach("gpu", args, "worker")
        gateway.assert_not_called()
        self.assertEqual(hos.shared_registry(), [])

    def test_attach_rechecks_owner_after_gateway_start(self):
        args = argparse.Namespace(name="w1")
        with patch.object(hos, "mem_available_gib", return_value=64.0), patch.object(hos, "ensure_gateway"), \
             patch.object(hos, "require_shared_owner", side_effect=[None, RuntimeError("owner exited")]):
            with self.assertRaisesRegex(RuntimeError, "owner exited"):
                hos.shared_attach("gpu", args, "worker")
        self.assertEqual(hos.shared_registry(), [])

    def test_parallel_attach_reserves_both_lanes_before_next_memory_check(self):
        entering, finish = threading.Event(), threading.Event()
        outcomes = []
        first, next_worker = (argparse.Namespace(name=name) for name in ("first", "next"))

        def ensure(_):
            entering.set()
            if not finish.wait(5):
                raise RuntimeError("test did not release first attach")

        def attach_first():
            try:
                outcomes.append(hos.shared_attach("gpu", first, "worker"))
            except BaseException as exc:
                outcomes.append(exc)

        with patch.object(hos, "mem_available_gib", return_value=19.0), \
             patch.object(hos, "require_shared_owner"), patch.object(hos, "ensure_gateway", side_effect=ensure):
            first_thread = threading.Thread(target=attach_first, daemon=True)
            first_thread.start()
            try:
                self.assertTrue(entering.wait(5))
                with self.assertRaises(hos.Busy):
                    hos.shared_attach("npu", next_worker, "quality")
            finally:
                finish.set()
                first_thread.join(5)
            self.assertFalse(first_thread.is_alive())
            self.assertEqual(outcomes, ["first"])
            with self.assertRaisesRegex(RuntimeError, "shared reservations 2.0 GiB"):
                hos.shared_attach("npu", next_worker, "quality")
            hos.shared_unregister("first")
            self.assertEqual(hos.shared_attach("npu", next_worker, "quality"), "next")

    def test_same_identity_cannot_replace_a_live_registration(self):
        rec = self._live("first")
        path = hos.STATE / "shared-first.json"
        with self.assertRaisesRegex(hos.Busy, "already registered"):
            hos.shared_attach("npu", argparse.Namespace(name="first"), "quality")
        self.assertEqual(json.loads(path.read_text()), rec)

    def test_new_model_admission_counts_live_shared_reservations(self):
        self._live("gpu-sharer")
        with patch.object(hos, "mem_available_gib", return_value=24.0):
            with self.assertRaisesRegex(RuntimeError, "shared reservations 2.0 GiB"):
                hos.check_memory("light", {})
            hos.shared_unregister("gpu-sharer")
            hos.check_memory("light", {})

    def test_invalid_budget_refuses_before_contacting_the_gateway(self):
        for budget in ("nan", "inf", "-2", "bad"):
            with self.subTest(budget=budget), patch.dict(os.environ, {"HOS_SHARE_SESSION_GIB": budget}), \
                 patch.object(hos, "ensure_gateway") as gateway:
                with self.assertRaisesRegex(ValueError, "nonnegative finite"):
                    hos.shared_attach("gpu", argparse.Namespace(name="w1"), "worker")
                gateway.assert_not_called()
        self.assertEqual(hos.shared_registry(), [])

    def test_preallocated_shared_slot_can_have_zero_incremental_reservation(self):
        with patch.dict(os.environ, {"HOS_SHARE_SESSION_GIB": "0"}), \
             patch.object(hos, "mem_available_gib", return_value=16.0), \
             patch.object(hos, "require_shared_owner"), patch.object(hos, "ensure_gateway"):
            hos.shared_attach("gpu", argparse.Namespace(name="w1"), "worker")
        self.assertEqual(hos.shared_registry()[0]["reservation_gib"], 0.0)

    def test_stale_entries_are_pruned_by_pid_liveness(self):
        self._live("live")
        hos.STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        (hos.STATE / "shared-dead.json").write_text(json.dumps(
            {"name": "dead", "backend": "gpu", "pid": 999999, "start": "1", "model": "worker", "created": 0.0}))
        self.assertEqual(hos.shared_names("gpu"), ["live"])
        self.assertFalse((hos.STATE / "shared-dead.json").exists())  # a dead owner cannot wedge the lane

    def test_guard_refuses_exclusive_start_while_shared_workers_active(self):
        self._live("w1")
        with self.assertRaisesRegex(RuntimeError, r"shared workers active on gpu: w1; exclusive start refused"):
            hos.guard_exclusive_start("gpu")
        hos.guard_exclusive_start("npu")  # another lane is unaffected
        hos.shared_unregister("w1")
        hos.guard_exclusive_start("gpu")

    def test_exclusive_worker_refused_while_shared_worker_active(self):
        task = self.worktree()
        self._live("w1")
        events = []
        with patch.object(hos, "git", return_value=str(self.root)), \
             patch.object(hos, "require_opencode_v2", return_value="2.5.0"), \
             patch.object(hos, "stop", side_effect=lambda b: events.append("stop")), \
             patch.object(hos, "run_child") as run, \
             patch.dict(os.environ):
            os.environ.pop("HOS_SHARE", None)
            with self.assertRaisesRegex(RuntimeError, "exclusive start refused"):
                hos.worker(self._args(task))
        self.assertEqual(events, [])  # the running server was never stopped
        run.assert_not_called()

    def test_release_after_cancel_leaves_shared_model_alone(self):
        self._live("w1")
        with patch.object(hos, "stop") as stop:
            self.assertEqual(hos.release_after_cancel({"backend": "gpu"}), "shared workers active; model left alone")
        stop.assert_not_called()

    def test_release_after_cancel_stops_when_lane_is_free_of_shared_workers(self):
        with patch.object(hos, "stop") as stop:
            self.assertEqual(hos.release_after_cancel({"backend": "gpu"}), "model stopped, lease free")
        stop.assert_called_once_with("gpu")

class ExperimentDrain(ShareBase):
    def test_unreachable_gateway_with_registered_shared_workers_refuses(self):
        self._live("w1")
        with patch.object(hos, "gateway_passthrough", return_value=None), patch.object(hos.time, "sleep") as sl:
            with self.assertRaisesRegex(RuntimeError, r"gateway status unknown and shared workers still registered.*w1"):
                hos.wait_passthrough_drain("gpu", 300)
        sl.assert_not_called()  # fail closed at once, no waiting out the deadline

    def test_unreachable_gateway_without_shared_workers_requires_unloaded_backend(self):
        with patch.object(hos, "gateway_passthrough", return_value=None), patch.object(hos, "assert_off") as off:
            hos.wait_passthrough_drain("gpu", 300)
            off.assert_called_once_with("gpu")
            off.side_effect = RuntimeError("still listening")
            with self.assertRaisesRegex(RuntimeError, "gateway status unknown and gpu unload unverified"):
                hos.wait_passthrough_drain("gpu", 300)

    def test_reachable_gateway_with_zero_active_proceeds(self):
        self._live("w1")
        with patch.object(hos, "gateway_passthrough", return_value=0):
            hos.wait_passthrough_drain("gpu", 300)

    def test_experiment_refuses_and_cleans_flags_when_state_unknown(self):
        self._live("w1")
        with patch.object(hos, "gateway_passthrough", return_value=None), \
             patch.object(hos, "stop") as stop, patch.object(hos, "run_child") as run:
            with self.assertRaisesRegex(RuntimeError, "refusing to unload"):
                hos.experiment(argparse.Namespace(command=["--", "true"], allow_npu=False, exclusive=False))
        stop.assert_not_called(); run.assert_not_called()
        self.assertEqual(list(hos.STATE.glob("preempt-*")), [])

    def test_gateway_passthrough_returns_none_on_error_and_zero_when_idle(self):
        with patch.object(hos.urllib.request, "build_opener", side_effect=OSError("down")):
            self.assertIsNone(hos.gateway_passthrough("gpu"))
        opener = unittest.mock.MagicMock()
        cases = (
            ({"backend": "gpu", "passthrough_active": 0}, 0),
            ({"backend": "gpu", "passthrough_active": 2}, 2),
            ({"backend": "npu", "passthrough_active": 0}, None),
            ({"backend": "gpu"}, None),
            ({"passthrough_active": 0}, None),
            ({"backend": "gpu", "passthrough_active": -1}, None),
            ({"backend": "gpu", "passthrough_active": False}, None),
            ({"backend": "gpu", "passthrough_active": "0"}, None),
            ({"backend": "gpu", "passthrough_active": 0.0}, None),
            ({"backend": "gpu", "passthrough_active": None}, None),
            ([], None), ("idle", None), (None, None),
        )
        with patch.object(hos.urllib.request, "build_opener", return_value=opener):
            for value, expected in cases:
                with self.subTest(value=value):
                    opener.open.return_value.__enter__.return_value = io.StringIO(json.dumps(value))
                    self.assertIs(hos.gateway_passthrough("gpu"), expected)

class PreemptFlag(ShareBase):
    def test_flag_owned_by_live_process_is_requested(self):
        hos.STATE.mkdir(parents=True, exist_ok=True)
        hos.preempt_flag("gpu").write_text(str(os.getpid()))
        self.assertTrue(hos.preempt_requested("gpu"))

    def test_flag_of_dead_owner_is_ignored_without_deleting_it(self):
        hos.STATE.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen(["true"]); proc.wait()
        hos.preempt_flag("gpu").write_text(str(proc.pid))
        self.assertFalse(hos.preempt_requested("gpu"))
        self.assertTrue(hos.preempt_flag("gpu").exists())

    def test_empty_flag_is_live_and_missing_flag_is_not(self):
        hos.STATE.mkdir(parents=True, exist_ok=True)
        self.assertFalse(hos.preempt_requested("gpu"))
        hos.preempt_flag("gpu").touch()
        self.assertTrue(hos.preempt_requested("gpu"))

    def test_drain_raises_when_requests_stay_active(self):
        with patch.object(hos, "gateway_passthrough", return_value=2):
            with self.assertRaisesRegex(RuntimeError,
                                       r"experiment: shared requests still active after 0s; refusing to unload"):
                hos.wait_passthrough_drain("gpu", 0)

    def test_drain_polls_until_nothing_is_in_flight(self):
        counts = iter([1, 1, 0])
        with patch.object(hos, "gateway_passthrough", side_effect=lambda *a, **k: next(counts)), \
             patch.object(hos.time, "sleep"):
            hos.wait_passthrough_drain("gpu", 300)

    def test_experiment_drains_each_lane_before_stopping_it(self):
        events = []
        with patch.object(hos, "stop", side_effect=lambda b: events.append("stop-" + b)), \
             patch.object(hos, "run_child", side_effect=lambda *a, **k: events.append("run") or 0), \
             patch.object(hos, "wait_passthrough_drain", side_effect=lambda b, t: events.append(("drain", b, t))):
            self.assertEqual(hos.experiment(argparse.Namespace(command=["--", "true"], allow_npu=False,
                                                               exclusive=True)), 0)
        self.assertEqual(events, [("drain", "gpu", 300), "stop-gpu", ("drain", "npu", 300), "stop-npu", "run"])
        events.clear()
        with patch.dict(os.environ, {"HOS_EXPERIMENT_DRAIN_SECS": "7"}), \
             patch.object(hos, "stop"), patch.object(hos, "run_child", return_value=0), \
             patch.object(hos, "wait_passthrough_drain", side_effect=lambda b, t: events.append(("drain", b, t))):
            self.assertEqual(hos.experiment(argparse.Namespace(command=["--", "true"], allow_npu=False,
                                                               exclusive=False)), 0)
        self.assertEqual(events, [("drain", "gpu", 7)])  # non-exclusive leaves the NPU to NPU workers
        self.assertEqual(list(hos.STATE.glob("preempt-*")), [])  # flags cleaned up

class StatusShared(ShareBase):
    def _status(self):
        hos.ASSIGNMENTS.mkdir(parents=True, exist_ok=True)
        with patch.object(hos, "ctl", return_value=types.SimpleNamespace(stdout="active\n")), \
             patch.object(hos, "mem_available_gib", return_value=70.0), \
             patch.object(hos, "offload_hint", return_value=[]):
            return "\n".join(hos.status_lines())

    def test_status_exposes_shared_workers_and_inflight(self):
        self._live("w1")
        with patch.object(hos, "gateway_passthrough", return_value=2) as gp:
            text = self._status()
        gp.assert_called_once_with("gpu")
        self.assertIn("gpu: server active, lease free, assignments: -, shared: w1 (2 in-flight)", text)
        self.assertIn("npu: server active, lease free, assignments: -", text)
        self.assertNotIn("npu: server active, lease free, assignments: -, shared", text)

    def test_status_reports_unknown_inflight_for_registered_workers(self):
        self._live("w1")
        with patch.object(hos, "gateway_passthrough", return_value=None):
            self.assertIn("shared: w1 (in-flight unknown)", self._status())

    def test_status_unchanged_without_shared_workers(self):
        with patch.object(hos, "gateway_passthrough") as gp:
            text = self._status()
        gp.assert_not_called()  # no shared entries: no probe, byte-identical lines
        self.assertIn("gpu: server active, lease free, assignments: -", text)
        self.assertNotIn("shared:", text)

class AssignShare(ShareBase):
    def test_assign_share_flag_is_recorded_and_lease_hold_exports_it(self):
        task = self.worktree()
        launched = []
        with patch.object(hos, "git", return_value=str(self.root)), \
             patch.object(hos, "launch", side_effect=launched.append):
            hos.assign(argparse.Namespace(role="implementer", worktree=str(self.root), task=str(task),
                                          name="share-test", backend="gpu", timeout=10, opencode=None,
                                          npu_profile=None, effort=None, share=True))
        self.assertTrue(launched[0]["share"])
        self.assertTrue(hos.load_record("share-test")["share"])
        seen = {}
        def fake_worker(ns, track):
            seen["share_env"] = os.environ.get("HOS_SHARE")
            seen["name"] = ns.name  # shared_attach names the registry entry after the assignment
            Path(hos.load_record("share-test")["log"]).write_text("")
            return 0
        old = os.environ.get("HOS_SHARE")
        self.addCleanup(lambda: os.environ.__setitem__("HOS_SHARE", old) if old is not None else os.environ.pop("HOS_SHARE", None))
        os.environ.pop("HOS_SHARE", None)
        with patch.object(hos, "worker", side_effect=fake_worker):
            self.assertEqual(hos.lease_hold(argparse.Namespace(name="share-test")), 0)
        self.assertEqual(seen["share_env"], "1")  # every turn of a shared assignment runs shared (steer included)
        self.assertEqual(seen["name"], "share-test")

if __name__ == "__main__":
    unittest.main()
