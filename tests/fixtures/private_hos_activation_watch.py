#!/usr/bin/env python3
"""Verify one evidence-gated automatic activation on a private native Herdr core."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from unittest.mock import patch

from private_hos_activation import CLOUD, LOCAL, PROJECT, probe
from private_hos_recovery import fail_unless


def run_watch(checkout, env, native, controller, launcher):
    head = subprocess.check_output(["git", "-C", checkout, "rev-parse", "--verify", "HEAD"],
                                   env=env, text=True, timeout=5).strip()
    initial = controller("owner")
    core = native("server", "status", "--json")["core"]["id"]
    raw = controller("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "legacy-fixture")
    fail_unless(native("ls", "--all", "--json")["terminals"] == [],
                "private native core should not have a supervisor yet")
    invoke = launcher.controller
    evaluated = {}

    def observe(project, command, *args):
        response = invoke(project, command, *args)
        if command == "activation-plan" and response.get("reason") == "unverified_quota_feed":
            fail_unless("--verified-feed" in args and "scoped" not in evaluated
                        and controller("owner") == initial and native("ls", "--all", "--json")["terminals"] == [],
                        "unverified quota evidence fenced the owner or reached the native core")
            scope = hashlib.sha256(b"private-simulated-codex-account").hexdigest()
            detail = {"windows": {"primary": {"windowDurationMins": 60, "resetsAt": int(time.time()) + 3600}},
                      "exhausted": ["primary"], "reached": "rate_limit_reached"}
            scoped = controller("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "scoped-fixture",
                                "--expect-holder", CLOUD, "--expect-generation", "1", "--account-scope", scope,
                                "--detail", json.dumps(detail))
            fail_unless(scoped["id"] != raw["id"], "scoped replacement did not record separate evidence")
            evaluated["scoped"] = scoped["id"]
        if command == "activation-reserve" and response.get("status") == "reserved":
            fail_unless("--verified-feed" in args and response["attempt"]["signal_id"] == evaluated.get("scoped"),
                        "reservation did not use the exact scoped exhaustion episode")
            evaluated["reservation"] = response["attempt"]["id"]
        return response

    command = ["--project", PROJECT, "watch", "--source", "codex", "--cloud-holder", CLOUD, "--generation", "1",
               "--local-holder", LOCAL, "--worktree", str(checkout), "--revision", head, "--watch-timeout", "18",
               "--poll-interval", "1", "--wait", "12"]
    with patch.object(launcher, "controller", observe):
        result = launcher.main(command)
    owner = controller("owner")
    rows = native("ls", "--all", "--json")["terminals"]
    fail_unless(result == 0 and evaluated.get("reservation") is not None
                and (owner["state"], owner["holder"], owner["generation"]) == ("active", LOCAL, 2)
                and native("server", "status", "--json")["core"]["id"] == core and len(rows) == 1
                and rows[0]["labels"]["hos-activation"] == evaluated["reservation"],
                "watch did not activate exactly one private native local supervisor")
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
        if sandbox is None:
            parser.error("Bubblewrap is required")
        return subprocess.run([sandbox, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net",
                               "--unshare-ipc", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                               "--tmpfs", "/tmp", "--tmpfs", "/run/user", "--", sys.executable, "-B",
                               str(Path(__file__).resolve()), "--hc", str(args.hc), "--opencode", str(args.opencode),
                               "--outside-netns", os.readlink("/proc/self/ns/net")], timeout=55).returncode
    args.hc, args.opencode = str(args.hc), str(args.opencode)
    args.scoped = False
    report = probe(args, launch_activation=run_watch)
    report["legacy_quota_feed_refused"] = True
    report["private_scoped_quota_feed_activated_exactly_once"] = True
    print(json.dumps(report, indent=2))
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
