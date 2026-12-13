#!/usr/bin/env python3
"""Exercise the 20-task campaign with real Codex receipts and a scripted provider."""
import argparse
from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
from queue import Queue
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
from threading import Thread
import time

MODEL = "gpt-5.3-codex"
SEED = "Reply acknowledging this synthetic history without taking any action."


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(*args, **kwargs):
    return subprocess.check_output(args, timeout=30, **kwargs)


@contextmanager
def app_server(receipt):
    with receipt.open("wb") as saved, receipt.with_suffix(".stderr").open("wb") as errors:
        proc = subprocess.Popen(["/codex", "app-server", "--listen", "stdio://"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
        messages = Queue()

        def read():
            try:
                for line in proc.stdout:
                    saved.write(line)
                    messages.put(json.loads(line))
            finally:
                messages.put(None)

        reader = Thread(target=read, daemon=True)
        reader.start()
        request_id = 0

        def send(method, params=None, *, request=True):
            nonlocal request_id
            message = {"method": method}
            if params is not None:
                message["params"] = params
            if request:
                request_id += 1
                message["id"] = request_id
            proc.stdin.write((json.dumps(message) + "\n").encode())
            proc.stdin.flush()
            if request:
                response = wait(lambda row: row.get("id") == request_id)
                require("result" in response, "app-server request failed: " + method)
                return response["result"]

        def wait(predicate):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                event = messages.get(timeout=max(0.01, deadline - time.monotonic()))
                require(event is not None, "app-server closed its output prematurely")
                if predicate(event):
                    return event
            raise RuntimeError("app-server event deadline expired")

        def turn(thread, prompt):
            started = time.monotonic()
            turn_id = send("turn/start", {"threadId": thread,
                                          "input": [{"type": "text", "text": prompt, "text_elements": []}]})["turn"]["id"]
            notification = wait(lambda row: row.get("method") == "turn/completed"
                                and row["params"]["threadId"] == thread and row["params"]["turn"]["id"] == turn_id)
            elapsed = time.monotonic() - started
            terminal = notification["params"]["turn"]
            require((terminal["status"], terminal["rootTurnId"], terminal["error"]) == ("completed", turn_id, None),
                    "app-server did not complete the exact root turn")
            return terminal, elapsed

        try:
            send("initialize", {"clientInfo": {"name": "hos_campaign_fixture", "version": "1"}})
            send("initialized", request=False)
            yield send, turn
        finally:
            proc.stdin.close()
            try:
                status = proc.wait(timeout=7)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
                raise
            finally:
                reader.join(timeout=3)
                proc.stdout.close()
            require(status == 0 and not reader.is_alive(), "app-server receipt did not close cleanly")


def serve_trials(schedule, scratch, outside_netns):
    require(outside_netns != os.readlink("/proc/self/ns/net")
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "the fixture needs private loopback and no accelerator nodes")
    require(command("/codex", "--version").strip() == b"codex-cli 0.177.1", "expected installed Codex 0.177.1")
    expected = []
    observed = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            size = int(self.headers["Content-Length"])
            if self.path != "/v1/responses" or "Authorization" in self.headers or not 1 <= size <= 2_000_000 or not expected:
                self.send_error(400)
                return
            prompt, answer, usage, resumed = expected.pop(0)
            body = json.loads(self.rfile.read(size))
            users = [part["text"] for item in body["input"] if item.get("role") == "user"
                     for part in item["content"] if part.get("type") == "input_text"]
            if body["model"] != MODEL or not users or users[-1] != prompt or (SEED in users[:-1]) != resumed:
                self.send_error(400, "unexpected model, prompt or warm history")
                return
            observed.append((resumed, usage))
            index = len(observed)
            message = {"type": "message", "id": f"msg_hos_{index}", "role": "assistant", "status": "completed",
                       "content": [{"type": "output_text", "text": answer, "annotations": []}]}
            input_tokens, read_tokens, output_tokens = usage
            response = {"id": f"resp_hos_{index}", "object": "response", "created_at": 0, "status": "completed",
                        "model": MODEL, "output": [message],
                        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                                  "total_tokens": input_tokens + output_tokens,
                                  "input_tokens_details": {"cached_tokens": read_tokens},
                                  "output_tokens_details": {"reasoning_tokens": 0}}}
            events = [{"type": "response.created", "response": {**response, "status": "in_progress", "output": [], "usage": None}},
                      {"type": "response.output_item.done", "output_index": 0, "item": message},
                      {"type": "response.completed", "response": response}]
            payload = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider:
        Thread(target=provider.serve_forever, daemon=True).start()
        for row in schedule:
            run = scratch / "captures" / row["run_id"]
            run.mkdir()
            home = run / "codex-home"
            home.mkdir()
            os.environ["CODEX_HOME"] = str(home)
            home.joinpath("config.toml").write_text(f"""
model = "{MODEL}"
model_provider = "private_fixture"
model_reasoning_effort = "medium"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
check_for_update_on_startup = false
[model_providers.private_fixture]
name = "Private HOS fixture"
base_url = "http://127.0.0.1:{provider.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""")
            prompt, answer = row.pop("prompt"), row.pop("answer")
            run.joinpath("prompt.txt").write_text(prompt, encoding="utf-8")
            receipt, result = run / "native.jsonl", run / "result"
            warm = row["cold_or_warm"] == "warm"
            observed_start = len(observed)
            if warm:
                expected.extend([(SEED, "Synthetic history acknowledged.", (37, 1, 6), False),
                                 (prompt, answer, (44, 2, 7), True)])
                with app_server(run / "seed.jsonl") as (send, turn):
                    started = send("thread/start", {"cwd": "/project"})
                    thread = started["thread"]
                    turn(thread["id"], SEED)
                with app_server(receipt) as (send, turn):
                    resumed_config = send("thread/resume", {"threadId": thread["id"], "cwd": "/project"})
                    resumed = resumed_config["thread"]
                    require((resumed["id"], resumed["path"]) == (thread["id"], thread["path"]),
                            "Codex resumed a different thread or rollout")
                    for config in (started, resumed_config):
                        require((config["model"], config["modelProvider"], config["reasoningEffort"],
                                 config["approvalPolicy"], config["sandbox"]) ==
                                (MODEL, "private_fixture", "medium", "never",
                                 {"type": "readOnly", "networkAccess": False}),
                                "Codex effective session configuration diverged")
                    complete, elapsed = turn(thread["id"], prompt)
                finals = [item["text"] for item in complete["items"] if item["type"] == "agentMessage"
                          and item.get("phase") in (None, "finalAnswer")]
                require(len(finals) == 1, "expected one native app-server final message")
                result.write_text(finals[0], encoding="utf-8")
                rollout = Path(resumed["path"]).resolve()
                require(rollout.is_relative_to(home), "Codex reported a rollout outside fixture home")
                native_rollout = rollout.read_bytes()
                run.joinpath("rollout.jsonl").write_bytes(native_rollout)
                row.update(thread_id=thread["id"], turn_id=complete["id"], client_turn_id=complete.get("clientTurnId"),
                           rollout_sha256=digest(native_rollout))
            else:
                expected.append((prompt, answer, (37, 1, 6), False))
                started = time.monotonic()
                with receipt.open("wb") as saved, run.joinpath("stderr").open("wb") as errors:
                    subprocess.run(["/codex", "exec", "--json", "--skip-git-repo-check",
                                    "--output-last-message", str(result), "-"], input=prompt.encode(),
                                   stdout=saved, stderr=errors, check=True, timeout=20)
                elapsed = time.monotonic() - started
            require(not expected and len(observed) - observed_start == 1 + warm,
                    "did not receive all expected provider requests")
            row.update(exit_code=0, wall_s=elapsed, retries=0, manual_handover_tokens=0,
                       receipt_sha256=digest(receipt.read_bytes()))
            run.joinpath("capture.json").write_text(json.dumps(row), encoding="utf-8")


def orchestrate(codex, limit):
    repo = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix="hos-codex-campaign-") as directory:
        root = Path(directory)
        protocol = root / "protocol"
        protocol.write_text("Scripted loopback at medium effort; baseline and memory have identical config; "
                            "warm uses a fixed synthetic seed and app-server restart; synthetic counters only.\n")
        freeze = repo / "context/eval/freeze_hos_tasks.py"
        scratch, project, campaign = (root / part for part in ("scratch", "project", "campaign"))
        captures = scratch / "captures"
        captures.mkdir(parents=True)
        project.mkdir()
        frozen = json.loads(command(sys.executable, "-B", freeze, "prepare", "--repository", repo,
                                    "--protocol", protocol, "--output", campaign, "--supervisor", "codex",
                                    "--model", MODEL, "--arm", "baseline", "--arm", "memory",
                                    "--condition", "cold", "--condition", "warm"))
        manifest = campaign / "manifest.json"
        pairs = json.loads(manifest.read_bytes())["pairs"]
        git_env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
        source = command("git", "-C", repo, "archive", frozen["revision"], env=git_env)
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            archive.extractall(project, filter="data")
        schedule = []
        for pair in pairs[:limit]:
            task = pair["task"]
            prompt = (campaign / "prompts" / f"{task}.txt").read_text(encoding="utf-8")
            claims = json.loads((campaign / "checks" / f"{task}.json").read_bytes())["claims"]
            answer = {}
            for key, claim in claims.items():
                lines = (project / claim["path"]).read_text(encoding="utf-8").splitlines()
                line = next(number for number, content in enumerate(lines, 1) if claim["anchor"] in content)
                answer[key] = {"value": claim["value"], "path": claim["path"], "line": line}
            for position, arm in enumerate(pair["order"], 1):
                row = {key: pair[key] for key in ("task", "replicate", "supervisor", "model", "revision", "cold_or_warm")}
                run_id = f"{task}-{pair['cold_or_warm']}-{arm}"
                schedule.append(dict(row, arm=arm, run_id=run_id, position=position,
                                     prompt=prompt, answer=json.dumps(answer, ensure_ascii=False)))
        scratch.joinpath("schedule.json").write_text(json.dumps(schedule), encoding="utf-8")
        bwrap = shutil.which("bwrap")
        require(bwrap is not None, "Bubblewrap is required")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(codex), "/codex",
                "--ro-bind", str(Path(__file__).resolve()), "/fixture.py",
                "--ro-bind", str(project), "/project", "--bind", str(scratch), "/scratch",
                "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
                "--setenv", "CODEX_HOME", "/scratch",
                "--chdir", "/project", "--", "/usr/bin/python3", "-B", "/fixture.py",
                "--outside-netns", os.readlink("/proc/self/ns/net")]
        subprocess.run(argv, check=True, timeout=360)
        collector = repo / "context/eval/collect_codex_campaign.py"
        manifest_args = ("--campaign", manifest, "--campaign-sha256", frozen["manifest_sha256"])
        intake_path = root / "intake.json"
        collect = (sys.executable, "-B", collector, *manifest_args, "--captures", captures, "--output", intake_path)
        command(*collect)
        intake = json.loads(intake_path.read_bytes())
        refusals = [attempt.get("reason", attempt["status"]) for attempt in intake["attempts"]
                    if attempt["status"] != "imported"]
        require(intake["imported_slots"] == len(schedule) and not refusals,
                f"native receipts did not fill their separate scheduled slots: {refusals}")
        measured_runs = {row["run_id"]: row for row in intake["runs"]}
        grades = []
        for row in schedule:
            task, run_id = row["task"], row["run_id"]
            run = captures / run_id
            warm = row["cold_or_warm"] == "warm"
            measured = measured_runs[run_id]
            require((measured["input_total"], measured["cache_read"], measured["output"]) ==
                    ((44, 2, 7) if warm else (37, 1, 6)), "native importer counted the wrong turn")
            grade = command(sys.executable, "-B", freeze, "grade", "--repository", repo,
                            "--check", campaign / "checks" / f"{task}.json", "--result", run / "result",
                            "--run-id", run_id, "--reviewer", "pinned-source-checker")
            require(json.loads(grade)["accepted"], "scripted result did not pass the independent acceptance checker")
            grades.append(grade)
        strict_campaign = None
        if len(schedule) == len(pairs) * 2:
            acceptance = root / "acceptance.jsonl"
            acceptance.write_bytes(b"".join(grades))
            command(*collect, "--acceptance", acceptance)
            report = json.loads(intake_path.read_bytes())["score"]
            require(all(stratum["pairs"] == frozen["tasks"] and
                        all(arm["accepted"] == frozen["tasks"] and arm["relative_cloud_token_reduction_pct"] == 0
                            for arm in stratum["arms"].values()) for stratum in report["strata"]),
                    "strict campaign summary differed from the matched synthetic controls")
            strict_campaign = report["campaign"]
        print(json.dumps({**frozen, "codex": "0.177.1", "provider": "scripted-loopback",
                          "cold_runs_imported": sum(row["cold_or_warm"] == "cold" for row in schedule),
                          "warm_resumed_runs_imported": sum(row["cold_or_warm"] == "warm" for row in schedule),
                          "grades": len(grades), "strict_campaign": strict_campaign,
                          "cold_counters": {"input_total": 37, "cache_read": 1, "output": 6},
                          "warm_counters": {"input_total": 44, "cache_read": 2, "output": 7}},
                         indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--pairs", type=int, help="optionally run only the first N frozen pairs")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.outside_netns:
        scratch = Path("/scratch")
        serve_trials(json.loads(scratch.joinpath("schedule.json").read_bytes()), scratch, args.outside_netns)
    elif args.codex and args.codex.is_absolute() and (args.pairs is None or args.pairs >= 1):
        orchestrate(args.codex.resolve(strict=True), args.pairs)
    else:
        parser.error("provide an absolute --codex path and a positive --pairs value when limiting the fixture")
