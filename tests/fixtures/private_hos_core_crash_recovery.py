#!/usr/bin/env python3
"""Crash a private Herdr core or terminal holder while a HOS activation is pending."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

from private_hc_routing import core_env, fail_unless


REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
PROJECT, CLOUD, LOCAL = "hos-core-crash", "claude:private-crash", "local-supervisor"
ACTIVATION = SCRIPTS / "hos-activate"


def wait_for(predicate, diagnostic, seconds=6):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(0.025)
    raise RuntimeError(diagnostic)


def live_start(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except FileNotFoundError:
        return None
    return fields[19] if fields[0] != "Z" else None


def install_candidate(root, checkout, env, *, survive_holder=False):
    runtime = Path(env["XDG_RUNTIME_DIR"]) / "hos"
    runtime.mkdir(mode=0o700)
    worktree_key = hashlib.sha1(os.fsencode(checkout), usedforsecurity=False).hexdigest()[:16]
    locks = [runtime / "agent-gpu.lock", runtime / f"wt-{worktree_key}.lock"]
    child = root / "candidate.py"
    marker, finished = root / "candidate-started.json", root / "candidate-finish"
    child.write_text(f"""import fcntl
import json
import os
from pathlib import Path
import signal
import time

if {survive_holder!r}:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
locks = [open(path, "a") for path in {list(map(str, locks))!r}]
for lock in locks:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
with open({str(marker)!r}, "x") as stream:
    json.dump({{"pid": os.getpid(), "cwd": os.getcwd()}}, stream)
    stream.flush()
    os.fsync(stream.fileno())
stop = Path({str(finished)!r})
deadline = time.monotonic() + 30
while not stop.exists():
    if time.monotonic() >= deadline:
        raise RuntimeError("fixture did not finish candidate")
    time.sleep(0.025)
""")
    return child, marker, finished, locks


def lock_held(path):
    with path.open("r+") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def launcher_command(child):
    # Leave reservation, intent writes, Herdr RPC, leases and reconciliation real.
    # Substitute a marker process and avoid model availability/memory checks.
    wrapper = """
import runpy
import sys

main = runpy.run_path(sys.argv[1])["main"]
api = main.__globals__
real_load_hos = api["load_hos"]
def load_hos():
    hos = real_load_hos()
    hos.require_local_gpu_model = lambda: None
    hos.check_memory = lambda *args: None
    return hos

api["load_hos"] = load_hos
api["launch_argv"] = lambda *args: [sys.executable, "-B", sys.argv[2]]
sys.exit(main(sys.argv[3:]))
"""
    return [sys.executable, "-B", "-c", wrapper, str(ACTIVATION), str(child)]


def seal_checkpoint(checkout, revision, ctl):
    task = "crash-reconcile"
    evidence = checkout / "review.txt"
    checkpoint = {
        "repository": "fixture/hos",
        "revision": revision,
        "plan": {"path": "PLAN.md", "sha256": hashlib.sha256((checkout / "PLAN.md").read_bytes()).hexdigest()},
        "tasks": [{"id": task, "title": "Recover the pending launch", "state": "active",
                   "acceptance": ["Preserve the exact candidate and approved checkpoint through core restart."]}],
        "assignments": [{"name": "cloud-fixture", "task": task, "source": "claude", "session": None}],
        "pending_decisions": [{"id": "candidate-review", "task": task, "question": "Did the pending candidate stop?"}],
        "evidence": [{"id": "review", "task": task, "kind": "artifact", "source": "host",
                      "path": evidence.name, "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                      "session": None}],
    }
    pin = ("--holder", CLOUD, "--generation", "1")
    saved = ctl("handover-save", *pin, "--expect-sequence", "0", data=json.dumps(checkpoint))
    fail_unless(saved["sequence"] == 1, "failed to seal the initial checkpoint")
    ctl("report", "--id", "fixture-acknowledged", "--worker", "fixture-worker", "--text", "Original proof verified.")
    ctl("report", "--id", "fixture-pending", "--worker", "fixture-worker", "--text", "Candidate exit still pending.")
    ctl("ack", "fixture-acknowledged", *pin)


def probe(hc, outside_netns, outside_pidns, *, holder_loss=False):
    fail_unless(outside_netns != os.readlink("/proc/self/ns/net")
                and outside_pidns != os.readlink("/proc/self/ns/pid")
                and {name for _, name in socket.if_nameindex()} == {"lo"}
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "the crash fixture needs private PID and loopback namespaces and no accelerator nodes")
    with tempfile.TemporaryDirectory(prefix="hos-core-crash-") as directory, contextlib.ExitStack() as stack:
        root = Path(directory)
        env = core_env(root / "native", hc)
        state, host_env = root / "supervisor", root / "host.env"
        env.update(HOS_HC=hc, HOS_SUPERVISOR_STATE_DIR=str(state), HOS_HOST_ENV=str(host_env),
                   HOS_SUPERVISOR_POLICY="auto-failover", HOS_SUPERVISOR_PROJECT=PROJECT,
                   HOS_SUPERVISOR_ID=CLOUD, HOS_SUPERVISOR_GEN="1")
        host_env.write_text("HOS_GPU_QUANTIZATION=q8\nHOS_FAILOVER_GPU_QUALIFIED=1\n")

        repository, checkout = root / "repo", root / "worktree"
        repository.mkdir()

        def run(*command, data=None, expect=0):
            result = subprocess.run(command, input=data, capture_output=True, text=True, env=env, cwd=repository,
                                    timeout=10)
            fail_unless(result.returncode == expect,
                        f"private {Path(command[0]).name} exited {result.returncode}: {result.stderr[:400]}")
            return result.stdout

        def native(*args):
            return json.loads(run(hc, "--json", *args))

        def ctl(*args, data=None, expect=0):
            output = run(sys.executable, "-B", str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, *args,
                         data=data, expect=expect)
            return json.loads(output) if output else None

        def custody():
            context = ctl("handover-context", "--artifact-root", str(checkout))
            return {key: value for key, value in context.items() if key != "owner"}, ctl("inbox")

        run("git", "init", "-q")
        (repository / "PLAN.md").write_text("# Private crash fixture\n")
        (repository / "review.txt").write_text("The approved checkout and fixture result must survive restart.\n")
        run("git", "add", "PLAN.md", "review.txt")
        run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-qm", "Fixture checkpoint")
        run("git", "worktree", "add", "--detach", str(checkout))
        revision = run("git", "rev-parse", "HEAD").strip()
        ctl("init", "--holder", CLOUD)
        seal_checkpoint(checkout, revision, ctl)
        context_before, reports_before = custody()
        fail_unless(context_before["verification"] == {
            "plan": {"status": "verified"}, "evidence": {"review": {"status": "verified"}},
        }, "checkpoint artifacts did not verify before crash")
        acknowledged, pending = reports_before
        fail_unless((acknowledged["id"], acknowledged["acked_by"], acknowledged["acked_generation"])
                    == ("fixture-acknowledged", CLOUD, 1)
                    and (pending["id"], pending["acked_by"], pending["acked_generation"])
                    == ("fixture-pending", None, None),
                    "the original acknowledged and pending reports were not distinct")
        event = {"hook_event_name": "StopFailure", "session_id": "private-crash-fixture", "error": "rate_limit"}
        run(sys.executable, "-B", str(SCRIPTS / "hos-quota-hook"), "claude", "--pinned", data=json.dumps(event))
        exhausted, = ctl("signals", "--source", "claude")
        fail_unless(exhausted["kind"] == "quota_exhausted", "pinned quota event was not recorded")

        version = run(hc, "-V").strip()
        if holder_loss:
            fail_unless(version == "hc 0.1.23", "holder-loss evidence requires the pinned Herdr-core 0.1.23 CLI")
        native("server", "start")
        stack.callback(native, "server", "stop")
        fail_unless(Path(env["HC_SOCKET"]).is_socket(), "Herdr did not bind the private socket")
        candidate, marker, finish, locks = install_candidate(root, checkout, env, survive_holder=holder_loss)
        watch = (*launcher_command(candidate), "--project", PROJECT, "watch", "--source", "claude",
                 "--cloud-holder", CLOUD, "--generation", "1", "--local-holder", LOCAL,
                 "--worktree", str(checkout), "--revision", revision, "--wait", "20",
                 "--watch-timeout", "20", "--poll-interval", "1")
        with subprocess.Popen(watch, cwd=repository, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as launcher:
            try:
                wait_for(lambda: marker.is_file() and marker.stat().st_size > 0, "native candidate did not start")
                attempt = ctl("activation-status")
                path = state / "launches" / (attempt["id"] + ".json")

                def submitted():
                    raw = path.read_bytes()
                    value = json.loads(raw)
                    return value if value["phase"] == "submitted" and value["terminal"] else None

                intent = wait_for(submitted, "launcher did not persist the exact submitted terminal")
                intent_before = path.read_bytes()
                address = intent["terminal"]
                terminal = native("get", address)
                before = native("server", "status")
                marker_before = marker.read_bytes()
                fail_unless(attempt["state"] == "reserved" and attempt["signal_id"] == exhausted["id"]
                            and intent["verified_feed"] is True and intent["core"] == before["core"]["id"]
                            and terminal["argv"] == intent["argv"] and terminal["labels"]["hos-activation"] == attempt["id"]
                            and terminal["state"] == "live" and all(map(lock_held, locks))
                            and json.loads(marker_before) == {"pid": terminal["pid"], "cwd": str(checkout)},
                            "the pending activation was not bound to the exact live native candidate")
                launcher.kill()
                output, errors = launcher.communicate(timeout=5)
                fail_unless(launcher.returncode == -signal.SIGKILL and not output and not errors,
                            "launcher did not die before its final reply")
            finally:
                if launcher.poll() is None:
                    launcher.kill()
                    launcher.communicate(timeout=5)

        original_pid, worker_pid = before["pid"], terminal["pid"]
        worker_start = live_start(worker_pid)
        fail_unless(original_pid > 1 and original_pid != worker_pid and worker_start
                    and live_start(original_pid), "private core or candidate disappeared before the fault")
        fields = ("address", "argv", "created_ms", "cwd", "keep", "labels", "name", "pid")

        def same_terminal(row):
            return all(row[key] == terminal[key] for key in fields)

        if holder_loss:
            original_holder = before["holder"]
            fail_unless(before["holders"] == [original_holder] and original_holder["terminals"] == 1,
                        "candidate was not the sole terminal of the original private holder")
            holder_pid = original_holder["pid"]
            holder_start, core_start = live_start(holder_pid), live_start(original_pid)
            fail_unless(holder_pid > 1 and len({holder_pid, original_pid, worker_pid}) == 3 and holder_start and core_start,
                        "cannot identify the exact live terminal holder independently of the core and candidate")
            fail_unless(native("server", "status")["holder"] == original_holder and live_start(holder_pid) == holder_start,
                        "native holder changed before the injected loss")
            os.kill(holder_pid, signal.SIGKILL)
            wait_for(lambda: not live_start(holder_pid), "original terminal holder survived SIGKILL")
            historical = wait_for(lambda: row if (row := native("get", address))["state"] == "finished" else None,
                                  "native core did not record the lost holder")
            no_holder = native("server", "status")
            fail_unless(no_holder["pid"] == original_pid and no_holder["core"]["id"] == before["core"]["id"]
                        and live_start(original_pid) == core_start and no_holder["holder"] is None
                        and same_terminal(historical) and historical["reason"] == "holder_lost"
                        and historical["exit_code"] is None and historical["signal"] is None
                        and live_start(worker_pid) == worker_start and all(map(lock_held, locks)),
                        "holder loss did not preserve the exact historical terminal and live candidate proof")
        else:
            os.kill(original_pid, signal.SIGKILL)
            wait_for(lambda: not live_start(original_pid), "original private core survived SIGKILL")
            restarted = native("server", "start")
            restored = native("get", address)
            fail_unless(restarted["pid"] != original_pid and restarted["core"]["id"] == before["core"]["id"]
                        and restarted["holder"]["instance"] == before["holder"]["instance"]
                        and same_terminal(restored) and restored["state"] == terminal["state"]
                        and live_start(worker_pid) == worker_start and all(map(lock_held, locks)),
                        "the restarted core did not reattach the same candidate and terminal holder")
        fail_unless(path.read_bytes() == intent_before and custody() == (context_before, reports_before),
                    "native crash altered the launch intent, checkpoint, or report custody")

        reconcile = (sys.executable, "-B", str(ACTIVATION), "--project", PROJECT,
                     "reconcile", "--attempt", attempt["id"], "--wait", "0")
        uncertain = json.loads(run(*reconcile))
        retry_watch = json.loads(run(*watch))
        fail_unless(uncertain["state"] == "needs_reconciliation" and uncertain["terminal"] == address
                    and retry_watch == {"status": "idle", "reason": "owner_changed"},
                    "the restarted watcher adopted or relaunched an unready candidate")
        ctl("check", "--holder", CLOUD, "--generation", "1", expect=3)
        ctl("check", "--holder", LOCAL, "--generation", "2", expect=3)
        ctl("transfer", "--to", "codex:successor", expect=4)

        if holder_loss:
            control = native("run", "--bg", "--no-parent", "--no-notify", "--name", "private-holder-control",
                             "--cwd", str(root), "--", "/usr/bin/sleep", "15")
            replacement = native("server", "status")
            native_control = native("get", control["address"])
            fail_unless(replacement["pid"] == original_pid and replacement["core"]["id"] == before["core"]["id"]
                        and replacement["holder"]["instance"] != original_holder["instance"]
                        and replacement["holder"]["pid"] != holder_pid and replacement["holder"]["terminals"] == 1
                        and native_control["address"] != address and native_control["state"] == "live"
                        and "hos-activation" not in native_control["labels"], "control terminal did not bind a fresh unapproved holder")
            finish.touch()
            wait_for(lambda: not live_start(worker_pid), "orphaned candidate did not exit after its private release")
            fail_unless(not any(map(lock_held, locks)),
                        "candidate did not release its exact worker and worktree locks")
            last = native("get", address)
            replays = [json.loads(run(*reconcile)) for _ in range(2)]
            watched_again = json.loads(run(*watch))
            final = ctl("owner")
            events = [row["event"] for row in ctl("journal", "--tail", "100")]
            candidates = native("ls", "--all", "--label", f"hos-activation={attempt['id']}")["terminals"]
            fail_unless(same_terminal(last) and last["reason"] == "holder_lost"
                        and last["exit_code"] is None and last["signal"] is None
                        and replays == [uncertain, uncertain]
                        and watched_again == {"status": "idle", "reason": "owner_changed"}
                        and (final["holder"], final["generation"], final["state"], final["pending_holder"])
                        == (CLOUD, 2, "activation_pending", LOCAL)
                        and [row["address"] for row in candidates] == [address]
                        and events.count("activation_reserved") == events.count("activation_needs_reconciliation") == 1
                        and not {"activation_active", "activation_rolled_back"}.intersection(events)
                        and marker.read_bytes() == marker_before and path.read_bytes() == intent_before
                        and custody() == (context_before, reports_before),
                        "holder loss fabricated native exit evidence, changed custody, or duplicated launch")
            ctl("check", "--holder", CLOUD, "--generation", "1", expect=3)
            ctl("check", "--holder", LOCAL, "--generation", "2", expect=3)
            ctl("transfer", "--to", "codex:successor", expect=4)
            return {"hc": version, "launcher_killed_before_reply": True, "same_native_core": True,
                    "terminal_holder_killed": True, "replacement_holder_is_distinct": True,
                    "original_candidate_survived_holder_loss": True, "candidate_locks_released_after_exit": True,
                    "native_terminal_finish_reason": last["reason"], "native_exit_status_verified": False,
                    "original_terminal": address, "unrelated_terminal": native_control["address"],
                    "launch_intent_preserved": True, "verified_checkpoint_preserved": True,
                    "reports_preserved": len(reports_before), "both_holders_fenced": True, "native_launches": len(candidates),
                    "activation_state_after_reconcile": uncertain["state"], "automatic_rollback": False}

        finish.touch()
        done = wait_for(lambda: row if (row := native("get", address))["state"] == "finished" else None,
                        "the exact recovered candidate did not complete")
        fail_unless(done["reason"] == "exited" and done["exit_code"] == 0 and not live_start(worker_pid),
                    "native terminal did not confirm the original process exit")
        rolled_back = json.loads(run(*reconcile))
        final = ctl("owner")
        fail_unless(rolled_back["state"] == "rolled_back" and json.loads(run(*reconcile)) == rolled_back
                    and (final["holder"], final["generation"], final["state"]) == (CLOUD, 3, "active"),
                    "verified native exit did not produce an idempotent rollback")
        new_pin = ("--holder", CLOUD, "--generation", "3", "--expect-sequence", "1")
        ctl("check", "--holder", CLOUD, "--generation", "3")
        ctl("check", "--holder", CLOUD, "--generation", "1", expect=3)
        ctl("check", "--holder", LOCAL, "--generation", "2", expect=3)
        current_context = ctl("handover-context", "--artifact-root", str(checkout), *new_pin)
        fail_unless({key: value for key, value in current_context.items() if key != "owner"} == context_before
                    and ctl("inbox", "--unacked", *new_pin) == [pending],
                    "the successor could not read the approved checkpoint and exact pending report")
        events = [row["event"] for row in ctl("journal", "--tail", "100")]
        terminals = native("ls", "--all", "--label", f"hos-activation={attempt['id']}")["terminals"]
        fail_unless(events.count("activation_reserved") == events.count("activation_rolled_back") == 1
                    and len(terminals) == 1 and terminals[0]["address"] == address
                    and marker.read_bytes() == marker_before and path.read_bytes() == intent_before
                    and custody() == (context_before, reports_before),
                    "a durable receipt, checkpoint, report or native execution changed on replay")
        return {"hc": version, "launcher_killed_before_reply": True, "core_process_replaced": True,
                "same_native_core": True, "same_terminal_holder": True, "same_candidate_pid": True,
                "launch_intent_preserved": True, "verified_checkpoint_preserved": True, "reports_preserved": len(reports_before),
                "both_holders_fenced_while_candidate_live": True, "native_launches": len(terminals),
                "candidate_exit": done["reason"], "rollback_generation": final["generation"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True, type=Path)
    parser.add_argument("--holder-loss", action="store_true", help="kill the original native terminal holder instead of the core")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--outside-pidns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.hc.is_absolute():
        parser.error("use an absolute path to the installed Herdr-core executable")
    if args.outside_netns or args.outside_pidns:
        if not (args.outside_netns and args.outside_pidns):
            parser.error("the fixture must verify both private namespaces")
        print(json.dumps(probe(str(args.hc), args.outside_netns, args.outside_pidns, holder_loss=args.holder_loss), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap:
        parser.error("Bubblewrap is required")
    with tempfile.TemporaryDirectory(prefix="hos-core-namespace-") as temporary:
        passwd = Path(temporary) / "passwd"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/tmp:/bin/sh\n")
        fixture = Path("/hos/tests/fixtures") / Path(__file__).name
        command = [bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                   "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
                   "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                   "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
                   "--ro-bind", str(REPO), "/hos", "--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
                   "--setenv", "LANG", "C.UTF-8", "--chdir", "/hos", "--", "/usr/bin/python3", "-B", str(fixture),
                   "--hc", "/hc", "--outside-netns", os.readlink("/proc/self/ns/net"),
                   "--outside-pidns", os.readlink("/proc/self/ns/pid")]
        if args.holder_loss:
            command.append("--holder-loss")
        return subprocess.run(command, timeout=45).returncode


if __name__ == "__main__":
    sys.exit(main())
