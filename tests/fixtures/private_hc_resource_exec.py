#!/usr/bin/env python3
"""Verify one-shot resource read attribution over private native Herdr routes."""

import argparse
import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import time

from private_hc_delegation import install_partition_peer, wait_for
from private_hc_routing import core_env, fail_unless


MAX_RPC_BYTES = 16384
DEADLINE = 4
REPORTER = """
import json
import os
import subprocess
import sys
import time

state = json.loads(subprocess.check_output(
    ['hc', 'server', 'status', '--json'], timeout=1, stdin=subprocess.DEVNULL,
))
print(json.dumps({
    'version': 1,
    'nonce': sys.argv[1],
    'core': state['core']['id'],
    'observed_unix_ms': time.time_ns() // 1_000_000,
    'total_memory_bytes': os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE'),
}))
"""


def rpc(path, method, params, deadline=None):
    end = deadline if deadline is not None else time.monotonic() + DEADLINE
    request = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(max(.001, end - time.monotonic()))
        connection.connect(path)
        connection.sendall(json.dumps(request).encode() + b"\n")
        raw = bytearray()
        while not raw.endswith(b"\n") and len(raw) <= MAX_RPC_BYTES and time.monotonic() < end:
            connection.settimeout(max(.001, end - time.monotonic()))
            if not (part := connection.recv(MAX_RPC_BYTES + 1 - len(raw))):
                break
            raw.extend(part)
    fail_unless(len(raw) <= MAX_RPC_BYTES and raw.endswith(b"\n"), "oversized or incomplete Herdr reply")
    reply = json.loads(raw)
    fail_unless(reply.get("jsonrpc") == "2.0" and type(reply.get("id")) is int and reply["id"] == 1,
                "unexpected Herdr reply identity")
    return reply


def select_peer(machines, pin):
    matched = [row for row in machines if row.get("name") == pin["name"]]
    if len(matched) != 1:
        return None
    row, = matched
    return row if all(row.get(key) == value for key, value in pin.items()) else None


def decode_sample(result, nonce, peer):
    fail_unless(type(result.get("code")) is int and result["code"] == 0
                and result.get("signal") is None and result.get("timed_out") is False
                and result.get("truncated") is False and result.get("stderr") == "",
                "native reporter did not succeed")
    raw = base64.b64decode(result["stdout"], validate=True)
    fail_unless(0 < len(raw) <= 1024, "resource reply outside size bound")
    sample = json.loads(raw)
    fail_unless(isinstance(sample, dict)
                and sample.keys() == {"version", "nonce", "core", "observed_unix_ms", "total_memory_bytes"}
                and type(sample["version"]) is int and sample["version"] == 1
                and sample["nonce"] == nonce and sample["core"] == peer
                and type(sample["observed_unix_ms"]) is int and sample["observed_unix_ms"] > 0
                and type(sample["total_memory_bytes"]) is int and 0 < sample["total_memory_bytes"] <= 1 << 50,
                "sample failed schema, nonce or destination core check")
    return sample


def fresh_sample(call, pin):
    """Require the registered connection twice and ask the exact core once."""
    deadline = time.monotonic() + DEADLINE
    before = select_peer(call("machine.list", {}, deadline)["result"]["machines"], pin)
    if not before or before.get("state") != "connected":
        return None
    nonce = secrets.token_hex(16)
    result = call("machine.exec", {
        "on": pin["id"], "argv": [sys.executable, "-I", "-S", "-c", REPORTER, nonce], "timeout": 2,
    }, deadline)
    if "error" in result:
        return None
    after = select_peer(call("machine.list", {}, deadline)["result"]["machines"], pin)
    if after != before or time.monotonic() > deadline:
        return None
    return decode_sample(result["result"], nonce, pin["id"]), result["result"]


def probe(hc, outside_netns):
    fail_unless(outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "resource fixture requires private loopback and no accelerator nodes")
    with tempfile.TemporaryDirectory(prefix="hc-resource-exec-") as directory, ExitStack() as stack:
        root = Path(directory)
        source = core_env(root / "source", hc)
        destination = core_env(root / "destination", hc)
        replacement = core_env(root / "replacement", hc)

        def native(env, *args):
            return json.loads(sp.check_output([hc, *args, "--json"], env=env, cwd=env["HOME"], timeout=8,
                                              stdin=sp.DEVNULL))

        for env in (source, destination, replacement):
            native(env, "server", "start")
            stack.callback(native, env, "server", "stop")
        destination_id = native(destination, "server", "status")["core"]["id"]
        replacement_id = native(replacement, "server", "status")["core"]["id"]
        fail_unless(re.fullmatch(r"[a-f0-9]{32}", destination_id) and replacement_id != destination_id,
                    "private cores were not distinct")
        via = root / "peer-via.py"
        install_partition_peer(via, destination)
        target = shlex.join([sys.executable, str(via)])
        peer = native(source, "machine", "add", "--name", "peer", "--via", target)
        pin = {"name": "peer", "id": destination_id, "target": target, "via": True, "session": None}
        fail_unless(all(peer.get(key) == value for key, value in pin.items()),
                    "native registration differs from the exact approved route")

        scripts = Path(__file__).resolve().parents[2] / "scripts"
        launcher = scripts / "hos"
        (root / "source" / "bin" / "hos").symlink_to(launcher)

        def product(expected=0):
            command = [sys.executable, "-B", str(launcher), "status", "--remote-resources", "peer", destination_id]
            result = sp.run(command, env=source, cwd=source["HOME"], capture_output=True, timeout=8, stdin=sp.DEVNULL)
            fail_unless(result.returncode == expected and not result.stderr,
                        "the exact private HOS resource command did not return the expected status")
            row = json.loads(result.stdout)
            fail_unless((row["source"], row["peer"], row["core"], row["resource_state"]) ==
                        ("herdr", "peer", destination_id, "unavailable" if expected else "observed"),
                        "the HOS resource response did not bind the exact peer and core")
            counters = row["resources"]
            if expected:
                fail_unless(counters is None, "the failed HOS resource query exposed a sample")
            else:
                fields = {"observed_unix_ms", "total_memory_bytes", "available_memory_bytes"}
                fail_unless(counters.keys() == fields and all(type(value) is int for value in counters.values())
                            and 0 <= counters["available_memory_bytes"] <= counters["total_memory_bytes"]
                            and counters["total_memory_bytes"] > 0 and counters["observed_unix_ms"] > 0,
                            "the HOS resource command did not return typed Linux counters")
            return counters

        def display(counters=None, *, core=destination_id, connected=True):
            commands = ([sys.executable, "-B", str(launcher), "status"], [str(scripts / "hos-dash")])
            options = ["--remote-memory", "peer", core] if core else []
            if counters is None:
                status = "host memory unavailable"
            else:
                total = counters["total_memory_bytes"] / (1 << 30)
                status = f"of {total:.1f} GiB available"
            for command in commands:
                result = sp.run([*command, *options], env=source, cwd=source["HOME"],
                                capture_output=True, timeout=15, stdin=sp.DEVNULL, text=True)
                lines = result.stdout.splitlines()
                fail_unless(result.returncode == 0 and
                            any(line.startswith(f"remote: {worker} resource-worker ") for line in lines) == connected,
                            f"unexpected inventory for {worker}: "
                            f"{[line for line in lines if line.startswith('remote:')]}")
                if core:
                    summary = [line for line in lines if line.startswith(f"remote: peer ({core})")]
                    matches = len(summary) == 1 and summary[0].endswith(status)
                else:
                    matches = not any("host memory" in line for line in lines if line.startswith("remote:"))
                fail_unless(matches,
                            "the human status or dashboard did not show the expected pinned memory state")

        attempts = []

        def call(method, params, deadline=None):
            if method == "machine.exec":
                attempts.append(params["on"])
            return rpc(source["HC_SOCKET"], method, params, deadline)

        def peer_state():
            row, = call("machine.list", {})["result"]["machines"]
            return row

        wait_for(lambda: peer_state()["state"] == "connected", "original resource route unavailable")
        idle = r"import time; print('\033]7501;state=idle:app=resource-fixture\033\\', end='', flush=True); time.sleep(60)"
        worker = native(source, "run", "--bg", "--on", "peer", "--no-parent", "--no-notify",
                        "--name", "resource-worker", "--", sys.executable, "-c", idle)["address"]
        fail_unless(re.fullmatch(r"peer/t[0-9a-z]+", worker), "resource fixture worker is outside the pinned peer")
        wait_for(lambda: any(row.get("address") == worker and row.get("state") == "live"
                             for row in call("terminal.list", {})["result"]["terminals"]),
                 "the source inventory has not observed the native remote worker")
        fail_unless(fresh_sample(call, {**pin, "target": target + " wrong-route"}) is None and not attempts,
                    "matching peer name and core could bypass the approved transport pin")
        first, old_result = fresh_sample(call, pin)
        first_hos = product()
        display(first_hos)
        display(core=replacement_id)
        display(core=None)
        fail_unless(first["core"] == destination_id and len(attempts) == 1, "first sample was not attributed")

        cut = root / "partition-peer"
        cut.touch()
        wait_for((root / "partition-observed").is_file, "private transport was not cut")
        wait_for(lambda: peer_state()["state"] != "connected", "private transport remained connected")
        fail_unless(fresh_sample(call, pin) is None and len(attempts) == 1,
                    "a partition reused a sample or dispatched a query")
        product(1)
        display(connected=False)
        cut.unlink()
        wait_for(lambda: peer_state()["state"] == "connected", "original core did not reconnect")
        second, _ = fresh_sample(call, pin)
        second_hos = product()
        display(second_hos)
        fail_unless(second_hos["total_memory_bytes"] == first_hos["total_memory_bytes"]
                    and second_hos["observed_unix_ms"] > first_hos["observed_unix_ms"],
                    "the HOS command did not obtain a new memory sample from the same reconnected core")
        try:
            decode_sample(old_result, second["nonce"], destination_id)
        except RuntimeError:
            pass
        else:
            raise RuntimeError("an old sample answered a fresh challenge")
        fail_unless(second["nonce"] != first["nonce"]
                    and second["total_memory_bytes"] == first["total_memory_bytes"] and len(attempts) == 2,
                    "fresh sample did not return from the same destination")

        (root / "partition-observed").unlink()
        cut.touch()
        wait_for((root / "partition-observed").is_file, "private transport did not cut again")
        install_partition_peer(via, replacement)
        cut.unlink()

        def refused_replacement():
            row = peer_state()
            return row["state"] == "unreachable" and replacement_id in row.get("why", "")

        wait_for(refused_replacement, "native transport did not reject the changed destination core")
        fail_unless(fresh_sample(call, pin) is None and attempts == [destination_id] * 2,
                    "the resource query accepted a replacement")
        product(1)
        display(connected=False)
        return {"herdr_version": native(source, "server", "status")["version"],
                "linux_hos_cli_samples": 2, "linux_hos_cli_refused_disconnected_and_replaced_peer": True,
                "linux_hos_status_and_dashboard": ["observed", "unavailable", "observed", "unavailable"],
                "default_display_inventory_only": True, "failed_sample_preserved_connected_worker": True,
                "accepted_samples": 2, "peer_pinned_by_core_id": True, "private_partition_unavailable": True,
                "reattached_original_core": True, "replayed_response_refused": True,
                "changed_core_refused": True, "transport_pin_mismatch_refused": True,
                "model_requests": 0, "native_document_used": False,
                "physical_mac_sample": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True, type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.hc.is_absolute():
        parser.error("use the absolute Herdr core executable")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return sp.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                       "--clearenv", "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                       "--tmpfs", "/run", "--", sys.executable, "-B", str(Path(__file__).resolve()),
                       "--hc", str(args.hc), "--outside-netns", os.readlink("/proc/self/ns/net")], timeout=45).returncode
    result = probe(str(args.hc), args.outside_netns)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
