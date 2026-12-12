"""Private scripted Codex resume and one native Pi dispatch in the installed layout."""

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import uuid

from private_codex_attested_resume import (CLOUD, CODEX_ANSWER, PROJECT, REPORT, ROOT, TOOLS, ResumeResponses, Trial,
                                           provider, require)
from private_hos_pi_launcher import (HC, INITIAL_LEAD, MODEL_REL, SELF, SUPERVISOR, WORKER_SCOPE, HostFixture,
                                     gateway_call, message_text, private_gateway, wait_for)


HERE = Path("/candidate/lib")
PACKAGE = Path("/package")
ACTION, NAME = "resume-pi-action", "resume-pi-worker"
WRONG = "another-pi-action"
MARKER = "HOS-RESUMED-CODEX-PI-91"
TASK = f"Return only {MARKER}. Use no tools and make no edits."
PROMPT = "Inspect the private HOS tools for the operator-approved Pi assignment."
NO_OPTION = "Default Codex resume does not offer Pi delegation."
WRONG_THREAD = "The wrong Codex thread could not dispatch Pi."
COMPLETE = "Codex received the exact approved Pi spawn receipt."
WRONG_ACTION = "FENCED: resumed Pi request does not match the approved launch"
FENCED_THREAD = "FENCED: Codex resume lacks a valid attestation for this launch"


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def sha(value):
    return hashlib.sha256(value).hexdigest()


def mounts(scripts, hc, package):
    argv = ["--tmpfs", "/run", "--dir", f"/run/user/{os.getuid()}", "--tmpfs", "/usr/local",
            "--dir", "/usr/local/bin", "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin"]
    files = {Path(HC): hc.resolve(strict=True), PACKAGE: package.resolve(strict=True),
             Path(SELF): scripts.parent / "tests/fixtures/private_hos_pi_launcher.py",
             HERE / "hos-numbered-read.mjs": scripts.parent / "pi-extensions/hos-numbered-read.mjs",
             HERE / "context/managed-chat-opencode.json": scripts.parent / "config/opencode.json"}
    for name in ("hos", "hos-gateway", "hos-supervisor", "hos-mcp", "hos_pi_worker.py", "hos-cloud-resume",
                 "hos-cloud-session-hook", "hos-handover-capture", "hos-plan-attribution"):
        files[HERE / name] = scripts / name
    for target, source in files.items():
        argv.extend(("--ro-bind", str(source), str(target)))
    return argv


class DelegationResponses(ResumeResponses):
    def resume_response(self):
        length = int(self.headers.get("Content-Length", 0))
        require(self.path == "/v1/responses" and "Authorization" not in self.headers and 0 < length <= 512 * 1024,
                "expected credential-free private Responses input")
        payload = json.loads(self.rfile.read(length))
        wire = encoded(payload["input"]).decode()
        require(payload["stream"] is True and PROMPT in wire and CODEX_ANSWER in wire,
                "Codex missed the exact resumed prompt or original history")
        namespaces = [tool for tool in payload["tools"] if tool.get("name") == "mcp__hos"]
        require(len(namespaces) == 1, f"expected one native HOS MCP namespace, got {len(namespaces)}")
        (namespace,) = namespaces
        offers = {tool["name"] for tool in namespace["tools"]}
        server = self.server
        trial, mode, step = server.trial, server.mode, server.step
        expected = {name for name, _ in TOOLS}
        if mode != "default":
            expected.add("hos_spawn")
        require(offers == expected, f"unexpected {mode} native MCP tools: {sorted(offers)}")
        if mode == "wrong-thread":
            require(not server.receipt.exists(), "wrong native thread wrote a resume attestation")
        else:
            wait_for(lambda: len(list(server.launch_temp.glob("hos-codex-resume-*/resume-attestation.json"))) == 1,
                     "official launcher did not produce exactly one native resume receipt before model input", timeout=3)
            self.operator_receipt(server)
            sidecar = server.operator_observed[0] / "pi-delegation.json"
            if mode == "default":
                require(not sidecar.exists(), "default launch staged Pi delegation")
            else:
                trial.check_scope(sidecar, server.operator_observed[2])
        if step:
            (previous,) = [row["output"] for row in payload["input"] if row.get("type") == "function_call_output"
                           and row.get("call_id") == f"call_{mode}_{step - 1}"]
            trial.check_result(previous, mode, step)
        turns = {"default": (), "wrong-thread": (ACTION,), "approved": (WRONG, ACTION)}[mode]
        require(step <= len(turns), f"unexpected extra private Codex turn: {mode}")
        if step < len(turns):
            item = {"type": "function_call", "id": f"fc_{mode}_{step}", "call_id": f"call_{mode}_{step}",
                    "namespace": namespace["name"], "name": "hos_spawn", "status": "completed",
                    "arguments": json.dumps(dict(trial.spawn, action_id=turns[step]))}
        else:
            answer = {"default": NO_OPTION, "wrong-thread": WRONG_THREAD, "approved": COMPLETE}[mode]
            item = {"type": "message", "id": f"msg_{mode}", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": answer, "annotations": []}]}
        server.step += 1
        server.requests += 1
        self.write_response(item, f"{mode}_{step}")


class PiResume(Trial):
    def __init__(self):
        super().__init__(operator=True)
        self.worker = ROOT / "pi-checkout"
        self.git("worktree", "add", "--detach", self.worker)
        self.head, self.common = self.git("-C", self.worker, "rev-parse", "HEAD", "--path-format=absolute",
                                         "--git-common-dir").splitlines()
        self.worktree_id = sha(os.fsencode(self.worker))
        self.spawn = {"action_id": ACTION, "role": "documenter", "name": NAME, "task": TASK,
                      "expected_head": self.head, "harness": "pi"}
        payload = {key: self.spawn[key] for key in ("role", "name", "task", "expected_head")}
        payload.update(cwd=str(self.worker), git_common_dir=self.common, mode="shared-gpu-q4-pi",
                       pi={"package": str(PACKAGE), "writable_files": [], "resume_action_id": None, "session_id": None})
        self.digest = sha(encoded(payload))
        self.pin = ("--holder", CLOUD, "--generation", "3")

    def controller(self, *args, data=None, expected=0):
        value = self.command(SUPERVISOR, "--project", PROJECT, *args, data=data, expected=expected)
        return json.loads(value) if value else None

    def native(self, *args):
        return json.loads(self.command("hc", *args))

    def staged_scope(self, nonce):
        info = self.worker.stat()
        return {"nonce": nonce, "action_id": ACTION, "worktree": str(self.worker), "package": str(PACKAGE),
                "expected_head": self.head, "worktree_identity": [info.st_dev, info.st_ino]}

    def check_scope(self, sidecar, nonce):
        info = sidecar.lstat()
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                and info.st_uid == os.geteuid() and json.loads(sidecar.read_bytes()) == self.staged_scope(nonce),
                "operator staged a different or unprotected Pi scope")

    def action(self):
        return self.controller("action-status", ACTION)

    def check_result(self, previous, mode, step):
        outputs = [previous] if isinstance(previous, str) else [item["text"] for item in previous if "text" in item]
        if mode == "wrong-thread" or step == 1:
            expected = FENCED_THREAD if mode == "wrong-thread" else WRONG_ACTION
            require(expected in "\n".join(outputs) and self.action() == self.approval and not self.host.requests
                    and not self.hos.shared_registry() and not self.native("ls", "--all", "--json")["terminals"],
                    f"{mode} refusal touched worker state, or did not return the exact fence: {outputs}")
            return
        (result,) = [json.loads(value) for value in outputs if value.lstrip().startswith("{")]
        action = self.action()
        require(result == action and action["state"] == "applied" and action["payload_sha256"] == self.digest
                and re.fullmatch(rf"{self.core}:t[0-9a-z]+", action["reference"]), "wrong native spawn result")

    def pi_reply(self, handler, body, sid):
        action = self.action()
        users = [message_text(row["content"]) for row in body["messages"] if row["role"] == "user"]
        require(users == [INITIAL_LEAD + WORKER_SCOPE + TASK] and not self.host.requests
                and action["state"] == "applied" and action["payload_sha256"] == self.digest
                and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", sid), "unexpected private Pi turn")
        child = self.native("get", action["reference"].split(":")[1], "--json")
        (registration,) = self.hos.shared_registry()
        require(child["pid"] == registration["pid"] and child["state"] == "live"
                and child["cwd"] == str(self.worker) and child["name"] == NAME and child.get("parent") is None
                and child["labels"] == {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": self.worktree_id}
                and registration["name"] == NAME and registration["pi"]["owner"] == self.owner == self.hos.pi_shared_owner()
                and not self.host.held("agent-gpu"), "native Pi child did not use the exact gateway owner")
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        self.host.requests.append(("approved", sid))
        handler.emit(MARKER, "stop")
        handler.wfile.write(b"data: [DONE]\n\n")

    def set_mode(self, server, mode, approved):
        server.phase, server.mode, server.step, server.error = "resume", mode, 0, None
        server.operator_scope = approved
        server.operator_observed = None
        server.launch_temp = self.launch_temp

    def verify_finish(self, server, original, raw, expected, steps):
        session, rollout, inode = original
        rows = [json.loads(line) for line in raw.splitlines()]
        require(server.error is None and server.step == steps and rollout.stat().st_ino == inode
                and expected.encode() in rollout.read_bytes()
                and any(row.get("thread_id") == session for row in rows)
                and any(row.get("item", {}).get("text") == expected for row in rows),
                f"private native Codex did not finish in the expected thread: {server.error}")

    def operator_resume(self, server, original, approved, *, pi):
        self.set_mode(server, "approved" if pi else "default", approved)
        args = list(self.operator_args(approved, prompt=PROMPT))
        args[2] = str(HERE / "hos-cloud-resume")
        if pi:
            args.extend(("--pi-action", ACTION, "--pi-worktree", str(self.worker), "--pi-package", str(PACKAGE)))
        result = subprocess.run(args, cwd=self.repo, env={**self.env, "TMPDIR": str(self.launch_temp)},
                                text=True, capture_output=True, timeout=25)
        require(result.returncode == 0, f"private operator resume failed: {server.error or result.stderr[-1800:]}")
        self.verify_finish(server, original, result.stdout, COMPLETE if pi else NO_OPTION, 3 if pi else 1)
        require(server.operator_observed is not None, "official launcher did not produce native attestation")
        directory, _, nonce = server.operator_observed
        require(not directory.exists() and not list(self.launch_temp.iterdir()), "private operator artifacts survived resume")
        return nonce

    def wrong_native_thread(self, server, other, approved):
        self.set_mode(server, "wrong-thread", None)
        nonce = uuid.uuid4().hex
        manifest = self.manifest("wrong-pi-launch", dict({key: value for key, value in approved.items()
                                                          if key != "original_generation"}, nonce=nonce))
        sidecar = manifest.with_name("pi-delegation.json")
        with os.fdopen(os.open(sidecar, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(encoded(self.staged_scope(nonce)))
        server.receipt = manifest.with_name("resume-attestation.json")
        env = {"HOS_CODEX_RESUME_MANIFEST": str(manifest), "HOS_MCP_CLOUD_RESUME_MANIFEST": str(manifest),
               "HOS_MCP_CLOUD_RESUME_NONCE": nonce, "HOS_SUPERVISOR_PROJECT": PROJECT,
               "HOS_SUPERVISOR_ID": CLOUD, "HOS_SUPERVISOR_GEN": "3"}
        overrides = {"command": sys.executable, "args": ["-I", "-B", str(HERE / "hos-mcp")], "cwd": str(self.repo),
                     "env_vars": ["HOS_HANDOVER_ARTIFACT_ROOT", "HOS_SUPERVISOR_STATE_DIR", *env], "enabled": True,
                     "env.HOS_MCP_CLOUD_RESUME_PI": "1", "env.HOS_MCP_CLOUD_RESUME_PI_SHA256": sha(sidecar.read_bytes())}
        config = [item for key, value in overrides.items() for item in ("-c", f"mcp_servers.hos.{key}={json.dumps(value)}")]
        try:
            raw = self.command("/codex", "exec", "resume", "--json", *config, other[0], PROMPT, extra_env=env)
        except RuntimeError as error:
            if server.error:
                raise RuntimeError(f"wrong-thread native control failed: {server.error}") from error
            raise
        self.verify_finish(server, other, raw, WRONG_THREAD, 2)
        require(not server.receipt.exists(), "wrong native thread left a resume witness")
        return nonce

    def result(self):
        action = self.action()
        address = action["reference"].split(":")[1]

        def finished():
            child = self.native("get", address, "--json")
            return child if child["state"] == "finished" and child.get("exit_code") == 0 else None

        wait_for(finished, "approved native Pi child did not finish", timeout=12)
        custody = self.controller("pi-custody", ACTION)
        reports = self.controller("inbox")
        (report,) = [item for item in reports if item["id"] != REPORT]
        ((_, sid),) = self.host.requests
        directory = self.hos.ASSIGNMENTS / ".pi" / custody["job"] / "sessions"
        (transcript,) = directory.iterdir()
        data, info = transcript.read_bytes(), transcript.stat()
        require(custody["session"] == sid == json.loads(data.splitlines()[0])["id"]
                and custody["evidence"] == [len(data), info.st_dev, info.st_ino, sha(data)]
                and custody["report_sha256"] == sha(report["body"].encode()) and custody["report_id"] == report["id"]
                and custody["reference"] == action["reference"] and report["generation"] == 3
                and report["body"].splitlines()[-1].strip() == MARKER and MARKER.encode() in data
                and not self.hos.shared_registry() and not self.host.held(self.host.lease_names[-1])
                and not self.git("-C", self.worker, "status", "--porcelain"), "Pi custody or exact lease cleanup failed")
        return {"verified": True, "codex": self.version, "provider": "scripted CPU", "codex_requests": 8,
                "pi_requests": 1, "spawn_reference": action["reference"], "pi_session": sid, "report": report["id"],
                "unconfigured_spawn_hidden": True, "wrong_native_thread_refused": True, "wrong_action_refused": True}

    def exercise(self, server):
        server.trial = self
        original, other, approved = self.prepare_handback(server)
        # Native Codex requires a separate local approval policy for this MCP tool.
        # The HOS controller still requires the exact digest-bound action below.
        with (self.home / "config.toml").open("a") as stream:
            stream.write('\n[mcp_servers.hos.tools.hos_spawn]\napproval_mode = "approve"\n')
        self.core = self.native("server", "status", "--json")["core"]["id"]
        target = f"worktree:{self.core}:{self.worktree_id}"
        self.approval = self.controller("action-approve", ACTION, *self.pin, "--kind", "spawn", "--target", target,
                                        "--payload-sha256", self.digest)
        require(self.approval["state"] == "approved", "exact Pi action was not approved")
        default = self.operator_resume(server, original, approved, pi=False)
        require(self.action() == self.approval and not self.host.requests, "default launch started Pi")
        wrong = self.wrong_native_thread(server, other, approved)
        selected = self.operator_resume(server, original, approved, pi=True)
        require(len({default, wrong, selected}) == 3 and server.posts == server.requests == 8 and not self.host.errors,
                "private launch counts or isolation changed")
        return self.result()


def run():
    home = Path.home()
    os.environ["HOME"] = str(home)
    config = home / ".config/hos"
    config.mkdir(mode=0o700, parents=True)
    (config / "host.env").write_text(f"HOS_MEM_FLOOR_GIB=0\nGUFO_MODEL_REL={MODEL_REL}\n")
    fixture = ROOT / "gpu-fixture"
    fixture.mkdir(mode=0o700)
    host = HostFixture(fixture, shared=True)
    host.runtime = Path(f"/run/user/{os.getuid()}")
    host.runtime.chmod(0o700)
    bin_dir = Path("/usr/local/bin")
    (bin_dir / "hc").symlink_to(HC)
    for binary, mode in (("systemctl", "--unit-shim"), ("podman", "--podman-shim")):
        shim = bin_dir / binary
        shim.write_text("#!/bin/sh\n" + shlex.join(("/usr/bin/env", f"FIXTURE_SYSTEMD_SOCKET={host.address}",
                        "/usr/bin/python3", "-B", SELF, mode)) + ' "$@"\n')
        shim.chmod(0o700)
    trial = PiResume()
    host.native_scope, host.effort = trial, "medium"
    host.lease_names = ("gpu", "wt-" + hashlib.sha1(os.fsencode(trial.worker)).hexdigest()[:16])
    trial.host = host
    with host.service(), private_gateway(host) as (hos, _lane), provider(DelegationResponses) as server:
        trial.hos = hos
        require(gateway_call("/ready")[0] == 200 and host.held("gpu"), "private Q4 gateway did not acquire its lease")
        trial.owner = hos.pi_shared_owner()
        trial.native("server", "start", "--json")
        try:
            result = trial.exercise(server)
        finally:
            trial.native("server", "stop", "--json")
    require(not any(host.held(lease) for lease in host.lease_names) and host.gpu is None, "private Q4 teardown failed")
    return {**result, "private_gateway_and_gpu_lease_released": True}
