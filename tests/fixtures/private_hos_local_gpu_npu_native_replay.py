#!/usr/bin/env python3
"""Replay a GPU Q8 supervisor delegating a scoped OpenCode report worker."""

import argparse
from contextlib import ExitStack
import fcntl
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import threading
from types import SimpleNamespace

from private_hos_activation import LOCAL, PROJECT, SCRIPTS, load_launcher, probe
from private_hos_handback import body, fenced, rpc
from private_hos_native_worker_reports import HERE, MESSAGE, PROMPT, ScriptedGateway, require
from private_hos_running_worker_handback import json_bytes, sha, wait_for


OPT_IN = "HOS_MCP_LOCAL_GPU_NATIVE_NPU_OPENCODE"
ACTION = "local-gpu-to-independent-npu"
NAME = "local-gpu-report-explorer"


class NpuGateway(ScriptedGateway):
    def report_turn(self, request):
        self.server.check_lanes()
        return super().report_turn(request)


def proc_fields(pid):
    return Path(f"/proc/{pid}/stat").read_bytes().rpartition(b") ")[2].split()


def adapter_env(root, parent, attempt):
    path = root / "home/.local/state/hos/assignments" / f"{parent['name']}.json"
    worker = json.loads(path.read_text())
    pid = worker["pid"]
    fields = proc_fields(pid)
    require(worker["backend"] == "gpu" and worker["role"] == "local-supervisor"
            and int(fields[1]) == parent["pid"] and fields[19].decode() == worker["start"]
            and Path(f"/proc/{pid}/exe").samefile("/opencode"), "GPU supervisor OpenCode process changed identity")
    env = dict(os.fsdecode(value).split("=", 1) for value in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0") if value)
    expected = {OPT_IN: "/opencode", "HOS_MCP_LOCAL_SUPERVISOR": "1", "HC_TERMINAL_ID": parent["address"],
                "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": LOCAL,
                "HOS_SUPERVISOR_GEN": str(attempt["generation"]), "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"]}
    differing = [key for key, value in expected.items() if env.get(key) != value]
    require(not differing, "GPU supervisor MCP authority differed at " + ", ".join(differing))
    return env


def scoped_trial(gateway, root, worker, env, native, controller, attempt):
    launcher = load_launcher()
    locks = SimpleNamespace(STATE=Path(env["XDG_RUNTIME_DIR"]) / "hos")
    parent = native("get", attempt["terminal"], "--json")
    core = native("server", "status", "--json")["core"]["id"]
    generation = attempt["generation"]
    require((attempt["backend"], attempt["profile"], generation) == ("gpu", "q8", 2), "unqualified private GPU parent")
    pin = {"activation_id": attempt["id"], "terminal": parent["address"], "pid": parent["pid"],
           "start": proc_fields(parent["pid"])[19].decode()}
    local = adapter_env(root, parent, attempt)

    def parent_unchanged():
        row = native("get", parent["address"], "--json")
        require(native("server", "status", "--json")["core"]["id"] == core and row["state"] == "live"
                and all(row[key] == parent[key] for key in ("address", "pid", "argv", "labels", "cwd"))
                and proc_fields(row["pid"])[19].decode() == pin["start"]
                and launcher.owns_agent_slot(locks, "gpu", row["pid"]), "the exact GPU supervisor or its lease changed")

    head, common = sp.check_output(["git", "-C", str(worker), "rev-parse", "HEAD", "--path-format=absolute",
                                   "--git-common-dir"], env=env, text=True, timeout=5).splitlines()
    spawn = {"role": "explorer", "name": NAME, "task": PROMPT, "expected_head": head}
    worker_id = sha(os.fsencode(worker))
    target = f"worktree:{core}:{worker_id}"
    payload = dict(spawn, cwd=str(worker), git_common_dir=common, mode="native-npu-report", opencode="/opencode",
                   profile="light", local_parent=pin)
    digest = sha(json_bytes(payload))
    authority = ("--holder", LOCAL, "--generation", str(generation))
    controller("action-approve", ACTION, *authority, "--kind", "spawn", "--target", target, "--payload-sha256", digest)
    gateway.controller, gateway.turn, gateway.errors = controller, 0, []
    sampled_child = []

    def check_lanes():
        parent_unchanged()
        action = controller("action-status", ACTION)
        actual_core, address = action["reference"].split(":")
        row = native("get", address, "--json")
        require(action["state"] == "applied" and action["generation"] == generation and action["holder"] == LOCAL
                and actual_core == core and row.get("parent") == parent["address"] and row["state"] == "live"
                and row["cwd"] == str(worker) and row["name"] == NAME and row["pid"] != parent["pid"]
                and row["labels"] == {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": worker_id}
                and launcher.owns_agent_slot(locks, "npu", row["pid"])
                and not launcher.owns_agent_slot(locks, "gpu", row["pid"])
                and not launcher.owns_agent_slot(locks, "npu", parent["pid"]), "wrong NPU lease or native ancestry")
        sampled_child.append(row["pid"])

    gateway.check_lanes = check_lanes
    call = ("hos_spawn", dict(spawn, action_id=ACTION, native_report=True))
    require(fenced(rpc(dict(local, HOS_SUPERVISOR_GEN="1"), call)[0]), "pre-activation generation was not fenced")
    require(rpc(local, ("hos_spawn", dict(spawn, action_id=ACTION)))[0]["isError"] and gateway.turn == 0,
            "legacy explorer spawn consumed the native-report approval")
    granted = body(rpc(local, call)[0])
    address = granted["reference"].split(":")[1]
    require(granted["state"] == "applied" and granted["payload_sha256"] == digest, "approved native action was not applied")

    def finished():
        require(not gateway.errors, str(gateway.errors))
        row = native("get", address, "--json")
        return row if row["state"] == "finished" else None

    terminal = wait_for(finished, "local supervisor NPU child did not finish", seconds=40)
    text = native("read", address, "--json", "--lines", "140")["text"]
    require(terminal.get("reason") == "exited" and terminal.get("parent") == parent["address"] and gateway.turn == 3
            and len(sampled_child) == 3 and len(set(sampled_child)) == 1
            and "The scoped report was not confirmed" in text and "Scoped worker authority unavailable" in text,
            f"retired NPU worker tool or upstream fence was not observed: {text[-1600:]}")
    parent_unchanged()
    with (locks.STATE / "agent-npu.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    controller("check", *authority, expect=3)
    require(controller("owner")["generation"] == generation + 1 and fenced(rpc(local, call)[0]),
            "retired local owner retained dispatch authority")
    (stored,) = controller("inbox")
    source = controller("native-report-source", gateway.report_id)
    expected = {"project": PROJECT, "holder": LOCAL, "generation": generation, "action_id": ACTION,
                "report_id": gateway.report_id, "worker": NAME, "reference": granted["reference"],
                "target": target, "payload_sha256": digest, "report_sha256": sha(MESSAGE.encode())}
    require(stored["id"] == gateway.report_id and stored["body"] == MESSAGE
            and all(source.get(key) == value for key, value in expected.items()), "exact worker-authored report is missing")
    default_inbox = sp.check_output([sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", "default", "inbox"],
                                    env=env, text=True, timeout=5)
    checkout_status = sp.check_output(["git", "-C", str(worker), "status", "--porcelain"], env=env, text=True, timeout=5)
    require(json.loads(default_inbox) == [] and checkout_status == "" and not list(Path("/tmp").glob("hos-native-worker-*")),
            "report escaped project scope or left private worker state")
    return {"gpu_parent_unchanged": True, "independent_npu_lease_and_ancestry": True, "agent_npu_released": True,
            "native_shell_receipts": 2, "durable_reports": 1, "stale_upstream_posts": 0, "spawn": granted["reference"],
            "report_id": gateway.report_id, "originating_generation": generation}


def capsule(outside_netns):
    with ExitStack() as stack:
        gateway = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 18091), NpuGateway))
        thread = threading.Thread(target=gateway.serve_forever, kwargs={"poll_interval": .03})
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(gateway.shutdown)

        def setup(root, _checkout, _env, _gateway, _controller):
            with (root / "host.env").open("a") as host:
                host.write(f"{OPT_IN}=/opencode\n")

        args = SimpleNamespace(hc="/hc", opencode="/opencode", outside_netns=outside_netns, scoped=True)
        return probe(args, after_activation=lambda *values: scoped_trial(gateway, *values),
                     evidence_key="independent_npu_worker", before_activation=setup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", type=Path)
    parser.add_argument("--opencode", type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        result = capsule(args.outside_netns)
        print(json.dumps(result, indent=2))
        return 0 if result["verified"] else 1
    require(args.hc and args.hc.is_absolute() and args.opencode and args.opencode.is_absolute(),
            "supply absolute native Herdr and OpenCode executables")
    argv = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-net",
            "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind", "/etc/passwd", "/etc/passwd",
            "--ro-bind", str(SCRIPTS), "/hos/scripts", "--ro-bind", str(SCRIPTS.parent / "config"), "/hos/config",
            "--ro-bind", str(HERE), "/hos/tests/fixtures", "--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
            "--ro-bind", str(args.opencode.resolve(strict=True)), "/opencode", "--setenv", "HOME", "/tmp",
            "--setenv", "PATH", "/usr/bin:/bin", "--chdir", "/tmp", "--", "/usr/bin/python3", "-B",
            f"/hos/tests/fixtures/{Path(__file__).name}", "--outside-netns", os.readlink("/proc/self/ns/net")]
    return sp.run(argv, timeout=78).returncode


if __name__ == "__main__":
    sys.exit(main())
