import os
from pathlib import Path
import runpy
import subprocess as sp
import tempfile
import unittest
from unittest.mock import patch


PROBE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/gufo-ordinary-hip-recovery.py"))


class OrdinaryHipRecovery(unittest.TestCase):
    def test_isolated_fault_profile_overrides_settings_after_loading_host_env(self):
        load = 'source "${HOS_HOST_ENV:-$HOME/.config/hos/host.env}"\n'
        staged = PROBE["fault_profile"](load + 'exec gufo\n')
        self.assertTrue(staged.startswith(load + 'HOS_GPU_THINK=off\nHOS_GPU_CACHE_RAM_GIB=0\n'))
        self.assertTrue(staged.endswith('HOS_GPU_CACHE_DISK_GIB=0\nexec gufo\n'))
        with self.assertRaisesRegex(RuntimeError, "profile load changed"):
            PROBE["fault_profile"](load + load)

    def test_fixed_ram_arm_requires_matching_native_capacity_before_fault(self):
        load = 'source "${HOS_HOST_ENV:-$HOME/.config/hos/host.env}"\n'
        staged = PROBE["fault_profile"](load, 1)
        self.assertIn("HOS_GPU_CACHE_RAM_GIB=1\n", staged)
        self.assertIn("HOS_GPU_CACHE_RAM_RESERVE_GIB=\nHOS_GPU_CACHE_DISK_GIB=0\n", staged)
        row = {"MESSAGE": "[cache] schema=component-cache-v1 event=configured "
                          "capacity_bytes=1073741824 disk_capacity_bytes=0"}
        self.assertEqual(PROBE["cache_capacity"]([row, row], 1), {"ram_bytes": 1 << 30, "disk_bytes": 0})
        conflict = {"MESSAGE": row["MESSAGE"].replace("disk_capacity_bytes=0", "disk_capacity_bytes=1073741824")}
        with self.assertRaisesRegex(RuntimeError, "isolated cache capacity"):
            PROBE["cache_capacity"]([row, conflict], 1)

    def test_faulted_launcher_requires_live_probe_and_can_run_only_once(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            stock, faulted, once, launcher = (root / name for name in ("stock", "faulted", "once", "launcher"))
            for path in (stock, faulted):
                path.write_text(f"#!/usr/bin/bash\nprintf '%s' {path.name}\n")
                path.chmod(0o700)
            pid = os.getpid()
            start = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]
            for expected, goes_faulted in ((str(int(start) + 1), False), (start, True)):
                once.touch()
                launcher.write_text(PROBE["launcher_script"](stock, faulted, once, pid, expected))
                output = sp.check_output(["/usr/bin/bash", launcher], text=True)
                self.assertEqual(output, "faulted" if goes_faulted else "stock")
                self.assertEqual(once.exists(), not goes_faulted)
                self.assertEqual(sp.check_output(["/usr/bin/bash", launcher], text=True), "stock")

    def test_override_is_removed_on_failed_trial(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            output = root / "proof"
            output.mkdir(mode=0o700)
            once = output / "first-start"
            once.touch()
            launcher = output / "launcher"
            directory = root / "systemd/user/hos-gpu.service.d"
            calls = []

            def fields(_hos, _unit, *_keys):
                overrides = list(directory.glob("*.conf"))
                return {"DropInPaths": " ".join(map(str, overrides)), "ExecStart": f"path={launcher} " if overrides else "stock"}

            with patch.dict(PROBE["stage_once"].__wrapped__.__globals__, {"unit_fields": fields}):
                with self.assertRaisesRegex(RuntimeError, "probe failed"):
                    with PROBE["stage_once"]({"ctl": lambda *args: calls.append(args)}, root, output, launcher):
                        self.assertEqual(len(list(directory.glob("*.conf"))), 1)
                        raise RuntimeError("probe failed")
            self.assertFalse(once.exists())
            self.assertEqual(list(directory.glob("*.conf")), [])
            self.assertEqual(calls, [("daemon-reload",), ("daemon-reload",)])


if __name__ == "__main__":
    unittest.main()
