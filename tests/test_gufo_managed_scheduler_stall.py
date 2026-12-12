"""CPU checks for the process-local Gufo scheduler-stall witness."""

import hashlib
import http.client
import io
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "docs/bench/gufo-managed-scheduler-stall.py"
RUNNER = runpy.run_path(str(SCRIPT))["native_stall_events"].__globals__
EXPECTED = ({"request_id": "r3"}, {"request_id": "r4", "body_bytes": 110},
            {"request_id": "r5", "body_bytes": 115})
HELD = {"monotonic_ns": 10_000_000_000}


def event(line, us):
    return {"MESSAGE": line, "__MONOTONIC_TIMESTAMP": str(us)}


def witness(*, reason="scheduler made no progress for 60000 ms", expiry_us=72_000_000):
    return [
        event("request=r3 event=received method=POST path=/v1/completions body_bytes=105", 7_000_000),
        event("request=r4 event=received method=POST path=/v1/completions body_bytes=110", 8_000_000),
        event("request=r5 event=received method=POST path=/v1/completions body_bytes=115", 9_000_000),
        event("event=device_lost remedy=restart reason=" + reason, expiry_us),
        event("event=device_lost_shutdown exit_status=75 timeout_s=10", expiry_us + 100_000),
    ]


class GufoManagedSchedulerStall(unittest.TestCase):
    def test_receipt_requires_one_exact_configured_timeout(self):
        classify = RUNNER["native_stall_events"]
        rows = witness()
        duplicate_copies = [{**row, "MESSAGE": row["MESSAGE"] + "\n"} for row in rows]
        result = classify([*rows, *duplicate_copies], EXPECTED, HELD)
        self.assertEqual(result["scheduler_expiry_s"], 62)
        self.assertEqual(result["exit_status"], 75)
        for reason in ("HIP error", "scheduler made no progress for 300000 ms"):
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(RuntimeError, "exact native scheduler watchdog event"):
                    classify(witness(reason=reason), EXPECTED, HELD)

    def test_receipt_refuses_short_or_late_windows_and_wrong_request(self):
        classify = RUNNER["native_stall_events"]
        for expiry in (69_000_000, 102_000_000):
            with self.subTest(expiry=expiry):
                with self.assertRaisesRegex(RuntimeError, "configured window"):
                    classify(witness(expiry_us=expiry), EXPECTED, HELD)
        for expected in ((*EXPECTED[:-1], {"request_id": "r9", "body_bytes": 115}),
                         (*EXPECTED[:-1], {"request_id": "r5", "body_bytes": 116})):
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(RuntimeError, "isolate the warm, release and held requests"):
                    classify(witness(), expected, HELD)

    def test_stream_accepts_transport_end_with_no_generated_text(self):
        read = RUNNER["stream_outcome"]
        data = b': ping\n\ndata: {"choices":[{"text":""}],"progress":{"done":1}}\n'
        self.assertEqual(read(io.BytesIO(data)), {"sse_events": 1, "stream_sent_done": False})

        class CutOff:
            def read(self, _limit):
                raise http.client.IncompleteRead(data)

        self.assertFalse(read(CutOff())["stream_sent_done"])
        with self.assertRaisesRegex(RuntimeError, "emitted model output"):
            read(io.BytesIO(b'data: {"choices":[{"text":"unexpected"}]}\n'))

    def test_marker_rejects_wrong_callsite_main_thread_and_untrusted_mode(self):
        marker = RUNNER["marker"]
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "stall.held"
            self.assertIsNone(marker(path))
            path.touch(mode=0o600)
            self.assertIsNone(marker(path))
            path.write_text("4 5 10000 1e88d02\n")
            self.assertEqual(marker(path), {"pid": 4, "scheduler_tid": 5, "monotonic_ns": 10000})
            path.chmod(0o644)
            with self.assertRaisesRegex(RuntimeError, "untrusted"):
                marker(path)
            path.chmod(0o600)
            path.write_text("4 5 10000 1e88d03\n")
            with self.assertRaisesRegex(RuntimeError, "wrong native callsite"):
                marker(path)
            path.write_text("4 4 10000 1e88d02\n")
            with self.assertRaisesRegex(RuntimeError, "main thread"):
                marker(path)

    def test_image_verification_rejects_replaced_pie_and_engine(self):
        base = RUNNER["BASE"]
        with TemporaryDirectory() as temporary:
            upper = Path(temporary) / "upper"
            lower = Path(temporary) / "lower"
            upper.mkdir()
            binary = lower / base["BINARY"].lstrip("/")
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b"pinned fixture bytes")
            image = {"Digest": base["IMAGE_DIGEST"], "Labels": {"org.gufo.engine.revision": base["REVISION"]},
                     "GraphDriver": {"Name": "overlay", "Data": {"UpperDir": str(upper), "LowerDir": str(lower)}}}
            with patch.dict(RUNNER, {"PIE_SHA256": hashlib.sha256(binary.read_bytes()).hexdigest()}):
                RUNNER["verify_image"](image)
                binary.write_bytes(b"different bytes")
                with self.assertRaisesRegex(RuntimeError, "PIE checksum changed"):
                    RUNNER["verify_image"](image)
                image["Labels"]["org.gufo.engine.revision"] = "changed"
                with self.assertRaisesRegex(RuntimeError, "image identity differs"):
                    RUNNER["verify_image"](image)


if __name__ == "__main__":
    unittest.main()
