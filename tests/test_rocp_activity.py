import csv
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import hos_rocp_activity as rocp


AGENT_HEADER = (
    "Node_Id", "Logical_Node_Id", "Agent_Type", "Vendor_Id", "Domain", "Location_Id",
    "Drm_Render_Minor", "Name",
)
DISPATCH_HEADER = (
    "Kind", "Agent_Id", "Queue_Id", "Stream_Id", "Thread_Id", "Dispatch_Id", "Kernel_Id",
    "Kernel_Name", "Correlation_Id", "Start_Timestamp", "End_Timestamp", "LDS_Block_Size",
    "Scratch_Size", "VGPR_Count", "Accum_VGPR_Count", "SGPR_Count", "Workgroup_Size_X",
    "Workgroup_Size_Y", "Workgroup_Size_Z", "Grid_Size_X", "Grid_Size_Y", "Grid_Size_Z",
)
CPU = (0, 0, "CPU", 0, 0, 0, 0, "CPU")
GPU = (3, 1, "GPU", 0x1002, 0x0001, 0xC4FD, 128, "gfx1151")


def dispatch(start=100, end=120, identity=1, *, agent="Agent 1", queue=1):
    return (
        "KERNEL_DISPATCH", agent, queue, 1, 798, identity, 4, "kernel<int, long>(int*, int*)",
        1, start, end, 0, 0, 16, 0, 8, 64, 1, 1, 1024, 1, 1,
    )


class RocprofilerActivityTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name).resolve()
        self.created_after_ns = time.time_ns() - 1_000_000_000
        self.output = self.root / "a8fb3aa62fc3"
        self.output.mkdir()
        self.agents = self.output / "2_agent_info.csv"
        self.dispatches = self.output / "2_kernel_trace.csv"
        self.write_rows(self.agents, AGENT_HEADER, CPU, GPU)
        self.write_rows(self.dispatches, DISPATCH_HEADER, dispatch(190, 220, 2), dispatch())
        self.metadata = dict(
            trace_subdir=self.output.name, trace_pid=2, pci_address="0001:c4:1f.5",
            render_minor=128, created_after_ns=self.created_after_ns,
            clock_offset_ns=-10, clock_uncertainty_ns=5,
        )

    @staticmethod
    def write_rows(path, header, *rows):
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(header)
            writer.writerows(rows)

    def read(self, **overrides):
        return rocp.read_rocp_activity(self.root, **(self.metadata | overrides))

    def test_device_mapping_and_conservative_sorted_time_bounds(self):
        self.assertEqual(self.read(), [(85, 115), (175, 215)])
        self.assertEqual(self.read(clock_offset_ns=30, clock_uncertainty_ns=0),
                         [(130, 150), (220, 250)])

    def test_accepts_dispatch_on_another_thread_but_not_another_process_file(self):
        self.assertEqual(len(self.read()), 2)
        with self.assertRaises(FileNotFoundError):
            self.read(trace_pid=798)

    def test_refuses_untrusted_device_or_logical_agent(self):
        for overrides in ({"pci_address": "0001:c4:1f.4"}, {"pci_address": "0002:c4:1f.5"},
                          {"render_minor": 129}):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, "expected AMD PCI"):
                self.read(**overrides)
        for agent in ("Agent 3", "Agent 0", "GPU 0"):
            self.write_rows(self.dispatches, DISPATCH_HEADER, dispatch(agent=agent))
            with self.subTest(agent=agent), self.assertRaisesRegex(ValueError, "GPU agent"):
                self.read()

    def test_refuses_ambiguous_agent_metadata(self):
        other = (7, 2, "GPU", 0x1002, 0x0002, 0xC4FD, 129, "gfx1151")
        self.write_rows(self.agents, AGENT_HEADER, CPU, GPU, other)
        self.assertEqual(len(self.read()), 2)
        for invalid in (
            (7, 1, "GPU", 0x1002, 0x0002, 0xC4FD, 129, "duplicate logical node"),
            (3, 2, "GPU", 0x1002, 0x0002, 0xC4FD, 129, "duplicate physical node"),
            (7, 2, "GPU", 0x1002, 0x0001, 0xC4FD, 129, "duplicate PCI"),
            (7, 2, "GPU", 0x1002, 0x0002, 0xC4FD, 128, "duplicate render minor"),
        ):
            self.write_rows(self.agents, AGENT_HEADER, CPU, GPU, invalid)
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "duplicate|Duplicate"):
                self.read()

    def test_refuses_another_device_type_or_vendor_for_the_expected_address(self):
        for kind, vendor in (("CPU", 0x1002), ("GPU", 0x10DE)):
            self.write_rows(self.agents, AGENT_HEADER, CPU, (3, 1, kind, vendor, *GPU[4:]))
            with self.subTest(kind=kind, vendor=vendor), self.assertRaisesRegex(ValueError, "expected AMD PCI"):
                self.read()

    def test_refuses_duplicate_dispatch_on_another_queue(self):
        self.write_rows(self.dispatches, DISPATCH_HEADER, dispatch(), dispatch(150, 170, queue=2))
        with self.assertRaisesRegex(ValueError, "duplicate.*dispatch"):
            self.read()

    def test_refuses_invalid_or_unrepresentable_time_bounds(self):
        for start, end in ((0, 100), (100, 100), (10, 5), ("1e2", 140), (100, 1 << 64), (True, 145)):
            self.write_rows(self.dispatches, DISPATCH_HEADER, dispatch(start, end))
            with self.subTest(start=start, end=end), self.assertRaisesRegex(ValueError, "timestamp|dispatch (start|end)"):
                self.read()
        self.write_rows(self.dispatches, DISPATCH_HEADER, dispatch())
        with self.assertRaisesRegex(ValueError, "timestamp bounds"):
            self.read(clock_offset_ns=-100)

    def test_refuses_stale_or_public_output(self):
        os.utime(self.dispatches, ns=(self.created_after_ns - 1, self.created_after_ns - 1))
        with self.assertRaisesRegex(ValueError, "Stale"):
            self.read()
        self.root.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "unsafe.*permissions"):
            self.read()

    def test_refuses_symlinks_paths_outside_the_root_and_hardlinks(self):
        with self.assertRaisesRegex(ValueError, "subdirectory"):
            self.read(trace_subdir="../outside")
        with self.assertRaisesRegex(ValueError, "subdirectory"):
            self.read(trace_subdir=str(self.output))
        alias = self.root / "other"
        alias.symlink_to(self.output, target_is_directory=True)
        with self.assertRaises(OSError):
            self.read(trace_subdir=alias.name)
        copy = self.root / "data.csv"
        self.dispatches.rename(copy)
        self.dispatches.symlink_to(copy)
        with self.assertRaises(OSError):
            self.read()
        self.dispatches.unlink()
        self.dispatches.hardlink_to(copy)
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            self.read()

    def test_refuses_fifo_or_directory_in_place_of_trace_file(self):
        self.dispatches.unlink()
        os.mkfifo(self.dispatches)
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            self.read()
        self.dispatches.unlink()
        self.dispatches.mkdir()
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            self.read()

    def test_refuses_empty_missing_duplicate_and_interrupted_csv(self):
        incomplete = self.dispatches.read_text(encoding="utf-8").rstrip("\n")
        for text, reason in (
            (",".join(DISPATCH_HEADER) + "\n", "no GPU dispatches"),
            (",".join(DISPATCH_HEADER[1:]) + "\n", "header"),
            (",".join(DISPATCH_HEADER + ("Agent_Id",)) + "\n", "header"),
            (",".join(DISPATCH_HEADER) + "\nKERNEL_DISPATCH,Agent 1\n", "CSV row"),
            (incomplete, "incomplete"),
        ):
            self.dispatches.write_text(text, encoding="utf-8")
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                self.read()

    def test_limits_bytes_records_and_lines(self):
        for limit, value, reason in (
            ("_MAX_DISPATCH_BYTES", 32, "Unsafe"),
            ("_MAX_DISPATCHES", 1, "dispatch record limit"),
            ("_MAX_LINE", 64, "Oversized"),
        ):
            with self.subTest(limit=limit), patch.object(rocp, limit, value):
                with self.assertRaisesRegex(ValueError, reason):
                    self.read()
