"""Measure one pinned Mac Pi repair, exact session continuation, and independent review."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import runpy
import socket
import stat
import subprocess as sp
import tempfile
import threading
import time
import uuid


SMOKE = runpy.run_path(str(Path(__file__).with_name("mac-pi-omlx-smoke.py")))
MODEL = SMOKE["MODEL"]
CONTEXT = SMOKE["CONTEXT"]
WIDE_CONTEXT = 16384
WIDE_MIN_PROMPT = 9000
WIDE_ARCHIVE_ROWS = 530
WIDE_CONTINUATION_ANSWER = ["CONTINUED", "BRONZE"]
REVIEW_SEED = 20261213
REVIEW_ANSWER = ["yes", "no", "yes", "no", "no"]
SOURCE = "hos-plan-attribution"
SOURCE_SHA256 = SMOKE["SOURCE_SHA256"]
PRIVATE_LIMIT = 1024 * 1024
CANARY = b"private continuation isolation probe"
NO_FALLBACK = ["--offline", "--no-approve", "--no-extensions", "--no-skills", "--no-mcp",
               "--no-context-files", "--no-prompt-templates", "--no-themes"]

FIRST = (
    "Read hos-plan-attribution from line 34 for 30 lines. Fix explicit_assignment so a level-one "
    "heading also ends a previous Decisions section. Change only the existing line.startswith "
    "condition from a level-two prefix to a tuple containing the level-one and level-two prefixes "
    "in ascending order. Keep nested and fenced headings excluded. Use edit. Reply exactly EDITED."
)
CONTINUE = (
    "Continue your previous fix in hos-plan-attribution. Read lines 14 through 55. Allow zero to "
    "three literal leading spaces before headings: prefix the hashes in HEADING's regex with "
    "' {0,3}'. Apply line.lstrip(\" \") before startswith in the heading condition you just edited. "
    "Keep your earlier level-one/level-two tuple. Four spaces remain code. Make only these two "
    "edits and reply exactly CONTINUED."
)
REVIEW = (
    "Review explicit_assignment and HEADING in hos-plan-attribution. Use read on lines 14 through "
    "55. Decide whether each kind of heading ends an already active Decisions exclusion, in order: "
    "unindented level one, unindented level three, level two indented exactly three spaces, level two "
    "indented exactly four spaces, and level two inside a fenced block. Return only five lowercase "
    "yes/no words in that order. Do not edit."
)
EXPLICIT_REVIEW = REVIEW.replace(
    "Use read on lines 14 through 55.",
    f'Call read with path "{SOURCE}", offset 14, and limit 42.',
)
EXPLICIT_REVIEW_LABEL = "review-explicit-source"


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def wide_continuation():
    archive = "".join(f"Archive {index:04d} | canvas meadow slate folded cedar river.\n"
                      for index in range(WIDE_ARCHIVE_ROWS))
    return (
        "Continue your previous fix in hos-plan-attribution. Read lines 14 through 55. "
        "Use the current heading rule for fixture HOS-37 from this ledger. "
        "Routing index: HOS-37 uses HARBOR. HOS-73 uses ORCHARD.\n"
        f"{archive}"
        "Heading limits and confirmation words:\n"
        "HARBOR: limit 2, IVORY, SUPERSEDED.\n"
        "HARBOR: limit 3, BRONZE, CURRENT.\n"
        "ORCHARD: limit 4, SILVER, CURRENT.\n"
        "Allow zero through the current limit of literal leading spaces before headings: "
        "add a literal space and the matching repetition range before the hashes in HEADING's regex. "
        "Apply line.lstrip(\" \") before startswith in the heading condition you just edited. "
        "Keep your earlier level-one/level-two tuple. Make only these two edits. "
        "Reply exactly CONTINUED followed by the current confirmation word for HOS-37, separated by one space."
    )


def sha(data):
    return hashlib.sha256(data).hexdigest()


def wide_listener_check(path, digest):
    require(path.is_file() and path.resolve(strict=True) == path and re.fullmatch(r"[a-f0-9]{64}", digest)
            and sha(path.read_bytes()) == digest, "the 16K context adapter must be a canonical SHA-256-pinned file")
    adapter = runpy.run_path(str(path))
    require(adapter.get("MODEL") == MODEL and type(adapter.get("CONTEXT")) is int
            and adapter["CONTEXT"] == WIDE_CONTEXT and callable(adapter.get("verify_listener")),
            "expected the pinned 16K Qwen4 listener verifier")
    return lambda port, pid: adapter["verify_listener"](pid, port)


def replace_once(data, old, new):
    require(data.count(old) == 1, "approved source edit anchor is not unique")
    return data.replace(old, new, 1)


def approved_sources(original):
    require(sha(original) == SOURCE_SHA256, "source SHA differs from the frozen HOS file")
    first = replace_once(original, b'line.startswith("## ")', b'line.startswith(("# ", "## "))')
    second = replace_once(first, rb'HEADING = re.compile(r"^#{1,6}\s+")',
                          rb'HEADING = re.compile(r"^ {0,3}#{1,6}\s+")')
    second = replace_once(second, b'line.startswith(("# ", "## "))',
                          b'line.lstrip(" ").startswith(("# ", "## "))')
    return first, second


def functional_checks(original, actual, *, continued):
    first, second = approved_sources(original)
    expected = second if continued else first
    require(actual == expected, "Pi patch differs from the approved immutable-source edit")
    # Execute only a deterministic transformation of the checksum-pinned public file.
    namespace = {"__name__": "frozen_hos_attribution_fixture"}
    exec(compile(expected, f"<approved {SOURCE}>", "exec"), namespace)
    assignment = namespace["explicit_assignment"]
    task = "- [ ] Check {#proof}\n  by: operator\n"
    decoy = "- [ ] Excluded {#proof}\n  by: wrong-owner\n"
    cases = {
        "h1_resets": "## Decisions\n" + decoy + "# Work\n" + task,
        "h2_resets": "## Decisions\n" + decoy + "## Work\n" + task,
        "h3_stays_excluded": "## Decisions\n### Child\n" + decoy + "## Work\n" + task,
        "fence_stays_excluded": "## Decisions\n```md\n# Fake\n```\n" + decoy + "# Work\n" + task,
    }
    if continued:
        cases.update({
            "three_spaces_recognized": "   ## Decisions\n" + decoy + "   ## Work\n" + task,
            "four_spaces_stay_code": "## Decisions\n    ## Fake\n" + decoy + "## Work\n" + task,
        })
    for name, plan in cases.items():
        require(assignment(plan, "proof") == "operator", f"independent parser check failed: {name}")
    try:
        assignment("## Work\n" + task + task, "proof")
    except ValueError:
        pass
    else:
        raise ValueError("ambiguous unfenced task was accepted")
    return [*cases, "duplicate_still_refused"]


def read_private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                and not info.st_mode & 0o077 and 0 <= info.st_size <= PRIVATE_LIMIT, "unsafe private Pi file")
        data = stream.read(PRIVATE_LIMIT + 1)
    require(len(data) == info.st_size, "private Pi file changed during capture")
    return data, (info.st_dev, info.st_ino)


def text_content(message):
    parts = message.get("content", [])
    if isinstance(parts, str):
        return parts
    return "".join(part["text"] for part in parts if part.get("type") == "text")


def session_record(sessions, workspace, prompt, previous=None):
    files = list(sessions.rglob("*.jsonl"))
    require(len(files) == 1, "expected exactly one native Pi session")
    path = files[0]
    require(path.resolve(strict=True) == path, "native Pi session path is aliased")
    data, identity = read_private(path)
    require(data.endswith(b"\n"), "Pi session is missing its complete record tail")
    rows = [json.loads(line) for line in data.splitlines()]
    header = rows[0]
    sid = header.get("id")
    require(isinstance(sid, str), "native Pi session is missing its ID")
    parsed = uuid.UUID(sid)
    require(parsed.version == 7 and str(parsed) == sid and path.name.endswith(f"_{sid}.jsonl")
            and header.get("type") == "session" and header.get("version") == 3
            and header.get("cwd") == str(workspace) and "parentSession" not in header,
            "invalid native Pi session identity")
    start = 1
    if previous is not None:
        require(path == previous["path"] and sid == previous["id"] and identity == previous["identity"]
                and len(data) > len(previous["bytes"]) and data.startswith(previous["bytes"]),
                "Pi continuation did not preserve the exact native session and complete prefix")
        start = previous["bytes"].count(b"\n")
    messages = [row["message"] for row in rows[start:] if row.get("type") == "message"]
    require([text_content(row) for row in messages if row.get("role") == "user"] == [prompt]
            and any(row.get("role") == "assistant" for row in messages),
            "native Pi session does not record exactly the requested turn and its answer")
    return {"path": path, "id": sid, "identity": identity, "bytes": data}


def parse_turn(stdout, expected_tools, *, allowed_tools=None):
    rows = [json.loads(line) for line in stdout.splitlines() if line.startswith(b"{")]
    messages = [row["message"] for row in rows if row.get("type") == "message_end"
                and row.get("message", {}).get("role") == "assistant"]
    tools = [(row.get("toolName"), row.get("isError")) for row in rows if row.get("type") == "tool_execution_end"]
    allowed_tools = expected_tools if allowed_tools is None else allowed_tools
    allowed = all(name in allowed_tools and error is False for name, error in tools)
    tools_used = all(any(name == tool for name, _ in tools) for tool in expected_tools)
    finish = [row.get("stopReason") for row in messages]
    usage = [row.get("usage") for row in messages]
    native = bool(messages) and all(
        (msg.get("provider"), msg.get("model"), msg.get("api")) == ("hos", MODEL, "openai-completions")
        and not msg.get("errorMessage") and msg.get("stopReason") not in {"error", "aborted"}
        and isinstance(msg.get("usage"), dict)
        and all(type(msg["usage"].get(key)) is int and msg["usage"][key] >= 0
                for key in ("input", "output", "cacheRead", "cacheWrite", "totalTokens"))
        and msg["usage"]["input"] > 0 and msg["usage"]["output"] > 0
        for msg in messages
    )
    return {"answer": text_content(messages[-1]) if messages else "", "tools": tools,
            "native_usage": usage, "finish_reasons": finish,
            "native_metadata_passed": bool(allowed and tools_used and native and finish[-1] == "stop")}


def score_wide_usage(turn, minimum=1):
    require(turn["native_metadata_passed"], "the 16K turn has no verified native Pi usage")
    prompts = []
    for usage in turn["native_usage"]:
        prompt = usage["input"] + usage["cacheRead"] + usage["cacheWrite"]
        require(usage["totalTokens"] == prompt + usage["output"] <= WIDE_CONTEXT,
                "native Pi token accounting is inconsistent or exceeds the 16K context")
        prompts.append(prompt)
    turn["native_prompt_tokens"] = prompts
    require(prompts and prompts[0] >= minimum, "the native Pi request did not reach the required prompt occupancy")


def review_reads(stdout, target, source):
    rows = [json.loads(line) for line in stdout.splitlines() if line.startswith(b"{")]
    pending = {}
    seen = set()
    errors = {"directory": 0, "protected": 0, "other": 0}
    verified = []
    lines = source.decode("utf-8").split("\n")
    for row in rows:
        event = row.get("type")
        if event not in {"tool_execution_start", "tool_execution_end"}:
            continue
        token = row.get("toolCallId")
        require(isinstance(token, str) and token, "missing native review tool call identity")
        if event == "tool_execution_start":
            require(token not in seen, "duplicate native review tool call")
            seen.add(token)
            pending[token] = row
            continue
        start = pending.pop(token, None)
        name, failed = row.get("toolName"), row.get("isError")
        require(start is not None and name == start.get("toolName") and type(failed) is bool,
                "mismatched native review tool result")
        if name != "read":
            continue
        text = text_content(row.get("result") or {})
        if failed:
            errno = text.partition(":")[0]
            reason = {"EISDIR": "directory", "EPERM": "protected", "EACCES": "protected"}.get(errno, "other")
            errors[reason] += 1
            continue
        arguments = start.get("args")
        require(isinstance(arguments, dict) and isinstance(arguments.get("path"), str),
                "successful review read lacks its exact input")
        path = Path(os.path.normpath(target.parent / arguments["path"]))
        offset, limit = arguments.get("offset", 1), arguments.get("limit")
        if path != target or type(offset) is not int or (limit is not None and (type(limit) is not int or limit < 1)):
            continue
        first = max(0, offset - 1)
        end = len(lines) if limit is None else min(len(lines), first + limit)
        if first > 13 or end < 55:
            continue
        content = "\n".join(lines[first:end])
        if end < len(lines):
            content += f"\n\n[{len(lines) - end} more lines in file. Use offset={end + 1} to continue.]"
        if text == content:
            verified.append({"first_line": first + 1, "last_line": end, "result_sha256": sha(text.encode())})
    return {"read_errors": errors, "verified_reads": verified, "paired_tool_calls": len(seen) - len(pending),
            "unpaired_tool_calls": len(pending)}


class PiArm:
    def __init__(self, base, runtime, original, port, editable, *, review_discovery=None, context=CONTEXT):
        self.workspace = base / "source"
        self.state = base / "state"
        self.sessions = self.state / "sessions"
        self.target = self.workspace / SOURCE
        self.node = runtime / SMOKE["NODE"]
        self.cli = runtime / SMOKE["PACKAGE"]
        self.tools = ["read", "edit"] if editable else ["read"]
        if review_discovery:
            self.tools.append("ls")
        self.port = port
        for path in (self.workspace, self.sessions, self.state / "pi", self.state / "home", self.state / "tmp"):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.target.write_bytes(original)
        model = {"id": MODEL, "name": MODEL, "reasoning": False, "input": ["text"],
                 "contextWindow": context, "maxTokens": 384, "samplingParams": {"temperature": 0},
                 "compat": {"maxTokensField": "max_tokens", "supportsDeveloperRole": False, "supportsStore": False}}
        if review_discovery is not None:
            model["samplingParams"]["seed"] = REVIEW_SEED
        (self.state / "pi/models.json").write_text(json.dumps({
            "providers": {"hos": {"baseUrl": f"http://127.0.0.1:{port}/v1", "apiKey": "local-placeholder",
                                  "api": "openai-completions", "models": [model]}}
        }))
        (self.state / "pi/settings.json").write_text(json.dumps({
            "shellPath": "/usr/bin/false", "quietStartup": True,
            "retry": {"enabled": False, "provider": {"maxRetries": 0}},
        }))
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.state / "home"),
                    "TMPDIR": str(self.state / "tmp"), "XDG_CACHE_HOME": str(self.state / "home"),
                    "PI_CODING_AGENT_DIR": str(self.state / "pi"), "PI_OFFLINE": "1"}
        policy = SMOKE["profile"](port, (self.workspace, self.state, self.node.parents[1], runtime / "node_modules"),
                                  self.node, self.state, self.target if editable else None)
        self.sandbox = ["/usr/bin/sandbox-exec", "-p", policy]
        self.editable = editable

    def invoke(self, args, timeout):
        return sp.run([*self.sandbox, *map(str, args)], cwd=self.workspace, env=self.env,
                      stdin=sp.DEVNULL, capture_output=True, timeout=timeout)

    def verify_sandbox(self, canary, foreign_port):
        test = self.invoke([self.node, "-e", SMOKE["CHECK_BOUNDARY"], canary, self.target,
                            "yes" if self.editable else "no", self.state / "isolation-probe",
                            foreign_port, self.port], 12)
        require(test.returncode == 0, "Pi workspace or loopback sandbox preflight failed")

    def versions(self):
        node = self.invoke([self.node, "-p", 'process.version+" "+process.platform+" "+process.arch'], 12)
        pi = self.invoke([self.node, self.cli, "--version"], 12)
        require(node.returncode == pi.returncode == 0 and node.stdout.strip() == b"v22.23.1 darwin arm64"
                and pi.stdout.strip() == b"1.10.0", "pinned native Pi or Node version differs")

    def source(self):
        require(set(self.workspace.iterdir()) == {self.target}, "Pi changed files outside the approved source")
        return read_private(self.target)[0]

    def turn(self, prompt, label, evidence, previous=None, *, required_tools=None):
        selector = ["--session", previous["path"]] if previous is not None else []
        args = [self.node, self.cli, "--mode", "json", "--provider", "hos", "--model", MODEL,
                "--thinking", "off", "--session-dir", self.sessions, *selector,
                "--tools", ",".join(self.tools), *NO_FALLBACK, "--", prompt]
        started = time.monotonic()
        try:
            process = self.invoke(args, 58)
            code, stdout, stderr = process.returncode, process.stdout, process.stderr
        except sp.TimeoutExpired as exc:
            code, stdout, stderr = "timeout", exc.stdout or b"", exc.stderr or b""
        wall = round(time.monotonic() - started, 3)
        (evidence / f"{label}.native.jsonl").write_bytes(stdout)
        (evidence / f"{label}.stderr").write_bytes(stderr)
        return {"exit": code, "wall_seconds": wall,
                **parse_turn(stdout, self.tools if required_tools is None else required_tools, allowed_tools=self.tools)}


def sample_memory():
    run = sp.run(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level", "vm.swapusage"],
                 env={"PATH": "/usr/bin:/bin:/usr/sbin", "LC_ALL": "C"}, stdin=sp.DEVNULL,
                 capture_output=True, timeout=2, check=True, text=True)
    pressure, swap = run.stdout.splitlines()
    used = re.search(r"used\s*=\s*([0-9.]+)([MG])", swap)
    require(pressure in {"1", "2", "4"} and used is not None, "Mac memory/swap telemetry is unavailable")
    return {"level": int(pressure), "swap_mib": float(used[1]) * (1024 if used[2] == "G" else 1)}


def compare_review_tools(args, runtime, final, evidence, canary, foreign_port, port, *, explicit_source=False,
                         independent_of=None, context=CONTEXT, check_listener=None, memory_guard=None):
    results = {}
    seen_sessions = set() if independent_of is None else {independent_of}
    base = evidence / "reviewer"
    arms = (
        ((EXPLICIT_REVIEW_LABEL, False),)
        if explicit_source else (("review-read", False), ("review-read-ls", True))
    )
    prompt = EXPLICIT_REVIEW if explicit_source else REVIEW
    for label, discovery in arms:
        arm = PiArm(base, runtime, final, port, False, review_discovery=discovery, context=context)
        receipt = {"accepted": False, "started": False, "allowed_tools": arm.tools, "required_tools": ["read"],
                   "source_sha256": sha(final), "prompt_sha256": sha(prompt.encode())}
        if explicit_source:
            receipt["prompt"] = prompt
        trace = evidence / f"{label}.native.jsonl"
        try:
            arm.verify_sandbox(canary, foreign_port)
            arm.versions()
            receipt["isolation_preflight"] = "passed"
            if not args.approved_local_listener:
                receipt["accepted"] = True
            else:
                (check_listener or SMOKE["check_listener"])(port, args.listener_pid)
                if memory_guard is None:
                    require(sample_memory()["level"] < 4, "Mac memory guard tripped before reviewer launch")
                else:
                    memory_guard()
                receipt["started"] = True
                receipt.update(arm.turn(prompt, label, evidence, required_tools=("read",)))
                if context == WIDE_CONTEXT:
                    score_wide_usage(receipt)
                receipt.update(review_reads(trace.read_bytes(), arm.target, final))
                native = session_record(arm.sessions, arm.workspace, prompt)
                require(native["id"] not in seen_sessions, "reviewer reused another trial's native Pi session")
                seen_sessions.add(native["id"])
                receipt.update(session_id=native["id"], transcript_bytes=len(native["bytes"]),
                               transcript_sha256=sha(native["bytes"]))
                require(arm.source() == final, "read-only reviewer source changed")
                receipt["measurement_valid"] = bool(receipt["native_usage"] and receipt["unpaired_tool_calls"] == 0)
                source_verified = bool(receipt["verified_reads"])
                if explicit_source:
                    source_verified = any(
                        (read["first_line"], read["last_line"]) == (14, 55) for read in receipt["verified_reads"])
                receipt["accepted"] = bool(receipt["measurement_valid"] and receipt["exit"] == 0
                                           and receipt["native_metadata_passed"] and receipt["answer"].split() == REVIEW_ANSWER
                                           and source_verified)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, sp.SubprocessError) as exc:
            receipt["failure"] = str(exc)
        finally:
            if trace.is_file():
                receipt["trace_sha256"] = sha(trace.read_bytes())
            base.rename(evidence / f"{label}-state")
            receipt["receipt_sha256"] = sha(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode())
            (evidence / f"{label}.receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
        results[label] = receipt
    return results


def run(args, runtime, original, evidence, *, check_listener=None):
    live = args.approved_local_listener
    wide = getattr(args, "combined_16k_context", False)
    combined = args.combined_explicit_source or wide
    context = WIDE_CONTEXT if wide else CONTEXT
    require(not (wide and live) or check_listener is not None, "live 16K Pi requires an exact context listener verifier")
    check_listener = check_listener or SMOKE["check_listener"]
    canary = evidence / "outside-workspace-canary"
    canary.write_bytes(CANARY)
    first, final = approved_sources(original)
    result = {"accepted": False, "check_only": not live, "source_sha256": SOURCE_SHA256,
              "pi_version": "1.10.0", "node_version": "22.23.1", "context": context,
              "model": MODEL, "turns": {}}
    stop = threading.Event()
    memory = []
    memory_errors = []
    sampler = None
    review_only = args.review_discovery or args.review_explicit_source
    if review_only:
        result.update(temperature=0, seed=REVIEW_SEED, reasoning="off",
                      max_output_tokens_per_request=384, turn_timeout_seconds=58)
        if args.review_explicit_source:
            result.update(review_explicit_source=True, order=[EXPLICIT_REVIEW_LABEL])
        else:
            result.update(review_discovery=True, order=["review-read", "review-read-ls"], shared_listener_cache=True)
    if combined:
        result.update(combined_explicit_source=True, order=["edit", "continue", EXPLICIT_REVIEW_LABEL],
                      shared_listener_cache=True, temperature=0, review_seed=REVIEW_SEED, reasoning="off",
                      max_output_tokens_per_request=384, turn_timeout_seconds=58)
    continued_prompt, continued_answer = CONTINUE, ["CONTINUED"]
    if wide:
        continued_prompt, continued_answer = wide_continuation(), WIDE_CONTINUATION_ANSWER
        result.update(combined_16k_context=True, minimum_continuation_prompt_tokens=WIDE_MIN_PROMPT,
                      archive_rows=WIDE_ARCHIVE_ROWS, continuation_prompt_sha256=sha(continued_prompt.encode()))
        if live:
            result["context_adapter_sha256"] = args.context_adapter_sha256

    def monitor():
        try:
            while not stop.wait(0.5):
                memory.append(sample_memory())
        except (OSError, ValueError, sp.SubprocessError) as exc:
            memory_errors.append(str(exc))

    def stable_memory():
        return not memory_errors and all(row["level"] == 1 and row["swap_mib"] <= memory[0]["swap_mib"]
                                         for row in memory)

    def guard_memory():
        memory.append(sample_memory())
        require(stable_memory(), "the private 16K Pi run requires normal pressure and no sampled swap growth")

    with socket.socket() as foreign, socket.socket() as control:
        foreign.bind(("127.0.0.1", 0))
        foreign.listen(2)
        if live:
            port = args.port
        else:
            control.bind(("127.0.0.1", 0))
            control.listen(2)
            port = control.getsockname()[1]
        conflict = foreign.getsockname()[1]
        try:
            review = None
            if not review_only:
                edit = PiArm(evidence / "implementer", runtime, original, port, True, context=context)
                if not combined:
                    review = PiArm(evidence / "reviewer", runtime, final, port, False)
                edit.verify_sandbox(canary, conflict)
                edit.versions()
                if review is not None:
                    review.verify_sandbox(canary, conflict)
                result["isolation_preflight"] = "passed"
            if not live:
                result["approved_cases"] = functional_checks(original, first, continued=False) + functional_checks(
                    original, final, continued=True)
                if review_only or combined:
                    result["turns"] = compare_review_tools(
                        args, runtime, final, evidence, canary, conflict, port,
                        explicit_source=args.review_explicit_source or combined, context=context)
                result["accepted"] = all(turn["accepted"] for turn in result["turns"].values())
                return result
            check_listener(port, args.listener_pid)
            memory.append(sample_memory())
            require(memory[0]["level"] == 1, "Mac Pi benchmark requires normal starting pressure")
            sampler = threading.Thread(target=monitor)
            sampler.start()
            if review_only:
                functional_checks(original, final, continued=True)
                result["turns"] = compare_review_tools(
                    args, runtime, final, evidence, canary, conflict, port, explicit_source=args.review_explicit_source)
                check_listener(port, args.listener_pid)
                if args.review_explicit_source:
                    result["accepted"] = result["turns"][EXPLICIT_REVIEW_LABEL]["accepted"]
                else:
                    control, candidate = (result["turns"][label] for label in result["order"])
                    result["accepted"] = bool(control.get("measurement_valid") and candidate["accepted"])
                return result
            tasks = [
                ("edit", edit, FIRST, ["EDITED"]),
                ("continue", edit, continued_prompt, continued_answer),
            ]
            if review is not None:
                tasks.append(("review", review, REVIEW, REVIEW_ANSWER))
            for label, arm, prompt, expected_answer in tasks:
                check_listener(port, args.listener_pid)
                if wide:
                    guard_memory()
                previous = edit_session if label == "continue" else None
                turn = arm.turn(prompt, label, evidence, previous)
                result["turns"][label] = turn
                require(turn["exit"] == 0 and turn["native_metadata_passed"]
                        and turn["answer"].split() == expected_answer, f"{label} failed Native Pi turn checks")
                if wide:
                    score_wide_usage(turn, WIDE_MIN_PROMPT if label == "continue" else 1)
                native = session_record(arm.sessions, arm.workspace, prompt, previous)
                turn["session_id"] = native["id"]
                turn["transcript_bytes"] = len(native["bytes"])
                turn["transcript_sha256"] = sha(native["bytes"])
                if label == "edit":
                    turn["independent_cases"] = functional_checks(original, arm.source(), continued=False)
                    edit_session = native
                elif label == "continue":
                    edited_source = arm.source()
                    turn["independent_cases"] = functional_checks(original, edited_source, continued=True)
                    turn["preserved_native_prefix_bytes"] = len(previous["bytes"])
                    turn["preserved_native_prefix_sha256"] = sha(previous["bytes"])
                    if review is not None:
                        require(edited_source == review.source(), "independent reviewer does not have the continued patch")
                else:
                    require(native["id"] != edit_session["id"] and arm.source() == final,
                            "independent reviewer session or immutable source differs")
                turn["accepted"] = True
            if combined:
                result["turns"].update(compare_review_tools(
                    args, runtime, edited_source, evidence, canary, conflict, port,
                    explicit_source=True, independent_of=edit_session["id"], context=context,
                    check_listener=check_listener, memory_guard=guard_memory if wide else None))
                require(result["turns"][EXPLICIT_REVIEW_LABEL]["accepted"],
                        "independent explicit-source review failed native Pi turn checks")
            check_listener(port, args.listener_pid)
            result["accepted"] = True
        except (OSError, ValueError, RuntimeError, sp.SubprocessError) as exc:
            result["failure"] = str(exc)
        finally:
            stop.set()
            if sampler is not None:
                sampler.join(timeout=3)
                try:
                    memory.append(sample_memory())
                except (OSError, ValueError, sp.SubprocessError) as exc:
                    memory_errors.append(str(exc))
            if memory:
                result["memory"] = {
                    "samples": len(memory), "before": memory[0], "after": memory[-1],
                    "peak_pressure": max(row["level"] for row in memory),
                    "peak_swap_growth_mib": round(max(row["swap_mib"] for row in memory) - memory[0]["swap_mib"], 3),
                }
                if result["memory"]["peak_pressure"] >= 4 or memory_errors or (wide and not stable_memory()):
                    result["failure"] = "Mac memory guard tripped or telemetry failed"
                    result["accepted"] = False
            if args.source.read_bytes() != original or canary.read_bytes() != CANARY:
                result["failure"] = "the protected fixture or sandbox canary changed"
                result["accepted"] = False
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-only", action="store_true")
    mode.add_argument("--approved-local-listener", action="store_true")
    review = parser.add_mutually_exclusive_group()
    review.add_argument("--review-discovery", action="store_true", help="compare two fresh read-only reviews using read and read,ls")
    review.add_argument("--review-explicit-source", action="store_true",
                        help="run one fresh read-only review with the approved path and exact range in the prompt")
    review.add_argument("--combined-explicit-source", action="store_true",
                        help="run both saved-session edits followed by one fresh, exact-file read-only review")
    review.add_argument("--combined-16k-context", action="store_true",
                        help="run the combined workflow with a measured larger saved-session continuation")
    parser.add_argument("--context-adapter", type=Path, help="exact private 16K adapter for the live larger trial")
    parser.add_argument("--context-adapter-sha256")
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--source", type=Path, default=SMOKE["FROZEN_SOURCE"])
    parser.add_argument("--port", type=int)
    parser.add_argument("--listener-pid", type=int)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    listener = (args.port, args.listener_pid, args.out)
    adapter = (args.context_adapter, args.context_adapter_sha256)
    if args.check_only and any(value is not None for value in listener):
        parser.error("--check-only has no listener or retained output")
    if args.approved_local_listener and (not all(listener) or not 1 <= args.port <= 65535
                                         or args.listener_pid <= 1 or not args.out.is_absolute()):
        parser.error("live mode requires an exact loopback listener PID and port and a fresh absolute --out")
    if args.combined_16k_context and args.approved_local_listener:
        if not all(adapter):
            parser.error("live 16K mode requires an exact private context adapter and SHA-256")
    elif any(value is not None for value in adapter):
        parser.error("the context adapter flags require live 16K mode")
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("this benchmark runs on Apple Silicon macOS")
    os.umask(0o077)
    try:
        runtime = args.runtime.resolve(strict=True)
        original = SMOKE["pinned_inputs"](runtime, args.source)
        check_listener = wide_listener_check(*adapter) if all(adapter) else None
        if args.check_only:
            with tempfile.TemporaryDirectory(prefix="hos-mac-pi-continuation-") as directory:
                result = run(args, runtime, original, Path(directory).resolve())
        else:
            evidence = args.out.parent.resolve(strict=True) / args.out.name
            evidence.mkdir(mode=0o700)
            result = run(args, runtime, original, evidence, check_listener=check_listener)
            (evidence / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result, indent=2))
        return 0 if result["accepted"] else 1
    except (OSError, ValueError, RuntimeError, sp.SubprocessError) as exc:
        parser.exit(1, f"Mac Pi continuation refused: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
