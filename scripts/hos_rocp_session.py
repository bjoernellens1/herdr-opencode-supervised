"""Attest a managed Gufo profiler process and its host-side launch guard."""

import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

_PID = re.compile(r"[1-9][0-9]{0,9}")
_START = re.compile(r"[0-9]{1,20}")
_GUARD = re.compile(r"([1-9][0-9]{0,9}):([0-9]{1,20}):([0-9]{1,10})")
_FLOCK = re.compile(
    r"lock:\s+[0-9]+:\s+FLOCK\s+ADVISORY\s+WRITE\s+(?:-1|[0-9]+)\s+"
    r"([0-9a-fA-F]+):([0-9a-fA-F]+):([0-9]+)\s+0\s+EOF"
)
_LOCK_NAMES = ("gpu.lock", "npu.lock", "experiment-gpu.lock", "experiment-npu.lock")
_MAX_MEMBERS = 64
_MAX_FDS = 1024


@dataclass(frozen=True)
class RocpProcess:
    host_pid: int
    start: str
    trace_pid: int
    anchor_pid: int
    anchor_start: str
    anchor_executable: str
    anchor_executable_identity: tuple[int, int]
    uid: int
    pid_namespace: str
    time_namespace: str
    cgroup: str
    executable: str
    executable_identity: tuple[int, int]
    members: tuple[tuple[int, str], ...]


def _read_proc(path):
    with path.open(encoding="utf-8") as stream:
        contents = stream.read(16385)
    if len(contents) > 16384:
        raise ValueError(f"Oversized proc entry {path.name}")
    return contents


def _namespace(value, kind):
    if not isinstance(value, str) or not re.fullmatch(rf"{kind}:\[[1-9][0-9]{{0,19}}\]", value):
        raise ValueError(f"Invalid proc {kind} namespace")
    return value


def _inode(info):
    return info.st_dev, info.st_ino


def _process_stat(process, pid):
    header, separator, tail = _read_proc(process / "stat").rpartition(")")
    fields = tail.split()
    if (not separator or not header.startswith(f"{pid} (") or len(fields) < 20
            or fields[0] not in {"R", "S", "D", "T", "t", "I", "W", "P"}
            or not _START.fullmatch(fields[19]) or not fields[1].isdecimal()):
        raise ValueError("Invalid or inactive profiler proc stat")
    return fields[19], int(fields[1])


def _owned_process(process, pid, expected_uid):
    info = process.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != expected_uid:
        raise ValueError("Unexpected owner of profiler process directory")
    identity = _process_stat(process, pid)
    wanted = {"Pid", "Tgid", "PPid", "Uid", "NSpid"}
    fields = {}
    for line in _read_proc(process / "status").splitlines():
        key, separator, value = line.partition(":")
        if separator and key in wanted:
            if key in fields:
                raise ValueError("Duplicate profiler proc status field")
            fields[key] = value.split()
    if (fields.get("Pid") != [str(pid)] or fields.get("Tgid") != [str(pid)]
            or fields.get("PPid") != [str(identity[1])]
            or fields.get("Uid") != [str(expected_uid)] * 4):
        raise ValueError("Unexpected profiler proc status ownership")
    nspids = fields.get("NSpid", [])
    if not nspids or nspids[0] != str(pid) or any(not _PID.fullmatch(value) for value in nspids):
        raise ValueError("Invalid profiler proc namespace PID")
    return identity, tuple(map(int, nspids))


def _contained_process(proc_root, pid, start, uid, pid_namespace, time_namespace, cgroup):
    process = proc_root / str(pid)
    (observed_start, parent), nspids = _owned_process(process, pid, uid)
    if observed_start != start:
        raise ValueError("Profiler process start time changed")
    if (os.readlink(process / "ns/pid") != pid_namespace
            or os.readlink(process / "ns/time") != time_namespace):
        raise ValueError("Profiler process namespace changed")
    if _read_proc(process / "cgroup").splitlines() != [f"0::{cgroup}"]:
        raise ValueError("Profiler process is outside its unified cgroup")
    executable = os.readlink(process / "exe")
    executable_info = (process / "exe").stat()
    if (not executable.startswith("/") or executable.endswith(" (deleted)")
            or not stat.S_ISREG(executable_info.st_mode) or not executable_info.st_mode & 0o111):
        raise ValueError("Invalid profiler process executable")
    return parent, nspids, executable, _inode(executable_info)


def attest_rocp_process(
    members,
    *,
    anchor_pid: int,
    pid_namespace: str,
    time_namespace: str,
    cgroup: str,
    previous: RocpProcess | None = None,
    expected_uid: int | None = None,
    proc_root: Path = Path("/proc"),
) -> RocpProcess:
    """Resolve the Gufo CSV PID from an independently attested container cgroup.

    The caller snapshots cgroup membership around this check, supplies the
    container's PID namespace and the host time namespace, and retains the
    returned receipt to check the same invocation before shutdown.
    """
    uid = os.getuid() if expected_uid is None else expected_uid
    if type(uid) is not int or uid < 0:
        raise ValueError("Invalid profiler process owner UID")
    _namespace(pid_namespace, "pid")
    _namespace(time_namespace, "time")
    group = Path(cgroup)
    if (not group.is_absolute() or cgroup == "/" or group.as_posix() != cgroup
            or ".." in group.parts or "//" in cgroup or "\n" in cgroup):
        raise ValueError("Invalid profiler cgroup")
    if (not 2 <= len(members) <= _MAX_MEMBERS or type(anchor_pid) is not int or anchor_pid not in members
            or any(type(pid) is not int or not _PID.fullmatch(str(pid))
                   or not isinstance(start, str) or not _START.fullmatch(start)
                   for pid, start in members.items())):
        raise ValueError("Invalid independently attested profiler process membership")
    identities = tuple(sorted(members.items()))

    def snapshot():
        return {pid: _contained_process(proc_root, pid, start, uid, pid_namespace, time_namespace, cgroup)
                for pid, start in identities}

    observed = snapshot()
    if observed != snapshot():
        raise ValueError("Profiler cgroup process identity changed during observation")
    _, anchor_nspids, anchor_exe, anchor_identity = observed[anchor_pid]
    if (len(anchor_nspids) < 2 or anchor_nspids[-1] != 1
            or Path(anchor_exe).name not in {"podman-init", "catatonit"}):
        raise ValueError("Profiler container anchor is not Podman init")
    inner_pids = {item[1][-1] for item in observed.values()}
    if (len(inner_pids) != len(observed)
            or any(len(item[1]) != len(anchor_nspids) for item in observed.values())):
        raise ValueError("Profiler namespace PID collision or inconsistency")

    engines = [pid for pid, item in observed.items() if Path(item[2]).name == ".gufo-wrapped"]
    if len(engines) != 1:
        raise ValueError("Expected one exact Gufo engine executable in the managed container")
    host_pid, = engines
    parent, leaf, executable, executable_identity = observed[host_pid]
    ancestor = parent
    for _ in observed:
        if ancestor == anchor_pid:
            break
        if ancestor not in observed:
            raise ValueError("Gufo profiler process is outside the Podman init ancestry")
        ancestor = observed[ancestor][0]
    else:
        raise ValueError("Gufo profiler process ancestry contains a cycle")
    if leaf[-1] <= 1:
        raise ValueError("Invalid Gufo profiler trace PID")
    current = RocpProcess(
        host_pid, members[host_pid], leaf[-1], anchor_pid, members[anchor_pid], anchor_exe, anchor_identity, uid,
        pid_namespace, time_namespace, cgroup, executable, executable_identity, identities,
    )
    if previous is not None and current != previous:
        raise ValueError("Profiler process receipt changed before shutdown")
    return current


def _guard_inode(path, uid):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise ValueError(f"Unsafe profiler guard file {path.name}")
    return _inode(info)


def _guard_directory(path, uid, *, exact_trace=False):
    info = path.lstat()
    if (not path.is_absolute() or path.resolve(strict=True) != path or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != uid or info.st_mode & 0o077):
        raise ValueError("Unsafe profiler guard directory")
    if exact_trace and (stat.S_IMODE(info.st_mode) != 0o700 or set(os.listdir(path)) != {".owner"}):
        raise ValueError("Profiler trace directory must contain only the host guard marker")
    return _inode(info)


def _has_flock(process, fd, identity):
    target = process / "fd" / fd
    if _inode(target.stat()) != identity:
        return False
    device, inode = identity
    expected = os.major(device), os.minor(device), inode
    for line in _read_proc(process / "fdinfo" / fd).splitlines():
        record = _FLOCK.fullmatch(line)
        if record:
            major, minor, locked_inode = record.groups()
            if (int(major, 16), int(minor, 16), int(locked_inode)) == expected:
                return _inode(target.stat()) == identity
    return False


def verify_rocp_guard(guard: str, trace_dir: Path, *, proc_root: Path = Path("/proc"),
                      state_dir: Path | None = None) -> None:
    """Verify a live owner marker and all four inherited HOS exclusive leases."""
    parsed = _GUARD.fullmatch(guard) if isinstance(guard, str) else None
    if parsed is None:
        raise ValueError("Invalid profiler guard owner receipt")
    pid_text, start, marker_fd = parsed.groups()
    pid, uid = int(pid_text), os.getuid()
    trace_dir = Path(trace_dir)
    if any(ord(char) < 32 or ord(char) == 127 or char == ":" for char in str(trace_dir)):
        raise ValueError("Invalid profiler trace directory characters")
    state_dir = (Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")) / "hos"
                 if state_dir is None else Path(state_dir))
    process = proc_root / pid_text
    trace_inode = _guard_directory(trace_dir, uid, exact_trace=True)
    state_inode = _guard_directory(state_dir, uid)
    marker = trace_dir / ".owner"
    marker_inode = _guard_inode(marker, uid)
    owner_fd = process / "fd" / marker_fd
    owner, _ = _owned_process(process, pid, uid)
    if owner[0] != start or _inode(owner_fd.stat()) != marker_inode:
        raise ValueError("Profiler guard owner process or open marker mismatch")

    leases = {name: _guard_inode(state_dir / name, uid) for name in _LOCK_NAMES}
    remaining = set(leases.values())
    if len(remaining) != len(_LOCK_NAMES) or marker_inode in remaining:
        raise ValueError("Profiler guard lock files must have distinct identities")
    verified = {}
    with os.scandir(process / "fd") as listing:
        for index, entry in enumerate(listing):
            if index >= _MAX_FDS:
                raise ValueError("Too many descriptors to attest profiler guard")
            try:
                identity = _inode(entry.stat())
                if identity in remaining and _has_flock(process, entry.name, identity):
                    verified[identity] = entry.name
                    remaining.remove(identity)
            except FileNotFoundError:
                continue  # An unrelated descriptor may close during enumeration.
    if remaining:
        raise ValueError("Profiler guard requires all four exclusive HOS write FLOCKs")
    if (any(not _has_flock(process, fd, identity) for identity, fd in verified.items())
            or any(_guard_inode(state_dir / name, uid) != identity for name, identity in leases.items())
            or _guard_inode(marker, uid) != marker_inode or _inode(owner_fd.stat()) != marker_inode
            or _guard_directory(trace_dir, uid, exact_trace=True) != trace_inode
            or _guard_directory(state_dir, uid) != state_inode
            or _owned_process(process, pid, uid)[0] != owner):
        raise ValueError("Profiler guard ownership changed during validation")


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "check-guard":
        sys.exit("usage: hos_rocp_session.py check-guard PID:START:FD TRACE_DIR")
    try:
        verify_rocp_guard(sys.argv[2], Path(sys.argv[3]))
    except (OSError, ValueError) as exc:
        sys.exit(f"Profiler launch guard refused: {exc}")
