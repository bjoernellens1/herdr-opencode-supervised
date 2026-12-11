#!/usr/bin/env python3
"""Exercise the strict-tool opt-in through the installed-shape native supervisor launch."""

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

from native_opencode_readiness import is_prompt, marker_ready
import private_hos_activation as activation
from private_hos_continuation import SMALL_MODEL, scripted_stream
from private_hos_recovery import fail_unless


ROOT = activation.SCRIPTS.parent
PLUGIN = "hos-strict-scoped-gpu"
SCOPED_NAMES = {"hos_spawn", "hos_send", "hos_cancel", "hos_rebind"}
CANCEL = "private-strict-cancel"
SPAWN = "private-strict-spawn"
PROMPT = "Apply the approved cancellation to the private fixture worker."
RECEIPT = "Verified cancellation of the approved private worker."


def matching_receipt(content, expected):
    if isinstance(content, str):
        try:
            return matching_receipt(json.loads(content), expected)
        except ValueError:
            return False
    if isinstance(content, list):
        return any(matching_receipt(part, expected) for part in content)
    if isinstance(content, dict):
        return all(content.get(k) == v for k, v in expected.items()) or any(
            matching_receipt(content[key], expected) for key in ("content", "text") if key in content)
    return False


class ScopedGateway(activation.StaticGateway):
    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", 0))
            if self.path != "/v1/chat/completions" or not 1 <= size <= 128 * 1024:
                raise ValueError("unexpected route or request size")
            payload = json.loads(self.rfile.read(size))
            model, messages = payload["model"], payload["messages"]
            results = [row["content"] for row in messages if row["role"] == "tool"]
            if model == SMALL_MODEL and not results and "title" not in self.server.posts:
                stage, delta, finish = "title", {"content": "Private strict activation"}, "stop"
            elif model == "hos-qwen4":
                stages = [row for row in self.server.posts if row != "title"]
                users = [row["content"] for row in messages if row["role"] == "user"]
                if len(users) != 1 or not any(is_prompt(users[0], text) for text in (PROMPT, PROMPT + " ")):
                    raise ValueError("unexpected primary input")
                tool_list = [entry["function"] for entry in payload["tools"] if entry["type"] == "function"]
                offered = {fn["name"]: fn for fn in tool_list}
                if len(offered) != len(tool_list) or set(offered).intersection({"shell", "write", "edit", "subagent"}):
                    raise ValueError("duplicate or writable primary declaration")
                scoped = {name: fn for name, fn in offered.items() if name.startswith("hos-scope_")}
                if scoped.keys() != self.server.schemas.keys() or any(
                        fn.get("strict") is not True or fn["parameters"] != {**self.server.schemas[name], "additionalProperties": False}
                        for name, fn in scoped.items()):
                    raise ValueError("wire did not contain the four exact closed MCP schemas")
                if not stages and not results:
                    stage, finish = "strict_cancel_requested", "tool_calls"
                    delta = {"tool_calls": [{"index": 0, "id": "call_private_strict_cancel", "type": "function",
                              "function": {"name": "hos-scope_hos_cancel", "arguments": json.dumps({
                                  "action_id": CANCEL, "spawn_action_id": SPAWN})}}]}
                elif stages == ["strict_cancel_requested"] and len(results) == 1 and matching_receipt(results[0], self.server.expected):
                    stage, delta, finish = "strict_cancel_consumed", {"content": RECEIPT}, "stop"
                else:
                    raise ValueError("missing exact applied tool receipt or unexpected repeated primary request")
            else:
                raise ValueError("unexpected fixture model")
            body = scripted_stream(model, delta, finish)
        except (ValueError, KeyError, TypeError, RecursionError) as error:
            self.server.error = str(error)
            self.server.posts.append("unexpected")
            return self.send_error(400)
        self.server.posts.append(stage)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Trial:
    def setup(self, root, _checkout, env, gateway, _controller):
        self.gateway = gateway
        self.lib = Path(env["HOME"]) / ".local/lib/herdr-opencode-supervised"
        self.lib.mkdir(mode=0o700, parents=True)
        for name in ("hos", "hos-activate", "hos-supervisor", "hos-mcp"):
            shutil.copy2(ROOT / "scripts" / name, self.lib / name)
        (self.lib / PLUGIN).mkdir(mode=0o700)
        shutil.copyfile(ROOT / "opencode-plugins" / PLUGIN / "index.js", self.lib / PLUGIN / "index.js")
        (self.lib / PLUGIN / "index.js").chmod(0o600)
        activation.SCRIPTS = self.lib
        with Path(env["HOS_HOST_ENV"]).open("a") as host:
            host.write("HOS_OPENCODE_STRICT_SCOPED_GPU=1\n")
        systemctl = root / "bin/systemctl"
        systemctl.write_text(f"#!/bin/sh\ntouch '{root / 'unexpected-systemctl'}'\nexit 1\n")
        systemctl.chmod(0o700)
        config = json.loads((ROOT / "config/opencode.json").read_bytes())
        config["small_model"] = "hos-gpu/takeover-small"
        config["providers"]["hos-gpu"]["models"]["takeover-small"] = {
            "modelID": SMALL_MODEL, "name": "Private title fixture", "limit": {"context": 4096, "output": 128}}
        for config_dir in (Path(env["XDG_CONFIG_HOME"]) / "opencode",
                           Path(env["HOME"]) / ".config/hos/opencode-v2/opencode"):
            config_dir.mkdir(mode=0o700, parents=True)
            (config_dir / "opencode.json").write_text(json.dumps(config))

    def turn(self, root, worker, env, native, controller, attempt):
        project, local = activation.PROJECT, activation.LOCAL
        terminal, generation = attempt["terminal"], attempt["generation"]
        row = native("get", terminal, "--json")
        fail_unless(str(self.lib / "hos") in row["argv"] and not self.gateway.posts,
                    "the installed-shape launcher was not ready before the strict turn")
        pinned = {**env, "HOS_SUPERVISOR_PROJECT": project, "HOS_SUPERVISOR_ID": local,
                  "HOS_SUPERVISOR_GEN": str(generation), "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"],
                  "HC_TERMINAL_ID": terminal, "HOS_MCP_LOCAL_SUPERVISOR": "1"}
        call = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}) + "\n"
        adapter = subprocess.run([sys.executable, str(self.lib / "hos-mcp")], env=pinned, input=call,
                                 capture_output=True, text=True, timeout=5, check=True)
        tools = json.loads(adapter.stdout)["result"]["tools"]
        fail_unless(len(tools) == 4 and {tool["name"] for tool in tools} == SCOPED_NAMES, "incorrect installed tools/list scope")
        self.gateway.schemas = {f"hos-scope_{tool['name']}": tool["inputSchema"] for tool in tools}

        core = native("server", "status", "--json")["core"]["id"]
        scope_id = hashlib.sha256(os.fsencode(worker)).hexdigest()
        labels = ("hos-project=" + project, "hos-action=" + SPAWN, "hos-worktree=" + scope_id)
        child = native("run", "--json", "--bg", "--name", "disposable-strict-target", "--no-notify", "--no-parent",
                       "--cwd", str(worker), *(arg for item in labels for arg in ("--label", item)), "--", "/usr/bin/sleep", "90")
        address = child["address"]
        reference = f"{core}:{address}"
        fail_unless(native("get", address, "--json")["state"] == "live", "disposable target did not start")
        authority = ("--holder", local, "--generation", str(generation))
        spawn = (SPAWN, *authority, "--kind", "spawn", "--target", f"worktree:{core}:{scope_id}", "--payload-sha256", "b" * 64)
        # Seed the observed synthetic worker receipt. The approved cancellation uses the actual MCP and hc dispatch.
        controller("action-approve", *spawn)
        fail_unless(controller("action-reserve", *spawn)["granted"], "failed to seed the fixture worker receipt")
        controller("action-resolve", SPAWN, *authority, "--outcome", "applied", "--reference", reference)
        payload = {"spawn_action_id": SPAWN, "reference": reference}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        controller("action-approve", CANCEL, *authority, "--kind", "cancel", "--target", f"terminal:{reference}",
                   "--payload-sha256", digest)
        self.gateway.expected = {"id": CANCEL, "project": project, "generation": generation, "kind": "cancel",
                                 "state": "applied", "reference": reference}
        sent = native("send", "--json", "--if", "idle", "--", terminal, PROMPT)
        fail_unless(sent.get("started") is True and sent.get("turn") == 0, "native terminal did not accept exactly its first turn")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and "unexpected" not in self.gateway.posts:
            row = native("get", terminal, "--json")
            visible = RECEIPT in native("read", terminal, "--json", "--lines", "0").get("text", "")
            if marker_ready(row) and visible:
                break
            time.sleep(.1)
        else:
            raise RuntimeError(f"private strict turn did not finish: {self.gateway.posts}, {getattr(self.gateway, 'error', '')}")
        stages = [stage for stage in self.gateway.posts if stage != "title"]
        applied = controller("action-status", CANCEL)
        target = native("get", address, "--json")
        fail_unless(stages == ["strict_cancel_requested", "strict_cancel_consumed"]
                    and all(applied.get(key) == value for key, value in self.gateway.expected.items())
                    and target["state"] == "finished" and target["reason"] in {"killed", "signaled", "exited"}
                    and not (root / "unexpected-systemctl").exists(), "approved private cancellation evidence did not match")
        return {"native_turn": 0, "strict_schemas": sorted(self.gateway.schemas), "primary_requests": len(stages),
                "terminal_receipt_visible": True, "approved_cancel_applied": True, "private_worker_exit": target["reason"],
                "provider": "private_scripted_sse", "systemctl_attempted": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute installed hc and OpenCode executable paths")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return subprocess.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run/user",
                               "--", sys.executable, str(Path(__file__).resolve()), "--hc", args.hc, "--opencode", args.opencode,
                               "--outside-netns", os.readlink("/proc/self/ns/net")], timeout=65).returncode
    args.scoped = True
    trial = Trial()
    with patch.object(activation, "SCRIPTS", activation.SCRIPTS):
        result = activation.probe(args, trial.turn, before_activation=trial.setup, gateway_handler=ScopedGateway,
                                  evidence_key="strict_turn", expect_model_turn=True)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
