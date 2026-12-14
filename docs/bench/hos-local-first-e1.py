#!/usr/bin/env python3
"""Run the frozen read-only E1 once via an approved installed Q8 local-first bootstrap."""

import argparse
from contextlib import ExitStack, contextmanager
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import signal
import stat
import subprocess as sp
import sys
import tempfile
import time
from types import SimpleNamespace
import uuid
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
BENCH = Path(__file__).resolve().parent
REVISION = "6c963dfdf7b16cec1f5dce28b493d7ccbdd7d353"
PROMPT = "9c27aacc902e93917a8627ee0de7a16e0eb235acaad0bbcdc9d148fe36ec2f30"
LOCAL = "local-qwen4"
GUFO_IMAGE = ('ghcr.io/gufo-org/toolboxes/gufo-runtime@sha256:'
              'd7dd91fb093320dd655deaf8bf8a6c58ae38e383aaf5272c774ccf6a6a0a15c3')
ASSETS = ("hos", "hos-activate", "hos-supervisor", "hos-gateway", "hos-mcp", "gpu-server")


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def command(argv, env, cwd, timeout=15):
    result = sp.run(argv, env=env, cwd=cwd, capture_output=True, timeout=timeout)
    require(result.returncode == 0, f"{Path(argv[0]).name} {argv[1]} exited {result.returncode}")
    return result.stdout


def frozen_checkout(path):
    require(path.is_absolute() and path.resolve(strict=True) == path and (path / ".git").is_file()
            and not (path / ".git").is_symlink(), "provide a canonical linked frozen checkout")
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}

    def git(*args):
        return command(("git", "-c", "core.fsmonitor=false", *args), env, path)

    require(os.fsdecode(git("rev-parse", "--show-toplevel")).rstrip("\n") == str(path)
            and git("rev-parse", "--abbrev-ref", "HEAD") == b"HEAD\n"
            and git("rev-parse", "HEAD").strip().decode() == REVISION,
            "worktree must be detached at the exact public E1 revision")
    status = git("status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching", "-z")
    require(not status, "frozen checkout contains edits, untracked or ignored data")
    for record in git("ls-files", "-t", "-z").split(b"\0"):
        if not record:
            continue
        tag, name = record.split(b" ", 1)
        excluded = name == b"PLAN.md" or name.startswith(b"docs/bench/")
        require((tag == b"S") == excluded and (not excluded or not os.path.lexists(path / os.fsdecode(name))),
                "worktree must omit only the historical PLAN and benchmark material via sparse checkout")
    return sha(git("ls-files", "--stage", "-z"))


def frozen_input(path):
    require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024, "invalid staged E1 assignment")
    raw = path.read_bytes()
    require(sha(raw) == PROMPT, "staged E1 assignment differs from the frozen prompt")
    return raw


def verify_instructions(row, worktree):
    paths = row.get("metadata", {}).get("instruction", {}).get("paths")
    require(isinstance(paths, list) and len(paths) == 1 and isinstance(paths[0], str),
            "unexpected synthetic native message")
    path = Path(paths[0])
    require(path.is_absolute() and path.is_relative_to(worktree) and path.name == "AGENTS.md"
            and path.resolve(strict=True) == path and path.is_file() and path.stat().st_size <= 65536,
            "synthetic instruction path is outside the frozen source")
    relative = path.relative_to(worktree)
    tracked = command(("git", "--literal-pathspecs", "ls-files", "-z", "--", str(relative)),
                      {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
                      worktree)
    require(tracked == os.fsencode(relative) + b"\0"
            and row.get("description") == f"Loaded {relative}"
            and row.get("text") == f"Instructions from: {path}\n" + path.read_text(),
            "synthetic instruction does not match the tracked source")


def response(snapshot, sid, worktree, prompt, read_tools):
    info, messages = snapshot["info"], snapshot["messages"]
    require(isinstance(sid, str) and re.fullmatch(r"ses_[0-9A-Za-z]{12,64}", sid)
            and info["id"] == sid and info["location"]["directory"] == str(worktree)
            and info["outcome"] == "succeeded", "OpenCode export identity or outcome differs")
    kinds = [row["type"] for row in messages]
    require(len(kinds) >= 3 and kinds[0] == "user" and kinds[-2:] == ["assistant", "idle"]
            and all(kind in {"assistant", "synthetic"} for kind in kinds[1:-1])
            and messages[-1]["outcome"] == "succeeded", "expected exactly one successful native user turn")
    observed = messages[0]["text"].encode()
    # Herdr paste can normalize the last newline to a single trailing space.
    line = prompt.removesuffix(b"\n")
    require(observed in (prompt, line, line + b" "), "native user input differs from E1")
    for result in messages[1:-1]:
        if result["type"] == "synthetic":
            verify_instructions(result, worktree)
            continue
        require(result["agent"] == "hos-local-supervisor" and result["model"]["providerID"] == "hos-gpu"
                and result["model"]["id"] == "worker" and type(result["time"].get("completed")) is int,
                "unexpected native assistant identity or incomplete response")
        for part in result["content"]:
            require(part["type"] in {"text", "reasoning"} or (part["type"] == "tool" and part["name"] in read_tools
                    and part["state"]["status"] in {"completed", "error"}), "model attempted an out-of-scope or unfinished tool")
    final = messages[-2]
    require(final["rawFinish"] == "stop" and all(part["type"] in {"reasoning", "text"} for part in final["content"]),
            "native turn did not end with a final answer")
    answer = "".join(part["text"] for part in final["content"] if part["type"] == "text")
    require(answer.strip() and len(answer.encode()) <= 131072, "native answer is empty or oversized")
    return answer.encode(), sha(observed)


def metrics_after(path, boundary):
    identity, offset = boundary
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and identity in (None, (info.st_dev, info.st_ino))
                and 0 <= info.st_size - offset <= 65536, "gateway metrics changed or exceeded the E1 window")
        stream.seek(offset)
        raw = stream.read(info.st_size - offset)
    require(not raw or raw.endswith(b"\n"), "gateway metrics contain an incomplete record")
    rows = [json.loads(row) for row in raw.splitlines()]
    require(all(isinstance(row, dict) for row in rows), "malformed body-free gateway metrics")
    return rows


def usage_summary(rows, sid, request_count):
    session_digest = sha(sid.encode())
    gpu = [row for row in rows if row.get("backend") == "gpu"]
    require(all(row.get("backend") != "npu" for row in rows), "unexpected NPU inference during E1")
    require(all(row.get("source") == "agent" and row.get("status") == 200 and
                row.get("reported_opencode_session_sha256") in (None, session_digest) for row in gpu),
            "unexpected GPU source, status or other native session during E1")
    qualified = bool(gpu) and len(gpu) == request_count and all(
        row.get("reported_opencode_session_sha256") == session_digest for row in gpu)

    def total(key, minimum=0):
        values = [row.get(key) for row in gpu]
        return sum(values) if qualified and all(type(value) is int and value >= minimum for value in values) else None

    # The gateway may report zero for counters absent from a partial usage frame.
    return {"native_requests": request_count, "local_prompt_tokens": total("prompt_tokens", 1),
            "local_generated_tokens": total("completion_tokens", 1), "cached_prompt_tokens": total("cached_tokens"),
            "reasoning_tokens": total("reasoning_tokens"),
            "gateway_session_digest_verified": qualified}


def verify_assets(installed, binaries):
    require(installed.is_absolute() and installed.resolve(strict=True) == installed and installed.is_dir(),
            "use the canonical installed HOS directory")
    for name in ASSETS:
        asset = installed / name
        require(asset.is_file() and asset.resolve(strict=True) == asset
                and asset.read_bytes() == (ROOT / "scripts" / name).read_bytes(),
                f"installed asset differs from the reviewed checkout: {name}")
    for path in binaries:
        require(path.is_absolute() and path.is_file() and os.access(path, os.X_OK), "expected an absolute executable")
        with path.open("rb") as stream:
            require(stream.read(4) == b"\x7fELF", "expected a real native executable")


def owns_worktree_lock(state, worktree, pid):
    name = hashlib.sha1(os.fsencode(worktree)).hexdigest()[:16]
    lock = (state / f"wt-{name}.lock").stat()
    ident = os.major(lock.st_dev), os.minor(lock.st_dev), lock.st_ino
    for line in Path("/proc/locks").read_text().splitlines():
        fields = line.split()
        if fields[1:5] == ["FLOCK", "ADVISORY", "WRITE", str(pid)]:
            major, minor, inode = fields[5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == ident:
                return True
    return False


def collect_usage(lane, boundary, sid, restart):
    metrics = lane.hos["METRICS"]
    try:
        log = sp.check_output(
            ["/usr/bin/journalctl", "--user", "-u", "hos-gpu.service", "--no-pager", "-o", "cat",
             "_SYSTEMD_INVOCATION_ID=" + lane.epoch], text=True, timeout=8)
    except (OSError, sp.SubprocessError):
        log = ""
    posts = set(match.groups() for match in restart["POST"].finditer(log))
    require(all(row[1] == "/v1/chat/completions" for row in posts), "unexpected native provider route during E1")
    ids = sorted({row[0] for row in posts})
    try:
        rows = metrics_after(metrics, boundary)
    except FileNotFoundError:
        rows = []
    summary = usage_summary(rows, sid, len(ids) or None)
    if ids:
        restart["request_ids"](lane.epoch, len(ids))
    return {**summary, "native_request_ids": ids, "cloud_requests": None,
            "usage_sources": ["Gufo invocation journal", "HOS GPU gateway metrics"]}


@contextmanager
def elapsed(proof, field):
    started = time.monotonic()
    try:
        yield started
    finally:
        proof[field] = round(time.monotonic() - started, 3)


def measure_turn(args, lane, worktree, prompt, env, native, terminal, core, pid, active, fixture, restart, proof):
    lane.cold(agent_slot="held")
    require(native("server", "status")["core"]["id"] == core,
            "private Herdr server changed before E1 dispatch")
    boundary = fixture.metric_boundary(lane.hos["METRICS"])
    minimum = lane.hos["mem_available_gib"]()
    proof["state"] = "native_dispatch_attempted"
    with elapsed(proof, "wall_seconds") as started:
        sent = native("send", "--if", "idle", "--", terminal, prompt.decode())
        require(sent.get("started") is True and sent.get("turn") == 0, "native E1 turn 0 did not start")
        proof["state"] = "native_turn_started"
        deadline = started + args.turn_seconds
        while time.monotonic() < deadline:
            active()
            current = native("get", terminal)
            require(current["state"] == "live" and current["pid"] == pid, "native E1 terminal changed")
            minimum = min(minimum, lane.hos["mem_available_gib"]())
            require(not lane.hos["shared_active"]("gpu"), "unexpected shared GPU registration during E1")
            try:
                running = lane.verify_running()
            except TimeoutError:
                # The ordinary gateway locks status while it cold-starts Gufo.
                # A warm invocation must stay reachable once it is attested.
                if lane.epoch is not None:
                    raise
                running = False
            if running:
                # Stock OpenCode may issue its title request beside the task.
                require(lane.status()["active"] <= 2, "unexpected ordinary GPU traffic during E1")
            if (running and fixture.marker_ready(current) and (current["status"]["state"] == "done"
                    or type(current.get("turn")) is int and current["turn"] > sent["turn"])):
                require(time.monotonic() < deadline, "native E1 did not complete before the benchmark deadline")
                break
            time.sleep(0.2)
        else:
            raise RuntimeError("native E1 did not complete before the benchmark deadline")
    sid, snapshot = fixture.native_export(str(args.opencode), worktree, env)
    (args.output / "native-export.json").write_text(json.dumps(snapshot, ensure_ascii=False))
    tools = {"read", "glob", "grep", lane.hos["HANDOVER_MCP_ACTION"]}
    answer, observed_digest = response(snapshot, sid, worktree, prompt, tools)
    require(lane.verify_running() and lane.status()["active"] == 0
            and native("server", "status")["core"]["id"] == core,
            "native E1 provider admission, drain or Herdr identity changed")
    result = collect_usage(lane, boundary, sid, restart)
    (args.output / "answer.txt").write_bytes(answer)
    return {**result, "minimum_available_gib": round(minimum, 3),
            "native_session": sid, "native_turn": sent["turn"], "native_prompt_sha256": observed_digest,
            "visible_result_sha256": sha(answer), "activation_native_session_match": True}


def run(args, worktree, prompt, proof):
    # Imported only in the explicitly approved execution mode.
    sys.path.insert(0, str(ROOT / "tests/fixtures"))
    import private_hos_managed_q8_gateway as fixture
    lane = fixture.InstalledLane(args.profile, args.profile_sha256)
    worker_policy = lane.hos["worker_harness_policy"]
    unsupported = "Historical OpenCode E1 capture requires mixed HOS policy; Pi-only supports --check-only"
    require(worker_policy(lane.settings) == "mixed", unsupported)
    # The gateway may inherit a different policy when the selected profile does not set one.
    with patch.dict(os.environ, {**lane.gateway_env, "HOS_HOST_ENV": str(lane.profile)}, clear=True):
        require(worker_policy() == "mixed", unsupported)
    restart = runpy.run_path(str(BENCH / "gufo-managed-worker-restart.py"))
    verify_assets(args.installed, (args.hc, args.opencode))
    require(os.fsencode(args.installed / "hos-gateway") in
            Path(f"/proc/{lane.gateway[1]}/cmdline").read_bytes().split(b"\0"),
            "running gateway does not use the verified installed executable")
    require(lane.hos["gpu_think"](lane.settings) == "auto" and lane.hos["gpu_cache_ram_gib"](lane.settings) == 0
            and lane.hos["gpu_step_limits"](lane.settings)["local-supervisor"] == 300
            and lane.settings.get("HOS_OPENCODE_STRICT_SCOPED_GPU", "0") == "0"
            and lane.settings.get("GUFO_IMAGE") == GUFO_IMAGE,
            "expected stock supervisor reasoning and strict-scoped tools disabled, with checkpoints off and the pinned Gufo image")
    lane.cold()
    holders = sp.run(["/usr/bin/fuser", "/dev/kfd"], capture_output=True, timeout=5)
    require(holders.returncode == 1 and not (holders.stdout or holders.stderr), "cold GPU has unknown HIP holders")
    args.output.mkdir(mode=0o700, exist_ok=False)
    proof["state"] = "preparing_private_runtime"
    env = fixture.private_environment(args.output, args, lane)
    env["HOS_SUPERVISOR_POLICY"] = "local-first"
    config = json.loads((ROOT / "config/opencode.json").read_bytes())
    config["providers"].pop("hos-npu")
    config["policies"] = [row for row in config["policies"] if row["resource"] != "hos-npu"]
    for path in (Path(env["XDG_CONFIG_HOME"]) / "opencode/opencode.json",
                 Path(env["HOME"]) / ".config/hos/opencode-v2/opencode/opencode.json"):
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.write_text(json.dumps(config))
    project = "e1-" + uuid.uuid4().hex[:16]
    activation = args.installed / "hos-activate"
    envelope = ["--project", project]
    launcher = runpy.run_path(str(activation))

    def native(*argv):
        return json.loads(command((args.hc, "--json", *argv), env, worktree))

    def controller(*argv):
        return json.loads(command((args.installed / "hos-supervisor", *envelope, *argv), env, worktree))

    require(command((args.opencode, "--version"), env, worktree).strip() == b"opencode v2.5.1"
            and command((args.hc, "-V"), env, worktree).strip() == b"hc 0.1.23",
            "native E1 requires pinned Herdr 0.1.23 and OpenCode 2.5.1")
    try:
        with ExitStack() as cleanup:
            native("server", "start")
            cleanup.callback(native, "server", "stop")
            require(Path(env["HC_SOCKET"]).is_socket(), "private Herdr socket unavailable")
            core = native("server", "status")["core"]["id"]
            proof["state"] = "bootstrap_attempted"
            with elapsed(proof, "startup_seconds"):
                attempt = json.loads(command((activation, *envelope, "bootstrap", "--request-id", args.request_id,
                    "--generation", "0", "--local-holder", LOCAL, "--worktree", worktree, "--revision", REVISION,
                    "--backend", "gpu", "--profile", "q8", "--approve", "--wait", "60"), env, worktree, timeout=140))
            expected = {"trigger": "bootstrap", "state": "active", "generation": 1, "local_holder": LOCAL,
                        "worktree": str(worktree), "revision": REVISION, "backend": "gpu", "profile": "q8"}
            require(all(attempt.get(key) == value for key, value in expected.items()), "native E1 bootstrap did not commit G1")
            terminal = attempt["terminal"]
            proof.update(state="native_bootstrap_active", holder_generation=1, native_terminal=terminal,
                         native_core=core, activation_id=attempt["id"])
            row = native("get", terminal)
            pid = row["pid"]
            birth = lane.hos["proc_start"](pid, live=True)
            require(row["cwd"] == str(worktree) and row["labels"].get("hos-activation") == attempt["id"]
                    and fixture.marker_ready(row) and row["status"]["state"] == "idle" and birth
                    and launcher["owns_agent_slot"](SimpleNamespace(STATE=lane.hos["STATE"]), "gpu", pid)
                    and owns_worktree_lock(lane.hos["STATE"], worktree, pid),
                    "approved E1 terminal readiness or agent lease is missing")

            def active():
                require(lane.hos["proc_start"](pid, live=True) == birth, "native supervisor process changed")
                require(controller("check", "--holder", LOCAL, "--generation", "1") ==
                        {"managed": True, "ok": True, "holder": LOCAL, "generation": 1, "state": "active"},
                        "native E1 no longer matches controller ownership")

            active()
            outcome = measure_turn(args, lane, worktree, prompt, env, native, terminal, core, pid,
                                   active, fixture, restart, proof)
            proof.update(outcome, state="native_answer_exported")
            active()
            native("keys", terminal, "ctrl+x", "q")
            for _ in range(60):
                finish = native("get", terminal)
                if finish["state"] == "finished":
                    break
                time.sleep(0.15)
            require(finish.get("reason") == "exited" and type(finish.get("exit_code")) is int
                    and finish["exit_code"] == 0, "private E1 terminal did not exit normally")
    finally:
        lane.close()
    worktree_lock = "wt-" + hashlib.sha1(os.fsencode(worktree)).hexdigest()[:16]
    require(lane.hos["lease_status"](worktree_lock) == "free", "native E1 checkout lease did not release")
    return {"profile_sha256": lane.digest,
            "gpu_invocation": lane.epoch, "gateway_invocation": lane.gateway[0],
            "normal_idle_cleanup_verified": True}


def save_receipt(output, proof):
    with tempfile.TemporaryDirectory(dir=output, prefix=".receipt-") as directory:
        temporary = Path(directory) / "receipt.json"
        temporary.write_text(json.dumps(proof, indent=2) + "\n")
        temporary.replace(output / "receipt.json")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check-only", action="store_true", help="verify frozen input and checkout without a gateway or model")
    mode.add_argument("--approved-managed-window", action="store_true", help="run only inside the separately approved ordinary Q8 window")
    for name in ("worktree", "assignment"):
        parser.add_argument("--" + name, required=True, type=Path)
    for name in ("profile", "installed", "hc", "opencode", "output"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--profile-sha256")
    parser.add_argument("--request-id")
    parser.add_argument("--turn-seconds", type=int, default=600)
    args = parser.parse_args(argv)
    os.umask(0o077)

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    proof = {}

    def record_failure(error):
        # The state is assigned only after this invocation creates the private output.
        if "state" in proof and args.approved_managed_window:
            proof.update(state="failed", last_stage=proof["state"], error_type=type(error).__name__)
            try:
                save_receipt(args.output, proof)
            except OSError:
                print("could not write the private E1 failure receipt", file=sys.stderr)

    try:
        baseline = frozen_checkout(args.worktree)
        prompt = frozen_input(args.assignment)
        require(not args.assignment.resolve().is_relative_to(args.worktree), "stage the input outside the measured checkout")
        proof = {"source_revision": REVISION, "prompt_sha256": PROMPT, "source_index_sha256": baseline}
        if args.approved_managed_window:
            require(all(path is not None and path.is_absolute()
                        for path in (args.profile, args.installed, args.hc, args.opencode, args.output))
                    and not args.output.resolve().is_relative_to(args.worktree)
                    and re.fullmatch(r"[a-f0-9]{64}", args.profile_sha256 or "")
                    and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", args.request_id or "")
                    and 20 <= args.turn_seconds <= 600, "use exact runtime paths, profile digest and approved request ID")
            proof.update(startup_seconds=None, wall_seconds=None, native_requests=None, local_prompt_tokens=None,
                         local_generated_tokens=None, cached_prompt_tokens=None, reasoning_tokens=None,
                         cloud_requests=None)
            proof.update(run(args, args.worktree, prompt, proof))
            require(frozen_checkout(args.worktree) == baseline, "frozen checkout changed during E1")
            proof.update(checkout_unchanged=True, state="ready_for_blind_grading")
            save_receipt(args.output, proof)
        else:
            if any(path is not None for path in (args.installed, args.hc, args.opencode)):
                require(all(path is not None for path in (args.installed, args.hc, args.opencode)),
                        "static runtime check requires all three installed HOS, Herdr and OpenCode paths")
                verify_assets(args.installed, (args.hc, args.opencode))
                proof["installed_assets_match"] = True
            if args.profile is not None or args.profile_sha256 is not None:
                require(args.profile is not None and args.profile.is_absolute()
                        and sha(args.profile.read_bytes()) == args.profile_sha256, "approved profile digest differs")
                proof["profile_sha256"] = args.profile_sha256
            proof["state"] = "frozen_inputs_verified"
        print(json.dumps(proof, indent=2))
    except KeyboardInterrupt as error:
        record_failure(error)
        return 130
    except (OSError, ValueError, RuntimeError, TypeError, IndexError, KeyError, http.client.HTTPException, sp.SubprocessError) as error:
        record_failure(error)
        print(f"local-first E1 refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
