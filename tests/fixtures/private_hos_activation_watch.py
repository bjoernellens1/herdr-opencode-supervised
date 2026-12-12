#!/usr/bin/env python3
"""Verify one evidence-gated automatic activation on a private native Herdr core."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time
from unittest.mock import patch

from private_hos_activation import CLOUD, DELEGATION_SCOPE, LOCAL, PROJECT, SCRIPTS, probe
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
            hook = runpy.run_path(str(SCRIPTS / "hos-quota-hook"))
            observation = {"id": 2, "result": {"ordinaryUsageAllowed": False, "rateLimits": {
                "limitId": "codex", "rateLimitReachedType": "rate_limit_reached",
                "primary": {"usedPercent": 100, "windowDurationMins": 60, "resetsAt": int(time.time()) + 3600},
                "secondary": None,
            }}}
            with patch.dict(os.environ, {"HOS_SUPERVISOR_PROJECT": PROJECT}):
                hook["handle_codex"](observation, pin={"holder": CLOUD, "generation": 1}, account_scope=scope)
            scoped = controller("quota-status", "--source", "codex", "--include-signal")
            fail_unless(scoped["owner_pin"] == {"holder": CLOUD, "generation": 1},
                        "the native hook did not pin the simulated account observation")
            fail_unless(scoped["signal_id"] != raw["id"], "scoped replacement did not record separate evidence")
            evaluated["scoped"] = scoped["signal_id"]
        if command == "activation-reserve" and response.get("status") == "reserved":
            fail_unless("--verified-feed" in args and response["attempt"]["signal_id"] == evaluated.get("scoped"),
                        "reservation did not use the exact scoped exhaustion episode")
            evaluated["reservation"] = response["attempt"]["id"]
        return response

    command = ["--project", PROJECT, "watch", "--source", "codex", "--cloud-holder", CLOUD, "--generation", "1",
               "--local-holder", LOCAL, "--worktree", str(checkout), "--revision", head, "--watch-timeout", "18",
               "--poll-interval", "1", "--wait", "12"]
    with patch.object(launcher, "controller", observe), patch.dict(os.environ, {DELEGATION_SCOPE: "/unapproved"}):
        result = launcher.main(command)
    owner = controller("owner")
    rows = native("ls", "--all", "--json")["terminals"]
    fail_unless(result == 0 and evaluated.get("reservation") is not None
                and (owner["state"], owner["holder"], owner["generation"]) == ("active", LOCAL, 2)
                and native("server", "status", "--json")["core"]["id"] == core and len(rows) == 1,
                "watch did not activate exactly one private native local supervisor")
    row = native("get", rows[0]["address"], "--json")
    fail_unless(row["labels"]["hos-activation"] == evaluated["reservation"]
                and row["argv"][:3] == ["/usr/bin/env", "-u", DELEGATION_SCOPE]
                and not any(arg.startswith(f"{DELEGATION_SCOPE}=") for arg in row["argv"]),
                "watched activation did not preserve its receipt and read-only scope")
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
