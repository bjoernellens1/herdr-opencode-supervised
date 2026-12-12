"""Verify ROCprofiler CSV GPU dispatch evidence from an attested invocation."""

import csv
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

_PCI_ADDRESS = re.compile(r"([0-9a-f]{4}):([0-9a-f]{2}):([01][0-9a-f])\.([0-7])")
_SUBDIRECTORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_DECIMAL = re.compile(r"[0-9]{1,20}")
_MAX_NS = (1 << 63) - 1
_MAX_UINT64 = (1 << 64) - 1
_MAX_LINE = 64 * 1024
_MAX_AGENT_BYTES = 1024 * 1024
_MAX_DISPATCH_BYTES = 1024 * 1024 * 1024
_MAX_DISPATCHES = 2_000_000
_AGENT_FIELDS = (
    "Node_Id", "Logical_Node_Id", "Agent_Type", "Vendor_Id", "Domain", "Location_Id", "Drm_Render_Minor",
)
_DISPATCH_FIELDS = (
    "Kind", "Agent_Id", "Queue_Id", "Dispatch_Id", "Start_Timestamp", "End_Timestamp",
)


def _uint(value, field, maximum=_MAX_UINT64):
    if not _DECIMAL.fullmatch(value) or (number := int(value)) > maximum:
        raise ValueError(f"Invalid ROCprofiler {field}")
    return number


def _metadata_int(value, field, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Invalid ROCprofiler {field}")


def _identity(info):
    return (
        info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
        info.st_size, info.st_mtime_ns, info.st_ctime_ns,
    )


@contextmanager
def _directory(path, *, parent=None, private=False):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        before = os.fstat(fd)
        if before.st_uid != os.getuid() or before.st_mode & (0o077 if private else 0o022):
            raise ValueError("ROCprofiler output directory has unsafe ownership or permissions")
        yield fd
        if _identity(os.stat(path, dir_fd=parent, follow_symlinks=False)) != _identity(before):
            raise ValueError("ROCprofiler output directory changed while reading")
    finally:
        os.close(fd)


def _lines(stream, max_bytes):
    remaining = max_bytes
    while line := stream.readline(_MAX_LINE + 1):
        remaining -= len(line)
        if remaining < 0 or len(line) > _MAX_LINE or not line.endswith("\n") or "\0" in line:
            raise ValueError("Oversized or incomplete ROCprofiler CSV line")
        yield line


@contextmanager
def _csv_rows(directory, name, created_after_ns, max_bytes, fields):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=directory)
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.getuid()
                or before.st_nlink != 1 or before.st_mode & 0o022
                or not 0 < before.st_size <= max_bytes):
            raise ValueError(f"Unsafe or invalid ROCprofiler output {name}")
        if min(before.st_mtime_ns, before.st_ctime_ns) < created_after_ns:
            raise ValueError(f"Stale ROCprofiler output {name}")

        with os.fdopen(fd, closefd=False, encoding="utf-8", newline="") as stream:
            reader = csv.reader(_lines(stream, before.st_size), strict=True)
            try:
                header = next(reader, [])
                if len(header) != len(set(header)) or not set(fields).issubset(header):
                    raise ValueError(f"Unexpected ROCprofiler CSV header in {name}")
                indexes = tuple(header.index(field) for field in fields)

                def rows():
                    for row in reader:
                        if len(row) != len(header):
                            raise ValueError(f"Invalid ROCprofiler CSV row in {name}")
                        yield tuple(row[index] for index in indexes)

                yield rows()
            except csv.Error as exc:
                raise ValueError(f"Malformed ROCprofiler CSV in {name}") from exc

        if (_identity(os.fstat(fd)) != _identity(before)
                or _identity(os.stat(name, dir_fd=directory, follow_symlinks=False)) != _identity(before)):
            raise ValueError(f"ROCprofiler output changed while reading {name}")
    finally:
        os.close(fd)


def _select_gpu(rows, expected_domain, expected_location, expected_render_minor):
    nodes, logical_nodes, gpu_locations, gpu_minors = set(), set(), set(), set()
    selected = None
    for node_text, logical_text, agent_type, vendor_text, domain_text, location_text, minor_text in rows:
        node = _uint(node_text, "node ID")
        logical = _uint(logical_text, "logical node ID")
        if node in nodes or logical in logical_nodes or agent_type not in {"CPU", "GPU"}:
            raise ValueError("Invalid or duplicate ROCprofiler agent")
        nodes.add(node)
        logical_nodes.add(logical)
        if agent_type == "CPU":
            continue

        vendor = _uint(vendor_text, "vendor ID", 0xFFFF)
        domain = _uint(domain_text, "PCI domain", 0xFFFF)
        location = _uint(location_text, "PCI location", 0xFFFF)
        minor = _uint(minor_text, "render minor", (1 << 20) - 1)
        if (domain, location) in gpu_locations or minor in gpu_minors:
            raise ValueError("Duplicate ROCprofiler GPU identity")
        gpu_locations.add((domain, location))
        gpu_minors.add(minor)
        if vendor == 0x1002 and (domain, location, minor) == (
            expected_domain, expected_location, expected_render_minor,
        ):
            selected = f"Agent {logical}"
    if selected is None:
        raise ValueError("ROCprofiler agents do not match the expected AMD PCI device and render minor")
    return selected


def _dispatch_bounds(rows, expected_agent, offset_ns, uncertainty_ns):
    seen = set()
    dispatches = []
    for kind, agent, queue_text, dispatch_text, start_text, end_text in rows:
        if len(dispatches) >= _MAX_DISPATCHES:
            raise ValueError("ROCprofiler trace exceeds the dispatch record limit")
        if kind != "KERNEL_DISPATCH" or agent != expected_agent:
            raise ValueError("Unexpected ROCprofiler dispatch kind or GPU agent")
        queue = _uint(queue_text, "queue ID")
        dispatch = _uint(dispatch_text, "dispatch ID")
        if not queue or not dispatch or dispatch in seen:
            raise ValueError("Invalid or duplicate ROCprofiler dispatch identity")
        seen.add(dispatch)
        start = _uint(start_text, "dispatch start", _MAX_NS)
        end = _uint(end_text, "dispatch end", _MAX_NS)
        earliest = start + offset_ns - uncertainty_ns
        latest = end + offset_ns + uncertainty_ns
        if not (0 < start < end and 0 <= earliest < latest <= _MAX_NS):
            raise ValueError("Invalid ROCprofiler dispatch timestamp bounds")
        dispatches.append((earliest, latest))
    if not dispatches:
        raise ValueError("ROCprofiler trace contains no GPU dispatches")
    return sorted(dispatches)


def read_rocp_activity(
    trace_dir: Path,
    *,
    trace_subdir: str,
    trace_pid: int,
    pci_address: str,
    render_minor: int,
    created_after_ns: int,
    clock_offset_ns: int,
    clock_uncertainty_ns: int,
) -> list[tuple[int, int]]:
    """Return conservative host-monotonic (start, end) nanosecond pairs.

    The launcher supplies the attested private output directory, ROCprofiler
    relative agent indexing, namespace PID and a wall-clock bound captured
    before launch. The clock correction is added to the ROCprofiler timestamps
    and its nonnegative uncertainty expands both ends. The launcher verifies
    process ownership, flush and clock calibration independently.
    """
    _metadata_int(trace_pid, "namespace PID", 1, (1 << 31) - 1)
    _metadata_int(render_minor, "expected render minor", 128, (1 << 20) - 1)
    _metadata_int(created_after_ns, "creation bound", 1, _MAX_NS)
    _metadata_int(clock_offset_ns, "clock offset", -_MAX_NS, _MAX_NS)
    _metadata_int(clock_uncertainty_ns, "clock uncertainty", 0, _MAX_NS)
    if not isinstance(trace_subdir, str) or not _SUBDIRECTORY.fullmatch(trace_subdir):
        raise ValueError("Invalid ROCprofiler output subdirectory")
    pci = _PCI_ADDRESS.fullmatch(pci_address.lower()) if isinstance(pci_address, str) else None
    if pci is None:
        raise ValueError("Invalid expected ROCprofiler PCI address")
    domain, bus, device, function = (int(group, 16) for group in pci.groups())
    location = (bus << 8) | (device << 3) | function

    trace_dir = Path(trace_dir)
    if not trace_dir.is_absolute() or trace_dir.resolve(strict=True) != trace_dir:
        raise ValueError("ROCprofiler output directory must be an absolute path without symlinks")
    with _directory(trace_dir, private=True) as root:
        with _directory(trace_subdir, parent=root) as output:
            with _csv_rows(output, f"{trace_pid}_agent_info.csv", created_after_ns,
                           _MAX_AGENT_BYTES, _AGENT_FIELDS) as agents:
                agent = _select_gpu(agents, domain, location, render_minor)
            with _csv_rows(output, f"{trace_pid}_kernel_trace.csv", created_after_ns,
                           _MAX_DISPATCH_BYTES, _DISPATCH_FIELDS) as dispatches:
                return _dispatch_bounds(dispatches, agent, clock_offset_ns, clock_uncertainty_ns)
