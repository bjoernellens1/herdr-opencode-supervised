#!/usr/bin/env python3
"""Crash a private Herdr core or terminal holder while a HOS activation is pending."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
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
INSTALLED_ACTIVATION = Path("/hos-runtime/hos-activate")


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


def install_candidate(root, checkout, env, *, survive_holder=False, scoped=False):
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
import subprocess
import time

if {survive_holder!r}:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if {scoped!r}:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
locks = [open(path, "a") for path in {list(map(str, locks))!r}]
for lock in locks:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
with open({str(marker)!r}, "x") as stream:
    json.dump({{"pid": os.getpid(), "cwd": os.getcwd()}}, stream)
    stream.flush()
    os.fsync(stream.fileno())
stop = Path({str(finished)!r})
deadline = time.monotonic() + 30
if {scoped!r}:
    detach = stop.with_name("detach")
    while not detach.exists() and not stop.exists() and time.monotonic() < deadline:
        time.sleep(0.025)
    if detach.exists():
        try:
            with open(os.devnull, "rb+") as null:
                detached = subprocess.Popen(["/usr/bin/sleep", "35"], start_new_session=True,
                                            stdin=null, stdout=null, stderr=null, env={{}})
            fields = Path("/proc", str(detached.pid), "stat").read_text().rsplit(")", 1)[1].split()
            temporary = stop.with_name("descendant.tmp")
            temporary.write_text(json.dumps({{"descendant": detached.pid, "descendant_start": fields[19]}}))
            temporary.rename(stop.with_name("descendant.json"))
        except Exception as error:
            stop.with_name("descendant-error").write_text(repr(error))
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


def launcher_command(child, activation):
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
api["launch_argv"] = lambda *args, **kwargs: ["/usr/bin/env", sys.executable, "-B", sys.argv[2]]
sys.exit(main(sys.argv[3:]))
"""
    return [sys.executable, "-B", "-c", wrapper, str(activation), str(child)]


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


def probe(hc, outside_netns, outside_pidns, *, holder_loss=False, scoped_root=None, exit_receipt_crash=False,
          stock_opencode=False):
    scoped = scoped_root is not None
    fail_unless(outside_netns != os.readlink("/proc/self/ns/net")
                and (outside_pidns == os.readlink("/proc/self/ns/pid")) == scoped
                and {name for _, name in socket.if_nameindex()} == {"lo"}
                and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
                "the crash fixture has unexpected PID, network or accelerator isolation")
    temporary = contextlib.nullcontext(scoped_root) if scoped else tempfile.TemporaryDirectory(prefix="hos-core-crash-")
    with temporary as directory, contextlib.ExitStack() as stack:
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
            controller_script = INSTALLED_ACTIVATION.with_name("hos-supervisor") if stock_opencode else SCRIPTS / "hos-supervisor"
            output = run(sys.executable, "-B", str(controller_script), "--project", PROJECT, *args,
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
        quota = INSTALLED_ACTIVATION.with_name("hos-quota-hook") if stock_opencode else SCRIPTS / "hos-quota-hook"
        run(sys.executable, "-B", str(quota), "claude", "--pinned", data=json.dumps(event))
        exhausted, = ctl("signals", "--source", "claude")
        fail_unless(exhausted["kind"] == "quota_exhausted", "pinned quota event was not recorded")

        version = run(hc, "-V").strip()
        if holder_loss:
            fail_unless(version == "hc 0.1.23", "holder-loss evidence requires the pinned Herdr-core 0.1.23 CLI")
        activation = INSTALLED_ACTIVATION if scoped else ACTIVATION
        if stock_opencode:
            from private_hos_stock_holder_candidate import (
                OPENCODE, observe_stock, setup_stock, stock_launcher_command, terminate_exact,
            )

            fail_unless(run(str(OPENCODE), "--version").strip() == "opencode v2.5.1",
                        "holder loss requires the reviewed stock OpenCode 2.5.1 binary")
            gateway, marker = setup_stock(root, checkout, env, stack, activation, live_start)
            runtime = Path(env["XDG_RUNTIME_DIR"]) / "hos"
            worktree_key = hashlib.sha1(os.fsencode(checkout), usedforsecurity=False).hexdigest()[:16]
            locks = [runtime / "agent-gpu.lock", runtime / f"wt-{worktree_key}.lock"]
            command = stock_launcher_command(activation)
        native("server", "start")
        stack.callback(native, "server", "stop")
        fail_unless(Path(env["HC_SOCKET"]).is_socket(), "Herdr did not bind the private socket")
        if not stock_opencode:
            candidate, marker, finish, locks = install_candidate(root, checkout, env, survive_holder=holder_loss, scoped=scoped)
            command = launcher_command(candidate, activation)
        watch = (*command, "--project", PROJECT, "watch", "--source", "claude",
                 "--cloud-holder", CLOUD, "--generation", "1", "--local-holder", LOCAL,
                 "--worktree", str(checkout), "--revision", revision, "--wait", "20",
                 "--watch-timeout", "20", "--poll-interval", "1", *(("--linux-scope",) if scoped else ()))
        with subprocess.Popen(watch, cwd=repository, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as launcher:
            try:
                if stock_opencode:
                    output, errors = launcher.communicate(timeout=29)
                    fail_unless(launcher.returncode == -signal.SIGKILL and output,
                                "installed stock OpenCode did not reach ready before the cut: "
                                + errors.decode(errors="replace")[-800:])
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
                marker_data = ({"pid": terminal["pid"], "cwd": str(checkout)} if stock_opencode else json.loads(marker_before))
                fail_unless(attempt["state"] == "reserved" and attempt["signal_id"] == exhausted["id"]
                            and intent["verified_feed"] is True and intent["core"] == before["core"]["id"]
                            and terminal["argv"] == intent["argv"] and terminal["labels"]["hos-activation"] == attempt["id"]
                            and terminal["state"] == "live" and all(map(lock_held, locks))
                            and (marker_data["pid"], marker_data["cwd"]) == (terminal["pid"], str(checkout)),
                            "the pending activation was not bound to the exact live native candidate")
                if stock_opencode:
                    fail_unless(json.loads(output) == {"attempt": attempt["id"], "terminal": address,
                                                        "fault": "after_native_ready_before_activation_commit"},
                                "the installed launcher died at another boundary")
                    child, stock_proof = observe_stock(root, checkout, env, native, ctl, attempt, terminal,
                                                       gateway, marker, wait_for, live_start)
                    fail_unless(all(map(lock_held, locks)), "the stock OpenCode turn released its activation locks")
                    (root / "candidate-started.json").write_text(json.dumps(marker_data))
                    (root / "descendant.json").write_text(json.dumps({
                        key: child[key] for key in ("descendant", "descendant_start")
                    }))
                else:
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
                        and (stock_opencode or live_start(worker_pid) == worker_start and all(map(lock_held, locks))),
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

        reconcile = (sys.executable, "-B", str(activation), "--project", PROJECT,
                     "reconcile", "--attempt", attempt["id"], "--wait", "0")
        if scoped:
            if stock_opencode:
                early = json.loads(run(*reconcile))
                fail_unless(early["state"] == "needs_reconciliation" and early["terminal"] == address
                            and not path.with_suffix(".scope-exit.json").exists(),
                            "stock holder loss supplied exit proof before an anchored observation")
                witness = json.loads(path.with_suffix(".scope.json").read_bytes())
                terminate_exact(worker_pid, worker_start, witness["cgroup"], live_start)
                terminate_exact(child["pid"], child["start"], witness["cgroup"], live_start)
                wait_for(lambda: not live_start(worker_pid) and not live_start(child["pid"]),
                         "the exact installed candidate processes did not release their scope")
                members = Path("/sys/fs/cgroup") / witness["cgroup"].lstrip("/") / "cgroup.procs"
                wait_for(lambda: members.is_file() and members.read_text().split() == [str(child["descendant"])],
                         "the enrolled scope did not retain only the detached fixture control")
                fail_unless(not any(map(lock_held, locks)) and not gateway.errors, "the native candidate did not release its locks")
                marker_data.update({key: child[key] for key in ("descendant", "descendant_start")})
                with subprocess.Popen(["/usr/bin/sleep", "20"], start_new_session=True, env=env) as control:
                    try:
                        evidence = scoped_outcome(root, intent, path, historical, before, native, ctl, custody, pending,
                                                  context_before, reports_before, marker_data, control, reconcile, run,
                                                  exit_receipt_crash=exit_receipt_crash)
                    finally:
                        if control.poll() is None:
                            control.terminate()
                fail_unless(len(gateway.posts) == stock_proof["scripted_model_requests"] and not gateway.errors,
                            "recovery launched an extra stock OpenCode request")
                return {**evidence, **stock_proof, "model_requests": len(gateway.posts)}
            (root / "detach").touch()
            descendant_marker = root / "descendant.json"

            def detached_child():
                error = root / "descendant-error"
                if error.is_file():
                    raise RuntimeError(error.read_text())
                return json.loads(descendant_marker.read_bytes()) if descendant_marker.is_file() else None

            marker_data.update(wait_for(detached_child, "candidate did not detach immediately after the tombstone"))
            refused = json.loads(run(*reconcile, "--cancel-scope"))
            descendant = marker_data["descendant"]
            fail_unless(refused["state"] == "needs_reconciliation" and refused["terminal"] == address
                        and all(map(lock_held, locks))
                        and live_start(descendant) == marker_data["descendant_start"],
                        "scope cancellation did not stay fenced while the original agent lease was held")
            with subprocess.Popen(["/usr/bin/sleep", "20"], start_new_session=True, env=env) as control:
                try:
                    finish.touch()
                    wait_for(lambda: not live_start(worker_pid), "orphaned candidate did not exit after its private release")
                    fail_unless(not any(map(lock_held, locks)), "the original worker did not release its exact locks")
                    return scoped_outcome(root, intent, path, historical, before, native, ctl, custody, pending,
                                          context_before, reports_before, marker_data, control, reconcile, run,
                                          exit_receipt_crash=exit_receipt_crash)
                finally:
                    if control.poll() is None:
                        control.terminate()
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


def scoped_outcome(root, intent, path, last, before, native, ctl, custody, pending,
                   context_before, reports_before, marker, control, reconcile, run, *, exit_receipt_crash):
    witness = json.loads(path.with_suffix(".scope.json").read_bytes())
    witness_before = path.with_suffix(".scope.json").read_bytes()
    descendant = marker["descendant"]
    group = witness["cgroup"]
    location = Path("/sys/fs/cgroup") / group.lstrip("/")
    proof = path.with_suffix(".scope-exit.json")
    fail_unless(witness["terminal"] == last["address"] and witness["pid"] == last["pid"]
                and witness["core"] == before["core"]["id"] and last["reason"] == "holder_lost"
                and live_start(descendant) == marker["descendant_start"]
                and Path("/proc", str(descendant), "cgroup").read_text().splitlines() == ["0::" + group]
                and not proof.exists(),
                "the private descendant no longer belongs to the exact enrolled scope")
    request = root / "cancel.json"
    temporary = request.with_suffix(".tmp")
    temporary.write_text(json.dumps({"attempt": path.stem}))
    temporary.rename(request)
    receipt = root / "cancel-result.json"
    outcome = wait_for(lambda: json.loads(receipt.read_bytes()) if receipt.is_file() else None,
                       "private scoped cancellation did not return", seconds=15)
    proof_before = proof.read_bytes()
    proof_sha = hashlib.sha256(proof_before).hexdigest()
    if exit_receipt_crash:
        fail_unless(outcome == {"fault": "after_scope_exit_before_finalize", "scope_exit_sha256": proof_sha},
                    "the crashed reconciler did not bind the exact durable proof")
        wait_for(lambda: not live_start(descendant) and not location.exists(),
                 "the exact private scope still exists after the crash")
        owner = ctl("owner")
        events = [row["event"] for row in ctl("journal", "--tail", "100")]
        fail_unless((owner["holder"], owner["generation"], owner["state"], owner["pending_holder"])
                    == (CLOUD, 2, "activation_pending", LOCAL)
                    and not {"activation_active", "activation_rolled_back"}.intersection(events)
                    and custody() == (context_before, reports_before),
                    "the reconciler crash granted authority or changed reports before replay")
        ctl("check", "--holder", CLOUD, "--generation", "1", expect=3)
        ctl("check", "--holder", LOCAL, "--generation", "2", expect=3)
        ctl("transfer", "--to", "codex:successor", expect=4)
        # Replay inside the original fixture with read-only cgroup access.
        rolled_back = json.loads(run(*reconcile))
    else:
        rolled_back = outcome
    fail_unless(rolled_back["state"] == "rolled_back" and json.loads(run(*reconcile)) == rolled_back,
                "installed scope witness did not produce one stable rollback")
    exit_proof = json.loads(proof_before)
    owner = ctl("owner")
    new_pin = ("--holder", CLOUD, "--generation", "3", "--expect-sequence", "1")
    ctl("check", "--holder", CLOUD, "--generation", "3")
    ctl("check", "--holder", CLOUD, "--generation", "1", expect=3)
    ctl("check", "--holder", LOCAL, "--generation", "2", expect=3)
    events = [row["event"] for row in ctl("journal", "--tail", "100")]
    launches = native("ls", "--all", "--label", f"hos-activation={path.stem}")["terminals"]
    fail_unless((owner["holder"], owner["generation"], owner["state"]) == (CLOUD, 3, "active")
                and not live_start(descendant) and not location.exists()
                and control.poll() is None
                and native("get", last["address"]) == last and len(launches) == 1
                and native("server", "status")["core"]["id"] == before["core"]["id"]
                and events.count("activation_reserved") == events.count("activation_rolled_back") == 1
                and custody() == (context_before, reports_before) and ctl("inbox", "--unacked", *new_pin) == [pending]
                and json.loads(path.read_bytes()) == intent and path.with_suffix(".scope.json").read_bytes() == witness_before
                and proof.read_bytes() == proof_before
                and exit_proof["observation"] in {"anchored_recursive_population_zero", "anchored_cgroup_removed_after_kill"},
                "scope cleanup changed native identity, report custody, or activation cardinality")
    result = {"native_terminal_finish_reason": "holder_lost", "exact_scope_observation": exit_proof["observation"],
              "rollback_generation": owner["generation"], "native_launches": len(launches),
              "reports_preserved": len(reports_before), "unrelated_process_preserved": True,
              "installed_cli": str(INSTALLED_ACTIVATION), "model_requests": 0}
    if exit_receipt_crash:
        result.update(
            activation_stayed_fenced_until_replay=True, reconciler_killed_before_controller=True,
            scope_exit_sha256=proof_sha, replay_without_write_access=True,
            installed_cli_sha256=hashlib.sha256(INSTALLED_ACTIVATION.read_bytes()).hexdigest(),
        )
    return result


def scoped_cancel_mount(root, attempt):
    fail_unless(re.fullmatch(r"[a-f0-9]{32}", attempt), "invalid private activation attempt")
    path = root / "supervisor/launches" / (attempt + ".json")
    intent, witness = (json.loads(item.read_bytes()) for item in (path, path.with_suffix(".scope.json")))
    unit = "hos-activation-" + attempt + ".scope"
    group = Path(witness["cgroup"])
    fail_unless(intent["id"] == witness["id"] == attempt and intent["scope"]["unit"] == witness["unit"] == unit
                and intent["root"] == str(root / "worktree") and group.is_absolute()
                and group.as_posix() == witness["cgroup"] and ".." not in group.parts and group.name == unit,
                "the requested scope was not enrolled by this private fixture")
    location = Path("/sys/fs/cgroup") / group.relative_to("/")
    identity = location.stat(follow_symlinks=False)
    marker = json.loads((root / "candidate-started.json").read_bytes())
    marker.update(json.loads((root / "descendant.json").read_bytes()))
    pid = marker["descendant"]
    proc = Path("/proc") / str(pid)
    fail_unless((identity.st_dev, identity.st_ino) == (witness["cgroup_device"], witness["cgroup_inode"])
                and marker["pid"] == witness["pid"] and live_start(pid) == marker["descendant_start"]
                and (proc / "cwd").resolve(strict=True) == root / "worktree"
                and (proc / "cgroup").read_text().splitlines() == ["0::" + group.as_posix()]
                and (location / "cgroup.procs").read_text().split() == [str(pid)]
                and "nr_descendants 0" in (location / "cgroup.stat").read_text().splitlines(),
                "the exact private scope now contains different processes")
    return str(location / "cgroup.kill")


def crash_before_finalize(attempt):
    wrapper = """
import hashlib
import json
import os
import runpy
import signal
import sys

installed, attempt = sys.argv[1:3]
main = runpy.run_path(installed)["main"]
api = main.__globals__

def verify_and_crash(current):
    if current["id"] != attempt:
        raise RuntimeError("unexpected finalization at the private crash boundary")
    intent = api["launch_dir"]() / (attempt + ".json")
    receipt = api["scope_exit_path"](intent)
    proof = api["scoped_json"](receipt)
    witness = api["scoped_json"](api["scope_witness_path"](intent))
    witness_sha = hashlib.sha256(api["scope_json"](witness).encode()).hexdigest()
    if proof["witness_sha256"] != witness_sha or proof["observation"] not in (
        api["SCOPE_EXIT_EMPTY"], api["SCOPE_EXIT_REMOVED"],
    ):
        raise RuntimeError("scope exit receipt does not bind the private launch witness")
    print(json.dumps({"fault": "after_scope_exit_before_finalize",
                      "scope_exit_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest()}), flush=True)
    os.kill(os.getpid(), signal.SIGKILL)

def crash(current, outcome, address=None, *, launch=None, observed_terminal=None):
    if outcome != "absent" or address is not None:
        raise RuntimeError("unexpected launch finalization at the private crash boundary")
    if launch is not None:
        intent = api["launch_dir"]() / (attempt + ".json")
        witness = api["scoped_json"](api["scope_witness_path"](intent))
        if launch["state"] != "submitted" or observed_terminal != witness["terminal"]:
            raise RuntimeError("managed launch finalization did not match the private scope")
    verify_and_crash(current)

def crash_cancellation(current, cancellation, evidence):
    if cancellation["state"] != "reserved" or evidence["observation"] not in (
        api["SCOPE_EXIT_EMPTY"], api["SCOPE_EXIT_REMOVED"],
    ):
        raise RuntimeError("unexpected cancellation resolution at the private crash boundary")
    verify_and_crash(current)

api["finalize"] = crash
api["resolve_cancellation"] = crash_cancellation
sys.exit(main(sys.argv[3:]))
"""
    return ["-c", wrapper, str(INSTALLED_ACTIVATION), attempt]


def run_scoped(bwrap, base, temporary, launcher, *, exit_receipt_crash, stock_opencode=None):
    root = Path(temporary) / "fixture"
    root.mkdir(mode=0o700)
    runtime = Path("/run/user") / str(os.getuid())
    base += ["--ro-bind", "/sys/fs/cgroup", "/sys/fs/cgroup", "--dir", str(runtime)]
    for socket_path in (runtime / "bus", runtime / "systemd/private"):
        fail_unless(socket_path.is_socket(), f"systemd user manager socket is unavailable: {socket_path}")
        base += ["--ro-bind", str(socket_path), str(socket_path)]
    base += ["--bind", str(root), str(root), "--ro-bind", str(launcher.parent), "/hos-runtime"]
    fixture = str(Path("/hos/tests/fixtures") / Path(__file__).name)
    inner = [fixture, "--hc", "/hc", "--outside-netns", os.readlink("/proc/self/ns/net"),
             "--outside-pidns", os.readlink("/proc/self/ns/pid"),
             "--scoped-holder-loss", "--scoped-root", str(root)]
    if exit_receipt_crash:
        inner.append("--exit-receipt-crash")
    if stock_opencode is not None:
        base += ["--ro-bind", str(stock_opencode), "/opencode"]
        inner += ["--stock-opencode", "/opencode"]
    with subprocess.Popen([bwrap, *base, "--", "/usr/bin/python3", "-B", *inner]) as run:
        try:
            request = root / "cancel.json"
            deadline = time.monotonic() + (65 if stock_opencode else 42)
            while run.poll() is None and not request.exists() and time.monotonic() < deadline:
                time.sleep(.025)
            if run.poll() is not None:
                return run.returncode
            fail_unless(request.is_file(), "private Herdr recovery did not request its verified scope")
            attempt = json.loads(request.read_bytes())["attempt"]
            kill = scoped_cancel_mount(root, attempt)
            native = root / "native"
            env = {"HOME": str(native / "home"), "PATH": f"{native / 'bin'}:/usr/bin:/bin",
                   "HC_SOCKET": str(native / "core.sock"), "HOS_HC": "/hc",
                   "HOS_SUPERVISOR_STATE_DIR": str(root / "supervisor"),
                   "HOS_HOST_ENV": str(root / "host.env"),
                   "HOS_SUPERVISOR_POLICY": "auto-failover"}
            env.update({f"XDG_{key}": str(native / key.lower()) for key in
                        ("CONFIG_HOME", "STATE_HOME", "DATA_HOME", "CACHE_HOME", "RUNTIME_DIR")})
            flags = [value for key, entry in env.items() for value in ("--setenv", key, entry)]
            executable = crash_before_finalize(attempt) if exit_receipt_crash else [str(INSTALLED_ACTIVATION)]
            canceled = subprocess.run([bwrap, *base, "--bind", kill, kill, *flags, "--", "/usr/bin/python3", "-B",
                                       *executable, "--project", PROJECT, "reconcile", "--attempt",
                                       attempt, "--cancel-scope", "--wait", "4"],
                                      capture_output=True, timeout=9)
            expected = (-signal.SIGKILL, 128 + signal.SIGKILL) if exit_receipt_crash else (0,)
            fail_unless(canceled.returncode in expected,
                        f"unexpected scoped reconciler exit {canceled.returncode}: "
                        + canceled.stderr.decode(errors="replace")[:400])
            result = root / "cancel-result.tmp"
            result.write_bytes(canceled.stdout)
            result.rename(root / "cancel-result.json")
            return run.wait(timeout=12)
        finally:
            if run.poll() is None:
                run.terminate()
                run.wait(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True, type=Path)
    parser.add_argument("--holder-loss", action="store_true", help="kill the original native terminal holder instead of the core")
    parser.add_argument("--scoped-holder-loss", action="store_true", help="reconcile the original disposable Linux scope")
    parser.add_argument("--exit-receipt-crash", action="store_true",
                        help="kill the scoped reconciler after recording exit and before changing ownership")
    parser.add_argument("--installed-launcher", type=Path)
    parser.add_argument("--stock-opencode", type=Path, help="verify real native startup and one scripted inference turn")
    parser.add_argument("--scoped-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--outside-pidns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.hc.is_absolute():
        parser.error("use an absolute path to the installed Herdr-core executable")
    if args.exit_receipt_crash and not args.scoped_holder_loss:
        parser.error("--exit-receipt-crash requires --scoped-holder-loss")
    if args.stock_opencode is not None and (
            not args.exit_receipt_crash or not args.stock_opencode.is_absolute()
            or not args.stock_opencode.is_file() or not os.access(args.stock_opencode, os.X_OK)):
        parser.error("--stock-opencode requires --scoped-holder-loss --exit-receipt-crash and an absolute executable")
    if args.outside_netns or args.outside_pidns:
        if not (args.outside_netns and args.outside_pidns):
            parser.error("the fixture must verify both private namespaces")
        if args.scoped_holder_loss and not args.scoped_root:
            parser.error("the scoped fixture requires private shared scratch")
        print(json.dumps(probe(str(args.hc), args.outside_netns, args.outside_pidns,
                               holder_loss=args.holder_loss or args.scoped_holder_loss,
                               scoped_root=args.scoped_root, exit_receipt_crash=args.exit_receipt_crash,
                               stock_opencode=args.stock_opencode is not None), indent=2))
        return 0
    bwrap = shutil.which("bwrap")
    if not bwrap:
        parser.error("Bubblewrap is required")
    with tempfile.TemporaryDirectory(prefix="hos-core-namespace-") as temporary:
        passwd = Path(temporary) / "passwd"
        passwd.write_text(f"fixture:x:{os.getuid()}:{os.getgid()}::/tmp:/bin/sh\n")
        fixture = Path("/hos/tests/fixtures") / Path(__file__).name
        base = ["--die-with-parent", "--new-session", "--unshare-net", "--unshare-ipc",
                   "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
                   "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
                   "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(passwd), "/etc/passwd",
                   "--ro-bind", str(REPO), "/hos", "--ro-bind", str(args.hc.resolve(strict=True)), "/hc",
                   "--setenv", "LANG", "C.UTF-8", "--chdir", "/hos"]
        if args.scoped_holder_loss:
            launcher = args.installed_launcher
            if launcher is None or not launcher.is_absolute():
                parser.error("--scoped-holder-loss requires --installed-launcher with an absolute path")
            launcher = launcher.resolve(strict=True)
            if launcher.name != "hos-activate" or not launcher.with_name("hos").is_file():
                parser.error("use the installed hos-activate binary and its matching runtime directory")
            return run_scoped(bwrap, base, temporary, launcher, exit_receipt_crash=args.exit_receipt_crash,
                              stock_opencode=args.stock_opencode.resolve(strict=True) if args.stock_opencode else None)
        command = [bwrap, "--unshare-pid", *base, "--", "/usr/bin/python3", "-B", str(fixture),
                   "--hc", "/hc", "--outside-netns", os.readlink("/proc/self/ns/net"),
                   "--outside-pidns", os.readlink("/proc/self/ns/pid")]
        if args.holder_loss:
            command.append("--holder-loss")
        return subprocess.run(command, timeout=45).returncode


if __name__ == "__main__":
    sys.exit(main())
