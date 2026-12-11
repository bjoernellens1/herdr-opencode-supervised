"""Revision-pinned non-model delegation arm of the private Herdr routing probe."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import time

from private_hc_routing import fail_unless


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
PROJECT, OWNER, ACTION = "private-remote-project", "codex:private-remote", "remote-pinned-worker"
ORIGIN = "https://fixture.invalid/private-remote-project.git"
TASK_PATH = "acceptance.txt"
APPROVED_BYTES = b"Private destination accepted the pinned checkout.\n"

WORKER = r'''
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import termios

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
for line in sys.stdin:
    if line.rstrip('\r\n') != 'HOS-EXECUTE-PINNED':
        continue
    verify_checkout()
    result = sp.check_output(['git', 'show', spec['revision'] + ':' + spec['task']], timeout=5)
    receipt = {'project': spec['project'], 'action': spec['action'], 'head': spec['revision'], 'sha256': sha(result),
               'core': spec['destination_core'], 'terminal': terminal['address']}
    evidence = json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode()
    with open(spec['evidence'], 'ab') as stream:
        stream.write(evidence + b'\n')
        stream.flush()
        os.fsync(stream.fileno())
    hc('send', parent, 'HOS-RESULT-' + sha(evidence)[:16], '--if', 'idle')
raise RuntimeError('the private worker lost input before the drift check')
'''


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def git(env, path, *args):
    return sp.check_output(["git", "-C", path, *args], env=env, text=True, timeout=8).strip()


def delegation(root, source_env, destination_env, source_core, destination_core, parent, destination_peer,
               run, native, collision, screen, await_screen):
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

    def controller(*args):
        result = sp.check_output([sys.executable, "-B", str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, *args],
                                 env=authority_env, text=True, timeout=8)
        return json.loads(result) if result else None

    controller("init", "--holder", OWNER)
    pin = ("--holder", OWNER, "--generation", "1")
    worktree_identity = sha(os.fsencode(checkout))
    labels = {"hos-project": PROJECT, "hos-action": ACTION, "hos-worktree": worktree_identity}
    evidence = remote_repo.parent / "worker-evidence.jsonl"
    spec = {"project": PROJECT, "action": ACTION, "labels": labels, "source_core": source_core, "parent": parent,
            "destination_core": destination_core, "checkout": str(checkout), "git_common_dir": remote_common,
            "origin": ORIGIN, "lineage": approved, "revision": approved, "task": TASK_PATH, "evidence": str(evidence)}
    digest = sha(canonical(spec))
    approval = (ACTION, *pin, "--kind", "spawn", "--target", f"worktree:{destination_core}:{worktree_identity}",
                "--payload-sha256", digest)
    controller("action-approve", *approval)
    granted = controller("action-reserve", *approval)
    fail_unless(granted["granted"] is True and granted["action"]["payload_sha256"] == digest,
                "source authority did not reserve the exact approved spec")
    script = root / "pinned-worker.py"
    script.write_text(WORKER)
    grant_path = root / "approved-delegation.json"
    grant_path.write_bytes(canonical(["run", "--bg", "--on", "peer", "--name", "private-pinned-worker", "--no-notify",
                                      "--cwd", str(checkout), *(arg for item in labels.items() for arg in ("--label", "=".join(item))),
                                      "--", sys.executable, "-u", str(script), canonical(spec).decode()]))
    sentinel = collision(source_env, "sentinel", name="private-pinned-worker")
    sentinel_before = native(source_env, "get", sentinel)
    await_screen(source_env, sentinel, "READY sentinel")
    native(source_env, "send", parent, "HOS-START-PINNED-WORKER")
    launch_screen = await_screen(source_env, parent, "DELEGATED ADDRESS ")
    match = re.search(r"(?m)^DELEGATED ADDRESS (peer/(t[0-9a-z]+))\s*$", launch_screen)
    fail_unless(match and match[2] == sentinel and match[2] != destination_peer and not grant_path.exists(),
                "the verified fixture launch did not collide with the source sentinel")
    qualified, remote_id = match.groups()
    remote, routed = native(destination_env, "get", remote_id), native(source_env, "get", qualified)
    fail_unless(routed["address"] == qualified and routed["parent"] == parent and remote["address"] == remote_id
                and remote["name"] == sentinel_before["name"] and remote["pid"] != sentinel_before["pid"]
                and remote["cwd"] == str(checkout) and remote["labels"] == labels and remote["state"] == "live"
                and all(remote[key] == routed[key] for key in ("pid", "cwd", "labels", "argv")),
                "machine-qualified route did not resolve the approved remote worker")
    await_screen(source_env, qualified, "PINNED-READY " + approved)
    fail_unless(not evidence.exists(), "workload executed before the scoped steering request")
    reference = f"{destination_core}:{remote_id}"
    applied = controller("action-resolve", ACTION, *pin, "--outcome", "applied", "--reference", reference)
    fail_unless(applied["state"] == "applied" and applied["reference"] == reference and applied["payload_sha256"] == digest,
                "source authority did not persist the verified remote launch")

    expected = {"project": PROJECT, "action": ACTION, "head": approved, "sha256": sha(APPROVED_BYTES),
                "core": destination_core, "terminal": remote_id}
    expected_receipt = f'RECEIVED source <hc from="{qualified}">HOS-RESULT-{sha(canonical(expected))[:16]}</hc>'
    native(source_env, "send", qualified, "HOS-EXECUTE-PINNED")
    source_screen = await_screen(source_env, parent, expected_receipt)
    fail_unless(source_screen.count(expected_receipt) == 1 and evidence.read_bytes().splitlines() == [canonical(expected)],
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

    # Simulate checkout drift with the fixture administrator. The same worker
    # must refuse the next scoped input on its own destination-side HEAD check.
    git(destination_env, checkout, "checkout", "--quiet", "--detach", drifted)
    native(source_env, "send", qualified, "HOS-EXECUTE-PINNED")
    await_screen(source_env, qualified, "PINNED-REFUSED-REVISION " + drifted)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        ended = native(destination_env, "get", remote_id)
        if ended["state"] == "finished":
            break
        time.sleep(.05)
    fail_unless(ended["state"] == "finished" and ended["reason"] == "exited" and ended["exit_code"] == 42
                and evidence.read_bytes().splitlines() == [canonical(expected)]
                and screen(source_env, parent).count(expected_receipt) == 1, "drift produced another worker effect or reply")
    unchanged = native(source_env, "get", sentinel)
    fail_unless(all(unchanged[key] == sentinel_before[key] for key in ("state", "pid", "labels", "cwd"))
                and "HOS-EXECUTE-PINNED" not in screen(source_env, sentinel)
                and "HOS-RESULT-" not in screen(destination_env, destination_peer), "remote action affected a same-address peer")
    stored, = controller("inbox")
    fail_unless(stored["id"] == report["id"] and stored["acked_by"] == OWNER and stored["acked_generation"] == 1
                and controller("inbox", "--unacked") == [] and controller("action-status", ACTION) == applied
                and not any(Path(destination_env["HOME"]).parent.rglob("supervisor.db")),
                "the acknowledgement and launch receipt did not survive source-store reopen")
    fail_unless(not git(destination_env, checkout, "status", "--porcelain"), "the worker modified the disposable checkout")
    return {"hc": run(source_env, "-V"), "source_core": source_core, "destination_core": destination_core,
            "project": PROJECT, "native_worker": qualified, "source_terminal_with_same_id": sentinel,
            "approved_revision": approved, "refused_revision": drifted, "destination_effects": 1,
            "source_parent_replies": 1, "durable_source_report_id": report["id"], "report_ack_generation": 1,
            "collision_isolated": True, "reverse_access_to_same_address_peer_denied": True,
            "destination_revision_refused_before_execution": True,
            "transport": "private local byte pipe", "worker": "scripted CPU", "verified": True}
