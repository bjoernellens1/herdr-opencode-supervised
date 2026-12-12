import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import runpy
import socket
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
BENCH = runpy.run_path(str(ROOT / "docs/bench/gufo-sustained-text.py"))
COUNT = BENCH["WIRE"].COUNT_ROUTE
CHAT = BENCH["ROUTE"]
OPENCODE = os.environ.get("HOS_PRIVATE_NATIVE_OPENCODE")


def terminal(answer, *, prompt=113000, cached=0):
    base = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1, "model": BENCH["MODEL"]}
    events = [{"choices": [{"index": 0, "delta": {"role": "assistant", "content": answer}, "finish_reason": None}]},
              {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
              {"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": 9, "total_tokens": prompt + 9},
               "timings": {"cache_n": cached}}]
    return b"".join(b"data: " + json.dumps({**base, **event}).encode() + b"\n\n" for event in events) + b"data: [DONE]\n\n"


class TextFixture(unittest.TestCase):
    def test_receipt_requires_exact_output_depth_and_zero_measured_reuse(self):
        inspect = BENCH["native_receipt"]
        self.assertTrue(inspect(terminal("own"), 113000, "own")["reply_exact"])
        for raw, count in ((terminal("peer"), 113000), (terminal("own", cached=1), 113000), (terminal("own"), 113001)):
            with self.assertRaises(ValueError):
                inspect(raw, count, "own")

    def test_launch_rejects_ssd_and_dynamic_ram_cache(self):
        validate = BENCH["validate_cache_launch"]
        off = ["--cache-ram-bytes", "off"]
        validate(off)
        for argv in ([], ["--cache-ram-bytes", "10"], [*off, "--cache-disk", "/cache"], [*off, "--cache-ram-reserve-bytes", "1"]):
            with self.assertRaises(ValueError):
                validate(argv)

    @unittest.skipUnless(OPENCODE, "run the documented isolated native OpenCode control")
    def test_real_opencode_resumes_both_sessions_with_distinct_history(self):
        self.assertEqual({name for _, name in socket.if_nameindex()}, {"lo"})
        self.assertFalse(any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")))
        lock = threading.Lock()
        barrier = threading.Barrier(2)
        seen = []
        processing = 0

        class ScriptedGufo(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                nonlocal processing
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == COUNT:
                    body = b'{"object":"response.input_tokens","input_tokens":113000}'
                    media = "application/json"
                elif self.path == CHAT:
                    users = [BENCH["VISION"]["user_parts"](row["content"])[0][0]
                             for row in payload["messages"] if row["role"] == "user"]
                    marker = users[0].split("Archive marker: ", 1)[1].splitlines()[0]
                    answer = "STORED"
                    if len(users) == 2:
                        answer = marker
                    if len(users) == 3:
                        update = users[1].split("Save this new revision code: ", 1)[1].splitlines()[0]
                        answer = f"{marker} {update}"
                    body, media = terminal(answer), "text/event-stream"
                    with lock:
                        processing += 1
                        seen.append((marker, len(users), len(users[0])))
                    try:
                        barrier.wait(8)
                        time.sleep(.25)
                    finally:
                        with lock:
                            processing -= 1
                else:
                    return self.send_error(404)
                self.send_response(200)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def sample():
            with lock:
                return {"processing": processing, "pending": 0, "memory": 48.0,
                        "active_prompt_tokens": 113000 * processing}

        with tempfile.TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), ScriptedGufo) as upstream:
            thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            try:
                report = BENCH["qualify"](Path(OPENCODE), Path(temp), upstream.server_port, sample, context=262144)
            finally:
                upstream.shutdown()
                thread.join()
        self.assertTrue(report["passed"])
        self.assertEqual(report["context_per_slot_tokens"], 262144)
        self.assertEqual(report["minimum_available_gib"], 48.0)
        self.assertEqual(len(set(report["session_sha256"].values())), 2)
        self.assertEqual(len(seen), 6)
        self.assertEqual({marker.split("-")[1] for marker, _, _ in seen}, {"A", "B"})
        self.assertTrue(all(length > 100000 for _, _, length in seen))
        self.assertEqual(sorted(turn for _, turn, _ in seen), [1, 1, 2, 2, 3, 3])
        self.assertTrue(all(row["overlap_samples"] > 0 and row["peak_active_prompt_tokens"] == 226000
                            and row["final_processing"] == row["final_pending"] == 0 for row in report["turns"]))
