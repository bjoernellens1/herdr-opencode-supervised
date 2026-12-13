"""Exercise configured dashboard refresh without a Herdr service or accelerator."""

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
from types import SimpleNamespace
import unittest
from unittest.mock import create_autospec, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
FINGERPRINT = "e" * 64
CORE = "b" * 32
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
                       "inventory": self.inventory}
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

    def test_plan_receipt_requires_fresh_sample_and_exact_live_worker(self):
        state = self.root / "supervisor"
        state.mkdir(mode=0o700)
        git = ["git", "-C", str(self.root)]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-q", "--allow-empty", "-m", "Pinned plan"], check=True)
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
        receipt = state / "remote-dashboard-observation.json"
        with patch.dict(os.environ, HOS_SUPERVISOR_STATE_DIR=str(state)), patch.dict(namespace, {
            "authenticated_herdr_connection": lambda _: nullcontext((object(), 0)),
            "herdr_source_core": lambda *_: "a" * 32,
            "herdr_status_call": lambda _connection, method, *_args, **_kwargs: (
                self.inventory if method == "terminal.list" else self.fail(f"unexpected remote query: {method}")),
        }):
            self.invoke("--remote-dashboard")
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            sample = query(self.root.resolve(), "remote-work", "fixture")
            self.assertEqual(sample["memory_current_bytes"], 12 << 20)
            self.assertEqual(sample["address"], "peer/t2")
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
            record = json.loads(receipt.read_text())
            receipt.write_text(json.dumps({**record, "observed_unix_ms": record["observed_unix_ms"] - 30_000}))
            self.assertIsNone(query(self.root.resolve(), "remote-work", "fixture"))
