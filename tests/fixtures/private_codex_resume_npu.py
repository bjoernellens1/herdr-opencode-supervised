"""Complete an attested native Codex resume and acknowledge one worker-authored NPU report."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import threading
import time

from private_claude_npu_dispatch import OPEN_CODE, RUNTIME, NpuDispatch, NpuGateway, held
from private_codex_attested_resume import (CLOUD, CODEX_ANSWER, PROJECT, REPORT, ROOT, TOOLS, ResumeResponses, Trial,
                                           provider, require)
from private_hos_pi_launcher import wait_for


ACTION = "resume-npu-action"
PROMPT = "Dispatch the exact approved native NPU explorer, then acknowledge its durable report."
COMPLETE = "Codex acknowledged the exact native OpenCode explorer report."
TURNS = ("hos_spawn", "hos_inbox", "hos_ack")
START_PROMPT = "Dispatch the exact approved native NPU explorer and finish this turn after receiving its launch receipt."
STARTED = "Codex received the exact native OpenCode explorer launch receipt."


def native_runtime_mounts():
    # Keep both the default and explicit runtime paths private. Codex launches
    # its MCP child with the documented, restricted inherited environment.
    return ["--tmpfs", "/run", "--dir", "/run/user", "--symlink", str(RUNTIME), f"/run/user/{os.getuid()}",
            "--tmpfs", "/usr/local", "--dir", "/usr/local/bin", "--symlink", "/hc", "/usr/local/bin/hc",
            "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin"]


def mounts(hc, executable):
    return [*native_runtime_mounts(), "--ro-bind", str(hc.resolve(strict=True)), "/hc",
            "--ro-bind", str(executable.resolve(strict=True)), str(OPEN_CODE)]


class NpuResponses(ResumeResponses):
    def resume_response(self):
        size = int(self.headers.get("Content-Length", 0))
        require(self.path == "/v1/responses" and "Authorization" not in self.headers and 0 < size <= 512 * 1024,
                "expected credential-free private Responses input")
        payload = json.loads(self.rfile.read(size))
        wire = json.dumps(payload["input"])
        server = self.server
        require(payload["stream"] is True and server.prompt in wire and CODEX_ANSWER in wire
                and (server.label != "npu_replay" or STARTED in wire),
                "Codex missed the exact resumed prompt or original history")
        namespace, = [tool for tool in payload["tools"] if tool.get("name") == "mcp__hos"]
        tools = {tool["name"]: tool for tool in namespace["tools"]}
        require(set(tools) == {name for name, _ in TOOLS} | {"hos_spawn"}, "resumed Codex exposed unexpected MCP tools")
        spawn, step = server.dispatch.spawn, server.step
        schema = tools["hos_spawn"]["parameters"]
        require(set(schema["properties"]) == set(schema["required"]) == set(spawn)
                and schema["properties"]["role"]["enum"] == ["explorer"]
                and schema["properties"]["native_report"]["enum"] == [True], "Codex received unexpected worker authority")
        wait_for(lambda: len(list(server.launch_temp.glob("hos-codex-resume-*/resume-attestation.json"))) == 1,
                 "official Codex launcher did not produce its exact native receipt", timeout=3)
        self.operator_receipt(server)
        directory, _, nonce = server.operator_observed
        server.dispatch.check_scope(directory, nonce)

        if step:
            previous, = [row["output"] for row in payload["input"] if row.get("type") == "function_call_output"
                         and row.get("call_id") == f"call_{server.label}_{step - 1}"]
            outputs = [previous] if isinstance(previous, str) else [item["text"] for item in previous if "text" in item]
            result, = [json.loads(value) for value in outputs if value.lstrip().startswith(("{", "["))]
            if step == 1:
                server.dispatch.check_spawn(result)
                if server.label == "npu_start":
                    server.first_action = result
                    server.first_worker = server.dispatch.await_held(result)
                elif server.label == "npu_replay":
                    require(result == server.first_action, "new native resume did not replay the exact original spawn")
                else:
                    server.worker_proof, server.report = server.dispatch.finish(REPORT)
            elif step == 2:
                original, worker = result
                require(original["id"] == REPORT and worker == server.report and worker["acked_by"] is None,
                        "resumed Codex inbox did not return the exact pending worker report")
            else:
                require(result == {"id": server.report["id"], "acked": True}, "wrong native Codex acknowledgment")

        require(step <= len(server.turns), "unexpected extra private Codex turn")
        if step < len(server.turns):
            arguments = spawn if step == 0 else {"unacked": True} if step == 1 else {"id": server.report["id"]}
            item = {"type": "function_call", "id": f"fc_{server.label}_{step}", "call_id": f"call_{server.label}_{step}",
                    "namespace": namespace["name"], "name": server.turns[step], "status": "completed",
                    "arguments": json.dumps(arguments)}
        else:
            item = {"type": "message", "id": f"msg_{server.label}_complete", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": server.answer, "annotations": []}]}
        server.step += 1
        server.requests += 1
        self.write_response(item, f"{server.label}_{step}")


class HeldNpuGateway(NpuGateway):
    def do_POST(self):
        self.server.posts.append(self.path)
        super().do_POST()

    def report_turn(self, request):
        first = self.server.turn == 0
        response = super().report_turn(request)
        if first:
            trial = self.server.trial
            trial.response_held_ns = time.monotonic_ns()
            trial.entered.set()
            require(trial.release.wait(18), "the first worker response remained held past the test deadline")
        return response


class HeldNpuDispatch(NpuDispatch):
    gateway_handler = HeldNpuGateway
    hold_ready_timeout = 8

    def __init__(self, *args):
        super().__init__(*args)
        self.entered, self.release = threading.Event(), threading.Event()

    @contextmanager
    def serve(self):
        with super().serve():
            self.gateway.posts = []
            try:
                yield self
            finally:
                self.release.set()

    def await_held(self, action):
        require(self.entered.wait(self.hold_ready_timeout), "the first worker response did not reach its hold point")
        child = self.child(action)
        pid, address = child["pid"], child["address"]
        npu, checkout = held("agent-npu"), held(self.worktree_lease)
        require(child["state"] == "live" and type(pid) is int and npu and checkout and self.gateway.turn == 1
                and self.gateway.posts and not self.release.is_set() and not self.gateway.errors,
                f"worker did not stay held (state={child['state']}, npu={npu}, checkout={checkout}, "
                f"turn={self.gateway.turn}, posts={len(self.gateway.posts)}, released={self.release.is_set()})")
        start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        lease = (RUNTIME / "hos" / f"{self.worktree_lease}.lock").stat()
        return address, pid, start, (lease.st_dev, lease.st_ino)


def operator_resume(trial, server, original, *, label="npu", turns=TURNS, prompt=PROMPT, answer=COMPLETE, timeout=40):
    server.phase, server.step, server.error = "resume", 0, None
    server.label, server.turns, server.prompt, server.answer = label, turns, prompt, answer
    server.operator_observed = None
    dispatch, approved = server.dispatch, server.operator_scope
    posts = server.posts
    arguments = (*trial.operator_args(approved, prompt=prompt), "--npu-action", ACTION,
                 "--npu-worktree", str(dispatch.worker), "--npu-opencode", str(dispatch.opencode))
    command = subprocess.run(arguments, cwd=trial.repo, env=dict(trial.env, TMPDIR=str(trial.launch_temp)),
                             text=True, capture_output=True, timeout=timeout)
    exited_ns = time.monotonic_ns()
    require(command.returncode == 0 and server.error is None,
            f"native Codex resume failed: {server.error or command.stderr[-1200:]}")
    session, rollout, inode = original
    rows = [json.loads(line) for line in command.stdout.splitlines()]
    require(rollout.stat().st_ino == inode and answer.encode() in rollout.read_bytes()
            and any(row.get("thread_id") == session for row in rows)
            and any(row.get("item", {}).get("text") == answer for row in rows)
            and server.posts == server.requests and server.step == server.posts - posts == len(turns) + 1,
            "native Codex did not finish in the exact original thread")
    directory, _, nonce = server.operator_observed
    require(not directory.exists() and not list(trial.launch_temp.iterdir()), "private resume artifacts survived")
    return nonce, exited_ns


def run(dispatch_type=None, *, restart_supervisor=False, ordinary=None):
    os.environ["HOME"] = str(Path.home())
    if ordinary is None:
        RUNTIME.mkdir(mode=0o700)
        trial = Trial(operator=True)
        worker = ROOT / "worker"
        trial.git("worktree", "add", "--detach", worker)
    else:
        trial = Trial(operator=True, root=ordinary.root, repo=ordinary.root / "repo", scripts=ordinary.installed)
        worker = ordinary.root / "checkout"
        trial.git("-C", worker, "checkout", "--detach", trial.checkpoint["revision"])
    with provider(NpuResponses) as server:
        original, _, approved = trial.prepare_handback(server, seed_other=ordinary is None)
        with (trial.home / "config.toml").open("a") as stream:
            stream.write('\n[mcp_servers.hos.tools.hos_spawn]\napproval_mode = "approve"\n')
        server.operator_scope, server.launch_temp = approved, trial.launch_temp
        if dispatch_type is None:
            dispatch_type = HeldNpuDispatch if restart_supervisor else NpuDispatch
        dispatch = dispatch_type(trial.command, trial.controller, trial.git, PROJECT, worker, ACTION, CLOUD,
                                  approved["revision"], approved["checkpoint_sequence"])
        with dispatch.serve():
            server.dispatch = dispatch
            if restart_supervisor:
                first_nonce, first_exited_ns = operator_resume(
                    trial, server, original, label="npu_start", turns=("hos_spawn",), prompt=START_PROMPT, answer=STARTED,
                )
                worker_after_exit = dispatch.await_held(server.first_action)
                require(worker_after_exit == server.first_worker
                        and [report["id"] for report in trial.controller("inbox")] == [REPORT],
                        "the original native worker did not stay live across supervisor exit")
                response_released_ns = time.monotonic_ns()
                require(dispatch.response_held_ns <= first_exited_ns <= response_released_ns,
                        "the first Codex launcher did not exit while the worker response was held")
                dispatch.release.set()
                server.worker_proof, server.report = dispatch.finish(REPORT)
                worker_posts = tuple(dispatch.gateway.posts)
                second_nonce, _ = operator_resume(trial, server, original, label="npu_replay")
                terminals = dispatch.native("ls", "--all", "--json")["terminals"]
                require(second_nonce != first_nonce and [item["address"] for item in terminals] == [server.first_worker[0]]
                        and tuple(dispatch.gateway.posts) == worker_posts,
                        "native resume replay duplicated worker delivery or reused attestation")
                address, pid, start, lease = worker_after_exit
                server.worker_proof.update(
                    worker_outlived_first_resume=True, second_resume_replayed_exact_spawn=True,
                    second_resume_used_fresh_attestation=True, worker_provider_posts_during_replay=0,
                    worker_gateway_posts_before_replay=len(worker_posts),
                    worker_live_after_first_exit={"address": address, "pid": pid, "start_ticks": start,
                                                 "worktree_lease": list(lease)},
                    response_held_ns=dispatch.response_held_ns, first_launcher_exit_observed_ns=first_exited_ns,
                    response_released_ns=response_released_ns,
                )
            else:
                operator_resume(trial, server, original, timeout=65 if ordinary is not None else 40)
            original_report, worker_report = trial.controller("inbox")
            require(original_report["id"] == REPORT and original_report["acked_by"] is None
                    and worker_report == dict(server.report, acked_by=CLOUD, acked_generation=3,
                                              acked_at=worker_report["acked_at"])
                    and worker_report["acked_at"] is not None
                    and trial.controller("handover-read")["handover"]["checkpoint"] == trial.checkpoint,
                    "durable report acknowledgment or the approved checkpoint changed unexpectedly")
            if restart_supervisor or ordinary is not None:
                acknowledgments = [json.loads(row["detail"]) for row in trial.controller("journal") if row["event"] == "ack"]
                require(acknowledgments == [{"id": worker_report["id"], "by": CLOUD, "generation": 3}],
                        "the supervisor did not durably acknowledge the worker report exactly once")
                server.worker_proof["worker_report_acknowledgment_events"] = len(acknowledgments)
            if ordinary is not None:
                terminals = dispatch.native("ls", "--all", "--json")["terminals"]
                require([item["address"] for item in terminals] == [server.worker_proof["native_npu_reference"].split(":")[1]],
                        "ordinary Codex did not leave exactly one approved terminal")
                server.worker_proof.update(ordinary_npu_report_acknowledgment=True,
                                           report_acknowledged_generation=3, codex_provider="scripted private loopback")
        return {**server.worker_proof, "codex": trial.version, "same_native_thread": True,
                "worker_report_acknowledged_generation": 3, "original_report_pending": True,
                "private_core_and_resume_artifacts_released": True, "codex_requests": server.requests}
