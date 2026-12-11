"""Remote overview bounds and identity checks without a Herdr service or SSH."""

from contextlib import closing
import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
loader = importlib.machinery.SourceFileLoader("hos_remote_overview", str(SCRIPTS / "hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)
CORE = "a" * 32
WORKTREE = "/private/remote-worktree"
WORKTREE_SHA = hashlib.sha256(WORKTREE.encode()).hexdigest()


def machine(name="peer", state="connected"):
    return {"name": name, "id": CORE, "state": state, "target": "private-custom-command", "host": "private-hostname"}


def terminal(address, *, action="spawn-approved", cwd=WORKTREE):
    return {"address": address, "state": "live", "name": "worker", "cwd": cwd, "argv": ["private-command"],
            "status": {"state": "idle"}, "labels": {"hos-project": "private-project", "hos-action": action,
                                                    "hos-worktree": WORKTREE_SHA}}


class RemoteOverview(unittest.TestCase):
    def test_missing_native_socket_does_not_invoke_hc_or_autostart(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(hos.os.environ, {"HC_SOCKET": root + "/missing.sock"}), \
                patch.object(hos, "hc", side_effect=AssertionError("CLI must not start a core")):
            self.assertEqual(hos.remote_overview()["peer_inventory"], "unavailable")
            self.assertEqual(hos.remote_status_lines(), ["remote: Herdr peer inventory unavailable"])
            self.assertFalse(Path(root, "missing.sock").exists())

    def test_explicit_and_native_default_socket_paths(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(hos.os.environ, {
                "XDG_CONFIG_HOME": root, "XDG_RUNTIME_DIR": root, "HC_SESSION": "private"}, clear=True):
            path = Path(root)
            self.assertEqual(hos.herdr_status_socket(), path / "herdr-core/private.sock")
            config = path / "herdr-core/config.toml"
            config.parent.mkdir()
            config.write_text('socket = "/tmp/private-configured.sock"\n')
            self.assertEqual(hos.herdr_status_socket(), Path("/tmp/private-configured.sock"))
            with patch.dict(hos.os.environ, {"HC_SOCKET": "/tmp/private-override.sock"}):
                self.assertEqual(hos.herdr_status_socket(), Path("/tmp/private-override.sock"))

    def test_only_exact_applied_source_spawn_attests_observed_remote_worker(self):
        snapshot = {"machines": [machine(), machine("lost", "unreachable"), machine("empty")], "terminals": [
            terminal("t1"), terminal("peer/t1"), terminal("peer/t2", action="stale"),
            terminal("peer/t3", action="other-path", cwd="/private/other"), terminal("lost/t1"), terminal("unlisted/t1"),
        ]}
        with tempfile.TemporaryDirectory() as root, patch.dict(hos.os.environ, {"HOS_SUPERVISOR_STATE_DIR": root}):
            with closing(sqlite3.connect(Path(root) / "supervisor.db")) as db, db:
                db.execute("CREATE TABLE supervisor_actions(project, id, kind, state, target, reference)")
                db.executemany("INSERT INTO supervisor_actions VALUES(?,?,?,?,?,?)", [
                    ("private-project", "spawn-approved", "spawn", "applied", f"worktree:{CORE}:{WORKTREE_SHA}", f"{CORE}:t1"),
                    ("private-project", "stale", "spawn", "applied", f"worktree:{CORE}:{WORKTREE_SHA}", f"{'b' * 32}:t2"),
                    ("private-project", "other-path", "spawn", "applied", f"worktree:{CORE}:{WORKTREE_SHA}", f"{CORE}:t3"),
                ])
            with patch.object(hos, "herdr_status_snapshot", return_value=snapshot):
                overview = hos.remote_overview()
                lines = "\n".join(hos.remote_status_lines())
        self.assertEqual(overview["peer_inventory"], "observed")
        peers = {peer["name"]: peer for peer in overview["peers"]}
        self.assertEqual([w["address"] for w in peers["peer"]["workers"]], ["peer/t1", "peer/t2", "peer/t3"])
        self.assertEqual([w["managed"] for w in peers["peer"]["workers"]], [
            {"project": "private-project", "action": "spawn-approved"}, None, None,
        ])
        self.assertEqual(peers["peer"]["workers"][0]["activity"], "idle")
        for name, state in (("lost", "unreachable"), ("empty", "connected")):
            self.assertEqual(peers[name]["connection"], state)
            self.assertEqual(peers[name]["worker_inventory"], "unavailable")
            self.assertEqual(peers[name]["workers"], [])
            self.assertIn(f"{name} {state}, worker inventory unavailable, resources unavailable", lines)
        self.assertTrue(all(peer["resources"] is None for peer in peers.values()))
        self.assertNotRegex(lines + json.dumps(overview), r"private-(?:custom-command|hostname|command)|/private/")

    def test_invalid_peer_inventory_is_unavailable_and_valid_list_is_capped(self):
        duplicate = {"machines": [machine(), machine()], "terminals": []}
        with patch.object(hos, "herdr_status_snapshot", return_value=duplicate):
            self.assertEqual(hos.remote_overview()["peer_inventory"], "unavailable")
        snapshot = {"machines": [machine()], "terminals": [terminal(f"peer/t{i}") for i in range(1, 21)]}
        with patch.object(hos, "herdr_status_snapshot", return_value=snapshot), patch.object(hos, "remote_managed_actions"):
            peer, = hos.remote_overview()["peers"]
        self.assertEqual(len(peer["workers"]), 12)
        self.assertTrue(peer["workers_truncated"])

    def test_remote_same_name_cannot_replace_the_local_terminal(self):
        payload = {"terminals": [terminal("t1"), terminal("peer/t1"), {"name": "malformed", "address": 10, "state": "live"}]}
        with patch.object(hos, "hc", return_value=SimpleNamespace(stdout=json.dumps(payload))):
            self.assertEqual(hos.hc_inventory(), {"worker": payload["terminals"][0]})


if __name__ == "__main__":
    unittest.main()
