#!/usr/bin/env python3
"""Replay the frozen 12-task HOS finalist suite through pinned native Pi."""

import argparse
from contextlib import contextmanager, closing
import datetime
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import runpy
import shlex
import signal
import socketserver
import subprocess as sp
import sys
import tempfile
import threading
import time
from functools import cache

REPO = Path(__file__).resolve().parents[2]
STATE = Path.home() / ".local/state/hos"
FROZEN = STATE / "benchmarks/q4-q8-agent-6c963df"
SOURCE = "6c963dfdf7b16cec1f5dce28b493d7ccbdd7d353"
FIXTURE_DIGEST = "00e0f68be36ac40b42606e9b3c110d25cf902d1b6e00fed69d64649841a3c0f6"
SCORER_DIGEST = "b117776e58ceecd8372a909d2baeec1dff555d74dec0183bc0202b28a4bf29b9"
IMAGE = "ghcr.io/gufo-org/toolboxes/gufo-runtime@sha256:d7dd91fb093320dd655deaf8bf8a6c58ae38e383aaf5272c774ccf6a6a0a15c3"
BUILD = "0.41.0 (06aea4c)"
PI_VERSION = "1.10.0"
PI_NAME = "@earendil-works/pi-coding-agent"
PI_INTEGRITY = "sha512-9300XHCA+1ZeRH8QeDhA2JVKhDhRAtyUZ5/goIzDMy0dfmNH+K4/wtLZczrSy10KyULW3c2a6E8XLmHqr6rArg=="
MODEL = "hos-qwen4"
CONTEXT = 262144
SEED = 309
PORT = 18377
REPAIR = {"I1": ("scripts/hos", "tests/test_gpu_profiles.py"),
          "I2": ("scripts/install.sh", "tests/test_install_sh.py"),
          "I3": ("scripts/hos", "tests/test_reasoning_telemetry.py")}
PREFIX = ("Complete this bounded HOS benchmark task. Follow the scope precisely, and report concrete evidence. "
          "Do not launch background jobs, external calls or models. ")
ROLE_TOOLS = ("read", "bash", "grep", "find", "ls")

SHELL_GUARD = r'''#!/usr/bin/python3 -I
from fnmatch import fnmatchcase
import json
import re
import sys

def refuse():
    sys.exit("HOS frozen role denied shell command")

if len(sys.argv) != 3 or sys.argv[1] != "-c":
    refuse()
command = sys.argv[2]
# Preserve read/test pipes and conditional lists, without shell expansion,
# redirection, background execution, or a scheduler.
quoted = r"""'(?:[^']*)'|"(?:[^"\\]|\\.)*" """
quoted = quoted.strip()
unquoted = re.sub(quoted, lambda m: "Q" * len(m[0]), command)
if re.search(r"[;<>\n\r`$()]", unquoted) or re.search(r"`|\$\(", command):
    refuse()
matches = list(re.finditer(r"&&|\|\||\|", unquoted))
rules = json.load(open("/control/shell-rules.json"))
start = 0
for end in [*matches, None]:
    term = command[start:end.start() if end else None].strip()
    if not term or re.search(r"&|[\\'\"]", unquoted[start:end.start() if end else None]):
        refuse()
    effect = "deny"
    for rule in rules:
        if fnmatchcase(term, rule["resource"]):
            effect = rule["effect"]
    if effect != "allow":
        refuse()
    if end:
        start = end.end()
import os
os.execv("/usr/bin/bash", ["/usr/bin/bash", "--noprofile", "--norc", "-c", command])
'''

# Starts a single loopback port inside the network namespace. The Unix socket
# is the namespace's only link to the specific reserved host model.
RELAY_ENTRY = r'''set -eu
/usr/bin/socat "TCP4-LISTEN:$1,bind=127.0.0.1,reuseaddr,fork,max-children=4" UNIX-CONNECT:/model.sock &
relay=$!
/usr/bin/python3 - "$1" "$relay" <<'WAIT'
import os, socket, sys, time
port, relay = map(int, sys.argv[1:])
for _ in range(50):
    os.kill(relay, 0)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=.1):
            break
    except OSError:
        time.sleep(.025)
else:
    raise SystemExit("private provider relay startup failed")
WAIT
shift
exec "$@"
'''


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def dump(path, value):
    with path.open("x") as stream:
        print(json.dumps(value, indent=2, allow_nan=False), file=stream)


def fixture_lib(path):
    for name, digest in (("agent_trials.py", FIXTURE_DIGEST), ("score_repairs.py", SCORER_DIGEST)):
        require(hashlib.sha256((path / name).read_bytes()).hexdigest() == digest,
                f"historical benchmark inputs changed: {name}")
    library = runpy.run_path(str(path / "agent_trials.py"))
    require(library["SHA"] == SOURCE and len(library["TASKS"]) == 12, "invalid frozen finalist suite")
    library["snapshot"].__globals__["REPO"] = REPO
    return library


@cache
def test_dependencies():
    command = ("import importlib.util, json, pathlib; print(json.dumps({name: "
               "str(pathlib.Path(importlib.util.find_spec(name).origin).parent) "
               "for name in ('pytest', '_pytest', 'pluggy', 'iniconfig', 'py')}))")
    packages = json.loads(sp.check_output(["/usr/bin/python3", "-c", command], text=True, timeout=10))
    for path in map(Path, packages.values()):
        require(path.is_dir() and path.resolve(strict=True) == path, "unexpected CPU test dependency path")
    return packages


def sandbox(trial, executable, package=None, socket=None, target=None):
    state = trial / "state"
    source = trial / "source"
    command = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--assert-userns-disabled",
               "--die-with-parent", "--new-session",
               "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
               "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
               "--symlink", "usr/lib64", "/lib64", "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
               "--ro-bind", str(source), "/work", "--bind", str(state), "/state", "--chdir", "/work",
               "--ro-bind", str(trial / "control"), "/control"]
    for name, path in test_dependencies().items():
        if not Path(path).is_relative_to("/usr"):
            command += ["--ro-bind", path, "/cpu-test/" + name]
    env = {"HOME": "/state/home", "PATH": "/control/bin:/usr/bin:/bin", "TERM": "dumb", "LANG": "C.UTF-8",
           "PI_CODING_AGENT_DIR": "/state/pi", "PI_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": "/cpu-test", "PYTEST_ADDOPTS": "-p no:cacheprovider", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
           "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "XDG_CACHE_HOME": "/state/cache"}
    for key, value in env.items():
        command += ["--setenv", key, value]
    if target:
        path = source / target
        require(path.is_file() and not path.is_symlink() and path.stat().st_nlink == 1, "invalid editable file")
        command += ["--bind", str(path), "/work/" + target]
    if package:
        command += ["--ro-bind", str(package), "/package"]
    if socket:
        command += ["--ro-bind", str(socket), "/model.sock"]
        return command + ["--", "/usr/bin/bash", "-ec", RELAY_ENTRY, "pi-relay", str(PORT), *executable]
    return command + ["--", *executable]


def pi_command(package):
    pin = json.loads((package / "package-lock.json").read_text())["packages"]["node_modules/" + PI_NAME]
    installed = json.loads((package / "node_modules" / PI_NAME / "package.json").read_text())
    require(pin["version"] == installed["version"] == PI_VERSION and pin["integrity"] == PI_INTEGRITY,
            "Pi package is not the pinned 1.10.0 official npm release")
    entry = installed["bin"]["pi"] if isinstance(installed["bin"], dict) else installed["bin"]
    return ["/usr/bin/node", str(Path("/package/node_modules") / PI_NAME / entry)]


def prepare(library, trial, task, role, prompt):
    library["snapshot"](trial / "source", task)
    cfg = json.loads((trial / "source/config/opencode.json").read_text())
    settings = library["load_hos"](trial / "source")
    effort, output = settings.GPU_REASONING[role]
    steps = settings.GPU_STEPS[role]
    agent = cfg["agents"]["hos-" + role]
    state, control = trial / "state", trial / "control"
    for path in (state / "pi", state / "sessions", state / "home", state / "cache", control / "bin"):
        path.mkdir(mode=0o700, parents=True)
    test_cli = control / "bin/pytest"
    test_cli.write_text('#!/bin/sh\nexec /usr/bin/python3 -m pytest "$@"\n')
    test_cli.chmod(0o500)
    (control / "role.txt").write_text(agent["system"])
    (control / "shell").write_text(SHELL_GUARD)
    (control / "shell").chmod(0o500)
    dump(control / "shell-rules.json", [rule for rule in agent["permissions"] if rule["action"] in ("shell", "*")])
    dump(state / "pi/settings.json", {"shellPath": "/control/shell", "quietStartup": True})
    entry = {"id": MODEL, "name": MODEL, "reasoning": True, "input": ["text"],
             "contextWindow": CONTEXT, "maxTokens": output}
    dump(state / "pi/models.json", {"providers": {"hos": {"baseUrl": f"http://127.0.0.1:{PORT}/v1",
         "apiKey": "local-unused", "api": "openai-completions", "models": [entry]}}})
    metadata = {"task": task, "role": role, "effort": effort, "output_limit": output, "step_limit": steps,
                "prompt_sha256": hashlib.sha256((PREFIX + prompt).encode()).hexdigest(),
                "tools": [*ROLE_TOOLS, *(("edit", "write") if task in REPAIR else ())],
                "source_commit": SOURCE, "context": CONTEXT, "seed_requested": SEED}
    dump(trial / "inputs.json", metadata)
    return metadata


def json_lines(lines):
    for line in lines:
        if line.startswith(b"data:"):
            line = line[5:].strip()
        try:
            row = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(row, dict):
            yield row


class Provider(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        body = json.dumps({"object": "list", "data": [{"id": MODEL, "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        headers = self.headers
        if (self.path != "/v1/chat/completions" or headers.get_all("Transfer-Encoding")
                or headers.get_all("Expect") or len(headers.get_all("Content-Length", [])) != 1):
            return self.send_error(400)
        try:
            size = int(headers["Content-Length"])
            if not 1 <= size <= 8 * 1024 * 1024:
                return self.send_error(413)
            data = self.rfile.read(size)
            request = json.loads(data)
            if (len(data) != size or request.get("model") != MODEL or request.get("stream") is not True
                    or type(request.get("messages")) is not list):
                return self.send_error(400)
            definitions = request.get("tools") or []
            names = [entry["function"]["name"] for entry in definitions]
            settings = self.server.settings
            if len(set(names)) != len(names) or not set(names) <= set(settings["tools"]):
                return self.send_error(400, "unexpected tool definitions")
        except (ValueError, KeyError, TypeError, RecursionError):
            return self.send_error(400)

        request.pop("max_completion_tokens", None)
        request.pop("reasoning", None)
        request.update(reasoning_effort=settings["effort"], max_tokens=settings["output_limit"], seed=SEED,
                       stream_options={"include_usage": True})
        with self.server.lock:
            if len(self.server.records) > settings["step_limit"]:
                return self.send_error(429, "frozen HOS role request limit reached")
            row = {"tool_names": names, "tool_definition_bytes": len(json.dumps(definitions, separators=(",", ":")).encode()),
                   "effort": settings["effort"], "max_tokens": settings["output_limit"], "seed": SEED}
            self.server.records.append(row)
        encoded = json.dumps(request).encode()
        started = time.monotonic()
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", 18080, timeout=420)) as upstream:
                upstream.request("POST", self.path, encoded, {"Content-Type": "application/json"})
                with upstream.getresponse() as response:
                    row["status"] = response.status
                    self.send_response(response.status)
                    self.send_header("Content-Type", response.getheader("Content-Type", "application/json"))
                    self.end_headers()
                    raw = bytearray()
                    while block := response.read1(65536):
                        raw.extend(block)
                        self.wfile.write(block)
                        self.wfile.flush()
                    for value in json_lines(raw.splitlines()):
                        if type(value.get("usage")) is dict and type(value["usage"].get("prompt_tokens")) is int:
                            row["usage"] = value["usage"]
                        if type(value.get("timings")) is dict:
                            timings = value["timings"]
                            row["timings"] = {key: timings.get(key) for key in
                                              ("prompt_n", "prompt_ms", "predicted_n", "predicted_ms",
                                               "cache_n", "draft_n", "draft_n_accepted")}
        except (OSError, http.client.HTTPException) as error:
            row["error"] = type(error).__name__
        finally:
            row["wall_seconds"] = round(time.monotonic() - started, 3)


@contextmanager
def provider(socket, metadata):
    class PrivateProvider(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    with PrivateProvider(str(socket), Provider) as server:
        server.settings, server.records, server.lock = metadata, [], threading.Lock()
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        thread.start()
        try:
            yield server.records
        finally:
            server.shutdown()
            thread.join(2)
    socket.unlink()


def measured_usage(records):
    usage = [row["usage"] for row in records if "usage" in row]
    evidence = {"provider_requests": len(records), "usage_observed": len(usage)}
    if usage and len(usage) == len(records):
        counts = [value["prompt_tokens"] for value in usage]
        evidence.update(first_prompt_tokens=counts[0], peak_prompt_tokens=max(counts), prompt_tokens=sum(counts),
                        generated_tokens=sum(value["completion_tokens"] for value in usage))
        observed_cache = []
        mismatches = []
        for index, (row, value) in enumerate(zip(records, usage), 1):
            details = value.get("prompt_tokens_details") or {}
            values = [count for count in (details.get("cached_tokens"), value.get("cached_tokens"),
                                          row.get("timings", {}).get("cache_n")) if type(count) is int]
            if values:
                if len(set(values)) != 1 or not 0 <= values[0] <= value["prompt_tokens"]:
                    mismatches.append(index)
                else:
                    observed_cache.append(values[0])
        evidence.update(cache_usage_observed=len(observed_cache), cache_mismatch_requests=mismatches)
        if len(observed_cache) == len(records):
            evidence.update(cached_tokens=sum(observed_cache), uncached_prompt_tokens=sum(counts) - sum(observed_cache))
    return evidence


def run_trial(args, library, trial, quant, task, role, prompt):
    metadata = prepare(library, trial, task, role, prompt)
    executable = pi_command(args.pi_package)
    features = []
    if args.numbered_read_extension is not None:
        extension = args.numbered_read_extension.read_bytes()
        (trial / "control/hos-numbered-read.mjs").write_bytes(extension)
        features = ["--extension", "/control/hos-numbered-read.mjs"]
        metadata["numbered_read_sha256"] = hashlib.sha256(extension).hexdigest()
    cli = [*executable, "--mode", "json", "--provider", "hos", "--model", MODEL,
           "--thinking", metadata["effort"], "--append-system-prompt", "/control/role.txt",
           "--session-dir", "/state/sessions", "--tools", ",".join(metadata["tools"]),
           "--offline", "--no-approve", "--no-extensions", "--no-skills", "--no-mcp",
           "--no-context-files", "--no-prompt-templates", "--no-themes", *features, "--", PREFIX + prompt]
    with tempfile.TemporaryDirectory(prefix="hos-pi-provider-") as directory:
        socket = Path(directory) / "provider.sock"
        with provider(socket, metadata) as records, (trial / "native.jsonl").open("xb") as log, \
                (trial / "native.stderr").open("xb") as stderr:
            started = time.monotonic()
            utc_begin = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
            try:
                status = sp.run(sandbox(trial, cli, args.pi_package, socket, REPAIR.get(task, (None,))[0]),
                                stdin=sp.DEVNULL, stdout=log, stderr=stderr, timeout=420).returncode
            except sp.TimeoutExpired:
                status = "timeout"
            elapsed = time.monotonic() - started
    rows = list(json_lines((trial / "native.jsonl").read_bytes().splitlines()))
    messages = [row["message"] for row in rows if row.get("type") == "message_end"
                and row.get("message", {}).get("role") == "assistant"]
    answer = [part["text"] for msg in messages for part in msg.get("content", []) if part.get("type") == "text"]
    errors = [msg.get("errorMessage") or msg.get("stopReason") for msg in messages
              if msg.get("errorMessage") or msg.get("stopReason") in ("error", "aborted")]
    if errors and status == 0:
        status = "native_error"
    sessions = sorted((trial / "state/sessions").rglob("*.jsonl"))
    session_ids = set()
    for path in sessions:
        line = path.read_bytes().splitlines()[0]
        if (header := json.loads(line)).get("type") == "session" and isinstance(header.get("id"), str):
            session_ids.add(header["id"])
    git = library["git"]
    source = trial / "source"
    (trial / "answer.txt").write_text("\n".join(answer))
    (trial / "diff.patch").write_text(git(source, "diff", "--no-ext-diff", "HEAD"))
    usage, journal = measured_usage(records), library["journal"](utc_begin)
    if "cached_tokens" in usage and journal.get("completed_requests") == usage["provider_requests"]:
        usage["cache_matches_native_journal"] = usage["cached_tokens"] == journal.get("cached_tokens")
    result = {**metadata, "arm": quant + "-mtp", "harness": "Pi", "pi_version": PI_VERSION, "backend_build": BUILD,
              "native_sessions": len(session_ids), "session_ids": sorted(session_ids), "exit_status": status,
              "wall_seconds": round(elapsed, 2), "text_events": len(answer),
              "tool_events": sum(row.get("type") == "tool_execution_end" for row in rows),
              "error_events": len(errors), "git_status": git(source, "status", "--short"),
              "native_provider_usage": usage, "native_journal": journal}
    dump(trial / "requests.json", records)
    dump(trial / "result.json", result)
    print(json.dumps({key: result[key] for key in ("arm", "task", "exit_status", "wall_seconds",
                                                  "error_events", "native_provider_usage")}), flush=True)


def run_arm(args, library, quant):
    hos = runpy.run_path(str(REPO / "scripts/hos"))
    replay = runpy.run_path(str(REPO / "docs/bench/gufo-stall-replay.py"))
    hos["require_exclusive_experiment_fds"]("Pi finalist benchmark")
    hos["assert_off"]("npu")
    require(not any(hos["shared_active"](key) for key in ("gpu", "npu")), "a shared accelerator is still active")
    model_path = hos["model_roots"](hos["host_env"]())[0]["gufo"].resolve()
    rel = replay["MODEL"].replace("Q4", quant.upper())
    for shard in (rel, rel.replace("00001-of", "00002-of")):
        require((model_path / shard).is_file() and not (model_path / shard).is_symlink(), "missing frozen model shard")
    out = args.out / (quant + "-mtp")
    out.mkdir(mode=0o700)
    floor = max(16, hos["mem_floor_gib"](hos["host_env"]()))
    profile = replay["profile"](model_path, IMAGE, "watchdog", out / "cache", floor)
    profile.update(GUFO_MODEL_REL=rel, HOS_GPU_QUANTIZATION=quant, HOS_GPU_CONTEXT=str(CONTEXT),
                   HOS_GPU_THINK="auto", GUFO_SPECULATIVE="mtp", HOS_GPU_CACHE_RAM_GIB="0",
                   HOS_GPU_CACHE_DISK_GIB="0", HOS_GPU_STALL_TIMEOUT_MS="0")
    hos["check_memory"]("gpu", profile)
    container = "hos-pi-" + quant + "-" + os.urandom(3).hex()
    with replay["managed"](hos, out, (REPO / "scripts/gpu-server").read_text(), profile, container) as epoch:
        expected = library["assert_reserved"](library["load_hos"](REPO), quant + "-mtp")
        require(expected == BUILD, f"unmatched Gufo build: {expected}")
        cmd = json.loads(sp.check_output(["/usr/bin/podman", "inspect", "--format", "{{json .Config.Cmd}}",
                                         container], timeout=10, text=True))
        for flag, value in (("--speculative", "mtp"), ("--cache-ram-bytes", "off"), ("--think", "auto")):
            require(flag in cmd and cmd[cmd.index(flag) + 1] == value, f"unmatched runtime flag {flag}")
        require(not {"--cache-disk", "--mmproj", "--stall-timeout-ms"}.intersection(cmd),
                "unexpected retained cache, vision or native watchdog override")
        tasks = [record for record in library["TASKS"] if args.tasks is None or record[0] in args.tasks]
        dump(out / "manifest.json", {"invocation": epoch, "image": IMAGE, "build": BUILD, "tasks": [t[0] for t in tasks],
                                     "task_order": "same frozen order on both Pi arms", "hardware": "HOS GPU lease"})
        for task, role, prompt in tasks:
            require(hos["mem_available_gib"]() >= floor and replay["service"]()["InvocationID"] == epoch,
                    "memory floor or managed service identity changed")
            run_trial(args, library, out / task, quant, task, role, prompt)
        require(replay["service"]()["InvocationID"] == epoch, "managed service changed before teardown")
    require((out / "released").is_file(), "owned model was not released")


def score_repairs(args, library):
    for path in sorted(args.out.glob("*/I*/result.json")):
        trial, record = path.parent, json.loads(path.read_text())
        score = trial / "acceptance.json"
        if score.exists():
            continue
        target, test = REPAIR[record["task"]]
        source, git = trial / "source", library["git"]
        changed = git(source, "diff", "--name-only", "HEAD").splitlines()
        untracked = git(source, "ls-files", "--others", "--exclude-standard").splitlines()
        scope = changed == [target] and not untracked
        completed = record["exit_status"] == 0 and record["native_sessions"] == 1
        with (trial / "acceptance-test.log").open("xb") as log:
            try:
                tested = sp.run(sandbox(trial, ["/usr/bin/python3", "-m", "pytest", "-q", test]),
                                stdout=log, stderr=sp.STDOUT, stdin=sp.DEVNULL, timeout=100).returncode
            except sp.TimeoutExpired:
                tested = "timeout"
        result = {"scope_preserved": scope, "native_completed": completed, "test_exit_status": tested,
                  "accepted": scope and completed and tested == 0}
        dump(score, result)
        print(path.relative_to(args.out), json.dumps(result), flush=True)


def preflight(args, library):
    executable = pi_command(args.pi_package)
    with tempfile.TemporaryDirectory(prefix="hos-pi-finalist-preflight-") as directory:
        root = Path(directory)
        for task, role, prompt in library["TASKS"]:
            trial = root / task
            metadata = prepare(library, trial, task, role, prompt)
            cmd = sandbox(trial, [*executable, "--offline", "--list-models", MODEL], args.pi_package)
            models = sp.check_output(cmd, timeout=15, text=True)
            require(MODEL in models and str(metadata["output_limit"] // 1000) in models,
                    "pinned CLI did not load the frozen model settings")
            allowed = sandbox(trial, ["/control/shell", "-c", "git rev-parse HEAD"], args.pi_package)
            require(len(sp.check_output(allowed, timeout=10).strip()) == 40, "frozen read tool command failed")
            denied = sandbox(trial, ["/control/shell", "-c", "git stash"], args.pi_package)
            require(sp.run(denied, stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=10).returncode != 0,
                    "frozen shell policy allowed git stash")
            if task in REPAIR:
                target = REPAIR[task][0]
                cmd = sandbox(trial, ["/usr/bin/python3", "-c",
                              "from pathlib import Path; p=Path(__import__('sys').argv[1]); p.write_bytes(p.read_bytes())",
                              target], args.pi_package, target=target)
                sp.run(cmd, check=True, timeout=10)
            print(task, role, metadata["effort"], metadata["output_limit"], "isolated preflight passed", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-only", action="store_true")
    mode.add_argument("--quant", choices=("q4", "q8", "both"))
    mode.add_argument("--score-repairs", action="store_true")
    parser.add_argument("--frozen", type=Path, default=FROZEN)
    parser.add_argument("--pi-package", type=Path, required=True)
    parser.add_argument("--numbered-read-extension", type=Path,
                        help="absolute path to the reviewed HOS extension for a separate remediation trial")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--tasks", type=lambda value: value.split(","))
    args = parser.parse_args()
    args.frozen, args.pi_package = (value.resolve(strict=True) for value in (args.frozen, args.pi_package))
    extension = args.numbered_read_extension
    if extension is not None and (not extension.is_absolute() or extension.resolve() != extension or not extension.is_file()):
        parser.error("--numbered-read-extension requires an absolute regular file")
    library = fixture_lib(args.frozen)
    if args.check_only:
        preflight(args, library)
        return
    if args.out is None or not args.out.is_absolute():
        parser.error("--out must be an absolute private evidence directory")
    args.out = args.out.resolve()
    if args.score_repairs:
        score_repairs(args, library)
        return
    available = {record[0] for record in library["TASKS"]}
    if args.tasks is not None and (len(args.tasks) != len(set(args.tasks)) or not set(args.tasks) <= available):
        parser.error("--tasks must list unique frozen task IDs")
    if not args.out.exists():
        args.out.mkdir(mode=0o700)
    require(args.out.stat().st_uid == os.getuid() and args.out.stat().st_mode & 0o077 == 0,
            "evidence directory must be private and user-owned")
    replay = runpy.run_path(str(REPO / "docs/bench/gufo-stall-replay.py"))
    signal.signal(signal.SIGTERM, replay["interrupt"])
    signal.signal(signal.SIGHUP, replay["interrupt"])
    for quant in (("q4", "q8") if args.quant == "both" else (args.quant,)):
        run_arm(args, library, quant)


if __name__ == "__main__":
    os.umask(0o077)
    main()
