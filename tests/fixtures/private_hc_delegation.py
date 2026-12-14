"""Revision-pinned non-model delegation arm of the private Herdr routing probe."""

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import socket
import subprocess as sp
import sys
import time

from private_hc_routing import INSTALLED_RUNTIME, PRIVATE_RUNTIME, core_env, fail_unless


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
PROJECT, OWNER, ACTION = "private-remote-project", "codex:private-remote", "remote-pinned-worker"
ORIGIN = "https://fixture.invalid/private-remote-project.git"
TASK_PATH = "acceptance.txt"
APPROVED_BYTES = b"Private destination accepted the pinned checkout.\n"
PARTIAL_BYTES = APPROVED_BYTES + b"One preapproved partial edit before transport loss.\n"


def resource_rpc(socket_path, method, params):
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(4)
        connection.connect(socket_path)
        connection.sendall(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode() + b"\n")
        with connection.makefile("rb") as stream:
            response = json.loads(stream.readline(65537))
    fail_unless(response.get("jsonrpc") == "2.0" and response.get("id") == 1, "invalid native document response")
    return response


WORKER = r'''
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess as sp
import sys
import termios
import time

spec = json.loads(sys.argv[1])

def git(*args):
    return sp.check_output(['git', *args], timeout=5).strip().decode()

def hc(*args):
    return json.loads(sp.check_output(['hc', '--json', *args], text=True, timeout=8))

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def verify_checkout():
    if (str(Path.cwd()) != spec['checkout'] or Path('.git').is_symlink() or not Path('.git').is_file()
            or git('rev-parse', '--show-toplevel') != spec['checkout']
            or git('rev-parse', '--path-format=absolute', '--git-common-dir') != spec['git_common_dir']
            or git('config', '--local', '--get', 'remote.origin.url') != spec['origin']
            or git('rev-list', '--max-parents=0', 'HEAD') != spec['lineage']):
        print('PINNED-REFUSED-PROJECT', flush=True)
        sys.exit(41)
    observed = git('rev-parse', '--verify', 'HEAD')
    if observed != spec['revision']:
        print('PINNED-REFUSED-REVISION ' + observed, flush=True)
        sys.exit(42)

verify_checkout()
terminal = hc('get', os.environ['HC_TERMINAL_ID'])
if (hc('server', 'status')['core']['id'] != spec['destination_core'] or terminal['cwd'] != spec['checkout']
        or terminal['name'] != spec.get('worker_name', 'private-pinned-worker')
        or terminal['labels'] != spec['labels'] or not isinstance(terminal['parent'], str)
        or not re.fullmatch(r'[a-zA-Z0-9._-]+/' + spec['parent'], terminal['parent'])):
    raise RuntimeError('the private delivery changed the approved native identity')
parent = f"{spec['source_core']}/{spec['parent']}"
originator = hc('get', parent)
if originator != hc('get', terminal['parent']) or originator['labels'] != {'fixture': 'source'}:
    raise RuntimeError('the private worker cannot resolve the originating parent')
colliding_source = f"{spec['source_core']}/{terminal['address']}"
denied = sp.run(['hc', '--json', 'get', colliding_source], capture_output=True, text=True, timeout=5)
if denied.returncode == 0 or 'may only reach the terminals here that started its own' not in denied.stderr:
    raise RuntimeError('the originating core route exposed its unrelated same-address terminal')

settings = termios.tcgetattr(sys.stdin)
settings[3] &= ~termios.ECHO
termios.tcsetattr(sys.stdin, termios.TCSANOW, settings)
print('\033]7501;state=idle:app=revision-fixture\033\\', end='', flush=True)
print('PINNED-READY ' + spec['revision'], flush=True)
partition = spec.get('partition')
pending = None
sample_version = 0

def sample_resources(nonce, version):
    verify_checkout()
    value = {'nonce': nonce, 'observed_unix': int(time.time()), 'core': spec['destination_core'],
             'terminal': terminal['address'], 'project': spec['project'], 'action': spec['action'],
             'payload_sha256': sha(json.dumps(spec, sort_keys=True, separators=(',', ':')).encode()),
             'memory_available_bytes': (17 + version) * 1024**3, 'gpu': 'fixture_idle', 'npu': 'fixture_unavailable'}
    request = {'jsonrpc': '2.0', 'id': 1, 'method': 'doc.set',
               'params': {'name': 'hos-resources-' + terminal['address'], 'value': value, 'version': version}}
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(4)
        connection.connect(os.environ['HC_SOCKET'])
        connection.sendall(json.dumps(request).encode() + b'\n')
        with connection.makefile('rb') as stream:
            reply = json.loads(stream.readline(65537))
    if reply.get('result', {}).get('version') != version + 1:
        raise RuntimeError('destination resource sample CAS failed')
    print('PINNED-RESOURCE-SAMPLED ' + nonce, flush=True)
    return version + 1

def write_partial(edit):
    target = edit['path']
    if target != spec['task'] or Path(target).name != target:
        raise RuntimeError('partial output is outside the approved named file')
    with os.fdopen(os.open(target, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK), 'r+b') as out:
        info = os.fstat(out.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or sha(out.read(4096)) != edit['before_sha256']:
            raise RuntimeError('partial output does not match the approved existing file')
        out.seek(0)
        out.write(edit['content'].encode())
        out.truncate()
        out.flush()
        os.fsync(out.fileno())


def callback(evidence):
    result = sp.run(['hc', '--json', 'send', parent, 'HOS-RESULT-' + sha(evidence)[:16], '--if', 'idle'],
                    capture_output=True, text=True, timeout=spec.get('callback_timeout', 8))
    if not partition:
        result.check_returncode()
        return
    error = json.loads(result.stderr).get('error', {}) if result.stderr.strip().startswith('{') else {}
    with open(partition['callbacks'], 'a') as log:
        log.write(json.dumps({'rc': result.returncode, 'error': error.get('kind')}) + '\n')
        log.flush()
        os.fsync(log.fileno())
    print('PINNED-CALLBACK-DONE', flush=True)

commands = ["HOS-EXECUTE-PINNED"] if spec.get("finish_on_start") else sys.stdin
for line in commands:
    command = line.rstrip('\r\n')
    probe = re.fullmatch(r'HOS-SAMPLE-RESOURCES ([a-f0-9]{32})', command) if partition else None
    if probe:
        sample_version = sample_resources(probe[1], sample_version)
        continue
    if command == 'HOS-RETRY-PINNED-REPORT' and partition and pending is not None:
        callback(pending)
        if spec.get('finish_after_report_replay'):
            sys.exit(0)
        continue
    if command != 'HOS-EXECUTE-PINNED':
        continue
    verify_checkout()
    if partition:
        if pending is not None:
            raise RuntimeError('the already executed private task cannot execute again')
        if edit := spec.get('partial_edit'):
            write_partial(edit)
        Path(partition['started']).touch()
        deadline = time.monotonic() + spec.get('finish_timeout', 20)
        while not Path(partition['finish']).is_file():
            if time.monotonic() >= deadline:
                raise RuntimeError('the private finish gate did not open')
            time.sleep(.025)
        verify_checkout()
    result = sp.check_output(['git', 'show', spec['revision'] + ':' + spec['task']], timeout=5)
    receipt = {'project': spec['project'], 'action': spec['action'], 'head': spec['revision'], 'sha256': sha(result),
               'core': spec['destination_core'], 'terminal': terminal['address']}
    if model_pin := spec.get('mac_omlx'):
        probe_source = Path(__file__).with_name('private_hc_mac_model_probe.py').read_bytes()
        if sha(probe_source) != spec['mac_omlx_probe_sha256']:
            raise RuntimeError('the private Mac oMLX probe changed after approval')
        receipt['mac_omlx'] = json.loads(sp.check_output(
            [sys.executable, '-I', '-B', '-', str(model_pin['listener_pid']), str(model_pin['listener_port'])],
            input=probe_source, timeout=spec['mac_omlx_timeout'],
        ))
        verify_checkout()
    if edit := spec.get('partial_edit'):
        receipt['partial_sha256'] = sha(Path(edit['path']).read_bytes())
        if receipt['partial_sha256'] != sha(edit['content'].encode()):
            raise RuntimeError('partial output changed before the report')
    evidence = json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode()
    with open(spec['evidence'], 'ab') as stream:
        stream.write(evidence + b'\n')
        stream.flush()
        os.fsync(stream.fileno())
    pending = evidence
    callback(evidence)
if spec.get("finish_on_start"):
    sys.exit(0)
raise RuntimeError('the private worker lost input before the drift check')
'''


def install_partition_peer(path, destination_env, ssh=None):
    """Use the native byte pipe verbatim, but allow terminating the owned relay."""
    stop = str(path.with_name("partition-peer"))
    lost = str(path.with_name("partition-observed"))
    path.write_text(f"""import contextlib, os, select, shlex, signal, subprocess, sys
from pathlib import Path

stop, lost = Path({stop!r}), Path({lost!r})
if stop.exists():
    sys.exit(75)
command = ['/bin/sh', '-c', sys.argv[-1]]
environment = {destination_env!r}
ssh = {ssh!r}
if ssh:
    command = [*ssh, shlex.join(['/usr/bin/env', '-i', *[f'{{key}}={{value}}' for key, value in environment.items()], *command])]
peer = subprocess.Popen(command, env=None if ssh else environment,
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)
routes = {{0: peer.stdin.fileno(), peer.stdout.fileno(): 1}}
try:
    while not stop.exists():
        ready, _, _ = select.select(list(routes), [], [], .025)
        for handle in ready:
            data = memoryview(os.read(handle, 4096))
            if not data:
                sys.exit(0)
            while data:
                data = data[os.write(routes[handle], data):]
    sys.exit(75)
finally:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(peer.pid, signal.SIGTERM)
    peer.wait(timeout=3)
    if stop.exists():
        lost.touch()
""")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def git(env, path, *args):
    return sp.check_output(["git", "-C", path, *args], env=env, text=True, timeout=8).strip()


def wait_for(check, reason, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.025)
    raise RuntimeError(reason)


def worker_argv(root, spec):
    return [sys.executable, "-u", str(root / "pinned-worker.py"), canonical(spec).decode()]


def worker_grant(root, spec):
    (root / "pinned-worker.py").write_text(WORKER)
    grant = root / "approved-delegation.json"
    grant.write_bytes(canonical(["run", "--bg", "--on", "peer", "--name",
                                 spec.get("worker_name", "private-pinned-worker"), "--no-notify",
                                 "--cwd", spec["checkout"],
                                 *(arg for item in spec["labels"].items() for arg in ("--label", "=".join(item))),
                                 "--", *worker_argv(root, spec)]))
    return grant


def verify_partial_checkout(spec, destination_env):
    checkout = spec["checkout"]
    edit = spec["partial_edit"]
    fail_unless(git(destination_env, checkout, "rev-parse", "--verify", "HEAD") == spec["revision"]
                and git(destination_env, checkout, "status", "--porcelain=v1", "--untracked-files=all")
                == f"M {edit['path']}"
                and (Path(checkout) / edit["path"]).read_bytes() == edit["content"].encode(),
                "the destination lost the exact partial bytes or changed the approved HEAD or another file")


def finish_across_partition(root, source_env, destination_env, native, screen, await_screen, controller, approval,
                            qualified, parent, remote, expected_receipt, spec, applied, observe, resources, first_sample):
    """Partition only the tunnel. Reconcile from the same authorized native worker and source ledger."""
    remote_id = remote["address"]
    path = {key: Path(value) for key, value in spec["partition"].items()}
    stop = root / "partition-peer"
    source_hc = Path(source_env["HOME"]).parent / "bin/hc"
    stale_stop = None
    if "partial_edit" in spec:
        reference = applied["reference"]
        payload = {"spawn_action_id": ACTION, "reference": reference}
        stale_stop = ("remote-stale-partial-stop", *approval[1:5], "--kind", "cancel",
                      "--target", f"terminal:{reference}", "--payload-sha256", sha(canonical(payload)))
        controller("action-approve", *stale_stop)
        approved_stop = controller("action-status", stale_stop[0])

    def routed_worker():
        return sp.run([source_hc, "--json", "get", qualified], cwd=source_env["HOME"], env=source_env,
                      capture_output=True, text=True, timeout=8)

    def callbacks():
        return [json.loads(row) for row in path["callbacks"].read_text().splitlines()] if path["callbacks"].is_file() else []

    wait_for(path["started"].is_file, "the approved worker did not start before partition")
    if stale_stop:
        verify_partial_checkout(spec, destination_env)
    try:
        stop.touch()
        wait_for((root / "partition-observed").is_file, "the active byte pipe never observed the partition")
        disconnected = routed_worker()
        fail_unless(disconnected.returncode != 0 and not Path(spec["evidence"]).exists()
                    and native(destination_env, "get", remote_id)["pid"] == remote["pid"],
                    "remote route was still reachable or the worker finished before partition")
        observe(connected=False, phase="partitioned")
        offline_wire = resources["routed"]()
        fail_unless(offline_wire.get("error", {}).get("data", {}).get("kind") == "unavailable"
                    and resources["local"]() == first_sample,
                    "the resource document crossed the partition or the retained destination control was lost")
        replay = controller("action-reserve", *approval)
        fail_unless(replay["granted"] is False and replay["action"] == applied
                    and not (root / "approved-delegation.json").exists(),
                    "retry of the already granted action received a second delivery grant")
        successor = "codex:private-remote-successor"
        owner = controller("transfer", "--to", successor)
        fail_unless((owner["holder"], owner["generation"]) == (successor, 2), "source owner did not advance to generation 2")
        new_pin = ("--holder", successor, "--generation", "2")
        controller("action-reserve", *approval, expect=3)
        controller("action-approve", approval[0], *new_pin, *approval[5:], expect=4)
        if stale_stop:
            controller("action-reserve", *stale_stop, expect=3)
            verify_partial_checkout(spec, destination_env)
        path["finish"].touch()
        offline = wait_for(callbacks, "offline worker never attempted the native callback", seconds=12)
        fail_unless(len(offline) == 1 and offline[0]["rc"] != 0 and not controller("inbox")
                    and expected_receipt not in screen(source_env, parent)
                    and Path(spec["evidence"]).is_file(),
                    "the authorized effect or expected loss of its native callback did not occur offline")
    finally:
        stop.unlink(missing_ok=True)

    def reconnected():
        result = routed_worker()
        return json.loads(result.stdout) if result.returncode == 0 else None

    routed = wait_for(reconnected, "the source route did not reconnect", seconds=15)
    fail_unless(routed["address"] == qualified and routed["state"] == "live"
                and all(remote[key] == routed[key] for key in ("pid", "cwd", "labels", "argv"))
                and native(source_env, "server", "status")["core"]["id"] == spec["source_core"]
                and native(destination_env, "server", "status")["core"]["id"] == spec["destination_core"],
                "the reconnected worker or either native core changed identity")
    if stale_stop:
        controller("action-reserve", *stale_stop, expect=3)
        fail_unless(controller("action-status", stale_stop[0]) == approved_stop and routed["state"] == "live",
                    "stale Stop changed the exact live worker or acquired a grant")
        verify_partial_checkout(spec, destination_env)
    observe(connected=True, phase="reconnected")
    fresh_nonce = secrets.token_hex(16)
    fail_unless(resources["routed"]().get("result") == first_sample and resources["verify"](fresh_nonce) is None,
                "reconnection did not preserve the old document and reject its old scope")
    second_sample = resources["sample"](fresh_nonce, 18)
    fail_unless(second_sample["version"] == first_sample["version"] + 1,
                "the reconnected reporter failed to publish a new native document")
    observe(connected=True, phase="fresh_resource_document")
    controller("action-reserve", *approval, expect=3)
    native(source_env, "send", qualified, "HOS-RETRY-PINNED-REPORT")
    receipt_attempts = wait_for(lambda: (rows if len(rows := callbacks()) == 2 else None),
                                "the original worker did not retry its callback after reconnection", seconds=12)
    fail_unless(receipt_attempts[-1]["rc"] == 0,
                f"native parent grant could not deliver after reconnection: {receipt_attempts[-1]}")
    fail_unless(await_screen(source_env, parent, expected_receipt).count(expected_receipt) == 1,
                "the reconnected native callback did not reach precisely its original parent")
    partial_evidence = ({
        "partial_edit_preserved_before_during_and_after_cut": True,
        "stale_stop_refused_offline_and_reconnected": True,
    } if stale_stop else {})
    return new_pin, {
        **partial_evidence, "peer_loss_observed": True, "same_worker_reconnected": True, "completed_while_disconnected": True,
        "offline_callback_error": receipt_attempts[0]["error"], "callback_recovered": True,
        "duplicate_grant_refused": True, "stale_source_generation_fenced": True,
        "original_action_could_not_be_reapproved_after_transfer": True,
        "overview_distinguished_worker_and_peer_loss": True,
        "destination_resource_document_native": True, "partition_resource_error": "unavailable",
        "fresh_reconnect_resource_nonce_required": True, "fresh_resource_samples": 2,
    }


def finish_across_peer_restart(root, authority_env, destination_env, native, screen, await_screen, collision,
                               controller, spec, approval, applied, pending_approval, send_turn):
    """Replace the private destination behind the same alias and session."""
    old_core, remote_id = applied["reference"].split(":")
    qualified = f"peer/{remote_id}"
    old_address = f"{old_core}/{remote_id}"
    pin = ("--holder", applied["holder"], "--generation", str(applied["generation"]))
    parent = spec["parent"]
    hc = Path(authority_env["HOME"]).parent / "bin/hc"

    def denied_send(address):
        result = sp.run([hc, "--json", "send", address, "HOS-EXECUTE-PINNED"], env=authority_env,
                        capture_output=True, text=True, timeout=8)
        fail_unless(result.returncode != 0, "native send replay reached a destination")
        return json.loads(result.stderr)["error"]["kind"]

    def overview():
        return json.loads(sp.check_output([sys.executable, "-B", str(SCRIPTS / "hos"), "status", "--remote-json"],
                                          env=authority_env, timeout=5))["peers"][0]

    managed, = [worker["managed"] for worker in overview()["workers"] if worker["address"] == qualified]
    fail_unless(managed == {"project": PROJECT, "action": ACTION}, "the original worker was not attested")
    before = native(destination_env, "server", "status")
    pending = controller("action-status", pending_approval[0])
    fail_unless(pending["state"] == "reserved" and pending["reference"] is None,
                "the in-flight send did not leave a durable reservation")
    stop = root / "partition-peer"
    stop.touch()
    wait_for((root / "partition-observed").is_file, "the old destination did not disconnect")
    fail_unless(native(destination_env, "server", "stop")["stopped"] is True,
                "the old native destination process was not stopped")
    wait_for(lambda: not Path(destination_env["HC_SOCKET"]).is_socket(), "the old destination socket survived shutdown")

    replacement = core_env(root / "c", str(hc.resolve()))
    replacement["HC_SESSION"] = destination_env["HC_SESSION"]
    replacement_status = native(replacement, "server", "start")
    try:
        new_core = replacement_status["core"]["id"]
        fail_unless(new_core not in (old_core, spec["source_core"]) and before["pid"] != replacement_status["pid"],
                    "the replacement did not change both native process and core identity")
        collision(replacement, "replacement-padding")
        lookalike = native(replacement, "run", "--bg", "--no-parent", "--no-notify",
                           "--name", "private-pinned-worker", "--cwd", spec["checkout"],
                           *(arg for item in spec["labels"].items() for arg in ("--label", "=".join(item))),
                           "--", sys.executable, "-u", str(root / "terminal-probe.py"), "replacement")
        fail_unless(lookalike["address"] == remote_id, "the replacement did not reuse the old worker address")
        await_screen(replacement, remote_id, "READY replacement")

        via = root / "peer-via.py"
        install_partition_peer(via, replacement)
        stop.unlink()

        def identity_refused():
            peer, = native(authority_env, "machine", "ls")["machines"]
            return (peer["id"] == old_core and peer["state"] == "unreachable"
                    and f'a different core answers there ("{new_core}")' in peer.get("why", ""))

        wait_for(identity_refused, "Herdr did not positively reject the changed core behind the old route")
        offline = overview()
        fail_unless(offline["core"] == old_core and offline["worker_inventory"] == "unavailable"
                    and offline["workers"] == [] and denied_send(qualified) == "unavailable"
                    and denied_send(old_address) == "unavailable", "an old route accepted replacement delivery")
        fail_unless(controller("action-reserve", *approval) == {"granted": False, "action": applied}
                    and controller("action-reserve", *pending_approval) == {"granted": False, "action": pending},
                    "reopening the source ledger regranted an old action")
        replacement_target = f"worktree:{new_core}:{spec['labels']['hos-worktree']}"
        controller("action-reserve", ACTION, *pin, "--kind", "spawn", "--target", replacement_target,
                   "--payload-sha256", applied["payload_sha256"], expect=4)

        # A new HOS approval and operator peer registration are distinct gates.
        new_action = "remote-replacement-worker"
        new_spec = {**spec, "action": new_action, "destination_core": new_core,
                    "labels": {**spec["labels"], "hos-action": new_action},
                    "evidence": str(root / "replacement-evidence.jsonl"), "worker_name": "private-replacement-worker"}
        fresh = (new_action, *pin, "--kind", "spawn", "--target", replacement_target,
                 "--payload-sha256", sha(canonical(new_spec)))
        controller("action-reserve", *fresh, expect=2)
        controller("action-approve", *fresh)
        controller("action-reserve", *fresh, expect=4)
        native(authority_env, "machine", "rm", "peer")
        registered = native(authority_env, "machine", "add", "--name", "peer",
                            "--via", shlex.join([sys.executable, str(via)]), "--session", replacement["HC_SESSION"])
        routed = native(authority_env, "get", qualified)
        observed = overview()
        unmanaged, = [worker["managed"] for worker in observed["workers"] if worker["address"] == qualified]
        fail_unless(registered["id"] == new_core == observed["core"] and routed["labels"] == spec["labels"]
                    and routed["cwd"] == spec["checkout"] and unmanaged is None
                    and denied_send(old_address) == "machine_unknown",
                    "peer rebind transferred old authority to the same-address lookalike")
        controller("action-reserve", *fresh, expect=4)

        # The sender's native turn and independently checked durable effect
        # already establish this old execution. Reconciliation must not resend.
        resolved = controller("action-resolve", pending["id"], *pin, "--outcome", "applied",
                              "--reference", f"{applied['reference']}:turn:{send_turn}")
        fail_unless(controller("action-reserve", *pending_approval) == {"granted": False, "action": resolved}
                    and controller("action-reserve", *fresh)["granted"] is True,
                    "reconciliation did not retain the old fence and unlock the fresh exact grant")
        grant = worker_grant(root, new_spec)
        native(authority_env, "send", parent, "HOS-START-REPLACEMENT-WORKER")
        match = re.search(r"(?m)^REBOUND ADDRESS (peer/(t[0-9a-z]+))\s*$",
                          await_screen(authority_env, parent, "REBOUND ADDRESS "))
        fail_unless(match and match[1] != qualified and not grant.exists(),
                    "the replacement grant did not launch a distinct worker")
        rebound, rebound_id = match.groups()
        await_screen(authority_env, rebound, "PINNED-READY " + spec["revision"])
        applied_new = controller("action-resolve", new_action, *pin, "--outcome", "applied",
                                 "--reference", f"{new_core}:{rebound_id}")
        native(authority_env, "send", rebound, "HOS-EXECUTE-PINNED")
        effect = {"project": PROJECT, "action": new_action, "head": spec["revision"], "sha256": sha(APPROVED_BYTES),
                  "core": new_core, "terminal": rebound_id}
        receipt = f'RECEIVED source <hc from="{rebound}">HOS-RESULT-{sha(canonical(effect))[:16]}</hc>'
        fail_unless(await_screen(authority_env, parent, receipt).count(receipt) == 1
                    and Path(new_spec["evidence"]).read_bytes().splitlines() == [canonical(effect)]
                    and "HOS-EXECUTE-PINNED" not in screen(replacement, remote_id),
                    "rebinding did not isolate the fresh approved effect")
        managed, = [worker["managed"] for worker in overview()["workers"] if worker["address"] == rebound]
        fail_unless(managed == {"project": PROJECT, "action": new_action}
                    and controller("action-reserve", *fresh) == {"granted": False, "action": applied_new},
                    "the replacement did not retain only the fresh applied receipt")
        return {"old_process_stopped": True, "replacement_core": new_core, "changed_peer_refused": True,
                "reserved_send_survived_restart": True, "old_actions_regranted": False, "old_authority_rebound": False,
                "explicit_peer_rebind_and_fresh_grant": True, "replacement_effects": 1}
    finally:
        stop.touch()
        native(replacement, "server", "stop")


def stop_across_reconnect(root, source_env, destination_env, native, controller, pin, applied, remote):
    """Reconcile known absent and observed applied Stop effects against the same native worker."""
    core, terminal = applied["reference"].split(":")
    qualified = f"{core}/{terminal}"
    target = f"terminal:{applied['reference']}"
    payload = {"spawn_action_id": ACTION, "reference": applied["reference"]}
    authorization = (*pin, "--kind", "cancel", "--target", target, "--payload-sha256", sha(canonical(payload)))
    stop, disconnected = (root / name for name in ("partition-peer", "partition-observed"))
    source_hc = Path(source_env["HOME"]).parent / "bin/hc"

    def routed(command):
        return sp.run([source_hc, "--json", command, qualified], env=source_env,
                      capture_output=True, text=True, timeout=8)

    def cut():
        disconnected.unlink(missing_ok=True)
        stop.touch()
        wait_for(disconnected.is_file, "the native Stop fixture did not sever the pipe")
        result = routed("get")
        fail_unless(result.returncode != 0 and json.loads(result.stderr)["error"]["kind"] == "unavailable",
                    "the stopped private relay still routed the worker")

    def reconnect():
        stop.unlink()

        def exact_terminal():
            result = routed("get")
            return json.loads(result.stdout) if result.returncode == 0 else None

        observed = wait_for(exact_terminal, "the original Stop route did not reconnect", seconds=15)
        destination = native(destination_env, "get", terminal)
        fail_unless(native(destination_env, "server", "status")["core"]["id"] == core
                    and observed["address"] == f"peer/{terminal}"
                    and all(observed[key] == remote[key] == destination[key] for key in ("pid", "cwd", "labels", "argv"))
                    and observed["state"] == destination["state"],
                    "reconnected Stop target is not the same approved terminal")
        return observed

    def approve(action):
        args = (action, *authorization)
        controller("action-reserve", *args, expect=2)
        controller("action-approve", *args)
        reservation = controller("action-reserve", *args)
        fail_unless(reservation["granted"] is True and reservation["action"]["state"] == "reserved",
                    "the source did not grant the exact approved Stop")
        return args, reservation["action"]

    absent_action, applied_action = "remote-stop-offline", "remote-stop-reconnected"
    try:
        absent_args, absent_pending = approve(absent_action)
        cut()
        refused = routed("kill")
        fail_unless(refused.returncode != 0 and json.loads(refused.stderr)["error"]["kind"] == "unavailable"
                    and native(destination_env, "get", terminal)["state"] == "live"
                    and controller("action-reserve", *absent_args) == {"granted": False, "action": absent_pending},
                    "an offline Stop affected the worker or regranted delivery before reconciliation")
        fail_unless(reconnect()["state"] == "live", "the offline Stop killed the worker")
        absent = controller("action-resolve", absent_action, *pin, "--outcome", "absent")
        fail_unless(controller("action-reserve", *absent_args) == {"granted": False, "action": absent},
                    "an absent Stop approval was reopened")

        applied_args, pending = approve(applied_action)
        fail_unless(routed("kill").returncode == 0, "the exact approved remote Stop failed")
        cut()  # No native Stop result has been recorded in the source ledger.
        fail_unless(controller("action-status", applied_action) == pending
                    and controller("action-reserve", *applied_args) == {"granted": False, "action": pending}
                    and controller("transfer", "--to", "codex:stop-successor", expect=4) is None,
                    "post-Stop transport loss did not preserve the pending receipt and transfer fence")
        finished = reconnect()
        fail_unless(finished["state"] == "finished" and finished["reason"] == "killed",
                    "the destination did not preserve the exact native Stop tombstone")
        resolve = ("action-resolve", applied_action, *pin, "--outcome", "applied", "--reference", applied["reference"])
        settled = controller(*resolve)
        fail_unless(settled["state"] == "applied" and controller(*resolve) == settled
                    and controller("action-reserve", *applied_args) == {"granted": False, "action": settled},
                    "the exact applied Stop receipt was not recovered idempotently")
        effects = [row for row in controller("journal") if row["event"] == "action_applied"
                   and json.loads(row["detail"])["id"] == applied_action]
        fail_unless(len(effects) == 1, "the source committed more than one Stop effect")
        return {"offline_stop_effects": 0, "old_stop_grant_rejected": True, "remote_stop_effects": 1,
                "remote_stop_tombstone_recovered": True, "pending_stop_fenced_transfer": True}
    finally:
        stop.unlink(missing_ok=True)


def stop_across_source_restart(root, source_env, destination_env, native, collision, screen,
                               controller, pin, applied, remote, spec, *, ledger_path=None,
                               retire_source=None, reconnect_timeout=7, operator_stop=None):
    """Replace the source process while the original ledger still holds one unresolved Stop."""
    core, terminal = applied["reference"].split(":")
    via = shlex.join([sys.executable, str(root / "peer-via.py")])
    source_socket = Path(source_env["HC_SOCKET"])
    destination_session = destination_env["HC_SESSION"]
    route = {"name": "peer", "id": core, "target": via, "via": True, "session": destination_session, "state": "connected"}

    def has_pinned_route(env):
        peers = native(env, "machine", "ls")["machines"]
        return len(peers) == 1 and all(peers[0].get(key) == value for key, value in route.items())

    source_before = native(source_env, "server", "status")
    destination_before = native(destination_env, "server", "status")
    fail_unless(source_before["core"]["id"] == spec["source_core"] and destination_before["core"]["id"] == core
                and source_socket.is_socket() and has_pinned_route(source_env),
                "the private source did not hold the approved native route")
    ledger = ledger_path if ledger_path is not None else Path(source_env["XDG_STATE_HOME"]) / "supervisor" / "supervisor.db"
    ledger_info = ledger.stat()
    reports = controller("inbox")
    owned = controller("check", *pin)
    action = "remote-stop-source-restart"
    payload = {"spawn_action_id": ACTION, "reference": applied["reference"]}
    if operator_stop is not None:
        prepared = operator_stop("remote-stop-approval", source_env, action)
        fail_unless(prepared["version"] == 2 and prepared["target"] == f"terminal:{applied['reference']}",
                    "operator Stop approval did not bind the exact worker")
        payload.update(version=2, spawn_pin_sha256=applied["payload_sha256"], worker_pid=remote["pid"],
                       worker_created_ms=remote["created_ms"])
        fail_unless(prepared["payload_sha256"] == sha(canonical(payload)), "operator Stop approval used a different process pin")
    approval = (action, *pin, "--kind", "cancel", "--target", f"terminal:{applied['reference']}",
                "--payload-sha256", sha(canonical(payload)))
    controller("action-approve", *approval)
    reserved = controller("action-reserve", *approval)
    pending = reserved["action"]
    fail_unless(reserved["granted"] is True and pending["state"] == "reserved" and pending["reference"] is None,
                "the source did not reserve the exact approved Stop")

    def require_pending():
        fail_unless(controller("action-status", action) == pending
                    and controller("action-reserve", *approval) == {"granted": False, "action": pending}
                    and controller("transfer", "--to", "codex:source-restart-successor", expect=4) is None
                    and controller("inbox") == reports and controller("action-status", ACTION) == applied,
                    "source replacement reopened the Stop or changed existing report or launch custody")

    def tombstone():
        worker = native(destination_env, "get", terminal)
        return worker if worker["state"] == "finished" else None

    native(source_env, "kill", f"{core}/{terminal}")
    stopped = wait_for(tombstone, "destination did not keep the exact private Stop outcome")
    fail_unless(stopped["address"] == terminal and stopped["reason"] == "killed"
                and all(stopped[key] == remote[key] for key in ("pid", "created_ms", "cwd", "labels", "argv")),
                "the original Stop did not preserve the approved destination identity")
    require_pending()
    if retire_source is None:
        fail_unless(native(source_env, "server", "stop")["stopped"] is True,
                    "the private source did not stop with the Stop unresolved")
    else:
        retire_source()
    wait_for(lambda: not source_socket.exists(), "the original source socket survived process shutdown")
    require_pending()

    hc = Path(source_env["HOME"]).parent / "bin/hc"
    replacement = core_env(root / "replacement-source", str(hc.resolve(strict=True)))
    replacement["HC_SESSION"] = source_env["HC_SESSION"]
    restarted = native(replacement, "server", "start")
    try:
        replacement_id = restarted["core"]["id"]
        fail_unless(re.fullmatch(r"[a-f0-9]{32}", replacement_id)
                    and replacement_id not in (core, spec["source_core"]) and restarted["pid"] != source_before["pid"]
                    and native(replacement, "machine", "ls")["machines"] == [] and not source_socket.exists(),
                    "a new private source inherited the old route or core process")
        lookalike = collision(replacement, "replacement-source")
        fail_unless(lookalike == spec["parent"], "replacement source did not reuse the original parent address")
        require_pending()
        registered = native(replacement, "machine", "add", "--name", "peer", "--via", via,
                            "--session", destination_session)
        fail_unless(registered["id"] == core, "the replacement registered a different destination")
        wait_for(lambda: has_pinned_route(replacement), "the replacement did not connect to the approved route",
                 seconds=reconnect_timeout)
        observed = native(replacement, "get", f"{core}/{terminal}")
        destination_after = native(destination_env, "server", "status")
        after_stop = tombstone()
        inventory = native(replacement, "ls", "--all")["terminals"]
        parents = [row.get("parent") for row in inventory if row.get("address") == f"peer/{terminal}"]
        same_destination = (destination_after["core"]["id"], destination_after["pid"]) == (core, destination_before["pid"])
        routed_fields = ("pid", "created_ms", "cwd", "labels", "argv", "state", "reason")
        changed = [key for key in routed_fields if observed[key] != stopped[key]]
        expected_parent = f"{spec['source_core']}/{spec['parent']}"
        fail_unless(same_destination and after_stop == stopped and observed["address"] == f"peer/{terminal}"
                    and not changed
                    and "HOS-RESULT-" not in screen(replacement, lookalike),
                    "the replacement route did not recover the original independent Stop proof "
                    f"(destination={same_destination}, exact_tombstone={after_stop == stopped}, "
                    f"changed={changed}, address={observed['address']})")
        require_pending()
        controller("action-resolve", action, *pin, "--outcome", "applied", expect=2)
        controller("action-resolve", action, *pin, "--outcome", "applied", "--reference", f"{core}:{lookalike}", expect=2)
        controller("action-resolve", action, "--holder", pin[1], "--generation", str(int(pin[3]) + 1),
                   "--outcome", "applied", "--reference", applied["reference"], expect=3)
        if operator_stop is not None:
            operator_stop("reconcile-remote-stop", replacement, action, expect=1)
            wrong_core = "0" * 32 if replacement_id != "0" * 32 else "1" * 32
            operator_stop("reconcile-remote-stop", replacement, action, observer=wrong_core, expect=1)
        require_pending()
        if observed.get("parent") == lookalike and parents == [lookalike]:
            # A bare address on the replacement core supplies no original parent authority.
            if operator_stop is not None:
                operator_stop("reconcile-remote-stop", replacement, action, observer=replacement_id, expect=1)
                require_pending()
            events = sorted(row["event"] for row in controller("journal") if json.loads(row["detail"]).get("id") == action)
            current_ledger = ledger.stat()
            fail_unless(events == ["action_approved", "action_reserved"]
                        and (current_ledger.st_dev, current_ledger.st_ino) == (ledger_info.st_dev, ledger_info.st_ino)
                        and controller("check", *pin) == owned,
                        "the ambiguous route changed the source ledger or settled the Stop")
            return {"verified": False, "reason": "replacement_parent_unqualified",
                    "source_core_replaced_while_stop_unresolved": True, "destination_tombstone_unchanged": True,
                    "replacement_get_parent": observed["parent"], "replacement_inventory_parent": parents[0],
                    "expected_parent": expected_parent, "destination_record_parent": after_stop.get("parent"),
                    "unresolved_stop_fenced_grant_and_transfer": True, "stop_native_deliveries": 1,
                    "original_source_ledger_and_report_preserved": True,
                    "wrong_or_missing_stop_receipt_and_stale_generation_refused": True}
        fail_unless(observed.get("parent") == expected_parent and parents == [expected_parent],
                    "the replacement inventory did not confirm the original core-qualified parent")
        if operator_stop is None:
            resolve = ("action-resolve", action, *pin, "--outcome", "applied", "--reference", applied["reference"])
            settled, replayed = controller(*resolve), controller(*resolve)
        else:
            settled = operator_stop("reconcile-remote-stop", replacement, action, observer=replacement_id)
            replayed = operator_stop("reconcile-remote-stop", replacement, action, observer=replacement_id)
        retry = controller("action-reserve", *approval)
        events = sorted(row["event"] for row in controller("journal") if json.loads(row["detail"]).get("id") == action)
        current_ledger = ledger.stat()
        fail_unless(settled["state"] == "applied" and settled["reference"] == applied["reference"]
                    and replayed == settled and retry == {"granted": False, "action": settled}
                    and events == ["action_applied", "action_approved", "action_reserved"]
                    and (current_ledger.st_dev, current_ledger.st_ino) == (ledger_info.st_dev, ledger_info.st_ino)
                    and controller("check", *pin) == owned and controller("inbox") == reports
                    and controller("action-status", ACTION) == applied,
                    "reconciliation did not preserve one source ledger and exactly one committed Stop")
        return {"source_core_replaced_while_stop_unresolved": True, "replacement_source_core": replacement_id,
                "same_destination_stop_reconciled_without_redelivery": True,
                **({"remote_stop_settled_by_replacement_operator_cli": True} if operator_stop is not None else {}),
                "unresolved_stop_fenced_grant_and_transfer": True, "stop_native_deliveries": 1,
                "original_source_ledger_and_report_preserved": True, "replacement_source_parent_address_isolated": True,
                "wrong_or_missing_stop_receipt_and_stale_generation_refused": True}
    finally:
        if Path(replacement["HC_SOCKET"]).is_socket():
            native(replacement, "server", "stop")
        wait_for(lambda: not Path(replacement["HC_SOCKET"]).exists(), "replacement source did not stop")


def delegation(root, source_env, destination_env, source_core, destination_core, parent, destination_peer,
               run, native, collision, screen, await_screen, *, partition=False, peer_restart=False,
               stop_reconnect=False, installed_runtime=None, partial_edits=False, source_restart=False,
               spawn_receipt_loss=False, operator_reconcile=False, ssh_transport=None, finish_before_reconcile=False,
               replace_before_reconcile=False):
    fail_unless(not partial_edits or partition and installed_runtime is None,
                "partial edits require the isolated source partition fixture")
    scripts = SCRIPTS
    installed_evidence = {}
    if installed_runtime is not None:
        fail_unless(partition and installed_runtime == PRIVATE_RUNTIME,
                    "the installed scripts must be mounted in the private partition fixture")
        scripts = installed_runtime
        manifest = {}
        for name in INSTALLED_RUNTIME:
            data = (scripts / name).read_bytes()
            fail_unless(data == (SCRIPTS / name).read_bytes(), f"installed {name} differs from reviewed source")
            manifest[name] = sha(data)
        (Path(source_env["HOME"]).parent / "bin/hos").symlink_to(scripts / "hos")
        installed_evidence = {"installed_runtime_sha256": manifest, "installed_overview": {}}

    source_repo = Path(source_env["HOME"]) / "repository"
    remote_repo = Path(destination_env["HOME"]) / "repository"
    checkout = remote_repo.parent / "linked-worktree"
    source_repo.mkdir()
    git(source_env, source_repo, "init", "-q")
    task = source_repo / TASK_PATH
    commit = ("-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm")
    task.write_bytes(APPROVED_BYTES)
    git(source_env, source_repo, "add", TASK_PATH)
    git(source_env, source_repo, *commit, "Approved revision")
    approved = git(source_env, source_repo, "rev-parse", "--verify", "HEAD")
    task.write_bytes(b"Another disposable revision for the refusal check.\n")
    git(source_env, source_repo, "add", TASK_PATH)
    git(source_env, source_repo, *commit, "Deliberate revision drift")
    drifted = git(source_env, source_repo, "rev-parse", "--verify", "HEAD")
    fail_unless(approved != drifted and all(re.fullmatch(r"[a-f0-9]{40}", rev) for rev in (approved, drifted)),
                "the fixture did not prepare two distinct commits")

    # Administrative fixture setup only. No raw exec or checkout command is
    # exposed to the delegated task, and the clone never uses a network URL.
    git(destination_env, remote_repo.parent, "clone", "--quiet", "--no-local", str(source_repo), str(remote_repo))
    git(destination_env, remote_repo, "remote", "set-url", "origin", ORIGIN)
    git(destination_env, remote_repo, "worktree", "add", "--quiet", "--detach", str(checkout), approved)
    remote_common = git(destination_env, checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    fail_unless(Path(remote_common) == remote_repo / ".git" and git(destination_env, checkout, "rev-parse", "HEAD") == approved,
                "the destination was not a distinct clone with the approved linked worktree")

    supervisor_state = Path(source_env["XDG_STATE_HOME"]) / "supervisor"
    authority_env = {**source_env, "HOS_SUPERVISOR_STATE_DIR": str(supervisor_state), "HOS_SUPERVISOR_POLICY": "cloud-only"}

    def controller(*args, expect=0):
        result = sp.run([sys.executable, "-B", str(scripts / "hos-supervisor"), "--project", PROJECT, *args],
                        env=authority_env, text=True, capture_output=True, timeout=8)
        fail_unless(result.returncode == expect, f"source controller {args[0]} returned {result.returncode}: {result.stderr[:250]}")
        return json.loads(result.stdout) if result.stdout else None

    controller("init", "--holder", OWNER)
    pin = ("--holder", OWNER, "--generation", "1")
    worktree_identity = sha(os.fsencode(checkout))
    labels = {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": worktree_identity}
    evidence = remote_repo.parent / "worker-evidence.jsonl"
    spec = {"project": PROJECT, "action": ACTION, "labels": labels, "source_core": source_core, "parent": parent,
            "destination_core": destination_core, "checkout": str(checkout), "git_common_dir": remote_common,
            "origin": ORIGIN, "lineage": approved, "revision": approved, "task": TASK_PATH, "evidence": str(evidence)}
    if finish_before_reconcile:
        spec["finish_on_start"] = True
    expected_state = "finished" if finish_before_reconcile else "live"
    if partition:
        spec["partition"] = {key: str(remote_repo.parent / f"partition-{key}") for key in ("started", "finish", "callbacks")}
    if partial_edits:
        spec["partial_edit"] = {"path": TASK_PATH, "before_sha256": sha(APPROVED_BYTES), "content": PARTIAL_BYTES.decode()}
    approval_payload = spec
    if operator_reconcile:
        inventory = resource_rpc(source_env["HC_SOCKET"], "machine.list", {})["result"]
        peer, = [row for row in inventory["machines"] if row["name"] == "peer"]
        fail_unless((peer["id"], peer["state"]) == (destination_core, "connected"), "private launch pin route unavailable")
        approval_payload = {"source_core": source_core, "peer": "peer", "core": destination_core,
                            "route": [peer["target"], peer["via"], peer.get("session")], "parent": parent,
                            "cwd": str(checkout), "name": "private-pinned-worker", "argv": worker_argv(root, spec)}
        pin_path = root / "operator-launch-pin.json"
        pin_path.write_bytes(canonical(approval_payload))

    def product_reconcile(path, generation="1", *, expected=0, observer_env=None, replacement_core=None):
        command = [sys.executable, "-B", str(scripts / "hos"), "reconcile-remote-spawn", PROJECT, ACTION,
                   "--holder", OWNER, "--generation", generation, "--pin-file", str(path)]
        if replacement_core is not None:
            command += ["--replacement-source-core", replacement_core]
        env = authority_env if observer_env is None else {**authority_env, "HC_SOCKET": observer_env["HC_SOCKET"]}
        result = sp.run(command, env=env, text=True, capture_output=True, timeout=16)
        fail_unless(result.returncode == expected, f"remote spawn reconciliation returned {result.returncode}: {result.stderr[:250]}")
        return json.loads(result.stdout) if result.stdout else None

    digest = sha(canonical(approval_payload))
    approval = (ACTION, *pin, "--kind", "spawn", "--target", f"worktree:{destination_core}:{worktree_identity}",
                "--payload-sha256", digest)
    controller("action-approve", *approval)
    granted = controller("action-reserve", *approval)
    fail_unless(granted["granted"] is True and granted["action"]["payload_sha256"] == digest,
                "source authority did not reserve the exact approved spec")
    grant_path = worker_grant(root, spec)
    sentinel = collision(source_env, "sentinel", name="private-pinned-worker")
    sentinel_before = native(source_env, "get", sentinel)
    await_screen(source_env, sentinel, "READY sentinel")
    product_receipt = None
    if spawn_receipt_loss:
        command = json.loads(grant_path.read_bytes())
        argv = command[command.index("--") + 1:]
        native(source_env, "send", parent, "HOS-START-WITHOUT-RECEIPT")
        launch_screen = await_screen(source_env, parent, "DELEGATION RECEIPT DISCARDED")
        fail_unless("DELEGATED ADDRESS " not in launch_screen and not grant_path.exists()
                    and controller("action-status", ACTION) == granted["action"]
                    and granted["action"]["state"] == "reserved" and granted["action"]["reference"] is None
                    and controller("action-reserve", *approval) == {"granted": False, "action": granted["action"]}
                    and controller("transfer", "--to", "codex:unexpected-takeover", expect=4) is None
                    and controller("inbox") == [],
                    "the unresolved spawn could redeliver, transfer, or expose an unverified result")

        def find_spawn():
            # The raw inventory preserves the native core ID.
            options = {"all": True} if finish_before_reconcile else {}
            inventory = resource_rpc(source_env["HC_SOCKET"], "terminal.list", options)["result"]
            peers = [row for row in inventory["machines"] if row["name"] == "peer"]
            if len(peers) != 1 or (peers[0]["id"], peers[0]["state"]) != (destination_core, "connected"):
                return None
            matches = [row for row in inventory["terminals"] if row.get("state") == expected_state
                       and re.fullmatch(r"peer/t[0-9a-z]+", row.get("address", ""))
                       and (row.get("parent"), row.get("cwd"), row.get("labels"), row.get("argv"))
                       == (parent, str(checkout), labels, argv)]
            fail_unless(len(matches) <= 1, "the reserved spawn appeared more than once in native inventory")
            return matches[0]["address"] if matches else None

        if operator_reconcile:
            pending = controller("action-resolve", ACTION, *pin, "--outcome", "unknown")
            wrong = root / "wrong-operator-launch-pin.json"
            wrong.write_bytes(canonical({**approval_payload, "name": "wrong-worker"}))
            fail_unless(product_reconcile(wrong, expected=1) is None
                        and product_reconcile(pin_path, "2", expected=1) is None
                        and controller("action-status", ACTION) == pending and pending["state"] == "uncertain",
                        "wrong pin or stale generation changed the unresolved action")
            if finish_before_reconcile:
                # The destination inventory independently confirms exit before source-side reconciliation.
                def exited_worker():
                    worker = native(destination_env, "get", sentinel)
                    fail_unless(worker["labels"] == labels, "the native tombstone probe reached a different worker")
                    if worker.get("state") != "finished":
                        return False
                    fail_unless((worker.get("reason"), worker.get("exit_code")) == ("exited", 0),
                                "the worker did not naturally finish: " + screen(destination_env, worker["address"])[-500:])
                    return True

                wait_for(exited_worker, "the native worker did not naturally exit before recovery")
            if replace_before_reconcile:
                original = native(destination_env, "get", sentinel)
                source_status = native(source_env, "server", "status")
                destination_status = native(destination_env, "server", "status")
                qualified = f"peer/{sentinel}"
                old_parent = f"{source_core}/{parent}"
                reference = f"{destination_core}:{sentinel}"
                result = {"project": PROJECT, "action": ACTION, "head": approved, "sha256": sha(APPROVED_BYTES),
                          "core": destination_core, "terminal": sentinel}
                callback = f'RECEIVED source <hc from="{qualified}">HOS-RESULT-{sha(canonical(result))[:16]}</hc>'
                fail_unless(original["parent"] == old_parent and evidence.read_bytes().splitlines() == [canonical(result)]
                            and screen(source_env, parent).count(callback) == 1,
                            "destination launch and the original parent callback did not agree")
                native(source_env, "server", "stop")
                wait_for(lambda: not Path(source_env["HC_SOCKET"]).exists(), "original source socket survived shutdown")
                hc = Path(source_env["HOME"]).parent / "bin/hc"
                replacement = core_env(root / "replacement-source", str(hc.resolve(strict=True)))
                replacement["HC_SESSION"] = source_env["HC_SESSION"]
                restarted = native(replacement, "server", "start")
                try:
                    replacement_id = restarted["core"]["id"]
                    fail_unless(replacement_id not in {source_core, destination_core} and restarted["pid"] != source_status["pid"],
                                "source core did not change")
                    lookalike = collision(replacement, "replacement-source")
                    fail_unless(lookalike == parent, "new core did not reuse the bare parent ID")
                    native(replacement, "machine", "add", "--name", "peer", "--via", peer["target"],
                           "--session", destination_env["HC_SESSION"])

                    def observe_original():
                        snapshot = resource_rpc(replacement["HC_SOCKET"], "terminal.list", {"all": True})["result"]
                        matches = [row for row in snapshot["terminals"] if row["address"] == qualified]
                        fail_unless(len(matches) <= 1, "replacement inventoried multiple destination workers at the same address")
                        return matches[0] if matches else None

                    remote = wait_for(observe_original, "replacement did not observe the original worker")
                    identity = ("parent", "pid", "cwd", "labels", "argv", "state", "reason", "exit_code")
                    fail_unless(all(remote[key] == original[key] for key in identity)
                                and product_reconcile(pin_path, observer_env=replacement, expected=1) is None
                                and product_reconcile(pin_path, observer_env=replacement, replacement_core="f" * 32, expected=1) is None
                                and controller("action-reserve", *approval) == {"granted": False, "action": pending}
                                and controller("transfer", "--to", "codex:unexpected-takeover", expect=4) is None,
                                "replacement observation changed the original identity or reopened pending authority")
                    settled = product_reconcile(pin_path, observer_env=replacement, replacement_core=replacement_id)
                    replayed = product_reconcile(pin_path, observer_env=replacement, replacement_core=replacement_id)
                    events = [row["event"] for row in controller("journal") if json.loads(row["detail"]).get("id") == ACTION]
                    fail_unless(settled == replayed == controller("action-status", ACTION)
                                and (settled["state"], settled["reference"], settled["payload_sha256"]) == ("applied", reference, digest)
                                and events.count("action_applied") == 1 and controller("inbox") == []
                                and controller("action-reserve", *approval) == {"granted": False, "action": settled}
                                and native(destination_env, "get", sentinel) == original
                                and native(destination_env, "server", "status")["pid"] == destination_status["pid"]
                                and evidence.read_bytes().splitlines() == [canonical(result)]
                                and "HOS-RESULT-" not in screen(replacement, lookalike),
                                "replacement settlement did not preserve the exact terminal, parent, or single effect")
                    return {"hc": run(replacement, "-V"), "source_core": source_core, "replacement_source_core": replacement_id,
                            "destination_core": destination_core, "destination_worker": qualified, "native_original_parent": old_parent,
                            "applied_spawn_receipts": 1, "destination_effects": 1, "original_parent_callbacks": 1,
                            "replacement_parent_id_collision_isolated": True, "verified": True}
                finally:
                    native(replacement, "server", "stop")
            product_receipt = product_reconcile(pin_path)
            resolved_core, resolved_terminal = product_receipt["reference"].split(":")
            fail_unless(resolved_core == destination_core, "production reconciliation selected the wrong core")
            qualified = "peer/" + resolved_terminal
        else:
            qualified = wait_for(find_spawn, "native inventory did not recover the one reserved spawn")
        remote_id = qualified.split("/", 1)[1]
    else:
        native(source_env, "send", parent, "HOS-START-PINNED-WORKER")
        launch_screen = await_screen(source_env, parent, "DELEGATED ADDRESS ")
        match = re.search(r"(?m)^DELEGATED ADDRESS (peer/(t[0-9a-z]+))\s*$", launch_screen)
        fail_unless(match is not None, "the verified fixture launch did not publish its receipt")
        qualified, remote_id = match.groups()
    fail_unless(remote_id == sentinel and remote_id != destination_peer and not grant_path.exists(),
                "the verified fixture launch did not collide with the source sentinel")
    remote, routed = native(destination_env, "get", remote_id), native(source_env, "get", qualified)
    fail_unless(routed["address"] == qualified and routed["parent"] == parent and remote["address"] == remote_id
                and remote["name"] == sentinel_before["name"] and remote["pid"] != sentinel_before["pid"]
                and remote["cwd"] == str(checkout) and remote["labels"] == labels and remote["state"] == expected_state
                and all(remote[key] == routed[key] for key in ("pid", "cwd", "labels", "argv")),
                "machine-qualified route did not resolve the approved remote worker")
    await_screen(source_env, qualified, "PINNED-READY " + approved)
    fail_unless(evidence.exists() == finish_before_reconcile,
                "remote workload did not obey the exact approved launch or steering scope")
    reference = f"{destination_core}:{remote_id}"
    applied = product_receipt or controller("action-resolve", ACTION, *pin, "--outcome", "applied", "--reference", reference)
    fail_unless(applied["state"] == "applied" and applied["reference"] == reference and applied["payload_sha256"] == digest,
                "source authority did not persist the verified remote launch")

    expected = {"project": PROJECT, "action": ACTION, "head": approved, "sha256": sha(APPROVED_BYTES),
                "core": destination_core, "terminal": remote_id}
    if partial_edits:
        expected["partial_sha256"] = sha(PARTIAL_BYTES)
    expected_receipt = f'RECEIVED source <hc from="{qualified}">HOS-RESULT-{sha(canonical(expected))[:16]}</hc>'

    def observe(*, connected, phase=None):
        snapshot = json.loads(sp.check_output([sys.executable, "-B", str(scripts / "hos"), "status", "--remote-json"],
                                              env=authority_env, timeout=5))
        peer, = snapshot["peers"]
        fail_unless(snapshot["peer_inventory"] == "observed" and peer["name"] == "peer"
                    and peer["core"] == destination_core and peer["resources"] is None,
                    "remote overview lost the pinned peer or claimed unavailable resource readings")
        if connected:
            worker, = [item for item in peer["workers"] if item["address"] == qualified]
            fail_unless(peer["connection"] == "connected" and peer["worker_inventory"] == "observed"
                        and worker["state"] == "live" and worker["managed"] == {"project": PROJECT, "action": ACTION}
                        and all("/" in row["address"] for row in peer["workers"]),
                        "remote overview did not bind the exact worker to the applied source receipt")
        else:
            fail_unless(peer["connection"] != "connected" and peer["worker_inventory"] == "unavailable" and peer["workers"] == [],
                        "remote overview classified a partition as an observed or idle remote worker")
        if installed_evidence and phase is not None:
            options = {"cwd": authority_env["HOME"], "env": authority_env, "text": True, "timeout": 8}
            status = sp.check_output([scripts / "hos", "status"], **options)
            dashboard = sp.check_output([scripts / "hos-dash"], **options)
            status_lines = [line for line in status.splitlines() if line.startswith("remote:")]
            dash_lines = [line for line in dashboard.splitlines() if line.startswith("remote:")]
            summary = f"remote: peer {peer['connection']}, worker inventory {peer['worker_inventory']}, resources unavailable"
            fail_unless(status_lines == dash_lines and summary in status_lines,
                        "installed status and dashboard disagreed with the observed peer")
            if connected:
                fail_unless(any(line.startswith(f"remote: {qualified} ") and f"HOS project {PROJECT}" in line
                                for line in status_lines), "installed status and dashboard omitted the verified worker")
            else:
                fail_unless(status_lines == [summary], "installed status or dashboard showed a worker during the partition")
            installed_evidence["installed_overview"][phase] = {
                "core": peer["core"], "connection": peer["connection"], "worker_inventory": peer["worker_inventory"],
                "resources": peer["resources"], "cli_and_dashboard_agree": True, "remote_lines": status_lines,
            }

    def routed_resources():
        return resource_rpc(source_env["HC_SOCKET"], "doc.get",
                            {"name": f"hos-resources-{remote_id}", "on": destination_core})

    def local_resources():
        return resource_rpc(destination_env["HC_SOCKET"], "doc.get", {"name": f"hos-resources-{remote_id}"})["result"]

    def verified_resources(nonce, approved_digest=digest):
        observe(connected=True)
        receipt = controller("action-status", ACTION)
        if (receipt["state"], receipt["target"], receipt["reference"], receipt["payload_sha256"]) != (
                "applied", f"worktree:{destination_core}:{worktree_identity}", reference, approved_digest):
            return None
        document = routed_resources().get("result", {})
        value = document.get("value")
        identity = {"nonce": nonce, "core": destination_core, "terminal": remote_id, "project": PROJECT,
                    "action": ACTION, "payload_sha256": approved_digest}
        sample_keys = {"observed_unix", "memory_available_bytes", "gpu", "npu"}
        if (type(document.get("version")) is not int or document["version"] < 1 or not isinstance(value, dict)
                or value.keys() != identity.keys() | sample_keys or any(value[key] != wanted for key, wanted in identity.items())
                or type(value["observed_unix"]) is not int or not 0 <= time.time() - value["observed_unix"] < 10
                or type(value["memory_available_bytes"]) is not int or not 0 < value["memory_available_bytes"] <= 2**40
                or value["gpu"] != "fixture_idle" or value["npu"] != "fixture_unavailable"):
            return None
        return document

    def take_resources(nonce, expected_gib):
        native(source_env, "send", qualified, "HOS-SAMPLE-RESOURCES " + nonce)
        await_screen(source_env, qualified, "PINNED-RESOURCE-SAMPLED " + nonce)
        document = verified_resources(nonce)
        fail_unless(document is not None and document == local_resources()
                    and document["value"]["memory_available_bytes"] == expected_gib * 1024**3,
                    "the source did not observe the exact typed destination resource sample")
        fail_unless(verified_resources(nonce, approved_digest="0" * 64) is None,
                    "the source accepted a sample with a mismatched applied receipt")
        return document

    if partition:
        observe(connected=True)
        first_sample = take_resources(secrets.token_hex(16), 17)
        observe(connected=True, phase="connected")
    command = "HOS-EXECUTE-PINNED"
    if peer_restart:
        payload = {"spawn_action_id": ACTION, "reference": reference, "message_sha256": sha(command.encode())}
        pending_approval = ("remote-in-flight-send", *pin, "--kind", "send", "--target", f"terminal:{reference}",
                            "--payload-sha256", sha(canonical(payload)))
        controller("action-approve", *pending_approval)
        fail_unless(controller("action-reserve", *pending_approval)["granted"] is True,
                    "the source did not grant the in-flight delivery")
    if not finish_before_reconcile:
        sent = native(source_env, "send", qualified, command)
    partition_evidence = {}
    if partition:
        pin, partition_evidence = finish_across_partition(root, source_env, destination_env, native, screen, await_screen,
                                                          controller, approval, qualified, parent, remote, expected_receipt,
                                                          spec, applied, observe, {"routed": routed_resources, "local": local_resources,
                                                                                   "verify": verified_resources, "sample": take_resources},
                                                          first_sample)
    else:
        await_screen(source_env, parent, expected_receipt)
    fail_unless(screen(source_env, parent).count(expected_receipt) == 1
                and evidence.read_bytes().splitlines() == [canonical(expected)],
                "the remote result did not match the same approved checkout and originating parent")
    controller("check", *pin)
    report_args = ("report", "--worker", "private-pinned-worker", "--producer", f"fixture:{reference}:{ACTION}",
                   "--text", canonical({**expected, "destination": qualified}).decode())
    report, replay = controller(*report_args), controller(*report_args)
    pending = controller("inbox", "--unacked")
    fail_unless(not report["duplicate"] and replay["duplicate"] and report["id"] == replay["id"]
                and len(pending) == 1 and pending[0]["id"] == report["id"] and json.loads(pending[0]["body"]) ==
                {**expected, "destination": qualified}, "the source store did not preserve the worker report exactly once")
    controller("ack", report["id"], *pin)

    fault_evidence = {}
    if peer_restart:
        fail_unless(type(sent.get("turn")) is int, "the native send lacks a turn receipt for reconciliation")
        fault_evidence = finish_across_peer_restart(root, authority_env, destination_env, native, screen,
                                                    await_screen, collision, controller, spec, approval, applied,
                                                    pending_approval, sent["turn"])
    elif stop_reconnect:
        fault_evidence = stop_across_reconnect(root, authority_env, destination_env, native, controller, pin, applied, remote)
    elif ssh_transport is not None:
        fault_evidence = ssh_transport.verify_key_replacement(
            root, source_env, native, qualified, destination_core, remote, source_core=source_core, scripts=scripts)
        fail_unless(git(destination_env, checkout, "rev-parse", "--verify", "HEAD") == approved,
                    "the approved checkout changed during strict SSH route restoration")
    elif partial_edits:
        verify_partial_checkout(spec, destination_env)
        fault_evidence = {"approved_partial_file": TASK_PATH, "approved_partial_sha256": expected["partial_sha256"],
                          "head_and_only_approved_file_preserved_at_ack": True}
    elif spawn_receipt_loss:
        resolved = (product_reconcile(pin_path) if operator_reconcile else
                    controller("action-resolve", ACTION, *pin, "--outcome", "applied", "--reference", reference))
        effects = [row for row in controller("journal") if row["event"] == "action_applied"
                   and json.loads(row["detail"])["id"] == ACTION]
        final = native(destination_env, "get", remote_id)
        fail_unless(resolved == applied and len(effects) == 1
                    and controller("action-reserve", *approval) == {"granted": False, "action": applied}
                    and all(final[key] == remote[key] for key in ("state", "pid", "cwd", "labels", "argv"))
                    and git(destination_env, checkout, "rev-parse", "--verify", "HEAD") == approved
                    and find_spawn() == qualified,
                    "spawn recovery changed the native worker or repeated the committed delivery")
        fault_evidence = {"native_spawn_receipt_discarded": True, "pending_spawn_fenced_transfer": True,
                          "exact_spawn_recovered_from_inventory": True, "applied_spawn_receipts": len(effects)}
        if operator_reconcile:
            fault_evidence["operator_command_refused_wrong_pin_and_generation"] = True
        if finish_before_reconcile:
            fault_evidence["natural_exit_observed_before_reconciliation"] = True
    elif not source_restart:
        # The worker must refuse the next scoped input on its own destination-side HEAD check.
        git(destination_env, checkout, "checkout", "--quiet", "--detach", drifted)
        native(source_env, "send", qualified, "HOS-EXECUTE-PINNED")
        await_screen(source_env, qualified, "PINNED-REFUSED-REVISION " + drifted)

        def ended_worker():
            row = native(destination_env, "get", remote_id)
            return row if row["state"] == "finished" else None

        ended = wait_for(ended_worker, "the worker did not exit after refusing the revision", seconds=5)
        fail_unless(ended["reason"] == "exited" and ended["exit_code"] == 42
                    and "HOS-RESULT-" not in screen(destination_env, destination_peer),
                    "the drift refusal did not isolate the destination terminals")
        fault_evidence = {"refused_revision": drifted, "destination_revision_refused_before_execution": True}
    unchanged = native(source_env, "get", sentinel)
    fail_unless(all(unchanged[key] == sentinel_before[key] for key in ("state", "pid", "labels", "cwd"))
                and "HOS-EXECUTE-PINNED" not in screen(source_env, sentinel), "remote action affected a same-address peer")
    fail_unless(evidence.read_bytes().splitlines() == [canonical(expected)]
                and screen(source_env, parent).count(expected_receipt) == 1, "the old approval produced a duplicate effect or reply")
    stored, = controller("inbox")
    fail_unless(stored["id"] == report["id"] and stored["acked_by"] == pin[1] and stored["acked_generation"] == int(pin[3])
                and controller("inbox", "--unacked") == [] and controller("action-status", ACTION) == applied
                and not any(Path(destination_env["HOME"]).parent.rglob("supervisor.db")),
                "the acknowledgement and launch receipt did not survive source-store reopen")
    if not partial_edits:
        fail_unless(not git(destination_env, checkout, "status", "--porcelain"), "the worker modified the disposable checkout")
    version = run(source_env, "-V")
    if source_restart:
        fault_evidence = stop_across_source_restart(
            root, source_env, destination_env, native, collision, screen, controller, pin, applied, remote, spec)
        fail_unless(not git(destination_env, checkout, "status", "--porcelain")
                    and git(destination_env, checkout, "rev-parse", "--verify", "HEAD") == approved
                    and evidence.read_bytes().splitlines() == [canonical(expected)],
                    "source replacement changed the original revision, checkout or worker proof")
    return {"hc": version, "source_core": source_core, "destination_core": destination_core,
            "project": PROJECT, "native_worker": qualified, "source_terminal_with_same_id": sentinel,
            "approved_revision": approved, "destination_effects": 1,
            "source_parent_replies": 1, "durable_source_report_id": report["id"], "report_ack_generation": int(pin[3]),
            "collision_isolated": True, "reverse_access_to_same_address_peer_denied": True,
            "transport": "private loopback OpenSSH" if ssh_transport is not None else "private local byte pipe",
            "worker": "scripted CPU", "verified": True,
            **fault_evidence, **partition_evidence, **installed_evidence}
