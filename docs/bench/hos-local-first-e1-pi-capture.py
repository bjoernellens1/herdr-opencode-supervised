#!/usr/bin/env python3
"""Collect a strict Pi E1 turn and its one approved native explorer."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess as sp
import sys
import time
import uuid


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
FROZEN = runpy.run_path(str(HERE / "hos-local-first-e1.py"))
REVISION = FROZEN["REVISION"]
LOCAL = "local-e1"
ACTION = "e1-explore"
WORKER = "e1-explorer"
REPORT = "hos_worker_result"
ASSETS = {
    **{name: f"scripts/{name}" for name in (
        "hos", "hos-activate", "hos-supervisor", "hos-gateway", "hos-mcp", "gpu-server",
        "hos-pi-supervisor", "hos-pi-supervisor-bridge", "hos_pi_worker.py")},
    "hos-supervisor.mjs": "pi-extensions/hos-supervisor.mjs",
    "hos-numbered-read.mjs": "pi-extensions/hos-numbered-read.mjs",
    "context/managed-chat-opencode.json": "config/opencode.json",
}
GIT_ENV = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def encoded(row):
    return (json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode()


def boundary(raw):
    require(not raw or raw.endswith(b"\n"), "capture boundary splits a JSONL record")
    return {"bytes": len(raw), "sha256": sha(raw)}


def snapshot(path, limit, *, missing=False, private=True):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if missing:
            return None, b""
        raise
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid() and before.st_nlink == 1
                and (not private or not before.st_mode & 0o077) and before.st_size <= limit,
                "unsafe or oversized E1 evidence file")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        named = path.lstat()
        require(os.path.samestat(before, named) and len(raw) == before.st_size == named.st_size == after.st_size
                and before.st_mtime_ns == named.st_mtime_ns == after.st_mtime_ns
                and before.st_ctime_ns == named.st_ctime_ns == after.st_ctime_ns,
                "E1 evidence changed during capture")
    return (before.st_dev, before.st_ino), raw


def append_only(before, after):
    identity, prefix = before
    new_identity, raw = after
    require((identity is None or new_identity == identity) and raw.startswith(prefix),
            "E1 evidence did not append to the original bytes")
    return {"before": boundary(prefix), "after": boundary(raw)}


def verify_assets(installed, hc, package):
    require(installed.is_dir() and installed.resolve(strict=True) == installed,
            "provide the canonical installed HOS library")
    for name, source in ASSETS.items():
        path = installed / name
        require(path.is_file() and path.resolve(strict=True) == path and path.read_bytes() == (ROOT / source).read_bytes(),
                f"installed Pi capture asset differs: {name}")
    require(hc.is_absolute() and hc.is_file() and os.access(hc, os.X_OK)
            and FROZEN["command"]((hc, "-V"), GIT_ENV, ROOT).strip() == b"hc 0.1.23",
            "E1 needs native Herdr 0.1.23")
    require(package.is_dir() and package.resolve(strict=True) == package, "provide the canonical Pi package")
    runpy.run_path(str(installed / "hos_pi_worker.py"))["package_cli"](package)


def frozen_inputs(args):
    baseline = FROZEN["frozen_checkout"](args.worktree)
    require(args.worker != args.worktree and FROZEN["frozen_checkout"](args.worker) == baseline,
            "the read-only explorer needs a distinct, identical frozen checkout")
    common = [Path(os.fsdecode(FROZEN["command"](
        ("git", "rev-parse", "--path-format=absolute", "--git-common-dir"), GIT_ENV, checkout)).strip()).resolve(strict=True)
              for checkout in (args.worktree, args.worker)]
    require(common[0] == common[1], "the approved explorer is not a sibling in the frozen repository")
    require(not any(args.assignment.resolve(strict=True).is_relative_to(path) for path in (args.worktree, args.worker)),
            "stage the frozen prompt outside both checkouts")
    return baseline, common[0], FROZEN["frozen_input"](args.assignment)


def approved_payload(worker, common, package, prompt):
    return {"cwd": str(worker), "git_common_dir": str(common), "expected_head": REVISION,
            "name": WORKER, "role": "explorer", "task": prompt.removesuffix(b"\n").decode(),
            "mode": "shared-gpu-q8-pi", "pi": {"package": str(package), "writable_files": [],
                                               "resume_action_id": None, "session_id": None}}


def approve(controller, checkout, core, payload):
    target = f"worktree:{core}:{sha(os.fsencode(payload['cwd']))}"
    digest = sha(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
    pin = ("--holder", LOCAL, "--generation", "1")
    # Keep the measured user prompt frozen. A verified checkpoint tells the
    # supervisor how to use the one pre-approved tool action without task hints.
    checkpoint = {"repository": "herdr-opencode-supervised", "revision": REVISION,
                  "plan": {"path": "README.md", "sha256": sha((checkout / "README.md").read_bytes())},
                  "tasks": [{"id": "E1", "title": "Approved read-only E1 delegation", "state": "active",
                             "acceptance": [f"Call hos_spawn with action_id {ACTION}, role explorer, name {WORKER}, "
                                            f"expected_head {REVISION}, and harness pi. Set task to the exact user text "
                                            "omitting its final newline. Leave other optional fields unset. "
                                            f"Use hos_worker_result with spawn_action_id {ACTION} after it completes."]}],
                  "assignments": [], "pending_decisions": [], "evidence": []}
    controller("handover-save", *pin, "--expect-sequence", "0", data=encoded(checkpoint))
    controller("action-approve", ACTION, *pin, "--kind", "spawn", "--target", target, "--payload-sha256", digest)
    return {"id": ACTION, "kind": "spawn", "target": target, "payload_sha256": digest}


def final_answer(raw):
    require(raw and raw.endswith(b"\n"), "native Pi transcript is missing or incomplete")
    final = json.loads(raw.splitlines()[-1])
    message = final.get("message", {})
    require(final.get("type") == "message" and message.get("role") == "assistant"
            and message.get("stopReason") == "stop" and not message.get("errorMessage"),
            "native Pi did not finish its E1 answer")
    text = "".join(part["text"] for part in message["content"] if part["type"] == "text").encode()
    require(text.strip() and len(text) <= 131072, "native Pi E1 answer is empty or oversized")
    return text


def save(directory, relative, raw):
    path = directory / relative
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        stream.write(raw)
    return sha(raw)


def collect(args, lane, env, inputs, journal, *, physical_receipt=None):
    baseline, common, prompt = inputs
    installed, checkout = args.installed, args.worktree
    project = "e1-pi-" + uuid.uuid4().hex[:12]
    envelope = ["--project", project]

    def command(argv, *, data=None, timeout=15):
        response = sp.run(argv, env=env, cwd=checkout, input=data, capture_output=True, timeout=timeout)
        require(response.returncode == 0, f"private E1 {Path(argv[0]).name} {argv[1]} exited {response.returncode}")
        return json.loads(response.stdout)

    def native(*argv):
        return command((args.hc, "--json", *argv))

    def controller(*argv, data=None):
        return command((installed / "hos-supervisor", *envelope, *argv), data=data)

    def wait(observe, detail, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if result := observe():
                return result
            time.sleep(.10)
        raise RuntimeError(detail)

    lane.cold()
    try:
        with ExitStack() as cleanup:
            native("server", "start")
            cleanup.callback(native, "server", "stop")
            core = native("server", "status")["core"]["id"]
            require(re.fullmatch(r"[a-f0-9]{32}", core), "private native core identity is invalid")
            startup = time.monotonic()
            activation = command((installed / "hos-activate", *envelope, "bootstrap", "--request-id", args.request_id,
                                  "--generation", "0", "--local-holder", LOCAL, "--worktree", checkout,
                                  "--revision", REVISION, "--backend", "gpu", "--profile", "q8",
                                  "--approve", "--wait", "30"), timeout=55)
            startup = round(time.monotonic() - startup, 3)
            expected = {"project": project, "trigger": "bootstrap", "state": "active", "generation": 1,
                        "local_holder": LOCAL, "worktree": str(checkout), "revision": REVISION,
                        "backend": "gpu", "profile": "q8"}
            require(all(activation.get(key) == value for key, value in expected.items()),
                    f"private E1 bootstrap did not commit G1 (state={activation.get('state')})")
            terminal, attempt = activation["terminal"], activation["id"]
            require(re.fullmatch(r"t[0-9a-z]+", terminal) and re.fullmatch(r"[a-f0-9]{32}", attempt),
                    "invalid activation terminal or action ID")
            root = lane.runtime / "hos/pi-supervisors" / attempt / "session"
            ready_stamp = snapshot(root / "ready.json", 65536)
            ready = json.loads(ready_stamp[1])
            relative = Path(ready["session_file"])
            require(relative.parent == Path("sessions") and relative.name.endswith(f"_{ready['session_id']}.jsonl")
                    and (ready["id"], ready["project"], ready["generation"], ready["terminal"], ready["harness"])
                    == (attempt, project, 1, terminal, "pi"), "native E1 readiness does not bind this activation")
            tape = root / relative
            require(not os.path.lexists(tape), "the native E1 Pi session already has a transcript")
            child_payload = approved_payload(args.worker, common, args.pi_prefix, prompt)
            action_expected = {**approve(controller, checkout, core, child_payload), "project": project,
                               "holder": LOCAL, "generation": 1, "state": "applied"}
            request_expected = dict(child_payload, project=project, holder=LOCAL, generation=1, core=core,
                                    action_id=ACTION, parent=terminal, activation_id=attempt)
            initial = native("get", terminal)
            pid = initial["pid"]
            start = lane.hos["proc_start"](pid, live=True)
            require(start and initial["labels"].get("hos-activation") == attempt
                    and initial["status"] == {"app": "pi", "state": "idle"}
                    and FROZEN["owns_worktree_lock"](lane.hos["STATE"], checkout, pid),
                    "native E1 parent, role or worktree lease differs")
            metrics = lane.hos["METRICS"]
            before = snapshot(metrics, 64 << 20, missing=True, private=False)
            boundary(before[1])
            lane.cold(agent_slot="held")
            dispatched = time.monotonic()
            sent = native("send", "--if", "idle", "--", terminal, prompt.decode())
            require(sent.get("started") is True and sent.get("turn") == 0, "native E1 must start exactly one turn")

            def completed():
                row = native("get", terminal)
                require(row["state"] == "live" and row["pid"] == pid and lane.hos["proc_start"](pid, live=True) == start,
                        "native E1 supervisor exited or changed")
                idle = row["status"] == {"app": "pi", "state": "idle"} and row.get("turn") == 1
                if idle:
                    _, raw = snapshot(tape, 8 << 20, missing=True)
                    if raw.endswith(b"\n"):
                        latest = json.loads(raw.splitlines()[-1]).get("message", {})
                        require(not (latest.get("role") == "assistant" and latest.get("errorMessage")),
                                "native Pi completed the E1 turn with a provider error")
                try:
                    running = lane.verify_running()
                except TimeoutError:
                    if lane.epoch is not None:
                        raise
                    return False
                return running and idle

            wait(completed, "native Pi did not complete its E1 turn within the benchmark budget", args.turn_seconds)
            require(controller("check", "--holder", LOCAL, "--generation", "1").get("ok") is True
                    and native("server", "status")["core"]["id"] == core, "native E1 owner or core differs")
            act = controller("action-status", ACTION)
            require(all(act.get(key) == value for key, value in action_expected.items())
                    and re.fullmatch(core + r":t[0-9a-z]+", act["reference"]),
                    "the approved sibling action did not commit exactly")
            child = native("get", act["reference"].split(":")[1])
            require(child["parent"] == terminal and child["cwd"] == str(args.worker) and child["argv"][-2] == "_managed-worker"
                    and child["argv"][-1].startswith("--request=")
                    and json.loads(child["argv"][-1].removeprefix("--request=")) == request_expected,
                    "native explorer differs from the approved read-only sibling")
            wait(lambda: (native("get", child["address"]) or {}).get("state") == "finished",
                 "the exact native explorer did not finish within the benchmark budget",
                 args.turn_seconds - (time.monotonic() - dispatched))
            finished = native("get", child["address"])
            require(finished["reason"] == "exited" and finished["exit_code"] == 0, "native explorer did not exit successfully")
            wait(lambda: lane.status()["active"] == 0, "native E1 gateway did not drain within the benchmark budget",
                 args.turn_seconds - (time.monotonic() - dispatched))
            elapsed = round(time.monotonic() - dispatched, 3)
            require(controller("check", "--holder", LOCAL, "--generation", "1").get("ok") is True
                    and native("server", "status")["core"]["id"] == core, "native E1 owner or core changed during drain")
            custody = controller("pi-custody", ACTION)
            job = custody["job"]
            require(re.fullmatch(r"[a-f0-9]{32}", job) and custody["reference"] == act["reference"],
                    "explorer custody is not tied to this native action")
            sessions = Path(env["HOME"]) / ".local/state/hos/assignments/.pi" / job / "sessions"
            paths = list(sessions.glob(f"*_{custody['session']}.jsonl"))
            require(len(paths) == 1, "no unique committed explorer transcript")
            worker_tape = snapshot(paths[0], 8 << 20)[1]
            require(custody["evidence"][0] == len(worker_tape) and custody["evidence"][-1] == sha(worker_tape),
                    "explorer transcript differs from its committed custody")
            parent_tape = snapshot(tape, 8 << 20)
            after = snapshot(metrics, 64 << 20, private=False)
            require(snapshot(root / "ready.json", 65536) == ready_stamp, "native Pi readiness evidence changed")
            native("keys", terminal, "ctrl+d")
            ending = wait(lambda: (row if (row := native("get", terminal))["state"] == "finished" else None),
                          "private Pi parent did not exit", 12)
            require(ending["reason"] == "exited" and ending["exit_code"] == 0,
                    "private Pi parent did not exit normally")
    finally:
        lane.close()
    require(lane.epoch is not None and not any(lane.hos["lease_status"](
        "wt-" + hashlib.sha1(os.fsencode(path)).hexdigest()[:16]) != "free" for path in (checkout, args.worker)),
        "native scope or checkout lease did not release")
    require(frozen_inputs(args) == inputs, "one of the frozen worktrees or the prompt changed")
    native_journal = journal(lane.epoch)
    folder = Path("children") / ACTION
    worker = {name: save(args.output, folder / (name + ".json"), encoded(row))
              for name, row in (("request", request_expected), ("action", act), ("custody", custody))}
    worker["transcript"] = save(args.output, folder / "transcript.jsonl", worker_tape)
    provenance = {"invocation": lane.epoch}
    if physical_receipt is not None:
        receipt = physical_receipt()
        require(receipt["identity"]["cid"] == lane.epoch and receipt["journal_sha256"] == sha(native_journal)
                and receipt["slot_drained"] is True, "exclusive Gufo evidence does not bind the capture")
        provenance = {"physical": {"container_id": lane.epoch,
                                   "sha256": save(args.output, "host-owned.json", encoded(receipt))}}
    window = {"version": 1, "source_revision": REVISION, "prompt_sha256": sha(prompt),
              "source_index_sha256": baseline, "core": core, **provenance,
              "activation_sha256": save(args.output, "activation.json", encoded(activation)),
              "ready_sha256": save(args.output, "ready.json", ready_stamp[1]),
              "gufo_sha256": save(args.output, "gufo.jsonl", native_journal),
              "transcript": append_only((None, b""), parent_tape), "gateway": append_only(before, after),
              "children": {ACTION: worker}}
    save(args.output, relative, parent_tape[1])
    save(args.output, "gateway.jsonl", after[1])
    save(args.output, "answer.txt", final_answer(parent_tape[1]))
    save(args.output, "window.json", encoded(window))
    return {"startup_seconds": startup, "wall_seconds": elapsed, "state": "native_capture_sealed"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-only", action="store_true", required=True,
                        help="verify frozen inputs and assets without inference")
    for name in ("worktree", "worker", "assignment", "installed", "hc", "pi-prefix"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        baseline, _, prompt = frozen_inputs(args)
        verify_assets(args.installed, args.hc, args.pi_prefix)
        print(json.dumps({"state": "frozen_pi_inputs_verified", "source_revision": REVISION,
                          "source_index_sha256": baseline, "prompt_sha256": sha(prompt)}, indent=2))
    except (OSError, ValueError, RuntimeError, sp.SubprocessError) as error:
        parser.exit(1, f"Pi E1 capture refused: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
