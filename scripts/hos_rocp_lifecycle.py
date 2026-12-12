"""Own one guarded, leased systemd Gufo profiler invocation."""

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import time


_HERE = Path(__file__).resolve().parent
_PROFILER_DIGEST = "sha256:1e28365e3d4ad9b763670f7fb7206aeb8fc05d0efe47f53355b1ba7c13a3e777"
_TRACE_FLAG = "io.hos.overlap-profile"
_PCI = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[01][0-9a-f]\.[0-7]")
_RENDER = Path("/dev/dri/renderD128")


def _podman(*args, timeout=5, check=True):
    return subprocess.run(
        ["/usr/bin/podman", "--remote=false", *args], capture_output=True, text=True, timeout=timeout, check=check,
    )


def _device_receipt():
    device = _RENDER.stat()
    if not stat.S_ISCHR(device.st_mode) or os.minor(device.st_rdev) != 128:
        raise RuntimeError("Unexpected Gufo profiler render device")
    char_path = Path(f"/sys/dev/char/{os.major(device.st_rdev)}:{os.minor(device.st_rdev)}")
    pci = (char_path / "device").resolve(strict=True)
    if not _PCI.fullmatch(pci.name) or (pci / "vendor").read_text().strip() != "0x1002":
        raise RuntimeError("Cannot identify the Gufo profiler AMD PCI device")
    identity = pci.stat()
    return pci.name, 128, (device.st_rdev, identity.st_dev, identity.st_ino)


def _owned_file(info, *, private=False):
    return (
        stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
        and not info.st_mode & (0o077 if private else 0o022)
    )


def _metadata(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class ProfilerOwner:
    """Active systemd, Podman, process, and device identity."""

    service: tuple
    container: tuple
    members: tuple
    process: object
    pci_address: str
    render_minor: int


class GufoProfiler:
    """Verify active Gufo and retain only completed, attributed trace results."""

    def __init__(self, hos, trace_dir):
        self._hos = hos
        self._trace_dir = trace_dir
        self._output = trace_dir / "output"
        self._attest = runpy.run_path(str(_HERE / "hos_rocp_session.py"))["attest_rocp_process"]
        self._reader = runpy.run_path(str(_HERE / "hos_rocp_activity.py"))["read_rocp_activity"]
        self._device = _device_receipt()
        self._namespace = os.readlink("/proc/self/ns/time")
        self._launched = None
        self._cid = None
        self._owner = None
        self._trace_identity = None

    @property
    def owner(self):
        if self._owner is None:
            raise RuntimeError("No active Gufo profiler owner receipt")
        return self._owner

    def _read_cid(self):
        path = self._trace_dir / "cid"
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            if self._cid is not None:
                raise RuntimeError("The Gufo profiler CID receipt disappeared")
            return None
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            payload = stream.read(66)
            if (not _owned_file(info) or min(info.st_mtime_ns, info.st_ctime_ns) < self._launched
                    or not re.fullmatch(rb"[0-9a-f]{64}\n?", payload)
                    or _metadata(path.lstat()) != _metadata(info)):
                raise RuntimeError("Unverifiable Gufo profiler CID receipt")
        cid = payload.rstrip(b"\n").decode("ascii")
        if self._cid is not None and cid != self._cid:
            raise RuntimeError("The Gufo profiler CID receipt changed")
        return cid

    def _inspect(self, cid):
        response = _podman("container", "inspect", cid)
        records = json.loads(response.stdout)
        if not isinstance(records, list) or len(records) != 1:
            raise RuntimeError("Unverifiable Gufo profiler container inspection")
        record = records[0]
        config, state = record["Config"], record["State"]
        trace_mounts = [mount for mount in record["Mounts"] if mount["Destination"] == "/trace"]
        if (record["Id"] != cid or record["Name"] != "hos-gufo"
                or record["ImageDigest"] != _PROFILER_DIGEST
                or config["Labels"].get(_TRACE_FLAG) != "1" or config["Hostname"] != cid[:12]
                or len(trace_mounts) != 1 or trace_mounts[0]["Type"] != "bind"
                or trace_mounts[0]["Source"] != str(self._output)
                or type(state["Running"]) is not bool or type(state["Pid"]) is not int):
            raise RuntimeError("The container is outside the guarded Gufo profiler scope")
        return state

    def _snapshot(self, cid, *, previous=None):
        hos = self._hos
        require_leases = hos["require_exclusive_experiment_fds"]
        require_leases("Gufo profiler")
        service = hos["overlap_systemd_invocation"]("gpu")
        container = hos["overlap_gpu_container"](service[3])
        seen_cid, anchor, start, group = container
        state = self._inspect(cid)
        if seen_cid != cid or not state["Running"] or state["Pid"] != anchor:
            raise RuntimeError("Managed Gufo container does not match the profiler CID")
        members = hos["overlap_scope_pids"](group, anchor, start)
        process = self._attest(
            members, anchor_pid=anchor, pid_namespace=os.readlink(f"/proc/{anchor}/ns/pid"),
            time_namespace=self._namespace, cgroup=group, previous=previous and previous.process,
        )
        if (hos["overlap_scope_pids"](group, anchor, start) != members
                or hos["overlap_gpu_container"](service[3]) != container
                or hos["overlap_systemd_invocation"]("gpu") != service
                or _device_receipt() != self._device):
            raise RuntimeError("Gufo profiler ownership changed during observation")
        return ProfilerOwner(service, container, tuple(sorted(members.items())), process, *self._device[:2])

    def verify(self):
        """Return the unchanged live owner receipt or raise."""
        owner = self.owner
        if self._snapshot(self._read_cid(), previous=owner) != owner:
            raise RuntimeError("Gufo profiler ownership changed")
        return owner

    def _confirm_owned_anchor(self, cid, state):
        """Check startup or interrupted Gufo still belongs to this invocation."""
        hos = self._hos
        service = hos["overlap_systemd_invocation"]("gpu")
        observed = hos["overlap_gpu_container"](service[3])
        if observed[:2] != (cid, state["Pid"]):
            raise RuntimeError("Gufo profiler cleanup encountered another container")
        if self._owner is not None:
            if service != self._owner.service or observed != self._owner.container:
                raise RuntimeError("The managed Gufo invocation changed before cleanup")
        else:
            main, start = service[1:3]
            command = Path(f"/proc/{main}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
            cidfile = os.fsencode(self._trace_dir / "cid")
            if (command[:2] != [b"/usr/bin/podman", b"run"]
                    or not any(command[i:i + 2] == [b"--cidfile", cidfile] for i in range(len(command) - 1))
                    or hos["proc_start"](main) != start):
                raise RuntimeError("Cannot prove ownership of Gufo profiler startup")

    def _assert_released(self):
        deadline = time.monotonic() + 5
        while True:
            try:
                self._hos["assert_off"]("gpu")
                return
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)

    def _shutdown(self):
        """Release only the owned container, retaining any qualification error."""
        self._hos["require_exclusive_experiment_fds"]("Gufo profiler cleanup")
        qualification_error = None
        try:
            cid = self._read_cid()
        except (OSError, RuntimeError) as error:
            if self._cid is None:
                raise
            cid, qualification_error = self._cid, error
        if cid is None:
            self._assert_released()
            return RuntimeError("Gufo profiler startup produced no CID receipt")
        state = self._inspect(cid)
        if state["Running"]:
            self._confirm_owned_anchor(cid, state)
            if qualification_error is None:
                try:
                    self.verify()
                    _podman("kill", "--signal", "TERM", cid)
                    result = _podman("wait", cid, timeout=12)
                    state = self._inspect(cid)
                    if result.stdout.strip() != "143" or state["Running"] or state.get("ExitCode") != 143:
                        raise RuntimeError("Gufo profiler did not exit with SIGTERM status 143")
                except BaseException as error:
                    qualification_error = error
            if qualification_error is not None:
                state = self._inspect(cid)
                if state["Running"]:
                    self._confirm_owned_anchor(cid, state)
                    _podman("stop", "-t", "3", cid, timeout=10)
                    state = self._inspect(cid)
                if state["Running"]:
                    raise RuntimeError("Owned Gufo profiler container did not stop")
        elif qualification_error is None:
            qualification_error = RuntimeError("Gufo profiler exited before its attributed SIGTERM")
        _podman("rm", cid)
        if _podman("container", "exists", cid, check=False).returncode != 1:
            raise RuntimeError("Removal of the owned Gufo profiler container is unverified")
        self._assert_released()
        return qualification_error

    def _trace_files(self):
        owner = self.owner
        pid = owner.process.trace_pid
        folder = self._output / owner.container[0][:12]
        if folder.resolve(strict=True) != folder:
            raise RuntimeError("Gufo profiler produced an unsafe trace directory")
        files = [folder / f"{pid}_{kind}.csv" for kind in ("agent_info", "kernel_trace")]
        identities = []
        for path in files:
            info = path.lstat()
            if (not _owned_file(info) or not info.st_size
                    or min(info.st_mtime_ns, info.st_ctime_ns) < self._launched):
                raise RuntimeError("Gufo profiler produced an unsafe or stale trace")
            identities.append(_metadata(info))
        return tuple(identities)

    def dispatches(self, offset_ns, uncertainty_ns):
        """Read only the still-identical trace left by a graceful shutdown."""
        if self._trace_identity is None or self._trace_files() != self._trace_identity:
            raise RuntimeError("No verified, unchanged Gufo profiler trace is available")
        owner = self.owner
        dispatches = self._reader(
            self._output, trace_subdir=owner.container[0][:12], trace_pid=owner.process.trace_pid,
            pci_address=owner.pci_address, render_minor=owner.render_minor, created_after_ns=self._launched,
            clock_offset_ns=offset_ns, clock_uncertainty_ns=uncertainty_ns,
        )
        if self._trace_files() != self._trace_identity:
            raise RuntimeError("The Gufo profiler trace changed during replay")
        return dispatches


def _failure(primary, error, cleanup=None):
    if cleanup is not None:
        cleanup["errors"].append({"backend": "gpu", "error": repr(error)})
    if primary is not None:
        primary.add_note(f"Gufo profiler shutdown: {error!r}")
        return primary
    return error


@contextmanager
def managed_gufo(hos, trace_dir, *, start, gpu_model, cleanup=None):
    """Run a managed profiler session with leases held by the validator."""
    hos["require_exclusive_experiment_fds"]("Gufo profiler")
    trace_dir = Path(trace_dir)
    info = trace_dir.lstat()
    if (trace_dir.resolve(strict=True) != trace_dir or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700 or any(trace_dir.iterdir())):
        raise RuntimeError("Gufo profiling requires an empty, private, owned trace directory")
    instance = GufoProfiler(hos, trace_dir)
    unit_operations = runpy.run_path(str(_HERE / "hos_rocp_unit.py"))
    override = unit_operations["profiler_unit"]
    primary = None
    entered = False
    with (trace_dir / ".owner").open("x", encoding="utf-8") as marker:
        os.fchmod(marker.fileno(), 0o600)
        pid = os.getpid()
        guard = f"{pid}:{hos['proc_start'](pid)}:{marker.fileno()}"
        try:
            with override(trace_dir, guard, ctl=hos["ctl"], assert_off=hos["assert_off"]):
                entered = True
                try:
                    instance._launched = time.time_ns()
                    start("gpu", gpu_model)
                    instance._cid = instance._read_cid()
                    if instance._cid is None:
                        raise RuntimeError("Managed Gufo started without an owned profiler CID")
                    instance._owner = instance._snapshot(instance._cid)
                    yield instance
                except BaseException as error:
                    primary = error
                try:
                    qualification_error = instance._shutdown()
                except BaseException as error:
                    primary = _failure(primary, error, cleanup)
                else:
                    if qualification_error is not None:
                        primary = _failure(primary, qualification_error)
                    if primary is None:
                        try:
                            instance._trace_identity = instance._trace_files()
                        except BaseException as error:
                            primary = error
        except BaseException as error:
            # The unit helper rolls back preflight refusals. An error after
            # entering its context can signal failed release of its override.
            lost_override = isinstance(error, unit_operations["ProfilerUnitCleanupError"])
            primary = _failure(primary, error, cleanup if entered or lost_override else None)
    if primary is not None:
        instance._trace_identity = None
        raise primary.with_traceback(primary.__traceback__)
