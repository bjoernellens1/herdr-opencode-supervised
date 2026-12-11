"""CPU-only launch fixtures with the actual SQLite activation controller."""
import contextlib
import fcntl
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

from test_supervisor import SupBase

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hos-activate"
loader = importlib.machinery.SourceFileLoader("hos_activate_test", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
launcher = importlib.util.module_from_spec(spec)
loader.exec_module(launcher)


class FakeBusy(Exception):
    pass


class NativeActivation(SupBase):
    project = "hos-test"

    def setUp(self):
        super().setUp()
        self.env["HOS_SUPERVISOR_AUTO_FAILOVER"] = "1"
        self.env.pop("HC_TERMINAL_ID", None)
        self.root = Path(self.tmp.name)
        self.calls = []
        self.candidate = None
        self.other = {"address": "t2", "name": "existing-worker", "state": "live", "labels": {}}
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
        self.core = "fixture-core"
        self.bootstrap_revision = "a" * 40
        self.agent_lock = self.root / "agent-gpu.lock"
        self.fd = self.agent_lock.open("wb")
        self.addCleanup(self.fd.close)
        self.record = self.root / "record.json"
        self.hos = SimpleNamespace(
            Busy=FakeBusy, STATE=self.root, NPU_PROFILES={"quality": "qwen"},
            host_env=lambda: {"HOS_FAILOVER_GPU_QUALIFIED": self.gpu_flag}, gpu_quantization=lambda _env: "q8",
            check_worktree=lambda _root: self.root, worktree_lock=lambda _locks, _root: None,
            git=lambda _root, *_args: self.bootstrap_revision,
            preempt_requested=lambda _backend: self.blocked,
            lease_status=lambda name: "held" if name == "agent-gpu" and self.lock_held else "free",
            port_open=lambda _backend: False, check_memory=lambda _profile, _env: None,
            require_local_gpu_model=lambda: None, record_path=lambda _name: self.record,
            proc_start=lambda _pid: "7" if self.child_alive else None,
        )
        self.call("init", "--holder", "codex:main")
        self.call("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "fixture")

    def call(self, *args):
        return self.sup_json("--project", self.project, *args)

    def native(self, *argv):
        self.calls.append(argv)
        command = argv[0]
        code = 0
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
        elif command == "run":
            name = argv[argv.index("--name") + 1]
            label = argv[argv.index("--label") + 1].split("=", 1)[1]
            child = list(argv[argv.index("--") + 1:])
            variables = dict(item.split("=", 1) for item in child if item.startswith("HOS_SUPERVISOR_") and "=" in item)
            self.assertEqual(variables["HOS_SUPERVISOR_ACTIVATION_ID"], label)
            self.assertEqual(variables["HOS_SUPERVISOR_POLICY"], self.env.get("HOS_SUPERVISOR_POLICY", "auto-failover"))
            legacy = "1" if "HOS_SUPERVISOR_POLICY" not in self.env else None
            self.assertEqual(variables.get("HOS_SUPERVISOR_AUTO_FAILOVER"), legacy)
            self.assertEqual(child[-1], str(self.root))
            self.assertIn("--exit-after-idle", child)
            if self.run_invisible:
                return subprocess.CompletedProcess(["hc", *argv], 1, "", "lost response")
            self.candidate = {"address": "t9", "name": name, "state": "live", "labels": {launcher.LABEL: label},
                              "argv": child, "cwd": str(self.root), "keep": False,
                              "pid": os.getpid() + int(self.wrong_slot),
                              "reported": True, "status": {"app": self.app, "state": "idle"}}
            record = {"name": name, "role": "local-supervisor", "worktree": str(self.root),
                      "interactive": True, "state": "running", "pid": 129, "start": "7", "backend": "gpu",
                      "supervisor": {"project": self.project, "holder": "local-supervisor",
                                     "generation": int(variables["HOS_SUPERVISOR_GEN"]),
                                     "attempt": label, "profile": "q8", "terminal": "t8" if self.wrong_record else "t9"}}
            self.record.write_text(json.dumps(record))
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.lock_held = True
            code = int(self.run_lost)
            payload = {"address": self.candidate["address"]}
        elif command == "get":
            self.assertEqual(argv[1], "t9")
            payload = dict(self.candidate, address="t8") if self.wrong_get else self.candidate
        elif command == "kill":
            self.assertEqual(argv[1], "t9")
            self.finish("killed")
            payload = self.candidate
        else:
            self.fail(f"unexpected native command {argv}")
        return subprocess.CompletedProcess(["hc", *argv], code, json.dumps(payload), "")

    def finish(self, reason="exited"):
        self.candidate.update(state="finished", reason=reason, pid=None)
        self.child_alive = False
        self.lock_held = False
        fcntl.flock(self.fd, fcntl.LOCK_UN)

    def command(self, *argv):
        with patch.dict(os.environ, self.env, clear=True), patch.object(launcher, "hc", self.native), \
                patch.object(launcher, "load_hos", return_value=self.hos), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(launcher.main(["--project", self.project, *argv, "--wait", "0"]), 0)
        return json.loads(out.getvalue())

    def start(self):
        return self.command("launch", "--source", "codex", "--cloud-holder", "codex:main", "--generation", "1",
                            "--local-holder", "local-supervisor", "--worktree", str(self.root))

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
        self.assertEqual([call[0] for call in self.calls].count("run"), 1)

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
        self.assertEqual([call[0] for call in self.calls].count("run"), 1)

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

    def test_explicit_local_first_reaches_native_launch_with_pin(self):
        self.env.update(HOS_SUPERVISOR_POLICY="local-first", HOS_SUPERVISOR_AUTO_FAILOVER="0")
        self.assertEqual(self.start()["state"], "active")
        self.assertEqual([call[0] for call in self.calls].count("run"), 1)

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
        self.assertEqual([call[0] for call in self.calls].count("run"), 1)

    def test_scoped_cancel_rolls_back_after_finished_and_released(self):
        self.app = "hos"
        pending = self.start()
        rolled_back = self.command("reconcile", "--attempt", pending["id"], "--cancel")
        self.assertEqual(rolled_back["state"], "rolled_back")
        self.assertEqual(self.call("owner")["generation"], 3)
        self.assertEqual(self.call("owner")["holder"], "codex:main")
        self.assertEqual([call for call in self.calls if call[0] == "kill"], [("kill", "t9", "--json")])
        self.assertEqual(self.other["state"], "live")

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
        self.assertEqual([call[0] for call in self.calls].count("run"), 1)
