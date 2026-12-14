"""Exercise configured dashboard refresh without a Herdr service or accelerator."""

import base64
from contextlib import ExitStack, closing, nullcontext, redirect_stdout
import hashlib
from io import StringIO
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import create_autospec, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
FINGERPRINT = "e" * 64
CORE = "b" * 32
HOST_CORE = "c" * 32
HOST_MEMORY = "host memory 20.0 of 24.0 GiB available"
INVENTORY_ONLY = "remote: no configured Herdr peers"
UNAVAILABLE = "remote: configured worker sampling unavailable"


class RemoteDashboard(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.config = self.root / "worker.json"
        self.pin_path = self.root / "spawn.json"
        self.host_env = self.root / "host.env"
        self.host_env.write_text(f"HOS_DASH_REMOTE_WORKER={self.config}\n")
        self.settings = {"version": 1, "project": "project", "action_id": "spawn-one",
                         "spawn_pin": str(self.pin_path), "scope_fingerprint": FINGERPRINT}
        self.pin = {"source_core": "a" * 32, "peer": "peer", "core": CORE, "route": ["private", False, None],
                    "parent": "t1", "cwd": "/checkout", "name": "worker", "argv": ["/bin/true"]}
        self.pin_path.write_text(json.dumps(self.pin))
        self.pin_path.chmod(0o600)
        self.write_config(self.settings)

        self.main = runpy.run_path(str(SCRIPTS / "hos"))["main"]
        namespace = self.main.__globals__
        scoped = self.enterContext(ExitStack())
        scoped.enter_context(patch.dict(os.environ, {"HOS_HOST_ENV": str(self.host_env), "PATH": "/usr/bin:/bin"}, clear=True))
        scoped.enter_context(patch("os.umask"))
        scoped.enter_context(patch("signal.signal"))
        self.inventory = {"machines": [], "terminals": []}
        self.sample = {"peer": "peer", "core": CORE, "project": "project", "action": "spawn-one",
                       "address": "peer/t2", "scope_fingerprint": FINGERPRINT, "memory_current_bytes": 12 << 20,
                       "inventory": self.inventory, "observed_unix_ms": time.time_ns() // 1_000_000}
        self.expected_pin = namespace["read_remote_spawn_pin"](self.pin_path)
        assignments = self.root / "assignments"
        assignments.mkdir()
        scoped.enter_context(patch.dict(namespace, ASSIGNMENTS=assignments, ctl=lambda *_, **__: SimpleNamespace(stdout="inactive"),
                                       port_open=lambda _: False, lease_status=lambda _: "free",
                                       shared_names=lambda _: [], mem_available_gib=lambda: 32))
        scoped.enter_context(patch.dict(namespace, herdr_status_snapshot=lambda: self.inventory))
        self.probe = create_autospec(namespace["remote_worker_memory_snapshot"], return_value=self.sample)
        scoped.enter_context(patch.dict(namespace, remote_worker_memory_snapshot=self.probe))

    def write_config(self, value):
        self.config.write_text(json.dumps(value))
        self.config.chmod(0o600)

    def invoke(self, *arguments):
        output = StringIO()
        with patch.object(sys, "argv", ["hos", "status", *arguments]), redirect_stdout(output):
            self.assertEqual(self.main(), 0)
        return output.getvalue()

    def test_inventory_remains_sample_free_when_unset_or_using_plain_status(self):
        self.assertIn(INVENTORY_ONLY, self.invoke())
        self.host_env.write_text("# no configured worker\n")
        with patch.dict(os.environ, {"HOS_DASH_REMOTE_WORKER": str(self.config)}):
            observed = self.invoke("--remote-dashboard")
        self.assertIn(INVENTORY_ONLY, observed)
        self.assertNotIn(UNAVAILABLE, observed)
        self.probe.assert_not_called()

    def test_reads_isolated_configuration_and_only_samples_the_selected_worker(self):
        observed = self.invoke("--remote-dashboard")
        self.probe.assert_called_once_with("project", "spawn-one", *self.expected_pin, FINGERPRINT)
        self.assertIn("remote: peer/t2, worker scope memory 12.0 MiB", observed)
        self.assertNotIn(str(self.config), observed)
        self.assertNotIn(FINGERPRINT, observed)

    def test_invalid_configuration_reports_generic_unavailability_without_a_probe(self):
        cases = (
            ("relative spawn pin", {**self.settings, "spawn_pin": "relative"}),
            ("unsupported version", {**self.settings, "version": True}),
            ("invalid fingerprint", {**self.settings, "scope_fingerprint": "E" * 64}),
            ("extra field", {**self.settings, "extra": "private-value"}),
            ("too large", {**self.settings, "action_id": "a" * 4096}),
        )
        for label, payload in cases:
            with self.subTest(label):
                self.write_config(payload)
                observed = self.invoke("--remote-dashboard")
                self.assertIn(INVENTORY_ONLY, observed)
                self.assertIn(UNAVAILABLE, observed)
                self.assertNotIn(str(self.config), observed)
        self.config.write_text(json.dumps(self.settings)[:-1] + ', "version": 1}')
        self.assertIn(UNAVAILABLE, self.invoke("--remote-dashboard"))
        self.write_config(self.settings)
        self.config.chmod(0o644)
        self.assertIn(UNAVAILABLE, self.invoke("--remote-dashboard"))
        moved = self.root / "other.json"
        self.config.rename(moved)
        moved.chmod(0o600)
        self.config.symlink_to(moved)
        self.assertIn(UNAVAILABLE, self.invoke("--remote-dashboard"))
        self.probe.assert_not_called()

    def test_changed_configuration_withholds_the_in_flight_sample(self):
        def reconfigure(*_):
            self.write_config({**self.settings, "action_id": "spawn-two"})
            return self.sample

        self.probe.side_effect = reconfigure
        observed = self.invoke("--remote-dashboard")
        self.probe.assert_called_once_with("project", "spawn-one", *self.expected_pin, FINGERPRINT)
        self.assertIn(INVENTORY_ONLY, observed)
        self.assertIn(UNAVAILABLE, observed)
        self.assertNotIn("12.0 MiB", observed)

    def test_removed_setting_withholds_a_sample_even_after_formatting(self):
        namespace = self.main.__globals__
        render = namespace["remote_status_lines"]

        def remove_after_render(**options):
            lines = render(**options)
            if options.get("remote_worker_memory") is not None:
                self.config.unlink()
                self.host_env.write_text("")
            return lines

        with patch.dict(namespace, remote_status_lines=remove_after_render):
            observed = self.invoke("--remote-dashboard")
        self.probe.assert_called_once()
        self.assertIn(INVENTORY_ONLY, observed)
        self.assertIn(UNAVAILABLE, observed)
        self.assertNotIn("12.0 MiB", observed)

    def configure_host_memory(self, *, keep_worker=False):
        self.host_pin_path = self.root / "host-pin.json"
        self.host_pin = {"source_core": "a" * 32, "peer": "host-peer", "core": HOST_CORE,
                         "route": ["host-private", True, None]}
        self.host_pin_path.write_text(json.dumps(self.host_pin))
        self.host_pin_path.chmod(0o600)
        config = f"HOS_DASH_REMOTE_WORKER={self.config}\n" if keep_worker else ""
        self.host_env.write_text(config + f"HOS_DASH_REMOTE_HOST={self.host_pin_path}\n")
        self.host_machine = {"name": "host-peer", "id": HOST_CORE, "state": "connected",
                             "target": "host-private", "via": True, "session": None}
        self.inventory["machines"].append(self.host_machine)
        self.requests = []
        self.native_source = self.host_pin["source_core"]

        def reply(_connection, method, params, _deadline, **_kwargs):
            self.requests.append(method)
            if method == "server.status":
                return {"core": {"id": self.native_source}}
            if method in ("machine.list", "terminal.list"):
                return self.inventory
            self.assertEqual(method, "machine.exec")
            self.assertEqual(params["on"], HOST_CORE)
            payload = {"version": 1, "nonce": params["argv"][-1], "observed_unix_ms": 42,
                       "total_memory_bytes": 24 << 30, "available_memory_bytes": 20 << 30}
            return {"code": 0, "signal": None, "timed_out": False, "truncated": False, "stderr": "",
                    "stdout": base64.b64encode(json.dumps(payload).encode()).decode()}

        self.enterContext(patch.dict(self.main.__globals__, {
            "authenticated_herdr_connection": lambda _: nullcontext((object(), 0)),
            "herdr_status_call": reply,
        }))

    def test_host_sampling_is_opt_in_to_the_existing_dashboard(self):
        self.configure_host_memory()
        self.assertNotIn(HOST_MEMORY, self.invoke())
        self.assertIsNone(json.loads(self.invoke("--remote-json"))["peers"][0]["resources"])
        self.assertEqual(self.requests, [])
        observed = self.invoke("--remote-dashboard")
        self.assertEqual(self.requests, ["server.status", "machine.list", "machine.exec", "terminal.list"])
        self.assertIn(f"host-peer ({HOST_CORE}) connected, worker inventory unavailable, {HOST_MEMORY}", observed)
        self.assertNotIn("host-private", observed)
        self.assertNotIn(str(self.host_pin_path), observed)
        self.host_env.write_text("")
        self.requests.clear()
        with patch.dict(os.environ, {"HOS_DASH_REMOTE_HOST": str(self.host_pin_path)}):
            self.assertNotIn(HOST_MEMORY, self.invoke("--remote-dashboard"))
        self.assertEqual(self.requests, [])
        self.probe.assert_not_called()

    def test_invalid_or_nonprivate_host_pin_never_samples(self):
        self.configure_host_memory()
        self.host_pin_path.chmod(0o644)
        self.assertIn("remote: configured host sampling unavailable", self.invoke("--remote-dashboard"))
        self.host_pin_path.chmod(0o600)
        original = self.root / "original.json"
        self.host_pin_path.rename(original)
        self.host_pin_path.symlink_to(original)
        self.assertIn("remote: configured host sampling unavailable", self.invoke("--remote-dashboard"))
        self.host_pin_path.unlink()
        self.host_pin_path.write_text(json.dumps(self.host_pin)[:-1] + ', "peer": "other"}')
        self.host_pin_path.chmod(0o600)
        self.assertIn("remote: configured host sampling unavailable", self.invoke("--remote-dashboard"))
        self.host_env.write_text("HOS_DASH_REMOTE_HOST=relative.json\n")
        self.assertIn("remote: configured host sampling unavailable", self.invoke("--remote-dashboard"))
        self.assertEqual(self.requests, [])

    def test_host_samples_are_withheld_on_disconnect_route_move_or_core_replacement(self):
        self.configure_host_memory()
        for changes in ({"state": "unreachable"}, {"target": "moved"}, {"id": "d" * 32}, {}):
            with self.subTest(changes):
                self.inventory["machines"] = [{**self.host_machine, **changes}]
                self.native_source = self.host_pin["source_core"] if changes else "d" * 32
                self.requests.clear()
                observed = self.invoke("--remote-dashboard")
                self.assertIn("host memory unavailable", observed)
                self.assertNotIn(HOST_MEMORY, observed)
                self.assertNotIn("machine.exec", self.requests)
        self.inventory["machines"] = [self.host_machine]
        self.native_source = self.host_pin["source_core"]
        self.assertIn(HOST_MEMORY, self.invoke("--remote-dashboard"))

    def test_changed_host_selection_withholds_the_in_flight_sample_after_formatting(self):
        self.configure_host_memory()
        namespace = self.main.__globals__
        render = namespace["remote_status_lines"]

        def move_after_render(**options):
            lines = render(**options)
            if options.get("remote_memory") is not None:
                self.host_pin_path.write_text(json.dumps({**self.host_pin, "route": ["moved", True, None]}))
            return lines

        with patch.dict(namespace, remote_status_lines=move_after_render):
            observed = self.invoke("--remote-dashboard")
        self.assertIn("remote: configured host sampling unavailable", observed)
        self.assertNotIn(HOST_MEMORY, observed)

    def test_host_and_worker_readings_bind_independently_to_the_same_current_inventory(self):
        self.configure_host_memory(keep_worker=True)
        worker_machine = {"name": "peer", "id": CORE, "state": "connected", "target": "private",
                          "via": False, "session": None}
        self.inventory["machines"].append(worker_machine)
        worktree = hashlib.sha256(self.pin["cwd"].encode()).hexdigest()
        worker = {"address": "peer/t2", "state": "live", "pid": 42, "created_ms": 50, "parent": "t1",
                  "name": self.pin["name"], "cwd": self.pin["cwd"], "argv": self.pin["argv"],
                  "labels": {"hos-project": "project", "hos-action": "spawn-one", "hos-worktree": worktree}}
        self.inventory["terminals"] = [worker]
        self.sample.update(pid=42, created_ms=50)
        state = self.root / "supervisor"
        state.mkdir(mode=0o700)
        with closing(sqlite3.connect(state / "supervisor.db")) as db, db:
            db.execute("CREATE TABLE supervisor_actions (project, id, kind, state, target, reference, payload_sha256)")
            db.execute("INSERT INTO supervisor_actions VALUES (?, ?, 'spawn', 'applied', ?, ?, ?)",
                       ("project", "spawn-one", f"worktree:{CORE}:{worktree}", f"{CORE}:t2", self.expected_pin[1]))

        def after_host_probe(host_target, worker_pid):
            self.inventory["machines"] = [{**self.host_machine, "target": host_target}, worker_machine]
            self.inventory["terminals"] = [{**worker, "pid": worker_pid}]
            return self.sample

        with patch.dict(os.environ, HOS_SUPERVISOR_STATE_DIR=str(state)):
            observed = self.invoke("--remote-dashboard")
            self.assertIn(HOST_MEMORY, observed)
            self.assertIn("remote: peer/t2 worker (live, activity unavailable, HOS project project, worker scope memory 12.0 MiB)", observed)
            for target, pid, has_host, has_worker in (("moved", 42, False, True), ("host-private", 43, True, False)):
                with self.subTest(target=target, pid=pid):
                    self.inventory["machines"] = [self.host_machine, worker_machine]
                    self.inventory["terminals"] = [worker]
                    self.probe.side_effect = lambda *_: after_host_probe(target, pid)
                    observed = self.invoke("--remote-dashboard")
                    self.assertEqual(HOST_MEMORY in observed, has_host)
                    self.assertEqual("worker scope memory 12.0 MiB" in observed, has_worker)

            def remove_host_setting(*_):
                self.host_env.write_text(f"HOS_DASH_REMOTE_WORKER={self.config}\n")
                return self.sample

            self.inventory["machines"] = [self.host_machine, worker_machine]
            self.inventory["terminals"] = [worker]
            self.probe.side_effect = remove_host_setting
            observed = self.invoke("--remote-dashboard")
            self.assertIn("remote: configured host sampling unavailable", observed)
            self.assertNotIn(HOST_MEMORY, observed)
            self.assertIn("worker scope memory 12.0 MiB", observed)

    def test_plan_receipt_requires_fresh_sample_and_exact_live_worker(self):
        state = self.root / "supervisor"
        state.mkdir(mode=0o700)
        git = ["git", "-C", str(self.root)]
        subprocess.run([*git, "init", "-q"], check=True)
        (self.root / "PLAN.md").write_text("# Fixture\n\n- [~] Remote worker {#remote-work}\n  by: fixture\n")
        subprocess.run([*git, "add", "PLAN.md"], check=True)
        subprocess.run([*git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-q", "-m", "Pinned plan"], check=True)
        revision = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        self.write_config({**self.settings, "version": 2, "plan_repo": str(self.root.resolve()),
                           "plan_task": "remote-work", "plan_assignment": "fixture",
                           "plan_revision": revision})
        worktree = hashlib.sha256(self.pin["cwd"].encode()).hexdigest()
        with closing(sqlite3.connect(state / "supervisor.db")) as db, db:
            db.execute("CREATE TABLE supervisor_actions (project, id, kind, state, target, reference, payload_sha256)")
            db.execute("INSERT INTO supervisor_actions VALUES (?, ?, 'spawn', 'applied', ?, ?, ?)",
                       ("project", "spawn-one", f"worktree:{CORE}:{worktree}", f"{CORE}:t2", self.expected_pin[1]))
        self.inventory["machines"].append({"name": "peer", "id": CORE, "state": "connected",
                                           "target": "private", "via": False, "session": None})
        worker = {"address": "peer/t2", "state": "live", "pid": 42, "created_ms": 50, "parent": "t1",
                  "name": self.pin["name"], "cwd": self.pin["cwd"], "argv": self.pin["argv"],
                  "labels": {"hos-project": "project", "hos-action": "spawn-one", "hos-worktree": worktree}}
        self.inventory["terminals"].append(worker)
        self.sample.update(pid=42, created_ms=50)
        namespace = self.main.__globals__
        query = namespace["dashboard_worker_attribution"]
        exporter = runpy.run_path(str(SCRIPTS / "hos-plan-attribution"))["main"]
        receipt = state / "remote-dashboard-observation.json"
        sampled_ms = self.sample["observed_unix_ms"]
        now_ms = sampled_ms + 5_000

        def export(*, unavailable=False):
            stdout = StringIO()
            options = ["--repo", str(self.root), "--task", "remote-work", "--assignments-dir", str(self.root / "assignments")]
            with patch.object(runpy, "run_path", return_value=namespace) as load, redirect_stdout(stdout):
                if unavailable:
                    with patch("sys.stderr", new_callable=StringIO), self.assertRaises(SystemExit) as error:
                        exporter(options)
                    self.assertEqual(error.exception.code, 2)
                    self.assertEqual(stdout.getvalue(), "")
                else:
                    exporter(options)
                load.assert_called_once_with(str(SCRIPTS / "hos"))
            return None if unavailable else json.loads(stdout.getvalue())

        with patch.object(time, "time_ns", side_effect=lambda: now_ms * 1_000_000), \
                patch.dict(os.environ, HOS_SUPERVISOR_STATE_DIR=str(state)), patch.dict(namespace, {
            "authenticated_herdr_connection": lambda _: nullcontext((object(), 0)),
            "herdr_source_core": lambda *_: "a" * 32,
            "herdr_status_call": lambda _connection, method, *_args, **_kwargs: (
                self.inventory if method == "terminal.list" else self.fail(f"unexpected remote query: {method}")),
        }):
            self.assertIn("worker scope memory 12.0 MiB", self.invoke("--remote-dashboard"))
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(receipt.read_text())["observed_unix_ms"], sampled_ms)
            sample = query(self.root.resolve(), "remote-work", "fixture")
            self.assertEqual(sample["memory_current_bytes"], 12 << 20)
            self.assertEqual(sample["address"], "peer/t2")
            self.assertEqual(export()["remote_worker"], sample)
            self.assertIsNone(query(self.root.resolve(), "unrelated", "fixture"))
            unrelated = subprocess.check_output([*git, "-c", "user.name=Fixture", "-c",
                                                 "user.email=fixture@example.invalid", "commit-tree",
                                                 "HEAD^{tree}", "-m", "Unrelated plan"], text=True).strip()

            def switch_checkout(_connection, _method, *_args, **_kwargs):
                subprocess.run([*git, "update-ref", "HEAD", unrelated], check=True)
                return self.inventory

            with patch.dict(namespace, herdr_status_call=switch_checkout):
                self.assertIsNone(query(self.root.resolve(), "remote-work", "fixture"))
            subprocess.run([*git, "update-ref", "HEAD", revision], check=True)
            worker["pid"] = 43
            self.assertIsNone(query(self.root.resolve(), "remote-work", "fixture"))
            worker["pid"] = 42
            now_ms = sampled_ms + 19_999
            self.assertEqual(export()["remote_worker"], sample)
            now_ms = sampled_ms + 20_000
            export(unavailable=True)
            now_ms = sampled_ms - 1
            export(unavailable=True)

            def slow_dashboard(**options):
                nonlocal now_ms
                lines = render(**options)
                now_ms = sampled_ms + 20_000
                return lines

            render = namespace["remote_status_lines"]
            now_ms = sampled_ms + 10_000
            with patch.dict(namespace, remote_status_lines=slow_dashboard):
                view = self.invoke("--remote-dashboard")
            self.assertIn("remote: peer/t2", view)
            self.assertIn("worker scope memory unavailable", view)
            self.assertNotIn("worker scope memory 12.0 MiB", view)
            discarded = json.loads(receipt.read_text())
            self.assertIsNone(discarded["memory_current_bytes"])
            self.assertEqual(discarded["observed_unix_ms"], sampled_ms)
            export(unavailable=True)
