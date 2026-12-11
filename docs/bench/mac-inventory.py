#!/usr/bin/env python3
"""Print an allowlisted Apple Silicon inventory without launching any runtime."""

import argparse
from importlib.metadata import PackageNotFoundError, version
import json
import re
import shutil
import subprocess
import sys


SYSCTL = "/usr/sbin/sysctl"
SW_VERS = "/usr/bin/sw_vers"
PROBES = {
    "architecture": (("/usr/bin/uname", "-m"), r"arm64"),
    "macos_version": ((SW_VERS, "-productVersion"), r"[0-9]{1,3}(?:\.[0-9]{1,3}){1,2}"),
    "macos_build": ((SW_VERS, "-buildVersion"), r"[0-9]{2,3}[A-Z][0-9]{1,7}[a-z]?"),
    "model_identifier": ((SYSCTL, "-n", "hw.model"), r"(?:Mac|MacBookPro|MacBookAir|Macmini|iMac)[0-9]{1,3},[0-9]{1,3}"),
    "chip": ((SYSCTL, "-n", "machdep.cpu.brand_string"), r"Apple M[0-9]{1,2}(?: Pro| Max| Ultra)?"),
    "unified_memory_bytes": ((SYSCTL, "-n", "hw.memsize"), r"[1-9][0-9]{0,15}"),
}
EXECUTABLES = ("hc", "opencode", "omlx", "llama-server", "xcrun", "powermetrics")
PACKAGES = ("mlx", "mlx-lm", "coremltools", "omlx")
RUNTIMES = {"hc", "opencode", "llama-server", "coreml-llm", *PACKAGES}
COMMIT = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
VERSION = r"v?[0-9]{1,8}(?:\.[0-9]{1,8}){0,3}(?:[-.]?(?:alpha|beta|dev|rc)[0-9]{0,8})?(?:\+[0-9a-f]{7,40})?"


def stock_value(field, command, pattern):
    try:
        value = subprocess.check_output(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        timeout=5, text=True).strip()
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise ValueError(f"Could not read the macOS {field} field") from exc
    if not re.fullmatch(pattern, value):
        raise ValueError(f"Unexpected macOS {field} field")
    return value


def package_version(package):
    try:
        found = version(package)
    except PackageNotFoundError:
        return None
    return found if re.fullmatch(VERSION, found) else None


def inventory(hos_revision, runtime_versions):
    if sys.platform != "darwin":
        raise ValueError("Run this inventory with a native Apple Silicon macOS Python")
    if hos_revision is not None and not re.fullmatch(COMMIT, hos_revision):
        raise ValueError("HOS revision must be a full Git object ID")
    recorded = {}
    for tool, identifier in runtime_versions:
        if tool not in RUNTIMES or tool in recorded or not re.fullmatch(f"(?:{VERSION}|{COMMIT})", identifier):
            raise ValueError("Supply one known runtime and a version or public commit per --runtime-version")
        recorded[tool] = identifier
    hardware = {field: stock_value(field, command, pattern) for field, (command, pattern) in PROBES.items()}
    hardware["unified_memory_bytes"] = int(hardware["unified_memory_bytes"])
    return {
        "schema_version": 1,
        "hos_revision": hos_revision,
        "hardware": hardware,
        "executables_on_path": {name: shutil.which(name) is not None for name in EXECUTABLES},
        "python_package_versions": {name: package_version(name) for name in PACKAGES},
        "recorded_runtime_versions": recorded,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hos-revision", help="full commit of the HOS checkout used for the inventory")
    parser.add_argument("--runtime-version", action="append", nargs=2, metavar=("RUNTIME", "VERSION"), default=[],
                        help="record a separately observed version or reviewed public source commit")
    args = parser.parse_args(argv)
    try:
        result = inventory(args.hos_revision, args.runtime_version)
    except ValueError as exc:
        parser.exit(1, f"mac-inventory: {exc}\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
