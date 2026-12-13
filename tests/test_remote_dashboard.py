"""Exercise configured dashboard refresh without a Herdr service or accelerator."""

from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import runpy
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

    def test_ordinary_shell_refresh_requests_the_dashboard_mode(self):
        log = self.root / "calls.jsonl"
        fake_hos = self.root / "hos"
        fake_hos.write_text(f"#!{sys.executable}\n"
                            "import json, sys\n"
                            f"with open({str(log)!r}, 'a') as log:\n"
                            "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                            "print('remote: fixture')\n")
        fake_hos.chmod(0o700)
        for name in ("hc", "id"):
            (self.root / name).symlink_to("/usr/bin/true")
        manual = ["--remote-memory", "peer", CORE]
        for arguments in ([], [], manual):
            result = subprocess.run([SCRIPTS / "hos-dash", *arguments], env={"PATH": f"{self.root}:/usr/bin:/bin"},
                                    capture_output=True, text=True, timeout=5, check=True)
            self.assertIn("remote: fixture", result.stdout)
        status = [row for line in log.read_text().splitlines() if (row := json.loads(line))[0] == "status"]
        self.assertEqual(status, [["status", "--remote-dashboard"], ["status", "--remote-dashboard"], ["status", *manual]])
