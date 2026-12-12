import ctypes
import errno
import importlib.util
import os
from pathlib import Path
import stat
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import patch


PATH = Path(__file__).resolve().parents[1] / "scripts/hos_xdna_activity.py"
SPEC = importlib.util.spec_from_file_location("hos_xdna_activity", PATH)
xdna = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(xdna)


class ContextArray(unittest.TestCase):
    def read_rows(self, rows=(), stride=144, count=None, header=None, result=0):
        def ioctl(fd, request, args):
            self.assertEqual((fd, request), (7, 0xC018644A))
            param, size, capacity, pad, address = struct.unpack("<IIIIQ", args)
            self.assertEqual((param, size, capacity, pad), (0, 144, 1024, 0))
            self.assertNotEqual(address, 0)
            for index, row in enumerate(rows):
                ctypes.memmove(address + index * stride, row, len(row))
            response = [param, stride, len(rows) if count is None else count, pad, address]
            if header is not None:
                index, value = header
                response[index] = value
            struct.pack_into("<IIIIQ", args, 0, *response)
            return result

        with patch.object(xdna.fcntl, "ioctl", side_effect=ioctl) as mocked_ioctl:
            try:
                return xdna._read_contexts(7)
            finally:
                mocked_ioctl.assert_called_once()

    def row(self, pid, context, submitted, completed):
        # Model the driver: firmware context ID and the errors count are zeroed.
        return struct.pack("<IIIIqQQQQQ", context, 2, 4, 0, pid, submitted, completed, 0, 0, 0)

    def test_device_wide_rows_use_host_pid_driver_handle_and_completions(self):
        rows = [self.row(5001, 3, 10, 9), self.row(5002, 3, 7, 0), self.row(5001, 4, 2, 1)]
        self.assertEqual(self.read_rows(rows),
                         {(5001, 3): (9, None), (5002, 3): (0, None), (5001, 4): (1, None)})

    def test_uses_returned_stride_for_a_shorter_abi_prefix(self):
        rows = [self.row(5001, 3, 10, 9), self.row(5001, 4, 2, 1)]
        self.assertEqual(self.read_rows(rows, stride=64), {(5001, 3): (9, None), (5001, 4): (1, None)})

    def test_empty_snapshot(self):
        self.assertEqual(self.read_rows(), {})

    def test_rejects_an_interrupted_copy_after_the_last_reported_row(self):
        valid = self.row(5001, 3, 10, 9)
        with self.assertRaisesRegex(OSError, "data beyond reported XDNA context array"):
            self.read_rows([valid, valid[:12]], count=1)

    def test_rejects_invalid_stride_and_count(self):
        for kwargs in ({"stride": 0}, {"stride": 32}, {"stride": 41}, {"stride": 152}, {"count": 1025}):
            with self.subTest(kwargs=kwargs), self.assertRaises(OSError) as exc:
                self.read_rows(**kwargs)
            self.assertEqual(exc.exception.errno, errno.EPROTO)
        with self.assertRaises(OSError) as exc:
            self.read_rows(count=1024)
        self.assertEqual(exc.exception.errno, errno.EOVERFLOW)

    def test_rejects_changed_header_fields_and_nonzero_ioctl_status(self):
        for kwargs in ({"header": (0, 1)}, {"header": (3, 1)}, {"header": (4, 0)}, {"result": 1}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(OSError, "array header"):
                self.read_rows(**kwargs)

    def test_rejects_duplicate_and_unwritten_or_inconsistent_rows(self):
        valid = self.row(5001, 3, 10, 9)
        for rows in ([valid, valid], [valid[:32]], [b""], [b"\xff" * 4 + valid[4:]],
                     [self.row(0, 1, 4, 3)], [self.row(5001, 0, 4, 3)], [self.row(5001, 1, 4, 5)]):
            with self.subTest(rows=rows), self.assertRaises(OSError) as exc:
                self.read_rows(rows)
            self.assertEqual(exc.exception.errno, errno.EPROTO)


@unittest.skipUnless(os.name == "posix", "requires POSIX device metadata")
class DeviceIdentity(unittest.TestCase):
    def setUp(self):
        self.device = Path("/dev/accel/accel0")
        self.node = SimpleNamespace(st_mode=stat.S_IFCHR, st_dev=40, st_ino=12, st_rdev=os.makedev(261, 0))
        self.sysfs = Path("/sys/dev/char/261:0")
        patches = {
            "node_stat": patch.object(Path, "lstat", return_value=self.node),
            "sysfs_resolve": patch.object(Path, "resolve", autospec=True, side_effect=self.resolve_sysfs),
            "open": patch.object(xdna.os, "open", return_value=7),
            "fstat": patch.object(xdna.os, "fstat", return_value=self.node),
            "close": patch.object(xdna.os, "close"),
            "read": patch.object(xdna, "_read_contexts", return_value={(5001, 3): (9, None)}),
            "uname": patch.object(xdna.os, "uname", return_value=SimpleNamespace(machine="x86_64")),
            "platform": patch.object(xdna.sys, "platform", "linux"),
        }
        for name, patcher in patches.items():
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        self.driver = Path("/sys/bus/pci/drivers/amdxdna")

    def resolve_sysfs(self, path, *, strict):
        self.assertTrue(strict)
        return {self.sysfs / "subsystem": Path("/sys/class/accel"),
                self.sysfs / "device/driver": self.driver}[path]

    def test_validated_device_opens_read_only_and_is_closed(self):
        self.assertEqual(xdna.read_xdna_activity(self.device), {(5001, 3): (9, None)})
        self.open.assert_called_once_with(self.device, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        self.read.assert_called_once_with(7)
        self.close.assert_called_once_with(7)

    def test_unrelated_drivers_and_symlinks_are_never_opened(self):
        self.driver = Path("/sys/bus/pci/drivers/amdgpu")
        with self.assertRaisesRegex(OSError, "not an AMD XDNA accelerator"):
            xdna.read_xdna_activity(self.device)
        self.node.st_mode = stat.S_IFLNK
        with self.assertRaisesRegex(OSError, "requires a character device"):
            xdna.read_xdna_activity(self.device)
        self.open.assert_not_called()

    def test_identity_change_never_reaches_ioctl(self):
        self.fstat.return_value = SimpleNamespace(**(vars(self.node) | {"st_ino": 47}))
        with self.assertRaisesRegex(OSError, "device changed"):
            xdna.read_xdna_activity(self.device)
        self.read.assert_not_called()
        self.close.assert_called_once_with(7)

    def test_ioctl_failure_still_closes_fd(self):
        self.read.side_effect = OSError(errno.ENOTTY, "unsupported ioctl")
        with self.assertRaises(OSError) as exc:
            xdna.read_xdna_activity(self.device)
        self.assertEqual(exc.exception.errno, errno.ENOTTY)
        self.close.assert_called_once_with(7)

    def test_unsupported_abi_is_rejected_before_device_access(self):
        self.uname.return_value = SimpleNamespace(machine="aarch64")
        with self.assertRaisesRegex(OSError, "requires Linux x86-64"):
            xdna.read_xdna_activity(self.device)
        self.node_stat.assert_not_called()
        self.open.assert_not_called()
