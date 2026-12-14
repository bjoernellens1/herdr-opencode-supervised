"""CPU checks for the native combined dashboard receipt verifier."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


with patch.object(sys, "path", [str(Path(__file__).with_name("fixtures")), *sys.path]):
    from private_hc_authenticated_partition import dashboard_publications, verify_combined_dashboard


CORE = "b" * 32
HOST = f"remote: peer ({CORE}) connected, worker inventory observed"
WORKER = "remote: peer/t2 private-worker (live, idle, HOS project private-project"


class CombinedDashboardFixture(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "the native fixture watches Linux filesystem events")
    def test_receipt_watch_counts_only_the_exact_atomic_replacements(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            receipt = directory / "remote-dashboard-observation.json"
            staging = directory / "staging"

            def refresh(writes):
                for _ in range(writes):
                    staging.write_text("receipt")
                    staging.replace(receipt)
                staging.write_text("unrelated")
                staging.replace(directory / "another.json")
                return "dashboard"

            for count in (0, 1, 2):
                with self.subTest(count=count):
                    self.assertEqual(dashboard_publications(receipt, lambda: refresh(count)), ("dashboard", count))

    def test_host_and_worker_rows_are_verified_independently(self):
        total = 24 * (1 << 30)
        with_host = HOST + ", host memory 20.0 of 24.0 GiB available"
        without_host = HOST + ", host memory unavailable"
        with_worker = WORKER + ", worker scope memory 12.0 MiB)"
        without_worker = "remote: peer/t2, worker scope memory unavailable"

        def verify(rows, host_available, worker_available):
            return verify_combined_dashboard(
                "\n".join(rows), qualified="peer/t2", core=CORE, total=total,
                host_available=host_available, worker_available=worker_available,
            )

        for host, worker, host_available, worker_available in (
            (with_host, with_worker, True, True),
            (without_host, with_worker, False, True),
            (with_host, without_worker, True, False),
            (without_host, without_worker, False, False),
        ):
            with self.subTest(host_available=host_available, worker_available=worker_available):
                verify((host, worker), host_available, worker_available)

        with self.assertRaisesRegex(RuntimeError, "exactly once"):
            verify((with_host, with_worker, with_worker), True, True)
        with self.assertRaisesRegex(RuntimeError, "different host or worker"):
            verify((with_host, with_worker.replace("peer/t2", "peer/t3")), True, True)
        with self.assertRaisesRegex(RuntimeError, "independently verify"):
            verify((with_host, with_worker), False, True)


if __name__ == "__main__":
    unittest.main()
