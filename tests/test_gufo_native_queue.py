from pathlib import Path
import runpy
import threading
import unittest


PROBE = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/gufo-native-queue.py"))


class NativeQueueProbe(unittest.TestCase):
    def test_completion_without_native_queue_evidence_cannot_pass(self):
        for expected in (True, False):
            with self.subTest(queue_observed=expected):
                finish = threading.Event()
                waiter_started = threading.Event()
                active = set()
                lock = threading.Lock()

                def submit(name, records):
                    with lock:
                        active.add(name)
                        if name == "waiter":
                            self.assertEqual(records, 0)
                            waiter_started.set()
                    self.assertTrue(finish.wait(5))
                    with lock:
                        active.remove(name)
                    return {"status": 200, "marker_exact": True}

                def sample():
                    with lock:
                        if waiter_started.is_set() and not finish.is_set():
                            finish.set()
                            return {"processing": 2, "pending": int(expected), "memory": 55.0}
                        return {"processing": len(active), "pending": 0, "memory": 57.0}

                result = PROBE["qualify"](sample, submit)
                self.assertIs(result["passed"], expected)
                self.assertEqual(set(result["results"]), {"north", "south", "waiter"})
                self.assertEqual(result["minimum_available_gib"], 55.0)
