#!/usr/bin/env python3
"""Private systemd entry point for two explicitly allowed Gufo benchmark starts."""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


LEASE_NAMES = ("gpu", "npu", "experiment-gpu", "experiment-npu")
PHASES = ("fault", "fresh")
INVOCATION = re.compile(r"[0-9a-f]{32}")
FLOCK = re.compile(r"^lock:\s+\d+:\s+FLOCK\s+ADVISORY\s+WRITE\s+", re.MULTILINE)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def file_id(path):
    info = path.stat(follow_symlinks=False)
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and info.st_nlink == 1, "untrusted fixture marker or lease")
    return [info.st_dev, info.st_ino]


def digest(path):
    file_id(path)
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_receipt(path):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600,
                    "untrusted fixture receipt")
            data = stream.read(16385)
    except FileNotFoundError:
        return None
    require(len(data) <= 16384, "oversized fixture receipt")
    return json.loads(data)


def write_receipt(path, value):
    with path.open("x", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(value, stream)


def fd_matches(pid, fd, identity, *, flock=False):
    require(type(pid) is int and pid > 1 and type(fd) is int and fd >= 0, "invalid owner descriptor")
    proc = Path("/proc") / str(pid)
    info = (proc / "fd" / str(fd)).stat()
    return [info.st_dev, info.st_ino] == identity and (
        not flock or FLOCK.search((proc / "fdinfo" / str(fd)).read_text()) is not None)


def lease_rows(state):
    expected = {name: file_id(state / f"{name}.lock") for name in LEASE_NAMES}
    require(len({tuple(identity) for identity in expected.values()}) == 4, "experiment lock identities collide")
    rows = {}
    for candidate in Path("/proc/self/fdinfo").iterdir():
        fd = int(candidate.name)
        for name, identity in expected.items():
            try:
                if fd_matches(os.getpid(), fd, identity, flock=True):
                    rows[name] = {"fd": fd, "id": identity}
            except FileNotFoundError:
                continue
    require(set(rows) == set(LEASE_NAMES), "four inherited real experiment locks required")
    return rows


def verify_guard(root, scope, environ):
    runtime = Path(scope["runtime"])
    require(environ.get("XDG_RUNTIME_DIR") == str(runtime), "the user runtime changed")
    start = scope["owner_pid"]
    require(fd_matches(start, scope["guard_fd"], file_id(root / "runner.guard")), "the fixture owner guard closed")
    rows = scope["leases"]
    require(set(rows) == set(LEASE_NAMES), "the owner did not pin all real experiment locks")
    for name in LEASE_NAMES:
        row = rows[name]
        identity = file_id(runtime / "hos" / f"{name}.lock")
        require(identity == row["id"] and fd_matches(start, row["fd"], identity, flock=True),
                "an inherited experiment lock changed or closed")


def launch_claim(root, scope, environ, pid):
    verify_guard(root, scope, environ)
    require(environ.get("HOS_HOST_ENV") == str(root / "profile.env") and
            digest(root / "profile.env") == scope["profile_sha256"], "the private Gufo profile changed")
    epoch = environ.get("INVOCATION_ID", "")
    require(INVOCATION.fullmatch(epoch) and epoch != "0" * 32, "systemd did not supply an invocation ID")
    old = read_receipt(root / "fault.launch.json")
    fresh = read_receipt(root / "fresh.launch.json")
    require(fresh is None, "both managed launch permits have been used")
    phase = "fault" if old is None else "fresh"
    if old is not None:
        require(old["phase"] == "fault" and old["invocation"] != epoch
                and read_receipt(root / "fresh.allowed.json") == {"prior_invocation": old["invocation"]},
                "a verified failed invocation must authorize the fresh launch")
    path = root / f"{phase}-server"
    require(digest(path) == scope["launcher_sha256"][phase], "the staged Gufo launcher changed")
    receipt = {"run": scope["run"], "phase": phase, "invocation": epoch, "pid": pid}
    write_receipt(root / f"{phase}.launch.json", receipt)
    return path


def main():
    require(len(sys.argv) == 2, "expected the private gateway fixture directory")
    root = Path(sys.argv[1])
    require(root.is_absolute() and root.resolve(strict=True) == root
            and root.is_dir() and root.stat().st_uid == os.geteuid()
            and stat.S_IMODE(root.stat().st_mode) == 0o700, "untrusted gateway fixture directory")
    scope = read_receipt(root / "scope.json")
    require(scope is not None, "missing gateway fixture scope")
    launcher = launch_claim(root, scope, os.environ, os.getpid())
    os.execv(launcher, [str(launcher)])


if __name__ == "__main__":
    main()
