#!/usr/bin/env python3
"""Run one frozen E1 Codex cloud-first turn in an isolated HOS project."""

import argparse
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time

import private_cloud_session_lifecycle as scripted
from private_codex_attested_resume import system_hooks


ROOT = Path("/scratch")
SCRIPTS = Path("/hos/scripts")
SOURCE = "6c963dfdf7b16cec1f5dce28b493d7ccbdd7d353"
SOURCE_INDEX_SHA256 = "573e9f7fcdf876cb08e2c786a6cd703106180b993be028883829e87658bbde4d"
PROMPT = (b"Trace an asynchronous HOS assignment from CLI creation through the Herdr terminal, lease acquisition "
          b"and terminal-state persistence. Give a compact trace with exact source lines. Make no edits.\n")
PROMPT_SHA256 = "9c27aacc902e93917a8627ee0de7a16e0eb235acaad0bbcdc9d148fe36ec2f30"
SPARSE = ("/*", "!/PLAN.md", "!/docs/bench/")
MODEL = "gpt-6.2-sol"
PROFILE = "hos-e1-cloud"
PROJECT, HOLDER, TASK, ASSIGNMENT = "private-cloud-e1", "codex:cloud-e1", "e1", "e1-reader"
PIN = ("--holder", HOLDER, "--generation", "1")
RESULT_FILES = ("receipt.json", "native.jsonl", "stderr.log", "result", "prompt.txt")
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def command(*args, cwd=None, env=None, data=None, timeout=15):
    result = subprocess.run(args, cwd=cwd, env=env, input=data, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"private {Path(args[0]).name} exited with code {result.returncode}")
    return result.stdout


def config(home, checkout, provider):
    if provider is None:
        model_provider, provider_config = "openai", ""
    else:
        model_provider = "private_e1"
        provider_config = f"""
[model_providers.private_e1]
name = "Private E1 fixture"
base_url = "http://127.0.0.1:{provider.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
"""
    (home / "config.toml").write_text(f"""
model = "{MODEL}"
model_provider = "{model_provider}"
model_reasoning_effort = "high"
approval_policy = "never"
default_permissions = "{PROFILE}"
web_search = "disabled"
check_for_update_on_startup = false

[projects."{checkout}"]
trust_level = "trusted"

[permissions.{PROFILE}.filesystem]
":minimal" = "read"
"{checkout}" = "read"
"{checkout}/.git" = "deny"
"/codex" = "read"
"/codex-code-mode-host" = "read"
"{home}" = "deny"
"/scratch/repo" = "deny"
"/scratch/supervisor" = "deny"
"/scratch/evidence" = "deny"
"/scratch/output" = "deny"
"/scratch/enrollment.json" = "deny"
"/hos" = "deny"

[permissions.{PROFILE}.network]
enabled = false
{provider_config}
""")


def inner(mode):
    require(not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "the private E1 launch exposed an accelerator device")
    if mode != "live":
        require({name for _, name in socket.if_nameindex()} == {"lo"}, "the E1 control needs private loopback")
    repo, checkout, state, evidence, output = (ROOT / name for name in (
        "repo", "checkout", "supervisor", "evidence", "output"))
    home = Path(os.environ["CODEX_HOME"])
    sessions = home / "sessions"
    for folder in (state, evidence, output, sessions):
        folder.mkdir(mode=0o700)
    require((home / "auth.json").is_file() == (mode == "live"), "credential appeared in the wrong E1 mode")
    os.environ.update(GIT_ENV, HOS_SUPERVISOR_STATE_DIR=str(state), HOS_SUPERVISOR_POLICY="cloud-only")
    require(command("/codex", "--version").strip() == b"codex-cli 0.177.3", "E1 requires pinned Codex 0.177.3")
    require(sha(PROMPT) == PROMPT_SHA256, "E1 prompt bytes differ from the frozen assignment")
    command("git", "-C", repo, "worktree", "add", "--detach", checkout, SOURCE)
    command("git", "-C", checkout, "sparse-checkout", "set", "--no-cone", "--stdin",
            data=("\n".join(SPARSE) + "\n").encode())

    def git(*args):
        return command("git", "-c", "core.fsmonitor=false", "-C", checkout, *args)

    def ctl(*args, body=None):
        return json.loads(command(sys.executable, "-I", "-B", SCRIPTS / "hos-supervisor",
                                  "--project", PROJECT, *args, data=body))

    def status():
        return (git("rev-parse", "HEAD").strip(),
                git("status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching"),
                sha(git("ls-files", "--stage", "-z")))

    baseline = status()
    require(baseline == (SOURCE.encode(), b"", SOURCE_INDEX_SHA256)
            and tuple(git("sparse-checkout", "list").decode().splitlines()) == SPARSE,
            "the exact frozen E1 sparse checkout is not clean")
    plan = f"- [~] Trace the asynchronous assignment {{#{TASK}}}\n  by: {ASSIGNMENT}\n".encode()
    (repo / "PLAN.md").write_bytes(plan)
    checkpoint = {"repository": "bjoernellens1/herdr-opencode-supervised", "revision": SOURCE,
                  "plan": {"path": "PLAN.md", "sha256": sha(plan)},
                  "tasks": [{"id": TASK, "title": "Trace the asynchronous assignment", "state": "active",
                             "acceptance": ["Read the frozen checkout and return exact source citations."]}],
                  "assignments": [{"name": ASSIGNMENT, "task": TASK, "source": "codex", "session": None}],
                  "pending_decisions": [], "evidence": []}
    started = time.monotonic()
    ctl("init", "--holder", HOLDER)
    ctl("handover-save", *PIN, "--expect-sequence", "0", body=json.dumps(checkpoint).encode())
    enroll = ("cloud-session-enroll", *PIN, "--source", "codex", "--approve", "--expect-sequence", "1",
              "--task", TASK, "--assignment", ASSIGNMENT, "--repo", repo, "--worktree", checkout,
              "--provider-root", sessions)
    enrolled = ctl(*enroll)
    require((enrolled["session"], enrolled["path_bound"]) == (None, False), "E1 did not start with a fresh enrollment")
    manifest = ROOT / "enrollment.json"
    manifest.write_text(json.dumps({"project": PROJECT, "holder": HOLDER, "generation": 1, "provider": "codex",
                                    "enrollment": enrolled["id"], "worktree": str(checkout), "state_dir": str(state),
                                    "evidence_root": str(evidence), "capture_on_close": False}))
    manifest.chmod(0o600)
    receipt = {"schema_version": 1, "arm": "cloud-first", "task": "E1", "mode": mode, "model": MODEL,
               "reasoning_effort": "high", "source_revision": SOURCE, "prompt_sha256": PROMPT_SHA256,
               "sparse_patterns": SPARSE, "source_index_sha256": baseline[2], "enrollment_seconds": time.monotonic() - started,
               "completed": False, "native_turns": 0 if mode == "check-only" else None, "native_usage": None,
               "provider_requests": None if mode == "live" else 0,
               "provider_retry_policy": {"live": "native-default", "scripted": "disabled", "check-only": "unused"}[mode]}
    (output / "prompt.txt").write_bytes(PROMPT)

    scripted.CODEX_MODEL = MODEL
    scripted.CODEX_PROMPT = PROMPT.decode()
    scripted.CODEX_ANSWER = "Private E1 fixture completed."
    provider = scripted.provider(scripted.FixtureResponses) if mode == "scripted" else nullcontext()
    phase = "permission_preflight"
    try:
        with provider as server:
            config(home, checkout, server)
            command("/codex", "sandbox", "-P", PROFILE, "--", "/bin/sh", "-ec",
                    'test -r scripts/hos && test -r tests/test_assign.py && test ! -w scripts/hos '
                    '&& test ! -e PLAN.md && test ! -e docs/bench && test ! -r .git '
                    '&& test ! -r "$CODEX_HOME/auth.json" && test ! -r /scratch/enrollment.json '
                    '&& test ! -r /scratch/repo/PLAN.md && test ! -r /scratch/supervisor/supervisor.db '
                    '&& test ! -r /hos/scripts/hos-supervisor && test ! -w /scratch/output '
                    '&& test "$(readlink /proc/self/ns/net)" != "$1"',
                    "e1-sandbox", os.readlink("/proc/self/ns/net"), cwd=checkout)
            receipt["permission_preflight"] = True
            if mode == "check-only":
                receipt["checkout_unchanged"] = status() == baseline
            else:
                phase = "native_turn"
                execute(output, checkout, manifest, receipt, enrolled, enroll, ctl, status, baseline, server)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        receipt["failure_stage"] = phase
    finally:
        (output / "receipt.json").write_text(json.dumps(receipt, sort_keys=True) + "\n")
    passed = receipt["checkout_unchanged"] if mode == "check-only" and "failure_stage" not in receipt else receipt["completed"]
    return 0 if passed else 1


def execute(output, checkout, manifest, receipt, enrolled, enroll, ctl, status, baseline, server):
    raw_path, result_path = output / "native.jsonl", output / "result"
    env = dict(os.environ, HOS_CODEX_SESSION_MANIFEST=str(manifest))
    with raw_path.open("wb") as stream, (output / "stderr.log").open("wb") as errors:
        started = time.monotonic()
        try:
            proc = subprocess.run(["/codex", "exec", "--json", "--output-last-message", result_path, "-"],
                                  cwd=checkout, env=env, input=PROMPT, stdout=stream, stderr=errors,
                                  timeout=600)
            receipt["exit_code"] = proc.returncode
        except subprocess.TimeoutExpired:
            receipt["timed_out"] = True
        finally:
            receipt["wall_seconds"] = time.monotonic() - started
    if server is not None:
        receipt["provider_requests"] = server.requests
    receipt["checkout_unchanged"] = status() == baseline
    if receipt.get("exit_code") != 0:
        receipt["failure_stage"] = "native_timeout" if receipt.get("timed_out") else "native_exit"
        return
    try:
        if server is not None:
            require(server.requests == 1, "scripted E1 did not make exactly one fixture request")
        require(raw_path.stat().st_size <= 8 * 1024 * 1024 and result_path.stat().st_size <= 64 * 1024,
                "the E1 output exceeded its private verification bound")
        raw, result = raw_path.read_bytes(), result_path.read_bytes()
        evaluator = runpy.run_path(str(SCRIPTS / "hos-context-eval"))
        usage, _ = evaluator["codex_receipt"](raw, result)
        thread, = [event["thread_id"] for _, event in evaluator["codex_jsonl"](raw, "receipt")
                   if event["type"] == "thread.started"]
        require(ctl(*enroll) == {**enrolled, "session": thread, "path_bound": True},
                "native completed thread did not match the approved E1 enrollment")
        require(receipt["checkout_unchanged"], "the E1 turn changed the frozen checkout")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        receipt["failure_stage"] = "outcome_verification"
        return
    receipt.update(completed=True, native_turns=1, native_usage=usage, native_receipt_sha256=sha(raw),
                   visible_result_sha256=sha(result), enrollment_session_matched=True)


def outer(args):
    source = Path(__file__).resolve().parents[2]
    require(args.codex is not None and args.codex.is_absolute(), "provide an absolute native --codex path")
    codex = args.codex.resolve(strict=True)
    tool_host = codex.with_name("codex-code-mode-host")
    require(tool_host.is_file() and shutil.which("bwrap") is not None, "the native fixture needs Bubblewrap and Code Mode")
    if args.output is not None:
        parent = args.output.parent.resolve(strict=True)
        require(args.output.is_absolute() and args.output.parent == parent and not any(
                (path / ".git").exists() for path in (parent, *parent.parents)),
                "the private output folder must be absolute and outside Git checkouts")
    with tempfile.TemporaryDirectory(prefix="hos-private-e1-cloud-") as directory:
        private = Path(directory)
        scratch = private / "scratch"
        (scratch / "home/.codex").mkdir(parents=True, mode=0o700)
        host_env = {"PATH": os.defpath, "HOME": str(private), **GIT_ENV}
        repo = scratch / "repo"
        command("git", "init", "-q", repo, env=host_env)
        command("git", "-C", repo, "-c", "protocol.file.allow=always", "fetch", "--no-tags", "--depth=1", source,
                SOURCE, env=host_env, timeout=45)
        command("git", "-C", repo, "update-ref", "HEAD", SOURCE, env=host_env)
        hooks, passwd = private / "hooks.json", private / "passwd"
        hooks.write_text(json.dumps(system_hooks()))
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/home:/bin/sh\n")
        argv = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc", "--clearenv",
                "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--ro-bind", "/usr", "/usr",
                "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                "--ro-bind", str(passwd), "/etc/passwd", "--ro-bind", str(hooks), "/etc/codex/hooks.json",
                "--bind", str(scratch), str(ROOT), "--ro-bind", str(source / "scripts"), str(SCRIPTS),
                "--ro-bind", str(codex), "/codex", "--ro-bind", str(tool_host), "/codex-code-mode-host",
                "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin",
                "--setenv", "HOME", "/scratch/home", "--setenv", "CODEX_HOME", "/scratch/home/.codex"]
        for name in (Path(__file__).name, "private_codex_attested_resume.py",
                     "private_cloud_session_lifecycle.py", "private_claude_handover.py"):
            argv.extend(("--ro-bind", str(source / "tests/fixtures" / name), "/hos/tests/fixtures/" + name))
        if args.mode == "live":
            credential = args.auth_file
            info = credential.lstat()
            require(credential.is_absolute() and credential.resolve(strict=True) == credential
                    and stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
                    "the selected live identity must be a canonical owner-only regular file")
            argv.extend(("--ro-bind", str(credential), "/scratch/home/.codex/auth.json"))
            for name in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/pki", "/etc/ssl"):
                if Path(name).exists():
                    argv.extend(("--ro-bind", name, name))
        else:
            argv.append("--unshare-net")
        argv.extend(("--chdir", str(ROOT), "--", "/usr/bin/python3", "-B", "/hos/tests/fixtures/" + Path(__file__).name,
                     f"--{args.mode}", "--inside"))
        if args.mode == "live":
            argv.append("--approve-live")
        if args.output is not None:
            args.output.mkdir(mode=0o700)
        result = subprocess.run(argv, timeout=660 if args.mode == "live" else 45)
        output = scratch / "output"
        if args.output is not None:
            for name in RESULT_FILES:
                if (output / name).is_file():
                    shutil.copyfile(output / name, args.output / name)
        if (output / "receipt.json").is_file():
            print((output / "receipt.json").read_text().strip())
        return result.returncode


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    for name in ("check-only", "scripted", "live"):
        mode.add_argument("--" + name, dest="mode", action="store_const", const=name)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--approve-live", action="store_true")
    parser.add_argument("--auth-file", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.inside:
        if args.mode == "live" and not args.approve_live:
            parser.error("live E1 requires explicit approval")
        return inner(args.mode)
    if args.mode == "live" and not (args.approve_live and args.auth_file and args.output):
        parser.error("live E1 requires --approve-live, an explicit --auth-file and private --output")
    if args.mode != "live" and (args.approve_live or args.auth_file is not None):
        parser.error("provider-free and scripted controls take no live approval or identity")
    try:
        return outer(args)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        # Native subprocess output stays in the private run directory.
        parser.exit(1, f"private E1 cloud-first refused ({type(error).__name__})\n")


if __name__ == "__main__":
    sys.exit(main())
