#!/usr/bin/env python3
"""Use stock Codex with the installed NPU worker route and private scripted providers."""

import argparse
from contextlib import contextmanager, ExitStack
import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace

from private_claude_npu_dispatch import NpuGateway
from private_claude_ordinary_npu import (
    ASSETS, MODEL, PROMPT, RESTART_PATH, ROOT, OrdinaryNpuDispatch, attested_worker,
    gateway_status, idle, metrics_since, pinned_assets, request_breakdown, restore_selector,
)
from private_claude_pi_dispatch import sandbox_command as cloud_sandbox
from private_codex_attested_resume import CLOUD, PROJECT, require, system_hooks
from private_codex_resume_npu import ACTION, run


WORKER_SCOPE = {"project": PROJECT, "action": ACTION, "holder": CLOUD}


def sandbox_command(root, installed, hc, opencode, codex, profile, runtime, core, *, entrypoint=None):
    return cloud_sandbox(root, installed, hc, opencode, codex, profile, runtime, core,
                         entrypoint=entrypoint or Path(__file__).name, codex_hooks=system_hooks(str(installed)))


def private_network(outside):
    require(os.readlink("/proc/self/ns/net") != outside and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "expected a private credential-free runtime with no accelerator nodes")


def child(root, installed, opencode, core, outside):
    private_network(outside)
    require(Path.home() == root / "codex-home" and not Path.home().exists()
            and not {"CODEX_HOME", "CODEX_API_KEY", "OPENAI_API_KEY"} & os.environ.keys()
            and not Path(os.environ["HOS_HOST_ENV"]).exists()
            and not (Path(os.environ["XDG_RUNTIME_DIR"]) / "bus").exists(),
            "ordinary NPU Codex requires a fresh credential-free profile")
    # Stock Codex filters the MCP child environment. Resolve the same private
    # socket through the ordinary Herdr configuration when that happens.
    config = Path.home() / ".config/herdr-core"
    config.mkdir(mode=0o700, parents=True)
    (config / "config.toml").write_text(f"socket = {json.dumps(str(root / 'hc.sock'))}\n")
    hos = runpy.run_path(str(installed / "hos"))
    with hos["authenticated_herdr_connection"](5) as (connection, deadline):
        require(hos["herdr_source_core"](connection, deadline) == core, "Codex reached another Herdr core")

    def dispatch(*args):
        return OrdinaryNpuDispatch(*args, opencode=opencode, core=core)

    return run(dispatch, ordinary=SimpleNamespace(root=root, installed=installed))


@contextmanager
def serve(handler, port):
    with ThreadingHTTPServer(("127.0.0.1", port), handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(2)
            require(not thread.is_alive(), "private HTTP service did not drain")


class ScriptedNpu(NpuGateway):
    prompt = PROMPT

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        body = json.dumps({"data": [{"id": MODEL}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def require_native_worker(self):
        self.server.references.append(self.server.attest())


def scripted_replay(codex, hc, opencode, outside):
    private_network(outside)
    root = Path("/scratch")
    require(Path.home() == root / "outer-home", "expected a fresh outer fixture home")
    runtime = root / "runtime"
    runtime.mkdir(mode=0o700)
    os.environ["XDG_RUNTIME_DIR"] = str(runtime)
    profile = root / "host.env"
    profile.write_text("HOS_MEM_FLOOR_GIB=1\n")
    os.environ["HOS_HOST_ENV"] = str(profile)
    installed = Path.home() / ".local/lib/herdr-opencode-supervised"
    for relative, reviewed in ASSETS.items():
        target = installed / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / reviewed, target)
    pinned_assets(installed)
    gateway = runpy.run_path(str(installed / "hos-gateway"))
    hos = gateway["load_hos"]()
    restart = runpy.run_path(str(RESTART_PATH))
    lane = gateway["Lane"](hos, "npu")
    selector = hos.STATE / "npu.env"
    selector.parent.mkdir(mode=0o700)
    selector.write_bytes(hos.npu_selection_bytes(hos.NPU_PROFILES["balanced"]))
    selector.chmod(0o640)
    original = hos.npu_selection_snapshot(selector)
    published = None
    model_stack = None
    transitions, references, errors = [], [], []

    def unit(command, *args, **_kwargs):
        nonlocal model_stack
        require(args[-1] == "hos-npu.service", "scripted replay tried to invoke another unit")
        if command == "start":
            require(model_stack is None and not transitions.count("start"), "scripted FastFlowLM started twice")
            model_stack = ExitStack()
            server = model_stack.enter_context(serve(ScriptedNpu, 18081))
            server.attest, server.turn, server.errors, server.references = witness, 0, errors, references
            transitions.append("start")
        elif command == "stop":
            if model_stack is not None:
                model_stack.close()
                model_stack = None
                transitions.append("stop")
        else:
            require(command == "show", "unexpected scripted systemd command")
        return SimpleNamespace(stdout="active\n" if model_stack is not None else "inactive\n")

    hos.ctl = unit
    handler = type("PrivateInstalledGateway", (gateway["Handler"],), {"lane": lane})
    with serve(handler, 18091), restart["worker_scope"](hc, profile, runtime) as (trial_root, checkout, core, native, _run):
        lock_name = "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]

        def witness():
            nonlocal published
            worker = attested_worker(native, core, checkout, **WORKER_SCOPE)
            status = gateway_status()
            require(status["held"] and status["active"] and status["profile"] == "light"
                    and all(hos.lease_status(name) == "held" for name in ("npu", "agent-npu", lock_name)),
                    "the gateway request did not hold the exact native worker and accelerator leases")
            selection = hos.npu_selection_snapshot(selector)
            require(selection is not None and selection[0] == hos.npu_selection_bytes(MODEL)
                    and published in (None, selection), "private gateway changed the approved selector")
            published = selection
            return f"{core}:{worker['address']}"

        command = sandbox_command(trial_root, installed, hc, opencode, codex, profile, runtime, core)
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=100)
            require(result.returncode == 0 and not errors,
                    f"private installed Codex NPU failed: {result.stderr[-750:]} {errors[:1]}")
            proof = json.loads(result.stdout)
            require(references == [proof["native_npu_reference"]] * 2 and proof["ordinary_npu_report_acknowledgment"],
                    "the native steps did not belong to one acknowledged worker")
        finally:
            with lane.mutex:
                require(not lane.active and not lane.passthrough_active and (not lane.held or lane._release()),
                        "private installed gateway failed to unload")
            restore_selector(vars(hos), selector, original, published)
        require(idle(vars(hos)) and transitions == ["start", "stop"]
                and all(hos.lease_status(name) == "free" for name in ("npu", "agent-npu", lock_name)),
                "private selector, checkout or accelerator lease did not release")
    return {**proof, **request_breakdown(metrics_since(hos.METRICS, None), 2), "scripted_worker_gateway": True,
            "npu_selector_restored": True, "npu_and_worker_leases_released": True}


def main():
    if sys.argv[1:2] and not sys.argv[1].startswith("-"):
        root, installed, opencode, core, outside = sys.argv[1:]
        print(json.dumps(child(Path(root), Path(installed), Path(opencode), core, outside)))
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("codex", "hc", "opencode"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--outside", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside:
        print(json.dumps(scripted_replay(args.codex, args.hc, args.opencode, args.outside), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    paths = (args.codex, args.hc, args.opencode)
    require(bwrap is not None and all(path.is_absolute() for path in paths), "provide Bubblewrap and absolute native CLI paths")
    assets = [(path.resolve(strict=True), Path(f"/fixture-{name}")) for path, name in zip(paths, ("codex", "hc", "opencode"))]
    return subprocess.run([
        bwrap, "--unshare-pid", "--unshare-ipc", "--unshare-net", "--die-with-parent", "--new-session",
        "--clearenv", "--proc", "/proc", "--dev", "/dev", "--dir", "/dev/shm", "--tmpfs", "/tmp",
        "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64", "--dir", "/scratch/outer-home", "--ro-bind", str(ROOT), str(ROOT),
        *(arg for source, target in assets for arg in ("--ro-bind", str(source), str(target))),
        "--setenv", "HOME", "/scratch/outer-home", "--setenv", "TMPDIR", "/tmp",
        "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8", "--chdir", "/scratch", "--",
        "/usr/bin/python3", "-B", str(Path(__file__)), "--codex", "/fixture-codex", "--hc", "/fixture-hc",
        "--opencode", "/fixture-opencode", "--outside", os.readlink("/proc/self/ns/net"),
    ], timeout=115).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
