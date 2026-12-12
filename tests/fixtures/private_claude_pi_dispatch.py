"""Private scripted Pi gateway and native worker evidence for Claude's operator resume."""

import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat

from private_codex_resume_pi import PACKAGE, sha
from private_hos_pi_launcher import (HC, INITIAL_LEAD, MODEL_REL, SELF, WORKER_SCOPE, HostFixture,
                                     gateway_call, message_text, private_gateway, require, wait_for)


MARKER = "HOS-RESUMED-CLAUDE-PI-37"
TASK = f"Return only {MARKER}. Use no tools and make no edits."


class PiDispatch:
    def __init__(self, run, supervisor, git, project, worker, spawn, sequence):
        self.run, self.supervisor, self.git = run, supervisor, git
        self.project, self.worker, self.spawn, self.sequence = project, worker, spawn, sequence
        self.action_id = spawn["action_id"]
        self.worktree_id = sha(os.fsencode(worker))

    def native(self, *args):
        return json.loads(self.run("hc", *args))

    @contextlib.contextmanager
    def serve(self):
        home = Path.home()
        config = home / ".config/hos"
        config.mkdir(mode=0o700, parents=True)
        (config / "host.env").write_text(f"HOS_MEM_FLOOR_GIB=0\nGUFO_MODEL_REL={MODEL_REL}\n")
        root = Path("/scratch/gpu-fixture")
        root.mkdir(mode=0o700)
        host = HostFixture(root, shared=True)
        host.runtime = Path(f"/run/user/{os.getuid()}")
        host.runtime.chmod(0o700)
        host.native_scope, host.effort = self, "medium"
        host.lease_names = ("gpu", "wt-" + hashlib.sha1(os.fsencode(self.worker)).hexdigest()[:16])
        self.host = host
        bin_dir = Path("/usr/local/bin")
        (bin_dir / "hc").symlink_to(HC)
        for binary, mode in (("systemctl", "--unit-shim"), ("podman", "--podman-shim")):
            shim = bin_dir / binary
            command = ("/usr/bin/env", f"FIXTURE_SYSTEMD_SOCKET={host.address}", "/usr/bin/python3", "-B", SELF, mode)
            shim.write_text("#!/bin/sh\n" + shlex.join(command) + ' "$@"\n')
            shim.chmod(0o700)
        with host.service(), private_gateway(host) as (self.hos, _lane):
            require(gateway_call("/ready")[0] == 200 and host.held("gpu"), "private Q4 gateway did not acquire its lease")
            self.owner = self.hos.pi_shared_owner()
            self.native("server", "start", "--json")
            try:
                self.core = self.native("server", "status", "--json")["core"]["id"]
                yield self
            finally:
                self.native("server", "stop", "--json")
        require(not any(host.held(lease) for lease in host.lease_names) and host.gpu is None,
                "private Q4 gateway or leases survived teardown")

    def check_scope(self, directory, nonce):
        sidecar = directory / "pi-delegation.json"
        info, worker = sidecar.lstat(), self.worker.stat()
        expected = {"nonce": nonce, "action_id": self.action_id, "worktree": str(self.worker),
                    "package": str(PACKAGE), "expected_head": self.spawn["expected_head"],
                    "worktree_identity": [worker.st_dev, worker.st_ino]}
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                and info.st_uid == os.geteuid() and json.loads(sidecar.read_bytes()) == expected,
                "operator staged a different or unprotected Pi scope")

    def action(self):
        return self.supervisor("action-status", self.action_id)

    def check_spawn(self, result):
        require(result == self.action() and result["state"] == "applied"
                and result["payload_sha256"] == self.approval["payload_sha256"]
                and result["generation"] == self.approval["generation"] == 3
                and result["checkpoint_sequence"] == self.sequence
                and re.fullmatch(rf"{self.core}:t[0-9a-z]+", result["reference"]),
                "Claude did not receive the exact checkpoint-bound native spawn receipt")

    def child(self, action):
        return self.native("get", action["reference"].split(":")[1], "--json")

    def pi_reply(self, handler, body, session):
        action = self.action()
        self.check_spawn(action)
        users = [message_text(row["content"]) for row in body["messages"] if row["role"] == "user"]
        require(users == [INITIAL_LEAD + WORKER_SCOPE + TASK] and not self.host.requests,
                "unexpected private Pi turn")
        child = self.child(action)
        registration, = self.hos.shared_registry()
        require(child["pid"] == registration["pid"] and child["state"] == "live"
                and child["cwd"] == str(self.worker) and child["name"] == self.spawn["name"] and child.get("parent") is None
                and child["labels"] == {"hos-project": self.project, "hos-action": self.action_id,
                                        "hos-worktree": self.worktree_id}
                and registration["name"] == self.spawn["name"]
                and registration["pi"]["owner"] == self.owner == self.hos.pi_shared_owner()
                and not self.host.held("npu") and not self.host.held("agent-npu"),
                "native Pi child did not use the exact private gateway owner")
        self.host.requests.append(session)
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        handler.emit(MARKER, "stop")
        handler.wfile.write(b"data: [DONE]\n\n")

    def finish(self, original_report):
        action = self.action()

        def finished():
            child = self.child(action)
            return child["state"] == "finished" and child.get("exit_code") == 0

        wait_for(finished, "approved native Pi child did not finish")
        custody = self.supervisor("pi-custody", self.action_id)
        report, = [item for item in self.supervisor("inbox") if item["id"] != original_report]
        session, = self.host.requests
        transcript, = (self.hos.ASSIGNMENTS / ".pi" / custody["job"] / "sessions").iterdir()
        data, info = transcript.read_bytes(), transcript.stat()
        require(custody["session"] == session == json.loads(data.splitlines()[0])["id"]
                and custody["evidence"] == [len(data), info.st_dev, info.st_ino, sha(data)]
                and custody["report_sha256"] == sha(report["body"].encode()) and custody["report_id"] == report["id"]
                and custody["reference"] == action["reference"] and report["generation"] == 3
                and report["body"].splitlines()[-1].strip() == MARKER and MARKER.encode() in data
                and not self.hos.shared_registry() and not self.host.held(self.host.lease_names[-1])
                and not self.host.errors and not self.git("-C", str(self.worker), "status", "--porcelain"),
                "Pi custody or exact lease cleanup failed")
        proof = {"pi_requests": 1, "pi_workers_launched": 1, "pi_spawn_reference": action["reference"],
                 "pi_session": session, "pi_report": report["id"], "checkpoint_sequence": self.sequence,
                 "private_gateway_and_leases_released": True}
        return proof, report
