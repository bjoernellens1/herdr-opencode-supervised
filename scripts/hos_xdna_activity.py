"""Read AMD XDNA command completion counters on Linux x86-64."""

import ctypes
import errno
import fcntl
import os
from pathlib import Path
import stat
import struct
import sys


# Linux x86-64 <drm/amdxdna_accel.h>. The returned rows pack at the returned
# stride, which can be smaller than the input element size.
_GET_ARRAY = 0xC018644A
_HW_CONTEXT_ALL = 0
_ARRAY = struct.Struct("<IIIIQ")
_CONTEXT_PREFIX = struct.Struct("<I12xqQQ")  # ID, host opener TGID, submitted, completed
_ELEMENT_SIZE = 144  # sizeof(struct amdxdna_drm_hwctx_entry) on Linux 7.2
_MAX_CONTEXTS = 1024  # aie2_query_ctx_status_array() input limit
_UNWRITTEN_U32 = (1 << 32) - 1
_UNWRITTEN_U64 = (1 << 64) - 1
_SYSFS = Path("/sys")


def _read_contexts(fd: int) -> dict[tuple[int, int], tuple[int, int | None]]:
    rows = bytearray(b"\xff") * (_MAX_CONTEXTS * _ELEMENT_SIZE)
    pointer = ctypes.addressof(ctypes.c_ubyte.from_buffer(rows))
    args = bytearray(_ARRAY.pack(_HW_CONTEXT_ALL, _ELEMENT_SIZE, _MAX_CONTEXTS, 0, pointer))
    result = fcntl.ioctl(fd, _GET_ARRAY, args)
    param, stride, count, pad, returned_pointer = _ARRAY.unpack(args)
    if result != 0 or param != _HW_CONTEXT_ALL or pad or returned_pointer != pointer:
        raise OSError(errno.EPROTO, "invalid XDNA context array header")
    if not _CONTEXT_PREFIX.size <= stride <= _ELEMENT_SIZE or stride % 8:
        raise OSError(errno.EPROTO, "invalid XDNA context array stride")
    if count > _MAX_CONTEXTS:
        raise OSError(errno.EPROTO, "invalid XDNA context array count")
    # aie2 returns rows copied, with no overflow flag. A full buffer can be truncated.
    if (count + 1) * stride > len(rows):
        raise OSError(errno.EOVERFLOW, "possibly truncated XDNA context array")
    # The driver reports only fully copied rows and suppresses walk errors.
    # Bytes beyond the reported rows can reveal an interrupted copy.
    written = count * stride
    if rows.count(0xff, written) != len(rows) - written:
        raise OSError(errno.EPROTO, "data beyond reported XDNA context array")

    activity = {}
    for offset in range(0, written, stride):
        context_id, pid, submitted, completed = _CONTEXT_PREFIX.unpack_from(rows, offset)
        if (context_id in (0, _UNWRITTEN_U32) or not 0 < pid < 1 << 31
                or not completed <= submitted < _UNWRITTEN_U64):
            raise OSError(errno.EPROTO, "invalid or incomplete XDNA context row")
        key = (pid, context_id)
        if key in activity:
            raise OSError(errno.EPROTO, "duplicate XDNA process/context identity")
        # aie2_hwctx_status_cb() does not set the UAPI errors counter. Its zero
        # initialization provides no error observation.
        activity[key] = (completed, None)
    return activity


def read_xdna_activity(device: Path) -> dict[tuple[int, int], tuple[int, int | None]]:
    """Return (host opener TGID, driver context ID) to (completions, unknown errors).

    Callers manage ownership and leases. Opening registers a DRM client and
    the documented query can resume the device and request firmware health.
    """
    if sys.platform != "linux" or os.uname().machine != "x86_64" or struct.calcsize("P") != 8:
        raise OSError(errno.EOPNOTSUPP, "XDNA context sampling requires Linux x86-64")

    node = device.lstat()
    if not stat.S_ISCHR(node.st_mode):
        raise OSError(errno.ENODEV, "XDNA sampling requires a character device", device)
    char_path = _SYSFS / "dev/char" / f"{os.major(node.st_rdev)}:{os.minor(node.st_rdev)}"
    if ((char_path / "subsystem").resolve(strict=True) != _SYSFS / "class/accel"
            or (char_path / "device/driver").resolve(strict=True) != _SYSFS / "bus/pci/drivers/amdxdna"):
        raise OSError(errno.ENODEV, "device is not an AMD XDNA accelerator", device)

    fd = os.open(device, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        if (not stat.S_ISCHR(opened.st_mode)
                or (opened.st_dev, opened.st_ino, opened.st_rdev) != (node.st_dev, node.st_ino, node.st_rdev)):
            raise OSError(errno.ENODEV, "XDNA device changed before opening", device)
        return _read_contexts(fd)
    finally:
        os.close(fd)
