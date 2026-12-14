#!/usr/bin/env python3
"""Verify native Mac-to-Strix routing and callback on disposable Herdr cores."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess as sp
import sys
import tempfile

from private_hc_delegation import (
    ACTION, OWNER, PROJECT, SCRIPTS, WORKER, canonical, install_partition_peer, sha, wait_for,
)
from private_hc_routing import TERMINAL_PROBE, core_env, fail_unless


VERSION = "hc 0.1.23"
PEER = "strix"
TERMINAL_IDENTITY = ("pid", "created_ms", "cwd", "name", "labels", "argv", "state")


def command(argv, *, env=None, data=None, expect=0):
    options = {"input": data} if data is not None else {"stdin": sp.DEVNULL}
    result = sp.run(argv, env=env, capture_output=True, timeout=16, **options)
    fail_unless(expect is None or result.returncode == expect,
                f"{Path(argv[0]).name} failed ({result.returncode}): {result.stderr[-500:].decode(errors='replace')}")
    return result


def same_identity(before, after):
    return all(before[key] == after[key] for key in TERMINAL_IDENTITY)


def stop_core(native, probe, socket_path, pids):
    if probe("/bin/test", "-S", socket_path, expect=None).returncode == 0:
        fail_unless(native("server", "stop")["stopped"] is True, "private core did not acknowledge Stop")
    wait_for(lambda: probe("/bin/test", "!", "-S", socket_path, expect=None).returncode == 0,
             "private core socket survived shutdown", 6)
    for pid in pids:
        wait_for(lambda: probe("/bin/ps", "-p", str(pid), "-o", "pid=", expect=None).returncode == 1,
                 f"private process {pid} survived shutdown", 6)


def preflight(args, remote):
    local_arch = command(("/usr/bin/uname", "-s", "-m")).stdout.decode().split()
    fail_unless(local_arch == ["Darwin", "arm64"], "run the source fixture on the arm64 Mac")
    destination_arch = remote("/usr/bin/uname", "-s", "-m").stdout.decode().split()
    fail_unless(destination_arch == ["Linux", "x86_64"], "the approved Strix SSH destination must be Linux x86_64")
    local_binary = command(("/usr/bin/file", "-bL", args.source_hc)).stdout.decode()
    destination_binary = remote("/usr/bin/file", "-bL", args.destination_hc).stdout.decode()
    fail_unless("Mach-O" in local_binary and "arm64" in local_binary
                and "ELF" in destination_binary and "x86-64" in destination_binary,
                "Herdr executables must match their respective host architectures")
    fail_unless(command((args.source_hc, "--version")).stdout.decode().strip() == VERSION
                and remote(args.destination_hc, "--version").stdout.decode().strip() == VERSION,
                "both Herdr executables must match the reviewed version")
    remote("/usr/bin/python3", "-c", "import termios")


def managed_dispatch(args, *, local, destination, local_env, pin, source, strix, remote,
                     await_marker, source_sentinel, remote_pids):
    """Run one HOS-approved scripted worker against the reviewed Strix revision."""
    revision = args.managed_revision
    checkout = str(destination / "work")
    repo = str(destination / "repo")
    git = ("/usr/bin/env", "-i", f"HOME={destination / 'home'}", "PATH=/usr/bin:/bin",
           "GIT_CONFIG_NOSYSTEM=1", "/usr/bin/git", "--no-replace-objects", "--no-optional-locks")

    def git_text(*argv):
        return remote(*git, *argv).stdout.decode().strip()

    expected = git_text("-C", str(args.managed_repository), "rev-parse", "--verify", revision + "^{commit}")
    fail_unless(expected == revision, "Strix does not contain the exact reviewed commit")
    remote(*git, "clone", "-q", "--shared", "--no-checkout", "--", args.managed_repository, repo)
    borrowed = git_text("-C", repo, "rev-parse", "--verify", revision + "^{commit}")
    fail_unless(borrowed == revision, "the private repository could not read the exact reviewed commit")
    remote(*git, "-C", repo, "worktree", "add", "-q", "--detach", checkout, revision)
    fail_unless(git_text("-C", checkout, "rev-parse", "--show-toplevel") == checkout,
                "the private reviewed checkout changed identity")
    common = git_text("-C", checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    lineage = git_text("-C", checkout, "rev-list", "--max-parents=0", "HEAD")
    origin = git_text("-C", checkout, "config", "--local", "--get", "remote.origin.url")
    index = git_text("-C", checkout, "rev-parse", "--path-format=absolute", "--git-path", "index")
    original_index = remote("/bin/cat", index).stdout

    def verify_checkout():
        fail_unless(git_text("-C", checkout, "rev-parse", "--verify", "HEAD") == revision
                    and not remote(*git, "-C", checkout, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
                    and remote("/bin/cat", index).stdout == original_index,
                    "the approved Strix checkout, tracked index or cleanliness changed")

    verify_checkout()
    task = "README.md"
    content = remote(*git, "-C", checkout, "show", f"{revision}:{task}").stdout
    evidence = destination / "worker-evidence.jsonl"
    script = destination / "pinned-worker.py"
    remote("/bin/sh", "-ec", 'umask 077; cat > "$1"', "sh", script, data=WORKER.encode())
    worktree = sha(os.fsencode(checkout))
    labels = {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": worktree}
    name = "private-pinned-worker"
    spec = {"project": PROJECT, "action": ACTION, "labels": labels, "source_core": pin["source_core"],
            "parent": pin["parent"], "destination_core": pin["core"], "checkout": checkout, "git_common_dir": common,
            "origin": origin, "lineage": lineage, "revision": revision, "task": task, "evidence": str(evidence)}
    argv = ["/usr/bin/python3", "-u", str(script), canonical(spec).decode()]
    pin = {**pin, "cwd": checkout, "name": name, "argv": argv}
    pin_path = local / "approved-spawn.json"
    pin_path.write_bytes(canonical(pin))
    digest = sha(canonical(pin))
    target = f"worktree:{pin['core']}:{worktree}"
    holder = ("--holder", OWNER, "--generation", "1")
    approval = (ACTION, *holder, "--kind", "spawn", "--target", target, "--payload-sha256", digest)
    env = dict(local_env, HOS_SUPERVISOR_STATE_DIR=str(local / "ledger"), HOS_SUPERVISOR_POLICY="cloud-only")

    def controller(*args):
        return json.loads(command((sys.executable, "-B", SCRIPTS / "hos-supervisor", "--project", PROJECT, *args),
                                  env=env).stdout)

    def launch(mode, path=pin_path, expect=0):
        result = command((sys.executable, "-B", SCRIPTS / "hos", f"{mode}-remote-spawn", PROJECT, ACTION,
                          *holder, "--pin-file", path), env=env, expect=expect)
        return json.loads(result.stdout) if expect == 0 else result

    owner = controller("init", "--holder", OWNER)
    approved = controller("action-approve", *approval)
    changed_pin = local / "changed-spawn.json"
    changed_pin.write_bytes(canonical({**pin, "name": "unapproved-worker-name"}))
    denied = launch("dispatch", changed_pin, expect=1)
    fail_unless(approved["state"] == "approved" and b"pin does not match" in denied.stderr
                and controller("action-status", ACTION) == approved,
                "the altered pin consumed or changed the operator approval")
    applied = launch("dispatch")
    match = re.fullmatch(rf"{pin['core']}:(t[0-9a-z]+)", applied.get("reference") or "")
    fail_unless(match and (applied["state"], applied["target"], applied["payload_sha256"])
                == ("applied", target, digest), "dispatch did not apply the exact approved spawn")
    child_id = match[1]
    reference = applied["reference"]
    child = f"{pin['peer']}/{child_id}"
    original_child = strix("get", child_id)
    remote_pids.append(original_child["pid"])
    routed_child = source("get", child)
    fail_unless(child_id == source_sentinel["address"] and original_child["labels"] == labels
                and original_child["cwd"] == checkout and original_child["argv"] == argv
                and routed_child["parent"] == pin["parent"] and same_identity(original_child, routed_child),
                "the Strix child did not match its approved process, checkout and Mac parent")
    await_marker(strix, child_id, "PINNED-READY " + revision)
    fail_unless(launch("reconcile") == applied and launch("dispatch") == applied,
                "reconciliation or dispatch retry changed the original applied receipt")

    source("send", child, "HOS-EXECUTE-PINNED")
    receipt = {"project": PROJECT, "action": ACTION, "head": revision, "sha256": sha(content),
               "core": pin["core"], "terminal": child_id}
    body = canonical(receipt)
    marker = f'RECEIVED source <hc from="{child}">HOS-RESULT-{sha(body)[:16]}</hc>'
    observed = await_marker(source, pin["parent"], marker)
    fail_unless(observed.count(marker) == 1 and remote("/bin/cat", evidence).stdout == body + b"\n",
                "the Mac parent did not receive exactly one independently verified Strix result")
    unrelated = source("read", source_sentinel["address"], "--lines", "20")["text"]
    fail_unless("HOS-RESULT-" not in unrelated, "the native callback reached the unrelated Mac terminal")

    report_id = sha(canonical(["private-worker-report", PROJECT, ACTION, reference, body.decode()]))[:32]
    report_args = ("report", "--id", report_id, "--worker", name, "--spawn", ACTION, "--reference", reference,
                   "--native-provenance", "--text", body.decode(), *holder)
    first, replay = controller(*report_args), controller(*report_args)
    fail_unless(first["id"] == replay["id"] == report_id and not first["duplicate"] and replay["duplicate"],
                "the source report did not deduplicate on replay")
    ack = ("ack", report_id, *holder)
    fail_unless(controller(*ack)["acked"] and controller(*ack)["already_acked"],
                "the acknowledgment was not durable and idempotent")
    stored, = controller("inbox")
    provenance = controller("native-report-source", report_id)
    journal = [(row["event"], json.loads(row["detail"]).get("id")) for row in controller("journal")]
    events = [event for event, identity in journal if identity == report_id]
    fail_unless((stored["id"], stored["body"], stored["generation"], stored["acked_by"], stored["acked_generation"])
                == (report_id, body.decode(), 1, OWNER, 1)
                and (provenance["project"], provenance["action_id"], provenance["reference"], provenance["target"],
                     provenance["holder"], provenance["generation"], provenance["payload_sha256"], provenance["report_sha256"])
                == (PROJECT, ACTION, reference, target, OWNER, 1, digest, sha(body))
                and events == ["report", "ack"] and not controller("inbox", "--unacked")
                and controller("owner") == owner and controller("action-status", ACTION) == applied,
                "the durable report or spawn provenance did not survive the acknowledgment")
    terminals = strix("ls", "--all")["terminals"]
    launched = (strix("get", row["address"]) for row in terminals if re.fullmatch(r"t[0-9a-z]+", row["address"]))
    workers = [row for row in launched if row["labels"] == labels]
    fail_unless(len(workers) == 1 and workers[0]["address"] == child_id
                and same_identity(original_child, workers[0]) and journal.count(("action_applied", ACTION)) == 1
                and same_identity(source_sentinel, source("get", source_sentinel["address"])),
                "the ledger or native inventory did not retain exactly one original Strix child")
    verify_checkout()
    return {"version": VERSION, "source_core": pin["source_core"], "destination_core": pin["core"],
            "reviewed_revision": revision, "child": child, "child_pid": original_child["pid"],
            "applied_reference": reference, "approved_pin_sha256": digest, "report_id": report_id,
            "report_sha256": sha(body), "one_child_and_clean_checkout": True,
            "native_callback_once": True, "reconciled_same_receipt": True, "durable_reports": 1,
            "durable_acknowledgments": 1, "private_cores_and_scratch_removed": True}


def destination_scratch_root(remote, requested):
    if requested is None:
        return Path("/tmp")
    check = """
import os
from pathlib import Path
import stat
import sys

raw = sys.argv[1]
path = Path(raw)
if not path.is_absolute() or path == Path("/") or raw != str(path) or path.resolve(strict=True) != path:
    raise SystemExit("use an existing canonical absolute Strix scratch directory")
info = path.stat()
private = info.st_uid == os.geteuid() and not info.st_mode & 0o077
shared = info.st_uid in (0, os.geteuid()) and info.st_mode & stat.S_ISVTX
if not stat.S_ISDIR(info.st_mode) or not (private or shared) or not os.access(path, os.W_OK | os.X_OK):
    raise SystemExit("the Strix scratch root must be writable and owned privately or sticky")
"""
    fail_unless(not any(character in requested for character in ("\n", "\r", "\0")),
                "the Strix scratch root must be a single path")
    remote("/usr/bin/python3", "-I", "-S", "-c", check, requested)
    return Path(requested)


def proof(args, ssh, remote):
    scratch_root = destination_scratch_root(remote, args.destination_scratch_root)
    with ExitStack() as cleanup:
        raw = remote("/usr/bin/mktemp", "-d", scratch_root / "hos-mac-strix.XXXXXXXX").stdout.decode().rstrip("\n")
        destination = Path(raw)
        fail_unless(raw == str(destination) and destination.parent == scratch_root
                    and re.fullmatch(r"hos-mac-strix\.[a-zA-Z0-9]{8}", destination.name),
                    "SSH did not return the exact private destination scratch path")

        def scratch_identity():
            return remote("/usr/bin/stat", "-c", "%d:%i:%u:%a", "--", destination).stdout

        created_identity = scratch_identity()
        paths = {f"XDG_{key}": str(destination / subdir) for key, subdir in
                 (("CONFIG_HOME", "config"), ("STATE_HOME", "state"), ("DATA_HOME", "data"),
                  ("CACHE_HOME", "cache"), ("RUNTIME_DIR", "run"))}
        peer_env = {**paths, "HOME": str(destination / "home"), "PATH": f"{destination / 'bin'}:/usr/bin:/bin",
                    "TERM": "xterm-256color", "LANG": "C.UTF-8", "HC_SOCKET": str(destination / "core.sock"),
                    "HC_SESSION": "reverse-" + destination.name.rsplit(".", 1)[1].lower(), "HC_DRAFT_MS": "0"}
        remote_pids = []

        def strix(*argv, expect=0):
            values = [f"{key}={value}" for key, value in peer_env.items()]
            result = remote("/usr/bin/env", "-i", *values, args.destination_hc, "--json", *argv, expect=expect)
            return json.loads(result.stdout) if expect == 0 else result

        def finish_strix():
            fail_unless(scratch_identity() == created_identity, "private Strix scratch identity changed before Stop")
            stop_core(strix, remote, peer_env["HC_SOCKET"], remote_pids)
            fail_unless(scratch_identity() == created_identity, "private Strix scratch identity changed before cleanup")
            remote("/bin/rm", "-rf", "--", destination)
            remote("/bin/test", "!", "-e", destination)

        cleanup.callback(finish_strix)
        local = Path(tempfile.mkdtemp(prefix="hos-mac-strix-", dir="/tmp"))
        local_pids = []
        local_env = core_env(local / "source", str(args.source_hc))
        if agent_socket := os.environ.get("SSH_AUTH_SOCK"):
            local_env["SSH_AUTH_SOCK"] = agent_socket

        def local_probe(*argv, **kwargs):
            return command(argv, **kwargs)

        def source(*argv, expect=0):
            result = command((args.source_hc, "--json", *argv), env=local_env, expect=expect)
            return json.loads(result.stdout) if expect == 0 else result

        offline = local / "partition-peer"
        observed_offline = local / "partition-observed"
        relay_connected = False

        def cut_relay():
            offline.touch()
            if relay_connected:
                wait_for(observed_offline.is_file, "the connected private SSH relay did not exit", 8)

        def finish_source():
            try:
                cut_relay()
            finally:
                stop_core(source, local_probe, local_env["HC_SOCKET"], local_pids)
            shutil.rmtree(local)

        cleanup.callback(finish_source)
        remote("/bin/mkdir", "-m", "700", destination / "bin", peer_env["HOME"], *paths.values())
        for name in ("hc", "herdr-core"):
            remote("/bin/ln", "-s", args.destination_hc, destination / "bin" / name)
        local_script = local / "terminal-probe.py"
        local_script.write_text(TERMINAL_PROBE)
        strix_script = destination / "terminal-probe.py"
        remote("/bin/sh", "-ec", 'umask 077; cat > "$1"', "sh", strix_script, data=TERMINAL_PROBE.encode())

        local_pids.append(source("server", "start")["pid"])
        remote_pids.append(strix("server", "start")["pid"])
        source_core = source("server", "status")["core"]["id"]
        strix_core = strix("server", "status")["core"]["id"]
        fail_unless(source_core != strix_core and all(re.fullmatch(r"[a-f0-9]{32}", value)
                                                       for value in (source_core, strix_core)),
                    "expected distinct disposable Herdr cores")

        def collision(native, role, cwd, python, script, pids, *, name="same-name"):
            row = native("run", "--bg", "--no-parent", "--no-notify", "--name", name,
                         "--label", f"fixture={role}", "--cwd", cwd, "--", python, "-u", str(script), role)
            terminal = native("get", row["address"])
            pids.append(terminal["pid"])
            return terminal

        parent = collision(source, "source", local_env["HOME"], sys.executable, local_script, local_pids)
        sentinel = collision(strix, "destination", peer_env["HOME"], "/usr/bin/python3", strix_script, remote_pids)
        parent_id, sentinel_id = parent["address"], sentinel["address"]
        fail_unless(parent_id == sentinel_id and re.fullmatch(r"t[0-9a-z]+", parent_id),
                    "the independent cores did not allocate the same bare terminal address")

        via = local / "peer-via.py"
        install_partition_peer(via, peer_env, ssh=ssh)
        via_command = shlex.join([sys.executable, str(via)])
        route = source("machine", "add", "--temp", "--name", PEER, "--via",
                       via_command, "--session", peer_env["HC_SESSION"])
        relay_connected = True
        fail_unless(route["id"] == strix_core, "the approved SSH transport reached another Herdr core")
        routed_sentinel = f"{PEER}/{sentinel_id}"
        routed = source("get", routed_sentinel)
        fail_unless(routed["address"] == routed_sentinel and same_identity(sentinel, routed)
                    and same_identity(parent, source("get", parent_id)),
                    "qualified lookup did not prove the exact Strix terminal and separate Mac terminal")

        def screen(native, address):
            return native("read", address, "--lines", "40")["text"]

        def await_marker(native, address, marker):
            return wait_for(lambda: (text if marker in (text := screen(native, address)) else None),
                            f"the private terminal did not print {marker!r}", 12)

        await_marker(source, parent_id, "READY source")
        await_marker(strix, sentinel_id, "READY destination")
        source("send", routed_sentinel, "HOS-STRIX-ONLY")
        marker = "RECEIVED destination HOS-STRIX-ONLY"
        fail_unless(await_marker(source, routed_sentinel, marker).count(marker) == 1
                    and screen(strix, sentinel_id).count(marker) == 1
                    and "HOS-STRIX-ONLY" not in screen(source, parent_id),
                    "the qualified message was duplicated or reached an unrelated terminal")

        original_parent = f"{source_core}/{parent_id}"
        denied = strix("get", original_parent, expect=None)
        fail_unless(denied.returncode != 0 and b"may only reach the terminals here that started its own" in denied.stderr,
                    "Strix could inspect the Mac parent without a launch grant")

        if args.managed_repository is not None:
            source_sentinel = collision(source, "sentinel", local_env["HOME"], sys.executable, local_script, local_pids,
                                        name="private-mac-sentinel")
            spawn_route = {"source_core": source_core, "peer": PEER, "core": strix_core,
                           "route": [via_command, True, peer_env["HC_SESSION"]], "parent": parent_id}
            return managed_dispatch(args, local=local, destination=destination, local_env=local_env, pin=spawn_route,
                                    source=source, strix=strix, remote=remote, await_marker=await_marker,
                                    source_sentinel=source_sentinel, remote_pids=remote_pids)

        grant = ["run", "--bg", "--no-notify", "--on", PEER, "--name", "reverse-child",
                 "--label", "fixture=child", "--cwd", peer_env["HOME"], "--",
                 "/usr/bin/python3", "-u", str(strix_script), "child", source_core, parent_id]
        local_script.with_name("approved-delegation.json").write_text(json.dumps(grant))
        source("send", parent_id, "HOS-START-PINNED-WORKER")
        launched = await_marker(source, parent_id, "DELEGATED ADDRESS ")
        match = re.search(rf"(?m)^DELEGATED ADDRESS ({PEER}/(t[0-9a-z]+))\s*$", launched)
        fail_unless(match and match[2] != sentinel_id, "the forwarded launch lacked a distinct Strix child")
        child, child_id = match.groups()
        original_child = strix("get", child_id)
        remote_pids.append(original_child["pid"])
        routed_child = source("get", child)
        fail_unless(routed_child["parent"] == parent_id and routed_child["address"] == child
                    and original_child["labels"] == {"fixture": "child"} and same_identity(original_child, routed_child),
                    "the private launch did not preserve the exact Strix process and Mac parent")
        await_marker(strix, child_id, "READY child")

        cut_relay()
        relay_connected = False

        def disconnected():
            result = source("get", child, expect=None)
            return result.returncode != 0 and json.loads(result.stderr).get("error", {}).get("kind") == "unavailable"

        wait_for(disconnected, "the Mac source still reached the worker after the owned relay stopped", 12)
        fail_unless(same_identity(original_child, strix("get", child_id)),
                    "the child changed or exited during the SSH route cut")
        observed_offline.unlink()
        offline.unlink()

        def restored_child():
            result = source("get", child, expect=None)
            return json.loads(result.stdout) if result.returncode == 0 else None

        restored = wait_for(restored_child, "the private SSH route did not reconnect", 25)
        relay_connected = True
        fail_unless(restored["address"] == child and restored["parent"] == parent_id
                    and same_identity(original_child, restored)
                    and source("server", "status")["core"]["id"] == source_core
                    and strix("server", "status")["core"]["id"] == strix_core,
                    "the reconnected route substituted the worker, parent or native core")

        source("send", child, "HOS-REVERSE-PROBE")
        child_screen = await_marker(source, child, "REPLY SUBMITTED")
        receipt = f'RECEIVED source <hc from="{child}">HOS-NATIVE-RESULT</hc>'
        parent_screen = await_marker(source, parent_id, receipt)
        fail_unless(f"NATIVE PARENT {original_child['parent']}" in child_screen
                    and parent_screen.count(receipt) == 1
                    and "HOS-NATIVE-RESULT" not in screen(strix, sentinel_id)
                    and screen(strix, sentinel_id).count(marker) == 1
                    and same_identity(sentinel, strix("get", sentinel_id)),
                    "the exact native callback was absent, duplicated or sent to the same-address Strix terminal")
        cut_relay()
        relay_connected = False

    return {"version": VERSION, "source": "Darwin arm64", "destination": "Linux x86_64",
            "source_core": source_core, "destination_core": strix_core, "shared_bare_address": parent_id,
            "qualified_destination": routed_sentinel, "child": child, "child_pid": original_child["pid"],
            "qualified_send_once": True, "prelaunch_reverse_access_denied": True, "same_child_after_reconnect": True,
            "callback_once_to_original_parent": True, "private_cores_and_scratch_removed": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-hc", required=True, type=Path, help="absolute arm64 Mac Herdr binary path")
    parser.add_argument("--destination-hc", required=True, type=Path, help="absolute x86_64 Strix Herdr binary path")
    parser.add_argument("--ssh-host", required=True, help="approved Strix SSH host alias with an existing trusted key")
    parser.add_argument("--destination-scratch-root",
                        help="absolute Strix directory for private scratch (default: /tmp)")
    parser.add_argument("--check-only", action="store_true",
                        help="only check saved SSH trust, architecture, binary version and configured scratch root")
    parser.add_argument("--managed-repository", type=Path, help="absolute reviewed HOS Git repository on Strix")
    parser.add_argument("--managed-revision", help="full reviewed Strix commit for the managed dispatch")
    args = parser.parse_args()
    if (args.managed_repository is not None or args.managed_revision is not None) and (
            args.managed_repository is None or not args.managed_repository.is_absolute()
            or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", args.managed_revision or "")):
        parser.error("managed dispatch requires an absolute --managed-repository and a full --managed-revision")
    if (not args.source_hc.is_absolute() or not args.destination_hc.is_absolute()
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,126}", args.ssh_host)):
        parser.error("use absolute native binary paths and an approved SSH host alias")

    ssh = ["/usr/bin/ssh", "-T", "-S", "none", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=8", "-o", "ConnectionAttempts=1",
           "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no", "-o", "PermitLocalCommand=no", args.ssh_host]

    def remote(*argv, **kwargs):
        return command((*ssh, shlex.join(map(str, argv))), **kwargs)

    preflight(args, remote)
    if args.check_only:
        scratch_root = destination_scratch_root(remote, args.destination_scratch_root)
        result = {"version": VERSION, "checked_only": True, "destination_scratch_root": str(scratch_root)}
    else:
        result = proof(args, ssh, remote)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
