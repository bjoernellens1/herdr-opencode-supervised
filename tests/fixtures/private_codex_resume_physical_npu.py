#!/usr/bin/env python3
"""Run one attested Codex-to-OpenCode report turn through a reserved FastFlowLM model or a Unix replay."""

import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading

from private_claude_npu_dispatch import NpuDispatch, NpuGateway
from private_codex_attested_resume import ROOT, system_hooks
from private_codex_resume_npu import native_runtime_mounts, run
from private_hos_managed_chat_panel import interrupted
from private_hos_native_npu_delegation import RELAY, physical
from private_hos_native_worker_reports import capsule_command, require
from private_hos_physical_native_worker_report import ATTEMPT, OneToolGateway, replay


class OneToolFromAttestedWorker(OneToolGateway, NpuGateway):
    turn_lock = threading.Lock()

    def report_turn(self, request):
        with self.turn_lock:
            self.require_native_worker()
            return super().report_turn(request)


class PhysicalDispatch(NpuDispatch):
    gateway_handler = OneToolFromAttestedWorker

    def finish(self, original_report):
        proof, report = super().finish(original_report)
        terminal = self.child(self.action())
        transcript = self.run("/hc", "read", "--lines", "140", terminal["address"])
        evidence = self.gateway_handler.evidence(self.gateway, terminal, transcript)
        return {**proof, **evidence}, report


def command(args, temporary):
    directory = Path(temporary)
    passwd, hooks = directory / "passwd", directory / "hooks.json"
    home = ROOT / "fixture-home"
    passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::{home}:/bin/sh\n")
    hooks.write_text(json.dumps(system_hooks()))
    argv = capsule_command(args.hc, args.opencode, temporary, Path(__file__).name, passwd=passwd, home=home)
    boundary = argv.index("--")
    return [*argv[:boundary], *native_runtime_mounts(), "--ro-bind", str(hooks), "/etc/codex/hooks.json",
            "--ro-bind", str(args.codex.resolve(strict=True)), "/codex", *argv[boundary:]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--hc", type=Path)
    parser.add_argument("--opencode", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true", help="script one FastFlowLM-shaped tool response over Unix")
    mode.add_argument("--live", action="store_true", help="requires hos experiment --exclusive")
    args = parser.parse_args()
    if args.outside_netns:
        require(args.outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
                and Path.home() == ROOT / "fixture-home" and RELAY.is_socket()
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "physical Codex replay requires private loopback, disposable profile, one relay socket, and no devices")
        try:
            print(json.dumps(run(PhysicalDispatch)))
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"private Codex NPU fixture: {error}", file=sys.stderr)
            return 1
        return 0
    require(all(path and path.is_absolute() for path in (args.codex, args.hc, args.opencode, args.output)),
            "supply absolute native Codex, Herdr, OpenCode, and new private receipt paths")
    require(not args.output.exists(), "receipt path already exists")
    with tempfile.TemporaryDirectory(prefix="hos-codex-physical-npu-") as temporary:
        argv = command(args, temporary)
        if args.live:
            handlers = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGHUP, signal.SIGTERM)}
            try:
                result = physical(argv, attempt_path=Path(temporary) / ATTEMPT.name)
            finally:
                for sig, handler in handlers.items():
                    signal.signal(sig, handler)
            result["request_source"] = "FastFlowLM light"
        else:
            result = replay([*argv, "--replay"])
            result["request_source"] = "scripted Unix provider"
    with os.fdopen(os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")
    print(json.dumps(result, indent=2))
    return 0 if result.get("accepted", True) else 1


if __name__ == "__main__":
    sys.exit(main())
