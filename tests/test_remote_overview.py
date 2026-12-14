"""Remote overview bounds and identity checks without a Herdr service or SSH."""

import base64
from contextlib import closing, contextmanager, redirect_stdout
import ctypes
import errno
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import mock_open, patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
loader = importlib.machinery.SourceFileLoader("hos_remote_overview", str(SCRIPTS / "hos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
hos = importlib.util.module_from_spec(spec)
loader.exec_module(hos)
CORE = "a" * 32
WORKTREE = "/private/remote-worktree"
WORKTREE_SHA = hashlib.sha256(WORKTREE.encode()).hexdigest()


def machine(name="peer", state="connected", *, core=CORE):
    return {"name": name, "id": core, "state": state, "target": "private-custom-command", "host": "private-hostname"}


def terminal(address, *, action="spawn-approved", cwd=WORKTREE):
    return {"address": address, "state": "live", "name": "worker", "cwd": cwd, "argv": ["private-command"],
            "status": {"state": "idle"}, "labels": {"hos-project": "private-project", "hos-action": action,
                                                    "hos-worktree": WORKTREE_SHA}}


class HerdrSocketCredentials(unittest.TestCase):
    @contextmanager
    def owned_listener(self):
        with tempfile.TemporaryDirectory(prefix="hc-auth-", dir="/tmp") as root, \
                socket.socket(socket.AF_UNIX) as server:
            path = Path(root) / "core.sock"
            server.bind(str(path))
            server.listen()
            with patch.object(hos, "herdr_status_socket", return_value=path):
                yield path

    def darwin_credentials(self, uid):
        def getpeereid(fd, euid, egid):
            self.assertGreaterEqual(fd, 0)
            ctypes.cast(euid, ctypes.POINTER(ctypes.c_uint32)).contents.value = uid
            ctypes.cast(egid, ctypes.POINTER(ctypes.c_uint32)).contents.value = os.getegid()
            return 0

        return getpeereid

    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "native credentials require Linux or Darwin")
    def test_native_credentials_accept_owned_listener(self):
        with self.owned_listener(), hos.authenticated_herdr_connection(1) as (connection, _):
            self.assertGreaterEqual(connection.fileno(), 0)

    def test_darwin_reads_native_effective_uid_and_refuses_mismatch(self):
        for uid in (os.geteuid(), os.geteuid() + 1):
            with self.subTest(uid=uid), self.owned_listener(), patch.object(hos.sys, "platform", "darwin"):
                getpeereid = self.darwin_credentials(uid)
                with patch.object(ctypes, "CDLL", return_value=SimpleNamespace(getpeereid=getpeereid)) as load:
                    if uid == os.geteuid():
                        with hos.authenticated_herdr_connection(1) as (connection, _):
                            self.assertGreaterEqual(connection.fileno(), 0)
                    else:
                        with self.assertRaisesRegex(OSError, "socket identity changed"):
                            with hos.authenticated_herdr_connection(1):
                                self.fail("accepted a different effective UID")
                load.assert_called_once_with("/usr/lib/libSystem.B.dylib", use_errno=True)
                self.assertEqual(getpeereid.argtypes, (ctypes.c_int, ctypes.POINTER(ctypes.c_uint32),
                                                     ctypes.POINTER(ctypes.c_uint32)))
                self.assertEqual(getpeereid.restype, ctypes.c_int)

    def test_darwin_query_errors_are_not_accepted(self):
        def getpeereid(*_):
            return -1

        with self.owned_listener(), patch.object(hos.sys, "platform", "darwin"), \
                patch.object(ctypes, "CDLL", return_value=SimpleNamespace(getpeereid=getpeereid)), \
                patch.object(ctypes, "get_errno", return_value=errno.ENOTCONN):
            with self.assertRaises(OSError) as raised:
                with hos.authenticated_herdr_connection(1):
                    self.fail("accepted a failed native credential query")
            self.assertEqual(raised.exception.errno, errno.ENOTCONN)

    def test_unavailable_native_binding_and_unsupported_platform_are_refused(self):
        for platform, message in (("darwin", "getpeereid is unavailable"), ("freebsd", "unsupported on this platform")):
            with self.subTest(platform=platform), self.owned_listener(), \
                    patch.object(hos.sys, "platform", platform), patch.object(ctypes, "CDLL", return_value=object()):
                with self.assertRaisesRegex(OSError, message):
                    with hos.authenticated_herdr_connection(1):
                        self.fail("accepted a socket without native peer credentials")

    def test_darwin_refuses_socket_inode_replaced_after_connect(self):
        with self.owned_listener() as path, socket.socket(socket.AF_UNIX) as replacement, \
                patch.object(hos.sys, "platform", "darwin"):
            read_uid = self.darwin_credentials(os.geteuid())

            def getpeereid(*args):
                path.rename(path.with_suffix(".old"))
                replacement.bind(str(path))
                replacement.listen()
                return read_uid(*args)

            with patch.object(ctypes, "CDLL", return_value=SimpleNamespace(getpeereid=getpeereid)):
                with self.assertRaisesRegex(OSError, "socket identity changed"):
                    with hos.authenticated_herdr_connection(1):
                        self.fail("accepted a renamed socket path")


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
        snapshot = {"machines": [machine(), machine("lost", "unreachable", core="b" * 32),
                                 machine("empty", core="c" * 32)], "terminals": [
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

    def test_conflicting_native_address_cannot_attest_a_remote_worker(self):
        approved = terminal("peer/t1")
        other_core = "b" * 32
        snapshot = {"machines": [machine(), {**machine("other"), "id": other_core}]}
        applied = "INSERT INTO supervisor_actions VALUES(?,?,?,?,?,?)"
        with tempfile.TemporaryDirectory() as root, patch.dict(hos.os.environ, {"HOS_SUPERVISOR_STATE_DIR": root}):
            with closing(sqlite3.connect(Path(root) / "supervisor.db")) as db, db:
                db.execute("CREATE TABLE supervisor_actions(project, id, kind, state, target, reference)")
                db.executemany(applied, [
                    ("private-project", "spawn-approved", "spawn", "applied", f"worktree:{CORE}:{WORKTREE_SHA}", f"{CORE}:t1"),
                    ("private-project", "other-spawn", "spawn", "applied", f"worktree:{other_core}:{WORKTREE_SHA}", f"{other_core}:t1"),
                ])
            for state in ("live", "finished"):
                conflicting = {**terminal("peer/t1", action="conflicting"), "state": state}
                for rows in ([approved, conflicting], [conflicting, approved]):
                    with self.subTest(state=state, first=rows[0]["labels"]["hos-action"]):
                        snapshot["terminals"] = [*rows, terminal("other/t1", action="other-spawn")]
                        with patch.object(hos, "herdr_status_snapshot", return_value=snapshot):
                            other, peer = hos.remote_overview()["peers"]
                            lines = "\n".join(hos.remote_status_lines())
                        self.assertEqual((peer["connection"], peer["worker_inventory"], peer["workers"]),
                                         ("connected", "unavailable", []))
                        worker, = other["workers"]
                        self.assertEqual(worker["managed"], {"project": "private-project", "action": "other-spawn"})
                        self.assertNotIn("peer/t1", lines)
                        self.assertIn("other/t1 worker (live, idle, HOS project private-project)", lines)

    def test_shared_core_cannot_attest_workers_under_either_alias(self):
        separate_core = "b" * 32
        rows = [terminal("peer/t1"), terminal("alias/t1"), terminal("separate/t1", action="separate-spawn")]
        with tempfile.TemporaryDirectory() as root, patch.dict(hos.os.environ, {"HOS_SUPERVISOR_STATE_DIR": root}):
            with closing(sqlite3.connect(Path(root) / "supervisor.db")) as db, db:
                db.execute("CREATE TABLE supervisor_actions(project, id, kind, state, target, reference)")
                db.executemany("INSERT INTO supervisor_actions VALUES(?,?,?,?,?,?)", [
                    ("private-project", "spawn-approved", "spawn", "applied", f"worktree:{CORE}:{WORKTREE_SHA}", f"{CORE}:t1"),
                    ("private-project", "separate-spawn", "spawn", "applied",
                     f"worktree:{separate_core}:{WORKTREE_SHA}", f"{separate_core}:t1"),
                ])
            for state in ("connected", "unreachable"):
                with self.subTest(alias_state=state):
                    alias = {**machine("alias", state), "target": "different-route"}
                    snapshot = {"machines": [alias, machine(), machine("separate", core=separate_core)], "terminals": rows}
                    with patch.object(hos, "herdr_status_snapshot", return_value=snapshot):
                        peers = {p["name"]: p for p in hos.remote_overview()["peers"]}
                        lines = "\n".join(hos.remote_status_lines())
                    worker, = peers["peer"]["workers"]
                    self.assertIsNone(worker["managed"])
                    self.assertIn("remote: peer/t1 worker (live, idle)\n", lines)
                    if state == "connected":
                        worker, = peers["alias"]["workers"]
                        self.assertIsNone(worker["managed"])
                        self.assertIn("remote: alias/t1 worker (live, idle)\n", lines)
                    else:
                        self.assertEqual(peers["alias"]["worker_inventory"], "unavailable")
                        self.assertNotIn("alias/t1", lines)
                    worker, = peers["separate"]["workers"]
                    self.assertEqual(worker["managed"], {"project": "private-project", "action": "separate-spawn"})
                    self.assertIn("remote: separate/t1 worker (live, idle, HOS project private-project)", lines)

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


def registered_peer(**overrides):
    return {**machine(), "via": True, "session": "private-mac", **overrides}


def native_sample(nonce, *, linux=False, **overrides):
    measure = {"available_memory_bytes": 20 << 30} if linux else {"system_memory_free_percent": 51}
    fields = {"version": 1, "nonce": nonce, "observed_unix_ms": 1234,
              "total_memory_bytes": 24 << 30, **measure, **overrides}
    return {"code": 0, "signal": None, "timed_out": False, "truncated": False, "stderr": "",
            "stdout": base64.b64encode(json.dumps(fields).encode()).decode()}


class RemoteResourceSnapshot(unittest.TestCase):
    @contextmanager
    def private_rpc(self, respond):
        with tempfile.TemporaryDirectory() as root, socket.socket(socket.AF_UNIX) as server:
            path = Path(root) / "private.sock"
            server.bind(str(path))
            server.listen(1)
            server.settimeout(3)
            requests, errors = [], []

            def serve():
                try:
                    with closing(server.accept()[0]) as client, client.makefile("rb") as stream:
                        client.settimeout(3)
                        for raw in stream:
                            row = json.loads(raw)
                            requests.append(row)
                            result = respond(row, len(requests))
                            payload = {"jsonrpc": "2.0", "id": row["id"], **result}
                            client.sendall(json.dumps(payload).encode() + b"\n")
                except Exception as error:
                    errors.append(error)

            thread = Thread(target=serve, daemon=True)
            thread.start()
            with patch.object(hos, "herdr_status_socket", return_value=path), \
                    patch.object(hos, "hc", side_effect=AssertionError("CLI must not start a core")):
                yield requests
            thread.join(4)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])

    def test_explicit_read_uses_one_fixed_command_and_returns_only_typed_fields(self):
        def respond(row, position):
            if position != 2:
                return {"result": {"machines": [registered_peer()]}}
            payload = row["params"]
            argv = payload["argv"]
            self.assertEqual(payload, {"on": CORE, "argv": argv, "timeout": 4})
            self.assertEqual(argv[:-1], ["/usr/bin/python3", "-I", "-S", "-c", hos.REMOTE_MEMORY_REPORTER])
            self.assertRegex(argv[-1], r"^[a-f0-9]{32}$")
            return {"result": native_sample(argv[-1])}

        with self.private_rpc(respond) as requests:
            actual = hos.remote_resource_snapshot("peer", CORE)
        self.assertEqual([row["method"] for row in requests], ["machine.list", "machine.exec", "machine.list"])
        self.assertEqual(actual, {"source": "herdr", "peer": "peer", "core": CORE, "resource_state": "observed",
                                 "resources": {"observed_unix_ms": 1234, "total_memory_bytes": 24 << 30,
                                               "system_memory_free_percent": 51}})

    def test_explicit_linux_read_returns_available_bytes(self):
        def respond(row, position):
            if position != 2:
                return {"result": {"machines": [registered_peer(session="private-linux")]}}
            self.assertEqual(row["params"]["on"], CORE)
            return {"result": native_sample(row["params"]["argv"][-1], linux=True)}

        with self.private_rpc(respond) as requests:
            actual = hos.remote_resource_snapshot("peer", CORE, include_route=True)
        self.assertEqual([row["method"] for row in requests], ["machine.list", "machine.exec", "machine.list"])
        self.assertEqual(actual["resources"], {"observed_unix_ms": 1234, "total_memory_bytes": 24 << 30,
                                               "available_memory_bytes": 20 << 30})
        self.assertEqual(actual["route"], ("private-custom-command", True, "private-linux"))

    def test_pinned_sampling_refuses_changed_source_or_transport_before_dispatch(self):
        source = "c" * 32
        route = registered_peer()
        pin = {"source_core": source, "peer": "peer", "core": CORE,
               "route": (route["target"], route["via"], route["session"])}
        for observed_core, machines in (
                ("d" * 32, [route]), (source, [{**route, "target": "changed"}]),
                (source, [{**route, "via": False}]), (source, [{**route, "session": "changed"}])):
            def respond(row, position):
                if position == 1:
                    self.assertEqual(row["method"], "server.status")
                    return {"result": {"core": {"id": observed_core}}}
                self.assertEqual(row["method"], "machine.list")
                return {"result": {"machines": machines}}

            with self.subTest(observed_core=observed_core, machines=machines), self.private_rpc(respond) as requests:
                report = hos.remote_resource_snapshot("peer", CORE, route_pin=pin)
            self.assertIsNone(report["resources"])
            methods = ["server.status", "machine.list"] if observed_core == source else ["server.status"]
            self.assertEqual([row["method"] for row in requests], methods)
        with patch.object(hos, "herdr_status_socket", side_effect=AssertionError("mismatched pin accessed the socket")):
            with self.assertRaisesRegex(ValueError, "do not match the approved route pin"):
                hos.remote_resource_snapshot("other", CORE, route_pin=pin)

    def test_remote_route_pin_refuses_a_fifo_without_waiting(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            fifo = path / "pin.fifo"
            os.mkfifo(fifo)
            result = subprocess.run(
                [sys.executable, "-B", SCRIPTS / "hos", "status", "--remote-resources", "peer", CORE,
                 "--remote-route-pin", fifo],
                env={"PATH": "/usr/bin:/bin", "HC_SOCKET": str(path / "missing.sock")},
                text=True, capture_output=True, timeout=3)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, "")
            self.assertIn("remote route pin requires a regular file", result.stderr)

            pin = {"source_core": "c" * 32, "peer": "peer", "core": CORE, "route": ["route", True, None]}
            regular = path / "pin.json"
            regular.write_text(json.dumps(pin))
            link = path / "pin-link"
            link.symlink_to(regular)
            self.assertEqual(hos.read_remote_route_pin(link), pin)

    def test_human_pinned_sample_renders_the_same_authenticated_inventory(self):
        source = "c" * 32
        machine_row = registered_peer()
        route = ("private-custom-command", True, "private-mac")
        pin = {"source_core": source, "peer": "peer", "core": CORE, "route": route}

        def respond(row, position):
            self.assertEqual(row["method"], ("server.status", "machine.list", "machine.exec", "terminal.list")[position - 1])
            if position == 1:
                return {"result": {"core": {"id": source}}}
            if position == 3:
                return {"result": native_sample(row["params"]["argv"][-1], linux=True)}
            return {"result": {"machines": [machine_row], "terminals": [terminal("peer/t1")]}}

        with self.private_rpc(respond):
            actual = hos.remote_resource_snapshot("peer", CORE, include_route=True, route_pin=pin)
        with patch.object(hos, "herdr_status_snapshot", side_effect=AssertionError("replaced display source")), \
                patch.object(hos, "remote_managed_actions"):
            lines = "\n".join(hos.remote_status_lines(remote_memory=actual))
        self.assertIn("host memory 20.0 of 24.0 GiB available", lines)
        self.assertIn("remote: peer/t1 worker (live, idle)", lines)
        self.assertNotIn("private-custom-command", lines)

    def passive_overview(self):
        stdout = io.StringIO()
        with patch.object(sys, "argv", ["hos", "status", "--remote-json"]), patch.object(os, "umask"), \
                patch.object(hos.signal, "signal"), redirect_stdout(stdout):
            self.assertEqual(hos.main(), 0)
        return json.loads(stdout.getvalue())

    @unittest.skipUnless(sys.platform in ("linux", "darwin"), "native credentials require Linux or Darwin")
    def test_read_only_overview_uses_one_request_on_owned_socket(self):
        snapshot = {"machines": [registered_peer()], "terminals": [terminal("peer/t1")]}
        with self.private_rpc(lambda *_: {"result": snapshot}) as requests, \
                patch.object(hos, "remote_managed_actions"):
            overview = self.passive_overview()
        self.assertEqual(overview["peer_inventory"], "observed")
        peer, = overview["peers"]
        self.assertEqual((peer["core"], peer["connection"], peer["worker_inventory"]), (CORE, "connected", "observed"))
        self.assertEqual(peer["workers"], [{"address": "peer/t1", "state": "live", "activity": "idle",
                                           "managed": None, "name": "worker"}])
        self.assertIsNone(peer["resources"])
        self.assertEqual(requests, [{"jsonrpc": "2.0", "id": 1, "method": "terminal.list", "params": {}}])

    def test_read_only_overview_withholds_inventory_before_any_rpc_when_authentication_fails(self):
        unavailable = {"source": "herdr", "peer_inventory": "unavailable", "peers": []}
        for mismatch in ("effective UID", "changed socket inode"):
            with self.subTest(mismatch=mismatch), self.private_rpc(lambda *_: self.fail("untrusted socket queried")) as requests, \
                    socket.socket(socket.AF_UNIX) as replacement:
                def peer_uid(_connection):
                    if mismatch == "effective UID":
                        return os.geteuid() + 1
                    path = hos.herdr_status_socket()
                    path.rename(path.with_suffix(".old"))
                    replacement.bind(str(path))
                    replacement.listen()
                    return os.geteuid()

                with patch.object(hos, "herdr_peer_uid", side_effect=peer_uid):
                    self.assertEqual(self.passive_overview(), unavailable)
            self.assertEqual(requests, [])

    def test_human_status_only_uses_memory_for_the_same_unique_connected_route(self):
        memory = {"peer": "peer", "core": CORE, "route": ("private-custom-command", True, "private-mac"),
                  "resources": {"observed_unix_ms": 1234, "total_memory_bytes": 24 << 30, "available_memory_bytes": 20 << 30}}
        cases = (([registered_peer()], True, True),
                 ([registered_peer(state="unreachable")], False, False),
                 ([registered_peer(id="b" * 32)], False, True),
                 ([registered_peer(target="changed")], False, True),
                 ([registered_peer(via=False)], False, True),
                 ([registered_peer(session="other")], False, True),
                 ([registered_peer(), registered_peer(name="other")], False, True),
                 ([registered_peer(), registered_peer(id="b" * 32)], False, False))
        for rows, observed, worker_visible in cases:
            snapshot = {"machines": rows, "terminals": [terminal("peer/t1")]}
            with self.subTest(rows=rows), patch.object(hos, "herdr_status_snapshot", return_value=snapshot), \
                    patch.object(hos, "remote_managed_actions"):
                lines = "\n".join(hos.remote_status_lines(remote_memory=memory))
            self.assertIn(f"remote: peer ({CORE})", lines)
            self.assertEqual("host memory 20.0 of 24.0 GiB available" in lines, observed)
            self.assertEqual("host memory unavailable" in lines, not observed)
            self.assertEqual("remote: peer/t1 worker (live, idle)" in lines, worker_visible)

    def test_human_status_opt_in_uses_the_pinned_sampler(self):
        report = {"peer": "peer", "core": CORE, "resources": None}
        with patch.object(hos.sys, "argv", ["hos", "status", "--remote-memory", "peer", CORE]), \
                patch.object(hos.os, "umask"), patch.object(hos.signal, "signal"), \
                patch.object(hos, "remote_resource_snapshot", return_value=report) as sample, patch.object(hos, "doctor") as overview:
            self.assertEqual(hos.main(), 0)
        sample.assert_called_once_with("peer", CORE, include_route=True)
        overview.assert_called_once_with(remote_memory=report)

    def test_dashboard_separates_configured_and_one_shot_status_modes(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            calls = path / "calls.jsonl"
            command = path / "hos"
            command.write_text(f"#!{sys.executable}\n"
                               "import json, sys\n"
                               f"with open({str(calls)!r}, 'a') as log:\n"
                               "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                               "print('remote: fixture')\n")
            command.chmod(0o700)
            for name in ("hc", "id"):
                (path / name).symlink_to("/usr/bin/true")
            explicit = ["--remote-memory", "peer", CORE]
            with_pin = [*explicit, "--remote-route-pin", str(path / "approved.json")]
            worker = ["--remote-worker-memory", "private-project", "spawn-approved", "--remote-spawn-pin",
                      str(path / "worker.json"), "--scope-fingerprint", "e" * 64]
            for arguments in ([], [], explicit, with_pin, worker):
                result = subprocess.run([SCRIPTS / "hos-dash", *arguments], env={"PATH": f"{root}:/usr/bin:/bin"},
                                        capture_output=True, text=True, timeout=5, check=True)
                self.assertIn("remote: fixture", result.stdout)
            status_calls = [row for line in calls.read_text().splitlines() if (row := json.loads(line))[0] == "status"]
        self.assertEqual(status_calls, [["status", "--remote-dashboard"], ["status", "--remote-dashboard"], ["status", *explicit],
                                        ["status", *with_pin], ["status", *worker]])

    def test_worker_scope_only_queries_exact_applied_spawn_and_current_terminal(self):
        source, token, binding = "c" * 32, "b" * 32, "e" * 64
        route = registered_peer()
        launcher = "/home/operator/.local/lib/herdr-opencode-supervised/hos-remote-scope"
        argv = [launcher, "launch", "--token", token, "--", "/private/task", "private-arguments"]
        pin = {"source_core": source, "peer": "peer", "core": CORE, "parent": "t1", "cwd": WORKTREE,
               "route": [route["target"], route["via"], route["session"]], "name": "worker", "argv": argv}
        live = {**terminal("peer/t2"), "argv": argv, "parent": "t1", "pid": 42, "created_ms": 123}
        approved = (f"worktree:{CORE}:{WORKTREE_SHA}", f"{CORE}:t2", "d" * 64)
        snapshot = {"machines": [route], "terminals": [live]}
        for mode, fingerprint, oracle in (
                ("enroll", None, True), ("sample", binding, True), ("bad-binding", binding, False),
                ("changed-route", binding, False), ("changed-pid", binding, False),
                ("stale-action", binding, False), ("wrong-digest", binding, False),
                ("ambiguous-worker", binding, False), ("unscoped", binding, False)):
            actual_pin = {**pin, "argv": ["/private/unscoped"]} if mode == "unscoped" else pin
            invoked = []
            sampled_ms = now_ms = 1_000_000

            def respond(row, position):
                nonlocal now_ms
                methods = ("server.status", "terminal.list", "machine.exec", "terminal.list")
                self.assertEqual(row["method"], methods[position - 1])
                if position == 1:
                    return {"result": {"core": {"id": source}}}
                if position == 2:
                    self.assertEqual(row["params"], {"all": True})
                    duplicate = {**snapshot, "terminals": [live, {**live, "state": "finished"}]}
                    return {"result": duplicate if mode == "ambiguous-worker" else snapshot}
                if position == 3:
                    invoked.append(row)
                    now_ms += 1_000
                    command = row["params"]["argv"]
                    nonce = command[command.index("--nonce") + 1]
                    self.assertRegex(nonce, r"^[a-f0-9]{32}$")
                    expected = ["/usr/bin/python3", "-I", "-S", "-c", hos.REMOTE_WORKER_SCOPE_REPORTER, launcher,
                                "sample", "--token", token, "--terminal", "t2", "--core", CORE, "--pid", "42", "--nonce", nonce]
                    self.assertEqual(command, expected + (["--scope-fingerprint", fingerprint] if fingerprint else []))
                    self.assertEqual(row["params"]["on"], CORE)
                    values = {"version": 1, "nonce": nonce, "token": token, "terminal": "t2", "observed_unix_ms": 777,
                              "scope_fingerprint": "f" * 64 if mode == "bad-binding" else binding,
                              "memory_current_bytes": 12 << 20 if fingerprint else None}
                    return {"result": {"code": 0, "signal": None, "timed_out": False, "truncated": False, "stderr": "",
                                        "stdout": base64.b64encode(json.dumps(values).encode()).decode()}}
                if mode == "changed-route":
                    return {"result": {**snapshot, "machines": [{**route, "target": "different"}]}}
                if mode == "changed-pid":
                    return {"result": {**snapshot, "terminals": [{**live, "pid": 43}]}}
                return {"result": snapshot}

            changed = (*approved[:2], "f" * 64)
            before = changed if mode == "wrong-digest" else approved
            after = changed if mode == "stale-action" else approved
            if mode in {"wrong-digest", "unscoped"}:
                with self.subTest(mode), patch.object(hos, "applied_remote_worker_action", return_value=before), \
                        patch.object(hos, "herdr_status_socket", side_effect=AssertionError("unapproved scope queried Herdr")):
                    actual = hos.remote_worker_memory_snapshot("private-project", "spawn-approved", actual_pin, "d" * 64, fingerprint)
                self.assertIsNone(actual["scope_fingerprint"])
                self.assertIsNone(actual["memory_current_bytes"])
                continue
            with self.subTest(mode), self.private_rpc(respond) as requests, \
                    patch.object(hos, "applied_remote_worker_action", side_effect=[before, after]), \
                    patch.object(hos.time, "time_ns", side_effect=lambda: now_ms * 1_000_000):
                actual = hos.remote_worker_memory_snapshot("private-project", "spawn-approved", actual_pin, "d" * 64, fingerprint)
            self.assertEqual(len(invoked), int(mode != "ambiguous-worker"))
            self.assertEqual(actual["scope_fingerprint"], binding if oracle else None)
            self.assertEqual(actual["memory_current_bytes"], 12 << 20 if oracle and fingerprint else None)
            if oracle:
                self.assertEqual(actual["inventory"], snapshot)
                self.assertEqual(actual["observed_unix_ms"], sampled_ms)
                self.assertEqual(len(requests), 4)

    def test_worker_reporter_executes_only_the_private_canonical_installation(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            library = home / ".local/lib/herdr-opencode-supervised"
            library.mkdir(parents=True, mode=0o700)
            launcher = library / "hos-remote-scope"
            launcher.write_text('#!/bin/sh\nprintf "%s" "$1"\n')
            launcher.chmod(0o700)
            other = home / "checkout/.local/lib/herdr-opencode-supervised/hos-remote-scope"
            other.parent.mkdir(parents=True)
            other.symlink_to(launcher)

            def invoke(path):
                return subprocess.run([sys.executable, "-I", "-S", "-c", hos.REMOTE_WORKER_SCOPE_REPORTER,
                                       path, "sample"], env={"HOME": root}, text=True, capture_output=True, timeout=3)

            passing = invoke(launcher)
            self.assertEqual((passing.returncode, passing.stdout), (0, "sample"))
            refused = invoke(other)
            self.assertEqual((refused.returncode, refused.stdout), (1, ""))
            library.chmod(0o722)
            writable = invoke(launcher)
            self.assertEqual((writable.returncode, writable.stdout), (1, ""))

    def test_worker_scope_memory_only_renders_on_the_verified_live_worker_row(self):
        snapshot = {"machines": [registered_peer()], "terminals": [terminal("peer/t2"), terminal("peer/t3")]}
        with tempfile.TemporaryDirectory() as root, patch.dict(hos.os.environ, {"HOS_SUPERVISOR_STATE_DIR": root}):
            with closing(sqlite3.connect(Path(root) / "supervisor.db")) as db, db:
                db.execute("CREATE TABLE supervisor_actions(project, id, kind, state, target, reference)")
                db.execute("INSERT INTO supervisor_actions VALUES(?,?,?,?,?,?)", (
                    "private-project", "spawn-approved", "spawn", "applied", f"worktree:{CORE}:{WORKTREE_SHA}", f"{CORE}:t2"))
            verified = {"peer": "peer", "core": CORE, "project": "private-project", "action": "spawn-approved",
                        "address": "peer/t2", "memory_current_bytes": 12 << 20, "inventory": snapshot}
            with patch.object(hos, "herdr_status_snapshot", side_effect=AssertionError("replaced display source")):
                lines = "\n".join(hos.remote_status_lines(remote_worker_memory=verified))
                unavailable = "\n".join(hos.remote_status_lines(remote_worker_memory={**verified, "memory_current_bytes": None}))
        self.assertIn("remote: peer/t2 worker (live, idle, HOS project private-project, worker scope memory 12.0 MiB)", lines)
        self.assertEqual(lines.count("worker scope memory "), 1)
        self.assertIn("worker scope memory unavailable", unavailable)
        self.assertNotIn("/private/", lines)

    def test_remote_spawn_observation_requires_an_exact_unique_native_launch(self):
        source_core = "c" * 32
        route = registered_peer()
        pin = {"source_core": source_core, "peer": "peer", "core": CORE,
               "route": (route["target"], route["via"], route["session"]), "parent": "t1",
               "cwd": WORKTREE, "name": "worker", "argv": ["private-command"]}
        observed = {**terminal("peer/t1"), "parent": "t1", "pid": 42}
        exited = {**observed, "state": "finished", "reason": "exited", "exit_code": 42}
        cases = (([route], [observed], source_core, True),
                 ([route], [exited], source_core, True),
                 ([route], [{**exited, "pid": None}], source_core, False),
                 ([route], [{**exited, "exit_code": None}], source_core, False),
                 ([route], [{**exited, "exit_code": True}], source_core, False),
                 ([route], [{**exited, "reason": "killed"}], source_core, False),
                 ([route], [exited, observed], source_core, False),
                 ([route, registered_peer(name="other", id="d" * 32)],
                  [observed, {**observed, "address": "other/t1"}, {**observed, "address": "t1"}], source_core, True),
                 ([route], [observed], "d" * 32, False),
                 ([{**route, "target": "changed"}], [observed], source_core, False),
                 ([route, {**route, "name": "alias"}], [observed], source_core, False),
                 ([route], [{**observed, "argv": ["changed"]}], source_core, False),
                 ([route], [{**observed, "parent": "t2"}], source_core, False),
                 ([route], [{**observed, "pid": 0}], source_core, False),
                 ([route], [observed, {**observed, "argv": ["changed"], "pid": 43}], source_core, False),
                 ([route], [observed, {**observed, "address": "peer/t2", "pid": 43}], source_core, False))
        for machines, terminals, self_core, accepted in cases:
            def respond(row, position):
                if position == 1:
                    self.assertEqual(row["method"], "server.status")
                    return {"result": {"core": {"id": self_core}}}
                self.assertEqual(row["method"], "terminal.list")
                self.assertEqual(row["params"], {"all": True})
                return {"result": {"machines": machines, "terminals": terminals}}

            with self.subTest(machines=machines, terminals=terminals, source=self_core), self.private_rpc(respond):
                if accepted:
                    self.assertEqual(hos.observed_remote_spawn(pin, "private-project", "spawn-approved", WORKTREE_SHA),
                                     CORE + ":t1")
                else:
                    with self.assertRaises(RuntimeError):
                        hos.observed_remote_spawn(pin, "private-project", "spawn-approved", WORKTREE_SHA)

    def test_replacement_source_requires_the_original_core_qualified_parent(self):
        source, replacement = "c" * 32, "d" * 32
        route = registered_peer()
        pin = {"source_core": source, "peer": "peer", "core": CORE, "parent": "t1", "cwd": WORKTREE,
               "route": (route["target"], route["via"], route["session"]), "name": "worker", "argv": ["private-command"]}
        observed = {**terminal("peer/t2"), "pid": 42}
        original_parent = f"{source}/t1"
        for parent in (original_parent, "t1", f"{replacement}/t1", f"{source}/t2"):
            def respond(row, position):
                if position == 1:
                    self.assertEqual(row["method"], "server.status")
                    return {"result": {"core": {"id": replacement}}}
                self.assertEqual((row["method"], row["params"]), ("terminal.list", {"all": True}))
                return {"result": {"machines": [route], "terminals": [{**observed, "parent": parent}]}}

            arguments = (pin, "private-project", "spawn-approved", WORKTREE_SHA)
            with self.subTest(parent=parent), self.private_rpc(respond) as requests:
                if parent == original_parent:
                    self.assertEqual(hos.observed_remote_spawn(*arguments, replacement_source_core=replacement), CORE + ":t2")
                else:
                    with self.assertRaisesRegex(RuntimeError, "no unique matching native terminal"):
                        hos.observed_remote_spawn(*arguments, replacement_source_core=replacement)
            self.assertEqual([row["method"] for row in requests], ["server.status", "terminal.list"])

    def test_disconnected_replaced_or_ambiguous_registrations_do_not_dispatch(self):
        cases = ([registered_peer(state="unreachable")], [registered_peer(id="b" * 32)],
                 [registered_peer(), registered_peer(name="other")], [registered_peer(via="true")])
        for rows in cases:
            with self.subTest(rows=rows), self.private_rpc(lambda *_: {"result": {"machines": rows}}) as requests:
                self.assertIsNone(hos.remote_resource_snapshot("peer", CORE)["resources"])
            self.assertEqual([row["method"] for row in requests], ["machine.list"])

    def test_postflight_rejects_changed_route_and_discards_observation(self):
        for changed in (registered_peer(state="connecting"), registered_peer(target="changed"),
                        registered_peer(session="different")):
            def respond(row, position):
                if position == 2:
                    return {"result": native_sample(row["params"]["argv"][-1])}
                return {"result": {"machines": [registered_peer() if position == 1 else changed]}}

            with self.subTest(changed=changed), self.private_rpc(respond) as requests:
                self.assertIsNone(hos.remote_resource_snapshot("peer", CORE)["resources"])
            self.assertEqual(len(requests), 3)

    def test_stale_nonce_and_malformed_native_output_are_unavailable(self):
        stale = native_sample("stale")
        boolean = native_sample("fixed", total_memory_bytes=True)
        spoofed_array = {**native_sample("fixed"), "stdout": base64.b64encode(
            b'[["version",1],["nonce","fixed"],["observed_unix_ms",1234],'
            b'["total_memory_bytes",1],["system_memory_free_percent",51]]').decode()}
        invalid_linux = (native_sample("stale", linux=True), native_sample("fixed", linux=True, available_memory_bytes=-1),
                         native_sample("fixed", linux=True, available_memory_bytes=25 << 30),
                         native_sample("fixed", linux=True, available_memory_bytes=True),
                         native_sample("fixed", linux=True, system_memory_free_percent=51))
        for output in (stale, boolean, spoofed_array, {**native_sample("fixed"), "timed_out": True}, *invalid_linux):
            def respond(_row, position):
                return {"result": output if position == 2 else {"machines": [registered_peer()]}}

            with self.subTest(output=output), patch.object(hos.uuid, "uuid4", return_value=SimpleNamespace(hex="fixed")), \
                    self.private_rpc(respond) as requests:
                self.assertIsNone(hos.remote_resource_snapshot("peer", CORE)["resources"])
            self.assertEqual([row["method"] for row in requests], ["machine.list", "machine.exec"])

    def test_invalid_cli_pin_does_not_open_socket(self):
        with patch.object(hos, "herdr_status_socket", side_effect=AssertionError("invalid pin accessed socket")):
            for alias, core in (("peer/another", CORE), ("peer", CORE[:7]), ("", CORE)):
                with self.subTest(alias=alias, core=core), self.assertRaises(ValueError):
                    hos.remote_resource_snapshot(alias, core)

    def test_replaced_socket_identity_is_rejected_before_first_rpc(self):
        original = Path.lstat
        for field in ("st_dev", "st_ino", "st_mode", "st_uid"):
            observations = 0

            def lstat(path, *args, **kwargs):
                nonlocal observations
                info = original(path, *args, **kwargs)
                if path.name != "private.sock":
                    return info
                observations += 1
                if observations == 1:
                    return info
                fields = {name: getattr(info, name) for name in ("st_dev", "st_ino", "st_mode", "st_uid")}
                fields[field] += 1
                return SimpleNamespace(**fields)

            with self.subTest(field=field), self.private_rpc(lambda *_: self.fail("unexpected RPC")) as requests:
                with patch.object(Path, "lstat", lstat):
                    self.assertIsNone(hos.remote_resource_snapshot("peer", CORE)["resources"])
            self.assertEqual(requests, [])
            self.assertEqual(observations, 2)

    def test_explicit_cli_prints_unavailable_and_returns_nonzero(self):
        expected = {"source": "herdr", "peer": "peer", "core": CORE, "resource_state": "unavailable", "resources": None}
        output = io.StringIO()
        with patch.object(hos.sys, "argv", ["hos", "status", "--remote-resources", "peer", CORE]), \
                patch.object(hos.os, "umask"), patch.object(hos.signal, "signal"), \
                patch.object(hos, "remote_resource_snapshot", return_value=expected) as sample, redirect_stdout(output):
            self.assertEqual(hos.main(), 1)
        sample.assert_called_once_with("peer", CORE)
        self.assertEqual(json.loads(output.getvalue()), expected)

    def test_darwin_reporter_reads_only_fixed_stock_commands(self):
        output = io.StringIO()
        with patch.object(hos.sys, "platform", "darwin"), patch.object(hos.sys, "argv", ["-c", "nonce"]), \
                patch.object(hos.sp, "check_output", side_effect=["25769803776\n", "System-wide memory free percentage: 51%\n"]) as read, \
                redirect_stdout(output):
            exec(hos.REMOTE_MEMORY_REPORTER, {})
        self.assertEqual([call.args[0] for call in read.call_args_list], [
            ("/usr/sbin/sysctl", "-n", "hw.memsize"), ("/usr/bin/memory_pressure", "-Q"),
        ])
        self.assertEqual(json.loads(output.getvalue())["system_memory_free_percent"], 51)

    def test_linux_reporter_reads_only_fixed_bounded_meminfo(self):
        available = b"MemAvailable:  2048 kB\n"
        total = b"MemTotal:  4096 kB\n"
        output = io.StringIO()
        with patch.object(hos.sys, "platform", "linux"), patch.object(hos.sys, "argv", ["-c", "nonce"]), \
                patch("builtins.open", mock_open(read_data=total + b"MemFree: 1 kB\n" + available)) as read, \
                patch.object(hos.sp, "check_output", side_effect=AssertionError("Linux reporter must not run a command")), \
                redirect_stdout(output):
            exec(hos.REMOTE_MEMORY_REPORTER, {})
        read.assert_called_once_with("/proc/meminfo", "rb")
        read.return_value.read.assert_called_once_with(65537)
        result = json.loads(output.getvalue())
        self.assertEqual(result["available_memory_bytes"], 2048 << 10)
        self.assertEqual(result["total_memory_bytes"], 4096 << 10)
        self.assertEqual(result["nonce"], "nonce")

        invalid = (total, total + available + available, total + b"MemAvailable: 2048 MB\n",
                   total + available + b"MemAvailable: unexpected\n", b"a" * 65537)
        for raw in invalid:
            with self.subTest(raw_length=len(raw)), patch.object(hos.sys, "platform", "linux"), \
                    patch("builtins.open", mock_open(read_data=raw)), redirect_stdout(io.StringIO()) as refused:
                with self.assertRaises(SystemExit) as failure:
                    exec(hos.REMOTE_MEMORY_REPORTER, {})
                self.assertEqual(failure.exception.code, 2)
                self.assertFalse(refused.getvalue())


if __name__ == "__main__":
    unittest.main()
