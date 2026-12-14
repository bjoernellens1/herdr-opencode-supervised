"""Child process for the HOS recovery acceptance tests. It uses no native tools."""
from contextlib import contextmanager
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def load(name):
    loader = importlib.machinery.SourceFileLoader("recovery_" + name, str(SCRIPTS / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def wait_at_boundary(boundary, value):
    print(json.dumps({"boundary": boundary, "value": value}), flush=True)
    return sys.stdin.buffer.read(1)


def pause(boundary, value):
    # The test parent kills this exact process after receiving the boundary.
    wait_at_boundary(boundary, value)
    raise RuntimeError("recovery fixture resumed unexpectedly")


def dispatch(root, phase, action_id):
    snapshot = json.loads((root / "native.json").read_text())
    mcp = load("hos-mcp")
    controller = mcp.project_action

    def busy_supervisor(*args, timeout=30):
        return subprocess.run([sys.executable, __file__, "busy", root, *args],
                              capture_output=True, text=True, timeout=timeout)

    def project_action(project, command, *args):
        if command == "action-resolve" and phase == "receipt-busy":
            # Resume the real controller with a short busy timeout after the
            # parent has acquired the SQLite writer lock.
            if wait_at_boundary(phase, args) != b"1":
                raise RuntimeError("receipt contention fixture was not released")
            mcp.supervisor = busy_supervisor
        result = controller(project, command, *args)
        if command == "action-reserve" and result.get("granted") is True and phase == "before-delivery":
            pause(phase, result["action"]["id"])
        return result

    peer = object()

    @contextmanager
    def connect(_timeout):
        yield peer, 0

    def source_core(connection, _deadline):
        if connection is not peer:
            raise AssertionError("unexpected peer for core attestation")
        return snapshot["core"]

    def native(connection, method, params, _deadline, **_kwargs):
        address = snapshot["terminal"]["address"]
        target = {"terminal": address}
        if os.environ.get("HC_TERMINAL_ID"):
            target["caller"] = os.environ["HC_TERMINAL_ID"]
        if connection is not peer:
            raise AssertionError("unexpected peer for worker request")
        if method == "terminal.get" and params == target:
            return snapshot["terminal"]
        if method != "terminal.send" or params != {**target, "text": snapshot["text"]}:
            raise AssertionError(f"unexpected native call in recovery fixture: {method}")
        effect = {"core": snapshot["core"], "terminal": address, "action": action_id, "turn": 17,
                  "message_sha256": hashlib.sha256(params["text"].encode()).hexdigest()}
        # Do not deduplicate here. Every native delivery attempt is visible on disk.
        with (root / "effects.jsonl").open("a") as stream:
            stream.write(json.dumps(effect) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        if phase == "after-delivery":
            pause(phase, effect)
        return {"turn": 17}

    mcp.native_herdr_transport = lambda: {"authenticated_herdr_connection": connect, "herdr_source_core": source_core,
                                         "herdr_status_call": native}
    mcp.project_action = project_action
    mcp.adopt_generation()
    request = {"action_id": action_id, "spawn_action_id": snapshot["spawn_id"], "text": snapshot["text"]}
    try:
        print(mcp.t_scoped_send(request))
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 4
    return 0


def controller(phase, argv):
    sup = load("hos-supervisor")

    def wait_for_crash(value):
        # handover-save consumes stdin to EOF before reaching this boundary.
        print(json.dumps({"boundary": phase, "value": value}), flush=True)
        signal.pause()
        raise RuntimeError("recovery fixture resumed unexpectedly")

    if phase == "after-commit":
        def capture(value, *_, **_kwargs):
            wait_for_crash(json.loads(value))
        sup.print = capture
    elif phase == "before-ack-commit":
        journal = sup.journal

        def journal_with_pause(db, project, event, detail):
            journal(db, project, event, detail)
            if event == "ack":
                pause(phase, detail)
        sup.journal = journal_with_pause
    elif phase == "before-checkpoint-commit":
        journal = sup.journal

        def journal_with_pause(db, project, event, detail):
            journal(db, project, event, detail)
            if event == "handover_saved":
                wait_for_crash(detail)
        sup.journal = journal_with_pause
    elif phase == "busy":
        connect = sup.connect

        def short_connect(project):
            db = connect(project)
            db.execute("PRAGMA busy_timeout=30")
            return db
        sup.connect = short_connect
    return sup.main(argv)


if __name__ == "__main__":
    mode, root, *args = sys.argv[1:]
    if mode in ("dispatch", "before-delivery", "after-delivery", "receipt-busy"):
        sys.exit(dispatch(Path(root), mode, args[0]))
    sys.exit(controller(mode, args))
