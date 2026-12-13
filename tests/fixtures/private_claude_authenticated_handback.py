#!/usr/bin/env python3
"""Opt-in two-turn proof of authenticated Claude resume through the HOS operator launcher."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
HOME = Path("/scratch/fixture-home")
CREDENTIALS = HOME / ".claude/.credentials.json"
CHECKOUT = Path("/scratch/resume-checkout")
VERSION = "2.1.345 (Claude Code)"
MODEL = "claude-sonnet-4-6"
PROJECT = "claude-authenticated-handback"
CLOUD, LOCAL = "claude:private-auth", "fixture-local"
TASK, ASSIGNMENT = "native-resume", "cloud-reviewer"
TOOLS = ["mcp__hos__hos_handover", "mcp__hos__hos_inbox", "mcp__hos__hos_ack"]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def native_failure_hint(result, envelope):
    # Inspect bounded text in memory and return fixed labels, never provider text.
    evidence = result.stdout[:32768] + "\n" + result.stderr[:32768]
    patterns = (
        ("cli_flags", r"unknown option|unrecognized argument|invalid option|unexpected argument"),
        ("tls", r"certificate verify|certificate has expired|self[- ]signed certificate|unable to verify.{0,30}certificate|\bTLS handshake"),
        ("first_party_routing", r"first.party|cannot use OAuth|OAuth.{0,80}(?:endpoint|base URL|not supported)|base URL.{0,80}OAuth"),
        ("quota_or_rate_limit", r"rate.limit|quota exhausted|usage limit|insufficient credits|\b429\s+\{|HTTP\s+429"),
        ("authentication_or_access", r"authentication.error|invalid.api.key|invalid grant|token expired|not logged in|please (?:run /login|log in)|unauthorized|permission.error|forbidden|HTTP\s+40[13]|\b40[13]\s+\{"),
        ("model_availability", r"model.{0,80}(?:not found|not available|not supported)|invalid model|model_not_found"),
        ("network", r"ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|network error|connection timed out|could not resolve"),
    )
    category = next((name for name, pattern in patterns if re.search(pattern, evidence, re.IGNORECASE)), "unclassified")
    value = envelope.get("is_error") if isinstance(envelope, dict) else None
    flag = "true" if value is True else "false" if value is False else "unknown"
    return f"native_error={flag}, hint={category}"


def command(label, argv, *, env=None, cwd=None, data=None, timeout=15, native_json=False):
    try:
        result = subprocess.run(argv, env=env, cwd=cwd, input=data, text=True, errors="replace",
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE if native_json else subprocess.DEVNULL,
                                timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{label} timed out") from exc
    if not native_json:
        require(result.returncode == 0, f"{label} failed (exit {result.returncode})")
        return result.stdout.strip()
    envelope = None
    if len(result.stdout) <= 32768:
        try:
            envelope = json.loads(result.stdout)
        except (ValueError, RecursionError):
            pass
    if result.returncode or not isinstance(envelope, dict) or envelope.get("is_error") is not False:
        hint = native_failure_hint(result, envelope)
        raise RuntimeError(f"{label} failed (exit {result.returncode}; {hint})")
    return envelope


def verify_resume_tools(raw, *, handover, report, body):
    calls, results = [], {}
    for line in raw.splitlines():
        item = json.loads(line)
        content = (item.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if item.get("type") == "assistant" and block.get("type") == "tool_use":
                calls.append(block)
            if item.get("type") == "user" and block.get("type") == "tool_result":
                key = block["tool_use_id"]
                require(key not in results and block.get("is_error") is not True,
                        "native tool returned a duplicate or error result")
                results[key] = block.get("content")
    require([call["name"] for call in calls] == TOOLS, "native resume did not call the three scoped tools in order")
    ids = [call["id"] for call in calls]
    require(len(set(ids)) == 3 and set(ids) == results.keys(), "native tool receipts did not match the call IDs")
    require(calls[0]["input"] == {"verify": True} and calls[1]["input"] == {"unacked": True}
            and calls[2]["input"] == {"id": report}, "native tool inputs did not match the approved scope")
    content = results[ids[0]]
    texts = [content] if isinstance(content, str) else [
        block["text"] for block in content if block.get("type") == "text"
    ]
    receipt, = [text for text in texts if text.lstrip().startswith("{")]
    receipt = re.sub(r"\s*<system-reminder>\s*<total_tokens>\d+ tokens left</total_tokens>"
                     r"\s*</system-reminder>\s*$", "", receipt)
    inbox = json.dumps(results[ids[1]])
    require(json.loads(receipt) == handover and report in inbox and body in inbox,
            "native handover or inbox result did not carry the approved evidence")


def attach_seed_capture(supervisor, env, initial, enrolled, session, evidence, marker):
    flags = ("--holder", CLOUD, "--generation", "1", "--source", "claude",
             "--artifact-root", str(evidence))
    publication = evidence / f"cloud-capture-{enrolled['id']}.json"
    info = publication.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600 and 0 < info.st_size <= 16 * 1024,
            "native close did not publish an owner-only metadata receipt")
    published = publication.read_text()
    receipt = json.loads(published)
    assignment = {"name": ASSIGNMENT, "task": TASK, "source": "claude", "session": session}
    require((receipt["enrollment"], receipt["generation"], receipt["checkpoint_sequence"], receipt["assignment"])
            == (enrolled["id"], 1, initial["handover"]["sequence"], assignment)
            and receipt["assistant_events"] > 0,
            "native publication does not match the approved seed enrollment")
    replay = command(
        "exact native capture replay",
        (sys.executable, "-I", "-B", str(SCRIPTS / "hos-handover-capture"), "--project", PROJECT,
         "--enrollment", enrolled["id"], *flags), env=env, cwd=CHECKOUT,
    )
    require(json.loads(replay) == receipt and supervisor("handover-read") == initial,
            "capture replay changed the published receipt or approved checkpoint")
    ref = receipt["evidence"]
    artifact = (evidence / ref["path"]).read_bytes()
    require(json.loads(artifact.splitlines()[0])["branch"] == "refs/heads/approved"
            and marker.encode() not in artifact, "native projection lacks branch-qualified metadata-only evidence")
    flags += ("--expect-sequence", str(receipt["checkpoint_sequence"]))
    expected = {**initial["handover"]["checkpoint"], "assignments": [assignment], "evidence": [ref]}
    proposal = supervisor("cloud-capture-propose", *flags, data=published)
    require(proposal == expected and supervisor("handover-read") == initial,
            "native capture proposal changed the approved checkpoint")
    attached = supervisor("cloud-capture-attach", *flags, "--approve", data=published)
    require(attached == {"holder": CLOUD, "generation": 1, "sequence": receipt["checkpoint_sequence"] + 1,
                         "enrollment": enrolled["id"], "evidence_id": ref["id"]},
            "approved native capture did not attach once to the seed checkpoint")
    verified = supervisor("handover-context", "--artifact-root", str(evidence))
    require(verified["handover"]["checkpoint"] == expected
            and verified["handover"]["sequence"] == attached["sequence"]
            and verified["verification"] == {
                "plan": {"status": "verified"},
                "evidence": {ref["id"]: {"status": "verified", "session": session,
                                        "assistant_events": receipt["assistant_events"]}},
            }, "native capture could not be verified after explicit attachment")
    return verified


def probe(check_only):
    require(Path.home() == HOME and ROOT == Path("/hos"), "preflight requires the disposable Bubblewrap profile")
    if not check_only:
        require(CREDENTIALS.is_file() and os.statvfs(CREDENTIALS).f_flag & os.ST_RDONLY,
                "preflight requires the approved read-only credentials mount")
    version = command("Claude version", ("/claude", "--version"))
    require(version == VERSION, "preflight requires the pinned Claude Code 2.1.345")
    if check_only:
        return {"claude": version, "private_envelope_checked": True, "provider_turns": 0}
    CHECKOUT.mkdir(mode=0o700)
    evidence = Path("/scratch/initial/evidence")
    evidence.mkdir(parents=True, mode=0o700)
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "HOS_SUPERVISOR_STATE_DIR": "/scratch/supervisor", "HOS_SUPERVISOR_AUTO_FAILOVER": "1",
           "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_HANDOVER_ARTIFACT_ROOT": str(evidence)}

    def supervisor(*args, data=None):
        output = command(f"controller {args[0]}",
                         (sys.executable, "-I", "-B", str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, *args),
                         env=env, cwd=CHECKOUT, data=data)
        return json.loads(output) if output else None

    def git(*args):
        return command("private Git checkout",
                       ("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid", *args),
                       env=env, cwd=CHECKOUT)

    plan = (f"# Private authenticated handback\n\n- [~] Review the pending report {{#{TASK}}}\n"
            f"  by: {ASSIGNMENT}\n").encode()
    (CHECKOUT / "PLAN.md").write_bytes(plan)
    (evidence / "PLAN.md").write_bytes(plan)
    git("init", "--quiet", "--initial-branch=approved")
    git("add", "PLAN.md")
    git("commit", "--quiet", "-m", "Approved private resume checkout")
    revision = git("rev-parse", "HEAD")
    plan_digest = hashlib.sha256(plan).hexdigest()
    session = str(uuid.uuid4())
    marker = "HOS-" + uuid.uuid4().hex
    report, body = "private-authenticated-report", "The private reviewer left an exact pending report."
    checkpoint = {
        "repository": "fixture/hos", "revision": revision, "branch": "refs/heads/approved",
        "plan": {"path": "PLAN.md", "sha256": plan_digest},
        "tasks": [{"id": TASK, "title": "Review pending report", "state": "active",
                   "acceptance": ["Read the verified checkpoint and acknowledge the exact report."]}],
        "assignments": [{"name": ASSIGNMENT, "task": TASK, "source": "claude", "session": None}],
        "pending_decisions": [], "evidence": [],
    }
    supervisor("init", "--holder", CLOUD)
    initial = supervisor("handover-save", "--holder", CLOUD, "--generation", "1", "--expect-sequence", "0",
                         "--checkout", str(CHECKOUT), data=json.dumps(checkpoint))
    provider_root = HOME / ".claude/projects/-scratch-resume-checkout"
    provider_root.mkdir(parents=True, mode=0o700)
    enrolled = supervisor("cloud-session-enroll", "--holder", CLOUD, "--generation", "1", "--source", "claude",
                          "--expect-sequence", str(initial["sequence"]), "--task", TASK, "--assignment", ASSIGNMENT,
                          "--repo", str(CHECKOUT), "--worktree", str(CHECKOUT), "--provider-root", str(provider_root),
                          "--approve")
    original = supervisor("handover-read")
    manifest = evidence.parent / "launch.json"
    with os.fdopen(os.open(manifest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        json.dump({"project": PROJECT, "holder": CLOUD, "provider": "claude", "generation": 1,
                   "state_dir": env["HOS_SUPERVISOR_STATE_DIR"], "worktree": str(CHECKOUT),
                   "evidence_root": str(evidence), "enrollment": enrolled["id"], "capture_on_close": True}, stream)
    settings = command("native enrollment hook settings",
                       (sys.executable, "-I", "-B", str(SCRIPTS / "hos-cloud-session-hook"),
                        "--manifest", str(manifest), "--claude-settings"), env=env, cwd=CHECKOUT)
    seed = command("authenticated Claude seed turn",
                              ("/claude", "--print", "--output-format", "json", "--model", MODEL,
                               "--tools", "", "--setting-sources", "", "--strict-mcp-config",
                               "--mcp-config", '{"mcpServers":{}}', "--session-id", session,
                               "--settings", settings, "--", f"Use no tools. Reply with this exact marker: {marker}"),
                              env=env, cwd=CHECKOUT, timeout=45, native_json=True)
    require(seed.get("is_error") is False and seed.get("session_id") == session
            and seed.get("result", "").strip() == marker, "authenticated seed did not persist the intended reply")
    transcript = provider_root / (session + ".jsonl")
    inode, before = transcript.stat().st_ino, transcript.read_bytes()
    require(before.endswith(b"\n") and marker.encode() in before, "private seed transcript was not persisted")
    attached = attach_seed_capture(supervisor, env, original, enrolled, session, evidence, marker)
    checkpoint = attached["handover"]["checkpoint"]

    # This remains a private controller transition. Claude sees no simulated provider errors.
    exhausted = supervisor("signal", "--source", "claude", "--kind", "quota_exhausted",
                           "--dedupe", "synthetic-authenticated-handback-exhaustion")
    attempt = supervisor("activation-reserve", "--source", "claude", "--cloud-holder", CLOUD, "--generation", "1",
                         "--local-holder", LOCAL, "--signal-id", str(exhausted["id"]), "--lanes",
                         '{"gpu":{"state":"ready","qualified":true,"profile":"q8"}}')["attempt"]
    receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
    supervisor("activation-finalize", "--receipt",
               json.dumps(dict(receipt, outcome="ready", terminal="fixture-local-terminal")))
    saved = supervisor("handover-save", "--holder", LOCAL, "--generation", "2", "--checkout", str(CHECKOUT),
                       "--expect-sequence", str(attached["handover"]["sequence"]), data=json.dumps(checkpoint))
    supervisor("report", "--worker", "local-reviewer", "--id", report, "--text", body)
    recovery = supervisor("signal", "--source", "claude", "--kind", "quota_recovered",
                          "--dedupe", "synthetic-authenticated-handback-recovery",
                          "--expect-exhausted", str(exhausted["id"]))
    common = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", str(saved["sequence"]))
    supervisor("handback-stage", *common, "--holder", LOCAL, "--recovery-signal", str(recovery["id"]),
               "--pending", "preserve", "--approve")
    claimed = supervisor("handback-claim", *common, "--holder", CLOUD, "--approve")
    require(claimed["owner"]["holder"] == CLOUD and claimed["owner"]["generation"] == 3, "unexpected handback owner")
    approved = supervisor("cloud-session-resume-check", "--source", "claude", "--holder", CLOUD,
                          "--generation", "3", "--attempt", attempt["id"], "--expect-sequence",
                          str(saved["sequence"]), "--approve")
    require(approved["session"] == session and approved["enrollment"] == enrolled["id"],
            "controller did not approve the original startup enrollment")
    handover = supervisor("handover-context", "--artifact-root", str(evidence))
    require(handover["handover"]["checkpoint"] == checkpoint and handover["verification"] == attached["verification"],
            "handover changed the explicitly attached seed evidence")
    prompt = ("Call hos_handover with verify=true. Then call hos_inbox with unacked=true. "
              "Acknowledge the single report ID returned by the inbox using hos_ack. "
              "After all three succeed, reply with only the exact marker from your first assistant reply.")
    resumed = command("authenticated Claude operator resume",
                                 (sys.executable, "-I", "-B", str(SCRIPTS / "hos-cloud-resume"), "--project", PROJECT,
                                  "--holder", CLOUD, "--generation", "3", "--attempt", attempt["id"],
                                  "--expect-sequence", str(saved["sequence"]), "--artifact-root", str(evidence),
                                  "--approve", "--claude", "/claude", "--model", MODEL, "--prompt", prompt),
                                 env=env, cwd=CHECKOUT, timeout=100, native_json=True)
    require(resumed.get("is_error") is False and resumed.get("session_id") == session
            and resumed.get("result", "").strip() == marker, "authenticated resume did not recover the seed reply")
    after = transcript.read_bytes()
    require(transcript.stat().st_ino == inode and after.startswith(before) and len(after) > len(before),
            "authenticated resume did not extend the original native transcript")
    verify_resume_tools(after[len(before):], handover=handover, report=report, body=body)
    acknowledged, = supervisor("inbox")
    require(acknowledged["id"] == report and acknowledged["acked_by"] == CLOUD
            and acknowledged["acked_generation"] == 3 and supervisor("inbox", "--unacked") == [],
            "the exact native report acknowledgement did not persist at generation three")
    final = supervisor("handover-context", "--artifact-root", str(evidence))
    require(final["handover"] == handover["handover"] and final["verification"] == handover["verification"],
            "the authenticated turn changed the approved checkpoint")
    return {"claude": version, "model": MODEL, "authenticated_provider": "claude_code_default",
            "provider_turns": 2, "quota_and_local_takeover": "synthetic_private_controller",
            "same_native_session_and_rollout": True, "prior_seed_reply_recalled": True,
            "scoped_native_tools_verified": TOOLS, "durable_ack_generation": 3,
            "approved_checkpoint_verified": True, "native_seed_capture_attached_and_verified": True}


def private_credential_fd(path):
    require(path.is_absolute() and path.resolve(strict=True) == path, "use a canonical absolute credentials file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) & 0o077 == 0,
                "the selected credentials file must be a private operator-owned regular file")
        return fd
    except BaseException:
        os.close(fd)
        raise


def outer(args):
    require(args.claude.is_absolute(), "use an absolute Claude Code executable path")
    bwrap = shutil.which("bwrap")
    require(bwrap is not None, "Bubblewrap is required")
    with tempfile.TemporaryDirectory(prefix="hos-claude-auth-envelope-") as directory:
        passwd = Path(directory) / "passwd"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/scratch/fixture-home:/bin/sh\n")
        argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-ipc",
                "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/scratch",
                "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
                "--ro-bind", str(ROOT), "/hos", "--ro-bind", str(args.claude.resolve(strict=True)), "/claude",
                "--dir", str(HOME), "--dir", str(CREDENTIALS.parent), "--setenv", "HOME", str(HOME),
                "--setenv", "LANG", "C.UTF-8", "--setenv", "PATH", "/usr/bin:/bin", "--chdir", "/scratch"]
        if args.check_only:
            argv.append("--unshare-net")
            fd = None
        else:
            trust_paths = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem")
            trust = next((Path(p).resolve(strict=True) for p in trust_paths if Path(p).is_file()), None)
            require(trust is not None, "no system TLS trust bundle found")
            argv.extend(("--ro-bind", str(trust), "/etc/hos-ca.crt", "--setenv", "SSL_CERT_FILE", "/etc/hos-ca.crt",
                         "--setenv", "NODE_EXTRA_CA_CERTS", "/etc/hos-ca.crt",
                         "--ro-bind", str(Path("/etc/resolv.conf").resolve(strict=True)), "/etc/resolv.conf",
                         "--ro-bind", "/etc/hosts", "/etc/hosts",
                         "--setenv", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1",
                         "--setenv", "CLAUDE_CODE_MAX_RETRIES", "0", "--setenv", "API_TIMEOUT_MS", "30000"))
            fd = private_credential_fd(args.credentials)
            argv.extend(("--ro-bind", f"/proc/self/fd/{fd}", str(CREDENTIALS)))
        try:
            argv.extend(("--", "/usr/bin/python3", "-I", "-B", f"/hos/tests/fixtures/{Path(__file__).name}",
                         "--private-probe", "check" if args.check_only else "live"))
            status = subprocess.run(argv, timeout=165, stderr=subprocess.DEVNULL,
                                    pass_fds=(fd,) if fd is not None else ()).returncode
            if status < 0:
                raise RuntimeError("private Claude envelope was interrupted")
            return status
        finally:
            if fd is not None:
                os.close(fd)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude", type=Path, help="absolute Claude Code 2.1.345 executable")
    parser.add_argument("--credentials", type=Path, help="canonical private OAuth credentials file to bind read-only")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--approve-two-turns", action="store_true", help="explicitly approve live seed and handback turns")
    mode.add_argument("--check-only", action="store_true", help="check the private envelope without credentials or network")
    mode.add_argument("--private-probe", choices=("check", "live"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.private_probe is None:
        if args.claude is None:
            parser.error("--claude is required")
        if args.approve_two_turns != (args.credentials is not None):
            parser.error("provide --credentials only with --approve-two-turns")
    try:
        if args.private_probe is not None:
            print(json.dumps(probe(args.private_probe == "check"), indent=2))
            return 0
        return outer(args)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        if args.private_probe is not None:
            print(json.dumps({"authenticated_handback_passed": False, "error": detail}))
        else:
            print(f"Claude authenticated handback: {detail}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
