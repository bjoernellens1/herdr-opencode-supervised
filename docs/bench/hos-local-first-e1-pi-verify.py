#!/usr/bin/env python3
"""Verify an offline frozen E1 Pi capture and print its usage receipt.

The private capture contains window.json, activation.json, ready.json,
answer.txt, gateway.jsonl, gufo.jsonl and the launcher-relative transcript.
A private physical container capture replaces the systemd invocation with
the full Podman identity and the digest of its separate host-owned.json.
One optional delegated capture in children/<action ID>/ adds request.json,
action.json, custody.json and transcript.jsonl. The window seals both ends
of each append-only file with byte count and SHA-256. gufo.jsonl contains
the native journal slice for the attested GPU invocation or container.
This verifier checks evidence consistency. Live capture and independent
task grading are separate operations.
"""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import stat


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FROZEN = runpy.run_path(str(HERE / "hos-local-first-e1.py"))
UUID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-7[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")
IDENTITY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
HEX32 = re.compile(r"[a-f0-9]{32}")
SHA256 = re.compile(r"[a-f0-9]{64}")
TERMINAL = re.compile(r"t[0-9a-z]+")
POST = re.compile(r"\brequest=(r[1-9][0-9]{0,11}) event=received method=POST path=(\S+) body_bytes=([0-9]+)\b")
REQUEST_ID = re.compile(r"r[1-9][0-9]{0,11}")
CONTAINER_NAME = re.compile(r"hos-gufo-native-chain-[a-f0-9]{12}")
CONTAINER_POST = re.compile(r"\brequest=(r[1-9][0-9]{0,11}) event=(received|completed) method=POST path=(\S+)([^\n]*)")
GUFO_JOURNAL_SINKS = {("stdout", "gpu-server"), ("journal", "hos-gufo")}
METRIC = "reported_pi_session_sha256"
MODEL = ("hos", "hos-qwen4")
WORKER_LEAD = ("Execute the bounded task below; return a short evidence report. "
               "Do not launch GPU/NPU jobs or background processes (accelerators are hidden from your shell).\n\n")


def require(ok, detail):
    if not ok:
        raise ValueError(detail)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def integer(value, minimum=0):
    return type(value) is int and value >= minimum


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def private_read(path, limit):
    directory = path.parent
    require(directory.resolve(strict=True) == directory, "noncanonical evidence directory")
    owner = directory.lstat()
    require(stat.S_ISDIR(owner.st_mode) and owner.st_uid == os.getuid() and stat.S_IMODE(owner.st_mode) == 0o700,
            "capture directory must be privately owned")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid() and before.st_nlink == 1
                and not before.st_mode & 0o077 and before.st_size <= limit, "unsafe or oversized capture file")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        named = path.lstat()
        require(os.path.samestat(before, named) and len(raw) == before.st_size == named.st_size == after.st_size
                and before.st_mtime_ns == named.st_mtime_ns == after.st_mtime_ns
                and before.st_ctime_ns == named.st_ctime_ns == after.st_ctime_ns,
                "capture file changed during verification")
    return raw


def object_json(raw):
    def unique(pairs):
        row = dict(pairs)
        require(len(row) == len(pairs), "duplicate evidence property")
        return row

    def invalid(_value):
        raise ValueError("nonfinite JSON value")

    result = json.loads(raw, object_pairs_hook=unique, parse_constant=invalid)
    require(isinstance(result, dict), "expected an evidence object")
    return result


def jsonl(raw):
    require(not raw or raw.endswith(b"\n"), "capture has a partial JSONL record")
    return [object_json(line) for line in raw.split(b"\n")[:-1]]


def identity(row, expected, detail):
    require(all(row.get(key) == value and type(row[key]) is type(value) for key, value in expected.items()), detail)


def prefix(boundary, raw):
    count = boundary.get("bytes")
    require(boundary.keys() == {"bytes", "sha256"} and integer(count) and count <= len(raw)
            and (count == 0 or raw[count - 1:count] == b"\n") and sha(raw[:count]) == boundary["sha256"],
            "append-only evidence boundary differs")
    return count


def sealed_window(boundaries, raw):
    require(boundaries.keys() == {"before", "after"} and prefix(boundaries["after"], raw) == len(raw),
            "capture endpoint differs from the sealed bytes")
    return raw[prefix(boundaries["before"], raw):]


def text_parts(parts):
    require(isinstance(parts, list) and all(isinstance(part, dict) for part in parts), "invalid Pi message content")
    text = [part.get("text") for part in parts if part.get("type") == "text"]
    require(all(isinstance(value, str) for value in text), "invalid Pi text part")
    return "".join(text)


def transcript(raw, session, prompts, tools, *, effort=None):
    rows = jsonl(raw)
    require(matches(UUID, session) and rows, "missing canonical Pi session")
    identity(rows[0], {"type": "session", "version": 3, "id": session, "cwd": "/work"}, "wrong Pi session header")
    require("parentSession" not in rows[0], "E1 requires a fresh native Pi session")
    parent, seen, pending, calls = None, set(), {}, {}
    user, system, model, thinking, stopped = False, False, False, False, False
    answer, requests, visible = "", 0, []
    for row in rows[1:]:
        require(not stopped and row.get("parentId") == parent and row["id"] not in seen
                and isinstance(row["id"], str) and re.fullmatch(r"[a-f0-9]{8}", row["id"]),
                "nonlinear Pi transcript or record after final answer")
        parent = row["id"]
        seen.add(parent)
        if row["type"] == "model_change":
            require(not user and not model and (row["provider"], row["modelId"]) == MODEL, "unexpected Pi model")
            model = True
            continue
        if row["type"] == "thinking_level_change":
            require(not user and not thinking and row["thinkingLevel"] in ("off", "low", "medium", "high", "xhigh")
                    and (effort is None or row["thinkingLevel"] == effort), "unexpected Pi reasoning mode")
            thinking = True
            continue
        require(row["type"] == "message", "unapproved Pi native record")
        message = row["message"]
        role = message["role"]
        if role == "system":
            require(not system and not user, "unexpected native system record")
            system = True
            continue
        parts = message["content"]
        text = text_parts(parts)
        if role == "user":
            require(not user and model and thinking and all(part["type"] == "text" for part in parts)
                    and text.encode() in prompts, "Pi did not receive exactly one frozen E1 task")
            user = True
        elif role == "assistant":
            require(user and not pending and (message["provider"], message["model"]) == MODEL
                    and message["api"] == "openai-completions" and not message.get("errorMessage"),
                    "unmatched or failed native Pi assistant message")
            require(all(part["type"] in ("text", "thinking", "toolCall") for part in parts), "unexpected assistant content")
            requests += 1
            visible.append(text)
            for part in (entry for entry in parts if entry["type"] == "toolCall"):
                require(part["name"] in tools and part["id"] not in calls and isinstance(part["arguments"], dict),
                        "E1 attempted an out-of-scope Pi tool")
                pending[part["id"]] = part["name"]
                calls[part["id"]] = {"name": part["name"], "arguments": part["arguments"]}
            if pending:
                require(message["stopReason"] == "toolUse", "incomplete native tool call")
            else:
                require(message["stopReason"] == "stop" and text.strip(), "Pi did not produce a final answer")
                answer, stopped = text, True
        elif role == "toolResult":
            call_id = message["toolCallId"]
            require(user and pending.get(call_id) == message["toolName"] and type(message.get("isError")) is bool
                    and all(part["type"] == "text" for part in parts), "unbound Pi tool result")
            del pending[call_id]
            calls[call_id].update(text=text, error=message["isError"])
        else:
            raise ValueError("unexpected Pi message role")
    require(stopped and not pending and requests, "Pi E1 transcript has no complete turn")
    return answer.encode(), requests, list(calls.values()), "".join(visible)


def invocation_posts(raw, invocation):
    require(matches(HEX32, invocation), "invalid invocation identity")
    requests = {}
    for row in jsonl(raw):
        identity(row, {"_SYSTEMD_INVOCATION_ID": invocation, "_SYSTEMD_USER_UNIT": "hos-gpu.service"},
                 "Gufo journal contains another invocation")
        for request, route, size in POST.findall(row["MESSAGE"]):
            sink = (row.get("_TRANSPORT"), row.get("SYSLOG_IDENTIFIER"))
            require(route == "/v1/chat/completions", "unexpected Gufo POST route")
            if request not in requests:
                requests[request] = (size, {sink})
                continue
            previous_size, sinks = requests[request]
            # The unit's stdout and Podman journal mirror the same native receive event.
            require(size == previous_size and sink not in sinks and sinks | {sink} == GUFO_JOURNAL_SINKS,
                    "conflicting or repeated Gufo POST")
            sinks.add(sink)
    return set(requests)


def container_posts(raw, journal_digest, physical, receipt_raw):
    require(isinstance(physical, dict) and physical.keys() == {"container_id", "sha256"}
            and matches(SHA256, physical["container_id"]) and physical["container_id"] != "0" * 64
            and sha(receipt_raw) == physical["sha256"], "private Gufo host receipt changed")
    receipt = object_json(receipt_raw)
    require(receipt.keys() == {"version", "identity", "requests", "slot_drained", "journal_sha256"},
            "unexpected private Gufo host receipt")
    identity(receipt, {"version": 1, "slot_drained": True, "journal_sha256": journal_digest},
             "private Gufo host receipt does not seal a drained container journal")
    owner = receipt["identity"]
    fields = {"cid", "pid", "start", "cgroup", "container_name", "uid", "boot_id"}
    require(isinstance(owner, dict) and owner.keys() in (fields, fields | {"podman_config_sha256"}),
            "unexpected private Gufo host identity")
    cid = physical["container_id"]
    identity(owner, {"cid": cid}, "private Gufo container identity differs")
    require(integer(owner["pid"], 2) and matches(re.compile(r"[1-9][0-9]{0,19}"), owner["start"])
            and integer(owner["uid"], 1) and matches(HEX32, owner["boot_id"]) and owner["boot_id"] != "0" * 32
            and matches(CONTAINER_NAME, owner["container_name"])
            and ("podman_config_sha256" not in owner or matches(SHA256, owner["podman_config_sha256"])),
            "invalid private Gufo host process identity")
    cgroup = owner["cgroup"]
    container_groups = {f"libpod-{cid}.scope", f"libpod-{cid}", f"libpod-payload-{cid}"}
    require(isinstance(cgroup, str) and cgroup.startswith("/") and
            all(re.fullmatch(r"[a-zA-Z0-9_.@:-]+", part) and part not in {".", ".."} for part in cgroup[1:].split("/"))
            and bool(container_groups.intersection(cgroup[1:].split("/"))), "private Gufo process cgroup differs")

    requests = receipt["requests"]
    require(isinstance(requests, list) and 1 <= len(requests) <= 512, "invalid private Gufo host request inventory")
    expected = {}
    for row in requests:
        require(isinstance(row, dict) and row.keys() == {"request_id", "request_bytes", "request_sha256", "response_sha256"},
                "unexpected private Gufo host request")
        request = row["request_id"]
        require(matches(REQUEST_ID, request) and request not in expected and integer(row["request_bytes"], 1)
                and matches(SHA256, row["request_sha256"]) and matches(SHA256, row["response_sha256"]),
                "invalid or repeated private Gufo host request")
        expected[request] = row["request_bytes"]

    received, completed = {}, set()
    native = {"CONTAINER_ID_FULL": cid, "CONTAINER_NAME": owner["container_name"],
              "SYSLOG_IDENTIFIER": owner["container_name"], "_TRANSPORT": "journal",
              "_UID": str(owner["uid"]), "_BOOT_ID": owner["boot_id"]}
    for row in jsonl(raw):
        identity(row, native, "Gufo journal contains another private container or host")
        for request, event, route, detail in CONTAINER_POST.findall(row["MESSAGE"]):
            require(route == "/v1/chat/completions" and request in expected, "unowned private Gufo POST")
            if event == "received":
                size = re.fullmatch(r" body_bytes=([1-9][0-9]{0,11})\s*", detail)
                require(size and request not in received and int(size[1]) == expected[request],
                        "invalid or repeated private Gufo POST receive")
                received[request] = int(size[1])
            else:
                require(request in received and request not in completed and detail.startswith(" status=200 ")
                        and " outcome=completed " in f"{detail} ", "invalid or repeated private Gufo POST completion")
                completed.add(request)
    require(list(received) == list(expected) and completed == set(expected),
            "private Gufo journal does not cover the ordered host request inventory")
    return completed


def account(rows, sessions, posts):
    counts = {sha(session.encode("ascii")): count for session, count in sessions.items()}
    require(len(rows) == len(posts) == sum(counts.values()), "native model request counts do not match")
    previous = -1
    for row in rows:
        digest, timestamp = row.get(METRIC), row.get("t")
        require(row.get("backend") == "gpu" and row.get("source") == "agent" and row.get("status") == 200
                and isinstance(digest, str) and counts.get(digest, 0) > 0
                and type(timestamp) in (float, int) and math.isfinite(timestamp) and timestamp > previous,
                "duplicate, unrelated or unattributed gateway usage")
        counts[digest] -= 1
        previous = timestamp
    require(not any(counts.values()), "gateway usage did not cover every Pi session")

    def total(field, minimum=0):
        values = [row.get(field) for row in rows]
        return sum(values) if all(integer(value, minimum) for value in values) else None

    return {"native_requests": len(rows), "local_prompt_tokens": total("prompt_tokens", 1),
            "local_generated_tokens": total("completion_tokens", 1), "cached_prompt_tokens": total("cached_tokens"),
            "reasoning_tokens": total("reasoning_tokens")}


def child_session(directory, bindings, ready, core, checkout, baseline, prompt, calls):
    action_id = directory.name
    require(matches(IDENTITY, action_id) and directory.parent.name == "children", "invalid delegated action directory")
    raw = {name: private_read(directory / (name + ".json"), 131072) for name in ("request", "action", "custody")}
    require(all(bindings[name] == sha(data) for name, data in raw.items()), "delegated evidence digest changed")
    request, action, custody = (object_json(raw[name]) for name in ("request", "action", "custody"))
    child_checkout = Path(request["cwd"])
    require(child_checkout != checkout and FROZEN["frozen_checkout"](child_checkout) == baseline,
            "delegated checkout differs from the frozen source")
    require(request["task"].encode() in (prompt, prompt.removesuffix(b"\n")) and request["role"] == "explorer"
            and request["pi"].keys() == {"package", "writable_files", "resume_action_id", "session_id"}
            and Path(request["pi"]["package"]).is_absolute() and request["pi"]["writable_files"] == []
            and request["pi"]["resume_action_id"] is None and request["pi"]["session_id"] is None,
            "delegation is not one fresh, read-only frozen E1 explorer")
    holder, project, gen = ready["local_holder"], ready["project"], ready["generation"]
    identity(request, {"project": project, "holder": holder, "generation": gen, "core": core,
                       "action_id": action_id, "parent": ready["terminal"], "activation_id": ready["id"],
                       "expected_head": FROZEN["REVISION"], "mode": "shared-gpu-q8-pi"}, "delegated native scope differs")
    git_env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    for path in (checkout, child_checkout):
        common = FROZEN["command"](("git", "rev-parse", "--path-format=absolute", "--git-common-dir"), git_env, path)
        require(Path(os.fsdecode(common).strip()).resolve(strict=True) == Path(request["git_common_dir"]),
                "delegation is outside the frozen repository")
    payload = {key: request[key] for key in ("cwd", "git_common_dir", "expected_head", "name", "role", "task", "mode", "pi")}
    payload_sha = sha(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
    target = f"worktree:{core}:{sha(os.fsencode(child_checkout))}"
    reference = action["reference"]
    require(isinstance(reference, str) and reference.startswith(core + ":")
            and matches(TERMINAL, reference.split(":")[-1]) and reference.count(":") == 1
            and reference != f"{core}:{ready['terminal']}", "delegated terminal reference differs")
    identity(action, {"id": action_id, "project": project, "holder": holder, "generation": gen, "kind": "spawn",
                      "state": "applied", "target": target, "payload_sha256": payload_sha}, "spawn approval differs")
    report_id = sha(json.dumps(["hos-scoped-pi", project, action_id], separators=(",", ":")).encode())[:32]
    identity(custody, {"project": project, "action_id": action_id, "report_id": report_id, "reference": reference,
                       "target": target, "worker": request["name"], "generation": gen}, "child custody differs")
    session = custody["session"]
    tape = private_read(directory / "transcript.jsonl", 8 << 20)
    evidence = custody["evidence"]
    require(isinstance(evidence, list) and len(evidence) == 4 and type(evidence[0]) is int
            and evidence[0] == len(tape) and integer(evidence[1]) and integer(evidence[2], 1)
            and evidence[3] == sha(tape) == bindings["transcript"], "child transcript does not match committed custody")
    child_prompt = (WORKER_LEAD + request["task"]).encode()
    _, count, child_calls, visible = transcript(tape, session, (child_prompt,), {"read", "grep", "find", "ls", "bash"})
    for call in (item for item in child_calls if item["name"] == "bash"):
        arguments = call["arguments"]
        require(arguments.keys() <= {"command", "timeout"} and arguments.get("command") == "git rev-parse HEAD"
                and integer(arguments.get("timeout", 1), 1), "delegated Pi used a shell command outside E1's revision check")
    spawn, *attempts, result = calls
    expected_args = {"action_id": action_id, "role": request["role"], "name": request["name"], "task": request["task"],
                     "expected_head": request["expected_head"], "harness": "pi"}
    require(spawn["name"] == "hos_spawn" and not spawn["error"] and spawn["arguments"] in
            (expected_args, dict(expected_args, writable_files=[])) and object_json(spawn["text"]) == action,
            "supervisor did not use this exact approved Pi spawn")
    require(all(item["name"] == "hos_worker_result" and item["arguments"] == {"spawn_action_id": action_id}
                for item in [*attempts, result]) and all(item["error"] for item in attempts) and not result["error"],
            "supervisor did not consume exactly one authenticated child result")
    result = object_json(result["text"])
    header = f"Pi action {action_id}, native session {session}.\n"
    body = header + visible[-4000:].encode()[:4000 - len(header.encode())].decode(errors="ignore")
    require(result.keys() == {"provenance", "untrusted_report"} and result["untrusted_report"] == body,
            "delegated report differs from the child transcript")
    report_sha = sha(body.encode())
    identity(custody, {"report_sha256": report_sha}, "child report digest differs")
    identity(result["provenance"], {"project": project, "action_id": action_id, "report_id": report_id,
             "reference": reference, "target": target, "worker": request["name"], "generation": gen, "holder": holder,
             "report_sha256": report_sha, "payload_sha256": payload_sha, "activation": ready["id"],
             "parent": ready["terminal"]}, "delegated result provenance differs")
    require(FROZEN["frozen_checkout"](child_checkout) == baseline, "delegated checkout changed during verification")
    return session, count


def verify(capture, checkout, assignment):
    baseline, prompt = FROZEN["frozen_checkout"](checkout), FROZEN["frozen_input"](assignment)
    window = object_json(private_read(capture / "window.json", 65536))
    fields = {"version", "source_revision", "prompt_sha256", "source_index_sha256", "core",
              "activation_sha256", "ready_sha256", "transcript", "gateway", "gufo_sha256", "children"}
    require(window.keys() in (fields | {"invocation"}, fields | {"physical"}),
            "unexpected Pi E1 window contract")
    identity(window, {"version": 1, "source_revision": FROZEN["REVISION"], "prompt_sha256": FROZEN["PROMPT"],
                      "source_index_sha256": baseline}, "capture does not match the frozen E1 source and task")
    require(matches(HEX32, window["core"]), "invalid native core")
    activation = private_read(capture / "activation.json", 65536)
    ready = private_read(capture / "ready.json", 65536)
    require(sha(activation) == window["activation_sha256"] and sha(ready) == window["ready_sha256"],
            "native launch evidence changed")
    activation, ready = object_json(activation), object_json(ready)
    identity(activation, {"trigger": "bootstrap", "state": "active", "generation": 1, "backend": "gpu",
                          "profile": "q8", "worktree": str(checkout), "revision": FROZEN["REVISION"]}, "not an E1 bootstrap")
    identity(ready, {"version": 1, "harness": "pi", "id": activation["id"], "project": activation["project"],
                     "local_holder": activation["local_holder"], "generation": 1, "terminal": activation["terminal"],
                     "backend": "gpu", "profile": "q8", "provider": MODEL[0], "model": MODEL[1], "effort": "xhigh"},
             "Pi readiness and activation disagree")
    require(matches(HEX32, ready["id"]) and matches(IDENTITY, ready["project"]) and ready["project"] != "default"
            and matches(IDENTITY, ready["local_holder"]) and matches(TERMINAL, ready["terminal"])
            and isinstance(ready["extension_sha256"], str) and re.fullmatch(r"[a-f0-9]{64}", ready["extension_sha256"]),
            "invalid Pi activation identities")
    pids = []
    for key in ("launcher", "sandbox", "native"):
        pin = ready[key]
        require(pin.keys() == {"pid", "start"} and integer(pin["pid"], 2) and
                isinstance(pin["start"], str) and re.fullmatch(r"[1-9][0-9]{0,19}", pin["start"]), "invalid Pi process pin")
        pids.append(pin["pid"])
    require(len(set(pids)) == 3, "overlapping Pi process pins")
    session = ready["session_id"]
    relative = Path(ready["session_file"])
    require(matches(UUID, session) and relative.parent == Path("sessions")
            and relative.name.endswith(f"_{session}.jsonl"), "unsafe native transcript path")
    raw = private_read(capture / relative, 8 << 20)
    require(sealed_window(window["transcript"], raw) == raw, "E1 supervisor transcript was not fresh at dispatch")
    line = prompt.removesuffix(b"\n")
    answer, count, calls, _ = transcript(raw, session, (prompt, line, line + b" "),
                                       {"hos_handover", "hos_spawn", "hos_worker_result"}, effort="xhigh")
    require(answer == private_read(capture / "answer.txt", 131072), "saved E1 answer differs from native Pi text")
    sessions = {session: count}
    for handover in (call for call in calls if call["name"] == "hos_handover"):
        require(handover["arguments"] == {"verify": True}, "unverified handover call")
    operations = [call for call in calls if call["name"] != "hos_handover"]
    children = window["children"]
    require(isinstance(children, dict) and len(children) <= 1
            and (2 <= len(operations) <= 64 if children else not operations),
            "undeclared or unsupported E1 delegation")
    for action, bindings in children.items():
        require(matches(IDENTITY, action), "invalid delegated action")
        descendant, count = child_session(capture / "children" / action, bindings, ready, window["core"],
                                          checkout, baseline, prompt, operations)
        require(descendant not in sessions, "Pi session is counted more than once")
        sessions[descendant] = count
    metrics = sealed_window(window["gateway"], private_read(capture / "gateway.jsonl", 64 << 20))
    require(len(metrics) <= 512 << 10 and all(value.encode("ascii") not in metrics for value in sessions),
            "unsafe gateway usage window")
    journal = private_read(capture / "gufo.jsonl", 8 << 20)
    require(sha(journal) == window["gufo_sha256"], "Gufo journal changed")
    scope = {}
    if "physical" in window:
        physical = window["physical"]
        posts = container_posts(journal, window["gufo_sha256"], physical,
                                private_read(capture / "host-owned.json", 256 << 10))
        scope = {"physical": physical}
    else:
        posts = invocation_posts(journal, window["invocation"])
    usage = account(jsonl(metrics), sessions, posts)
    require(FROZEN["frozen_checkout"](checkout) == baseline, "frozen checkout changed during verification")
    return {"state": "verified_offline_capture", "activation_id": ready["id"], "source_revision": FROZEN["REVISION"],
            "source_index_sha256": baseline, "prompt_sha256": FROZEN["PROMPT"], "answer_sha256": sha(answer),
            "sessions": {sha(value.encode("ascii")): count for value, count in sessions.items()}, **usage, **scope}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("capture", "checkout", "assignment"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    try:
        result = verify(args.capture, args.checkout, args.assignment)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, IndexError, AttributeError, RecursionError) as error:
        parser.exit(1, f"Pi E1 verification refused: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
