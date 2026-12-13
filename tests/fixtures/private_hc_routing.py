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
import time


TERMINAL_PROBE = r"""
import json
import os
import re
import subprocess
import sys
import termios
from pathlib import Path

role = sys.argv[1]

def hc(*args):
    return json.loads(subprocess.check_output(['hc', '--json', *args], text=True, timeout=8))

settings = termios.tcgetattr(sys.stdin)
settings[3] &= ~termios.ECHO
termios.tcsetattr(sys.stdin, termios.TCSANOW, settings)
print('\033]7501;state=idle:app=routing-fixture\033\\', end='', flush=True)
print(f'READY {role}', flush=True)
for line in sys.stdin:
    message = line.rstrip('\r\n')
    print(f'RECEIVED {role} {message}', flush=True)
    if role == 'source' and message == 'HOS-START-CHILD':
        transport, home, own_core = sys.argv[2:]
        own_id = os.environ['HC_TERMINAL_ID']
        # Use hc's implicit caller from the running terminal and its socket.
        started = hc('run', '--bg', '--on', transport, '--no-notify',
                     '--name', 'reverse-child', '--label', 'fixture=child', '--cwd', home,
                     '--', sys.executable, '-u', __file__, 'child', own_core, own_id)
        print(f'CHILD ADDRESS {started["address"]}', flush=True)
    if role == 'source' and message in ('HOS-START-PINNED-WORKER', 'HOS-START-REPLACEMENT-WORKER',
                                        'HOS-START-WITHOUT-RECEIPT'):
        grant = Path(__file__).with_name('approved-delegation.json')
        command = json.loads(grant.read_bytes())
        grant.unlink()
        if message == 'HOS-START-WITHOUT-RECEIPT':
            subprocess.run(['hc', '--json', *command], stdout=subprocess.DEVNULL, check=True, timeout=8)
            print('DELEGATION RECEIPT DISCARDED', flush=True)
            continue
        started = hc(*command)
        launch = 'DELEGATED' if message == 'HOS-START-PINNED-WORKER' else 'REBOUND'
        print(f'{launch} ADDRESS {started["address"]}', flush=True)
    if role == 'child' and message == 'HOS-REVERSE-PROBE':
        expected_core, expected_id = sys.argv[2:]
        parent = hc('get', os.environ['HC_TERMINAL_ID'])['parent']
        if not isinstance(parent, str) or not re.fullmatch(r'[a-zA-Z0-9._-]+/' + expected_id, parent):
            raise RuntimeError(f'no qualified native parent: {parent!r}')
        # The dialed-in core can also be addressed by its exact native core ID.
        # Resolve the address returned by the launch and the exact core route.
        exact = f'{expected_core}/{expected_id}'
        by_parent = hc('get', parent)
        by_core = hc('get', exact)
        if by_parent != by_core or by_core['labels'] != {'fixture': 'source'}:
            raise RuntimeError('reported parent did not resolve to the original source')
        print(f'NATIVE PARENT {parent}', flush=True)
        hc('send', exact, 'HOS-NATIVE-RESULT', '--if', 'idle')
        print('REPLY SUBMITTED', flush=True)
"""

INSTALLED_RUNTIME = ("hos", "hos-dash", "hos-supervisor")
PRIVATE_RUNTIME = Path("/tmp/installed-hos")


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

        def screen(env, address):
            return native(env, "read", address, "--lines", "30")["text"]

        def await_screen(env, address, marker):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                result = screen(env, address)
                if marker in result:
                    return result
                time.sleep(0.05)
            raise RuntimeError(f"private terminal {address} did not print {marker!r}; screen was {result!r}")

        def stop(env):
            if Path(env["HC_SOCKET"]).is_socket():
                native(env, "server", "stop")

        for env in (source_env, destination_env):
            native(env, "server", "start")
            fail_unless(Path(env["HC_SOCKET"]).is_socket(), "private Herdr core socket is missing")
            stack.callback(stop, env)

        source_core = native(source_env, "server", "status")["core"]["id"]
        destination_core = native(destination_env, "server", "status")["core"]["id"]
        fail_unless(source_core != destination_core
                    and all(isinstance(core, str) and re.fullmatch(r"[a-f0-9]{32}", core)
                            for core in (source_core, destination_core)),
                    "the fixture did not start two independent Herdr cores")

        terminal_probe = root / "terminal-probe.py"
        terminal_probe.write_text(TERMINAL_PROBE)

        def collision(env, label, *probe_args, name="same-name"):
            return json.loads(run(env, "run", "--json", "--bg", "--no-parent", "--no-notify",
                                  "--name", name, "--label", f"fixture={label}",
                                  "--cwd", env["HOME"], "--", sys.executable, "-u", str(terminal_probe),
                                  label, *probe_args))["address"]

        left = collision(source_env, "source", "peer", destination_env["HOME"], source_core)
        right = collision(destination_env, "destination")
        fail_unless(left == right and re.fullmatch(r"t[0-9a-z]+", left), "the two private terminal IDs did not collide")

        # The installed hc generates the destination shell line. Run it verbatim
        # with the other scratch environment and leave its transport bytes alone.
        via = root / "peer-via.py"
        partition = args.partition or args.partial_edits
        ssh_transport = None
        if args.private_linux_ssh:
            from private_hc_linux_ssh import PrivateLinuxSSH
            ssh_transport = PrivateLinuxSSH(root / "ssh")
            stack.callback(ssh_transport.stop)
            ssh_transport.start("original")
        if partition or args.peer_restart or args.stop_reconnect or ssh_transport is not None:
            from private_hc_delegation import install_partition_peer
            install_partition_peer(via, destination_env, ssh=ssh_transport.command if ssh_transport is not None else None)
        else:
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
        await_screen(source_env, left, "READY source")
        await_screen(source_env, qualified, "READY destination")
        native(source_env, "send", qualified, "HOS-DESTINATION-ONLY")
        wanted = "RECEIVED destination HOS-DESTINATION-ONLY"
        fail_unless(await_screen(source_env, qualified, wanted).count(wanted) == 1
                    and screen(destination_env, right).count(wanted) == 1
                    and "HOS-DESTINATION-ONLY" not in screen(source_env, left),
                    "the qualified send reached the wrong terminal or was delivered more than once")

        denied = subprocess.run([args.hc, "--json", "get", f"{source_core}/{left}"], env=destination_env,
                                cwd=destination_env["HOME"], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=8)
        fail_unless(denied.returncode != 0 and "may only reach the terminals here that started its own" in denied.stderr,
                    "the destination could reach the source without a native parent grant")

        if (args.delegation or partition or args.peer_restart or args.stop_reconnect or args.source_restart
                or args.spawn_receipt_loss or ssh_transport is not None):
            from private_hc_delegation import delegation
            return delegation(root, source_env, destination_env, source_core, destination_core, left, right,
                              run, native, collision, screen, await_screen, partition=partition,
                              peer_restart=args.peer_restart, stop_reconnect=args.stop_reconnect,
                              installed_runtime=args.installed_hos, partial_edits=args.partial_edits,
                              source_restart=args.source_restart, spawn_receipt_loss=args.spawn_receipt_loss,
                              operator_reconcile=args.operator_reconcile, ssh_transport=ssh_transport,
                              finish_before_reconcile=args.finish_before_reconcile, replace_before_reconcile=args.replace_before_reconcile)

        native(source_env, "send", left, "HOS-START-CHILD")
        launched = await_screen(source_env, left, "CHILD ADDRESS ")
        match = re.search(r"(?m)^CHILD ADDRESS (peer/(t[0-9a-z]+))\s*$", launched)
        fail_unless(match and match[2] != right, "the native launch returned no distinct destination child")
        child, child_id = match.groups()
        child_on_source = native(source_env, "get", child)
        child_on_destination = native(destination_env, "get", child_id)
        fail_unless(child_on_source["parent"] == left
                    and child_on_destination["address"] == child_id
                    and child_on_destination["labels"] == {"fixture": "child"}
                    and all(child_on_destination[key] == child_on_source[key] for key in ("pid", "cwd", "labels")),
                    "the forwarded native child lacked exact origin or destination identity")
        await_screen(source_env, child, "READY child")
        native(source_env, "send", child, "HOS-REVERSE-PROBE")
        child_screen = await_screen(source_env, child, "REPLY SUBMITTED")
        receipt = f'RECEIVED source <hc from="{child}">HOS-NATIVE-RESULT</hc>'
        parent_screen = await_screen(source_env, left, receipt)
        match = re.search(r"(?m)^NATIVE PARENT (\S+)\s*$", child_screen)
        final_right = native(destination_env, "get", right)
        fail_unless(match and match[1] == child_on_destination["parent"]
                    and parent_screen.count(receipt) == 1
                    and "HOS-NATIVE-RESULT" not in screen(destination_env, right)
                    and await_screen(source_env, qualified, wanted).count(wanted) == 1
                    and all(final_right[key] == direct_right[key] for key in ("state", "pid", "cwd", "labels")),
                    "the callback did not reach precisely the original parent")
        return {"hc": run(source_env, "-V"), "source_core": source_core, "destination_core": destination_core,
                "terminal_id_on_both_cores": left, "qualified_destination": qualified,
                "source_label": direct_left["labels"]["fixture"], "routed_label": routed_right["labels"]["fixture"],
                "destination_identity_verified": True, "destination_send_verified": True,
                "child": child, "child_view_of_parent": match[1],
                "reverse_read_denied_before_launch": True,
                "reverse_receipt_from": child, "reverse_parent_verified": True,
                "same_address_destination_untouched_by_callback": True, "verified": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True, help="absolute path to the installed Herdr-core executable")
    parser.add_argument("--delegation", action="store_true", help="exercise one revision-pinned disposable remote worker")
    fault = parser.add_mutually_exclusive_group()
    fault.add_argument("--partition", action="store_true", help="disconnect the private pipe during approved delegation")
    fault.add_argument("--partial-edits", action="store_true", help="preserve one approved partial edit across a private cut")
    fault.add_argument("--peer-restart", action="store_true", help="replace the destination core behind the private pipe")
    fault.add_argument("--source-restart", action="store_true", help="reconcile a pending Stop after replacing the source core")
    fault.add_argument("--stop-reconnect", action="store_true", help="reconcile a scoped native Stop across private pipe loss")
    fault.add_argument("--spawn-receipt-loss", action="store_true", help="recover a committed native spawn without its reply")
    fault.add_argument("--private-linux-ssh", action="store_true",
                       help="verify pinned native delegation across private Linux SSH host-key replacement")
    parser.add_argument("--operator-reconcile", action="store_true", help="use the HOS operator command for spawn recovery")
    parser.add_argument("--finish-before-reconcile", action="store_true",
                        help="let the approved remote worker exit naturally before recovery")
    parser.add_argument("--replace-before-reconcile", action="store_true",
                        help="replace the original private source before recovering the pending spawn")
    parser.add_argument("--installed-hos", type=Path, help="directory containing the installed HOS scripts to verify")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not Path(args.hc).is_absolute():
        parser.error("use an absolute installed hc path")
    if args.installed_hos is not None and (not args.partition or not args.installed_hos.is_absolute()):
        parser.error("--installed-hos requires --partition and an absolute directory")
    if args.operator_reconcile and not args.spawn_receipt_loss:
        parser.error("--operator-reconcile requires --spawn-receipt-loss")
    if args.finish_before_reconcile and not args.operator_reconcile:
        parser.error("--finish-before-reconcile requires --operator-reconcile")
    if args.replace_before_reconcile and not args.finish_before_reconcile:
        parser.error("--replace-before-reconcile requires --finish-before-reconcile")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--tmpfs", "/run"]
        if args.private_linux_ssh:
            argv += ["--dir", "/run/sshd"]
        if args.installed_hos is not None:
            argv += ["--dir", str(PRIVATE_RUNTIME)]
            for name in INSTALLED_RUNTIME:
                try:
                    source = (args.installed_hos / name).resolve(strict=True)
                except OSError as error:
                    parser.error(f"installed runtime is incomplete: {error}")
                if not source.is_file():
                    parser.error(f"installed runtime entry {name} must be a regular file")
                argv += ["--ro-bind", str(source), str(PRIVATE_RUNTIME / name)]
        argv += ["--", sys.executable, "-B", str(Path(__file__).resolve()), "--hc", args.hc,
                "--outside-netns", os.readlink("/proc/self/ns/net")]
        if args.delegation:
            argv.append("--delegation")
        if args.partition:
            argv.append("--partition")
        if args.partial_edits:
            argv.append("--partial-edits")
        if args.peer_restart:
            argv.append("--peer-restart")
        if args.source_restart:
            argv.append("--source-restart")
        if args.stop_reconnect:
            argv.append("--stop-reconnect")
        if args.spawn_receipt_loss:
            argv.append("--spawn-receipt-loss")
        if args.private_linux_ssh:
            argv.append("--private-linux-ssh")
        if args.operator_reconcile:
            argv.append("--operator-reconcile")
        if args.finish_before_reconcile:
            argv.append("--finish-before-reconcile")
        if args.replace_before_reconcile:
            argv.append("--replace-before-reconcile")
        if args.installed_hos is not None:
            argv += ["--installed-hos", str(PRIVATE_RUNTIME)]
        return subprocess.run(argv, timeout=50).returncode
    result = probe(args)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] else 2


if __name__ == "__main__":
    sys.exit(main())
