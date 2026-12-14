#!/usr/bin/env python3
"""Exercise one offline worker completion and report replay on a private Herdr peer."""

import argparse
from contextlib import ExitStack, contextmanager
import ctypes
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import socket
import socketserver
import stat
import struct
import subprocess as sp
import sys
import tempfile
import threading
import urllib.request
import uuid

from private_agenttrail_map_panel import start_map_panel
from private_hc_delegation import (
    ACTION, APPROVED_BYTES, ORIGIN, OWNER, PARTIAL_BYTES, PROJECT, SCRIPTS, TASK_PATH, WORKER,
    canonical, fail_unless, install_partition_peer, resource_rpc, sha, stop_across_source_restart, wait_for,
)
from private_hc_mac_model_probe import PROBE_TIMEOUT, listener_pin, verify_witness
from private_hc_routing import TERMINAL_PROBE, core_env
from private_hc_worker_scope import TERMINAL_FIELDS


PIN = ("--holder", OWNER, "--generation", "1")
IDENTITY = ("pid", "cwd", "labels", "argv", "name", "state")
VERSION = "hc 0.1.23"


def command(argv, env=None, data=None, expect=0, timeout=12):
    result = sp.run(argv, env=env, input=data, capture_output=True, timeout=timeout)
    if expect is not None:
        fail_unless(result.returncode == expect, f"private command failed ({result.returncode}): {result.stderr.decode()[-1500:]}")
    return result


def output(result):
    return result.stdout.decode().strip()


def unavailable(result):
    return result.returncode != 0 and json.loads(result.stderr).get("error", {}).get("kind") == "unavailable"


@contextmanager
def discard_spawn_reply(path, source_socket, expected):
    """Forward one pinned run to the disposable source core and withhold its successful reply."""
    frame_limit = 1024 * 1024 + 1

    class Relay(socketserver.StreamRequestHandler):
        def handle(self):
            state = self.server
            try:
                self.connection.settimeout(8)
                with socket.socket(socket.AF_UNIX) as upstream:
                    upstream.settimeout(8)
                    upstream.connect(source_socket)
                    with upstream.makefile("rb") as reader:
                        while raw := self.rfile.readline(frame_limit):
                            fail_unless(len(raw) < frame_limit and raw.endswith(b"\n"), "invalid private request frame")
                            request = json.loads(raw)
                            method = request["method"]
                            if method == "terminal.run":
                                state.runs += 1
                                fail_unless(state.runs == 1 and request["params"] == expected,
                                            "unexpected or repeated run at the private reply-loss boundary")
                            else:
                                fail_unless(method in {"server.status", "terminal.list"}, "unexpected private method")
                            upstream.sendall(raw)
                            reply = reader.readline(frame_limit)
                            fail_unless(len(reply) < frame_limit and reply.endswith(b"\n"), "invalid private reply frame")
                            if method == "terminal.run":
                                native = json.loads(reply)
                                fail_unless(native.get("id") == request["id"] and "error" not in native
                                            and re.fullmatch(r"peer/t[0-9a-z]+", native.get("result", {}).get("address", "")),
                                            "native execution did not return a successful worker address")
                                state.address = native["result"]["address"]
                                return
                            self.wfile.write(reply)
            except (OSError, ValueError, RuntimeError, TypeError, KeyError) as error:
                state.errors.append(str(error))

    with socketserver.UnixStreamServer(str(path), Relay) as server:
        server.runs, server.address, server.errors = 0, None, []
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(2)
            path.unlink()
            fail_unless(not thread.is_alive(), "private spawn reply relay survived cleanup")


def reconcile_replacement_spawn(reconcile, controller, replacement_id, native_parent, original_parent,
                                pending, approval, report_id, report_args, report_text, reference):
    """Apply only when the replacement observation carries the original native parent."""
    for observer in (None, "f" * 32):
        missing = reconcile(observer, expect=1)
        fail_unless(not missing.stdout and b"does not match the expected remote spawn observer" in missing.stderr,
                    "an unselected or incorrectly selected replacement was allowed to reconcile")
    fail_unless(controller("action-reserve", *approval) == {"granted": False, "action": pending}
                and controller("action-status", ACTION) == pending and not controller("inbox"),
                "the replacement observation changed the original approval before reconciliation")

    attributed = native_parent == original_parent
    result = reconcile(replacement_id, expect=0 if attributed else 1)
    if not attributed:
        fail_unless(not result.stdout and b"remote spawn has no unique matching native terminal" in result.stderr
                    and controller("action-status", ACTION) == pending
                    and controller("action-reserve", *approval) == {"granted": False, "action": pending}
                    and controller(*report_args, *PIN, expect=3) is None
                    and controller("transfer", "--to", "codex:private-foreign-replacement", expect=4) is None
                    and not controller("inbox"),
                    "ambiguous native parent evidence released the spawn or report custody")
        return {"replacement_outcome": "refused-unattributable-parent", "spawn_state": "uncertain",
                "applied_spawn_receipts": 0, "durable_reports": 0, "durable_acknowledgments": 0}

    applied = json.loads(result.stdout)
    fail_unless(applied == json.loads(reconcile(replacement_id).stdout) == controller("action-status", ACTION)
                and (applied["state"], applied["reference"], applied["payload_sha256"])
                == ("applied", reference, pending["payload_sha256"])
                and controller("action-reserve", *approval) == {"granted": False, "action": applied},
                "the selected replacement did not settle the same original spawn exactly once")
    first, replay = controller(*report_args, *PIN), controller(*report_args, *PIN)
    ack = ("ack", report_id, *PIN)
    fail_unless(first["id"] == replay["id"] == report_id and not first["duplicate"] and replay["duplicate"]
                and controller(*ack)["acked"] and controller(*ack)["already_acked"],
                "the original report or acknowledgment was duplicated")
    stored, = controller("inbox")
    provenance = controller("native-report-source", report_id)
    fail_unless((stored["id"], stored["body"], stored["acked_by"], stored["acked_generation"])
                == (report_id, report_text, OWNER, 1)
                and (provenance["project"], provenance["action_id"], provenance["reference"], provenance["holder"],
                     provenance["generation"], provenance["target"], provenance["payload_sha256"], provenance["report_sha256"])
                == (PROJECT, ACTION, reference, OWNER, 1, applied["target"], pending["payload_sha256"], sha(report_text.encode()))
                and not controller("inbox", "--unacked"),
                "the receipt or report lost original custody after reconciliation")
    return {"replacement_outcome": "applied-original-parent", "spawn_state": "applied",
            "applied_spawn_receipts": 1, "durable_reports": 1, "durable_acknowledgments": 1}


def dashboard_publications(path, refresh):
    """Count atomic worker-receipt replacements during one private dashboard run."""
    moved_from, moved_to, queue_overflow = 0x40, 0x80, 0x4000
    event = struct.Struct("iIII")
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
    if fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    try:
        # Observe both halves of each same-directory rename so repeated
        # destination events cannot coalesce in the unread kernel queue.
        if libc.inotify_add_watch(fd, os.fsencode(path.parent), moved_from | moved_to) < 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))
        view = refresh()
        count = 0
        while True:
            try:
                events = os.read(fd, 65536)
            except BlockingIOError:
                return view, count
            offset = 0
            while offset < len(events):
                _watch, mask, _cookie, length = event.unpack_from(events, offset)
                offset += event.size
                name = events[offset:offset + length].rstrip(b"\0")
                offset += length
                fail_unless(not mask & queue_overflow, "private dashboard publication watch overflowed")
                if mask & moved_to and name == os.fsencode(path.name):
                    count += 1
    finally:
        os.close(fd)


def verify_combined_dashboard(view, *, qualified, core, total, host_available, worker_available):
    remote_lines = [line for line in view.splitlines() if line.startswith("remote:")]
    host_rows = [line for line in remote_lines if "host memory" in line]
    worker_rows = [line for line in remote_lines if "worker scope memory" in line]
    fail_unless(len(host_rows) == len(worker_rows) == 1, "the dashboard did not render each resource exactly once")
    host, = host_rows
    worker, = worker_rows
    fail_unless(host.startswith(f"remote: peer ({core})") and worker.startswith((f"remote: {qualified} ", f"remote: {qualified},")),
                "the dashboard attributed a resource to a different host or worker")
    scope = re.search(r"worker scope memory ([0-9]+\.[0-9]) MiB", worker)
    expected_total = f"of {total / (1 << 30):.1f} GiB available"
    fail_unless((host.endswith(expected_total) if host_available else host.endswith("host memory unavailable"))
                and (scope and float(scope[1]) > 0 if worker_available else worker.rstrip(")").endswith("worker scope memory unavailable")),
                "the dashboard did not independently verify the host and worker readings")


def private_agenttrail(cli, plan, tasks, env, scratch, cleanup):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    log = cleanup.enter_context((scratch / "agenttrail.log").open("wb"))
    node = shutil.which("node")
    fail_unless(node, "a Node.js executable is required for the private Agenttrail board")
    options = [item for task in tasks for item in ("--hos-task", task)]
    process = sp.Popen([node, cli, plan, "--port", str(port), "--no-open",
                        "--hos-exporter", SCRIPTS / "hos-plan-attribution", *options],
                       env=env, stdin=sp.DEVNULL, stdout=log, stderr=log)

    def retire():
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=4)
            except sp.TimeoutExpired:
                process.kill()
                process.wait(timeout=4)

    cleanup.callback(retire)
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def read_board(path="/board-lite"):
        fail_unless(process.poll() is None, "the private Agenttrail daemon exited")
        try:
            with http.open(f"http://127.0.0.1:{port}{path}", timeout=1) as response:
                return json.load(response)
        except OSError:
            return None

    return port, read_board


def reconcile_after_stop(scratch, args, source_env, ledger, source, peer, controller, approved, spawn_pin, worker,
                         *, restart_source=None):
    """Discard the native reply and settle only the exact observed postcondition."""
    action_id = "private-remote-stop"
    reference = approved["reference"]
    core, terminal = reference.split(":")
    address = f"{core}/{terminal}"
    before = source("get", address)
    pid, created = before["pid"], before["created_ms"]
    fail_unless(pid == worker["pid"] and type(pid) is int and pid > 1 and type(created) is int and created > 0,
                "cannot pin the original native worker before Stop")
    scope = [PROJECT, action_id, "--spawn-action-id", ACTION, *PIN, "--spawn-pin", spawn_pin,
             "--worker-pid", str(pid), "--worker-created-ms", str(created)]
    prepared = json.loads(command([SCRIPTS / "hos", "remote-stop-approval", *scope], ledger).stdout)
    expected = sha(canonical({"version": 2, "spawn_action_id": ACTION, "reference": reference,
                              "spawn_pin_sha256": sha(canonical(json.loads(spawn_pin.read_text()))),
                              "worker_pid": pid, "worker_created_ms": created}))
    fail_unless(prepared["version"] == 2 and prepared["target"] == f"terminal:{reference}"
                and prepared["payload_sha256"] == expected, "Stop approval did not bind the exact worker process")
    approval = (action_id, *PIN, "--kind", "cancel", "--target", f"terminal:{reference}",
                "--payload-sha256", expected)
    controller("action-approve", *approval)
    reservation = controller("action-reserve", *approval)
    fail_unless(reservation["granted"], "the original holder did not reserve the exact approved Stop")
    pending = reservation["action"]

    def observe(*, worker_pid=pid, created_ms=created, generation=1, expect=0):
        result = command([SCRIPTS / "hos", "reconcile-remote-stop", PROJECT, action_id,
                          "--spawn-action-id", ACTION, "--holder", OWNER, "--generation", str(generation),
                          "--spawn-pin", spawn_pin, "--worker-pid", str(worker_pid),
                          "--worker-created-ms", str(created_ms)], ledger, expect=expect)
        if expect:
            fail_unless(not result.stdout and controller("action-status", action_id) == pending,
                        "refusing an observation changed the pending Stop")
            return None
        return json.loads(result.stdout)

    observe(expect=1)
    cut = scratch / "partition-peer"
    cut_seen = scratch / "partition-observed"
    cut_seen.unlink(missing_ok=True)
    # Only this reservation gets a native delivery. The CLI's reply is deliberately discarded.
    with sp.Popen([args.hc, "--json", "kill", address], env=source_env,
                  stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL) as delivery:
        def exact_killed():
            native = peer("get", terminal)
            return native if (native["state"], native.get("reason"), native.get("pid")) == ("finished", "killed", pid) else None

        try:
            wait_for(exact_killed, "the destination did not observe the approved Stop", 7)
            cut.touch()
            wait_for(cut_seen.is_file, "the private route did not detach after the Stop", 8)
            wait_for(lambda: unavailable(source("get", address, expect=None)), "the source still reached the stopped worker")
            observe(expect=1)
            fail_unless(controller("action-reserve", *approval) == {"granted": False, "action": pending}
                        and controller("transfer", "--to", "codex:private-stop-successor", expect=4) is None,
                        "an unresolved Stop reopened delivery or permitted transfer")
        finally:
            if delivery.poll() is None:
                delivery.terminate()
                delivery.wait(timeout=4)
            cut.unlink(missing_ok=True)

    if restart_source is not None:
        restart_source(lambda: observe(expect=1))

    def original_tombstone():
        result = source("get", address, expect=None)
        if result.returncode == 0:
            return json.loads(result.stdout)

    observed = wait_for(original_tombstone, "the original source did not regain the destination tombstone", 18)
    fail_unless((observed["state"], observed["reason"], observed["pid"], observed["created_ms"])
                == ("finished", "killed", pid, created),
                "the source regained a different worker after its private reconnect")
    observe(worker_pid=pid + 1, expect=1)
    observe(created_ms=created + 1, expect=1)
    observe(generation=2, expect=1)
    settled = observe()
    fail_unless(settled["state"] == "applied" and settled["reference"] == reference and observe() == settled
                and controller("action-reserve", *approval) == {"granted": False, "action": settled},
                "the exact observed Stop was not settled idempotently")
    events = [entry for entry in controller("journal") if entry["event"] == "action_applied"
              and json.loads(entry["detail"]).get("id") == action_id]
    fail_unless(len(events) == 1, "the operator reconciler recorded more than one Stop")
    return {"remote_stop_reply_discarded": True, "remote_stop_native_deliveries": 1,
            "remote_stop_settled_by_operator_cli": True, "pending_stop_fenced_retry_and_transfer": True,
            "live_disconnected_stale_and_wrong_stop_evidence_refused": True,
            **({"same_core_restarted_after_exact_source_process_exit": True,
                "original_holder_and_parent_restored": True} if restart_source is not None else {})}


@contextmanager
def destination(args, scratch, remote_pids, scratch_state):
    if args.local:
        root = str(scratch / "destination")
        env = core_env(Path(root), str(args.hc))

        def invoke(*argv, data=None, expect=0):
            return command(argv, env=env, data=data, expect=expect)

        yield root, env, None, invoke, str(args.hc)
        return

    if args.linux_ssh:
        from private_hc_cross_host_memory import linux_destination

        with linux_destination(args.hc, args.ssh_host, scratch_state) as (root, env, transport, _remote):
            prefix = ("/usr/bin/env", "-i", *(f"{key}={value}" for key, value in env.items()))

            def invoke(*argv, data=None, expect=0):
                return command([*transport, shlex.join([*prefix, *argv])], data=data, expect=expect)

            yield str(root), env, transport, invoke, str(root / "bin/hc")
        return

    nonce = uuid.uuid4().hex[:12]
    root = "/tmp/hos-report-reconnect-" + nonce
    env = {f"XDG_{key}": f"{root}/{key.lower()}" for key in ("CONFIG_HOME", "STATE_HOME", "DATA_HOME", "CACHE_HOME", "RUNTIME_DIR")}
    env.update(HOME=f"{root}/home", HC_SOCKET=f"{root}/core.sock", HC_SESSION=f"report-{nonce}", TERM="xterm-256color",
               PATH=f"{args.remote_hc.parent}:/usr/bin:/bin")
    prefix = ("/usr/bin/env", "-i", *(f"{key}={value}" for key, value in env.items()))
    control = scratch / "ssh.sock"
    timeout = args.ssh_timeout
    keepalive = min(15, max(4, timeout // 3)) if timeout else 4
    ssh = ["ssh", "-T", "-S", str(control), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", f"HostKeyAlias={args.ssh_host_key_alias}", "-o", f"ConnectTimeout={timeout or 5}", "-o", "ConnectionAttempts=1",
           "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
           "-o", f"ServerAliveInterval={keepalive}", "-o", "ServerAliveCountMax=2"]
    master_log = scratch / "ssh-master.stderr"
    with master_log.open("wb") as errors:
        master = sp.Popen([*ssh, "-M", "-N", args.ssh_host], stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=errors)
    created = False
    try:
        wait_for(lambda: control.is_socket() or master.poll() is not None,
                 "fresh private SSH control socket did not open", timeout or 7)
        fail_unless(control.is_socket() and master.poll() is None,
                    f"private strict SSH master exited: {master_log.read_text(errors='replace')[-1000:]}")
        transport = [*ssh, "-o", "ControlMaster=no", "-o", "ProxyCommand=/usr/bin/false", args.ssh_host]

        def invoke(*argv, data=None, expect=0):
            fail_unless(control.is_socket() and master.poll() is None, "private SSH master is no longer available")
            return command([*transport, shlex.join([*prefix, *argv])], data=data, expect=expect, timeout=timeout or 12)

        fail_unless(output(invoke("/usr/bin/uname", "-s")) == "Darwin" and output(invoke(str(args.remote_hc), "-V")) == VERSION,
                    "authenticated destination OS or Herdr version changed")
        invoke("/bin/mkdir", "-m", "700", root)
        created = True
        invoke("/bin/mkdir", "-m", "700", env["HOME"], *(path for key, path in env.items() if key.startswith("XDG_")))
        yield root, env, transport, invoke, str(args.remote_hc)
    finally:
        try:
            if created:
                try:
                    invoke("/bin/test", "!", "-S", env["HC_SOCKET"])
                    for pid in remote_pids:
                        invoke("/bin/ps", "-p", str(pid), "-o", "pid=", expect=1)
                    invoke("/bin/rm", "-r", root)
                    invoke("/bin/test", "!", "-e", root)
                except (OSError, RuntimeError, sp.SubprocessError) as error:
                    raise RuntimeError(f"private destination cleanup could not be verified at {root}: {error}") from error
        finally:
            if control.is_socket() and master.poll() is None:
                command([*ssh, "-O", "exit", args.ssh_host], expect=None, timeout=timeout or 5)
            if master.poll() is None:
                master.terminate()
                master.wait(timeout=5)
            fail_unless(not control.exists(), "private SSH control socket survived teardown")


def proof(args):
    mac_omlx = listener_pin(*args.mac_omlx_listener) if args.mac_omlx_listener else None
    with tempfile.TemporaryDirectory(prefix="hc-report-") as temporary:
        scratch = Path(temporary)
        env = core_env(scratch / "source", str(args.hc))
        ledger = dict(env, HOS_SUPERVISOR_STATE_DIR=str(scratch / "ledger"), HOS_SUPERVISOR_POLICY="cloud-only")
        fail_unless(output(command([args.hc, "-V"], env)) == VERSION, "source Herdr version changed")

        def source(*argv, expect=0):
            result = command([args.hc, "--json", *argv], env, expect=expect, timeout=args.ssh_timeout or 12)
            return json.loads(result.stdout) if expect == 0 else result

        def controller(*argv, expect=0):
            result = command([sys.executable, "-B", SCRIPTS / "hos-supervisor", "--project", PROJECT, *argv], ledger, expect=expect)
            return json.loads(result.stdout) if result.stdout else None

        def screen(address):
            return source("read", address, "--lines", "60")["text"]

        remote_pids = []
        scratch_state = {"core_may_be_live": False}
        with destination(args, scratch, remote_pids, scratch_state) as (root, peer_env, transport, remote, peer_hc), ExitStack() as cleanup:
            def peer(*argv):
                return json.loads(remote(peer_hc, "--json", *argv).stdout)

            def upload(path, data):
                remote("/bin/sh", "-c", 'umask 077; /bin/cat > "$1"', "sh", path, data=data)

            def verify_stopped(socket_path, pids, probe):
                wait_for(lambda: probe("/bin/test", "!", "-S", socket_path, expect=None).returncode == 0,
                         "private native socket survived", 3)
                for pid in pids:
                    wait_for(lambda: probe("/bin/ps", "-p", str(pid), "-o", "pid=", expect=None).returncode == 1,
                             "private core or terminal process survived", 3)

            def stop(call, socket_path, pids, probe, *, linux_scratch=None, verify_scope=None):
                fail_unless(call("server", "stop").get("stopped") is True, "private core did not stop")
                verify_stopped(socket_path, pids, probe)
                if verify_scope is not None:
                    verify_scope()
                if linux_scratch is not None:
                    linux_scratch["core_may_be_live"] = False

            seed = scratch / "seed"
            command(["git", "init", "-q", seed], env)
            (seed / TASK_PATH).write_bytes(APPROVED_BYTES)
            git = ["git", "-C", seed]
            command([*git, "add", TASK_PATH], env)
            command([*git, "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
                     "commit", "--no-gpg-sign", "-qm", "Private report seed"], env)
            head = output(command([*git, "rev-parse", "HEAD"], env))
            bundle = scratch / "seed.bundle"
            command([*git, "bundle", "create", bundle, "HEAD"], env)
            upload(f"{root}/seed.bundle", bundle.read_bytes())
            upload(f"{root}/pinned-worker.py", WORKER.encode())
            if mac_omlx:
                probe = Path(__file__).with_name("private_hc_mac_model_probe.py")
                probe_source = probe.read_bytes()
                upload(f"{root}/{probe.name}", probe_source)
            repo = f"{root}/repo"
            remote("git", "clone", "-q", "--no-checkout", f"{root}/seed.bundle", repo)
            remote("git", "-C", repo, "remote", "set-url", "origin", ORIGIN)
            remote("git", "-C", repo, "worktree", "add", "-q", "--detach", f"{root}/work", head)
            checkout = output(remote("/bin/sh", "-c", 'cd "$1" && pwd -P', "sh", f"{root}/work"))
            common = output(remote("git", "-C", checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"))
            checkout_git = ("git", "--no-optional-locks", "-C", checkout)
            if args.partial_edits:
                index_path = output(remote(*checkout_git, "rev-parse", "--path-format=absolute", "--git-path", "index"))
                original_index = remote("/bin/cat", index_path).stdout
                fail_unless(original_index and remote(*checkout_git, "status", "--porcelain=v1", "-z").stdout == b"",
                            "the private checkout was already dirty before the approved edit")

            def verify_checkout(phase):
                fail_unless(output(remote(*checkout_git, "rev-parse", "--verify", "HEAD")) == head,
                            f"the destination revision changed {phase}")
                status = remote(*checkout_git, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
                if args.partial_edits:
                    fail_unless(status == b" M " + os.fsencode(TASK_PATH) + b"\0"
                                and remote("/bin/cat", f"{checkout}/{TASK_PATH}").stdout == PARTIAL_BYTES
                                and remote("/bin/cat", index_path).stdout == original_index,
                                f"the exact unstaged tracked edit or index was changed {phase}")
                else:
                    fail_unless(not status, f"the destination checkout became dirty {phase}")
            scope = None
            if args.linux_worker_scope_memory:
                scope_unit = f"hos-private-worker-{uuid.uuid4().hex}.scope"
                scope_helper = f"{root}/worker-scope.py"
                upload(scope_helper, Path(__file__).with_name("private_hc_worker_scope.py").read_bytes())

                def scope_call(mode, request=None, expect=0):
                    return remote("/usr/bin/python3", "-B", scope_helper, mode, scope_unit,
                                  data=canonical(request) if request is not None else None, expect=expect)

                scope = {"unit": scope_unit, **json.loads(scope_call("prepare").stdout)}

                def verify_scope_retired():
                    wait_for(lambda: scope_call("unloaded", expect=None).returncode == 0,
                             "the exclusive private worker scope did not unload", 10)

            overview_token = None
            if args.linux_worker_overview:
                overview_token = uuid.uuid4().hex
                overview_unit = f"hos-remote-worker-{overview_token}.scope"
                peer_lib = Path(peer_env["HOME"]) / ".local/lib/herdr-opencode-supervised"
                remote("mkdir", "-m", "700", "-p", str(peer_lib))
                for script in ("hos", "hos-activate", "hos-remote-scope"):
                    path = str(peer_lib / script)
                    upload(path, (SCRIPTS / script).read_bytes())
                    remote("chmod", "700", path)
                peer_launcher = str(peer_lib / "hos-remote-scope")
                uid = output(remote("id", "-u"))
                fail_unless(re.fullmatch(r"[1-9][0-9]*", uid), "the worker overview needs an unprivileged peer")
                (scratch / "source/bin/hos").symlink_to(SCRIPTS / "hos")

                def verify_scope_retired():
                    def unloaded():
                        probe = remote("/usr/bin/env", f"XDG_RUNTIME_DIR=/run/user/{uid}", "/usr/bin/systemctl",
                                       "--user", "show", "--property=LoadState", "--value", overview_unit, expect=None)
                        return probe.returncode in (0, 1) and output(probe) == "not-found"

                    wait_for(unloaded, "the enrolled remote worker scope did not unload", 10)

            if args.linux_ssh:
                scratch_state["core_may_be_live"] = True
            started = peer("server", "start")
            cleanup.callback(stop, peer, peer_env["HC_SOCKET"], remote_pids, remote,
                             linux_scratch=scratch_state if args.linux_ssh else None,
                             verify_scope=verify_scope_retired if scope is not None or overview_token else None)
            if args.linux_ssh:
                remote_pids.append(started["pid"])
            source_started = source("server", "start")
            source_pids = [source_started["pid"]]
            source_socket = env["HC_SOCKET"]

            def local_probe(*argv, **kwargs):
                return command(argv, env, **kwargs)

            def retire_source():
                stop(source, source_socket, source_pids, local_probe)

            def cleanup_source():
                if Path(source_socket).is_socket():
                    retire_source()
                else:
                    verify_stopped(source_socket, source_pids, local_probe)

            cleanup.callback(cleanup_source)
            local_core = source("server", "status")["core"]["id"]
            remote_status = peer("server", "status")
            if args.linux_ssh:
                fail_unless(remote_status["pid"] == started["pid"], "private Linux daemon changed after startup")
            remote_core = remote_status["core"]["id"]
            fail_unless(local_core != remote_core, "the two private cores collided")
            via = scratch / "peer-via.py"
            install_partition_peer(via, peer_env, ssh=transport)
            via_command = shlex.join([sys.executable, str(via)])
            target = source("machine", "add", "--temp", "--name", "peer", "--via", via_command,
                            "--session", peer_env["HC_SESSION"])
            fail_unless(target["id"] == remote_core, "private transport reached another core")
            terminal = scratch / "terminal-probe.py"
            terminal.write_text(TERMINAL_PROBE)

            def local_terminal(role, name):
                row = source("run", "--bg", "--no-parent", "--no-notify", "--name", name,
                             "--label", f"fixture={role}", "--", sys.executable, "-u", str(terminal), role)
                source_pids.append(source("get", row["address"])["pid"])
                return row["address"]

            parent = local_terminal("source", "private-report-parent")
            blocker = peer("run", "--bg", "--no-parent", "--no-notify", "--name", "private-peer-blocker",
                           "--", "/bin/sleep", "90")["address"]
            remote_pids.append(peer("get", blocker)["pid"])
            fail_unless(blocker == parent, "expected private same-address control")
            sentinel = local_terminal("sentinel", "private-pinned-worker")
            sentinel_before = source("get", sentinel)
            evidence_path = f"{root}/worker-evidence.jsonl"
            partition = {key: f"{root}/partition-{key}" for key in ("started", "finish", "callbacks")}
            digest = sha(checkout.encode())
            labels = {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": digest}
            spec = {"project": PROJECT, "action": ACTION, "labels": labels, "source_core": local_core, "parent": parent,
                    "destination_core": remote_core, "checkout": checkout, "git_common_dir": common, "origin": ORIGIN,
                    "lineage": head, "revision": head, "task": TASK_PATH, "evidence": evidence_path, "partition": partition}
            if args.replace_source_before_spawn_reconcile:
                spec["finish_after_report_replay"] = True
            if args.ssh_timeout:
                spec["finish_timeout"] = 20 + 3 * args.ssh_timeout
                spec["callback_timeout"] = args.ssh_timeout
            if mac_omlx:
                spec.update(mac_omlx=mac_omlx, mac_omlx_timeout=PROBE_TIMEOUT, mac_omlx_probe_sha256=sha(probe_source))
            if args.partial_edits:
                spec["partial_edit"] = {"path": TASK_PATH, "before_sha256": sha(APPROVED_BYTES),
                                        "content": PARTIAL_BYTES.decode()}
            if scope is not None:
                spec["worker_scope"] = scope
            worker_command = ["/usr/bin/python3", "-u", f"{root}/pinned-worker.py", canonical(spec).decode()]
            worker = worker_command
            if scope is not None:
                runtime = f"/run/user/{scope['uid']}"
                worker = [
                    "/usr/bin/env", f"XDG_RUNTIME_DIR={runtime}", f"DBUS_SESSION_BUS_ADDRESS=unix:path={runtime}/bus",
                    "/usr/bin/systemd-run", "--user", "--scope", "--quiet", "--collect", f"--unit={scope['unit']}",
                    "--property=Delegate=no", "--property=KillMode=control-group", "--",
                    "/usr/bin/env", "-u", "DBUS_SESSION_BUS_ADDRESS", f"XDG_RUNTIME_DIR={peer_env['XDG_RUNTIME_DIR']}",
                    *worker_command,
                ]
            spawn_data = spec
            if overview_token:
                worker = [peer_launcher, "launch", "--token", overview_token, "--", *worker_command]
            if overview_token or args.remote_stop_reconcile or args.dispatch_remote_spawn:
                spawn_data = {"source_core": local_core, "peer": "peer", "core": remote_core,
                              "route": [via_command, True, peer_env["HC_SESSION"]], "parent": parent,
                              "cwd": checkout, "name": "private-pinned-worker", "argv": worker}
                spawn_pin = scratch / "approved-spawn.json"
                spawn_pin.write_bytes(canonical(spawn_data))
            spawn_digest = sha(canonical(spawn_data))
            approval = (ACTION, *PIN, "--kind", "spawn", "--target", f"worktree:{remote_core}:{digest}", "--payload-sha256", spawn_digest)
            controller("init", "--holder", OWNER)
            authority = controller("owner")
            controller("action-approve", *approval)
            grant = scratch / "approved-delegation.json"
            wait_for(lambda: "READY source" in screen(parent), "private source parent was not ready")
            loss_evidence = {}
            if args.dispatch_remote_spawn:
                client = ledger

                def spawn_operator(mode, *, owner=PIN, pin=spawn_pin, expect=0, timeout=None):
                    return command([SCRIPTS / "hos", f"{mode}-remote-spawn", PROJECT, ACTION, *owner, "--pin-file", pin],
                                   client, expect=expect, timeout=timeout or args.ssh_timeout or 12)

                changed = scratch / "changed-spawn.json"
                changed.write_bytes(canonical({**spawn_data, "name": "unapproved-worker-name"}))
                spawn_operator("dispatch", pin=changed, expect=1)
                fail_unless(controller("action-status", ACTION)["state"] == "approved",
                            "an altered pin reserved the approved remote launch")
                if args.drop_spawn_reply:
                    relay_path = scratch / "spawn.sock"
                    expected = {key: spawn_data[key] for key in ("cwd", "name", "argv")}
                    expected.update(on=remote_core, caller=parent, labels=labels, no_notify=True)
                    relay = cleanup.enter_context(discard_spawn_reply(relay_path, source_socket, expected))
                    client = dict(ledger, HC_SOCKET=str(relay_path))
                    failed = spawn_operator("dispatch", expect=1, timeout=30)
                    pending = controller("action-status", ACTION)
                    fail_unless(not failed.stdout and b"remote dispatch outcome is uncertain" in failed.stderr
                                and (pending["state"], pending["reference"], pending["payload_sha256"])
                                == ("uncertain", None, spawn_digest) and relay.runs == 1 and not relay.errors
                                and relay.address is not None, f"one successful native dispatch was not held uncertain: {relay.errors}")
                    qualified = relay.address
                    address = qualified.split("/", 1)[1]
                else:
                    applied = json.loads(spawn_operator("dispatch", timeout=max(30, args.ssh_timeout or 0)).stdout)
                    address_match = re.fullmatch(rf"{remote_core}:(t[0-9a-z]+)", applied.get("reference") or "")
                    fail_unless(address_match and applied["state"] == "applied"
                                and json.loads(spawn_operator("dispatch").stdout) == applied,
                                "remote dispatcher did not preserve the exact applied receipt")
                    address = address_match[1]
                    qualified = f"peer/{address}"
            else:
                fail_unless(controller("action-reserve", *approval)["granted"], "private spawn had no exact grant")
                args_labels = [value for key, label in labels.items() for value in ("--label", f"{key}={label}")]
                grant.write_bytes(canonical(["run", "--bg", "--on", "peer", "--name", "private-pinned-worker", "--no-notify",
                                             "--cwd", checkout, *args_labels, "--", *worker]))
                source("send", parent, "HOS-START-PINNED-WORKER")
                qualified, address = wait_for(lambda: re.search(r"(?m)^DELEGATED ADDRESS (peer/(t[0-9a-z]+))\s*$", screen(parent)),
                                              "one approved native launch did not occur").groups()
            original = peer("get", address)
            remote_pids.append(original["pid"])
            exact = f"{remote_core}/{address}"
            reference = f"{remote_core}:{address}"
            fail_unless(address == sentinel and not grant.exists() and original["argv"] == worker and original["labels"] == labels
                        and original["cwd"] == checkout and source("get", exact)["parent"] == parent,
                        "private worker did not match its approved launch and reverse parent")
            wait_for(lambda: "PINNED-READY " + head in screen(qualified), "private worker rejected checkout or reverse grant")
            if args.drop_spawn_reply:
                replay = spawn_operator("dispatch", expect=1)
                fail_unless(not replay.stdout and controller("action-status", ACTION) == pending
                            and relay.runs == 1 and not relay.errors,
                            "the uncertain spawn allowed redispatch before the route was cut")
            elif args.dispatch_remote_spawn:
                reconciled = json.loads(spawn_operator("reconcile").stdout)
                fail_unless(reconciled == applied, "dispatcher and reconciler receipts differ")
            elif overview_token or args.remote_stop_reconcile:
                applied = json.loads(command([SCRIPTS / "hos", "reconcile-remote-spawn", PROJECT, ACTION,
                                              *PIN, "--pin-file", spawn_pin], ledger).stdout)
            else:
                applied = controller("action-resolve", ACTION, *PIN, "--outcome", "applied", "--reference", reference)
            if overview_token:
                selection = [PROJECT, ACTION, "--remote-spawn-pin", spawn_pin]
                enrollment = json.loads(command([SCRIPTS / "hos", "status", "--remote-worker-fingerprint",
                                                 *selection], ledger).stdout)
                fingerprint = enrollment["scope_fingerprint"]
                fail_unless(enrollment == {"peer": "peer", "core": remote_core, "address": qualified,
                                           "scope_fingerprint": fingerprint} and re.fullmatch(r"[a-f0-9]{64}", fingerprint),
                            "the normal HOS enrollment command did not attest the approved remote worker")
                overview_args = ["--remote-worker-memory", *selection, "--scope-fingerprint", fingerprint]
                dashboard_host_env = scratch / "dashboard-host.env"
                dashboard_pin = scratch / "dashboard-worker.json"
                dashboard_env = dict(ledger, HOS_HOST_ENV=str(dashboard_host_env))
                plan_repo = scratch.resolve() / "plan"
                plan_repo.mkdir()
                plan_task, other_task, plan_assignment = "scoped-worker", "other-worker", "private-remote"
                (plan_repo / "PLAN.md").write_text(
                    "# Private worker plan\n\n## Work {#work}\n"
                    f"- [~] Selected worker {{#{plan_task}}}\n  by: {plan_assignment}\n"
                    f"- [ ] Other task {{#{other_task}}}\n  by: {plan_assignment}\n"
                )
                plan_git = ["git", "-C", plan_repo]
                command([*plan_git, "init", "-q"], env)
                command([*plan_git, "add", "PLAN.md"], env)
                command([*plan_git, "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
                         "commit", "--no-gpg-sign", "-qm", "Private attribution plan"], env)
                plan_revision = output(command([*plan_git, "rev-parse", "HEAD"], env))
                empty_assignments = scratch / "empty-plan-assignments"
                empty_assignments.mkdir()
                observation_pin = Path(ledger["HOS_SUPERVISOR_STATE_DIR"]) / "remote-dashboard-observation.json"
                if args.combined_remote_dashboard:
                    route_pin = {key: spawn_data[key] for key in ("source_core", "peer", "core", "route")}
                    host_pin = scratch / "dashboard-host-route.json"
                    wrong_host_pin = scratch / "dashboard-wrong-host-route.json"
                    host_pin.write_bytes(canonical(route_pin))
                    wrong_host_pin.write_bytes(canonical({**route_pin, "route": ["unapproved-route", *route_pin["route"][1:]]}))
                    host_pin.chmod(0o600)
                    wrong_host_pin.chmod(0o600)
                    host_total = int(output(remote("awk", '$1 == "MemTotal:" { print $2 }', "/proc/meminfo"))) * 1024
                    fail_unless(host_total > 0, "the destination did not report a positive host memory total")

                def refresh_dashboard(*, publications=1):
                    def refresh():
                        return output(command([SCRIPTS / "hos-dash"], dashboard_env,
                                              timeout=30 if args.combined_remote_dashboard else 12))

                    private_settings = {"worker pin path": str(dashboard_pin), "spawn pin path": str(spawn_pin),
                                        "worker fingerprint": fingerprint, "worker command": worker_command[-1]}
                    if args.combined_remote_dashboard:
                        view, writes = dashboard_publications(observation_pin, refresh)
                        fail_unless(writes == publications, f"expected {publications} worker receipt publications, saw {writes}")
                        private_settings.update({"host pin path": str(host_pin), "wrong host pin path": str(wrong_host_pin)})
                        resource_lines = [line for line in view.splitlines() if line.startswith("remote:")]
                        fail_unless(all(via_command not in line for line in resource_lines),
                                    "HOS remote resource rows displayed the native route command")
                    else:
                        view = refresh()
                    displayed = [name for name, value in private_settings.items() if value in view]
                    fail_unless(not displayed, f"the ordinary dashboard displayed private settings: {', '.join(displayed)}")
                    return view

                def expect_combined_readings(view, *, host_available, worker_available):
                    if args.combined_remote_dashboard:
                        verify_combined_dashboard(view, qualified=qualified, core=remote_core, total=host_total,
                                                  host_available=host_available, worker_available=worker_available)
                        receipt = json.loads(observation_pin.read_bytes())
                        amount = receipt.get("memory_current_bytes")
                        fail_unless((type(amount) is int and amount > 0) if worker_available else amount is None,
                                    "the dashboard published a worker sample without the approved scope")

                def dashboard_worker_row(view):
                    rows = [line for line in view.splitlines() if line.startswith(f"remote: {qualified} ")]
                    fail_unless(len(rows) == 1 and f"HOS project {PROJECT}" in rows[0],
                                "the ordinary dashboard did not show the approved worker inventory")
                    return rows[0]

                def expect_dashboard_inventory_only():
                    view = refresh_dashboard(publications=0)
                    dashboard_worker_row(view)
                    fail_unless(not any("worker scope memory" in row or "host memory" in row
                                        for row in view.splitlines() if row.startswith("remote:")),
                                "an unconfigured dashboard displayed remote memory")

                def configure_dashboard(binding, *, host_selection=None):
                    dashboard_pin.write_bytes(canonical({"version": 2, "project": PROJECT, "action_id": ACTION,
                                                         "spawn_pin": str(spawn_pin), "scope_fingerprint": binding,
                                                         "plan_repo": str(plan_repo), "plan_task": plan_task,
                                                         "plan_assignment": plan_assignment, "plan_revision": plan_revision}))
                    dashboard_pin.chmod(0o600)
                    settings = f"HOS_DASH_REMOTE_WORKER={shlex.quote(str(dashboard_pin))}\n"
                    if args.combined_remote_dashboard:
                        settings += f"HOS_DASH_REMOTE_HOST={shlex.quote(str(host_selection or host_pin))}\n"
                    dashboard_host_env.write_text(settings)

                def plan_export(task, expect=0):
                    return command([SCRIPTS / "hos-plan-attribution", "--repo", plan_repo, "--task", task,
                                    "--assignments-dir", empty_assignments], dashboard_env, expect=expect)

                def expect_plan_attribution():
                    info = observation_pin.lstat()
                    fail_unless(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                                and stat.S_IMODE(info.st_mode) == 0o600,
                                "the worker observation receipt did not remain private")
                    observation = json.loads(observation_pin.read_bytes())
                    report = json.loads(plan_export(plan_task).stdout)
                    memory, time_ms = (observation[key] for key in ("memory_current_bytes", "observed_unix_ms"))
                    fail_unless(type(memory) is int and memory > 0 and type(time_ms) is int and time_ms > 0
                                and report == {"task_id": plan_task, "assignment": plan_assignment, "remote_worker": {
                                    "address": qualified, "memory_current_bytes": memory, "observed_unix_ms": time_ms,
                                }},
                                "the export did not show only the approved task's qualified worker observation")
                    return time_ms

                def expect_plan_unavailable(task=plan_task):
                    unavailable_export = plan_export(task, expect=2)
                    fail_unless(not unavailable_export.stdout, "the exporter displayed a rejected worker observation")

                def expect_dashboard_memory():
                    view = refresh_dashboard()
                    row = dashboard_worker_row(view)
                    sample = re.search(r"worker scope memory ([0-9]+\.[0-9]) MiB\)$", row)
                    fail_unless(sample and float(sample[1]) > 0, "the ordinary dashboard did not display scoped worker memory")
                    expect_combined_readings(view, host_available=True, worker_available=True)

                dashboard_host_env.write_text("")
                expect_dashboard_inventory_only()
                if args.combined_remote_dashboard:
                    configure_dashboard(fingerprint, host_selection=wrong_host_pin)
                    expect_combined_readings(refresh_dashboard(), host_available=False, worker_available=True)
                    expect_plan_attribution()
                configure_dashboard(fingerprint)
                expect_dashboard_memory()
                first_plan_observed_ms = expect_plan_attribution()
                expect_plan_unavailable(other_task)
                if args.agenttrail_cli:
                    board_port, read_board = private_agenttrail(args.agenttrail_cli, plan_repo, (plan_task, other_task),
                                                               dashboard_env, scratch, cleanup)

                    def board_with_expected_worker(sample):
                        board = read_board()
                        if board is None:
                            return None
                        tasks = {node["id"]: node for node in board["plan"] if node["level"] == "task"}
                        if set(tasks) != {plan_task, other_task}:
                            return None
                        fail_unless("hosRemoteWorker" not in tasks[other_task],
                                    "Agenttrail displayed the worker on an unrelated task")
                        if args.map_output_dir:
                            fail_unless(board["project"] == panel["project"]
                                        and all(task["parent"] == "work" for task in tasks.values()),
                                        "Agenttrail did not place the two private tasks in the expected project and component")
                        return board if tasks[plan_task].get("hosRemoteWorker") == sample else None

                    def expect_board_sample(phase=None):
                        observation = json.loads(plan_export(plan_task).stdout)["remote_worker"]
                        expected = {"assignment": plan_assignment, **observation}
                        board = wait_for(lambda: board_with_expected_worker(expected),
                                         "Agenttrail did not show the approved worker", 19)
                        if phase:
                            capture_map(phase, board, expected)
                        return expected["observed_unix_ms"]

                    if args.map_output_dir:
                        panel = wait_for(lambda: read_board("/panel"), "private Agenttrail project was unavailable", 12)
                        fail_unless((panel["app"], panel["repoPath"], panel["port"])
                                    == ("agenttrail", str(plan_repo), board_port),
                                    "the private Agenttrail project differs from the fixture plan")
                        capture_map = start_map_panel(args, scratch, plan_repo, board_port, cleanup)
                        expect_dashboard_memory()
                    first_plan_observed_ms = expect_board_sample("connected" if args.map_output_dir else None)
            denied = {"granted": False, "action": pending if args.drop_spawn_reply else applied}
            scope_evidence = {}
            if scope is not None:
                scope_request = {
                    "hc": peer_hc, "core": remote_core, "terminal": {key: original[key] for key in TERMINAL_FIELDS},
                    "unit": scope["unit"], "boot_id": scope["boot_id"], "command": worker_command,
                    "approved_spawn_sha256": spawn_digest,
                }
                pin = json.loads(scope_call("pin", scope_request).stdout)
                fail_unless(set(pin) == {"binding"} and re.fullmatch(r"[a-f0-9]{64}", pin["binding"]),
                            "the destination-local initial scope binding is invalid")
            receipt = {"project": PROJECT, "action": ACTION, "head": head, "sha256": sha(APPROVED_BYTES),
                       "core": remote_core, "terminal": address}
            if args.partial_edits:
                receipt["partial_sha256"] = sha(PARTIAL_BYTES)

            def exists(path):
                return remote("/bin/test", "-f", path, expect=None).returncode == 0

            def callbacks():
                scan = remote("/bin/sh", "-c", 'test -f "$1" && exec /bin/cat "$1"', "sh",
                              partition["callbacks"], expect=None)
                if scan.returncode != 1:
                    fail_unless(scan.returncode == 0, "could not read the pinned worker callback evidence")
                    return [json.loads(row) for row in output(scan).splitlines()]

            source("send", exact, "HOS-EXECUTE-PINNED")
            wait_for(lambda: exists(partition["started"]), "approved worker did not enter its synthetic task")
            if args.partial_edits:
                verify_checkout("before partition")
            offline = scratch / "partition-peer"
            offline.touch()
            try:
                wait_for((scratch / "partition-observed").is_file, "owned transport did not disconnect", 8)
                wait_for(lambda: unavailable(source("get", exact, expect=None)), "native source did not observe peer loss")
                fail_unless(not exists(evidence_path) and all(peer("get", address)[key] == original[key] for key in IDENTITY)
                            and controller("action-reserve", *approval) == denied and controller("owner") == authority,
                            "private worker, consumable grant, or authority did not survive the partition")
                if overview_token:
                    expect_plan_unavailable()
                    disconnected = output(command([SCRIPTS / "hos", "status", *overview_args], ledger))
                    fail_unless(f"remote: {qualified}, worker scope memory unavailable" in disconnected,
                                "a disconnected worker displayed memory")
                    disconnected_dashboard = refresh_dashboard()
                    expect_combined_readings(disconnected_dashboard, host_available=False, worker_available=False)
                    fail_unless(f"remote: {qualified}, worker scope memory unavailable" in disconnected_dashboard
                                and not re.search(r"worker scope memory [0-9]", disconnected_dashboard),
                                "the ordinary dashboard displayed worker memory during disconnect")
                    if args.map_output_dir:
                        board = wait_for(lambda: board_with_expected_worker(None),
                                         "the private board retained the disconnected worker", 20)
                        capture_map("disconnected", board, None)
                remote("/usr/bin/touch", partition["finish"])
                failed = wait_for(callbacks, "offline worker did not attempt its native callback",
                                  PROBE_TIMEOUT + 12 if mac_omlx else 10)
                recorded = remote("/bin/cat", evidence_path).stdout
                if mac_omlx:
                    native_receipt = json.loads(recorded)
                    fail_unless(isinstance(native_receipt, dict), "Mac oMLX receipt was not a JSON object")
                    receipt["mac_omlx"] = verify_witness(mac_omlx, native_receipt.get("mac_omlx"))
                marker = f'RECEIVED source <hc from="{qualified}">HOS-RESULT-{sha(canonical(receipt))[:16]}</hc>'
                fail_unless(len(failed) == 1 and failed[0]["rc"] != 0 and failed[0]["error"] == "unavailable"
                            and recorded == canonical(receipt) + b"\n"
                            and not controller("inbox") and marker not in screen(parent),
                            "expected one completed offline effect and no native report delivery")
                report_text = canonical(receipt).decode()
                report_id = sha(canonical(["private-worker-report", PROJECT, ACTION, reference, report_text]))[:32]
                report_args = ("report", "--id", report_id, "--worker", "private-pinned-worker", "--spawn", ACTION,
                               "--reference", reference, "--native-provenance", "--text", report_text)
                if args.drop_spawn_reply:
                    refused = spawn_operator("reconcile", expect=1)
                    fail_unless(not refused.stdout and b"remote spawn route is unavailable" in refused.stderr
                                and controller(*report_args, *PIN, expect=3) is None
                                and controller("transfer", "--to", "codex:private-remote-successor", expect=4) is None
                                and controller("action-reserve", *approval) == denied
                                and controller("action-status", ACTION) == pending and not controller("inbox"),
                                "a late result resolved the uncertain action, allowed transfer or was published offline")
                if args.partial_edits or mac_omlx:
                    verify_checkout("while the native route was disconnected")
            finally:
                offline.unlink(missing_ok=True)

            def connected():
                result = source("get", exact, expect=None)
                return json.loads(result.stdout) if result.returncode == 0 else None

            routed = wait_for(connected, "the original private route did not reconnect", max(18, args.ssh_timeout or 0))
            fail_unless(all(routed[key] == original[key] for key in IDENTITY) and routed["parent"] == parent
                        and source("server", "status")["core"]["id"] == local_core and peer("server", "status")["core"]["id"] == remote_core,
                        "reconnect did not restore the originally authorized cores and worker")
            if args.partial_edits:
                verify_checkout("after reconnect")
            if overview_token:
                expect_dashboard_memory()
                fail_unless(expect_plan_attribution() > first_plan_observed_ms,
                            "the exporter did not show a new dashboard observation after reconnect")
                if args.map_output_dir:
                    expect_board_sample("reconnected")
            source("send", exact, "HOS-RETRY-PINNED-REPORT")
            try:
                attempts = wait_for(lambda: (rows if (rows := callbacks()) and len(rows) >= 2 else None),
                                    "reconnected callback did not run", args.ssh_timeout or 10)
            except RuntimeError as error:
                if not args.ssh_timeout:
                    raise
                observed = peer("read", address, "--lines", "10")["text"]
                raise RuntimeError(f"{error}; exact private worker tail: {observed[-1200:]}") from error
            found = wait_for(lambda: marker in screen(parent), "the original source parent did not receive the report")
            fail_unless(found and screen(parent).count(marker) == 1 and len(attempts) == 2 and attempts[-1]["rc"] == 0
                        and remote("/bin/cat", evidence_path).stdout == recorded
                        and "HOS-RESULT-" not in screen(sentinel), "the report duplicated or reached an unrelated terminal")
            if args.replace_source_before_spawn_reconcile:
                def finished_child():
                    row = peer("get", address)
                    return row if row["state"] == "finished" else None

                tombstone = wait_for(finished_child, "the private destination worker did not naturally exit after reporting")
                stable_fields = (*IDENTITY, "created_ms", "reason", "exit_code")
                fail_unless((tombstone["reason"], tombstone["exit_code"]) == ("exited", 0)
                            and all(tombstone[key] == original[key] for key in ("pid", "created_ms", "cwd", "argv", "labels")),
                            "the destination did not retain the exact approved worker's natural exit")
                verify_checkout("before source replacement")
                retire_source()
                replacement = core_env(scratch / "replacement-source", str(args.hc))
                replacement["HC_SESSION"] = env["HC_SESSION"]
                replacement_ledger = dict(ledger, HC_SOCKET=replacement["HC_SOCKET"])

                def observer(*argv):
                    return json.loads(command([args.hc, "--json", *argv], replacement).stdout)

                replacement_started = observer("server", "start")
                replacement_pids = [replacement_started["pid"]]
                cleanup.callback(stop, observer, replacement["HC_SOCKET"], replacement_pids, local_probe)
                replacement_id = observer("server", "status")["core"]["id"]
                fail_unless(replacement_id not in {local_core, remote_core}
                            and replacement_started["pid"] != source_started["pid"],
                            "the replacement was not a distinct private native source")
                unrelated = observer("run", "--bg", "--no-parent", "--no-notify", "--name", "replacement-parent",
                                     "--label", "fixture=replacement", "--", sys.executable, "-u", str(terminal), "replacement")
                replacement_parent = observer("get", unrelated["address"])
                replacement_pids.append(replacement_parent["pid"])
                fail_unless(replacement_parent["address"] == parent, "the replacement did not allocate the same bare parent ID")
                replacement_route = observer("machine", "add", "--temp", "--name", "peer", "--via", via_command,
                                             "--session", peer_env["HC_SESSION"])
                fail_unless(replacement_route["id"] == remote_core, "the selected source did not reconnect to the pinned destination")

                def observed_tombstone():
                    snapshot = resource_rpc(replacement["HC_SOCKET"], "terminal.list", {"all": True})["result"]
                    peers = [row for row in snapshot["machines"] if row["name"] == "peer" or row["id"] == remote_core]
                    if len(peers) != 1 or (peers[0]["name"], peers[0]["id"], peers[0]["state"],
                                          peers[0]["target"], peers[0]["via"], peers[0].get("session")) != (
                                              "peer", remote_core, "connected", via_command, True, peer_env["HC_SESSION"]):
                        return None
                    matches = [row for row in snapshot["terminals"] if row["address"] == qualified]
                    fail_unless(len(matches) <= 1, "the replacement inventoried multiple identical worker addresses")
                    return matches[0] if matches else None

                observed = wait_for(observed_tombstone, "the replacement could not observe the original finished child", 18)
                fail_unless(all(observed[key] == tombstone[key] for key in stable_fields),
                            "the replacement observed a different destination process or exit")

                def reconcile(selected=None, *, expect=0):
                    selection = ["--replacement-source-core", selected] if selected is not None else []
                    return command([SCRIPTS / "hos", "reconcile-remote-spawn", PROJECT, ACTION, *PIN,
                                    "--pin-file", spawn_pin, *selection], replacement_ledger, expect=expect)

                original_parent = f"{local_core}/{parent}"
                result = reconcile_replacement_spawn(reconcile, controller, replacement_id, observed.get("parent"),
                                                     original_parent, pending, approval, report_id, report_args,
                                                     report_text, reference)
                retry = command([SCRIPTS / "hos", "dispatch-remote-spawn", PROJECT, ACTION, *PIN, "--pin-file", spawn_pin],
                                replacement_ledger, expect=0 if result["applied_spawn_receipts"] else 1)
                if result["applied_spawn_receipts"]:
                    fail_unless(json.loads(retry.stdout) == controller("action-status", ACTION),
                                "dispatch retry did not retain the settled receipt")
                else:
                    fail_unless(not retry.stdout and controller("action-status", ACTION) == pending,
                                "dispatch retried delivery under the unresolved replacement")
                launched = (peer("get", row["address"]) for row in peer("ls", "--all")["terminals"]
                            if re.fullmatch(r"t[0-9a-z]+", row["address"]))
                workers = [row for row in launched if row["labels"] == labels]
                events = [row["event"] for row in controller("journal") if json.loads(row["detail"]).get("id") == ACTION]
                fail_unless(len(workers) == 1 and workers[0]["address"] == address
                            and all(workers[0][key] == tombstone[key] for key in stable_fields)
                            and events.count("action_uncertain") == relay.runs == 1 and not relay.errors
                            and events.count("action_applied") == result["applied_spawn_receipts"]
                            and all(observer("get", parent)[key] == replacement_parent[key] for key in IDENTITY)
                            and "HOS-RESULT-" not in observer("read", parent, "--lines", "40")["text"]
                            and peer("server", "status")["pid"] == remote_status["pid"]
                            and controller("owner") == authority and remote("/bin/cat", evidence_path).stdout == recorded,
                            "replacement reconciliation changed the process, approval, authority or original report")
                verify_checkout("after replacement reconciliation")
                return {"verified": True, "hc": VERSION, "distinct_linux_hosts": args.linux_ssh,
                        "source_core": local_core, "replacement_source_core": replacement_id, "destination_core": remote_core,
                        "destination_worker": qualified, "worker_pid": original["pid"], "original_parent": original_parent,
                        "replacement_observed_parent": observed.get("parent"), "native_spawn_reply_deliberately_withheld": True,
                        "original_approval_sha256": spawn_digest, "native_run_requests": 1,
                        "destination_effects": 1, "original_parent_callbacks": 1, "destination_report": receipt,
                        "destination_report_evidence_sha256": sha(recorded),
                        "scoped_worker_before_exit": scope is not None, "private_teardown_complete": True, **result}
            if args.drop_spawn_reply:
                wrong = spawn_operator("reconcile", pin=changed, expect=1)
                fail_unless(not wrong.stdout and b"pin does not match" in wrong.stderr
                            and controller("action-status", ACTION) == pending and not controller("inbox"),
                            "the altered pin changed the uncertain action or prematurely published a report")
                applied = json.loads(spawn_operator("reconcile").stdout)
                fail_unless((applied["state"], applied["reference"], applied["payload_sha256"]) == ("applied", reference, spawn_digest)
                            and json.loads(spawn_operator("reconcile").stdout) == applied
                            and json.loads(spawn_operator("dispatch").stdout) == applied
                            and controller("action-status", ACTION) == applied,
                            "the exact original native receipt did not reconcile idempotently")
                denied = {"granted": False, "action": applied}
            report, replay = controller(*report_args, *PIN), controller(*report_args, *PIN)
            fail_unless(not report["duplicate"] and replay["duplicate"] and report["id"] == replay["id"] == report_id,
                        "source report replay did not deduplicate")
            provenance = controller("native-report-source", report_id)
            fail_unless((provenance["project"], provenance["action_id"], provenance["reference"], provenance["holder"],
                         provenance["generation"], provenance["target"], provenance["payload_sha256"], provenance["report_sha256"])
                        == (PROJECT, ACTION, reference, OWNER, 1, applied["target"], spawn_digest, sha(report_text.encode())),
                        "source verifier did not preserve the exact report provenance")
            acker, ack_generation, ack_pin = OWNER, 1, PIN
            final_authority = authority
            if args.partial_edits or args.drop_spawn_reply:
                stale_stop = ("remote-stale-partial-stop", *PIN, "--kind", "cancel", "--target", f"terminal:{reference}",
                              "--payload-sha256", sha(canonical({"spawn_action_id": ACTION, "reference": reference})))
                approved_stop = controller("action-approve", *stale_stop)
                fail_unless((approved_stop["state"], approved_stop["holder"], approved_stop["generation"])
                            == ("approved", OWNER, 1), "the old Stop did not remain an unspent approval")
                acker, ack_generation = "codex:private-remote-successor", 2
                ack_pin = ("--holder", acker, "--generation", str(ack_generation))
                final_authority = controller("transfer", "--from", OWNER, "--to", acker)
                fail_unless((final_authority["holder"], final_authority["generation"], final_authority["state"])
                            == (acker, ack_generation, "active"), "the private report authority did not advance")
                controller(*report_args, *PIN, expect=3)
                controller(*report_args, *ack_pin, expect=3)
                controller("action-reserve", *approval, expect=3)
                controller("action-approve", ACTION, *ack_pin, *approval[5:], expect=4)
                controller("action-reserve", *stale_stop, expect=3)
                controller("ack", report_id, *PIN, expect=3)
                if args.drop_spawn_reply:
                    stale = spawn_operator("dispatch", expect=1)
                    rebind = spawn_operator("dispatch", owner=ack_pin, expect=1)
                    fail_unless(not stale.stdout and not rebind.stdout and relay.runs == 1 and not relay.errors,
                                "authority transfer permitted stale or rebound remote dispatch")
                unacked, = controller("inbox", "--unacked")
                transferred_worker = source("get", exact)
                fail_unless((unacked["id"], unacked["generation"], unacked["acked_by"]) == (report_id, 1, None)
                            and controller("native-report-source", report_id) == provenance
                            and controller("action-status", stale_stop[0]) == approved_stop
                            and all(transferred_worker[key] == original[key] for key in IDENTITY),
                            "the transfer changed the report, unspent Stop or exact live worker")
            else:
                fail_unless(controller("action-reserve", *approval) == denied, "the native launch granted a replay")
            ack_args = ("ack", report_id, *ack_pin)
            fail_unless(controller(*ack_args)["acked"] and controller(*ack_args)["already_acked"],
                        "source report acknowledgment was not durable and idempotent")
            stored, = controller("inbox")
            events = [(row["event"], detail) for row in controller("journal")
                      if (detail := json.loads(row["detail"])).get("id") == report_id]
            acknowledged_worker = source("get", exact)
            final_sentinel = source("get", sentinel)
            fail_unless((stored["id"], stored["body"], stored["generation"], stored["acked_by"], stored["acked_generation"])
                        == (report_id, report_text, 1, acker, ack_generation) and not controller("inbox", "--unacked")
                        and [event for event, _detail in events] == ["report", "ack"]
                        and events[1][1] == {"id": report_id, "by": acker, "generation": ack_generation}
                        and controller("native-report-source", report_id) == provenance
                        and controller("owner") == final_authority and controller("action-status", ACTION) == applied
                        and all(final_sentinel[key] == sentinel_before[key] for key in IDENTITY)
                        and all(acknowledged_worker[key] == original[key] for key in IDENTITY),
                        "the expected authority, exact report or native terminals did not survive")
            verify_checkout("after report acknowledgment")
            if args.drop_spawn_reply:
                inventory = peer("ls", "--all")["terminals"]
                launched = (peer("get", row["address"]) for row in inventory if re.fullmatch(r"t[0-9a-z]+", row["address"]))
                launches = [row for row in launched if row["labels"] == labels]
                action_events = [row["event"] for row in controller("journal")
                                 if json.loads(row["detail"]).get("id") == ACTION]
                fail_unless(len(launches) == 1 and (launches[0]["address"], launches[0]["pid"]) == (address, original["pid"])
                            and action_events.count("action_uncertain") == action_events.count("action_applied") == 1
                            and relay.runs == 1 and not relay.errors,
                            f"unexpected private recovery counts (workers={len(launches)}, events={action_events}, "
                            f"runs={relay.runs}, errors={relay.errors})")
                loss_evidence = {"native_spawn_reply_deliberately_withheld": True, "native_run_requests": relay.runs,
                                 "unresolved_spawn_fenced_redispatch_report_and_transfer": True,
                                 "late_worker_result_preserved_through_reconciliation": True,
                                 "stale_and_rebound_redispatch_refused": True,
                                 "original_report_provenance_preserved_by_successor_ack": True}
            if scope is not None:
                wrong_pin = "0" * 64 if pin["binding"] != "0" * 64 else "1" * 64
                refused = scope_call("sample", dict(scope_request, binding=wrong_pin), expect=1)
                fail_unless(not refused.stdout and refused.stderr.strip() == b"private scope witness refused",
                            "mismatched scope returned sample data or failed outside the witness")
                sample = json.loads(scope_call("sample", dict(scope_request, **pin)).stdout)
                fail_unless(set(sample) == {"binding", "memory_current_bytes"} and sample["binding"] == pin["binding"]
                            and type(sample["memory_current_bytes"]) is int and sample["memory_current_bytes"] > 0
                            and all(source("get", exact)[key] == original[key] for key in IDENTITY)
                            and controller("action-status", ACTION) == applied and controller("owner") == final_authority,
                            "the scoped sample did not keep the exact live worker and spawn authority")
                scope_evidence = {"private_worker_cgroup_memory_current_bytes": sample["memory_current_bytes"],
                                  "worker_scope_binding_unchanged": True, "worker_scope_mismatch_refused": True,
                                  "worker_scope_unloaded": True}
            if overview_token:
                wrong = "0" * 64 if fingerprint != "0" * 64 else "1" * 64
                refused = output(command([SCRIPTS / "hos", "status", *overview_args[:-1], wrong], ledger))
                fail_unless("worker scope memory unavailable" in refused, "a changed fingerprint displayed worker memory")
                status = output(command([SCRIPTS / "hos", "status", *overview_args], ledger))
                dashboard = output(command([SCRIPTS / "hos-dash", *overview_args], ledger))
                for view in (status, dashboard):
                    rows = [line for line in view.splitlines() if line.startswith(f"remote: {qualified} ")]
                    fail_unless(len(rows) == 1 and re.search(r"worker scope memory [0-9]+\.[0-9] MiB", rows[0])
                                and str(spawn_pin) not in view and worker_command[-1] not in view,
                                "the normal overview did not display a bounded memory sample for the approved worker")
                configure_dashboard(wrong)
                expect_plan_unavailable()
                refused_dashboard = refresh_dashboard()
                expect_combined_readings(refused_dashboard, host_available=True, worker_available=False)
                if args.combined_remote_dashboard:
                    expect_plan_unavailable()
                fail_unless("worker scope memory unavailable" in dashboard_worker_row(refused_dashboard)
                            and not re.search(r"worker scope memory [0-9]", refused_dashboard),
                            "the ordinary dashboard displayed memory with a changed fingerprint")
                configure_dashboard(fingerprint)
                expect_dashboard_memory()
                expect_plan_attribution()
                if args.agenttrail_cli:
                    expect_board_sample()
                dashboard_pin.unlink()
                dashboard_host_env.write_text("")
                expect_plan_unavailable()
                expect_dashboard_inventory_only()
                scope_evidence = {"worker_memory_status_and_dashboard": True, "remote_spawn_reconciled_by_hos": True,
                                  "worker_memory_unavailable_after_cut_and_wrong_fingerprint": True,
                                  "ordinary_dashboard_refresh_worker_memory_qualified": True,
                                  "ordinary_dashboard_inventory_only_without_config": True,
                                  "agenttrail_task_bound_remote_worker_receipt_verified": True,
                                  "worker_scope_unloaded": True}
                if args.combined_remote_dashboard:
                    scope_evidence.update(
                        combined_dashboard_host_total_bytes=host_total,
                        combined_dashboard_both_readings_in_one_refresh=True,
                        combined_dashboard_rejects_each_wrong_pin_independently=True,
                        combined_dashboard_withholds_both_on_cut_and_restores_both=True,
                        combined_dashboard_exactly_one_worker_receipt_per_configured_refresh=True,
                        combined_dashboard_no_worker_receipt_after_configuration_removed=True,
                    )
                if args.agenttrail_cli:
                    wait_for(lambda: board_with_expected_worker(None), "Agenttrail retained a removed worker observation", 22)
                    scope_evidence["agenttrail_loopback_task_worker_verified"] = True
                if args.map_output_dir:
                    scope_evidence["agenttrail_focused_native_map_screenshots_captured"] = True
            stop_evidence = {}
            if args.remote_stop_reconcile:
                def restart_source(observe_while_down):
                    before = source("server", "status")
                    original_parent = source("get", parent)
                    pid = before["pid"]
                    fail_unless(pid == source_started["pid"] and pid > 1 and pid != original_parent["pid"]
                                and before["core"]["id"] == local_core and before["holder"]["instance"]
                                and original_parent["state"] == "live", "private source identity changed before crash")
                    descriptor = os.pidfd_open(pid)
                    try:
                        current = source("server", "status")
                        fail_unless((current["pid"], current["core"]["id"], current["holder"]["instance"])
                                    == (pid, local_core, before["holder"]["instance"]),
                                    "private source process changed before crash")
                        signal.pidfd_send_signal(descriptor, signal.SIGKILL)
                        fail_unless(select.select([descriptor], [], [], 5)[0], "original private source did not exit")
                    finally:
                        os.close(descriptor)
                    observe_while_down()
                    resumed = source("server", "start")
                    source_pids.append(resumed["pid"])
                    restored_parent = source("get", parent)
                    fail_unless(resumed["pid"] != pid and resumed["core"]["id"] == local_core
                                and resumed["holder"]["instance"] == before["holder"]["instance"]
                                and all(restored_parent[key] == original_parent[key]
                                        for key in (*IDENTITY, "address", "created_ms")),
                                "source restart did not restore the original core, holder and parent")
                    routes = source("machine", "ls")["machines"]
                    fail_unless(len(routes) == 1 and tuple(routes[0].get(key) for key in ("name", "id", "target", "via", "session"))
                                == ("peer", remote_core, via_command, True, peer_env["HC_SESSION"]),
                                "the restarted source did not retain the approved destination route")

                stop_evidence = reconcile_after_stop(scratch, args, env, ledger, source, peer, controller,
                                                     applied, spawn_pin, original,
                                                     restart_source=restart_source if args.same_source_crash else None)
                fail_unless(controller("native-report-source", report_id) == provenance
                            and controller("inbox") == [stored] and controller("owner") == final_authority
                            and controller("action-status", ACTION) == applied
                            and all(source("get", sentinel)[key] == sentinel_before[key] for key in IDENTITY),
                            "Stop reconciliation changed the spawn, report, authority or unrelated terminal")
                verify_checkout("after Stop reconciliation")
            elif args.source_restart_after_stop:
                def native_on(native_env, *argv):
                    if native_env is peer_env:
                        return peer(*argv)
                    return json.loads(command([args.hc, "--json", *argv], native_env).stdout)

                def collision_on(native_env, role):
                    return native_on(native_env, "run", "--bg", "--no-parent", "--no-notify", "--name", role,
                                     "--cwd", native_env["HOME"], "--", sys.executable, "-u", str(terminal), role)["address"]

                def screen_on(native_env, terminal_id):
                    return native_on(native_env, "read", terminal_id, "--lines", "60")["text"]

                def operator_stop(mode, native_env, action, *, observer=None, expect=0):
                    command_env = dict(ledger, HC_SOCKET=native_env["HC_SOCKET"], HC_SESSION=native_env["HC_SESSION"])
                    observe = ("--replacement-source-core", observer) if observer is not None else ()
                    result = command([SCRIPTS / "hos", mode, PROJECT, action, "--spawn-action-id", ACTION, *PIN,
                                      "--spawn-pin", spawn_pin, "--worker-pid", str(original["pid"]),
                                      "--worker-created-ms", str(original["created_ms"]), *observe], command_env, expect=expect)
                    if expect:
                        fail_unless(not result.stdout, "a refused replacement produced a Stop receipt")
                        return None
                    return json.loads(result.stdout)

                stop_evidence = stop_across_source_restart(
                    scratch, env, peer_env, native_on, collision_on, screen_on, controller, PIN, applied, original, spec,
                    ledger_path=Path(ledger["HOS_SUPERVISOR_STATE_DIR"]) / "supervisor.db", retire_source=retire_source,
                    reconnect_timeout=18, operator_stop=operator_stop if args.dispatch_remote_spawn else None,
                )
                fail_unless(controller("native-report-source", report_id) == provenance
                            and controller("inbox") == [stored] and controller("owner") == authority
                            and output(remote("git", "-C", checkout, "rev-parse", "HEAD")) == head
                            and not output(remote("git", "-C", checkout, "status", "--porcelain")),
                            "source recovery changed the acknowledged report provenance, owner or destination checkout")
    return {"verified": True, "transport": "private byte pipe" if args.local else "authenticated SSH",
            **({"distinct_linux_hosts": True} if args.linux_ssh else {}),
            "completed_while_disconnected": True, "offline_callback_error": "unavailable",
            "controlled_callback_replays": 1, "native_effects": 1, "durable_reports": 1, "report_ack_generation": ack_generation,
            "report_publisher": "source fixture verifier", "spawn_bound_report_and_ack_verified": True,
            "duplicate_launch_and_report_fenced": True, "checkout_unchanged": not args.partial_edits, "private_teardown_complete": True,
            **({"checkout_state": "one approved unstaged tracked edit", "checkout_revision_and_index_unchanged": True,
                "partial_edit_verified_before_during_and_after_cut_and_ack": True, "partial_sha256": receipt["partial_sha256"],
                "same_worker_survived_holder_transfer": True, "stale_stop_and_report_rebinding_refused": True,
                "original_report_provenance_preserved_by_successor_ack": True}
               if args.partial_edits else {"same_worker_and_authority": True} if not args.drop_spawn_reply else {}),
            **({"approved_cli_remote_dispatch": True, "altered_pin_refused_before_reservation": True,
                "applied_dispatch_and_reconcile_receipts_equal": True} if args.dispatch_remote_spawn else {}),
            **({"mac_omlx_model_witness": receipt["mac_omlx"],
                "mac_omlx_resource_owner": "operator-owned private listener wrapper"} if mac_omlx else {}),
            **stop_evidence, **scope_evidence, **loss_evidence}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", type=Path, required=True)
    transport = parser.add_mutually_exclusive_group()
    transport.add_argument("--local", action="store_true", help="exercise the exact proof with a CPU-only local peer")
    transport.add_argument("--linux-ssh", action="store_true", help="stage the local Herdr executable on a distinct pinned Linux x86_64 peer")
    parser.add_argument("--source-restart-after-stop", action="store_true",
                        help="reconcile one delivered Stop after replacing the private source core")
    parser.add_argument("--remote-stop-reconcile", action="store_true",
                        help="settle an approved Stop after reconnect to the same private source core")
    parser.add_argument("--same-source-crash", action="store_true",
                        help="crash and restart the original private source before Stop reconciliation")
    parser.add_argument("--dispatch-remote-spawn", action="store_true",
                        help="submit the approved private worker through the HOS CLI")
    parser.add_argument("--drop-spawn-reply", action="store_true",
                        help="withhold one successful dispatch reply and reconcile after the worker finishes offline")
    parser.add_argument("--replace-source-before-spawn-reconcile", action="store_true",
                        help="replace the source after the one late worker exits and require native original-parent evidence")
    parser.add_argument("--linux-worker-overview", action="store_true",
                        help="exercise the installed-layout HOS scoped launcher and overview on two Linux hosts")
    parser.add_argument("--combined-remote-dashboard", action="store_true",
                        help="also verify pinned host and scoped worker memory in the same native refresh")
    parser.add_argument("--agenttrail-cli", type=Path,
                        help="also check a private loopback board using this patched Agenttrail entry point")
    parser.add_argument("--herdr-app", type=Path, help="pinned Herdr app 0.1.21 executable for the private Map")
    parser.add_argument("--agenttrail-mod", type=Path, help="installed Map assets to copy into the disposable App")
    parser.add_argument("--display-tools", type=Path, help="private Xvfb package root containing bin/ and lib64/")
    parser.add_argument("--map-output-dir", type=Path, help="new absolute directory for private Map screenshots and receipts")
    parser.add_argument("--vulkan-icd", type=Path, default=Path("/usr/share/vulkan/icd.d/lvp_icd.x86_64.json"),
                        help="software Vulkan ICD for the private Map")
    parser.add_argument("--linux-worker-scope-memory", action="store_true",
                        help="attest and sample the exclusive worker cgroup using destination-local SSH control")
    parser.add_argument("--partial-edits", action="store_true",
                        help="preserve one approved unstaged edit and transfer custody of the report before acknowledgment")
    parser.add_argument("--ssh-host")
    parser.add_argument("--ssh-host-key-alias")
    parser.add_argument("--ssh-timeout", type=int, help="Darwin private SSH command timeout in seconds (12–60)")
    parser.add_argument("--mac-omlx-listener", type=int, nargs=2, metavar=("PID", "PORT"),
                        help="opt in to a marker turn on an owned disposable Darwin oMLX listener")
    parser.add_argument("--remote-hc", type=Path)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.hc.is_absolute():
        parser.error("--hc requires an absolute path")
    if args.drop_spawn_reply and (not args.dispatch_remote_spawn or not (args.local or args.linux_ssh)
                                  or args.source_restart_after_stop or args.remote_stop_reconcile or args.linux_worker_overview):
        parser.error("--drop-spawn-reply requires --dispatch-remote-spawn on a private Linux route without other recovery arms")
    if args.replace_source_before_spawn_reconcile and (not args.drop_spawn_reply or args.partial_edits):
        parser.error("--replace-source-before-spawn-reconcile requires the lost-spawn-reply arm without partial edits")
    if args.ssh_timeout is not None and (args.local or args.linux_ssh or not 12 <= args.ssh_timeout <= 60):
        parser.error("--ssh-timeout must be between 12 and 60 seconds and is only supported on the Darwin SSH arm")
    if args.mac_omlx_listener:
        if args.local or args.linux_ssh or not args.dispatch_remote_spawn:
            parser.error("--mac-omlx-listener requires the Darwin SSH arm and --dispatch-remote-spawn")
        try:
            listener_pin(*args.mac_omlx_listener)
        except ValueError as error:
            parser.error(str(error))
    if args.source_restart_after_stop and not (args.local or args.linux_ssh):
        parser.error("--source-restart-after-stop requires --local or --linux-ssh")
    if args.remote_stop_reconcile and (not (args.local or args.linux_ssh) or args.source_restart_after_stop
                                       or args.partial_edits):
        parser.error("--remote-stop-reconcile requires --local or --linux-ssh with the original holder and core")
    if args.same_source_crash and not (args.local and args.remote_stop_reconcile and args.dispatch_remote_spawn):
        parser.error("--same-source-crash requires --local --remote-stop-reconcile --dispatch-remote-spawn")
    if args.same_source_crash and not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
        parser.error("--same-source-crash requires a Python build with Linux pidfd support")
    if args.partial_edits and (not (args.local or args.linux_ssh) or args.source_restart_after_stop):
        parser.error("--partial-edits requires --local or --linux-ssh without the source restart arm")
    if args.linux_worker_scope_memory and (not args.linux_ssh or args.source_restart_after_stop):
        parser.error("--linux-worker-scope-memory requires --linux-ssh without the source restart arm")
    if args.linux_worker_overview and (not args.linux_ssh or args.linux_worker_scope_memory or args.source_restart_after_stop):
        parser.error("--linux-worker-overview requires --linux-ssh and runs as its own arm")
    if args.combined_remote_dashboard and not (args.linux_worker_overview and args.dispatch_remote_spawn):
        parser.error("--combined-remote-dashboard requires --linux-worker-overview and --dispatch-remote-spawn")
    if args.agenttrail_cli and (not args.linux_worker_overview or not args.agenttrail_cli.is_absolute()
                               or not args.agenttrail_cli.is_file()):
        parser.error("--agenttrail-cli requires --linux-worker-overview and an absolute Agenttrail entry point")
    map_paths = (args.herdr_app, args.agenttrail_mod, args.display_tools, args.map_output_dir)
    if any(map_paths) and (not args.agenttrail_cli or not args.dispatch_remote_spawn
                           or not all(path is not None and path.is_absolute() for path in map_paths)
                           or not args.herdr_app.is_file() or not args.agenttrail_mod.is_dir()
                           or not all((args.display_tools / "bin" / name).is_file() for name in ("Xvfb", "xdotool"))
                           or args.map_output_dir.exists()
                           or not args.vulkan_icd.is_absolute() or not args.vulkan_icd.is_file()):
        parser.error("a private Map requires --agenttrail-cli, --dispatch-remote-spawn, absolute App, mod, display and new output paths, and an existing software Vulkan ICD")
    args.hc = args.hc.resolve(strict=True)
    if args.local and not args.outside_netns:
        wrapper = shutil.which("bwrap")
        fail_unless(wrapper, "Bubblewrap is required for the local control")
        result = command([wrapper, "--unshare-net", "--unshare-pid", "--die-with-parent", "--new-session", "--clearenv",
                          "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/run",
                          "--setenv", "PATH", "/usr/bin:/bin", "--", sys.executable, "-B", str(Path(__file__).resolve()),
                          "--local", "--hc", args.hc, "--outside-netns", os.readlink("/proc/self/ns/net"),
                          *(["--source-restart-after-stop"] if args.source_restart_after_stop else []),
                          *(["--remote-stop-reconcile"] if args.remote_stop_reconcile else []),
                          *(["--same-source-crash"] if args.same_source_crash else []),
                          *(["--dispatch-remote-spawn"] if args.dispatch_remote_spawn else []),
                          *(["--drop-spawn-reply"] if args.drop_spawn_reply else []),
                          *(["--replace-source-before-spawn-reconcile"] if args.replace_source_before_spawn_reconcile else []),
                          *(["--partial-edits"] if args.partial_edits else [])], expect=None, timeout=100)
        sys.stdout.buffer.write(result.stdout)
        sys.stderr.buffer.write(result.stderr)
        return result.returncode
    if args.local:
        fail_unless(args.outside_netns != os.readlink("/proc/self/ns/net") and {name for _, name in socket.if_nameindex()} == {"lo"}
                    and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")), "local control is not isolated")
    elif args.linux_ssh:
        if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,126}", args.ssh_host or "")
                or args.ssh_host_key_alias is not None or args.remote_hc is not None):
            parser.error("--linux-ssh requires the approved SSH alias and stages the verified --hc executable")
    elif (any(not value or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", value)
              for value in (args.ssh_host, args.ssh_host_key_alias)) or not args.remote_hc or not args.remote_hc.is_absolute()):
        parser.error("require a pinned SSH host, host-key alias and absolute remote hc")

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    os.umask(0o077)
    result = proof(args)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, sp.SubprocessError, KeyboardInterrupt) as error:
        sys.exit(f"private authenticated report: {error or type(error).__name__}")
