#!/usr/bin/env python3
"""Opt-in native Codex handback using a private synthetic HOS project."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile

from private_codex_attested_resume import CLOUD, PROJECT, REPORT, ROOT, SCRIPTS, TASK, Trial, require, system_hooks
from private_codex_linked_quota import ACCOUNT_DIR, SCOPE_FILE, LinkedQuota, native_socket, provider_free_check
from private_codex_native_worker import RELAY, run_with_gufo, worker_report

HERE = Path(__file__).resolve().parent
PROFILE = "hos-authenticated-fixture"
SEED = "HOS synthetic handback seed."


class AuthenticatedTrial(Trial):
    def command(self, *args, data=None, expected=0, extra_env=None):
        result = subprocess.run(args, cwd=self.repo, env={**self.env, **(extra_env or {})}, text=True,
                                input=data, capture_output=True, timeout=100)
        # Native output can contain provider account metadata. Retain only the
        # reviewed markers and structured fixture evidence on stdout.
        context = Path(args[0]).name
        for match in ("hos-supervisor", "hos-cloud-resume"):
            if any(Path(arg).name == match for arg in args[:3]):
                context = match
        if result.returncode != expected and context == "hos-cloud-resume":
            # Surface exact known HOS launcher preflight errors only.
            messages = ("Codex did not inspect the approved checkout's hook configuration",
                        "Codex requires exactly one fixed on-disk HOS resume hook",
                        "Codex resume hook needs prior native review and an enabled on-disk source",
                        "Codex could not verify its scoped MCP server configuration",
                        "The Codex profile must have only the scoped HOS MCP server enabled",
                        "Codex did not resolve the exact scoped MCP command and environment",
                        "Codex exited without a launch attestation")
            for message in messages:
                if message in result.stderr:
                    raise RuntimeError(message)
        require(result.returncode == expected, f"private {context} exited {result.returncode}; expected {expected}")
        return result.stdout.strip()


def events(raw):
    rows = [json.loads(line) for line in raw.splitlines()]
    require(len([row for row in rows if row.get("type") == "turn.completed"]) == 1
            and not any(row.get("type") in ("error", "turn.failed") for row in rows),
            "native Codex did not complete exactly one turn")
    sessions = [row["thread_id"] for row in rows if row.get("type") == "thread.started"]
    require(len(sessions) == 1, "native Codex did not identify one exact thread")
    completed = [row["item"] for row in rows if row.get("type") == "item.completed"]
    require(not any(item.get("type") in ("command_execution", "file_change", "web_search") for item in completed),
            "native Codex used a tool outside the handback scope")
    return sessions[0], completed


def configure(trial, model):
    config = trial.home / "config.toml"
    config.write_text(f'''
model = {json.dumps(model)}
model_provider = "openai"
model_reasoning_effort = "low"
approval_policy = "never"
default_permissions = "{PROFILE}"
web_search = "disabled"
check_for_update_on_startup = false

[projects."{trial.repo}"]
trust_level = "trusted"

[permissions.{PROFILE}.filesystem]
":minimal" = "read"
"{trial.repo}" = "read"
"/codex" = "read"
"/codex-code-mode-host" = "read"
"{trial.home}" = "deny"
"/scratch/supervisor" = "deny"
"/scratch/operator-tmp" = "deny"
"{ACCOUNT_DIR}" = "deny"
"/hc" = "deny"
"/opencode" = "deny"
"{RELAY}" = "deny"
"/hos" = "deny"

[permissions.{PROFILE}.network]
enabled = false

[mcp_servers.hos]
command = "/usr/bin/false"
enabled = false

[mcp_servers.hos.tools.hos_ack]
approval_mode = "approve"
''')
    return config


def verify_permissions(trial):
    (trial.home / "credential-canary").touch(mode=0o600)
    (ACCOUNT_DIR / "scope-canary").touch(mode=0o600)
    state = ROOT / "supervisor"
    state.mkdir(mode=0o700)
    (state / "ledger-canary").touch(mode=0o600)
    namespace = os.readlink("/proc/self/ns/net")
    trial.command("/codex", "sandbox", "-P", PROFILE, "--", "/bin/sh", "-ec",
                  'test -r PLAN.md && test ! -w PLAN.md && test ! -r "$CODEX_HOME/credential-canary" '
                  '&& test ! -r "$CODEX_HOME/auth.json" && test ! -r /scratch/supervisor/ledger-canary '
                  '&& test ! -r /scratch/quota-account/scope-canary '
                  '&& test ! -x /hc && test ! -x /opencode && test ! -S /live-gufo.sock '
                  '&& test ! -r /hos/scripts/hos-supervisor && netns="$(readlink /proc/self/ns/net)" '
                  '&& test -n "$netns" && test "$netns" != "$1"',
                  "hos-sandbox", namespace)


def authenticated_trial(trial, model, config, *, quota=None, worker=None, worker_record=None):
    original_profile = config.read_bytes()
    hook = Path("/etc/codex/hooks.json")
    original_hook = hook.read_bytes()
    credential = trial.home / "auth.json"
    original_credential = credential_fingerprint(credential) if quota else None
    if quota:
        quota.attest()
    trial.controller("init", "--holder", CLOUD)
    trial.save(CLOUD, 1, 0)
    enrollment = trial.enroll()
    evidence = ROOT / "initial-evidence"
    evidence.mkdir(mode=0o700)
    manifest = trial.manifest("initial-launch", {
        "project": PROJECT, "holder": CLOUD, "provider": "codex", "generation": 1,
        "worktree": str(trial.repo), "evidence_root": str(evidence), "enrollment": enrollment["id"],
    })
    raw = trial.command("/codex", "exec", "--json", f"Use no tools. Reply with exactly: {SEED}",
                        extra_env={"HOS_CODEX_SESSION_MANIFEST": str(manifest)})
    session, completed = events(raw)
    require(any(item.get("type") == "agent_message" and item.get("text") == SEED for item in completed),
            "native Codex did not return the exact synthetic seed")
    rollout, = trial.sessions.rglob(f"*{session}.jsonl")
    original_stream = rollout.read_bytes()
    original_inode = rollout.stat().st_ino
    require(trial.enroll() == dict(enrollment, session=session, path_bound=True),
            "startup hook did not durably bind the real native thread")

    approved = trial.handback(session, None, quota=quota, worker=worker)
    require(approved["session"] == session and approved["enrollment"] == enrollment["id"],
            "handback did not nominate the exact enrolled native session")
    pending, = trial.controller("inbox", "--unacked")
    report_id = worker_record["report_id"] if worker is not None else REPORT
    require(pending["id"] == report_id and pending["generation"] == 2, "wrong durable fixture report before resume")
    prompt = ("Use only the three HOS tools. Call hos_handover with verify=true and then "
              "hos_inbox with unacked=true. Verify this checkpoint and acknowledge the exact "
              "pending report using hos_ack once. Reply with the acknowledgment. Use no other tools.")
    if quota:
        quota.attest()
        require(credential_fingerprint(credential) == original_credential,
                "private credential mount changed before approved resume")
    raw = trial.command(sys.executable, "-B", str(SCRIPTS / "hos-cloud-resume"),
                        "--codex", "/codex", "--project", PROJECT, "--holder", CLOUD,
                        "--generation", "3", "--expect-sequence", str(approved["checkpoint_sequence"]),
                        "--attempt", approved["attempt"], "--artifact-root", str(trial.repo),
                        "--approve", "--model", model, "--prompt", prompt,
                        extra_env={"TMPDIR": str(trial.launch_temp)})
    resumed, completed = events(raw)
    tools = [(item["server"], item["tool"], item["status"]) for item in completed if item["type"] == "mcp_tool_call"]
    require(resumed == session and rollout.stat().st_ino == original_inode
            and rollout.read_bytes().startswith(original_stream), "authenticated resume changed the native thread or rollout")
    require(tools == [("hos", tool, "completed") for tool in ("hos_handover", "hos_inbox", "hos_ack")],
            "authenticated resume did not complete the exact HOS tool sequence")
    report, = trial.controller("inbox")
    require((report["id"], report["acked_by"], report["acked_generation"]) == (report_id, CLOUD, 3)
            and trial.controller("inbox", "--unacked") == [], "authenticated resume did not durably acknowledge the exact report")
    require(trial.controller("handover-read")["handover"]["checkpoint"] == trial.checkpoint,
            "authenticated resume changed the approved checkpoint")
    require(original_profile == config.read_bytes() and original_hook == hook.read_bytes()
            and not list(trial.launch_temp.glob("hos-codex-resume-*")), "launch altered its profile, hook or receipt custody")
    result = {"codex": trial.version, "model": model, "provider": "OpenAI authenticated",
            "quota_and_local_takeover": "synthetic", "exact_thread_and_rollout_resumed": True,
            "scoped_checkpoint_and_inbox_tools": True, "exact_report_ack_generation": 3,
            "private_launch_directory_cleaned": True}
    if quota:
        quota.attest()
        require(credential_fingerprint(credential) == original_credential,
                "private credential mount changed during approved resume")
        result.update(quota_and_local_takeover="synthetic exhaustion and local activation",
                      authenticated_same_account_linked_recovery=True)
    if worker is not None:
        require(report["body"] == worker_record["body"], "acknowledgment changed the native worker receipt")
        result["local_worker"] = worker_record["evidence"]
    return result


def credential_fingerprint(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "account input requires a direct owner-only regular file")
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def inner(args):
    require(Path.cwd() == ROOT and Path.home() == ROOT / "fixture-home"
            and Path(os.environ["CODEX_HOME"]) == Path.home() / ".codex"
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "fixture requires private scratch, profile and no accelerator nodes")
    trial = AuthenticatedTrial()
    if args.with_account_watcher:
        require(trial.version == "codex-cli 0.177.3", "linked account watcher requires Codex 0.177.3")
    config = configure(trial, args.model)
    verify_permissions(trial)
    worker_record = {}

    def produce_worker_report(active_trial, activation):
        pending, evidence = worker_report(active_trial, activation, live=not args.check_only)
        worker_record.update(report_id=pending["id"], body=pending["body"], evidence=evidence)
        return pending["id"]

    worker = produce_worker_report if args.with_local_worker else None
    if args.check_only:
        result = {"sandbox_permissions_verified": True, "provider_run": False}
        if args.with_account_watcher:
            require(not (trial.home / "auth.json").exists(), "provider-free check received a credential file")
            result.update(provider_free_check(trial, worker=worker))
        if worker is not None:
            pending, = trial.controller("inbox", "--unacked")
            require(pending["id"] == worker_record["report_id"] and pending["body"] == worker_record["body"]
                    and pending["generation"] == 2, "generation-3 claim changed the pending native worker report")
            result["local_worker"] = worker_record["evidence"]
        print(json.dumps(result))
        return 0
    require(Path(os.environ["CODEX_HOME"], "auth.json").is_file(), "private read-only credential mount is missing")
    if args.with_account_watcher:
        with native_socket(trial) as path:
            result = authenticated_trial(trial, args.model, config, quota=LinkedQuota(path),
                                         worker=worker, worker_record=worker_record)
    else:
        result = authenticated_trial(trial, args.model, config)
    print(json.dumps(result, indent=2))
    return 0


def outer(args):
    if not shutil.which("bwrap") or not args.codex or not args.codex.is_absolute():
        raise ValueError("Bubblewrap and an absolute installed Codex executable are required")
    if not args.check_only and (not args.approve_ack or not args.auth_file or not args.auth_file.is_absolute()):
        raise ValueError("live mode requires --approve-ack and an explicit absolute --auth-file")
    if args.with_account_watcher and not args.check_only:
        require(args.expected_scope_file is not None and args.expected_scope_file.is_absolute(),
                "linked live mode requires an explicit absolute --expected-scope-file")
    if args.expected_scope_file and (args.check_only or not args.with_account_watcher):
        raise RuntimeError("--expected-scope-file applies only to the live linked watcher")
    if args.check_only and args.auth_file:
        raise RuntimeError("--check-only accepts no credential file")
    if args.with_local_worker:
        require(args.with_account_watcher and all(path is not None and path.is_absolute()
                    for path in (args.hc, args.opencode)),
                "native worker mode requires linked watcher and absolute --hc and --opencode executables")
    elif args.hc or args.opencode:
        raise RuntimeError("--hc and --opencode apply only to --with-local-worker")
    executable = args.codex.resolve(strict=True)
    tool_host = executable.with_name("codex-code-mode-host")
    if not tool_host.is_file():
        raise ValueError("the installed Codex Code Mode host is missing")
    with tempfile.TemporaryDirectory(prefix="hos-authenticated-handback-") as temp:
        private = Path(temp)
        scratch = private / "scratch"
        (scratch / "fixture-home/.codex").mkdir(parents=True, mode=0o700)
        (scratch / ACCOUNT_DIR.relative_to(ROOT)).mkdir(mode=0o700)
        passwd, hooks = private / "passwd", private / "hooks.json"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/fixture-home:/bin/sh\n")
        hooks.write_text(json.dumps(system_hooks()))
        argv = ["bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
                "--ro-bind", str(hooks), "/etc/codex/hooks.json", "--bind", str(scratch), str(ROOT),
                "--ro-bind", str(SCRIPTS), "/hos/scripts", "--ro-bind", str(executable), "/codex",
                "--ro-bind", str(tool_host), "/codex-code-mode-host", "--setenv", "LANG", "C.UTF-8",
                "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", "/scratch/fixture-home",
                "--setenv", "CODEX_HOME", "/scratch/fixture-home/.codex", "--chdir", str(ROOT)]
        for name in (Path(__file__).name, "private_codex_linked_quota.py", "private_codex_attested_resume.py",
                     "private_codex_native_worker.py",
                     "private_cloud_session_lifecycle.py", "private_claude_handover.py"):
            argv.extend(("--ro-bind", str(HERE / name), "/hos/tests/fixtures/" + name))
        if args.with_local_worker:
            argv.extend(("--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
                         "--ro-bind", str(args.opencode.resolve(strict=True)), "/opencode",
                         "--ro-bind", str(HERE), "/hos/worker-fixtures"))
        if args.check_only:
            argv.append("--unshare-net")
            if args.with_local_worker:
                marker = private / "unconnected-relay.sock"
                with socket.socket(socket.AF_UNIX) as probe:
                    probe.bind(str(marker))
                argv.extend(("--ro-bind", str(marker), str(RELAY)))
            if args.with_account_watcher:
                argv.extend(("--ro-bind", str(HERE.parent / "test_codex_account_binding.py"),
                             "/hos/tests/test_codex_account_binding.py"))
        else:
            credential = args.auth_file
            if args.with_account_watcher:
                scope = args.expected_scope_file
                require(credential.resolve(strict=True) == credential and scope.resolve(strict=True) == scope,
                        "linked account inputs require canonical paths without symlinks")
                credential_fingerprint(credential)
                credential_fingerprint(scope)
                require(not os.path.samefile(credential, scope), "credential and expected scope must be independent inputs")
                argv.extend(("--ro-bind", str(scope), str(SCOPE_FILE)))
            else:
                credential = credential.resolve(strict=True)
            info = credential.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError("--auth-file must be an owner-controlled regular file")
            argv.extend(("--ro-bind", str(credential), "/scratch/fixture-home/.codex/auth.json"))
            for name in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/pki", "/etc/ssl"):
                if Path(name).exists():
                    argv.extend(("--ro-bind", name, name))
            if Path("/etc/ssl/certs/ca-bundle.crt").is_file():
                argv.extend(("--setenv", "SSL_CERT_FILE", "/etc/ssl/certs/ca-bundle.crt"))
        argv.extend(("--", "/usr/bin/python3", "-B", "/hos/tests/fixtures/" + Path(__file__).name,
                     "--inside", "--model", args.model))
        if args.check_only:
            argv.append("--check-only")
        if args.with_account_watcher:
            argv.append("--with-account-watcher")
        if args.with_local_worker:
            argv.append("--with-local-worker")
            if not args.check_only:
                return run_with_gufo(argv, 350)
        return subprocess.run(argv, timeout=270 if args.with_account_watcher else 220).returncode


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--auth-file", type=Path)
    parser.add_argument("--model", default="gpt-6.2-sol")
    parser.add_argument("--approve-ack", action="store_true", help="approve one synthetic fixture report acknowledgment")
    parser.add_argument("--check-only", action="store_true", help="verify the sandbox canaries without provider or credentials")
    parser.add_argument("--with-account-watcher", action="store_true",
                        help="require one scoped quota watcher recovery before authenticated native resume")
    parser.add_argument("--expected-scope-file", type=Path,
                        help="owner-only JSON file declaring expected userId and workspaceAccountId")
    parser.add_argument("--with-local-worker", action="store_true", help="use a native OpenCode worker for the report")
    parser.add_argument("--hc", type=Path)
    parser.add_argument("--opencode", type=Path)
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,80}", args.model):
        parser.error("invalid model identifier")
    try:
        return inner(args) if args.inside else outer(args)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        # Keep host paths and native provider or tool error payloads private.
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        parser.exit(1, f"authenticated Codex handback: {detail}\n")


if __name__ == "__main__":
    sys.exit(main())
