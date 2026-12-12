#!/usr/bin/env python3
"""Exercise a native OpenCode shell report from a private Herdr terminal, without inference."""

import argparse
from contextlib import ExitStack, closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import subprocess as sp
import tempfile
import threading

from native_opencode_readiness import fixture_env
from private_hos_native_report_reply_cut import LOST_REPLY, READBACK, REAL_CONTROLLER
from private_hos_continuation import scripted_stream
from private_hos_handback import body, rpc
from private_hos_running_worker_handback import json_bytes, sha, wait_for


HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / "scripts"
ROOT = Path("/scratch")
PROJECT, HOLDER = "fixture-worker-reports", "codex:fixture-reports"
PROMPT = "Publish the synthetic scoped worker result through the permitted hos report shell command."
MESSAGE, RETRY = "Approved synthetic NPU explorer report", "fixture-retry"
MODEL = "qwen3.5:4b"
AUTHORITY = ROOT / "authority"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class ScriptedGateway(BaseHTTPRequestHandler):
    prompt = PROMPT

    def log_message(self, *_):
        pass

    def do_POST(self):
        state = self.server
        try:
            length = int(self.headers.get("Content-Length", 0))
            require(self.path == "/v1/chat/completions" and 0 < length < 512 * 1024
                    and self.headers.get("Authorization") is None, "unexpected private report model route")
            data = json.loads(self.rfile.read(length))
            require(data["model"] == MODEL and json.dumps(self.prompt)[1:-1] in json.dumps(data["messages"]),
                    "unexpected provider scope")
            if not any(row["function"]["name"] == "shell" for row in data.get("tools", [])):
                reply = scripted_stream(MODEL, {"content": "Private report fixture"}, "stop")
            else:
                reply = self.report_turn(data)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            state.errors.append(str(error))
            self.send_error(400)

    def report_turn(self, request):
        state = self.server
        turn = state.turn
        outputs = [json.dumps(row["content"]) for row in request["messages"] if row["role"] == "tool"]
        require(turn < 3, "generation-stale request reached the provider")
        require(len(outputs) == turn, "unexpected tool sequence")
        if turn == 0:
            (outside,) = Path("/tmp").glob("hos-native-worker-*/report.sock")
            with socket.socket(socket.AF_UNIX) as peer:
                peer.settimeout(4)
                peer.connect(str(outside))
                peer.sendall(json_bytes({"text": "foreign worker", "id": RETRY}) + b"\n")
                require(json.loads(peer.recv(1000)) == {"ok": False}, "foreign process published a report")
            require(state.controller("inbox") == [], "foreign connection wrote a report")
        if turn in (1, 2):
            receipt, = re.findall(r"stored report ([a-f0-9]{32})", outputs[-1])
            if turn == 1:
                state.report_id = receipt
            else:
                require(receipt == state.report_id, "native shell retries returned a second report")
                state.controller("transfer", "--to", "claude")
                state.controller("claim", "--holder", "claude")
        state.turn += 1
        report_id = RETRY if turn < 2 else "stale-attempt"
        arguments = {"command": f'hos report --id {report_id} "{MESSAGE}"', "description": "Publish fixture output"}
        delta = {"tool_calls": [{"index": 0, "id": f"report-{turn}", "type": "function",
                                "function": {"name": "shell", "arguments": json.dumps(arguments)}}]}
        return scripted_stream(MODEL, delta, "tool_calls")

    @staticmethod
    def evidence(gateway, terminal, transcript):
        require(terminal.get("reason") == "exited" and gateway.turn == 3
                and "The scoped report was not confirmed" in transcript
                and "Scoped worker authority unavailable" in transcript,
                f"retired worker's tool or upstream refusal was missing: {transcript[-2800:]}")
        return {"native_shell_receipts": 2, "foreign_and_stale_refused": True, "stale_upstream_posts": 0}


class LostReplyGateway(ScriptedGateway):
    def report_turn(self, request):
        first_receipt = self.server.turn == 1
        response = super().report_turn(request)
        if first_receipt:
            dropped = json.loads(LOST_REPLY.read_bytes())
            readback = json.loads(READBACK.read_bytes())
            require(dropped == {"id": self.server.report_id, "duplicate": False}
                    and readback["report_id"] == self.server.report_id,
                    "the first native shell receipt did not recover the committed controller response")
        return response

    @staticmethod
    def evidence(gateway, terminal, transcript):
        evidence = ScriptedGateway.evidence(gateway, terminal, transcript)
        readback = json.loads(READBACK.read_bytes())
        with closing(sqlite3.connect(f"file:{AUTHORITY / 'supervisor.db'}?mode=ro", uri=True)) as db:
            reports = db.execute("SELECT id FROM reports WHERE project=?", (PROJECT,)).fetchall()
            sources = db.execute("SELECT report_id FROM native_report_sources WHERE project=?", (PROJECT,)).fetchall()
            journal = db.execute("SELECT detail FROM journal WHERE project=? AND event='report'", (PROJECT,)).fetchall()
        require(reports == sources == [(gateway.report_id,)] and len(journal) == 1
                and json.loads(journal[0][0]) == {"id": gateway.report_id, "worker": readback["worker"], "generation": 1}
                and readback == gateway.controller("native-report-source", gateway.report_id),
                "the native retry changed report provenance or wrote a second journal entry")
        return {**evidence, "committed_controller_reply_lost": True, "native_readback_recovered_receipt": True,
                "report_journal_entries": 1}


def capsule(outside_netns, handler=ScriptedGateway):
    require(os.readlink("/proc/self/ns/net") != outside_netns
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not Path("/dev/accel").exists(), "fixture needs private loopback and no accelerator")
    with ExitStack() as stack:
        env = fixture_env(ROOT, 18091)
        repo, worker = ROOT / "repo", ROOT / "worker"
        env.update(HOS_HC="/hc", HOS_MCP_NATIVE_NPU_OPENCODE="/opencode", HOS_SUPERVISOR_STATE_DIR=str(AUTHORITY),
                   HOS_MCP_PROJECT_ROOT=str(repo), HOS_MCP_DELEGATION_WORKTREE=str(worker), HOS_SUPERVISOR_PROJECT=PROJECT,
                   HOS_SUPERVISOR_ID=HOLDER, HOS_SUPERVISOR_GEN="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        repo.mkdir()

        def run(*argv):
            result = sp.run(argv, cwd=repo, env=env, text=True, capture_output=True, timeout=10)
            require(result.returncode == 0, result.stderr[-400:] or f"private command failed: {argv[:2]}")
            return result.stdout.strip()

        def native(*argv):
            return json.loads(run("/hc", *argv))

        def controller(*argv):
            return json.loads(run("/usr/bin/python3", "-B", str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, *argv))

        (repo / "README.md").write_text("# Synthetic report worktree\n")
        run("git", "init", "-q")
        run("git", "add", "README.md")
        run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")
        head = run("git", "rev-parse", "HEAD")
        run("git", "worktree", "add", "-q", "--detach", str(worker), head)
        controller("init", "--holder", HOLDER)
        gateway = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 18091), handler))
        gateway.controller, gateway.turn, gateway.errors = controller, 0, []
        thread = threading.Thread(target=gateway.serve_forever, kwargs={"poll_interval": .03})
        thread.start()
        stack.callback(thread.join, 2)
        stack.callback(gateway.shutdown)
        native("server", "start", "--json")
        stack.callback(native, "server", "stop", "--json")
        core = native("server", "status", "--json")["core"]["id"]
        action, name = "native-report-action", "native-report-worker"
        spawn = {"role": "explorer", "name": name, "task": handler.prompt, "expected_head": head}
        target = "worktree:" + core + ":" + sha(os.fsencode(worker))
        payload = dict(spawn, cwd=str(worker), git_common_dir=str(repo / ".git"), mode="native-npu-report",
                       opencode="/opencode", profile="light")
        controller("action-approve", action, "--holder", HOLDER, "--generation", "1", "--kind", "spawn",
                   "--target", target, "--payload-sha256", sha(json_bytes(payload)))
        legacy = rpc(env, ("hos_spawn", dict(spawn, action_id=action)))[0]
        require(legacy["isError"] and gateway.turn == 0, "ordinary approval unexpectedly matched native reporting")
        applied = body(rpc(env, ("hos_spawn", dict(spawn, action_id=action, native_report=True)))[0])
        address = applied["reference"].split(":")[1]

        def finished():
            require(not gateway.errors, str(gateway.errors))
            row = native("get", address, "--json")
            return row if row["state"] == "finished" else None

        terminal = wait_for(finished, "scoped OpenCode worker did not finish", seconds=40)
        transcript = run("/hc", "read", "--lines", "140", address)
        evidence = handler.evidence(gateway, terminal, transcript)
        (stored,) = controller("inbox")
        source = controller("native-report-source", gateway.report_id)
        default = run("/usr/bin/python3", "-B", str(SCRIPTS / "hos-supervisor"), "--project", "default", "inbox")
        require(stored["id"] == gateway.report_id and stored["body"] == MESSAGE and stored["generation"] == 1
                and source["action_id"] == action and source["reference"] == applied["reference"]
                and source["payload_sha256"] == sha(json_bytes(payload)) and json.loads(default) == [],
                "the approved report did not match the worker's native tool receipt")
        require(run("git", "-C", str(worker), "status", "--porcelain") == ""
                and not list(Path("/tmp").glob("hos-native-worker-*")), "worker left private runtime or checkout changes")
    return {**evidence, "durable_reports": 1,
            "approved_spawn_reference": applied["reference"], "report_id": gateway.report_id}


def capsule_command(hc, opencode, temporary, fixture, *, passwd="/etc/passwd", home="/tmp"):
    return ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--unshare-net",
            "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
            "--bind", temporary, str(ROOT), "--ro-bind", str(SCRIPTS), "/hos/scripts",
            "--ro-bind", str(SCRIPTS.parent / "config"), "/hos/config", "--ro-bind", str(HERE), "/hos/tests/fixtures",
            "--ro-bind", str(hc.resolve(strict=True)), "/hc", "--ro-bind", str(opencode.resolve(strict=True)),
            "/opencode", "--setenv", "HOME", str(home), "--setenv", "PATH", "/usr/bin:/bin", "--chdir", str(ROOT), "--",
            "/usr/bin/python3", "-B", f"/hos/tests/fixtures/{fixture}",
            "--outside-netns", os.readlink("/proc/self/ns/net")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", type=Path)
    parser.add_argument("--opencode", type=Path)
    parser.add_argument("--lose-report-reply", action="store_true", help="kill the controller after the first native report commit")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        print(json.dumps(capsule(args.outside_netns, LostReplyGateway if args.lose_report_reply else ScriptedGateway)))
        return
    require(args.hc and args.hc.is_absolute() and args.opencode and args.opencode.is_absolute(),
            "supply absolute native Herdr and OpenCode executables")
    with tempfile.TemporaryDirectory(prefix="hos-worker-report-cpu-") as temporary:
        argv = capsule_command(args.hc, args.opencode, temporary, Path(__file__).name)
        if args.lose_report_reply:
            boundary = argv.index("--")
            argv[boundary:boundary] = ["--ro-bind", str(SCRIPTS), str(REAL_CONTROLLER.parent), "--ro-bind",
                                       str(HERE / "private_hos_native_report_reply_cut.py"), "/hos/scripts/hos-supervisor"]
            argv.append("--lose-report-reply")
        sp.run(argv, check=True, timeout=70)


if __name__ == "__main__":
    main()
