#!/usr/bin/env python3
"""Verify installed Pi worker prerequisites without starting a gateway or model."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[2]
RESTART = runpy.run_path(str(Path(__file__).with_name("gufo-managed-worker-restart.py")))
require = RESTART["require"]
INSTALLED = Path("/preflight/installed")
PACKAGE = Path("/preflight/pi")
HC = Path("/preflight/hc")
ASSETS = {
    **{name: f"scripts/{name}" for name in ("hos", "hos-gateway", "gpu-server", "hos_pi_worker.py")},
    "context/managed-chat-opencode.json": "config/opencode.json",
    "hos-numbered-read.mjs": "pi-extensions/hos-numbered-read.mjs",
}
FALLBACK_SOURCES = {"config/opencode.json", "pi-extensions/hos-numbered-read.mjs"}


def verify_assets(installed, *, scoped=False, cloud_resume=False):
    require(installed.is_absolute() and installed.resolve(strict=True) == installed and installed.is_dir(),
            "use the canonical installed HOS directory")
    hashes = {}
    assets = {**ASSETS, "hos-mcp": "scripts/hos-mcp", "hos-supervisor": "scripts/hos-supervisor"} if scoped else ASSETS
    if cloud_resume:
        assets = {**assets, "hos-cloud-resume": "scripts/hos-cloud-resume",
                  "hos-cloud-session-hook": "scripts/hos-cloud-session-hook"}
    for relative, source in assets.items():
        setup = installed / relative
        require(setup.is_file() and setup.resolve(strict=True) == setup, f"installed asset absent or linked: {relative}")
        data = setup.read_bytes()
        require(data == (ROOT / source).read_bytes(), f"installed asset differs from the reviewed checkout: {relative}")
        shadow = installed.parent / source
        if source in FALLBACK_SOURCES and shadow.is_file():
            require(shadow.resolve(strict=True) == shadow and shadow.read_bytes() == data,
                    f"installed Pi would load a different or linked asset: {source}")
        hashes[relative] = hashlib.sha256(data).hexdigest()
    return hashes


def verify_namespace(outside):
    require(outside != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path(path).exists() for path in ("/home", "/dev/dri", "/dev/kfd", "/dev/accel", "/run/user")),
            "preflight requires a disposable network namespace without host devices or services")


def worker_terminal(checkout, receipt):
    hos = runpy.run_path(str(INSTALLED / "hos"))
    driver = hos["pi_driver"]()
    args = SimpleNamespace(backend="gpu", role="explorer", share=True, effort="off", pi_package=PACKAGE)
    options = hos["pi_worker_options"](args, hos["check_worktree"](checkout))
    spec = hos["prepare_pi_job"](checkout, args.role, "1" * 32, options)
    driver.check_mounts(checkout)
    with ExitStack() as stack, tempfile.TemporaryDirectory(prefix="worker-preflight-") as temporary:
        fds = hos["worktree_lock"](stack, checkout)
        driver.check_leases(checkout, fds, shared=True)
        require(hos["lease_status"]("gpu") == hos["lease_status"]("agent-gpu") == "free",
                "the headless shared Pi prerequisites borrowed an accelerator lease")
        stack.enter_context(driver.assignment(spec))
        (spec.state_dir / "sessions").mkdir(mode=0o700)
        control = Path(temporary)
        driver.configure(control, spec)
        driver.snapshot_workspace(spec, control / "work", driver.role_policy(spec.role), stack)
        version = subprocess.check_output(driver.sandbox(spec, control, [*driver.package_cli(PACKAGE), "--version"]),
                                          text=True, timeout=15).strip()
        handle = subprocess.check_output(driver.sandbox(spec, control, [driver.NODE, "--input-type=module", "-e", driver.SESSION_BOOT]),
                                         text=True, timeout=15).strip()
        require(version == driver.VERSION and driver.native_uuid(handle), "pinned Pi CLI or native SDK bootstrap failed")
    result = {"pi_version": version, "native_uuid_allocated": True, "shared_worktree_lease_verified": True,
              "private_worktree_lease_released": hos["lease_status"]("wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]) == "free"}
    require(result["private_worktree_lease_released"], "preflight worktree lock did not release")
    with receipt.open("x") as output:
        json.dump(result, output)


def private_preflight(outside):
    require(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"), "installed probe needs Linux Python pidfd support")
    descriptor = os.pidfd_open(os.getpid())
    try:
        signal.pidfd_send_signal(descriptor, 0)
    finally:
        os.close(descriptor)
    with tempfile.TemporaryDirectory(prefix="hos-pi-preflight-") as directory:
        root = Path(directory)
        profile, runtime = root / "q4.env", root / "runtime"
        runtime.mkdir(mode=0o700)
        # A synthetic profile exercises normal option resolution without reading operator configuration.
        profile.write_text("HOS_GPU_QUANTIZATION=q4\nGUFO_SPECULATIVE=mtp\nHOS_GPU_CONTEXT=131072\nHOS_GPU_SESSIONS=1\n"
                           "HOS_GPU_VISION=0\nGUFO_MODEL_REL=Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf\n")
        with RESTART["worker_scope"](HC, profile, runtime) as (scratch, checkout, core, native, run):
            receipt = scratch / "bootstrap.json"
            version = run(HC, "-V")
            created = native("run", "--bg", "--no-notify", "--no-parent", "--name", "pi-preflight", "--cwd", checkout,
                             "--", "/usr/bin/python3", "-B", str(Path(__file__)), "--outside-netns", outside,
                             "--worker-checkout", checkout, "--worker-receipt", receipt)

            def finished():
                row = native("get", created["address"])
                require(row["cwd"] == str(checkout) and row["name"] == "pi-preflight", "wrong native preflight terminal")
                return row if row["state"] == "finished" else None

            terminal = RESTART["await_evidence"](finished, "private Pi bootstrap terminal did not settle", timeout=35)
            if terminal["exit_code"] != 0 or not receipt.is_file():
                raise RuntimeError("private Pi bootstrap failed: " + native("read", "--lines", "12", created["address"])["text"][-1500:])
            require(native("server", "status")["core"]["id"] == core, "private Herdr core identity changed")
            return {"verified": True, "herdr_version": version, "pidfd_supported": True,
                    "native_preflight_terminal": True, **json.loads(receipt.read_bytes())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", type=Path)
    parser.add_argument("--pi-prefix", type=Path)
    parser.add_argument("--installed-root", type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--worker-checkout", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--worker-receipt", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        verify_namespace(args.outside_netns)
        if args.worker_checkout is not None:
            worker_terminal(args.worker_checkout, args.worker_receipt)
        else:
            print(json.dumps({**private_preflight(args.outside_netns), "installed_asset_sha256": verify_assets(INSTALLED)}, indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap or not all(path is not None and path.is_absolute() for path in (args.hc, args.pi_prefix)):
        parser.error("Bubblewrap and absolute --hc and --pi-prefix paths are required")
    installed = args.installed_root or Path.home() / ".local/lib/herdr-opencode-supervised"
    verified = verify_assets(installed)
    command = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc", "--clearenv",
               "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--ro-bind", "/usr", "/usr", "--tmpfs", "/usr/local",
               "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
               "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8", "--chdir", "/tmp"]
    for path, target in ((ROOT, "/hos"), (installed, INSTALLED), (args.hc.resolve(strict=True), HC),
                         (args.pi_prefix.resolve(strict=True), PACKAGE)):
        command.extend(("--ro-bind", str(path), str(target)))
    command.extend(("--", "/usr/bin/python3", "-B", f"/hos/docs/bench/{Path(__file__).name}",
                    "--outside-netns", os.readlink("/proc/self/ns/net")))
    result = subprocess.run(command, text=True, stdout=subprocess.PIPE, timeout=55)
    require(result.returncode == 0, "installed private Pi preflight failed")
    evidence = json.loads(result.stdout)
    require(evidence["installed_asset_sha256"] == verified, "the installed prerequisites changed during private verification")
    print(json.dumps(evidence, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
