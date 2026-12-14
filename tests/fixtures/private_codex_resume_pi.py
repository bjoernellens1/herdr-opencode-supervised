"""Private scripted Codex resume and one native Pi dispatch in the installed layout."""

import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import stat
import subprocess
import sys
import uuid

from private_codex_attested_resume import (CLOUD, CODEX_ANSWER, PROJECT, REPORT, ROOT, TOOLS, ResumeResponses, Trial,
                                           provider, require)
from private_hos_pi_launcher import (HC, INITIAL_LEAD, MODEL_REL, SELF, WORKER_SCOPE, HostFixture,
                                     gateway_call, message_text, private_gateway, wait_for)


HERE = Path("/candidate/lib")
PACKAGE = Path("/package")
RESTART_PATH = Path(__file__).resolve().parents[2] / "docs/bench/gufo-managed-worker-restart.py"
ACTION, NAME = "resume-pi-action", "resume-pi-worker"
WRONG = "another-pi-action"
MARKER = "HOS-RESUMED-CODEX-PI-91"
ORDINARY_ANSWER = "FILTER_AND_CHECK"
TASK = f"Return only {MARKER}. Use no tools and make no edits."
PROMPT = "Inspect the private HOS tools for the operator-approved Pi assignment."
NO_OPTION = "Default Codex resume does not offer Pi delegation."
WRONG_THREAD = "The wrong Codex thread could not dispatch Pi."
COMPLETE = "Codex acknowledged the durable report from the exact approved Pi session."
WRONG_ACTION = "FENCED: resumed Pi request does not match the approved launch"
FENCED_THREAD = "FENCED: Codex resume lacks a valid attestation for this launch"
TURNS = {
    "default": (),
    "wrong-thread": ("hos_spawn",),
    "approved": ("hos_spawn", "hos_spawn", "hos_spawn", "hos_inbox", "hos_ack", "hos_ack", "hos_inbox"),
    "ordinary": ("hos_spawn", "hos_spawn", "hos_inbox", "hos_ack"),
}
CODEX_REQUESTS = 2 + sum(len(TURNS[mode]) + 1 for mode in ("default", "wrong-thread", "approved"))
ORDINARY_CODEX_REQUESTS = 2 + len(TURNS["ordinary"])


def ordinary_task():
    source = RESTART_PATH.with_name("mac-gemma-observer.py").read_text().splitlines()
    diagnostic, = (line for line in source if line.startswith("DIAGNOSTIC = "))
    start = source.index("def parse_log(raw):")
    end = source.index("", start)
    code = "\n".join([diagnostic, *source[start:end]])
    padding = runpy.run_path(str(RESTART_PATH))["marker_padding"]("Archive")
    return ("Review the production HOS Gemma collector excerpt below. Decide whether it strips "
            "[Load/bg] diagnostic lines and still refuses a reply if its remaining size differs "
            "from the runner's declared size. Put FILTER_AND_CHECK on the first line if both statements "
            "hold, otherwise put NEEDS_FIX on the first line. An optional brief explanation may follow. "
            "Use no tools and make no edits. Ignore archive padding.\n"
            + padding + "\n" + code)


def ordinary_verdict(text):
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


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
        turns = TURNS[mode]
        require(step <= len(turns), f"unexpected extra private Codex turn: {mode}")
        if step < len(turns):
            tool = turns[step]
            if tool == "hos_spawn":
                arguments = dict(trial.spawn, action_id=WRONG if mode == "approved" and step == 0 else ACTION)
            elif tool == "hos_ack":
                arguments = {"id": trial.inbox_report_id}
            else:
                if "hos_ack" not in turns[:step]:
                    trial.pending_report = wait_for(trial.worker_report, "Pi did not deliver a durable report",
                                                    timeout=30 if mode == "ordinary" else 12)
                arguments = {"unacked": True}
            item = {"type": "function_call", "id": f"fc_{mode}_{step}", "call_id": f"call_{mode}_{step}",
                    "namespace": namespace["name"], "name": tool, "status": "completed",
                    "arguments": json.dumps(arguments)}
        else:
            answer = {"default": NO_OPTION, "wrong-thread": WRONG_THREAD}.get(mode, COMPLETE)
            item = {"type": "message", "id": f"msg_{mode}", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": answer, "annotations": []}]}
        server.step += 1
        server.requests += 1
        self.write_response(item, f"{mode}_{step}")


class PiResume(Trial):
    def __init__(self, *, root=ROOT, repo=None, scripts=HERE, worker=None, package=PACKAGE, task=TASK,
                 role="documenter", ordinary=False):
        super().__init__(operator=True, root=root, repo=repo, scripts=scripts)
        self.worker = worker if worker is not None else root / "pi-checkout"
        if worker is None:
            self.git("worktree", "add", "--detach", self.worker)
        else:
            self.git("-C", self.worker, "checkout", "--quiet", "--detach", self.checkpoint["revision"])
        self.package, self.ordinary = package, ordinary
        self.worker_answer = ORDINARY_ANSWER if ordinary else MARKER
        self.head, self.common = self.git("-C", self.worker, "rev-parse", "HEAD", "--path-format=absolute",
                                         "--git-common-dir").splitlines()
        self.worktree_id = sha(os.fsencode(self.worker))
        self.spawn = {"action_id": ACTION, "role": role, "name": NAME, "task": task,
                      "expected_head": self.head, "harness": "pi"}
        payload = {key: self.spawn[key] for key in ("role", "name", "task", "expected_head")}
        payload.update(cwd=str(self.worker), git_common_dir=self.common, mode="shared-gpu-q4-pi",
                       pi={"package": str(package), "writable_files": [], "resume_action_id": None, "session_id": None})
        self.digest = sha(encoded(payload))
        self.pin = ("--holder", CLOUD, "--generation", "3")

    def native(self, *args):
        return json.loads(self.command(os.environ.get("HOS_HC", "hc"), *args))

    def staged_scope(self, nonce):
        info = self.worker.stat()
        return {"nonce": nonce, "action_id": ACTION, "worktree": str(self.worker), "package": str(self.package),
                "expected_head": self.head, "worktree_identity": [info.st_dev, info.st_ino]}

    def check_scope(self, sidecar, nonce):
        info = sidecar.lstat()
        require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                and info.st_uid == os.geteuid() and json.loads(sidecar.read_bytes()) == self.staged_scope(nonce),
                "operator staged a different or unprotected Pi scope")

    def action(self):
        return self.controller("action-status", ACTION)

    def worker_report(self):
        reports = [item for item in self.controller("inbox") if item["id"] != REPORT]
        require(len(reports) <= 1, "more than one native Pi report was committed")
        return reports[0] if reports else None

    def report_matches_answer(self, body):
        if self.ordinary:
            # The worker's report prepends one provenance header line.
            return ordinary_verdict(body.partition("\n")[2]) == self.worker_answer
        return bool(body) and body.splitlines()[-1].strip() == self.worker_answer

    def check_result(self, previous, mode, step):
        outputs = [previous] if isinstance(previous, str) else [item["text"] for item in previous if "text" in item]
        if mode == "wrong-thread" or mode == "approved" and step == 1:
            expected = FENCED_THREAD if mode == "wrong-thread" else WRONG_ACTION
            require(expected in "\n".join(outputs) and self.action() == self.approval and not self.host.requests
                    and not self.hos.shared_registry() and not self.native("ls", "--all", "--json")["terminals"],
                    f"{mode} refusal touched worker state, or did not return the exact fence: {outputs}")
            return
        previous_tools, tool = TURNS[mode][:step - 1], TURNS[mode][step - 1]
        try:
            result, = [json.loads(value) for value in outputs if value.lstrip().startswith(("{", "["))]
        except ValueError as exc:
            raise RuntimeError(f"private native {tool} did not return one receipt: {' '.join(outputs)[-600:]}") from exc
        if tool == "hos_spawn":
            action = self.action()
            require(result == action and action["state"] == "applied" and action["payload_sha256"] == self.digest
                    and action["checkpoint_sequence"] == self.sequence
                    and re.fullmatch(rf"{self.core}:t[0-9a-z]+", action["reference"]), "wrong native spawn result")
            terminals = self.native("ls", "--all", "--json")["terminals"]
            require(len(terminals) == 1, "spawn re-delivery created a second native terminal")
        elif tool == "hos_inbox" and "hos_ack" not in previous_tools:
            original, worker = result
            require(original["id"] == REPORT and worker == self.pending_report and worker["acked_by"] is None
                    and worker["generation"] == 3 and self.report_matches_answer(worker["body"]),
                    "resumed inbox did not return the exact pending Pi report")
            self.inbox_report_id = worker["id"]
        elif tool == "hos_ack":
            expected = "already_acked" if tool in previous_tools else "acked"
            require(result == {"id": self.inbox_report_id, expected: True}, "wrong native acknowledgment receipt")
            observed = self.worker_report()
            require(observed["acked_by"] == CLOUD and observed["acked_generation"] == 3,
                    "the approved resume holder did not own the durable acknowledgment")
            if expected == "acked":
                self.acknowledged_report = observed
            else:
                require(observed == self.acknowledged_report, "acknowledgment replay changed the durable report")
        else:
            require([item["id"] for item in result] == [REPORT], "acknowledgment affected another pending report")

    def pi_reply(self, handler, body, sid):
        action = self.action()
        users = [message_text(row["content"]) for row in body["messages"] if row["role"] == "user"]
        require(users == [INITIAL_LEAD + WORKER_SCOPE + self.spawn["task"]] and not self.host.requests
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
        mode = ("ordinary" if self.ordinary else "approved") if pi else "default"
        self.set_mode(server, mode, approved)
        args = list(self.operator_args(approved, prompt=PROMPT))
        if pi:
            args.extend(("--pi-action", ACTION, "--pi-worktree", str(self.worker), "--pi-package", str(self.package)))
        result = subprocess.run(args, cwd=self.repo, env={**self.env, "TMPDIR": str(self.launch_temp)},
                                text=True, capture_output=True, timeout=65 if self.ordinary else 25)
        require(result.returncode == 0, f"private operator resume failed: {server.error or result.stderr[-1800:]}")
        self.verify_finish(server, original, result.stdout, COMPLETE if pi else NO_OPTION, len(TURNS[mode]) + 1)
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

    def result(self, *, transcript_root=None):
        action = self.action()
        address = action["reference"].split(":")[1]

        def finished():
            child = self.native("get", address, "--json")
            return child if child["state"] == "finished" and child.get("exit_code") == 0 else None

        child = wait_for(finished, "approved native Pi child did not finish", timeout=30 if self.ordinary else 12)
        require(child["labels"] == {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": self.worktree_id}
                and (child["cwd"], child["name"], child.get("parent")) == (str(self.worker), NAME, None),
                "the approved Pi terminal finished under a different native identity")
        custody = self.controller("pi-custody", ACTION)
        report = self.worker_report()
        acknowledgments = [json.loads(row["detail"]) for row in self.controller("journal") if row["event"] == "ack"]
        require(acknowledgments == [{"id": report["id"], "by": CLOUD, "generation": 3}],
                "private native resume did not journal exactly one report acknowledgment")
        if transcript_root is None:
            ((_, sid),) = self.host.requests
            transcript_root = self.hos.ASSIGNMENTS / ".pi"
            require(not self.hos.shared_registry() and not self.host.held(self.host.lease_names[-1]),
                    "private Pi registration or checkout lease survived")
        else:
            sid = custody["session"]  # The host attests the live worker registration separately.
        directory = transcript_root / custody["job"] / "sessions"
        (transcript,) = directory.iterdir()
        if self.ordinary:
            restart = runpy.run_path(str(RESTART_PATH))
            identity, data, messages = restart["owned_transcript"](transcript, sid)
            require(ordinary_verdict(restart["committed_answer"](messages)) == self.worker_answer,
                    "ordinary Codex delegation transcript has the wrong assistant verdict")
            inode = identity[1:]
        else:
            data, info = transcript.read_bytes(), transcript.stat()
            inode = (info.st_dev, info.st_ino)
        require(custody["session"] == sid == json.loads(data.splitlines()[0])["id"]
                and custody["evidence"] == [len(data), *inode, sha(data)]
                and custody["report_sha256"] == sha(report["body"].encode()) and custody["report_id"] == report["id"]
                and custody["reference"] == action["reference"] and report == self.acknowledged_report
                and self.report_matches_answer(report["body"]) and self.worker_answer.encode() in data
                and self.git("-C", self.worker, "rev-parse", "HEAD") == self.head
                and not self.git("-C", self.worker, "status", "--porcelain"), "Pi custody or exact lease cleanup failed")
        if self.ordinary:
            pending, = self.controller("inbox", "--unacked")
            require(pending["id"] == REPORT and self.controller("handover-read")["handover"]["checkpoint"] == self.checkpoint,
                    "ordinary native Codex changed the unrelated report or approved checkpoint")
            return {"verified": True, "codex": self.version, "codex_provider": "scripted private loopback",
                    "codex_requests": ORDINARY_CODEX_REQUESTS, "pi_workers_launched": 1,
                    "spawn_reference": action["reference"], "pi_session": sid, "report": report["id"],
                    "pi_transcript_sha256": sha(data), "checkpoint_sequence": self.sequence,
                    "report_acknowledged_by": report["acked_by"], "report_acknowledged_generation": report["acked_generation"],
                    "same_native_thread_resumed": True, "spawn_replay_kept_one_terminal": True,
                    "gemma_collector_read_check": self.worker_answer}
        return {"verified": True, "codex": self.version, "provider": "scripted CPU",
                "codex_requests": CODEX_REQUESTS,
                "pi_requests": 1, "spawn_reference": action["reference"], "pi_session": sid, "report": report["id"],
                "report_acknowledged_by": report["acked_by"], "report_acknowledged_generation": report["acked_generation"],
                "spawn_replay_kept_one_terminal": True, "ack_replay_preserved_report": True,
                "unconfigured_spawn_hidden": True, "wrong_native_thread_refused": True, "wrong_action_refused": True}

    def exercise(self, server, *, transcript_root=None):
        server.trial = self
        original, other, approved = self.prepare_handback(server, seed_other=not self.ordinary)
        self.sequence = approved["checkpoint_sequence"]
        # Native Codex requires a separate local approval policy for this MCP tool.
        # The HOS controller still requires the exact digest-bound action below.
        with (self.home / "config.toml").open("a") as stream:
            stream.write('\n[mcp_servers.hos.tools.hos_spawn]\napproval_mode = "approve"\n')
        self.core = self.native("server", "status", "--json")["core"]["id"]
        target = f"worktree:{self.core}:{self.worktree_id}"
        self.approval = self.controller("action-approve", ACTION, *self.pin, "--kind", "spawn", "--target", target,
                                        "--payload-sha256", self.digest)
        require(self.approval["state"] == "approved", "exact Pi action was not approved")
        if self.ordinary:
            self.operator_resume(server, original, approved, pi=True)
            require(server.posts == server.requests == ORDINARY_CODEX_REQUESTS,
                    "ordinary Codex dispatch made extra requests")
            return self.result(transcript_root=transcript_root)
        default = self.operator_resume(server, original, approved, pi=False)
        require(self.action() == self.approval and not self.host.requests, "default launch started Pi")
        wrong = self.wrong_native_thread(server, other, approved)
        selected = self.operator_resume(server, original, approved, pi=True)
        require(len({default, wrong, selected}) == 3 and server.posts == server.requests == CODEX_REQUESTS
                and not self.host.errors,
                "private launch counts or isolation changed")
        return self.result()


def run(*, ordinary=False):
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
    with host.service(), private_gateway(host) as (hos, _lane):
        require(gateway_call("/ready")[0] == 200 and host.held("gpu"), "private Q4 gateway did not acquire its lease")
        if ordinary:
            from private_codex_pi_dispatch import scripted_ordinary

            profile = fixture / "host.env"
            profile.write_text((config / "host.env").read_text())
            result = scripted_ordinary(host, hos, installed=HERE, hc=Path(HC), package=PACKAGE,
                                       profile=profile, codex=Path("/codex"))
        else:
            trial = PiResume()
            host.native_scope, host.effort = trial, "medium"
            host.lease_names = ("gpu", "wt-" + hashlib.sha1(os.fsencode(trial.worker)).hexdigest()[:16])
            trial.host, trial.hos, trial.owner = host, hos, hos.pi_shared_owner()
            with provider(DelegationResponses) as server:
                trial.native("server", "start", "--json")
                try:
                    result = trial.exercise(server)
                finally:
                    trial.native("server", "stop", "--json")
    require(not any(host.held(lease) for lease in host.lease_names) and host.gpu is None, "private Q4 teardown failed")
    return {**result, "private_gateway_and_gpu_lease_released": True}
