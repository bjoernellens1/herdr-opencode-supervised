"""Disposable OpenSSH transport for the private Linux Herdr fixture."""

import json
import os
from pathlib import Path
import pwd
import socket
import subprocess as sp

from private_hc_delegation import resource_rpc, wait_for
from private_hc_routing import fail_unless


class PrivateLinuxSSH:
    def __init__(self, path):
        self.path = path
        self.server = None
        path.mkdir(mode=0o700)
        for key in ("original", "replacement", "client"):
            sp.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", path / key],
                   check=True, timeout=8, stdin=sp.DEVNULL)
        (path / "known_hosts").write_text("private-hos-destination " + (path / "original.pub").read_text())
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.username = pwd.getpwuid(os.getuid()).pw_name
        self.command = ["/usr/bin/ssh", "-F", "/dev/null", "-S", "none", "-T", "-p", str(self.port),
                        "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "IdentityAgent=none",
                        "-o", "IdentitiesOnly=yes", "-o", "GlobalKnownHostsFile=/dev/null", "-o", "ConnectTimeout=3",
                        "-o", f"UserKnownHostsFile={path}/known_hosts", "-o", "HostKeyAlias=private-hos-destination",
                        "-i", str(path / "client"), f"{self.username}@127.0.0.1"]

    def start(self, key):
        fail_unless(self.server is None, "private SSH listener is already running")
        self.log = self.path / f"{key}.log"
        with self.log.open("w") as log:
            self.server = sp.Popen(
                ["/usr/sbin/sshd", "-D", "-e", "-f", "/dev/null", "-p", str(self.port),
                 "-h", self.path / key, "-o", "ListenAddress=127.0.0.1", "-o", "LogLevel=VERBOSE",
                 "-o", f"PidFile={self.path}/sshd.pid", "-o", f"AuthorizedKeysFile={self.path}/client.pub",
                 "-o", f"AllowUsers={self.username}", "-o", "StrictModes=no", "-o", "UsePAM=no",
                 "-o", "AuthenticationMethods=publickey", "-o", "PasswordAuthentication=no",
                 "-o", "KbdInteractiveAuthentication=no", "-o", "DisableForwarding=yes", "-o", "PermitTTY=no"],
                stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=log)

        def listening():
            fail_unless(self.server.poll() is None, "private sshd exited: " + self.log.read_text()[-500:])
            return f"Server listening on 127.0.0.1 port {self.port}." in self.log.read_text()

        wait_for(listening, "private sshd did not listen", seconds=5)

    def stop(self):
        if self.server is not None:
            try:
                self.server.terminate()
                self.server.wait(timeout=5)
            except sp.TimeoutExpired:
                self.server.kill()
                self.server.wait(timeout=3)
            finally:
                self.server = None

    def verify_key_replacement(self, root, source_env, native, qualified, destination_core, original):
        fail_unless("Accepted publickey" in self.log.read_text(), "the native route did not authenticate over OpenSSH")
        known_hosts = self.path / "known_hosts"
        pinned_key = known_hosts.read_bytes()
        cut, lost = (root / name for name in ("partition-peer", "partition-observed"))
        executable = Path(source_env["HOME"]).parent / "bin/hc"

        def machine():
            row, = resource_rpc(source_env["HC_SOCKET"], "machine.list", {})["result"]["machines"]
            return row

        def disconnect():
            lost.unlink(missing_ok=True)
            cut.touch()
            wait_for(lost.is_file, "native SSH relay did not close")
            wait_for(lambda: machine()["state"] != "connected", "native SSH peer did not disconnect")

        disconnect()
        try:
            self.stop()
            self.start("replacement")
            cut.unlink()
            refused = sp.run([*self.command, "/usr/bin/true"], capture_output=True, text=True, timeout=5, stdin=sp.DEVNULL)
            fail_unless(refused.returncode == 255 and "REMOTE HOST IDENTIFICATION HAS CHANGED" in refused.stderr,
                        "the strict SSH client accepted the replacement host key")
            refused = sp.run([executable, "--json", "get", qualified], env=source_env,
                             capture_output=True, text=True, timeout=8, stdin=sp.DEVNULL)
            fail_unless(refused.returncode != 0 and json.loads(refused.stderr)["error"]["kind"] == "unavailable",
                        "native lookup crossed the untrusted SSH route")
            wait_for(lambda: self.log.read_text().count("Connection from 127.0.0.1") >= 2,
                     "the native SSH relay did not try the replacement listener")
            fail_unless("Accepted publickey" not in self.log.read_text()
                        and machine().get("id") == destination_core and machine()["state"] != "connected",
                        "the replacement host accepted a native authentication")
            cut.touch()
            self.stop()
            self.start("original")
            cut.unlink()
            wait_for(lambda: machine()["state"] == "connected", "the pinned original SSH route did not return",
                     seconds=15)
            restored = native(source_env, "get", qualified)
            fail_unless(machine()["id"] == destination_core and "Accepted publickey" in self.log.read_text()
                        and known_hosts.read_bytes() == pinned_key
                        and all(restored[key] == original[key] for key in ("state", "pid", "cwd", "labels", "argv")),
                        "restoring the pinned transport changed the exact worker or approval")
        finally:
            cut.unlink(missing_ok=True)
        return {"authenticated_linux_ssh_route": True, "replacement_host_key_refused": True,
                "replacement_ssh_authenticated_sessions": 0, "restored_original_core_and_worker": True}
