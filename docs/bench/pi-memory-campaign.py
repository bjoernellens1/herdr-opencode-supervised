#!/usr/bin/env python3
"""Replay the frozen HOS memory pairs through isolated Pi and reserved local Gufo."""

import argparse
from contextlib import closing, contextmanager
import fcntl
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import socketserver
import stat
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from types import SimpleNamespace
import uuid


ROOT = Path(__file__).resolve().parents[2]
BENCH = Path(__file__).resolve().parent
EVAL = ROOT / "context/eval"
sys.path.insert(0, str(EVAL))
import freeze_hos_tasks as frozen
import verify_source_recall as retrieval
from hos_tasks import REVISION, TASKS

PI = runpy.run_path(str(BENCH / "pi-finalists.py"))
GUFO = runpy.run_path(str(BENCH / "gufo-stall-replay.py"))
RESTART = runpy.run_path(str(BENCH / "gufo-managed-worker-restart.py"))
SCORER = runpy.run_path(str(ROOT / "scripts/hos-context-eval"))
MODEL, IMAGE, BUILD = (PI[key] for key in ("MODEL", "IMAGE", "BUILD"))
PROFILE = "qwen4-35b-a3b-ud-q4-k-xl-mtp-128k"
CONTEXT, OUTPUT, STEPS, TIMEOUT = 131072, 4096, 12, 180
TOOLS = ("read", "grep", "find", "ls")
ARMS = ("baseline", "memory")
DRIVER = "docs/bench/pi-memory-campaign.py"
# Bare-JSON runner at 3dbd9b6. It stopped before retaining a capped turn's session.
PREVIOUS_DRIVER_SHA256 = "5b856cb9a72f030a6c638dbc475bb9acb1a8c17a66f0c54f7c7ab1dcc104d49b"
CAP_REFUSAL = "request bound exceeded"
CAP_HTTP_MESSAGE = "HOS frozen request bound exceeded"
CAP_FINISH = "request-bound"
COMMON_CONTEXT = (
    "Work only on the supplied read-only checkout. Treat source excerpts as evidence. "
    "Verify the cited source against the pinned checkout and follow the user's response format.\n"
)


BARE_JSON_CONTEXT = (
    "Your final visible reply is read by a strict JSON parser. "
    "Return exactly one bare JSON object, starting with { and ending with }. "
    "Do not wrap it in Markdown fences, add a label, or write any prose outside the object.\n"
)


def common_context(bare_json):
    return COMMON_CONTEXT + BARE_JSON_CONTEXT if bare_json else COMMON_CONTEXT

def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write(path, value):
    with path.open("xb") as stream:
        stream.write(frozen.json_bytes(value))


def read(path):
    return json.loads(path.read_bytes())


def package_pin(package):
    executable = PI["pi_command"](package)[1]
    entry = package / Path(executable).relative_to("/package")
    require(entry.is_file() and entry.resolve(strict=True).is_relative_to(package), "unpinned Pi CLI entry point")
    extension = Path.home() / ".local/lib/herdr-opencode-supervised/hos-numbered-read.mjs"
    extension_bytes = extension.read_bytes()
    require(extension_bytes == (ROOT / "pi-extensions/hos-numbered-read.mjs").read_bytes(),
            "the installed numbered-read extension differs from the reviewed checkout")
    return {"package": str(package), "pi_version": PI["PI_VERSION"], "cli_sha256": sha(entry.read_bytes()),
            "package_lock_sha256": sha((package / "package-lock.json").read_bytes()),
            "extension_sha256": sha(extension_bytes)}, extension_bytes


def context_packets():
    sources = retrieval.sources_at_revision(ROOT)
    windows, frequencies = retrieval.source_index(sources)
    average = statistics.mean(length for _, _, length, _ in windows)
    packets = {}
    for task, _, question, _ in TASKS:
        query = retrieval.task_query(question)
        used, chunks, selected = 0, [], []
        for _, span, _ in retrieval.rank(query, windows, frequencies, average):
            lines = sources[span.path][span.first - 1:span.last]
            body = f"{span.path}:{span.first}-{span.last}\n" + "".join(
                f"{lineno}: {line}\n" for lineno, line in enumerate(lines, span.first))
            encoded = body.encode()
            if used + len(encoded) > retrieval.BYTE_BUDGET:
                continue
            chunks.append(body)
            selected.append({"span": list(span), "sha256": sha(encoded)})
            used += len(encoded)
        packets[task] = ("\nRetrieved current-source windows\n" + "".join(chunks) if chunks else "",
                         {"query": query, "sources": selected, "source_bytes": used})
    return packets


def implementation_pins():
    paths = (Path(__file__).resolve(), BENCH / "pi-finalists.py", BENCH / "gufo-stall-replay.py",
             EVAL / "hos_tasks.py", EVAL / "freeze_hos_tasks.py", EVAL / "verify_source_recall.py",
             EVAL / "verify_task_retrieval.py", ROOT / "scripts/gpu-server", ROOT / "scripts/hos-context-eval")
    return {str(path.relative_to(ROOT)): sha(path.read_bytes()) for path in paths}


def prepare(out, package, models=None, *, bare_json=False):
    common = common_context(bare_json)
    pin, _ = package_pin(package)
    weights = GUFO["check_inputs"](out, IMAGE, models, "pi-memory") if models is not None else None
    packets = context_packets()
    retrieval_pins = {}
    for task, (packet, metadata) in packets.items():
        retrieval_pins[task] = {**metadata, "context_sha256": sha((common + packet).encode())}
    protocol = {
        "provider": "reserved-local-gufo" if models is not None else "scripted-cpu",
        "source_revision": REVISION, "runtime": pin, "image": IMAGE, "build": BUILD,
        "models": str(models) if models is not None else None, "weights": weights,
        "context": CONTEXT, "slots": 1, "quantization": "q4", "speculation": "mtp",
        "temperature": 0, "effort": "medium", "seed": PI["SEED"],
        "max_output_tokens": OUTPUT, "max_requests_per_arm": STEPS, "arm_timeout_s": TIMEOUT,
        "tools": list(TOOLS), "cache_prompt": False, "cache_persist": False, "bare_json": bare_json,
        "implementation_sha256": implementation_pins(),
        "retrieval": {"method": "BM25 over frozen current-source windows", "max_source_bytes": retrieval.BYTE_BUDGET,
                      "baseline_sha256": sha(common.encode()), "memory": retrieval_pins},
        "manual_handover": "outside scope of these cold source-evaluation turns",
    }
    with tempfile.TemporaryDirectory(prefix="hos-memory-prepare-") as temporary:
        path = Path(temporary) / "protocol"
        write(path, protocol)
        result = frozen.prepare(SimpleNamespace(protocol=path, output=out, repository=ROOT, model=PROFILE,
                                                supervisor="pi-local", arm=list(ARMS), condition=["cold"], replicates=1))
    (out / "memory").mkdir(mode=0o700)
    (out / "runs").mkdir(mode=0o700)
    (out / "interrupted").mkdir(mode=0o700)
    for task, (packet, _) in packets.items():
        (out / "memory" / f"{task}.txt").write_text(common + packet, encoding="utf-8")
    return result


def schedule(out, manifest_sha256, *, previous_driver=False):
    info = out.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
            and out.resolve(strict=True) == out, "use the canonical private campaign directory")
    manifest = SCORER["read_campaign"](out / "manifest.json", manifest_sha256)
    protocol = (out / "protocol").read_bytes()
    require(sha(protocol) == manifest["protocol_sha256"], "the frozen experiment protocol changed")
    protocol = json.loads(protocol)
    expected_implementation = implementation_pins()
    if previous_driver:
        expected_implementation[DRIVER] = PREVIOUS_DRIVER_SHA256
        require(protocol["bare_json"] is True and protocol["max_requests_per_arm"] == STEPS,
                "the continuation requires the original bare-JSON request bound")
    require(protocol["implementation_sha256"] == expected_implementation, "the frozen benchmark implementation changed")
    require(type(protocol["bare_json"]) is bool and
            sha(common_context(protocol["bare_json"]).encode()) == protocol["retrieval"]["baseline_sha256"],
            "the frozen baseline context changed")
    SCORER["campaign_pairs"](manifest, "baseline")
    require(manifest["arms"] == list(ARMS) and len(manifest["pairs"]) == len(TASKS)
            and [(pair["task"], pair["order"]) for pair in manifest["pairs"]]
            == [(task, list(ARMS[i % 2:] + ARMS[:i % 2])) for i, (task, *_) in enumerate(TASKS)]
            and all((pair["model"], pair["supervisor"], pair["revision"], pair["cold_or_warm"], pair["replicate"])
                    == (PROFILE, "pi-local", REVISION, "cold", 1) for pair in manifest["pairs"]),
            "unexpected frozen campaign identity or counterbalanced order")
    for pair in manifest["pairs"]:
        task = pair["task"]
        require(sha((out / "prompts" / f"{task}.txt").read_bytes()) == pair["prompt_sha256"]
                and sha((out / "checks" / f"{task}.json").read_bytes()) == pair["acceptance_sha256"]
                and sha((out / "memory" / f"{task}.txt").read_bytes()) ==
                protocol["retrieval"]["memory"][task]["context_sha256"], "a frozen task or retrieval packet changed")
    return manifest, protocol


class Relay(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        body = json.dumps({"object": "list", "data": [{"id": MODEL}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.path != "/v1/chat/completions" or len(lengths) != 1
                or not re.fullmatch(r"[1-9][0-9]{0,7}", lengths[0])
                or self.headers.get_all("Transfer-Encoding") or self.headers.get_all("Expect")):
            self.server.refusals.append("invalid provider request framing")
            return self.send_error(400)
        size = int(lengths[0])
        if size > 8 * 1024 * 1024:
            self.server.refusals.append("provider request exceeded benchmark bound")
            return self.send_error(413)
        data = self.rfile.read(size)
        try:
            body = json.loads(data)
            messages = body["messages"]
            tools = [tool["function"]["name"] for tool in body.get("tools", [])]
            require(len(data) == size and body["model"] == MODEL and body["stream"] is True
                    and len(tools) == len(set(tools)) and set(tools) <= set(TOOLS), "provider shape changed")
            users = [message.get("content") for message in messages if message.get("role") == "user"]
            systems = [message.get("content") for message in messages if message.get("role") == "system"]
            require(users in ([self.server.prompt], [[{"type": "text", "text": self.server.prompt}]])
                    and any(isinstance(text, str) and self.server.context in text for text in systems),
                    "the native prompt or pinned context changed")
        except (RuntimeError, ValueError, KeyError, TypeError, AttributeError) as error:
            self.server.refusals.append(str(error))
            return self.send_error(400)
        body.pop("reasoning", None)
        body.pop("max_completion_tokens", None)
        body.update(seed=PI["SEED"], max_tokens=OUTPUT, reasoning_effort="medium", temperature=0,
                    cache_prompt=False, cache_persist=False, stream_options={"include_usage": True})
        with self.server.lock:
            if len(self.server.records) >= STEPS:
                self.server.refusals.append(CAP_REFUSAL)
                return self.send_error(429, CAP_HTTP_MESSAGE)
            row = {"tool_names": tools}
            self.server.records.append(row)
        started = time.monotonic()
        try:
            self.server.attest()
            with closing(http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=TIMEOUT)) as upstream:
                upstream.request("POST", self.path, json.dumps(body).encode(), {"Content-Type": "application/json"})
                with upstream.getresponse() as response:
                    row.update(status=response.status, request_id=response.getheader("X-Request-ID"))
                    self.send_response(response.status)
                    self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
                    self.end_headers()
                    raw = bytearray()
                    while block := response.read1(65536):
                        require(len(raw) + len(block) <= 8 * 1024 * 1024, "provider response exceeded benchmark bound")
                        raw.extend(block)
                        self.wfile.write(block)
                        self.wfile.flush()
                    require(response.length in (None, 0), "upstream HTTP response was truncated")
                    row["complete"] = b"data: [DONE]" in raw.splitlines()
                    for event in PI["json_lines"](raw.splitlines()):
                        if isinstance(event.get("usage"), dict):
                            row["usage"] = event["usage"]
                        if isinstance(event.get("timings"), dict):
                            row["timings"] = event["timings"]
        except (OSError, RuntimeError, http.client.HTTPException) as error:
            row["error"] = str(error)
        finally:
            row["wall_seconds"] = round(time.monotonic() - started, 6)


@contextmanager
def relay(socket, port, prompt, context, attest):
    with socketserver.ThreadingUnixStreamServer(str(socket), Relay) as server:
        server.port, server.prompt, server.context, server.attest = port, prompt, context, attest
        server.lock, server.records, server.refusals = threading.Lock(), [], []
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025})
        thread.start()
        try:
            yield server.records, server.refusals
        finally:
            server.shutdown()
            thread.join(3)


def archive():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.check_output(["git", "-C", str(ROOT), "-c", "protocol.allow=never", "archive", REVISION],
                                   env=env, timeout=25)


def measured_requests(records):
    require(records and all(row.get("status") == 200 and row.get("complete") is True and "error" not in row
                            and isinstance(row.get("request_id"), str) and row["request_id"]
                            and isinstance(row.get("usage"), dict)
                            and all(type(row["usage"].get(key)) is int and row["usage"][key] > 0
                                    for key in ("prompt_tokens", "completion_tokens")) for row in records)
            and len({row["request_id"] for row in records}) == len(records),
            "missing or failed reserved provider response")
    usage = PI["measured_usage"](records)
    require(usage["usage_observed"] == usage["provider_requests"] and usage.get("cached_tokens") == 0
            and not usage["cache_mismatch_requests"], "incomplete native cache-bypassed request accounting")
    return usage


def native_result(stage, output, records, refusals, session_id):
    lines = (stage / "native.jsonl").read_bytes().splitlines()
    capped = refusals == [CAP_REFUSAL]
    require(not refusals or (capped and len(records) == STEPS), "unexpected provider refusal")
    rows = [json.loads(line) for line in lines] if capped else list(PI["json_lines"](lines))
    replies = [row["message"] for row in rows if row.get("type") == "message_end"
               and row.get("message", {}).get("role") == "assistant"]
    require(output == 0 and replies and len(replies) == len(records) + capped
            and all((row.get("provider"), row.get("model"), row.get("api")) ==
                    ("hos", MODEL, "openai-completions") for row in replies),
            "native Pi turn did not finish through the exact provider")
    successful = replies[:-1] if capped else replies
    require(all(row.get("stopReason") not in {"error", "aborted"} and not row.get("errorMessage")
                for row in successful), "a native provider reply failed before the turn ended")
    reply = replies[-1]
    reason = reply.get("stopReason")
    if capped:
        headers = [row for row in rows if row.get("type") == "session"]
        end = [row for row in rows if row.get("type") == "agent_end"]
        require(len(headers) == len(end) == 1 and headers[0].get("id") == session_id
                and headers[0].get("cwd") == "/work" and rows[-1] == {"type": "agent_settled", "aborted": False}
                and end[0].get("willRetry") is False and end[0].get("messages", [])[-1:] == [reply]
                and successful[-1].get("stopReason") == "toolUse" and reason == "error"
                and reply.get("content") == [] and isinstance(reply.get("errorMessage"), str)
                and reply["errorMessage"].startswith("429 ") and CAP_HTTP_MESSAGE in reply["errorMessage"],
                "native Pi did not settle on the exact local request bound")
        return b"", CAP_FINISH
    require(reason in {"stop", "length"}, "native Pi did not produce a final answer")
    data = "\n".join(part["text"] for part in reply["content"] if part["type"] == "text").encode()
    return data, reason


def run_turn(stage, source, package, extension, prompt, context, port, attest):
    with tempfile.TemporaryDirectory(prefix="hos-memory-pi-") as directory:
        trial = Path(directory)
        checkout = trial / "source"
        checkout.mkdir(mode=0o700)
        with tarfile.open(fileobj=io.BytesIO(source)) as files:
            files.extractall(checkout, filter="data")
        state, control = trial / "state", trial / "control"
        for path in (state / "pi", state / "sessions", state / "home", state / "cache", control):
            path.mkdir(mode=0o700, parents=True)
        (control / "context.txt").write_text(context, encoding="utf-8")
        (control / "hos-numbered-read.mjs").write_bytes(extension)
        model = {"id": MODEL, "name": MODEL, "input": ["text"], "reasoning": True,
                 "contextWindow": CONTEXT, "maxTokens": OUTPUT}
        write(state / "pi/models.json", {"providers": {"hos": {"baseUrl": f"http://127.0.0.1:{PI['PORT']}/v1",
              "apiKey": "local-unused", "api": "openai-completions", "models": [model]}}})
        write(state / "pi/settings.json", {"shellPath": "/usr/bin/false", "quietStartup": True,
                                         "retry": {"enabled": False, "provider": {"maxRetries": 0}}})
        argv = [*PI["pi_command"](package), "--mode", "json", "--provider", "hos", "--model", MODEL,
                "--thinking", "medium", "--append-system-prompt", "/control/context.txt", "--session-dir", "/state/sessions",
                "--tools", ",".join(TOOLS), "--offline", "--no-approve", "--no-extensions", "--no-skills", "--no-mcp",
                "--no-context-files", "--no-prompt-templates", "--no-themes", "--extension", "/control/hos-numbered-read.mjs",
                "--", prompt]
        socket = trial / "relay.sock"
        with relay(socket, port, prompt, context.strip(), attest) as (records, refusals), \
                (stage / "native.jsonl").open("xb") as stdout, (stage / "native.stderr").open("xb") as stderr:
            started = time.monotonic()
            try:
                status = subprocess.run(PI["sandbox"](trial, argv, package, socket), stdin=subprocess.DEVNULL,
                                        stdout=stdout, stderr=stderr, timeout=TIMEOUT).returncode
            except subprocess.TimeoutExpired:
                status = "timeout"
            elapsed = time.monotonic() - started
        write(stage / "requests.json", {"records": records, "refusals": refusals, "exit_status": status, "wall_s": elapsed})
        sessions = list((state / "sessions").rglob("*.jsonl"))
        require(len(sessions) == 1, "Pi did not write exactly one native session")
        session, = sessions
        session_bytes = session.read_bytes()
        header = json.loads(session_bytes.splitlines()[0])
        identity = uuid.UUID(header["id"])
        require(identity.version == 7 and str(identity) == header["id"] and header["type"] == "session"
                and header.get("cwd") == "/work" and "parentSession" not in header, "Pi did not use a fresh native session")
        (stage / "session.jsonl").write_bytes(session_bytes)
    usage = measured_requests(records)
    data, reason = native_result(stage, status, records, refusals, header["id"])
    (stage / "result").write_bytes(data)
    return usage, elapsed, header["id"], [row["request_id"] for row in records], reason


SEALED = ("native.jsonl", "native.stderr", "requests.json", "session.jsonl", "result", "row.json", "grade.json")


def slot_id(pair, arm):
    return f"{pair['task']}-{arm}"


def read_slot(path, pair, arm, manifest_sha256, continuation_sha256=None):
    seal = read(path / "seal.json")
    expected = {"manifest_sha256": manifest_sha256, "slot": slot_id(pair, arm),
                "files": {name: sha((path / name).read_bytes()) for name in SEALED}}
    if continuation_sha256 is not None:
        expected["continuation_sha256"] = continuation_sha256
    require(seal == expected,
            "a sealed native run changed or belongs to a different campaign slot")
    row, grade = (read(path / name) for name in ("row.json", "grade.json"))
    require(row["run_id"] == grade["run_id"] == slot_id(pair, arm)
            and all(row[field] == pair[field] for field in SCORER["PAIR_IDENTITY"])
            and row["result_sha256"] == grade["result_sha256"] == seal["files"]["result"]
            and row["position"] == pair["order"].index(arm) + 1 and row["arm"] == arm
            and row["prompt_sha256"] == pair["prompt_sha256"] and grade["acceptance_sha256"] == pair["acceptance_sha256"],
            "sealed result identity differs from its frozen prompt, grade or order")
    return row, grade


def ledger(out, manifest, digest, *, retry=False, continuation=None):
    slots, rows, grades, sessions = [], [], [], set()
    opened = False
    expected = [slot_id(pair, arm) for pair in manifest["pairs"] for arm in pair["order"]]
    prefix = dict(continuation["sealed_prefix"]) if continuation is not None else {}
    require(list(prefix) == expected[:len(prefix)], "the continuation prefix is out of frozen order")
    require({path.name.removeprefix(".pending-") for path in (out / "runs").iterdir()} <= set(expected),
            "unexpected run slot in campaign directory")
    for pair in manifest["pairs"]:
        for arm in pair["order"]:
            name = slot_id(pair, arm)
            path, pending = out / "runs" / name, out / "runs" / f".pending-{name}"
            suffix_sha256 = None
            if name in prefix:
                require(path.is_dir() and not pending.exists() and sha((path / "seal.json").read_bytes()) == prefix[name],
                        "the original sealed prefix changed")
            elif continuation is not None:
                suffix_sha256 = continuation["sha256"]
            if pending.exists():
                require(not path.exists() and not opened, "an interrupted run is out of frozen order")
                if (pending / "seal.json").is_file():
                    read_slot(pending, pair, arm, digest, suffix_sha256)
                    pending.rename(path)
                elif retry:
                    pending.rename(out / "interrupted" / f"{name}-{uuid.uuid4().hex}")
                else:
                    raise RuntimeError(f"interrupted slot {name}; use --retry-incomplete to retain it and retry")
            if not path.exists():
                slots.append((pair, arm))
                opened = True
                continue
            require(not opened, "a completed run occurs after a gap in frozen order")
            row, grade = read_slot(path, pair, arm, digest, suffix_sha256)
            require(row["native_session"] not in sessions, "Pi session is reused across frozen slots")
            sessions.add(row["native_session"])
            rows.append(row)
            grades.append(grade)
    return slots, rows, grades


def historical_caps(out, slots):
    names = {slot_id(pair, arm) for pair, arm in slots}
    attempts = []
    for path in (out / "interrupted").iterdir():
        slot = path.name.rpartition("-")[0]
        if slot not in names or not (path / "requests.json").is_file():
            continue
        try:
            data = read(path / "requests.json")
            if data["exit_status"] != 0 or data["refusals"] != [CAP_REFUSAL] or len(data["records"]) != STEPS:
                continue
            usage = measured_requests(data["records"])
            header = json.loads((path / "native.jsonl").read_bytes().splitlines()[0])
            session, started = header["id"], header["timestamp"]
            require(header["type"] == "session" and header["cwd"] == "/work" and uuid.UUID(session).version == 7
                    and isinstance(started, str), "missing prior native session header")
        except (OSError, RuntimeError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            continue
        attempts.append({"attempt": path.name, "slot": slot, "session": session, "started": started,
                         "native_requests": STEPS, "input_total": usage["prompt_tokens"], "output": usage["generated_tokens"],
                         "wall_s": data["wall_s"], "files": {name: sha((path / name).read_bytes())
                                                            for name in ("requests.json", "native.jsonl")}})
    return sorted(attempts, key=lambda row: (row["started"], row["attempt"]))


def prepare_continuation(source, out, digest):
    require(source != out and not out.exists() and not out.is_symlink(), "use a new continuation directory")
    require(source not in out.parents, "the continuation must be outside the original campaign")
    with os.fdopen(os.open(source / "campaign.lock", os.O_RDONLY | os.O_NOFOLLOW), "rb") as lock:
        require(stat.S_ISREG(os.fstat(lock.fileno()).st_mode), "invalid original campaign lock")
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        schedule(source, digest, previous_driver=True)
        with tempfile.TemporaryDirectory(prefix=".pi-memory-continuation-", dir=out.parent) as temp:
            copied = Path(temp) / "campaign"
            copied.mkdir(mode=0o700)
            for name in ("manifest.json", "manifest.sha256", "protocol"):
                path = source / name
                require(path.is_file() and not path.is_symlink(), "invalid original campaign file")
                shutil.copyfile(path, copied / name)
            require((copied / "manifest.sha256").read_text().strip() == digest, "the original manifest sidecar changed")
            for name in ("checks", "memory", "prompts", "runs", "interrupted"):
                path = source / name
                require(path.is_dir() and not path.is_symlink() and all(not item.is_symlink()
                        and (item.is_file() or item.is_dir()) for item in path.rglob("*")),
                        "invalid original campaign artifact")
                shutil.copytree(path, copied / name)
            manifest, _ = schedule(copied, digest, previous_driver=True)
            slots, rows, _ = ledger(copied, manifest, digest, retry=True)
            require(rows and slots, "the original campaign needs a sealed prefix and an unmeasured suffix")
            prefix = [[row["run_id"], sha((copied / "runs" / row["run_id"] / "seal.json").read_bytes())] for row in rows]
            record = {"version": 1, "manifest_sha256": digest, "previous_driver_sha256": PREVIOUS_DRIVER_SHA256,
                      "implementation_sha256": implementation_pins(), "sealed_prefix": prefix,
                      "historical_unscored_request_caps": historical_caps(copied, slots)}
            receipt = copied / "continuation.json"
            write(receipt, record)
            result = {"manifest_sha256": digest, "continuation_sha256": sha(receipt.read_bytes()),
                      "original_sealed_turns": len(rows), "remaining_turns": len(slots),
                      "historical_unscored_request_caps": record["historical_unscored_request_caps"]}
            require(not out.exists() and not out.is_symlink(), "the continuation output path changed")
            copied.rename(out)
    return result


def read_continuation(out, manifest_sha256, digest):
    record = (out / "continuation.json").read_bytes()
    require(sha(record) == digest, "the pinned continuation record changed")
    record = json.loads(record)
    require(record["version"] == 1 and record["manifest_sha256"] == manifest_sha256
            and record["previous_driver_sha256"] == PREVIOUS_DRIVER_SHA256
            and record["implementation_sha256"] == implementation_pins() and record["sealed_prefix"],
            "the continuation manifest or implementation differs from its approval")
    for attempt in record["historical_unscored_request_caps"]:
        path = out / "interrupted" / attempt["attempt"]
        require(path.parent == out / "interrupted" and set(attempt["files"]) == {"requests.json", "native.jsonl"}
                and all(sha((path / name).read_bytes()) == file_sha256 for name, file_sha256 in attempt["files"].items()),
                "historical capped attempt changed")
    return {**record, "sha256": digest}


def seal_turn(stage, task_dir, pair, arm, digest, usage, elapsed, session, ids, reason, *, invocation=None,
              continuation_sha256=None):
    result = stage / "result"
    row = {field: pair[field] for field in SCORER["PAIR_IDENTITY"]}
    previous = list((task_dir / "interrupted").glob(f"{slot_id(pair, arm)}-*"))
    row.update(arm=arm, run_id=slot_id(pair, arm), position=pair["order"].index(arm) + 1, wall_s=elapsed,
               usage_source=f"native local Gufo requests {', '.join(ids)}" if invocation else "scripted CPU provider",
               gufo_invocation=invocation, request_ids=ids, native_session=session,
               prompt_sha256=pair["prompt_sha256"], result_sha256=sha(result.read_bytes()),
               input_total=usage["prompt_tokens"], input_uncached=None, cache_write=None, cache_read=usage["cached_tokens"],
               output=usage["generated_tokens"], native_finish_reason=reason, retries=len(previous),
               manual_handover_tokens=0, manual_handover_measured=False)
    grade = frozen.grade(SimpleNamespace(check=task_dir / "checks" / f"{pair['task']}.json", result=result,
                                         reviewer="pinned-source-checker", run_id=row["run_id"], repository=ROOT))
    grade["accepted"] = grade["accepted"] and reason == "stop"
    write(stage / "row.json", row)
    write(stage / "grade.json", grade)
    seal = {"manifest_sha256": digest, "slot": row["run_id"],
            "files": {name: sha((stage / name).read_bytes()) for name in SEALED}}
    if continuation_sha256 is not None:
        seal["continuation_sha256"] = continuation_sha256
    write(stage / "seal.json", seal)
    return row, grade


def launch_batch(out, manifest, protocol, package, digest, limit, retry, *, continuation=None):
    pin, extension = package_pin(package)
    require(protocol["provider"] == "reserved-local-gufo" and pin == protocol["runtime"]
            and (protocol["image"], protocol["build"], protocol["context"], protocol["tools"]) ==
            (IMAGE, BUILD, CONTEXT, list(TOOLS)), "the local benchmark runtime differs from its frozen protocol")
    models = Path(protocol["models"])
    require(GUFO["check_inputs"](out, IMAGE, models, "pi-memory") == protocol["weights"], "pinned model files changed")
    hos = runpy.run_path(str(ROOT / "scripts/hos"))
    hos["require_exclusive_experiment_fds"]("Pi memory campaign")
    slots, completed, _ = ledger(out, manifest, digest, retry=retry, continuation=continuation)
    if not slots:
        return completed
    chosen, tasks = [], set()
    for pair, arm in slots:
        if pair["task"] not in tasks and len(tasks) == limit:
            break
        chosen.append((pair, arm))
        tasks.add(pair["task"])
    hos["assert_off"]("npu")
    require(not any(hos["shared_active"](key) for key in ("npu", "gpu")), "a shared accelerator is still active")
    floor = max(16, hos["mem_floor_gib"](hos["host_env"]()))
    source = archive()
    common = common_context(protocol["bare_json"])
    sessions = {row["native_session"] for row in completed}
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, GUFO["interrupt"])
    with tempfile.TemporaryDirectory(prefix=".pi-memory-gufo-", dir=out) as directory:
        scratch = Path(directory).resolve()
        container = "hos-memory-" + uuid.uuid4().hex[:12]
        profile = GUFO["profile"](models, IMAGE, "watchdog", scratch / "cache", floor)
        profile.update(HOS_GPU_CONTEXT=str(CONTEXT), GUFO_SPECULATIVE="mtp", HOS_GPU_THINK="auto",
                       HOS_GPU_CACHE_RAM_GIB="0", HOS_GPU_CACHE_DISK_GIB="0", HOS_GPU_STALL_TIMEOUT_MS="0")
        hos["check_memory"]("gpu", profile)
        with GUFO["managed"](hos, scratch, (ROOT / "scripts/gpu-server").read_text(), profile, container) as invocation:
            def attest():
                require(GUFO["service"]()["InvocationID"] == invocation and hos["mem_available_gib"]() >= floor,
                        "the reserved Gufo owner or memory floor changed")
            code, raw = hos["gufo_probe"]("/props")
            props, model = hos["telemetry_json"](raw), hos["gufo_model_info"](raw)
            require(code == 200 and model == {"model": MODEL, "context_per_slot_tokens": CONTEXT,
                                             "configured_slots": 1, "vision": False}
                    and props["model_path"] == "/models/" + GUFO["MODEL"] and props["build_info"] == BUILD,
                    "the ready Gufo service differs from the frozen build, model or profile")
            cmd = json.loads(subprocess.check_output(
                ["/usr/bin/podman", "inspect", "--format", "{{json .Config.Cmd}}", container], timeout=10))
            require(all(flag in cmd and cmd[cmd.index(flag) + 1] == value for flag, value in
                        (("--speculative", "mtp"), ("--cache-ram-bytes", "off"), ("--think", "auto")))
                    and not {"--cache-disk", "--mmproj", "--stall-timeout-ms"}.intersection(cmd),
                    "the reserved model did not start with the reviewed cache and speculation controls")
            observed = RESTART["request_ids"](invocation, 0)
            for pair, arm in chosen:
                task = pair["task"]
                prompt = (out / "prompts" / f"{task}.txt").read_text()
                context = common if arm == "baseline" else (out / "memory" / f"{task}.txt").read_text()
                stage = out / "runs" / f".pending-{slot_id(pair, arm)}"
                stage.mkdir(mode=0o700)
                usage, elapsed, session, ids, reason = run_turn(
                    stage, source, package, extension, prompt, context, 18080, attest)
                require(session not in sessions and RESTART["request_ids"](invocation, len(observed) + len(ids))
                        == observed + ids, "native request journal or unique session mismatch")
                sessions.add(session)
                observed.extend(ids)
                row, grade = seal_turn(stage, out, pair, arm, digest, usage, elapsed, session, ids, reason,
                                       invocation=invocation,
                                       continuation_sha256=continuation["sha256"] if continuation is not None else None)
                stage.rename(out / "runs" / row["run_id"])
                print(json.dumps({"slot": row["run_id"], "accepted": grade["accepted"], "input": row["input_total"],
                                  "output": row["output"], "wall_s": row["wall_s"], "finish": reason}), flush=True)
            attest()
        require((scratch / "released").is_file()
                and RESTART["request_ids"](invocation, len(observed)) == observed, "reserved model or final journal did not settle")
    require(GUFO["check_inputs"](out, IMAGE, models, "pi-memory") == protocol["weights"], "model files changed during the batch")


def scripted_smoke(package, *, bare_json=False):
    common = common_context(bare_json)
    _, extension = package_pin(package)
    with tempfile.TemporaryDirectory(prefix="pi-memory-smoke-") as directory:
        out = Path(directory) / "campaign"
        pins = prepare(out, package, bare_json=bare_json)
        manifest, _ = schedule(out, pins["manifest_sha256"])
        pair = manifest["pairs"][0]
        task = pair["task"]
        prompt = (out / "prompts" / f"{task}.txt").read_text()
        source = archive()
        rubric = read(out / "checks" / f"{task}.json")
        answers = {}
        for key, check in rubric["claims"].items():
            lines = frozen.source_lines(ROOT, check["path"])
            index = next(i for i, line in enumerate(lines, 1) if check["anchor"] in line)
            answers[key] = {"value": check["value"], "line": index, "path": check["path"]}

        class ScriptedBackend(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                require(body["cache_prompt"] is False and body["cache_persist"] is False
                        and body["model"] == MODEL, "scripted upstream did not see reserved request controls")
                self.server.calls += 1
                index = self.server.calls
                chunk = {"id": f"chatcmpl-cpu-{index}", "object": "chat.completion.chunk", "model": MODEL, "created": 1,
                         "choices": [{"index": 0, "delta": {"role": "assistant", "content": json.dumps(answers)},
                                      "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 40, "completion_tokens": 18, "total_tokens": 58,
                                   "prompt_tokens_details": {"cached_tokens": 0}}}
                raw = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("X-Request-ID", f"cpu-{index}")
                self.end_headers()
                self.wfile.write(raw)

        with ThreadingHTTPServer(("127.0.0.1", 0), ScriptedBackend) as server:
            server.calls = 0
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025})
            thread.start()
            try:
                for arm in pair["order"]:
                    context = common if arm == "baseline" else (out / "memory" / f"{task}.txt").read_text()
                    stage = out / "runs" / f".pending-{slot_id(pair, arm)}"
                    stage.mkdir(mode=0o700)
                    usage, elapsed, session, ids, reason = run_turn(stage, source, package, extension, prompt, context,
                                                                   server.server_port, lambda: None)
                    _, grade = seal_turn(stage, out, pair, arm, pins["manifest_sha256"], usage, elapsed, session, ids, reason)
                    require(grade["accepted"], "scripted source answer did not pass the independent grader")
                    stage.rename(out / "runs" / slot_id(pair, arm))
            finally:
                server.shutdown()
                thread.join(3)
        _, rows, grades = ledger(out, manifest, pins["manifest_sha256"])
        require(server.calls == len(rows) == len(grades) == 2, "scripted paired smoke did not seal two arms")
        return {"scripted_cpu_only": True, "task": task, "independent_accepts": len(grades), "native_pi_turns": server.calls}


def score(out, manifest, digest, *, continuation=None):
    remaining, rows, grades = ledger(out, manifest, digest, continuation=continuation)
    require(not remaining, "the native campaign still has unmeasured slots")
    report = SCORER["evaluate_campaign"](manifest, rows, grades, "baseline")
    for stratum in report["strata"]:
        for totals in stratum["arms"].values():
            for key in list(totals):
                if "cloud_token" in key:
                    totals[key.replace("cloud_token", "local_token")] = totals.pop(key)
            totals["manual_handover_tokens"] = None
    report["note"] = "Local Gufo inference only. Manual handover was outside the measured workload."
    report["retained_interrupted_attempts"] = sum(row["retries"] for row in rows)
    report["interrupted_attempt_usage_included"] = False
    report["request_bound_rejections"] = [row["run_id"] for row in rows if row["native_finish_reason"] == CAP_FINISH]
    if continuation is not None:
        report["continuation"] = {"sha256": continuation["sha256"],
                                  "original_sealed_turns": len(continuation["sealed_prefix"]),
                                  "historical_unscored_request_caps": continuation["historical_unscored_request_caps"]}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_subparsers(dest="mode", required=True)
    fork = mode.add_parser("prepare-continuation", help="copy an older sealed prefix into a newly pinned continuation")
    fork.add_argument("--source", type=Path, required=True)
    fork.add_argument("--out", type=Path, required=True)
    fork.add_argument("--manifest-sha256", required=True)
    for name in ("prepare", "smoke", "run", "score"):
        command = mode.add_parser(name)
        if name != "smoke":
            command.add_argument("--out", type=Path, required=True)
        if name != "score":
            command.add_argument("--pi-package", type=Path, required=True)
        if name == "prepare":
            command.add_argument("--models", type=Path, required=True)
        if name in {"prepare", "smoke"}:
            command.add_argument("--bare-json", action="store_true", help="pin an explicit bare-JSON instruction in both arms")
        if name in {"run", "score"}:
            command.add_argument("--manifest-sha256", required=True)
            command.add_argument("--continuation-sha256", help="required when continuing a campaign with a historical driver")
        if name == "run":
            command.add_argument("--pairs", type=int, choices=range(1, 5), default=1)
            command.add_argument("--retry-incomplete", action="store_true")
    args = parser.parse_args()
    if args.mode in {"prepare", "smoke", "run"}:
        args.pi_package = args.pi_package.resolve(strict=True)
    os.umask(0o077)
    if args.mode == "smoke":
        print(json.dumps(scripted_smoke(args.pi_package, bare_json=args.bare_json), indent=2))
        return
    require(args.out.is_absolute() and args.out.resolve() == args.out, "use a canonical absolute campaign directory")
    if args.mode == "prepare-continuation":
        print(json.dumps(prepare_continuation(args.source, args.out, args.manifest_sha256), indent=2))
        return
    if args.mode == "prepare":
        print(json.dumps(prepare(args.out, args.pi_package, args.models.resolve(strict=True),
                                 bare_json=args.bare_json), indent=2))
        return
    continuation = (read_continuation(args.out, args.manifest_sha256, args.continuation_sha256)
                    if args.continuation_sha256 is not None else None)
    manifest, protocol = schedule(args.out, args.manifest_sha256, previous_driver=continuation is not None)
    descriptor = os.open(args.out / "campaign.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.mode == "run":
            launch_batch(args.out, manifest, protocol, args.pi_package, args.manifest_sha256,
                         args.pairs, args.retry_incomplete, continuation=continuation)
        else:
            require(protocol["provider"] == "reserved-local-gufo", "scripted evidence cannot score a measured campaign")
            print(json.dumps(score(args.out, manifest, args.manifest_sha256, continuation=continuation), indent=2))
    finally:
        os.close(descriptor)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Pi memory campaign: {error}")
