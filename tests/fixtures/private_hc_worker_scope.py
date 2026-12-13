#!/usr/bin/env python3
"""Read-only destination-local identity and memory witness for the private SSH worker."""

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


CGROUP_ROOT = Path("/sys/fs/cgroup")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
UNIT_PROPERTIES = "Id,LoadState,ActiveState,Transient,Delegate,KillMode,ControlGroup,InvocationID"
TERMINAL_FIELDS = ("address", "pid", "cwd", "labels", "argv", "name", "parent")


def require(condition):
    if not condition:
        raise ValueError("private scope identity was not verified")


def boot_id():
    value = BOOT_ID.read_text().strip()
    require(re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", value))
    return value


def manager(unit):
    require(re.fullmatch(r"hos-private-worker-[a-f0-9]{32}\.scope", unit))
    runtime = f"/run/user/{os.getuid()}"
    env = dict(os.environ, XDG_RUNTIME_DIR=runtime, DBUS_SESSION_BUS_ADDRESS=f"unix:path={runtime}/bus")
    result = subprocess.run(
        ["/usr/bin/systemctl", "--user", "show", f"--property={UNIT_PROPERTIES}", "--", unit],
        capture_output=True, text=True, timeout=4, env=env,
    )
    props = dict(line.split("=", 1) for line in result.stdout.splitlines())
    # systemctl may return 1 for an explicitly absent unit. Other errors must fail closed.
    require(result.returncode == 0 or (result.returncode == 1 and props.get("LoadState") == "not-found"))
    require(props.get("Id") == unit)
    return props


def process(pid, command):
    require(type(pid) is int and pid > 1)
    root = Path("/proc") / str(pid)
    fields = (root / "stat").read_text().rsplit(")", 1)[1].split()
    require(len(fields) > 19 and fields[0] not in {"Z", "X"} and fields[19].isdigit())
    groups = (root / "cgroup").read_text().splitlines()
    require(len(groups) == 1 and groups[0].startswith("0::/"))
    actual_command = (root / "cmdline").read_bytes()
    require(actual_command == b"".join(os.fsencode(value) + b"\0" for value in command))
    return fields[19], groups[0][3:]


def native(hc, *args):
    return json.loads(subprocess.check_output([hc, "--json", *args], timeout=4, stderr=subprocess.DEVNULL))


def read_at(fd, name, limit):
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    with os.fdopen(handle, "rb") as stream:
        data = stream.read(limit + 1)
    require(len(data) <= limit)
    return data


def identity(request):
    hc, terminal = request["hc"], request["terminal"]
    require(native(hc, "server", "status")["core"]["id"] == request["core"])
    row = native(hc, "get", terminal["address"])
    require({key: row.get(key) for key in TERMINAL_FIELDS} == terminal)
    require(boot_id() == request["boot_id"])
    pid = terminal["pid"]
    start, group = process(pid, request["command"])
    props = manager(request["unit"])
    location = Path(group)
    invocation = props.get("InvocationID", "")
    require(all(props.get(key) == value for key, value in {
        "LoadState": "loaded", "ActiveState": "active", "Transient": "yes", "Delegate": "no",
        "KillMode": "control-group", "ControlGroup": group,
    }.items()))
    require(re.fullmatch(r"[a-f0-9]{32}", invocation) and invocation != "0" * 32)
    require(location.is_absolute() and not group.startswith("//") and location.as_posix() == group
            and ".." not in location.parts and location.name == request["unit"])
    path = CGROUP_ROOT / location.relative_to("/")
    return path, start, invocation


def witness(request, binding=None):
    path, start, invocation = identity(request)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        before = os.fstat(fd)
        pid = request["terminal"]["pid"]
        members = {int(value) for value in read_at(fd, "cgroup.procs", 65536).split()}
        require(pid in members and (binding is not None or members == {pid}))
        blob = json.dumps([request, start, invocation, before.st_dev, before.st_ino],
                          sort_keys=True, separators=(",", ":")).encode()
        observed = hashlib.sha256(blob).hexdigest()
        result = {"binding": observed}
        if binding is not None:
            require(binding == observed)
            raw = read_at(fd, "memory.current", 24).strip()
            require(re.fullmatch(rb"[0-9]{1,20}", raw) and int(raw) > 0)
            result["memory_current_bytes"] = int(raw)
        require(identity(request) == (path, start, invocation))
        after = path.stat(follow_symlinks=False)
        require((before.st_dev, before.st_ino) == (after.st_dev, after.st_ino))
        require(pid in {int(value) for value in read_at(fd, "cgroup.procs", 65536).split()})
        return result
    finally:
        os.close(fd)


def main(mode, unit):
    if mode == "prepare":
        filesystem = subprocess.check_output(
            ["/usr/bin/stat", "-f", "--format=%T", str(CGROUP_ROOT)], text=True, timeout=4,
        ).strip()
        require(filesystem == "cgroup2fs" and manager(unit).get("LoadState") == "not-found")
        require(os.getuid() > 0)
        return {"boot_id": boot_id(), "uid": os.getuid()}
    if mode == "unloaded":
        require(manager(unit).get("LoadState") == "not-found")
        return {"unloaded": True}
    request = json.load(sys.stdin)
    require(request["unit"] == unit)
    if mode == "pin":
        return witness(request)
    if mode == "sample":
        return witness(request, binding=request.pop("binding"))
    raise ValueError("unknown private scope witness operation")


if __name__ == "__main__":
    try:
        print(json.dumps(main(*sys.argv[1:])))
    except (OSError, ValueError, KeyError, TypeError, IndexError, subprocess.SubprocessError):
        print("private scope witness refused", file=sys.stderr)
        sys.exit(1)
