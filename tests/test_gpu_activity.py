from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch


read_gpu_activity = runpy.run_path(
    str(Path(__file__).resolve().parents[1] / "scripts/hos_gpu_activity.py")
)["read_gpu_activity"]


class GpuActivityTests(unittest.TestCase):
    def setUp(self):
        proc = tempfile.TemporaryDirectory()
        self.addCleanup(proc.cleanup)
        self.proc = Path(proc.name)

    def fdinfo(self, pid, fd, counters, *, device="0000:c4:00.0", client="20", driver="amdgpu"):
        path = self.proc / str(pid) / "fdinfo" / str(fd)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"pos:\t0\ndrm-driver:\t{driver}\ndrm-pdev:\t{device}\ndrm-client-id:\t{client}\n"
            f"{counters}\n",
            encoding="ascii",
        )

    def test_reads_only_selected_pids_and_keeps_maximum_per_device_client_engine(self):
        self.fdinfo(912, 4, "drm-engine-gfx:\t400 ns\ndrm-engine-compute:\t30 ns")
        self.fdinfo(912, 5, "drm-engine-gfx:\t500 ns")
        self.fdinfo(913, 7, "drm-engine-gfx:\t480 ns\ndrm-engine-compute:\t85 ns")
        self.fdinfo(913, 8, "drm-engine-gfx:\t60 ns", device="0000:c5:00.0")
        self.fdinfo(913, 9, "drm-engine-compute:\t70 ns", client="21")
        self.fdinfo(914, 5, "drm-engine-gfx:\t999999 ns")

        self.assertEqual(read_gpu_activity([912, 913, 912], proc_root=self.proc), {
            ("0000:c4:00.0", 20, "gfx"): 500,
            ("0000:c4:00.0", 20, "compute"): 85,
            ("0000:c5:00.0", 20, "gfx"): 60,
            ("0000:c4:00.0", 21, "compute"): 70,
        })

    def test_missing_or_unrecognized_counters_are_unknown(self):
        self.fdinfo(912, 4, "\n".join([
            "drm-memory-vram:\t1900 KiB",
            "drm-engine-dma:\t407 ns",
            "drm-engine-sdma:\t408 ns",
            "drm-engine-graphics:\t410 ns",
            "drm-engine-compute-unknown:\t430 ns",
            "drm-engine-capacity-gfx:\t1",
            "drm-cycles-gfx:\t420",
            "drm-engine-gfx:\t12 us",
            "drm-engine-compute:\t-2 ns",
        ]))
        self.fdinfo(912, 5, "drm-engine-gfx:\t3 ns", device="")
        self.fdinfo(912, 6, "drm-engine-gfx:\t3 ns", client="")
        self.fdinfo(912, 7, "drm-engine-gfx:\t3 ns", driver="other")

        self.assertEqual(read_gpu_activity([912], proc_root=self.proc), {})
        self.assertEqual(read_gpu_activity([], proc_root=self.proc), {})

    def test_explicit_zero_is_preserved(self):
        self.fdinfo(912, 4, "drm-engine-gfx:\t0 ns")

        self.assertEqual(read_gpu_activity([912], proc_root=self.proc), {
            ("0000:c4:00.0", 20, "gfx"): 0,
        })

    def test_descriptor_closed_after_listing_does_not_hide_remaining_counters(self):
        self.fdinfo(912, 4, "drm-engine-gfx:\t3 ns")
        self.fdinfo(912, 5, "drm-engine-compute:\t6 ns")
        read_text = Path.read_text

        def read_after_fd_close(path, **kwargs):
            if path.name == "4":
                path.unlink()
            return read_text(path, **kwargs)

        with patch.object(Path, "read_text", new=read_after_fd_close):
            self.assertEqual(read_gpu_activity([912], proc_root=self.proc), {
                ("0000:c4:00.0", 20, "compute"): 6,
            })

    def test_procfs_access_errors_are_reported(self):
        self.fdinfo(912, 4, "drm-engine-gfx:\t3 ns")
        with self.assertRaises(FileNotFoundError):
            read_gpu_activity([912, 913], proc_root=self.proc)
        with patch.object(Path, "read_text", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                read_gpu_activity([912], proc_root=self.proc)
