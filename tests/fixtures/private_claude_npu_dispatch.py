"""Verify native OpenCode reporting after an attested Claude resume, using a private scripted gateway."""

import contextlib
import fcntl
import hashlib
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import stat
import threading

from private_hos_native_worker_reports import (MESSAGE, MODEL, RETRY, ScriptedGateway, json_bytes,
                                               require, scripted_stream, sha, wait_for)


OPEN_CODE = Path("/opencode")
RUNTIME = Path("/scratch/npu-runtime")
FINAL = "Private native report completed."


def private_npu_env():
    RUNTIME.mkdir(mode=0o700)
    return {"HOS_HC": "/hc", "HC_SOCKET": "/scratch/npu-core.sock", "HC_SESSION": "fixture-claude-npu",
            "XDG_RUNTIME_DIR": str(RUNTIME)}


def held(name):
    try:
        with (RUNTIME / "hos" / f"{name}.lock").open("rb") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


class NpuGateway(ScriptedGateway):
    def require_native_worker(self):
        trial = self.server.trial
        action = trial.action()
        trial.check_spawn(action)
        terminal = trial.child(action)
        require(terminal["state"] == "live" and terminal.get("parent") is None and terminal["name"] == trial.spawn["name"]
                and terminal["cwd"] == str(trial.worker)
                and terminal["labels"] == {"hos-project": trial.project, "hos-action": action["id"],
                                           "hos-worktree": trial.worktree_id}
                and held("agent-npu") and held(trial.worktree_lease) and not held("agent-gpu"),
                "the request did not originate from the exact NPU worker under its normal leases")

    def report_turn(self, request):
        self.require_native_worker()
        state = self.server
        outputs = [json.dumps(row["content"]) for row in request["messages"] if row["role"] == "tool"]
        turn = state.turn
        require(turn in (0, 1) and len(outputs) == turn, "unexpected OpenCode tool sequence")
        state.turn += 1
        if turn:
            state.report_id, = re.findall(r"stored report ([a-f0-9]{32})", outputs[0])
            return scripted_stream(MODEL, {"content": FINAL}, "stop")
        args = {"command": f'hos report --id {RETRY} "{MESSAGE}"', "description": "Publish fixture output"}
        function = {"name": "shell", "arguments": json.dumps(args)}
        return scripted_stream(MODEL, {"tool_calls": [{"index": 0, "id": "report-0", "type": "function",
                                                       "function": function}]}, "tool_calls")


class NpuDispatch:
    gateway_handler = NpuGateway

    def __init__(self, run, supervisor, git, project, worker, action, holder, head, sequence, *,
                 opencode=OPEN_CODE, task=None):
        self.run, self.supervisor, self.git = run, supervisor, git
        self.project, self.worker, self.holder, self.sequence = project, worker, holder, sequence
        self.opencode = opencode
        self.spawn = {"action_id": action, "name": "fixture-npu-explorer", "role": "explorer",
                      "task": self.gateway_handler.prompt if task is None else task,
                      "expected_head": head, "native_report": True}
        payload = {key: self.spawn[key] for key in ("role", "name", "task", "expected_head")}
        payload.update(cwd=str(worker), git_common_dir=git("rev-parse", "--path-format=absolute", "--git-common-dir"),
                       mode="native-npu-report", opencode=str(opencode), profile="light")
        self.digest = sha(json_bytes(payload))
        self.worktree_id = sha(os.fsencode(worker))
        self.worktree_lease = "wt-" + hashlib.sha1(os.fsencode(worker)).hexdigest()[:16]

    def native(self, *args):
        return json.loads(self.run("/hc", *args))

    def approve(self):
        self.core = self.native("server", "status", "--json")["core"]["id"]
        self.target = f"worktree:{self.core}:{self.worktree_id}"
        approval = self.supervisor("action-approve", self.spawn["action_id"], "--holder", self.holder,
                                   "--generation", "3", "--kind", "spawn", "--target", self.target,
                                   "--payload-sha256", self.digest)
        require(approval["state"] == "approved", "native NPU spawn was not approved")

    @contextlib.contextmanager
    def serve(self):
        self.native("server", "start", "--json")
        try:
            self.approve()
            with ThreadingHTTPServer(("127.0.0.1", 18091), self.gateway_handler) as gateway:
                self.gateway = gateway
                gateway.trial, gateway.turn, gateway.errors = self, 0, []
                worker = threading.Thread(target=gateway.serve_forever, kwargs={"poll_interval": .02})
                worker.start()
                try:
                    yield self
                finally:
                    gateway.shutdown()
                    worker.join(2)
                require(not worker.is_alive(), "private NPU gateway did not exit")
        finally:
            self.native("server", "stop", "--json")

    def check_scope(self, launch_dir, nonce):
        sidecar = launch_dir / "npu-delegation.json"
        info, worker, binary = sidecar.lstat(), self.worker.stat(), self.opencode.stat()
        binary_identity = [binary.st_dev, binary.st_ino, binary.st_size, binary.st_mtime_ns, binary.st_ctime_ns]
        expected = {"nonce": nonce, "action_id": self.spawn["action_id"], "worktree": str(self.worker),
                    "opencode": str(self.opencode), "expected_head": self.spawn["expected_head"],
                    "worktree_identity": [worker.st_dev, worker.st_ino], "opencode_identity": binary_identity}
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                and info.st_uid == os.geteuid() and json.loads(sidecar.read_bytes()) == expected
                and not (launch_dir / "pi-delegation.json").exists(), "native NPU launch scope differs")

    def action(self):
        return self.supervisor("action-status", self.spawn["action_id"])

    def check_spawn(self, result):
        require(result == self.action() and result["state"] == "applied" and result["payload_sha256"] == self.digest
                and result["target"] == self.target and result["holder"] == self.holder and result["generation"] == 3
                and result["checkpoint_sequence"] == self.sequence
                and re.fullmatch(rf"{self.core}:t[0-9a-z]+", result["reference"]),
                "Claude did not receive the exact checkpoint-bound NPU spawn receipt")

    def child(self, action):
        return self.native("get", action["reference"].split(":")[1], "--json")

    def verified_report(self, original_report, action):
        report, = [item for item in self.supervisor("inbox") if item["id"] != original_report]
        source = self.supervisor("native-report-source", report["id"])
        require(report["body"] == MESSAGE and report["generation"] == 3 and report["worker"] == self.spawn["name"]
                and source == {
                    "project": self.project, "action_id": self.spawn["action_id"], "report_id": report["id"],
                    "reference": action["reference"], "holder": self.holder, "generation": 3,
                    "worker": self.spawn["name"], "target": self.target, "payload_sha256": self.digest,
                    "report_sha256": sha(MESSAGE.encode()),
                } and self.git("-C", str(self.worker), "rev-parse", "HEAD") == self.spawn["expected_head"]
                and not self.git("-C", str(self.worker), "status", "--porcelain"),
                "native report provenance or checkout differed")
        return report

    def finish(self, original_report):
        action = self.action()

        def finished():
            require(not self.gateway.errors, str(self.gateway.errors))
            return self.child(action)["state"] == "finished"

        wait_for(finished, "approved native OpenCode did not finish", seconds=18)
        require(self.child(action).get("exit_code") == 0 and self.gateway.turn == 2,
                "approved OpenCode did not complete its exact tool turn")
        report = self.verified_report(original_report, action)
        require(report["id"] == self.gateway.report_id and not held("agent-npu") and not held(self.worktree_lease)
                and not list(Path("/tmp").glob("hos-native-worker-*")),
                "native report provenance, checkout or worker cleanup differed")
        return {"opencode": self.run(str(OPEN_CODE), "--version"), "native_shell_reports": 1,
                "npu_worker_requests": 2, "native_npu_reference": action["reference"], "npu_report": report["id"],
                "npu_worker_leases_released": True, "checkpoint_sequence": self.sequence}, report
