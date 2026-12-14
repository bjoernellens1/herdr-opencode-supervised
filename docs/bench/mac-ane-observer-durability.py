"""Verify restart and exactly-once delivery of one private Mac ANE marker event."""

import argparse
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import platform
import re
import runpy
import sqlite3
import stat
import subprocess
import sys
from types import SimpleNamespace
import uuid


HERE = Path(__file__).resolve().parent
DRIVER = HERE / "mac-ane-observer-durability.py"
SMOKE = runpy.run_path(str(HERE / "mac-mlkv-smoke.py"))
ADAPTER = runpy.run_path(str(HERE.parents[1] / "scripts/hos-mac-gpu"))
SOURCE = "hos-mac-ane-observer-durability:synthetic-marker"


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def ledger(state):
    path = state / "observer.db"
    ADAPTER["require_owned"](state, stat.S_ISDIR, private=True)
    ADAPTER["require_owned"](path, stat.S_ISREG, private=True)
    db = sqlite3.connect(path, timeout=5, isolation_level=None)
    db.row_factory = sqlite3.Row
    return closing(db)


def new_event(state):
    ADAPTER["require_owned"](state.parent, stat.S_ISDIR, private=True)
    state.mkdir(mode=0o700)
    fd = os.open(state / "observer.db", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    event = uuid.uuid4().hex
    with ledger(state) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE observation (id TEXT PRIMARY KEY, source TEXT NOT NULL, "
                   "state TEXT NOT NULL CHECK(state IN ('pending', 'submitted', 'delivered')), receipt TEXT, "
                   "CHECK((state = 'delivered') = (receipt IS NOT NULL)))")
        db.execute("INSERT INTO observation VALUES (?, ?, 'pending', NULL)", (event, SOURCE))
    return event


def observe(args, event):
    result = {"event": event, "source": SOURCE, "worker_pid": os.getpid(), "worker": uuid.uuid4().hex}
    with ledger(args.state) as db, ExitStack() as lease:
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM observation WHERE id=?", (event,)).fetchone()
            require(row is not None and row["source"] == SOURCE, "the exact synthetic event is absent")
            if row["state"] == "delivered":
                return dict(result, status="duplicate", receipt=json.loads(row["receipt"]))
            if row["state"] == "submitted":
                return dict(result, status="blocked", reason="the prior delivery outcome is unresolved")
            try:
                admission = lease.enter_context(SMOKE["managed_admission"]())
            except SMOKE["AcceleratorBusy"]:
                return dict(result, status="deferred", reason="accelerator_busy")
            except SMOKE["PressureStop"]:
                return dict(result, status="deferred", reason="memory_pressure")
            runner = args.runner.resolve(strict=True)
            require(ADAPTER["digest"](runner) == args.runner_sha256, "the trusted Core ML runner digest changed")
            db.execute("UPDATE observation SET state='submitted' WHERE id=?", (event,))
        evidence = args.state / "native"
        SMOKE["smoke_with_admission"](SimpleNamespace(
            runner=runner, model_dir=args.model_dir, tokenizer_dir=args.tokenizer_dir, evidence_dir=evidence), admission)
        path = evidence / "receipt.json"
        native = ADAPTER["read_json"](path)
        pins = json.loads(SMOKE["PINS"].read_text())
        require(native["accepted"] is True and native["child_started"] is True and native["child_reaped"] is True
                and native["child_exit"] == 0 and type(native["child_pid"]) is int and native["child_pid"] > 1
                and native["runner_sha256"] == args.runner_sha256 and native["result"]["answer"].strip() == SMOKE["EXPECTED_ANSWER"]
                and native["runtime_source_pin"] == pins["runtime"]["revision"]
                and native["model"] == pins["model"]["revision"] and native["tokenizer"] == pins["tokenizer"]["revision"],
                "the native smoke receipt does not prove one accepted, reaped pinned delivery")
        receipt = {"event": event, "source": SOURCE, "worker": result["worker"], "child_pid": native["child_pid"],
                   "native_receipt_sha256": ADAPTER["digest"](path), "native_result": native["result"],
                   "ane_placement": native["ane_placement"]}
        lease.close()
        with db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute("UPDATE observation SET state='delivered', receipt=? WHERE id=? AND state='submitted'",
                                 (json.dumps(receipt, sort_keys=True), event))
            require(updated.rowcount == 1, "the durable delivery claim changed")
    return dict(result, status="delivered", receipt=receipt)


def worker(args, event):
    command = [sys.executable, "-I", "-B", str(DRIVER), "--approved-private-observer-durability", "--event", event]
    for key in ("state", "model_dir", "tokenizer_dir", "runner", "runner_sha256"):
        command.extend((f"--{key.replace('_', '-')}", str(getattr(args, key))))
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=ADAPTER["SYSTEM_ENV"], text=True) as process:
        try:
            output, error = process.communicate(timeout=180)
        except subprocess.TimeoutExpired as exc:
            process.terminate()
            try:
                process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            raise ValueError("the private observer worker exceeded its deadline") from exc
    require(process.returncode == 0, f"private observer worker exited {process.returncode}: {error[-512:].strip()}")
    reply = json.loads(output)
    require(reply["event"] == event and reply["source"] == SOURCE and reply["worker_pid"] == process.pid,
            "the reply does not identify the exact private worker and event")
    return reply


def proof(args):
    event = new_event(args.state)
    lease_path = SMOKE["benchmark_lease"]()
    result = {"accepted": False, "event": event, "source": SOURCE}
    try:
        with SMOKE["managed_admission"]():
            owner = lease_path.stat()
            delayed = worker(args, event)
            retained = lease_path.stat()
            result["deferred"] = delayed
            require((retained.st_dev, retained.st_ino) == (owner.st_dev, owner.st_ino)
                    and delayed["status"] == "deferred" and delayed["reason"] == "accelerator_busy"
                    and not (args.state / "native").exists(), "the held lease did not defer this event before native work")
            with ledger(args.state) as db:
                row = db.execute("SELECT source, state, receipt FROM observation WHERE id=?", (event,)).fetchone()
                require(tuple(row) == (SOURCE, "pending", None), "deferral changed the original pending event")
        delivered = worker(args, event)
        result["delivered"] = delivered
        require(delivered["status"] == "delivered" and not lease_path.exists() and not lease_path.is_symlink(),
                "the restarted worker did not deliver the event and release its exact native lease")
        with SMOKE["managed_admission"]():
            repeated = worker(args, event)
            result["duplicate"] = repeated
            require(repeated["status"] == "duplicate" and repeated["receipt"] == delivered["receipt"],
                    "duplicate delivery did not return the same durable receipt without admission")
        require(len({reply["worker"] for reply in (delayed, delivered, repeated)}) == 3
                and not lease_path.exists() and not lease_path.is_symlink()
                and ADAPTER["digest"](args.state / "native" / "receipt.json") == delivered["receipt"]["native_receipt_sha256"],
                "the private worker restart, original native receipt or final lease release is unproven")
        result["accepted"] = True
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        result["failure"] = str(exc) or "Interrupted"
        raise
    finally:
        ADAPTER["write_json"](args.state / "result.json", result, durable=True)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-private-observer-durability", action="store_true", required=True)
    parser.add_argument("--event", help=argparse.SUPPRESS)
    for key in ("state", "model-dir", "tokenizer-dir", "runner"):
        parser.add_argument(f"--{key}", required=True, type=Path)
    parser.add_argument("--runner-sha256", required=True)
    args = parser.parse_args(argv)
    if sys.platform != "darwin" or platform.machine() != "arm64" or os.getuid() == 0:
        parser.error("this fixture requires the logged-in Apple Silicon macOS user")
    if not re.fullmatch(r"[a-f0-9]{64}", args.runner_sha256) or not args.state.is_absolute():
        parser.error("provide a trusted runner SHA-256 and an absolute canonical private state directory")
    os.umask(0o077)
    try:
        result = observe(args, args.event) if args.event is not None else proof(args)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        parser.exit(1, f"private Mac observer durability fixture refused: {exc}\n")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
