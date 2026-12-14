#!/usr/bin/env python3
"""Verify native Mac-to-Strix routing and callback on disposable Herdr cores."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess as sp
import sys
import tempfile

from private_hc_delegation import install_partition_peer, wait_for
from private_hc_routing import TERMINAL_PROBE, core_env, fail_unless


VERSION = "hc 0.1.23"
PEER = "strix"
TERMINAL_IDENTITY = ("pid", "created_ms", "cwd", "name", "labels", "argv", "state")


def command(argv, *, env=None, data=None, expect=0):
    options = {"input": data} if data is not None else {"stdin": sp.DEVNULL}
    result = sp.run(argv, env=env, capture_output=True, timeout=16, **options)
    fail_unless(expect is None or result.returncode == expect,
                f"{Path(argv[0]).name} failed ({result.returncode}): {result.stderr[-500:].decode(errors='replace')}")
    return result


def same_identity(before, after):
    return all(before[key] == after[key] for key in TERMINAL_IDENTITY)


def stop_core(native, probe, socket_path, pids):
    if probe("/bin/test", "-S", socket_path, expect=None).returncode == 0:
        fail_unless(native("server", "stop")["stopped"] is True, "private core did not acknowledge Stop")
    wait_for(lambda: probe("/bin/test", "!", "-S", socket_path, expect=None).returncode == 0,
             "private core socket survived shutdown", 6)
    for pid in pids:
        wait_for(lambda: probe("/bin/ps", "-p", str(pid), "-o", "pid=", expect=None).returncode == 1,
                 f"private process {pid} survived shutdown", 6)


def preflight(args, remote):
    local_arch = command(("/usr/bin/uname", "-s", "-m")).stdout.decode().split()
    fail_unless(local_arch == ["Darwin", "arm64"], "run the source fixture on the arm64 Mac")
    destination_arch = remote("/usr/bin/uname", "-s", "-m").stdout.decode().split()
    fail_unless(destination_arch == ["Linux", "x86_64"], "the approved Strix SSH destination must be Linux x86_64")
    local_binary = command(("/usr/bin/file", "-bL", args.source_hc)).stdout.decode()
    destination_binary = remote("/usr/bin/file", "-bL", args.destination_hc).stdout.decode()
    fail_unless("Mach-O" in local_binary and "arm64" in local_binary
                and "ELF" in destination_binary and "x86-64" in destination_binary,
                "Herdr executables must match their respective host architectures")
    fail_unless(command((args.source_hc, "--version")).stdout.decode().strip() == VERSION
                and remote(args.destination_hc, "--version").stdout.decode().strip() == VERSION,
                "both Herdr executables must match the reviewed version")
    remote("/usr/bin/python3", "-c", "import termios")


def proof(args, ssh, remote):
    with ExitStack() as cleanup:
        destination = Path(remote("/usr/bin/mktemp", "-d", "/tmp/hos-mac-strix.XXXXXXXX").stdout.decode().strip())
        fail_unless(re.fullmatch(r"/tmp/hos-mac-strix\.[a-zA-Z0-9]{8}", str(destination)),
                    "SSH did not return the exact private destination scratch path")
        paths = {f"XDG_{key}": str(destination / subdir) for key, subdir in
                 (("CONFIG_HOME", "config"), ("STATE_HOME", "state"), ("DATA_HOME", "data"),
                  ("CACHE_HOME", "cache"), ("RUNTIME_DIR", "run"))}
        peer_env = {**paths, "HOME": str(destination / "home"), "PATH": f"{destination / 'bin'}:/usr/bin:/bin",
                    "TERM": "xterm-256color", "LANG": "C.UTF-8", "HC_SOCKET": str(destination / "core.sock"),
                    "HC_SESSION": "reverse-" + destination.name.rsplit(".", 1)[1].lower(), "HC_DRAFT_MS": "0"}
        remote_pids = []

        def strix(*argv, expect=0):
            values = [f"{key}={value}" for key, value in peer_env.items()]
            result = remote("/usr/bin/env", "-i", *values, args.destination_hc, "--json", *argv, expect=expect)
            return json.loads(result.stdout) if expect == 0 else result

        def finish_strix():
            stop_core(strix, remote, peer_env["HC_SOCKET"], remote_pids)
            remote("/bin/rm", "-rf", "--", destination)
            remote("/bin/test", "!", "-e", destination)

        cleanup.callback(finish_strix)
        local = Path(tempfile.mkdtemp(prefix="hos-mac-strix-", dir="/tmp"))
        local_pids = []
        local_env = core_env(local / "source", str(args.source_hc))
        if agent_socket := os.environ.get("SSH_AUTH_SOCK"):
            local_env["SSH_AUTH_SOCK"] = agent_socket

        def local_probe(*argv, **kwargs):
            return command(argv, **kwargs)

        def source(*argv, expect=0):
            result = command((args.source_hc, "--json", *argv), env=local_env, expect=expect)
            return json.loads(result.stdout) if expect == 0 else result

        offline = local / "partition-peer"
        observed_offline = local / "partition-observed"
        relay_connected = False

        def cut_relay():
            offline.touch()
            if relay_connected:
                wait_for(observed_offline.is_file, "the connected private SSH relay did not exit", 8)

        def finish_source():
            try:
                cut_relay()
            finally:
                stop_core(source, local_probe, local_env["HC_SOCKET"], local_pids)
            shutil.rmtree(local)

        cleanup.callback(finish_source)
        remote("/bin/mkdir", "-m", "700", destination / "bin", peer_env["HOME"], *paths.values())
        for name in ("hc", "herdr-core"):
            remote("/bin/ln", "-s", args.destination_hc, destination / "bin" / name)
        local_script = local / "terminal-probe.py"
        local_script.write_text(TERMINAL_PROBE)
        strix_script = destination / "terminal-probe.py"
        remote("/bin/sh", "-ec", 'umask 077; cat > "$1"', "sh", strix_script, data=TERMINAL_PROBE.encode())

        local_pids.append(source("server", "start")["pid"])
        remote_pids.append(strix("server", "start")["pid"])
        source_core = source("server", "status")["core"]["id"]
        strix_core = strix("server", "status")["core"]["id"]
        fail_unless(source_core != strix_core and all(re.fullmatch(r"[a-f0-9]{32}", value)
                                                       for value in (source_core, strix_core)),
                    "expected distinct disposable Herdr cores")

        def collision(native, role, cwd, python, script, pids):
            row = native("run", "--bg", "--no-parent", "--no-notify", "--name", "same-name",
                         "--label", f"fixture={role}", "--cwd", cwd, "--", python, "-u", str(script), role)
            terminal = native("get", row["address"])
            pids.append(terminal["pid"])
            return terminal

        parent = collision(source, "source", local_env["HOME"], sys.executable, local_script, local_pids)
        sentinel = collision(strix, "destination", peer_env["HOME"], "/usr/bin/python3", strix_script, remote_pids)
        parent_id, sentinel_id = parent["address"], sentinel["address"]
        fail_unless(parent_id == sentinel_id and re.fullmatch(r"t[0-9a-z]+", parent_id),
                    "the independent cores did not allocate the same bare terminal address")

        via = local / "peer-via.py"
        install_partition_peer(via, peer_env, ssh=ssh)
        route = source("machine", "add", "--temp", "--name", PEER, "--via",
                       shlex.join([sys.executable, str(via)]), "--session", peer_env["HC_SESSION"])
        relay_connected = True
        fail_unless(route["id"] == strix_core, "the approved SSH transport reached another Herdr core")
        routed_sentinel = f"{PEER}/{sentinel_id}"
        routed = source("get", routed_sentinel)
        fail_unless(routed["address"] == routed_sentinel and same_identity(sentinel, routed)
                    and same_identity(parent, source("get", parent_id)),
                    "qualified lookup did not prove the exact Strix terminal and separate Mac terminal")

        def screen(native, address):
            return native("read", address, "--lines", "40")["text"]

        def await_marker(native, address, marker):
            return wait_for(lambda: (text if marker in (text := screen(native, address)) else None),
                            f"the private terminal did not print {marker!r}", 12)

        await_marker(source, parent_id, "READY source")
        await_marker(strix, sentinel_id, "READY destination")
        source("send", routed_sentinel, "HOS-STRIX-ONLY")
        marker = "RECEIVED destination HOS-STRIX-ONLY"
        fail_unless(await_marker(source, routed_sentinel, marker).count(marker) == 1
                    and screen(strix, sentinel_id).count(marker) == 1
                    and "HOS-STRIX-ONLY" not in screen(source, parent_id),
                    "the qualified message was duplicated or reached an unrelated terminal")

        original_parent = f"{source_core}/{parent_id}"
        denied = strix("get", original_parent, expect=None)
        fail_unless(denied.returncode != 0 and b"may only reach the terminals here that started its own" in denied.stderr,
                    "Strix could inspect the Mac parent without a launch grant")

        grant = ["run", "--bg", "--no-notify", "--on", PEER, "--name", "reverse-child",
                 "--label", "fixture=child", "--cwd", peer_env["HOME"], "--",
                 "/usr/bin/python3", "-u", str(strix_script), "child", source_core, parent_id]
        local_script.with_name("approved-delegation.json").write_text(json.dumps(grant))
        source("send", parent_id, "HOS-START-PINNED-WORKER")
        launched = await_marker(source, parent_id, "DELEGATED ADDRESS ")
        match = re.search(rf"(?m)^DELEGATED ADDRESS ({PEER}/(t[0-9a-z]+))\s*$", launched)
        fail_unless(match and match[2] != sentinel_id, "the forwarded launch lacked a distinct Strix child")
        child, child_id = match.groups()
        original_child = strix("get", child_id)
        remote_pids.append(original_child["pid"])
        routed_child = source("get", child)
        fail_unless(routed_child["parent"] == parent_id and routed_child["address"] == child
                    and original_child["labels"] == {"fixture": "child"} and same_identity(original_child, routed_child),
                    "the private launch did not preserve the exact Strix process and Mac parent")
        await_marker(strix, child_id, "READY child")

        cut_relay()
        relay_connected = False

        def disconnected():
            result = source("get", child, expect=None)
            return result.returncode != 0 and json.loads(result.stderr).get("error", {}).get("kind") == "unavailable"

        wait_for(disconnected, "the Mac source still reached the worker after the owned relay stopped", 12)
        fail_unless(same_identity(original_child, strix("get", child_id)),
                    "the child changed or exited during the SSH route cut")
        observed_offline.unlink()
        offline.unlink()

        def restored_child():
            result = source("get", child, expect=None)
            return json.loads(result.stdout) if result.returncode == 0 else None

        restored = wait_for(restored_child, "the private SSH route did not reconnect", 25)
        relay_connected = True
        fail_unless(restored["address"] == child and restored["parent"] == parent_id
                    and same_identity(original_child, restored)
                    and source("server", "status")["core"]["id"] == source_core
                    and strix("server", "status")["core"]["id"] == strix_core,
                    "the reconnected route substituted the worker, parent or native core")

        source("send", child, "HOS-REVERSE-PROBE")
        child_screen = await_marker(source, child, "REPLY SUBMITTED")
        receipt = f'RECEIVED source <hc from="{child}">HOS-NATIVE-RESULT</hc>'
        parent_screen = await_marker(source, parent_id, receipt)
        fail_unless(f"NATIVE PARENT {original_child['parent']}" in child_screen
                    and parent_screen.count(receipt) == 1
                    and "HOS-NATIVE-RESULT" not in screen(strix, sentinel_id)
                    and screen(strix, sentinel_id).count(marker) == 1
                    and same_identity(sentinel, strix("get", sentinel_id)),
                    "the exact native callback was absent, duplicated or sent to the same-address Strix terminal")
        cut_relay()
        relay_connected = False

    return {"version": VERSION, "source": "Darwin arm64", "destination": "Linux x86_64",
            "source_core": source_core, "destination_core": strix_core, "shared_bare_address": parent_id,
            "qualified_destination": routed_sentinel, "child": child, "child_pid": original_child["pid"],
            "qualified_send_once": True, "prelaunch_reverse_access_denied": True, "same_child_after_reconnect": True,
            "callback_once_to_original_parent": True, "private_cores_and_scratch_removed": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-hc", required=True, type=Path, help="absolute arm64 Mac Herdr binary path")
    parser.add_argument("--destination-hc", required=True, type=Path, help="absolute x86_64 Strix Herdr binary path")
    parser.add_argument("--ssh-host", required=True, help="approved Strix SSH host alias with an existing trusted key")
    parser.add_argument("--check-only", action="store_true", help="only check saved SSH trust, architecture and binary version")
    args = parser.parse_args()
    if (not args.source_hc.is_absolute() or not args.destination_hc.is_absolute()
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,126}", args.ssh_host)):
        parser.error("use absolute native binary paths and an approved SSH host alias")

    ssh = ["/usr/bin/ssh", "-T", "-S", "none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=8", "-o", "ConnectionAttempts=1",
           "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "PermitLocalCommand=no", args.ssh_host]

    def remote(*argv, **kwargs):
        return command((*ssh, shlex.join(map(str, argv))), **kwargs)

    preflight(args, remote)
    result = {"version": VERSION, "checked_only": True} if args.check_only else proof(args, ssh, remote)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
