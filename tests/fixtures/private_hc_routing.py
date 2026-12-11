#!/usr/bin/env python3
"""Exercise native Herdr addressing between two disposable cores through a local byte pipe."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile


def fail_unless(condition, message):
    if not condition:
        raise RuntimeError(message)


def core_env(root, executable):
    root.mkdir()
    env = {"PATH": f"{root / 'bin'}:/usr/bin:/bin", "TERM": "xterm-256color", "LANG": "C.UTF-8",
           "HOME": str(root / "home"), "HC_SOCKET": str(root / "core.sock"),
           "HC_SESSION": "routing-" + root.name, "HC_DRAFT_MS": "0"}
    for kind in ("CONFIG_HOME", "STATE_HOME", "DATA_HOME", "CACHE_HOME", "RUNTIME_DIR"):
        env[f"XDG_{kind}"] = str(root / kind.lower())
    for key, path in env.items():
        if key == "HOME" or key.startswith("XDG_"):
            Path(path).mkdir(mode=0o700)
    (root / "bin").mkdir()
    (root / "bin/hc").symlink_to(executable)
    (root / "bin/herdr-core").symlink_to(executable)
    return env


def probe(args):
    fail_unless(args.outside_netns != os.readlink("/proc/self/ns/net")
                and {name for _, name in socket.if_nameindex()} == {"lo"}
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "the routing fixture needs a private loopback namespace and no accelerator nodes")
    with tempfile.TemporaryDirectory(prefix="hc-route-") as temporary, contextlib.ExitStack() as stack:
        root = Path(temporary)
        source, destination = root / "a", root / "b"
        source_env = core_env(source, args.hc)
        destination_env = core_env(destination, args.hc)

        def run(env, *command):
            result = subprocess.run([args.hc, *command], env=env, cwd=env["HOME"], stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=12)
            fail_unless(result.returncode == 0, f"private hc {command[0]} failed: {result.stderr.strip()[:400]}")
            return result.stdout.strip()

        def native(env, *command):
            return json.loads(run(env, *command, "--json"))

        for env in (source_env, destination_env):
            native(env, "server", "start")
            fail_unless(Path(env["HC_SOCKET"]).is_socket(), "private Herdr core socket is missing")
            stack.callback(native, env, "server", "stop")

        source_core = native(source_env, "server", "status")["core"]["id"]
        destination_core = native(destination_env, "server", "status")["core"]["id"]
        fail_unless(source_core != destination_core
                    and all(isinstance(core, str) and re.fullmatch(r"[a-f0-9]{32}", core)
                            for core in (source_core, destination_core)),
                    "the fixture did not start two independent Herdr cores")

        def collision(env, label):
            return json.loads(run(env, "run", "--json", "--bg", "--no-parent", "--no-notify",
                                  "--name", "same-name", "--label", f"fixture={label}",
                                  "--cwd", env["HOME"], "--", "/usr/bin/sleep", "90"))["address"]

        left = collision(source_env, "source")
        right = collision(destination_env, "destination")
        fail_unless(left == right and re.fullmatch(r"t[0-9a-z]+", left), "the two private terminal IDs did not collide")

        # The installed hc generates the destination shell line. Run it verbatim
        # with the other scratch environment and leave its transport bytes alone.
        via = root / "peer-via.py"
        via.write_text("import os, sys\n" + f"os.execve('/bin/sh', ['sh', '-c', sys.argv[-1]], {destination_env!r})\n")
        via_command = shlex.join([sys.executable, str(via)])
        native(source_env, "machine", "add", "--name", "peer", "--via", via_command,
               "--session", destination_env["HC_SESSION"])

        qualified = f"peer/{right}"
        direct_left = native(source_env, "get", left)
        direct_right = native(destination_env, "get", right)
        routed_right = native(source_env, "get", qualified)
        fail_unless(all(row["state"] == "live" and type(row["pid"]) is int and row["pid"] > 0
                        for row in (direct_left, direct_right, routed_right))
                    and direct_left["address"] == left and direct_left["labels"] == {"fixture": "source"}
                    and direct_right["address"] == right and direct_right["labels"] == {"fixture": "destination"}
                    and routed_right["address"] == qualified
                    and all(routed_right[key] == direct_right[key] for key in ("name", "labels", "cwd", "pid")),
                    "machine-qualified lookup did not preserve the exact destination terminal")
        routed_core = json.loads(run(source_env, "exec", "--on", "peer", "--", "hc", "server", "status", "--json"))["core"]["id"]
        fail_unless(routed_core == destination_core, "the selected transport reached a different native core")
        return {"hc": run(source_env, "-V"), "source_core": source_core, "destination_core": destination_core,
                "terminal_id_on_both_cores": left, "qualified_destination": qualified,
                "source_label": direct_left["labels"]["fixture"], "routed_label": routed_right["labels"]["fixture"],
                "destination_identity_verified": True, "verified": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True, help="absolute path to the installed Herdr-core executable")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not Path(args.hc).is_absolute():
        parser.error("use an absolute installed hc path")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--tmpfs", "/run", "--", sys.executable, str(Path(__file__).resolve()), "--hc", args.hc,
                "--outside-netns", os.readlink("/proc/self/ns/net")]
        return subprocess.run(argv, timeout=50).returncode
    print(json.dumps(probe(args), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
