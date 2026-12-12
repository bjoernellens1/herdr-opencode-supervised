"""Read amdgpu DRM client busy times from procfs."""

from collections.abc import Iterable
from pathlib import Path
import re


_PCI_ADDRESS = re.compile(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]")
_UNSIGNED = re.compile(r"[0-9]+")
_BUSY_NS = re.compile(r"([0-9]+)[ \t]+ns")


def read_gpu_activity(
    pids: Iterable[int], *, proc_root: Path = Path("/proc")
) -> dict[tuple[str, int, str], int]:
    """Return busy ns by PCI address, DRM client ID, and engine for attested PIDs.

    An empty result means no usable counters were observed. Skip descriptors
    closed during sampling and propagate other procfs access errors.
    """
    activity = {}
    for pid in dict.fromkeys(pids):
        if type(pid) is not int or pid < 1:
            raise ValueError(f"expected a positive host PID, got {pid!r}")
        for fdinfo in (proc_root / str(pid) / "fdinfo").iterdir():
            if not _UNSIGNED.fullmatch(fdinfo.name):
                continue
            try:
                contents = fdinfo.read_text(encoding="ascii", errors="replace")
            except FileNotFoundError:
                fdinfo.parent.stat()  # A disappearing process is a snapshot error.
                continue
            fields = {}
            for line in contents.splitlines():
                name, separator, value = line.partition(":")
                if separator:
                    fields[name] = value.strip()
            if fields.get("drm-driver") != "amdgpu":
                continue
            device = fields.get("drm-pdev", "").lower()
            client_id = fields.get("drm-client-id", "")
            if not _PCI_ADDRESS.fullmatch(device) or not _UNSIGNED.fullmatch(client_id):
                continue
            for engine in ("gfx", "compute"):
                match = _BUSY_NS.fullmatch(fields.get(f"drm-engine-{engine}", ""))
                if match is None:
                    continue
                key = (device, int(client_id), engine)
                busy_ns = int(match[1])
                previous = activity.get(key)
                if previous is None or busy_ns > previous:
                    activity[key] = busy_ns
    return activity
