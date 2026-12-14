#!/usr/bin/env python3
"""Verify HOS remote memory on two disposable cores across pinned OpenSSH."""

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import uuid

from private_hc_delegation import install_partition_peer, resource_rpc, wait_for
from private_hc_routing import TERMINAL_PROBE, core_env, fail_unless


ROOT = Path(__file__).resolve().parents[2]


def command(argv, *, env=None, data=b"", expect=0):
    result = subprocess.run(argv, env=env, input=data, capture_output=True, timeout=16)
    fail_unless(result.returncode == expect,
                f"{Path(argv[0]).name} returned {result.returncode}: {result.stderr[-400:].decode(errors='replace')}")
    return result.stdout.decode().strip()


@contextmanager
def linux_destination(hc, host, scratch_state):
    """Prepare private Linux SSH scratch with the same locally verified native executable."""
    hc_version = command([hc, "--version"])
    ssh = ["/usr/bin/ssh", "-T", "-S", "none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=5", "-o", "ClearAllForwardings=yes",
           "-o", "ForwardAgent=no", host]

    def remote(*argv, data=b"", expect=0):
        return command([*ssh, shlex.join(map(str, argv))], data=data, expect=expect)

    fail_unless(remote("uname", "-s", "-m") == "Linux x86_64", "the approved peer is not Linux x86_64")
    local_machine = hashlib.sha256(Path("/etc/machine-id").read_bytes()).hexdigest()
    remote_machine = remote("sha256sum", "/etc/machine-id").split()[0]
    fail_unless(re.fullmatch(r"[a-f0-9]{64}", remote_machine) and remote_machine != local_machine,
                "the approved peer did not prove a distinct host")

    destination = Path("/tmp") / ("hos-cross-" + uuid.uuid4().hex)
    remote("mkdir", "-m", "700", destination)
    try:
        remote("mkdir", "-m", "700", *(destination / name for name in
                                          ("bin", "home", "config", "state", "data", "cache", "run")))
        remote_hc = destination / "bin/hc"
        native_binary = hc.read_bytes()
        remote("/bin/sh", "-eu", "-c", 'umask 077; cat > "$1"; chmod 700 "$1"', "sh", remote_hc, data=native_binary)
        fail_unless(remote("sha256sum", remote_hc).split()[0] == hashlib.sha256(native_binary).hexdigest()
                    and remote(remote_hc, "--version") == hc_version,
                    "the staged remote native executable differs")
        remote("ln", "-s", "hc", destination / "bin/herdr-core")
        destination_env = {"HOME": str(destination / "home"), "PATH": f"{destination / 'bin'}:/usr/bin:/bin",
                           "TERM": "xterm-256color", "LANG": "C.UTF-8", "HC_SOCKET": str(destination / "core.sock"),
                           "HC_SESSION": "cross-" + destination.name[-16:], "HC_DRAFT_MS": "0"}
        for key, name in (("CONFIG_HOME", "config"), ("STATE_HOME", "state"), ("DATA_HOME", "data"),
                          ("CACHE_HOME", "cache"), ("RUNTIME_DIR", "run")):
            destination_env["XDG_" + key] = str(destination / name)
        yield destination, destination_env, ssh, remote
    finally:
        fail_unless(not scratch_state["core_may_be_live"], f"private Linux stop unverified, scratch retained at {destination}")
        remote("test", "!", "-S", destination / "core.sock")
        remote("rm", "-rf", "--", destination)
        remote("test", "!", "-e", destination)


def run_probe(hc, host, installed):
    for name in ("hos", "hos-dash"):
        fail_unless((installed / name).read_bytes() == (ROOT / "scripts" / name).read_bytes(),
                    f"installed {name} differs from reviewed source")
    hc_version = command([hc, "--version"])

    with tempfile.TemporaryDirectory(prefix="hc-cross-") as temporary, ExitStack() as stack:
        root = Path(temporary)
        scratch_state = {"core_may_be_live": False}
        destination, destination_env, ssh, remote = stack.enter_context(linux_destination(hc, host, scratch_state))
        remote_hc = destination / "bin/hc"
        probe = destination / "terminal-probe.py"
        remote("/bin/sh", "-eu", "-c", 'umask 077; cat > "$1"', "sh", probe, data=TERMINAL_PROBE.encode())

        def remote_native(*argv):
            raw = remote("/usr/bin/env", "-i", *(f"{key}={value}" for key, value in destination_env.items()),
                         remote_hc, "--json", *argv)
            return json.loads(raw)

        pids = []

        def stop_destination():
            fail_unless(remote_native("server", "stop").get("stopped") is True, "private Linux core did not confirm shutdown")
            remote("test", "!", "-S", destination_env["HC_SOCKET"])
            for pid in pids:
                remote("/bin/ps", "-p", str(pid), "-o", "pid=", expect=1)
            scratch_state["core_may_be_live"] = False

        scratch_state["core_may_be_live"] = True
        started = remote_native("server", "start")
        stack.callback(stop_destination)
        pids.append(started["pid"])
        destination_status = remote_native("server", "status")
        fail_unless(destination_status["pid"] == started["pid"], "private Linux daemon changed after startup")
        destination_core = destination_status["core"]["id"]
        source_env = core_env(root / "source", hc)
        (root / "source/bin/hos").symlink_to(installed / "hos")

        def native(*argv):
            return json.loads(command([hc, "--json", *argv], env=source_env))

        native("server", "start")

        def stop_source():
            native("server", "stop")
            fail_unless(not Path(source_env["HC_SOCKET"]).is_socket(), "private source socket survived cleanup")

        stack.callback(stop_source)
        source_core = native("server", "status")["core"]["id"]
        fail_unless(source_core != destination_core and all(re.fullmatch(r"[a-f0-9]{32}", value)
                    for value in (source_core, destination_core)), "independent private Herdr cores were not observed")

        local_probe = root / "terminal-probe.py"
        local_probe.write_text(TERMINAL_PROBE)
        collision = ("run", "--bg", "--no-parent", "--no-notify", "--name", "same-name", "--cwd")
        local_address = native(*collision, source_env["HOME"], "--", "/usr/bin/python3", "-u", local_probe, "source")["address"]
        remote_address = remote_native(*collision, destination_env["HOME"], "--", "/usr/bin/python3", "-u", probe,
                                       "destination")["address"]
        fail_unless(local_address == remote_address, "the two private native terminal identifiers did not collide")
        original_local = native("get", local_address)
        original = remote_native("get", remote_address)
        fail_unless(original_local["state"] == original["state"] == "live", "private terminals did not start live")
        pids.append(original["pid"])
        via = root / "peer-via.py"
        install_partition_peer(via, destination_env, ssh=ssh)
        via_command = shlex.join((sys.executable, str(via)))
        native("machine", "add", "--name", "peer", "--via", via_command, "--session", destination_env["HC_SESSION"])

        def machine():
            peer, = resource_rpc(source_env["HC_SOCKET"], "machine.list", {})["result"]["machines"]
            return peer

        qualified = f"peer/{remote_address}"

        def verify_worker():
            found = native("get", qualified)
            own = native("get", local_address)
            peer = machine()
            baseline_fields = ("state", "pid", "cwd", "labels", "argv")
            remote_changes = [key for key in baseline_fields if found[key] != original[key]]
            local_changes = [key for key in baseline_fields if own[key] != original_local[key]]
            fail_unless(peer["state"] == "connected" and peer["id"] == destination_core
                        and (own["address"], found["address"]) == (local_address, qualified)
                        and not remote_changes and not local_changes,
                        f"native route or terminal changed (state={peer['state']}, source={local_changes}, "
                        f"destination={remote_changes})")
            return peer

        peer = verify_worker()
        pin = {"source_core": source_core, "peer": "peer", "core": destination_core,
               "route": [peer["target"], peer["via"], peer.get("session")]}
        pin_path = root / "approved-route.json"
        pin_path.write_text(json.dumps(pin))
        wrong_pin = root / "wrong-route.json"
        wrong_pin.write_text(json.dumps({**pin, "route": ["another-transport", *pin["route"][1:]]}))
        for route_file in (pin_path, wrong_pin):
            route_file.chmod(0o600)
        mem_total = int(remote("awk", '$1 == "MemTotal:" { print $2 }', "/proc/meminfo")) * 1024
        host_config = root / "dashboard-host.env"
        dashboard_env = dict(source_env, HOS_HOST_ENV=str(host_config))

        def dashboard_sample(path, *, available):
            setting = f"HOS_DASH_REMOTE_HOST={shlex.quote(str(path))}\n" if path else ""
            host_config.write_text(setting)
            host_config.chmod(0o600)
            lines = command([installed / "hos-dash"], env=dashboard_env).splitlines()
            rows = [line for line in lines if line.startswith("remote:")]
            fail_unless(all(peer["target"] not in line for line in rows),
                        "the dashboard exposed the private transport")
            if available:
                expected_total = f"of {mem_total / (1 << 30):.1f} GiB available"
                fail_unless(any(expected_total in line and "GiB available" in line for line in rows),
                            "the configured dashboard did not show the verified host total")
            else:
                fail_unless(not any("GiB available" in line for line in rows),
                            "the dashboard displayed memory without the approved live route")
                if path:
                    fail_unless(any("host memory unavailable" in line for line in rows),
                                "the refused dashboard did not report unavailable host memory")
                else:
                    fail_unless(not any("host memory" in line for line in rows),
                                "the unconfigured dashboard queried memory")

        def sample(path, available):
            args = ("peer", destination_core, "--remote-route-pin", path)
            reading = json.loads(command([installed / "hos", "status", "--remote-resources", *args], env=source_env,
                                         expect=0 if available else 1))
            fail_unless((reading["peer"], reading["core"], reading["resource_state"])
                        == ("peer", destination_core, "observed" if available else "unavailable"),
                        "HOS attributed memory to the wrong route or carried a stale sample")
            counts = reading["resources"]
            if available:
                fail_unless(counts["total_memory_bytes"] == mem_total
                            and 0 <= counts["available_memory_bytes"] <= mem_total,
                            "the sampled total does not match the independent destination reading")
            else:
                fail_unless(counts is None, "a refused or disconnected route exposed memory")
            for operation in ([installed / "hos", "status"], [installed / "hos-dash"]):
                lines = command([*operation, "--remote-memory", *args], env=source_env).splitlines()
                rows = [line for line in lines if line.startswith(f"remote: peer ({destination_core})")]
                fail_unless(len(rows) == 1 and (" GiB available" in rows[0]) == available
                            and ("host memory unavailable" in rows[0]) != available
                            and peer["target"] not in rows[0], "the human overview does not match the memory status")
            return counts

        dashboard_sample(None, available=False)
        first = sample(pin_path, True)
        dashboard_sample(pin_path, available=True)
        sample(wrong_pin, False)
        dashboard_sample(wrong_pin, available=False)
        cut, lost = (root / name for name in ("partition-peer", "partition-observed"))
        cut.touch()
        wait_for(lost.is_file, "private SSH relay did not close")
        wait_for(lambda: machine()["state"] != "connected", "native peer did not disconnect")
        sample(pin_path, False)
        dashboard_sample(pin_path, available=False)
        remote_during_cut = remote_native("get", remote_address)
        fail_unless(remote_during_cut["pid"] == original["pid"] and remote_during_cut["state"] == "live",
                    "the original destination terminal did not survive the private transport cut")
        cut.unlink()
        wait_for(lambda: machine()["state"] == "connected", "native SSH route did not reconnect", seconds=15)
        verify_worker()
        second = sample(pin_path, True)
        dashboard_sample(pin_path, available=True)
        dashboard_sample(None, available=False)
        fail_unless(second["observed_unix_ms"] > first["observed_unix_ms"], "the reconnect reused an old memory reading")

    return {"verified": True, "hc": hc_version, "distinct_linux_hosts": True, "installed_commands_verified": True,
            "same_qualified_core_and_worker": True, "source_same_address_isolated": True,
            "host_total_memory_bytes": mem_total,
            "available_before_bytes": first["available_memory_bytes"],
            "available_after_bytes": second["available_memory_bytes"],
            "wrong_pin_and_disconnect_unavailable": True, "fresh_reconnect_sample": True,
            "ordinary_dashboard_host_memory_with_pinned_route": True,
            "ordinary_dashboard_inventory_only_after_removal": True,
            "remote_scratch_removed": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", type=Path, required=True)
    parser.add_argument("--ssh-host", required=True, help="explicit approved OpenSSH alias with a known host key")
    parser.add_argument("--installed-lib", type=Path, required=True)
    args = parser.parse_args()
    if not (args.hc.is_absolute() and args.installed_lib.is_absolute()
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,126}", args.ssh_host)):
        parser.error("use absolute executable and library paths and an approved OpenSSH alias")
    print(json.dumps(run_probe(args.hc.resolve(strict=True), args.ssh_host, args.installed_lib.resolve(strict=True)), indent=2))


if __name__ == "__main__":
    main()
