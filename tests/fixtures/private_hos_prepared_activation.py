#!/usr/bin/env python3
"""Attest an installed activation intent through the first private native turn."""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
from unittest.mock import patch

import private_hos_activation as activation
from private_hos_continuation import ContinuationGateway, Trial
from private_hos_recovery import fail_unless


SOURCE = activation.SCRIPTS
PROJECT, CLOUD, LOCAL = activation.PROJECT, activation.CLOUD, activation.LOCAL


class PreparedTrial(Trial):
    def setup(self, root, checkout, env, gateway, controller):
        super().setup(root, checkout, env, gateway, controller)
        self.checkout = checkout
        self.state = Path(env["HOS_SUPERVISOR_STATE_DIR"])
        installed_config = Path(env["HOME"]) / ".config/hos/opencode-v2/opencode/opencode.json"
        installed_config.parent.mkdir(parents=True)
        shutil.copyfile(Path(env["XDG_CONFIG_HOME"]) / "opencode/opencode.json", installed_config)

    def load_launcher(self, load):
        self.launcher = launcher = load()
        real_controller = launcher.controller

        def watch_reserve(project, command, *args):
            if command == "activation-launch-grant":
                fail_unless(not hasattr(self, "submission_id"), "launcher requested more than one dispatch grant")
                staged = json.loads(self.path.read_bytes())
                current = real_controller(project, "activation-launch-status", "--attempt", staged["id"])
                early_terminal = launcher.hc("ls", "--all", "--json")
                fail_unless(current["state"] == "prepared" and current["submission_id"] is None
                            and launcher.scope_intent(staged) == launcher.scope_intent(self.prepared)
                            and staged["phase"] == "submitted" and staged["terminal"] is None
                            and early_terminal.returncode == 0 and json.loads(early_terminal.stdout).get("terminals") == [],
                            "dispatch was possible before the durable launch grant")
                reply = real_controller(project, command, *args)
                self.submission_id = reply["launch"]["submission_id"]
                fail_unless(reply["granted"] is True and reply["launch"]["state"] == "submitted"
                            and self.submission_id,
                            "the controller did not grant the one exact native dispatch")
                return reply
            if command != "activation-reserve":
                return real_controller(project, command, *args)
            fail_unless(not hasattr(self, "prepared"), "launcher tried to reserve more than once")
            attempt_id = args[args.index("--attempt-id") + 1]
            self.path = self.state / "launches" / (attempt_id + ".json")
            raw = self.path.read_bytes()
            self.prepared = intent = json.loads(raw)
            expected = {"id": attempt_id, "project": PROJECT, "generation": 2, "local_holder": LOCAL,
                        "backend": "gpu", "profile": "q8"}
            early_terminal = launcher.hc("ls", "--all", "--json")
            pin = json.loads(args[args.index("--launch-pin") + 1])
            mode = self.path.lstat().st_mode
            fail_unless(project == PROJECT and all(intent.get(key) == value for key, value in expected.items())
                        and intent["phase"] == "prepared" and intent["terminal"] is None
                        and intent["core"] == launcher.core_id() and intent["root"] == str(self.checkout)
                        and pin == {"core": intent["core"],
                                    "intent_sha256": hashlib.sha256(launcher.scope_intent(intent).encode()).hexdigest()}
                        and str(activation.SCRIPTS / "hos") in intent["argv"]
                        and stat.S_ISREG(mode) and stat.S_IMODE(mode) == 0o600
                        and early_terminal.returncode == 0 and json.loads(early_terminal.stdout).get("terminals") == [],
                        "prepared intent did not match the live native launch scope before reservation")
            with contextlib.closing(sqlite3.connect((self.state / "supervisor.db").as_uri() + "?mode=ro", uri=True)) as db:
                def owner():
                    return db.execute("SELECT holder,generation,state,pending_holder FROM owner WHERE project=?",
                                      (PROJECT,)).fetchone()

                before = owner()
                count = db.execute("SELECT COUNT(*) FROM activations WHERE project=?", (PROJECT,)).fetchone()[0]
                fail_unless(before == (CLOUD, 1, "active", None) and count == 0,
                            "intent was observed after the controller had already reserved")
                reply = real_controller(project, command, *args)
                reserved = reply.get("attempt") or {}
                launch = real_controller(project, "activation-launch-status", "--attempt", attempt_id)
                row = db.execute("SELECT state,terminal FROM activations WHERE id=?", (attempt_id,)).fetchone()
                after = owner()
            fail_unless(reply["status"] == "reserved" and reserved["state"] == "reserved"
                        and all(reserved.get(key) == value for key, value in expected.items())
                        and row == ("reserved", None) and after == (CLOUD, 2, "activation_pending", LOCAL)
                        and launch == {**expected, **pin, "state": "prepared", "submission_id": None}
                        and self.path.read_bytes() == raw,
                        "controller reservation did not match the still-prepared intent")
            self.witness = {"prepared_sha256": hashlib.sha256(raw).hexdigest(),
                            "prepared_mode": "0600", "reservations_before": count,
                            "native_terminal_before": False, "generation_before": before[1],
                            "generation_reserved": after[1], "reservation_attempt": attempt_id}
            return reply

        launcher.controller = watch_reserve
        return launcher

    def continue_once(self, root, worker, env, native, controller, attempt):
        terminal = native("get", attempt["terminal"], "--json")
        launch = controller("activation-launch-status", "--attempt", attempt["id"])
        staged = json.loads(self.path.read_bytes())
        fail_unless(self.launcher.scope_intent(staged) == self.launcher.scope_intent(self.prepared)
                    and staged["phase"] == "submitted" and staged["terminal"] == attempt["terminal"]
                    and launch["state"] == "ready" and launch["submission_id"] == self.submission_id
                    and self.launcher.matching_terminal(attempt, self.prepared, terminal),
                    "the native terminal did not match the exact prepared scope")
        result = super().continue_once(root, worker, env, native, controller, attempt)
        return {**result, "pre_reservation_intent": {**self.witness, "matches_native_terminal": True,
                                                      "one_grant_before_native_launch": True}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--installed-scripts", required=True, type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not all(Path(path).is_absolute() for path in (args.hc, args.opencode, args.installed_scripts)):
        parser.error("use absolute installed paths")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        command = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                   "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run/user",
                   "--", sys.executable, "-B", str(Path(__file__).resolve()), *sys.argv[1:],
                   "--outside-netns", os.readlink("/proc/self/ns/net")]
        return subprocess.run(command, timeout=60).returncode
    hashes = {}
    for name in ("hos", "hos-activate", "hos-supervisor", "hos-mcp"):
        raw = (args.installed_scripts / name).read_bytes()
        fail_unless(raw == (SOURCE / name).read_bytes(), f"installed {name} differs from the fixture checkout")
        hashes[name] = hashlib.sha256(raw).hexdigest()
    args.scoped = False
    trial = PreparedTrial(marker="HOS-827163", optional_memory=True, verify_checkout_revision=True)
    load = activation.load_launcher
    with patch.object(activation, "SCRIPTS", args.installed_scripts), patch.object(
            activation, "load_launcher", lambda: trial.load_launcher(load)):
        result = activation.probe(args, trial.continue_once, evidence_key="continuation", before_activation=trial.setup,
                                  gateway_handler=ContinuationGateway, expect_model_turn=True)
    print(json.dumps({**result, "installed_script_sha256": hashes}, indent=2))
    return 0 if result["verified"] and "continuation" in result else 1


if __name__ == "__main__":
    sys.exit(main())
