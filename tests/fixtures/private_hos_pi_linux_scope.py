"""Enroll one real scoped Pi worker using the existing Linux v1 launcher."""

import hashlib
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
import uuid

from private_hos_pi_launcher import (HC, HOS, INITIAL_LEAD, SEED, SUPERVISOR, WORKER_SCOPE, message_text, require,
                                    run, wait_for)


SCOPE = "/candidate/lib/hos-remote-scope"
PI_ENTRY = b"/package/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def trial(hos, host, repo, checkout):
    project, holder, action = "private-pi-linux-scope", "codex:scope-fixture", "approved-pi-scope"
    name = "private-scoped-pi-worker"
    token = uuid.uuid4().hex
    unit = f"hos-remote-worker-{token}.scope"
    authority = ("--holder", holder, "--generation", "1")
    worktree_id = hashlib.sha256(os.fsencode(checkout)).hexdigest()
    state = Path(os.environ["HOS_SUPERVISOR_STATE_DIR"]) / "remote-scopes"
    witness_path = state / f"{token}.scope.json"

    def native(*args):
        return json.loads(run(HC, "--json", *args).stdout)

    def controller(*args):
        return json.loads(run(SUPERVISOR, "--project", project, *args).stdout)

    def held_request(handler, body, session):
        users = [message_text(row["content"]) for row in body["messages"] if row["role"] == "user"]
        require(not host.requests and users == [INITIAL_LEAD + WORKER_SCOPE + SEED]
                and not any(row.get("tool_calls") for row in body["messages"]),
                "the enrolled Pi worker sent an extra request or different task")
        host.requests.append(("enrolled", session))
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream")
        handler.end_headers()
        handler.emit("Saved")
        host.continuation_active.set()
        require(host.continue_reply.wait(10), "the fixture did not verify the live cgroup")
        handler.emit(".", "stop")
        handler.wfile.write(b"data: [DONE]\n\n")

    # The fixture wraps the already approved worker payload explicitly. The existing
    # approval authenticates the inner request, but cannot require this outer wrapper.
    host.effort = "medium"
    host.native_scope = SimpleNamespace(pi_reply=held_request)
    core = native("server", "status")["core"]["id"]
    request = {
        "cwd": str(checkout), "git_common_dir": str(repo / ".git"),
        "expected_head": run("git", "-C", checkout, "rev-parse", "HEAD").stdout.strip(),
        "name": name, "role": "documenter", "task": SEED, "mode": "shared-gpu-q4-pi",
        "pi": {"package": "/package", "writable_files": [], "resume_action_id": None, "session_id": None},
        "project": project, "holder": holder, "generation": 1, "core": core,
        "action_id": action, "parent": "", "activation_id": "",
    }
    approved_digest = hos.managed_worker_payload_digest(request)
    approval = (action, *authority, "--kind", "spawn", "--target", f"worktree:{core}:{worktree_id}",
                "--payload-sha256", approved_digest)
    controller("init", "--holder", holder)
    require(controller("action-approve", *approval)["state"] == "approved"
            and controller("action-reserve", *approval)["granted"] is True,
            "the exact inner Pi dispatch did not receive one approval and grant")
    labels = {"hos-project": project, "hos-action": action, "hos-worktree": worktree_id}
    command = [SCOPE, "launch", "--token", token, "--", HOS, "_managed-worker",
               "--request=" + canonical(request).decode()]
    address = native("run", "--bg", "--no-parent", "--name", name, "--cwd", str(checkout),
                     *(arg for key, value in labels.items() for arg in ("--label", f"{key}={value}")),
                     "--", *command)["address"]
    reference = f"{core}:{address}"

    def row():
        return native("get", address)

    def sealed():
        if witness_path.exists() and host.held(host.lease_names[-1]):
            return witness_path.read_bytes()
        finished = row()
        require(finished["state"] != "finished", f"Linux enrollment ended before seal: {native('read', address)['text'][-700:]}")
        return None

    def sample(*args, check=True):
        return run(SCOPE, "sample", "--token", token, "--terminal", address, "--core", core,
                   "--pid", str(live["pid"]), "--nonce", uuid.uuid4().hex, *args, check=check)

    try:
        sealed_bytes = wait_for(sealed, "the v1 scope was not sealed before the Pi worker waited for its receipt")
        witness = json.loads(sealed_bytes)
        live = row()
        context = witness["context"]
        require(live["state"] == "live" and live["argv"] == command and live["labels"] == labels
                and live["cwd"] == str(checkout) and type(live["created_ms"]) is int and live["created_ms"] > 0
                and context["version"] == 1 and "created_ms" not in context and "cgroup" not in witness
                and (context["core"], context["terminal"], context["pid"], context["token"])
                == (core, address, live["pid"], token)
                and controller("action-status", action)["state"] == "reserved"
                and not hos.shared_registry() and not host.requests,
                "the pre-exec witness was outside its original reserved, lease-held worker")
        registry_fields = ("address", "pid", "state", "name", "parent", "cwd", "labels", "argv")
        require(context["native_sha256"] == digest({key: live[key] for key in registry_fields}),
                "the sealed v1 witness does not bind the exact live native command")
        controller("action-resolve", action, *authority, "--outcome", "applied", "--reference", reference)
        require(host.continuation_active.wait(8), "the enrolled Pi worker did not reach its sole held request")
        (registration,) = hos.shared_registry()
        group, = Path(f"/proc/{live['pid']}/cgroup").read_text().splitlines()
        require(group.startswith("0::/") and Path(group[3:]).name == unit, "the native Pi worker left its enrolled unit")
        location = Path("/sys/fs/cgroup") / group[4:]
        scoped = os.open(location, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(scoped)
            membership = os.open("cgroup.procs", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=scoped)
            with os.fdopen(membership, "rb") as members:
                pids = [int(pid) for pid in members.read(4096).split()]
        finally:
            os.close(scoped)
        # Pi changes its process title after startup. Its Bubblewrap ancestor
        # still carries the exact reviewed CLI entry in the launch argv.
        processes = {pid: Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") for pid in pids}
        pi_children = [pid for pid, argv in processes.items() if argv[0] == b"pi"]
        launchers = [pid for pid, argv in processes.items() if argv[0] == b"/usr/bin/bwrap" and PI_ENTRY in argv]
        require(len(pi_children) == 1 and live["pid"] in pids
                and hos.foreground_ancestry(pi_children[0], live["pid"], context["start"])
                and any(hos.foreground_ancestry(pi_children[0], pid, hos.proc_start(pid)) for pid in launchers),
                "the stock Pi child was not a descendant in the original scoped worker cgroup")
        probe = json.loads(sample().stdout)
        fingerprint = probe["scope_fingerprint"]
        require(fingerprint == digest(witness) and (info.st_dev, info.st_ino) == (witness["device"], witness["inode"])
                and re.fullmatch(r"[a-f0-9]{32}", witness["invocation"])
                and context["boot"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                and context["start"] == registration["start"] == hos.proc_start(live["pid"], live=True)
                and registration["pid"] == live["pid"]
                and registration["pi"]["authority"]["action_id"] == action
                and witness_path.read_bytes() == sealed_bytes,
                "the admitted request is outside the saved kernel and worker identity")
        admitted = json.loads(sample("--scope-fingerprint", fingerprint).stdout)
        require(admitted["scope_fingerprint"] == fingerprint and admitted["memory_current_bytes"] > 0,
                "v1 could not recheck the original live scope")
    finally:
        host.continue_reply.set()

    def finished():
        item = row()
        return item if item["state"] == "finished" else None

    closed = wait_for(finished, "the scoped Pi worker did not finish")
    reports = controller("inbox")
    custody = controller("pi-custody", action)
    require(closed["exit_code"] == 0
            and all(closed[key] == live[key] for key in ("address", "pid", "created_ms", "cwd", "labels", "argv"))
            and not host.errors and len(reports) == 1 and "Saved." in reports[0]["body"]
            and host.requests == [("enrolled", custody["session"])] and custody["reference"] == reference
            and custody["report_id"] == reports[0]["id"]
            and not hos.shared_registry() and not host.held(host.lease_names[-1])
            and not run("git", "-C", checkout, "status", "--porcelain").stdout,
            "the single enclosed Pi turn did not retain one report or release its checkout")
    require(controller("ack", reports[0]["id"], *authority)["acked"] is True,
            "the original holder did not acknowledge the scoped report")

    def unloaded():
        runtime = Path("/run/user") / str(os.getuid())
        manager_env = dict(os.environ, XDG_RUNTIME_DIR=str(runtime), DBUS_SESSION_BUS_ADDRESS=f"unix:path={runtime}/bus")
        status = run("/usr/bin/systemctl", "--user", "show", "--property=LoadState", "--value", "--", unit,
                     env=manager_env, check=False, timeout=2)
        return not location.exists() and status.returncode in (0, 1) and status.stdout.strip() == "not-found"

    wait_for(unloaded, "the private worker cgroup did not unload")
    require(sample("--scope-fingerprint", fingerprint, check=False).returncode != 0
            and witness_path.read_bytes() == sealed_bytes,
            "the v1 live receipt was unexpectedly accepted after the original worker exited")
    return {"scope_witness_version": context["version"], "v1_witness_sha256": fingerprint,
            "fixture_checked_original_native_birth": live["created_ms"], "fixture_checked_cgroup_path": group[3:],
            "witness_contains_native_birth": "created_ms" in context,
            "witness_contains_cgroup_path": "cgroup" in witness,
            "approval_requires_scope": False, "v1_sample_refused_after_exit": True,
            "stock_pi_child_in_original_scope": True,
            "scripted_provider_requests": len(host.requests), "scoped_reports_acknowledged": len(reports),
            "worktree_registration_and_scope_released": True}
