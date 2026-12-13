#!/usr/bin/env python3
"""Lose a native notification reply after one durable HOS report."""

import argparse
import contextlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile

from private_hc_delegation import wait_for
from private_hc_routing import TERMINAL_PROBE, core_env, fail_unless


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
PROJECT = "private-report-notification"
ORIGINAL = "codex:report-source"
SUCCESSOR = "codex:report-successor"
WORKER = "report-worker"
REPORT_ID = "native-report-notification"
MESSAGE = "Private report retained."


def prepare_worker(root, hc, parent):
    receipt = root / "discarded-native-reply.json"
    shim = root / "lose-notification-reply"
    shim.write_text(f"""#!{sys.executable}
import json, os, subprocess, sys
from pathlib import Path

argv = sys.argv[1:]
if argv[:1] == ["get"]:
    os.execv({hc!r}, [{hc!r}, *argv])
if argv != ["send", {parent!r}, "[{WORKER}] {MESSAGE}"]:
    sys.exit("unexpected native report notification")
pending, = json.loads(subprocess.check_output(
    [sys.executable, "-B", {str(SCRIPTS / 'hos-supervisor')!r}, "inbox", "--unacked"], timeout=5))
if (pending["id"], pending["worker"], pending["body"], pending["generation"]) != ({REPORT_ID!r}, {WORKER!r}, {MESSAGE!r}, 1):
    sys.exit("the exact report must already be durable before native notification")
result = subprocess.check_output([{hc!r}, "--json", *argv], timeout=10)
reply = json.loads(result)
if type(reply.get("turn")) is not int:
    sys.exit("native notification has no turn receipt")
with Path({str(receipt)!r}).open("x") as output:
    json.dump(reply, output)
sys.exit(73)
""")
    shim.chmod(0o700)

    worker = root / "report-worker.py"
    worker.write_text(f"""
import os, subprocess, sys, termios

settings = termios.tcgetattr(sys.stdin)
settings[3] &= ~termios.ECHO
termios.tcsetattr(sys.stdin, termios.TCSANOW, settings)
print('\\033]7501;state=idle:app=report-fixture\\033\\\\', end='', flush=True)
print("REPORT WORKER READY", flush=True)
for line in sys.stdin:
    command = line.strip()
    if command not in ("FIRST", "RETRY"):
        raise RuntimeError("unexpected report fixture input")
    env = dict(os.environ)
    if command == "FIRST":
        env["HOS_HC"] = {str(shim)!r}
    report = subprocess.run([sys.executable, "-B", {str(SCRIPTS / 'hos')!r},
                             "report", "--id", {REPORT_ID!r}, {MESSAGE!r}],
                            capture_output=True, env=env, text=True, timeout=16)
    print(f"REPORT {{command}} EXIT {{report.returncode}}", flush=True)
    if command == "RETRY":
        if report.returncode != 0 or report.stdout.strip() != {f'reported to {parent}'!r}:
            raise RuntimeError("normal report retry failed")
        break
""")
    return worker, receipt


def probe(args):
    fail_unless(args.outside_netns != os.readlink("/proc/self/ns/net")
                and {name for _, name in socket.if_nameindex()} == {"lo"}
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "the report fixture needs private loopback and no accelerator nodes")
    with tempfile.TemporaryDirectory(prefix="hos-report-loss-") as temporary, contextlib.ExitStack() as cleanup:
        root = Path(temporary)
        env = core_env(root / "herdr", args.hc)
        env.update(HOS_HC=args.hc, HOS_SUPERVISOR_PROJECT=PROJECT, HOS_SUPERVISOR_POLICY="cloud-only",
                   HOS_SUPERVISOR_STATE_DIR=str(root / "supervisor"))

        def run(*command, expected=0):
            result = subprocess.run(command, env=env, cwd=env["HOME"], stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=14)
            fail_unless(result.returncode == expected,
                        f"private {Path(command[0]).name} exited {result.returncode}: {result.stderr[:400]}")
            return result.stdout.strip()

        def native(*command):
            return json.loads(run(args.hc, "--json", *command))

        def controller(*command, expected=0):
            raw = run(sys.executable, "-B", str(SCRIPTS / "hos-supervisor"), *command, expected=expected)
            return json.loads(raw) if raw else None

        def screen(address):
            return native("read", address, "--lines", "30")["text"]

        version = run(args.hc, "-V")
        native("server", "start")
        cleanup.callback(native, "server", "stop")
        fail_unless(Path(env["HC_SOCKET"]).is_socket(), "private Herdr socket unavailable")
        core = native("server", "status")["core"]["id"]
        controller("init", "--holder", ORIGINAL)
        parent_probe = root / "parent.py"
        parent_probe.write_text(TERMINAL_PROBE)
        parent = native("run", "--bg", "--no-parent", "--no-notify", "--name", "report-parent",
                        "--", sys.executable, "-u", str(parent_probe), "report-parent")["address"]
        wait_for(lambda: "READY report-parent" in screen(parent), "passive parent did not become ready")
        worker_probe, receipt = prepare_worker(root, args.hc, parent)
        worker = native("run", "--bg", "--parent", parent, "--no-notify", "--name", WORKER,
                        "--", sys.executable, "-u", str(worker_probe))["address"]
        wait_for(lambda: "REPORT WORKER READY" in screen(worker), "native report worker did not become ready")
        initial = native("get", worker)
        fail_unless(initial["parent"] == parent and initial["state"] == "live", "worker did not bind the exact live parent")

        native("send", worker, "FIRST")
        wait_for(lambda: "REPORT FIRST EXIT 1" in screen(worker), "normal report did not see the lost reply")
        fail_unless(type(json.loads(receipt.read_bytes())["turn"]) is int and screen(parent).count(MESSAGE) == 1,
                    "the first notification did not reach the exact parent before the reply was lost")
        original, = controller("inbox", "--unacked")
        fail_unless((original["id"], original["worker"], original["body"], original["generation"])
                    == (REPORT_ID, WORKER, MESSAGE, 1), "notification reply loss changed the durable report")

        adopted = controller("transfer", "--to", SUCCESSOR)
        fail_unless((adopted["holder"], adopted["generation"]) == (SUCCESSOR, 2), "ownership transfer did not commit")
        controller("ack", REPORT_ID, "--holder", ORIGINAL, "--generation", "1", expected=3)
        fail_unless(controller("inbox", "--unacked") == [original], "stale acknowledgment or transfer changed pending custody")

        native("send", worker, "RETRY")
        wait_for(lambda: native("get", worker)["state"] == "finished", "native worker did not finish its retry")
        finished = native("get", worker)
        fail_unless(finished["pid"] == initial["pid"] and finished["exit_code"] == 0
                    and "REPORT RETRY EXIT 0" in screen(worker) and screen(parent).count(MESSAGE) == 2
                    and native("server", "status")["core"]["id"] == core
                    and controller("inbox", "--unacked") == [original],
                    "retry did not preserve the original report with one repeat notification")

        acknowledgment = ("ack", REPORT_ID, "--holder", SUCCESSOR, "--generation", "2")
        fail_unless(controller(*acknowledgment)["acked"] and controller(*acknowledgment)["already_acked"],
                    "successor could not acknowledge the exact report idempotently")
        durable, = controller("inbox")
        entries = [row["event"] for row in controller("journal") if json.loads(row["detail"]).get("id") == REPORT_ID]
        fail_unless((durable["acked_by"], durable["acked_generation"]) == (SUCCESSOR, 2)
                    and all(durable[key] == original[key] for key in ("id", "worker", "body", "generation", "created"))
                    and not controller("inbox", "--unacked") and entries == ["report", "ack"],
                    "report or acknowledgment was duplicated, lost or rewritten")
        return {"verified": True, "hc": version, "parent": parent, "original_worker": worker,
                "first_native_send_succeeded_before_reply_loss": True, "repeat_notifications": 1,
                "parent_notifications": 2, "durable_reports": 1, "durable_report_generation": 1,
                "report_durable_before_first_send": True, "acknowledgment_events": 1, "ack_generation": 2,
                "retired_ack_fenced": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True, help="absolute path to Herdr core")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not Path(args.hc).is_absolute():
        parser.error("use an absolute Herdr executable path")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return subprocess.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                               "--clearenv", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                               "--tmpfs", "/tmp", "--tmpfs", "/run", "--", sys.executable, "-B", str(Path(__file__).resolve()),
                               "--hc", args.hc, "--outside-netns", os.readlink("/proc/self/ns/net")], timeout=50).returncode
    print(json.dumps(probe(args), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
