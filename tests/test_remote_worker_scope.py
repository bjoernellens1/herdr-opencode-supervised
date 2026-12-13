import json
import os
from pathlib import Path
import runpy
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hos-remote-scope"
HELPER = runpy.run_path(str(SCRIPT))["main"].__globals__
TOKEN = "a" * 32
CORE = "b" * 32
NONCE = "c" * 32
TERMINAL = "t4"
UNIT = f"hos-remote-worker-{TOKEN}.scope"


class RemoteWorkerScope(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.socket = root / "core.sock"
        self.state = root / "state"
        self.location = root / UNIT
        self.location.mkdir()
        self.pid = os.getpid()
        self.fill_scope()
        self.props = {"Id": UNIT, "LoadState": "loaded", "ActiveState": "active", "Transient": "yes",
                      "Delegate": "no", "KillMode": "control-group", "ControlGroup": "/" + UNIT,
                      "InvocationID": "1" * 32}
        self.cwd = str(Path.cwd().resolve())
        self.argv = [str(SCRIPT), "launch", "--token", TOKEN, "--", "/usr/bin/true", "--worker"]
        self.row = {"address": TERMINAL, "pid": self.pid, "state": "live", "name": "worker", "parent": "source/t1",
                    "cwd": self.cwd, "argv": self.argv,
                    "labels": {"hos-project": "scope-demo", "hos-action": "one-approved-worker",
                               "hos-worktree": HELPER["hashlib"].sha256(os.fsencode(self.cwd)).hexdigest()}}
        self.start = "1000"
        self.boot = "d" * 32
        self.enterContext(patch.dict(os.environ, {
            "HOS_SUPERVISOR_STATE_DIR": str(self.state), "HC_TERMINAL_SOCKET": str(self.socket),
            "HC_TERMINAL_ID": TERMINAL, "XDG_RUNTIME_DIR": "/private/runtime",
        }))
        self.enterContext(patch.dict(HELPER, {
            "native_terminal": lambda _socket, _terminal: (CORE, self.row),
            "scope_properties": lambda _unit: self.props,
        }))
        self.enterContext(patch.dict(HELPER["ACTIVATION"], {
            "scope_process": lambda _pid: (self.start, "/" + UNIT),
            "current_boot": lambda: self.boot, "CGROUP_ROOT": root, "scope_host": lambda: None,
        }))
        self.enterContext(patch.dict(HELPER["HOS"], {"herdr_status_socket": lambda: self.socket}))

    def fill_scope(self):
        (self.location / "cgroup.procs").write_text(f"{self.pid}\n")
        (self.location / "memory.current").write_text("87040\n")

    def enroll(self):
        active = self.props
        self.props = {"LoadState": "not-found"}
        with patch.object(os, "execve") as run:
            HELPER["launch"](TOKEN, self.argv)
        self.props = active
        _, command, manager_env = run.call_args.args
        self.assertIn(f"--unit={UNIT}", command)
        self.assertEqual(command[-3:], ["_enter", "--token", TOKEN])
        self.assertNotEqual(manager_env["XDG_RUNTIME_DIR"], "/private/runtime")
        with patch.dict(os.environ, manager_env, clear=True), patch.object(os, "execve") as start:
            HELPER["enter"](TOKEN)
        executable, argv, restored = start.call_args.args
        self.assertEqual((executable, argv), ("/usr/bin/true", ["/usr/bin/true", "--worker"]))
        self.assertEqual(restored["XDG_RUNTIME_DIR"], "/private/runtime")
        self.assertEqual(restored.get("DBUS_SESSION_BUS_ADDRESS"), os.environ.get("DBUS_SESSION_BUS_ADDRESS"))
        self.assertNotIn(HELPER["SAVED_ENVIRONMENT"], restored)
        self.assertEqual(restored["HC_TERMINAL_SOCKET"], str(self.socket))
        return manager_env

    def sample(self, fingerprint=None, pid=None):
        return HELPER["sample"](TOKEN, TERMINAL, CORE, self.pid if pid is None else pid, NONCE, fingerprint)

    def test_enrollment_then_only_pinned_sample_reads_memory(self):
        manager_env = self.enroll()
        with patch.dict(os.environ, manager_env, clear=True), patch.object(os, "execve") as start:
            with self.assertRaises(FileExistsError):
                HELPER["enter"](TOKEN)
            start.assert_not_called()
        with patch.dict(HELPER, {"read_at": lambda *_args: str(self.pid).encode()}):
            probe = self.sample()
        self.assertEqual(set(probe), {"version", "nonce", "token", "terminal", "scope_fingerprint",
                                     "observed_unix_ms", "memory_current_bytes"})
        self.assertEqual((probe["version"], probe["nonce"], probe["token"], probe["terminal"]), (1, NONCE, TOKEN, TERMINAL))
        self.assertIsNone(probe["memory_current_bytes"])
        self.assertRegex(probe["scope_fingerprint"], r"^[a-f0-9]{64}$")
        sample = self.sample(probe["scope_fingerprint"])
        self.assertEqual(sample["memory_current_bytes"], 87040)
        self.assertEqual(sample["scope_fingerprint"], probe["scope_fingerprint"])

    def test_refuses_wrong_pid_or_fingerprint_before_opening_cgroup(self):
        self.enroll()
        with patch.dict(HELPER, {"read_scope": lambda *_args, **_kwargs: self.fail("unexpected cgroup access")}):
            with self.assertRaises(ValueError):
                self.sample(pid=self.pid + 1)
            with self.assertRaises(ValueError):
                self.sample("0" * 64)

    def test_rejects_replaced_inode_invocation_boot_pid_start_and_native_argv(self):
        self.enroll()
        fingerprint = self.sample()["scope_fingerprint"]
        changes = [(self.props, "InvocationID", "2" * 32), (self.__dict__, "boot", "e" * 32),
                   (self.__dict__, "start", "1100"), (self.row, "argv", [*self.argv, "changed"])]
        for values, key, replacement in changes:
            with self.subTest(key=key), patch.dict(values, {key: replacement}), self.assertRaises(ValueError):
                self.sample(fingerprint)
        self.location.rename(self.location.with_name("retired"))
        self.location.mkdir()
        self.fill_scope()
        with self.assertRaises(ValueError):
            self.sample(fingerprint)

    def test_refuses_nonexclusive_initial_scope_and_duplicate_token(self):
        self.props["LoadState"] = "not-found"
        (self.location / "cgroup.procs").write_text(f"{self.pid}\n{self.pid + 1}\n")
        with patch.object(os, "execve") as run:
            HELPER["launch"](TOKEN, self.argv)
            manager_env = run.call_args.args[2]
        self.props["LoadState"] = "loaded"
        with patch.dict(os.environ, manager_env, clear=True), patch.object(os, "execve") as start:
            with self.assertRaises(ValueError):
                HELPER["enter"](TOKEN)
            start.assert_not_called()
        self.assertFalse((self.state / "remote-scopes" / (TOKEN + ".scope.json")).exists())
        self.props["LoadState"] = "not-found"
        with patch.object(os, "execve") as run, self.assertRaises(FileExistsError):
            HELPER["launch"](TOKEN, self.argv)
        run.assert_not_called()

    def test_rejects_scope_that_changes_during_the_memory_read(self):
        self.enroll()
        fingerprint = self.sample()["scope_fingerprint"]
        read = HELPER["read_at"]

        def change_invocation(directory, name, maximum):
            data = read(directory, name, maximum)
            if name == "memory.current":
                self.props["InvocationID"] = "2" * 32
            return data

        with patch.dict(HELPER, {"read_at": change_invocation}), self.assertRaises(ValueError):
            self.sample(fingerprint)


class NativeScopeInventory(unittest.TestCase):
    def test_duplicate_local_terminal_refused_on_same_authenticated_socket(self):
        with tempfile.TemporaryDirectory() as temporary, socket.socket(socket.AF_UNIX) as server:
            path = Path(temporary) / "private.sock"
            server.bind(str(path))
            server.listen()
            server.settimeout(4)
            methods = []

            def serve():
                with server.accept()[0] as connection, connection.makefile("rb") as stream:
                    responses = [
                        {"core": {"id": CORE}},
                        {"terminals": [{"address": TERMINAL, "state": "live"}, {"address": TERMINAL, "state": "finished"}]},
                    ]
                    for response in responses:
                        request = json.loads(stream.readline())
                        methods.append(request["method"])
                        connection.sendall(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": response}).encode() + b"\n")

            thread = threading.Thread(target=serve)
            thread.start()
            try:
                with self.assertRaises(ValueError):
                    HELPER["native_terminal"](path, TERMINAL)
            finally:
                thread.join(5)
            self.assertEqual(methods, ["server.status", "terminal.list"])


if __name__ == "__main__":
    unittest.main()
