"""Complete an attested native Codex resume and acknowledge one worker-authored NPU report."""

import json
import os
from pathlib import Path
import subprocess

from private_claude_npu_dispatch import OPEN_CODE, RUNTIME, NpuDispatch
from private_codex_attested_resume import (CLOUD, CODEX_ANSWER, PROJECT, REPORT, ROOT, TOOLS, ResumeResponses, Trial,
                                           provider, require)
from private_hos_pi_launcher import wait_for


ACTION = "resume-npu-action"
PROMPT = "Dispatch the exact approved native NPU explorer, then acknowledge its durable report."
COMPLETE = "Codex acknowledged the exact native OpenCode explorer report."
TURNS = ("hos_spawn", "hos_inbox", "hos_ack")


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
        require(payload["stream"] is True and PROMPT in wire and CODEX_ANSWER in wire,
                "Codex missed the exact resumed prompt or original history")
        namespace, = [tool for tool in payload["tools"] if tool.get("name") == "mcp__hos"]
        tools = {tool["name"]: tool for tool in namespace["tools"]}
        require(set(tools) == {name for name, _ in TOOLS} | {"hos_spawn"}, "resumed Codex exposed unexpected MCP tools")
        server = self.server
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
                         and row.get("call_id") == f"call_npu_{step - 1}"]
            outputs = [previous] if isinstance(previous, str) else [item["text"] for item in previous if "text" in item]
            result, = [json.loads(value) for value in outputs if value.lstrip().startswith(("{", "["))]
            if step == 1:
                server.dispatch.check_spawn(result)
                server.worker_proof, server.report = server.dispatch.finish(REPORT)
            elif step == 2:
                original, worker = result
                require(original["id"] == REPORT and worker == server.report and worker["acked_by"] is None,
                        "resumed Codex inbox did not return the exact pending worker report")
            else:
                require(result == {"id": server.report["id"], "acked": True}, "wrong native Codex acknowledgment")

        require(step <= len(TURNS), "unexpected extra private Codex turn")
        if step < len(TURNS):
            arguments = spawn if step == 0 else {"unacked": True} if step == 1 else {"id": server.report["id"]}
            item = {"type": "function_call", "id": f"fc_npu_{step}", "call_id": f"call_npu_{step}",
                    "namespace": namespace["name"], "name": TURNS[step], "status": "completed",
                    "arguments": json.dumps(arguments)}
        else:
            item = {"type": "message", "id": "msg_npu_complete", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": COMPLETE, "annotations": []}]}
        server.step += 1
        server.requests += 1
        self.write_response(item, f"npu_{step}")


def run(dispatch_type=NpuDispatch):
    os.environ["HOME"] = str(Path.home())
    RUNTIME.mkdir(mode=0o700)
    trial = Trial(operator=True)
    worker = ROOT / "worker"
    trial.git("worktree", "add", "--detach", worker)
    with provider(NpuResponses) as server:
        original, _, approved = trial.prepare_handback(server)
        with (trial.home / "config.toml").open("a") as stream:
            stream.write('\n[mcp_servers.hos.tools.hos_spawn]\napproval_mode = "approve"\n')
        server.phase, server.step, server.error = "resume", 0, None
        server.operator_scope, server.launch_temp = approved, trial.launch_temp
        dispatch = dispatch_type(trial.command, trial.controller, trial.git, PROJECT, worker, ACTION, CLOUD,
                                  approved["revision"], approved["checkpoint_sequence"])
        with dispatch.serve():
            server.dispatch = dispatch
            args = (*trial.operator_args(approved, prompt=PROMPT), "--npu-action", ACTION,
                    "--npu-worktree", str(worker), "--npu-opencode", str(OPEN_CODE))
            command = subprocess.run(args, cwd=trial.repo, env=dict(trial.env, TMPDIR=str(trial.launch_temp)),
                                     text=True, capture_output=True, timeout=40)
            require(command.returncode == 0 and server.error is None,
                    f"native Codex resume failed: {server.error or command.stderr[-1200:]}")
            session, rollout, inode = original
            rows = [json.loads(line) for line in command.stdout.splitlines()]
            require(rollout.stat().st_ino == inode and COMPLETE.encode() in rollout.read_bytes()
                    and any(row.get("thread_id") == session for row in rows)
                    and any(row.get("item", {}).get("text") == COMPLETE for row in rows)
                    and server.step == len(TURNS) + 1 and server.posts == server.requests == len(TURNS) + 3,
                    "native Codex did not finish in the exact original thread")
            directory, _, _ = server.operator_observed
            require(not directory.exists() and not list(trial.launch_temp.iterdir()), "private resume artifacts survived")
            original_report, worker_report = trial.controller("inbox")
            require(original_report["id"] == REPORT and original_report["acked_by"] is None
                    and worker_report == dict(server.report, acked_by=CLOUD, acked_generation=3,
                                              acked_at=worker_report["acked_at"])
                    and worker_report["acked_at"] is not None
                    and trial.controller("handover-read")["handover"]["checkpoint"] == trial.checkpoint,
                    "durable report acknowledgment or the approved checkpoint changed unexpectedly")
        return {**server.worker_proof, "codex": trial.version, "same_native_thread": True,
                "worker_report_acknowledged_generation": 3, "original_report_pending": True,
                "private_core_and_resume_artifacts_released": True, "codex_requests": server.requests}
