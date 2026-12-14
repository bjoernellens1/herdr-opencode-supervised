"""Use the native Codex launcher to acknowledge one physical Pi report."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
PROMPT = "Read the approved checkpoint and pending report, then acknowledge the exact report."


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def private_json(path, value):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
        json.dump(value, stream)


def invoke(phase, root, installed, codex, **request):
    bwrap = shutil.which("bwrap")
    require(bwrap is not None, "native Codex acknowledgment requires Bubblewrap")
    if phase == "seed":
        (root / "codex-tmp").mkdir(mode=0o700)
        (root / "codex-evidence").mkdir(mode=0o700)
        (root / "codex-passwd").write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::{root / 'codex-home'}:/bin/sh\n")
        hooks = []
        for event, flag in (("startup", "--codex-manifest-env"), ("resume", "--codex-resume-manifest-env")):
            command = shlex.join(("/usr/bin/python3", "-I", "-B", str(installed / "hos-cloud-session-hook"), flag))
            hooks.append({"matcher": event, "hooks": [{"type": "command", "command": command, "timeout": 3}]})
        private_json(root / "codex-hooks.json", {"hooks": {"SessionStart": hooks}})
    home = root / "codex-home"
    network = os.readlink("/proc/self/ns/net")
    arguments = [bwrap, "--unshare-pid", "--unshare-ipc", "--unshare-net", "--die-with-parent", "--new-session",
                 "--clearenv", "--proc", "/proc", "--dev", "/dev", "--dir", "/dev/shm", "--tmpfs", "/tmp",
                 "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                 "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(root / "codex-passwd"), "/etc/passwd",
                 "--ro-bind", str(root / "codex-hooks.json"), "/etc/codex/hooks.json",
                 "--bind", str(root), str(root), "--ro-bind", str(installed), str(installed),
                 "--ro-bind", str(ROOT), "/benchmark", "--ro-bind", str(codex.resolve(strict=True)), "/codex",
                 "--setenv", "HOME", str(home), "--setenv", "CODEX_HOME", str(home / ".codex"),
                 "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
                 "--setenv", "TMPDIR", str(root / "codex-tmp"), "--setenv", "GIT_CONFIG_NOSYSTEM", "1",
                 "--setenv", "GIT_CONFIG_GLOBAL", "/dev/null", "--setenv", "HOS_SUPERVISOR_POLICY", "auto-failover",
                 "--setenv", "HOS_SUPERVISOR_STATE_DIR", str(root / "supervisor"), "--chdir", str(root / "repo"),
                 "--", "/usr/bin/python3", "-B", "/benchmark/docs/bench/gufo-managed-codex-ack.py",
                 phase, str(root), str(installed), network]
    outcome = subprocess.run(arguments, text=True, input=json.dumps(request), capture_output=True, timeout=100)
    require(outcome.returncode == 0, f"private native Codex {phase} failed: {outcome.stderr.strip()[-900:]}")
    return json.loads(outcome.stdout)


def acknowledge(root, installed, state, server, request, command, model, answer, once_launches):
    seed = request["seed"]
    path = Path(seed["rollout"])
    info, original = path.stat(), path.read_bytes()
    require([info.st_dev, info.st_ino] == seed["inode"] and len(original) == seed["bytes"]
            and hashlib.sha256(original).hexdigest() == seed["sha256"], "the original native Codex rollout changed before the claim")
    flags = ("--holder", request["holder"], "--generation", "3", "--attempt", request["attempt"],
             "--expect-sequence", str(request["sequence"]), "--approve")
    approval = json.loads(command(sys.executable, "-B", installed / "hos-supervisor", "--project", request["project"],
                                  "cloud-session-resume-check", "--source", "codex", *flags))
    require(approval["session"] == seed["session"] and approval["enrollment"] == request["enrollment"],
            "approved resume does not identify the original native Codex session")
    server.phase, server.operator_scope = "resume", approval
    server.operator_observed, server.launch_temp = None, root / "codex-tmp"
    server.supervisor_state, server.once, server.report_id = state, True, request["pending_reports"][-1]["id"]
    raw = command(sys.executable, "-B", installed / "hos-cloud-resume", "--project", request["project"], *flags,
                  "--codex", "/codex", "--model", model, "--artifact-root", root / "repo", "--once", "--prompt", PROMPT)
    records = list(map(json.loads, raw.splitlines()))
    end, final = path.stat(), path.read_bytes()
    require(server.error is None and server.posts == server.requests == server.step == 4
            and server.operator_observed is not None
            and any(row.get("thread_id") == seed["session"] for row in records)
            and any(row.get("item", {}).get("text") == answer for row in records)
            and [end.st_dev, end.st_ino] == seed["inode"] and final.startswith(original) and len(final) > len(original)
            and not list(server.launch_temp.glob("hos-codex-resume-*")), "native Codex did not append the acknowledged resume")
    (reservation,) = once_launches(state, request["project"])
    expected = (3, request["holder"], "codex", request["attempt"], request["sequence"], request["enrollment"], seed["session"])
    require(reservation[:-2] == expected, "the native launch reservation did not match the approved handback")
    with closing(sqlite3.connect((state / "supervisor.db").as_uri() + "?mode=ro", uri=True)) as database:
        continuation = database.execute(
            "SELECT generation, attempt, checkpoint_sequence, enrollment, original_generation "
            "FROM cloud_session_continuations WHERE project=?", (request["project"],)
        ).fetchall()
    require(continuation == [(3, request["attempt"], request["sequence"], request["enrollment"], 1)],
            "the native Codex hook did not durably attest the original enrollment")
    return {"native_codex_session": seed["session"], "native_codex_same_rollout_inode": True,
            "native_codex_attested_generation": 3, "native_codex_acknowledged_report": server.report_id,
            "native_codex_scripted_requests": seed["scripted_requests"] + server.requests}


def child(phase, root, installed, outside, request):
    require(os.readlink("/proc/self/ns/net") != outside and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "native Codex acknowledgment requires credential-free private loopback and no accelerator devices")
    sys.path.insert(0, str(ROOT / "tests/fixtures"))
    from private_codex_attested_resume import REPLY, ResumeResponses, once_launches
    from private_cloud_session_lifecycle import CODEX_ANSWER, CODEX_MODEL, CODEX_PROMPT, provider

    profile, checkout, state = Path(os.environ["CODEX_HOME"]), root / "repo", root / "supervisor"
    require(profile == root / "codex-home/.codex" and not (profile / "auth.json").exists(), "unexpected native credentials")

    def command(*argv, extra_env=None):
        result = subprocess.run(argv, cwd=checkout, env={**os.environ, **(extra_env or {})},
                                capture_output=True, text=True, timeout=70)
        require(result.returncode == 0, f"private {Path(argv[0]).name} exited {result.returncode}: {result.stderr[-500:]}")
        return result.stdout.strip()

    class SameLedgerResponses(ResumeResponses):
        def require_tool_result(self, previous, step):
            outputs = [previous] if isinstance(previous, str) else [item["text"] for item in previous if "text" in item]
            result, = [json.loads(value) for value in outputs if value.lstrip().startswith(("{", "["))]
            if step == 1:
                require(result["handover"]["checkpoint"] == request["checkpoint"] and result["owner"]["generation"] == 3
                        and result["verification"] == {"plan": {"status": "verified"}, "evidence": {}},
                        "native Codex did not receive the exact generation-3 checkpoint")
            elif step == 2:
                require(result == request["pending_reports"], "native inbox did not preserve the exact two pending Pi reports")
            else:
                require(result == {"id": self.server.report_id, "acked": True}, "native Codex did not acknowledge the exact Pi report")

    version = command("/codex", "--version")
    require(version in ("codex-cli 0.177.1", "codex-cli 0.177.3", "codex-cli 0.177.4"), "Codex CLI version is not qualified")
    with provider(SameLedgerResponses) as server:
        server.phase, server.posts, server.step, server.error = "seed", 0, 0, None
        server.allow_title, server.fenced = False, False
        config = profile / "config.toml"
        config.write_text(f'''model = "{CODEX_MODEL}"
model_provider = "private_fixture"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
check_for_update_on_startup = false
[projects."{checkout}"]
trust_level = "trusted"
[model_providers.private_fixture]
name = "Private scripted HOS checkpoint and acknowledgment"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
[mcp_servers.hos]
command = "/usr/bin/false"
enabled = false
[mcp_servers.hos.tools.hos_ack]
approval_mode = "approve"
''')
        if phase == "seed":
            directory = root / "codex-seed"
            directory.mkdir(mode=0o700)
            manifest = directory / "launch.json"
            private_json(manifest, {"project": request["project"], "holder": request["holder"], "provider": "codex",
                                    "generation": 1, "worktree": str(checkout), "state_dir": str(state),
                                    "evidence_root": str(root / "codex-evidence"), "enrollment": request["enrollment"]})
            raw = command("/codex", "exec", "--json", CODEX_PROMPT,
                          extra_env={"HOS_CODEX_SESSION_MANIFEST": str(manifest)})
            records = list(map(json.loads, raw.splitlines()))
            session, = [row["thread_id"] for row in records if row.get("type") == "thread.started"]
            require(server.posts == server.requests == 1
                    and any(row.get("item", {}).get("text") == CODEX_ANSWER for row in records), "native Codex seed did not finish")
            rollout, = (profile / "sessions").rglob(f"*{session}.jsonl")
            data, info = rollout.read_bytes(), rollout.stat()
            return {"session": session, "rollout": str(rollout), "inode": [info.st_dev, info.st_ino],
                    "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "scripted_requests": server.requests}
        return acknowledge(root, installed, state, server, request, command, CODEX_MODEL, REPLY, once_launches)


if __name__ == "__main__":
    phase, root_path, installed_path, outside = sys.argv[1:]
    try:
        print(json.dumps(child(phase, Path(root_path), Path(installed_path), outside, json.load(sys.stdin))))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error))
