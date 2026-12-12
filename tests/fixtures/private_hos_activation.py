#!/usr/bin/env python3
"""One HOS activation against private Herdr/OpenCode and a synthetic gateway."""
import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess as sp
import sys
import tempfile
import threading
from unittest.mock import patch

from native_opencode_readiness import fixture_env, marker_ready, native_status


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
PROJECT, CLOUD, LOCAL = "activation-fixture", "codex:fixture", "local-fixture"
DELEGATION_SCOPE = "HOS_MCP_DELEGATION_WORKTREE"


class StaticGateway(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/v1/models":
            value = {"object": "list", "data": [{"id": "hos-qwen4", "object": "model"}]}
        elif self.path == "/hos/status":
            value = {"backend": "gpu", "held": False, "active": 0, "passthrough_active": 0}
        else:
            return self.send_error(404)
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.server.posts.append(self.path)
        self.send_error(503, "fixture does not perform inference")


def load_launcher():
    loader = importlib.machinery.SourceFileLoader("private_fixture_hos_activate", str(SCRIPTS / "hos-activate"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    launcher = importlib.util.module_from_spec(spec)
    loader.exec_module(launcher)
    return launcher


def probe(args, after_activation=None, *, evidence_key="recovery", before_activation=None,
          gateway_handler=StaticGateway, expect_model_turn=False, launch_activation=None, cloud_source="codex"):
    if (args.outside_netns == os.readlink("/proc/self/ns/net")
            or {name for _, name in socket.if_nameindex()} != {"lo"}
            or any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel"))):
        raise ValueError("activation fixture needs private loopback and no accelerator nodes")
    with tempfile.TemporaryDirectory(prefix="hos-activation-") as temporary, contextlib.ExitStack() as stack:
        root = Path(temporary)
        gateway = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 18090), gateway_handler))
        gateway.posts = []
        thread = threading.Thread(target=gateway.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(gateway.shutdown)
        env = fixture_env(root, gateway.server_port)
        del env["OPENCODE_CONFIG_CONTENT"]  # The actual HOS role supplies its overlay.
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "opencode").symlink_to(args.opencode)
        env.update(PATH=f"{bin_dir}:{env['PATH']}", HOS_HC=args.hc, HOS_SUPERVISOR_POLICY="auto-failover",
                   HOS_SUPERVISOR_STATE_DIR=str(root / "supervisor"), HOS_HOST_ENV=str(root / "host.env"))
        (root / "host.env").write_text("HOS_GPU_QUANTIZATION=q8\nHOS_FAILOVER_GPU_QUALIFIED=1\n")
        repository, checkout = root / "repo", root / "worktree"
        repository.mkdir()

        def run(exe, *argv, expect=0, data=None):
            result = sp.run([exe, *argv], env=env, cwd=repository, input=data,
                            capture_output=True, text=True, timeout=12)
            if result.returncode != expect:
                raise RuntimeError(f"private command {Path(exe).name} {argv[0]} returned {result.returncode}: "
                                   f"{result.stderr.strip()[:500]}")
            return result

        def native(*argv):
            return json.loads(run(args.hc, *argv).stdout)

        def controller(command, *argv, expect=0, data=None):
            result = run(sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, command, *argv,
                         expect=expect, data=data)
            return json.loads(result.stdout) if result.stdout else None

        run("git", "init", "-q")
        run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "fixture")
        run("git", "worktree", "add", "--detach", str(checkout))
        worker = root / "worker checkout"
        if args.scoped:
            run("git", "worktree", "add", "--detach", str(worker))
            env[DELEGATION_SCOPE] = str(root / "invalid-inherited-scope")
        cloud_holder = f"{cloud_source}:fixture"
        controller("init", "--holder", cloud_holder)
        if before_activation is not None:
            before_activation(root, checkout, env, gateway, controller)
        native("server", "start", "--json")
        if args.scoped:
            env[DELEGATION_SCOPE] = str(worker)
        if not Path(env["HC_SOCKET"]).is_socket():
            raise RuntimeError("Herdr did not bind the private fixture socket")
        stack.callback(native, "server", "stop", "--json")
        with patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()) as out:
            launcher = load_launcher()
            hos = launcher.load_hos()
            # Keep HOS admission and flocks real, while avoiding a dependence on
            # current host memory load. The only server is the static gateway.
            hos.mem_available_gib = lambda: 100.0
            launcher.load_hos = lambda: hos
            if launch_activation is None:
                controller("signal", "--source", cloud_source, "--kind", "quota_exhausted", "--dedupe", "fixture")
                rc = launcher.main(["--project", PROJECT, "launch", "--source", cloud_source, "--cloud-holder", cloud_holder,
                                    "--generation", "1", "--local-holder", LOCAL, "--worktree", str(checkout), "--wait", "12"])
            else:
                rc = launch_activation(checkout, env, native, controller, launcher)
        if rc:
            raise RuntimeError(f"private HOS launcher returned {rc}")
        attempt = json.loads(out.getvalue())
        owner = controller("owner")
        result = {"hc": run(args.hc, "-V").stdout.strip(), "opencode": run(args.opencode, "--version").stdout.strip(),
                  "activation_state": attempt.get("state"), "attempt": attempt.get("id"),
                  "owner": {key: owner[key] for key in ("holder", "generation", "state", "pending_holder")},
                  "synthetic_gateway_posts": list(gateway.posts)}
        if attempt.get("terminal"):
            row = native("get", attempt["terminal"], "--json")
            result["terminal"] = {**native_status(row), "address": row["address"], "name": row["name"],
                                  "label_matches": row["labels"].get("hos-activation") == attempt["id"],
                                  "owns_agent_slot": launcher.owns_agent_slot(hos, "gpu", row.get("pid"))}
        if attempt.get("state") == "active":
            result["local_check"] = controller("check", "--holder", LOCAL, "--generation", "2")
            controller("check", "--holder", cloud_holder, "--generation", "1", expect=3)
            result["old_cloud_fenced"] = True
            result["verified"] = (owner["holder"] == LOCAL and owner["generation"] == 2 and marker_ready(row)
                                  and result["terminal"]["label_matches"] and result["terminal"]["owns_agent_slot"]
                                  and not gateway.posts)
            if args.scoped:
                intent = json.loads((root / "supervisor" / "launches" / f"{attempt['id']}.json").read_text())
                bindings = [arg for arg in row["argv"] if arg.startswith(f"{DELEGATION_SCOPE}=")]
                result["scope_attested"] = (row["argv"] == intent["argv"]
                                            and bindings == [f"{DELEGATION_SCOPE}={worker}"])
                result["verified"] &= result["scope_attested"]
            if result["verified"] and after_activation is not None:
                result[evidence_key] = after_activation(root, worker, env, native, controller, attempt)
                result["verified"] &= bool(gateway.posts) if expect_model_turn else not gateway.posts
                result["synthetic_gateway_posts"] = list(gateway.posts)
        else:
            controller("check", "--holder", LOCAL, "--generation", "2", expect=3)
            result["local_fenced"] = True
            if attempt.get("terminal"):
                screen = native("read", attempt["terminal"], "--json", "--lines", "0")["text"]
                result["terminal_screen_excerpt"] = screen.strip()[:1200]
            result["verified"] = False
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--scoped", action="store_true", help="attest a separate explicitly configured worker checkout")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute installed executable paths")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        command = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                   "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run/user",
                   "--", sys.executable, str(Path(__file__).resolve()), "--hc", args.hc, "--opencode", args.opencode,
                   "--outside-netns", os.readlink("/proc/self/ns/net"), *(("--scoped",) if args.scoped else ())]
        return sp.run(command, timeout=60).returncode
    result = probe(args)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] else 1


if __name__ == "__main__":
    sys.exit(main())
