#!/usr/bin/env python3
"""Exercise the local strict-schema plugin with installed V2 and private HOS state."""

import argparse
from contextlib import contextmanager
import hashlib
from http.server import ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "opencode-plugins/hos-strict-scoped-gpu"


def trial(opencode, root, *, enabled):
    root.mkdir()
    fixture = runpy.run_path(str(ROOT / "docs/bench/opencode-scoped-tools.py"))
    hos = runpy.run_path(str(ROOT / "scripts/hos"))
    functions = fixture["exercise"].__globals__
    schemas, wire = {}, []
    installed = root / "installed/hos-strict-scoped-gpu"
    shutil.copytree(PLUGIN, installed)

    def install(config):
        with patch.dict(hos["add_strict_scoped_plugin"].__globals__, STRICT_SCOPED_PLUGIN=installed):
            hos["add_strict_scoped_plugin"](config)

    def prepare(path):
        env, supervisor = fixture["prepare"](path)
        worker = Path(env["HOS_MCP_DELEGATION_WORKTREE"])
        env.update(OPENCODE_DISABLE_MODELS_FETCH="1", OPENCODE_DISABLE_FREE_MODELS="1",
                   OPENCODE_DISABLE_PROJECT_CONFIG="1", OPENCODE_DISABLE_CLAUDE_CODE="1")
        schemas.update(fixture["managed_schemas"](env))
        if enabled:
            config = fixture["overlay"](18090, path / "preflight-canary")
            config["mcp"]["servers"].pop("unrelated")
            install(config)
            hos["verify_scoped_opencode"](opencode, supervisor, dict(env, OPENCODE_CONFIG_CONTENT=json.dumps(config)), config)
            env[hos["STRICT_SCOPED_MANIFEST"]] = hos["strict_schema_manifest"](supervisor, worker, {
                "project": env["HOS_SUPERVISOR_PROJECT"], "holder": env["HOS_SUPERVISOR_ID"],
                "generation": int(env["HOS_SUPERVISOR_GEN"]), "attempt": env["HOS_SUPERVISOR_ACTIVATION_ID"],
                "terminal": env["HC_TERMINAL_ID"],
            }, env, config["mcp"]["servers"]["hos-scope"])
        return env, supervisor

    def overlay(port, rogue):
        config = fixture["overlay"](port, rogue)
        if enabled:
            install(config)
        return config

    original = fixture["FakeProvider"].do_POST

    class Capture(fixture["FakeProvider"]):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.loads(raw)
            functions = {item["function"]["name"]: item["function"] for item in payload["tools"] if "function" in item}
            other = json.dumps({name: fn for name, fn in functions.items() if name not in schemas}, sort_keys=True)
            wire.append({"scoped": {name: {"strict": functions[name].get("strict"),
                                          "closed": functions[name]["parameters"].get("additionalProperties"),
                                          "exact": {key: value for key, value in functions[name]["parameters"].items()
                                                    if key != "additionalProperties"} == schema}
                                    for name, schema in schemas.items()},
                         "other_tool_sha256": hashlib.sha256(other.replace(str(root), "<fixture-root>").encode()).hexdigest()})
            saved = self.rfile
            self.rfile = io.BytesIO(raw)
            try:
                return original(self)
            finally:
                self.rfile = saved

    @contextmanager
    def provider():
        with ThreadingHTTPServer(("127.0.0.1", 18090), Capture) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            worker.start()
            try:
                yield server
            finally:
                server.shutdown()
                worker.join()

    with patch.dict(functions, prepare=prepare, overlay=overlay, provider=provider):
        result = fixture["exercise"](opencode, root)
    cases = {}
    cursor = 0
    for name, case in result["cases"].items():
        stop = cursor + case["request_count"]
        observed, cursor = wire[cursor:stop], stop
        expected_strict = enabled and name != "stale"  # This case changes the inherited generation pin.
        expected = {"strict": expected_strict, "closed": False if expected_strict else None, "exact": True}
        if len(observed) != 2 or any(set(row["scoped"]) != set(schemas) or any(field != expected for field in row["scoped"].values())
                                     for row in observed):
            raise RuntimeError(f"private scoped plugin wire mismatch on {name}: {observed}")
        cases[name] = {"outcome": case["outcome"], "requests": len(observed), "strict": expected_strict,
                       "other_tool_sha256": [row["other_tool_sha256"] for row in observed]}
    if cursor != len(wire) or result["approved_native_effects"] != 1:
        raise RuntimeError("unexpected number of private OpenCode requests or effects")
    return {"opencode": result["opencode"], "cases": cases, "approved_fake_native_effects": 1}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not Path(args.opencode).is_absolute():
        parser.error("use the absolute installed OpenCode V2 executable")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return subprocess.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                               "--tmpfs", "/run/user", "--", sys.executable, str(Path(__file__).resolve()),
                               "--opencode", args.opencode, "--outside-netns", os.readlink("/proc/self/ns/net")],
                              timeout=60).returncode
    if (args.outside_netns == os.readlink("/proc/self/ns/net") or {name for _, name in socket.if_nameindex()} != {"lo"}
            or any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))):
        raise ValueError("private plugin fixture needs loopback-only networking and no accelerator nodes")
    with tempfile.TemporaryDirectory(prefix="hos-private-strict-plugin-") as temp:
        root = Path(temp)
        baseline, opted_in = [trial(args.opencode, root / name, enabled=enabled)
                              for name, enabled in (("baseline", False), ("opted_in", True))]
        if any({k: v for k, v in baseline["cases"][name].items() if k != "strict"}
               != {k: v for k, v in case.items() if k != "strict"} for name, case in opted_in["cases"].items()):
            raise RuntimeError("the opt-in plugin changed an unrelated declaration or authority outcome")
    print(json.dumps({"verified": True, "provider": "scripted_cpu", "baseline": baseline, "opted_in": opted_in}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
