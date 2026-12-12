#!/usr/bin/env python3
"""Verify one managed scope enrollment with native Herdr and zero model requests."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from unittest.mock import patch

from private_hos_activation import CLOUD, LOCAL, PROJECT, load_launcher, probe


def activate(checkout, _env, _native, controller, launcher):
    controller("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "private-linux-scope")
    return launcher.main(["--project", PROJECT, "launch", "--source", "codex", "--cloud-holder", CLOUD,
                          "--generation", "1", "--local-holder", LOCAL, "--worktree", str(checkout),
                          "--linux-scope", "--wait", "12"])


def run(args):
    anchored = {}

    def evidence(root, _worker, env, native, _controller, attempt):
        launcher = load_launcher()
        intent_path = root / "supervisor" / "launches" / (attempt["id"] + ".json")
        intent = launcher.scoped_json(intent_path)
        row = native("get", attempt["terminal"], "--json")
        # The probe uses its own runtime; use the recorded path layout by loading
        # the same HOS module with the probe's environment for the lookup.
        with patch.dict(os.environ, env, clear=True):
            hos = launcher.load_hos()
        record = launcher.assignment(hos, attempt["launch_name"])
        launcher.verify_scope_witness(intent_path, intent, row, child=record)
        witness = launcher.scoped_json(launcher.scope_witness_path(intent_path))
        anchored.update(unit=witness["unit"], cgroup=witness["cgroup"])
        return {"witness_verified": True, "native_pid_matches": row["pid"] == witness["pid"],
                "opencode_child_in_scope": record["pid"] != row["pid"]}

    result = probe(args, after_activation=evidence, evidence_key="linux_scope", launch_activation=activate)
    if result["verified"]:
        launcher = load_launcher()
        location = Path(anchored["cgroup"])
        cgroup = launcher.CGROUP_ROOT / location.relative_to("/")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            properties = launcher.scope_properties(anchored["unit"])
            if properties["ActiveState"] == "inactive" and not cgroup.exists():
                result["linux_scope"]["cgroup_released"] = True
                break
            time.sleep(.05)
        else:
            raise RuntimeError("private activated scope did not release after native core stopped")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True, type=Path)
    parser.add_argument("--opencode", required=True, type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not all(path.is_absolute() for path in (args.hc, args.opencode)):
        parser.error("use absolute installed executable paths")
    if args.outside_netns is None:
        sandbox = shutil.which("bwrap")
        if not sandbox:
            parser.error("Bubblewrap is required")
        runtime = Path("/run/user") / str(os.getuid())
        bus = str(runtime / "bus")
        manager = str(runtime / "systemd" / "private")
        # Keep the host PID namespace for systemd scope enrollment, and expose
        # only the local manager sockets from the host user runtime.
        command = [sandbox, "--die-with-parent", "--new-session", "--unshare-net", "--unshare-ipc",
                   "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                   "--tmpfs", "/run/user", "--dir", str(runtime), "--ro-bind", bus, bus,
                   "--dir", str(runtime / "systemd"), "--ro-bind", manager, manager,
                   "--", sys.executable, "-B", str(Path(__file__).resolve()), "--hc", str(args.hc),
                   "--opencode", str(args.opencode), "--outside-netns", os.readlink("/proc/self/ns/net")]
        return subprocess.run(command, timeout=60).returncode
    args.hc, args.opencode, args.scoped = str(args.hc), str(args.opencode), False
    result = run(args)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
