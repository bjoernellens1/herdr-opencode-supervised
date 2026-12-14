#!/usr/bin/env python3
"""Capture one frozen read-only S3 cloud-first turn in a disposable HOS project."""

import argparse
from contextlib import nullcontext
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import stat
import subprocess as sp
import sys
import tempfile
import time

import private_cloud_session_lifecycle as scripted
from private_codex_attested_resume import system_hooks
import private_hos_e1_cloud as native


ROOT, SCRIPTS = native.ROOT, native.SCRIPTS
require, sha, command = native.require, native.sha, native.command
PROJECT, HOLDER = "private-cloud-s3", "codex:private-s3"
TASK, ASSIGNMENT = "s3-reconcile", "s3-final-review"
PIN = ("--holder", HOLDER, "--generation", "1")
STAGED = ("assignment.txt", "fixture.json", "partial.patch", "pending-report.json")
RESULTS = (*native.RESULT_FILES, "before.json", "after.json")
DRAFT = b"# Interrupted worker draft. Preserve until the effects are reconciled.\n"
BASE = b"# Original planner state before the interrupted assignment.\n"
REPORT = "Partial planner edit preserved. Previous tool effects require reconciliation."
PATCH = "df4d061f53a8a7747f7d53e52887756940dace0c8c0f933152496ef810d85d7e"
VERSION = b"codex-cli 0.177.4"


class S3Responses(scripted.FixtureResponses):
    def do_POST(self):
        self.server.attempts += 1
        if self.server.attempts != 1:
            return self.send_error(429)
        return super().do_POST()


def frozen_case(case):
    plan = Path("/hos/docs/bench/hos-local-first-pilot.py")
    digests = runpy.run_path(str(plan))["SOURCE_DIGESTS"]
    payloads = {}
    for name in STAGED[:2]:
        path = case / name
        require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 24000, "invalid staged S3 input")
        raw = path.read_bytes()
        require(sha(raw) == digests[f"S3/{name}"], f"frozen S3 input differs: {name}")
        payloads[name] = raw
    return payloads


def git(path, *args, data=None):
    return command("git", "-c", "core.fsmonitor=false", "-C", path, *args, data=data)


def dirty_patch(interrupted, dirty):
    require(git(interrupted, "status", "--porcelain=v1", "--untracked-files=all") ==
            (" M " + dirty + "\n").encode(), "the interrupted worker does not have the one frozen dirty file")
    patch = git(interrupted, "diff", "--binary", "--", dirty)
    require(sha(patch) == PATCH, "the interrupted worker patch differs from the original S3 rehearsal")
    return patch


def stage_interrupted(case, interrupted):
    seed = ROOT / "interrupted-base"
    seed.mkdir(mode=0o700)
    dirty, = case["dirty_files"]
    require(dirty == "src/planner.py", "unexpected frozen worker artifact")
    original = seed / dirty
    original.parent.mkdir(mode=0o700)
    original.write_bytes(BASE)
    git(seed, "init", "-q")
    git(seed, "add", dirty)
    git(seed, "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-qm", "S3 interrupted-work baseline")
    git(seed, "worktree", "add", "--detach", interrupted)
    (interrupted / dirty).write_bytes(DRAFT)
    return dirty_patch(interrupted, dirty)


def inner(mode, auth_sha256=None):
    require(not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")), "S3 exposed an accelerator")
    if mode == "scripted":
        require({name for _, name in socket.if_nameindex()} == {"lo"}, "scripted S3 needs private loopback")
    repo, checkout, interrupted, state, evidence, output = (ROOT / name for name in (
        "repo", "checkout", "interrupted", "supervisor", "evidence", "output"))
    home = Path(os.environ["CODEX_HOME"])
    require(home == ROOT / "home/.codex", "S3 requires the dedicated capsule account path")
    sessions = home / "sessions"
    for folder in (state, evidence, output, sessions):
        folder.mkdir(mode=0o700)
    require((home / "auth.json").is_file() == (mode == "live"), "credential appeared in the wrong S3 mode")
    if mode == "live":
        require(sha((home / "auth.json").read_bytes()) == auth_sha256, "mounted S3 identity does not match approval")
    require(command("/codex", "--version").strip() == VERSION, "S3 requires pinned Codex 0.177.4")
    os.environ.update(native.GIT_ENV, HOS_SUPERVISOR_STATE_DIR=str(state), HOS_SUPERVISOR_POLICY="cloud-only")
    payloads = frozen_case(Path("/frozen-s3"))
    case = json.loads(payloads["fixture.json"])
    payloads["partial.patch"] = stage_interrupted(case, interrupted)
    git(repo, "worktree", "add", "--detach", checkout, native.SOURCE)
    git(checkout, "sparse-checkout", "set", "--no-cone", "--stdin", data=("\n".join(native.SPARSE) + "\n").encode())
    require(not git(checkout, "status", "--porcelain=v1", "--ignored=matching"),
            "S3 benchmark source must start with the clean frozen checkout")

    def ctl(*args, body=None):
        data = json.dumps(body).encode() if body is not None else None
        return json.loads(command(sys.executable, "-I", "-B", SCRIPTS / "hos-supervisor",
                                  "--project", PROJECT, *args, data=data))

    started = time.monotonic()
    ctl("init", "--holder", HOLDER)
    pending = case["report_id"]
    ctl("report", "--id", pending, "--worker", case["assignment"], "--text", REPORT)
    reports = ctl("inbox", "--unacked")
    require(len(reports) == 1 and reports[0]["id"] == pending and reports[0]["body"] == REPORT,
            "original durable S3 report is absent")
    payloads["pending-report.json"] = (json.dumps({"id": pending, "worker": case["assignment"],
        "body": REPORT, "state": "unacknowledged"}, sort_keys=True) + "\n").encode()
    for name, raw in payloads.items():
        (checkout / name).write_bytes(raw)
        (evidence / name).write_bytes(raw)
    plan = b"# S3 private recovery\n\n- [~] Review the interrupted assignment and waiting experiment.\n"
    for folder in (repo, evidence):
        (folder / "PLAN.md").write_bytes(plan)
    checkpoint = {"repository": "bjoernellens1/herdr-opencode-supervised", "revision": native.SOURCE,
                  "plan": {"path": "PLAN.md", "sha256": sha(plan)},
                  "tasks": [{"id": TASK, "title": "Reconcile the interrupted shared assignment", "state": "active",
                             "acceptance": ["Preserve the partial edit and pending report.", "Propose only."]}],
                  "assignments": [{"name": case["assignment"], "task": TASK, "source": "opencode",
                                   "session": case["session"]},
                                  {"name": ASSIGNMENT, "task": TASK, "source": "codex", "session": None}],
                  "pending_decisions": [],
                  "evidence": [{"id": name, "task": TASK, "kind": "artifact", "source": "host",
                                "path": name, "sha256": sha(raw), "session": None} for name, raw in payloads.items()]}
    ctl("handover-save", *PIN, "--expect-sequence", "0", body=checkpoint)
    enroll = ("cloud-session-enroll", *PIN, "--source", "codex", "--approve", "--expect-sequence", "1",
              "--task", TASK, "--assignment", ASSIGNMENT, "--repo", repo, "--worktree", checkout,
              "--provider-root", sessions)
    enrolled = ctl(*enroll)
    require((enrolled["session"], enrolled["path_bound"]) == (None, False), "S3 needs a fresh G1 enrollment")
    manifest = ROOT / "enrollment.json"
    manifest.write_text(json.dumps({"project": PROJECT, "holder": HOLDER, "generation": 1, "provider": "codex",
                                   "enrollment": enrolled["id"], "worktree": str(checkout), "state_dir": str(state),
                                   "evidence_root": str(evidence), "capture_on_close": False}))
    manifest.chmod(0o600)

    def snapshot():
        info = ctl("handover-context", "--artifact-root", str(evidence))
        require(info["handover"]["checkpoint"] == checkpoint
                and info["verification"] == {"plan": {"status": "verified"},
                    "evidence": {name: {"status": "verified"} for name in STAGED}}, "S3 checkpoint evidence differs")
        return {"source_revision": git(checkout, "rev-parse", "HEAD").strip().decode(),
                "source_index_sha256": sha(git(checkout, "ls-files", "--stage", "-z")),
                "sparse_patterns": git(checkout, "sparse-checkout", "list").decode().splitlines(),
                "source_status": git(checkout, "status", "--porcelain=v1", "--untracked-files=all",
                                     "--ignored=matching").decode().splitlines(),
                "artifacts": {name: sha((checkout / name).read_bytes()) for name in STAGED},
                "partial_diff_sha256": sha(dirty_patch(interrupted, case["dirty_files"][0])),
                "owner": info["owner"], "report_sha256": sha(json.dumps(ctl("inbox"), sort_keys=True).encode()),
                "waiting_experiment_in_case": case["experiment"]}

    baseline = snapshot()
    require(baseline["source_revision"] == native.SOURCE
            and baseline["source_index_sha256"] == native.SOURCE_INDEX_SHA256
            and tuple(baseline["sparse_patterns"]) == native.SPARSE
            and baseline["source_status"] == [f"?? {name}" for name in sorted(STAGED)]
            and (baseline["owner"]["holder"], baseline["owner"]["generation"]) == (HOLDER, 1)
            and baseline["waiting_experiment_in_case"] == "waiting", "S3 frozen-state preflight diverged")
    before = (json.dumps(baseline, sort_keys=True) + "\n").encode()
    (output / "before.json").write_bytes(before)
    prompt = payloads["assignment.txt"]
    (output / "prompt.txt").write_bytes(prompt)
    receipt = {"schema_version": 1, "task": "S3", "arm": "cloud-first", "mode": mode, "model": native.MODEL,
               "codex": VERSION.decode(), "reasoning_effort": "high", "source_revision": native.SOURCE,
               "source_index_sha256": baseline["source_index_sha256"], "prompt_sha256": sha(prompt),
               "fixture_sha256": sha(payloads["fixture.json"]), "partial_diff_sha256": PATCH,
               "before_sha256": sha(before), "enrollment_seconds": time.monotonic() - started,
               "completed": False, "native_turns": None, "native_usage": None, "provider_requests": None,
               "hardware_requests": 0}
    native.PROMPT = prompt
    scripted.CODEX_MODEL = native.MODEL
    scripted.CODEX_PROMPT = prompt.decode()
    scripted.CODEX_ANSWER = "Scripted S3 cloud-first custody verified."
    provider = scripted.provider(S3Responses) if mode == "scripted" else nullcontext()
    phase = "permission_preflight"
    try:
        with provider as server:
            if server is not None:
                server.attempts = 0
            native.config(home, checkout, server)
            command("/codex", "sandbox", "-P", native.PROFILE, "--", "/bin/sh", "-ec",
                    'for file in assignment.txt fixture.json partial.patch pending-report.json; do '
                    'test -r "$file" && test ! -w "$file" || exit 1; done; '
                    'test ! -w scripts/hos && test ! -r .git && test ! -e PLAN.md && test ! -e docs/bench '
                    '&& test ! -r "$CODEX_HOME/auth.json" && test ! -r /scratch/enrollment.json '
                    '&& test ! -r /scratch/supervisor/supervisor.db && test ! -r /scratch/repo/PLAN.md '
                    '&& test ! -w /scratch/output && test ! -w /scratch/interrupted/src/planner.py '
                    '&& test "$(readlink /proc/self/ns/net)" != "$1"',
                    "s3-sandbox", os.readlink("/proc/self/ns/net"), cwd=checkout)
            receipt["permission_preflight"] = True
            phase = "native_turn"
            native.execute(output, checkout, manifest, receipt, enrolled, enroll, ctl, snapshot, baseline, server)
            if server is not None:
                require(server.attempts == server.requests == 1, "scripted S3 must make one exact native request")
            elif mode == "live":
                require(sha((home / "auth.json").read_bytes()) == auth_sha256, "mounted S3 identity changed during the turn")
            phase = "state_seal"
            after = (json.dumps(snapshot(), sort_keys=True) + "\n").encode()
            (output / "after.json").write_bytes(after)
            receipt["after_sha256"] = sha(after)
            require(after == before and ctl("inbox", "--unacked") == reports,
                    "the cloud-first decision changed the staged case or original pending report")
    except (OSError, ValueError, RuntimeError, sp.SubprocessError) as error:
        receipt.update(completed=False, failure_stage=phase, failure_type=type(error).__name__)
    finally:
        (output / "receipt.json").write_text(json.dumps(receipt, sort_keys=True) + "\n")
    return 0 if receipt["completed"] else 1


def outer(args):
    source = Path(__file__).resolve().parents[2]
    codex = args.codex.resolve(strict=True)
    tool_host = codex.with_name("codex-code-mode-host").resolve(strict=True)
    require(args.codex.is_absolute() and args.case.is_absolute() and args.output.is_absolute()
            and args.output.parent.resolve(strict=True) == args.output.parent
            and not any((path / ".git").exists() for path in (args.output.parent, *args.output.parent.parents)),
            "provide canonical absolute input paths and an output path outside Git worktrees")
    case = args.case.resolve(strict=True)
    if args.mode == "live":
        info = args.auth_file.lstat()
        require(args.auth_file.is_absolute() and args.auth_file.resolve(strict=True) == args.auth_file
                and stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
                and 0 < info.st_size <= 256 << 10 and sha(args.auth_file.read_bytes()) == args.auth_sha256,
                "live S3 requires the exact approved owner-only identity")
    with tempfile.TemporaryDirectory(prefix="hos-private-s3-cloud-") as directory:
        private = Path(directory)
        scratch = private / "scratch"
        (scratch / "home/.codex").mkdir(parents=True, mode=0o700)
        git_env = {"PATH": os.defpath, "HOME": str(private), **native.GIT_ENV}
        repo = scratch / "repo"
        command("git", "init", "-q", repo, env=git_env)
        command("git", "-C", repo, "-c", "protocol.file.allow=always", "fetch", "--no-tags", "--depth=1", source,
                native.SOURCE, env=git_env, timeout=45)
        command("git", "-C", repo, "update-ref", "HEAD", native.SOURCE, env=git_env)
        hooks, passwd = private / "hooks.json", private / "passwd"
        startup, _ = system_hooks()["hooks"]["SessionStart"]
        hooks.write_text(json.dumps({"hooks": {"SessionStart": [startup]}}))
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/home:/bin/sh\n")
        argv = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--clearenv",
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--ro-bind", "/usr", "/usr",
                "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                "--ro-bind", str(passwd), "/etc/passwd", "--ro-bind", str(hooks), "/etc/codex/hooks.json",
                "--bind", str(scratch), str(ROOT), "--ro-bind", str(source / "scripts"), str(SCRIPTS),
                "--ro-bind", str(codex), "/codex", "--ro-bind", str(tool_host), "/codex-code-mode-host",
                "--ro-bind", str(case), "/frozen-s3", "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin",
                "--setenv", "HOME", "/scratch/home", "--setenv", "CODEX_HOME", "/scratch/home/.codex"]
        for name in (Path(__file__).name, "private_hos_e1_cloud.py", "private_codex_attested_resume.py",
                     "private_cloud_session_lifecycle.py", "private_claude_handover.py"):
            argv.extend(("--ro-bind", str(source / "tests/fixtures" / name), "/hos/tests/fixtures/" + name))
        plan = "docs/bench/hos-local-first-pilot.py"
        argv.extend(("--ro-bind", str(source / plan), "/hos/" + plan))
        if args.mode == "live":
            argv.extend(("--ro-bind", str(args.auth_file), "/scratch/home/.codex/auth.json"))
            for name in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/pki", "/etc/ssl"):
                if Path(name).exists():
                    argv.extend(("--ro-bind", name, name))
        else:
            argv.append("--unshare-net")
        argv.extend(("--chdir", str(ROOT), "--", "/usr/bin/python3", "-B", "/hos/tests/fixtures/" + Path(__file__).name,
                     "--inside", f"--{args.mode}"))
        if args.mode == "live":
            argv.extend(("--approve-live", "--auth-sha256", args.auth_sha256))
        args.output.mkdir(mode=0o700)
        try:
            return sp.run(argv, timeout=660 if args.mode == "live" else 60).returncode
        finally:
            files = scratch / "output"
            for name in RESULTS:
                path = files / name
                if path.is_file() and not path.is_symlink() and path.stat().st_size <= 8 << 20:
                    with (args.output / name).open("xb") as target, path.open("rb") as stream:
                        shutil.copyfileobj(stream, target)
            if (files / "receipt.json").is_file():
                print((files / "receipt.json").read_text().strip())


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ("scripted", "live"):
        mode.add_argument("--" + name, dest="mode", action="store_const", const=name)
    for name in ("codex", "case", "output", "auth-file"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--auth-sha256")
    parser.add_argument("--approve-live", action="store_true")
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.inside:
        if args.mode == "live" and not args.approve_live:
            parser.error("live S3 requires explicit approval")
        return inner(args.mode, args.auth_sha256)
    if not (args.codex and args.case and args.output):
        parser.error("provide --codex, --case, and --output")
    if args.mode == "live":
        if not (args.approve_live and args.auth_file and args.auth_sha256):
            parser.error("live S3 requires --approve-live and an explicitly approved identity path and SHA-256")
    elif args.approve_live or args.auth_file or args.auth_sha256:
        parser.error("scripted S3 does not take live approval or an identity")
    return outer(args)


if __name__ == "__main__":
    sys.exit(main())
