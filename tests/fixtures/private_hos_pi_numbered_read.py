#!/usr/bin/env python3
"""Exercise the opt-in numbered read extension with Pi 1.10.0 and a scripted provider."""

import argparse
import base64
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
from threading import Event, Thread


HERE = Path(__file__).resolve().parent
EMPTY_NOTICE = "\n\n[3 more lines in file. Use offset=5 to continue.]"
PAGE_NOTICE = "\n\n[2 more lines in file. Use offset=6 to continue.]"
TRUNCATION_NOTICE = "\n\n[Showing lines 3-2002 of 2101. Use offset=2003 to continue.]"
CASES = {
    "page": ({"path": "slice.txt", "offset": 3, "limit": 3}, "alpha\n\nbeta" + PAGE_NOTICE,
             "3: alpha\n4: \n5: beta" + PAGE_NOTICE),
    "blank": ({"path": "slice.txt", "offset": 4, "limit": 1}, EMPTY_NOTICE, "4: " + EMPTY_NOTICE),
    "whole": ({"path": "whole.txt"}, "top\n\nbottom\n", "1: top\n2: \n3: bottom\n"),
    "truncate": ({"path": "long.txt", "offset": 3}, "\n".join(["line"] * 2000) + TRUNCATION_NOTICE,
                 "\n".join(f"{n}: line" for n in range(3, 2003)) + TRUNCATION_NOTICE),
}


def probe(outside_netns):
    base = runpy.run_path(str(HERE / "private_hos_pi_rpc.py"))
    require, model_id = base["require"], base["MODEL"]
    require(os.readlink("/proc/self/ns/net") != outside_netns
            and {name for _, name in socket.if_nameindex()} == {"lo"}, "private Pi network namespace was not established")

    class Provider(base["ScriptedProvider"]):
        def respond(self, payload):
            server = self.server
            require(self.path == "/v1/chat/completions" and payload["model"] == model_id and payload["stream"] is True,
                    "unexpected provider route")
            require([row["function"]["name"] for row in payload["tools"]] == ["read"], "unexpected advertised tools")
            require(self.headers.get("Authorization") in (None, "Bearer local-unused"), "unexpected provider credential")
            server.requests += 1
            results = [row for row in payload["messages"] if row["role"] == "tool"]
            if server.requests == 2:
                seen = {row["tool_call_id"]: row["content"] for row in results}
                require(all(seen[f"call_{name}"] == content for name, (_, _, content) in CASES.items()),
                        "numbered range does not match model-visible tool output")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.send_event({"role": "assistant"})
            if server.requests == 1:
                inputs = {name: args for name, (args, _, _) in CASES.items()}
                inputs.update(image={"path": "dashboard.png"}, binary={"path": "raw.bin"},
                              huge={"path": "huge.txt"}, denied={"path": str(server.outside)})
                calls = [{"index": idx, "id": f"call_{name}", "type": "function",
                          "function": {"name": "read", "arguments": json.dumps(args)}}
                         for idx, (name, args) in enumerate(inputs.items())]
                self.send_event({"tool_calls": calls}, "tool_calls")
            else:
                self.send_event({"content": "Verified."}, "stop")
            self.wfile.write(b"data: [DONE]\n\n")

    with tempfile.TemporaryDirectory() as scratch, ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
        root = Path(scratch)
        work, agent = root / "work", root / "agent"
        work.mkdir()
        agent.mkdir()
        provider.outside = root / "outside.txt"
        provider.outside.write_text("outside-secret")
        (work / "slice.txt").write_text("zero\nfirst\nalpha\n\nbeta\nomega\n")
        (work / "whole.txt").write_text("top\n\nbottom\n")
        (work / "long.txt").write_text("line\n" * 2100)
        (work / "huge.txt").write_text("x" * (51 * 1024))
        (work / "raw.bin").write_bytes(b"\x00\xff\x01")
        image = (HERE / "dashboard.png").read_bytes()
        (work / "dashboard.png").write_bytes(image)
        model = {"id": model_id, "name": model_id, "reasoning": False, "input": ["text", "image"],
                 "contextWindow": 32768, "maxTokens": 256}
        (agent / "models.json").write_text(json.dumps({"providers": {"fixture": {
            "baseUrl": f"http://127.0.0.1:{provider.server_port}/v1", "apiKey": "local-unused",
            "api": "openai-completions", "models": [model]}}}))
        provider.requests, provider.errors, provider.disconnected = 0, [], Event()
        thread = Thread(target=provider.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        try:
            cli = ["/usr/bin/node", str(Path("/package") / base["PACKAGE"] / "dist/bundle/cli.js"),
                   "--mode", "json", "--provider", "fixture", "--model", model_id, "--thinking", "off",
                   "--agent-dir", str(agent), "--tools", "read", "--no-session", "--offline", "--no-approve",
                   "--no-extensions", "--no-skills", "--no-mcp", "--no-prompt-templates", "--no-context-files",
                   "--extension", str(HERE / "private_hos_pi_policy.mjs"), "--extension", str(HERE / "numbered-read.mjs"),
                   "--", "Read the private fixtures."]
            run = subprocess.run(cli, cwd=work, input="", capture_output=True, text=True, timeout=30)
            require(run.returncode == 0 and not provider.errors and provider.requests == 2,
                    f"native Pi trial failed: {provider.errors} {run.stderr[-500:]}")
            events = [json.loads(line) for line in run.stdout.splitlines() if line.startswith("{")]
            results = {row["toolCallId"].removeprefix("call_"): row for row in events if row["type"] == "tool_execution_end"}
            for name, (_, raw, numbered) in CASES.items():
                result = results[name]["result"]
                require(result["structuredContent"] == raw and result["content"][0]["text"] == numbered,
                        f"{name} raw result or display differs")
            require(results["truncate"]["result"]["details"]["truncation"]["outputLines"] == 2000,
                    "native truncation metadata was lost")
            image_result = results["image"]["result"]
            require(image_result["structuredContent"]["type"] == "image"
                    and base64.b64decode(image_result["content"][1]["data"]) == image,
                    "original image result changed")
            for name in ("binary", "huge"):
                result = results[name]["result"]
                require(result["content"][0]["text"] == result["structuredContent"], f"{name} result was decorated")
            denied = results["denied"]
            require(denied["isError"] and "Path outside fixture worktree" in denied["result"]["content"][0]["text"]
                    and "outside-secret" not in run.stdout, "policy denial was changed or the outside content was read")
        finally:
            provider.shutdown()
            thread.join(2)
    print(json.dumps({"pi": "1.10.0", "numbered_text_cases": len(CASES), "raw_result_preserved": True,
                      "image_binary_and_oversize_results_preserved": True, "permission_denial_preserved": True}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pi-prefix", type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns is not None:
        return probe(args.outside_netns)
    if args.pi_prefix is None or not args.pi_prefix.is_absolute():
        parser.error("--pi-prefix requires the absolute Pi npm install root")
    meta = args.pi_prefix / "node_modules/@earendil-works/pi-coding-agent/package.json"
    if json.loads(meta.read_text())["version"] != "1.10.0":
        parser.error("native Pi 1.10.0 is required")
    repo = HERE.parents[1]
    paths = {Path(__file__).name: Path(__file__).resolve(),
             "private_hos_pi_rpc.py": HERE / "private_hos_pi_rpc.py", "private_hos_pi_policy.mjs": HERE / "private_hos_pi_policy.mjs",
             "numbered-read.mjs": repo / "pi-extensions/hos-numbered-read.mjs", "dashboard.png": repo / "docs/bench/vision-fixtures/dashboard.png"}
    cmd = ["bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--assert-userns-disabled", "--die-with-parent",
           "--new-session", "--clearenv", "--ro-bind", "/usr", "/usr", "--tmpfs", "/usr/local", "--symlink", "usr/bin", "/bin",
           "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
           "--tmpfs", "/tmp", "--dir", "/sandbox-home", "--setenv", "HOME", "/sandbox-home", "--setenv", "PATH", "/usr/bin:/bin",
           "--setenv", "LANG", "C.UTF-8", "--setenv", "PI_OFFLINE", "1", "--chdir", "/tmp",
           "--ro-bind", str(args.pi_prefix / "node_modules"), "/package/node_modules"]
    for name, path in paths.items():
        cmd += ["--ro-bind", str(path), f"/fixture/{name}"]
    cmd += ["--", "/usr/bin/python3", "-B", f"/fixture/{Path(__file__).name}", "--outside-netns", os.readlink("/proc/self/ns/net")]
    return subprocess.run(cmd, check=False, timeout=40).returncode


if __name__ == "__main__":
    sys.exit(main())
