#!/usr/bin/env python3
"""Witness one private Linux user scope outliving a synthetic candidate process."""

import argparse
from contextlib import ExitStack
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid


CGROUP_ROOT = Path("/sys/fs/cgroup")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
SCOPE_NAME = re.compile(r"hos-holder-witness-[a-f0-9]{32}\.scope")
PROPERTIES = ("Id", "LoadState", "ActiveState", "Transient", "ControlGroup", "InvocationID", "Delegate", "KillMode")


def require(condition, message):
    if not condition:
        raise ValueError(message)


class ScopePopulated(ValueError):
    pass


def require_empty(events):
    values = [line.split()[1:] for line in events.splitlines() if line.split()[:1] == ["populated"]]
    require(values in ([["0"]], [["1"]]), "cgroup has no unique kernel population receipt")
    if values == [["1"]]:
        raise ScopePopulated("the anchored scope still has a live process")


def scope_path(properties, unit):
    group = properties.get("ControlGroup", "")
    path = PurePosixPath(group)
    require(SCOPE_NAME.fullmatch(unit) is not None and properties.get("Id") == unit
            and properties.get("LoadState") == "loaded" and properties.get("ActiveState") == "active"
            and properties.get("Transient") == "yes" and properties.get("Delegate") == "no"
            and properties.get("KillMode") == "control-group"
            and re.fullmatch(r"[a-f0-9]{32}", properties.get("InvocationID", ""))
            and properties["InvocationID"] != "0" * 32
            and path.is_absolute() and not group.startswith("//") and path.as_posix() == group and ".." not in path.parts and path.name == unit,
            "systemd did not report the exact private active, nondelegated scope")
    return CGROUP_ROOT / path.relative_to("/")


def control(env, *args):
    return subprocess.check_output(["/usr/bin/systemctl", "--user", *args], env=env, text=True, timeout=8)


def show(env, unit):
    result = control(env, "show", "--property=" + ",".join(PROPERTIES), "--", unit)
    return dict(line.split("=", 1) for line in result.splitlines())


@dataclass(frozen=True)
class Scope:
    unit: str
    invocation: str
    control_group: str
    device: int
    inode: int
    boot_id: str

    @classmethod
    def from_active(cls, env, unit):
        properties = show(env, unit)
        location = scope_path(properties, unit)
        info = location.stat(follow_symlinks=False)
        require(stat.S_ISDIR(info.st_mode), "scope is not an actual cgroup directory")
        return cls(unit, properties["InvocationID"], properties["ControlGroup"],
                   info.st_dev, info.st_ino, BOOT_ID.read_text().strip())

    @property
    def path(self):
        return CGROUP_ROOT / PurePosixPath(self.control_group).relative_to("/")

    def check_fd(self, fd):
        info = os.fstat(fd)
        require((info.st_dev, info.st_ino) == (self.device, self.inode), "scope cgroup identity changed")


def cgroup_text(fd, name):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), "r") as stream:
        return stream.read()


def cgroup_members(fd):
    return {int(value) for value in cgroup_text(fd, "cgroup.procs").split()}


def proc_identity(pid):
    root = Path("/proc") / str(pid)
    parts = (root / "stat").read_text().rsplit(")", 1)[1].split()
    membership = (root / "cgroup").read_text().splitlines()
    require(len(membership) == 1 and membership[0].startswith("0::/"), "not a unified cgroup membership")
    return {"pid": pid, "parent": int(parts[1]), "session": int(parts[3]), "start": int(parts[19]),
            "cgroup": membership[0][3:]}


def wait_for(check, message, seconds=4):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(.025)
    raise ValueError(message)


def exited(pidfd):
    poll = select.poll()
    poll.register(pidfd, select.POLLIN)
    ready = poll.poll(0)
    require(not any(flags & (select.POLLERR | select.POLLNVAL) for _, flags in ready), "invalid pinned process descriptor")
    return any(flags & (select.POLLIN | select.POLLHUP) for _, flags in ready)


def pin_process(stack, pid, scope):
    require(type(pid) is int and pid > 1, "invalid private process PID")
    before = proc_identity(pid)
    descriptor = os.pidfd_open(pid)
    stack.callback(os.close, descriptor)
    require(not exited(descriptor) and proc_identity(pid) == before and before["cgroup"] == scope.control_group,
            "process changed or was never in the anchored scope")
    return before, descriptor


def write_record(path, value):
    staged = path.with_suffix(".tmp")
    staged.write_text(json.dumps(value))
    staged.replace(path)


def internal(role, root):
    if role == "detached":
        os.environ.clear()

        def stopped(number, _frame):
            write_record(root / "stop.json", {"pid": os.getpid(), "signal": number})
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, stopped)
        write_record(root / "child.json", {"pid": os.getpid(), "session": os.getsid(0), "empty_environment": not os.environ})
        time.sleep(20)
        return 2
    child = subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--inside", "detached", str(root)],
                             env={}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    write_record(root / "candidate.json", {"pid": os.getpid(), "child": child.pid})
    wait_for((root / "release-parent").exists, "private witness did not release its candidate", seconds=18)
    return 0


def stop_exact(env, scope):
    require(Scope.from_active(env, scope.unit) == scope, "refusing to stop a replaced scope")
    control(env, "stop", "--job-mode=fail", "--", scope.unit)


def cleanup_evidence(env, scope, fd):
    require(BOOT_ID.read_text().strip() == scope.boot_id, "host boot changed during cleanup")
    try:
        current = scope.path.stat(follow_symlinks=False)
    except FileNotFoundError:
        properties = show(env, scope.unit)
        if properties.get("LoadState") == "not-found" and properties.get("ActiveState") == "inactive":
            return "exact_scope_unloaded_after_stop"
    else:
        require((current.st_dev, current.st_ino) == (scope.device, scope.inode), "scope was replaced during cleanup")
        scope.check_fd(fd)
        try:
            require_empty(cgroup_text(fd, "cgroup.events"))
        except ScopePopulated:
            return None
        properties = show(env, scope.unit)
        if properties.get("InvocationID") == scope.invocation and properties.get("ActiveState") in {"inactive", "failed"}:
            return "original_scope_recursive_population_zero"
    return None


def witness():
    require(sys.platform == "linux" and hasattr(os, "pidfd_open"), "Linux pidfds are required")
    fs = subprocess.check_output(["/usr/bin/stat", "--file-system", "--format=%T", str(CGROUP_ROOT)], text=True, timeout=2)
    require(fs.strip() == "cgroup2fs" and (CGROUP_ROOT / "cgroup.controllers").is_file(), "requires the host cgroup v2 mount")
    runtime = Path("/run/user") / str(os.getuid())
    bus = (runtime / "bus").stat(follow_symlinks=False)
    require(stat.S_ISSOCK(bus.st_mode) and bus.st_uid == os.getuid(), "requires the current user's local systemd bus")
    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "XDG_RUNTIME_DIR": str(runtime),
           "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime / 'bus'}"}
    unit = f"hos-holder-witness-{uuid.uuid4().hex}.scope"
    require(show(env, unit).get("LoadState") == "not-found", "generated scope name is already in use")
    with tempfile.TemporaryDirectory(prefix="hos-holder-cgroup-") as temp, ExitStack() as stack:
        root = Path(temp)
        env["HOME"] = temp
        candidate = subprocess.Popen(["/usr/bin/systemd-run", "--user", "--scope", "--quiet", "--unit=" + unit,
                                      "--property=Delegate=no", "--property=KillMode=control-group", "--property=TimeoutStopSec=5s",
                                      "--", sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--inside", "candidate", temp],
                                     env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        scope, stopped = None, False
        def started():
            if candidate.poll() is not None:
                _, error = candidate.communicate()
                raise ValueError(f"private candidate exited before enrollment: {error.decode(errors='replace')[:300]}")
            return (root / "candidate.json").is_file() and (root / "child.json").is_file()

        try:
            wait_for(started, "private scope and its detached child did not start")
            ready = json.loads((root / "candidate.json").read_text())
            child_ready = json.loads((root / "child.json").read_text())
            scope = Scope.from_active(env, unit)
            fd = os.open(scope.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            scope.check_fd(fd)
            candidate_info, candidate_fd = pin_process(stack, ready["pid"], scope)
            child_info, child_fd = pin_process(stack, ready["child"], scope)
            child_pid = child_info["pid"]
            require(child_pid != candidate_info["pid"] and child_info["parent"] == candidate_info["pid"]
                    and child_info["session"] == child_pid and child_info["session"] != candidate_info["session"]
                    and child_ready == {"pid": child_pid, "session": child_pid, "empty_environment": True}
                    and (Path("/proc") / str(child_pid) / "environ").read_bytes() == b"",
                    "child did not detach with an empty environment")
            require(cgroup_members(fd) == {candidate_info["pid"], child_pid}, "scope has unexpected initial members")
            write_record(root / "anchor.json", {"scope": asdict(scope), "candidate": candidate_info, "child": child_info})
            attribution = (root / "anchor.json").read_bytes()
            (root / "release-parent").touch()
            wait_for(lambda: exited(candidate_fd), "the exact candidate did not exit")
            require(candidate.wait(timeout=4) == 0, "candidate failed instead of leaving its child")
            still_running = proc_identity(child_pid)
            require(not exited(child_fd) and still_running == {**child_info, "parent": still_running["parent"]}
                    and still_running["parent"] != candidate_info["pid"] and Scope.from_active(env, unit) == scope
                    and cgroup_members(fd) == {child_pid}, "detached child did not remain alone in the original scope")
            try:
                require_empty(cgroup_text(fd, "cgroup.events"))
            except ScopePopulated:
                pass
            else:
                raise ValueError("unsafe release was accepted while the detached child was live")
            stop_exact(env, scope)
            stopped = True
            wait_for(lambda: exited(child_fd), "controlled scope stop did not retire the exact child")
            require(json.loads((root / "stop.json").read_text()) == {"pid": child_pid, "signal": signal.SIGTERM},
                    "the exact child did not record the scope stop signal")
            cleanup = wait_for(lambda: cleanup_evidence(env, scope, fd), "cannot verify cleanup of the anchored scope")
            require((root / "anchor.json").read_bytes() == attribution, "the process or scope attribution changed")
            return {"scope": asdict(scope), "candidate": candidate_info, "detached_child": child_info,
                    "candidate_exit_code": 0, "child_environment_empty": True, "release_refused_while_populated": True,
                    "exact_child_received_stop_and_exited": True, "cleanup_evidence": cleanup}
        finally:
            (root / "release-parent").touch(exist_ok=True)
            if scope is not None and not stopped and show(env, unit).get("ActiveState") == "active":
                stop_exact(env, scope)
            candidate.communicate(timeout=20)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inside", nargs=2, metavar=("ROLE", "DIRECTORY"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.inside:
        role, directory = args.inside
        require(role in {"candidate", "detached"}, "invalid private witness role")
        return internal(role, Path(directory))
    try:
        print(json.dumps(witness(), indent=2))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"private holder cgroup witness: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
