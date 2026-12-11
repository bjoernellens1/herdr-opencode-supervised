from contextlib import contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import runpy
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
PROBE = runpy.run_path(str(ROOT / "docs/bench/gufo-ssd-restart.py"))
HOS = runpy.run_path(str(ROOT / "scripts/hos"))


def frozen_fixture(root):
    models = root / "models"
    models.mkdir()
    rel = "Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf"
    for name in (rel, rel.replace("00001-of", "00002-of")):
        (models / name).write_bytes(b"nonempty dummy model for inode evidence")
    profiles = root / "campaign/profiles"
    profiles.mkdir(parents=True)
    common = {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CONTEXT": "262144", "HOS_GPU_SESSIONS": "1",
              "HOS_GPU_CACHE_RAM_GIB": "0", "HOS_GPU_CACHE_DISK_GIB": "0", "HOS_GPU_THINK": "auto",
              "HOS_GPU_VISION": "0", "GUFO_MODEL_REL": rel, "GUFO_MODEL_DIR": str(models), "GUFO_DRAFT_REL": "draft.gguf",
              "GUFO_IMAGE": "ghcr.io/gufo-org/toolboxes/gufo-runtime@sha256:" + "a" * 64}
    for name, mode in (("q8-mtp.env", "mtp"), ("q8.env", "dflash2")):
        (profiles / name).write_text("".join(f"{key}={value}\n" for key, value in dict(common, GUFO_SPECULATIVE=mode).items()))
    return root / "campaign"


def reply_usage(restore):
    usage = {"prompt_tokens": 2400, "completion_tokens": 5, "total_tokens": 2405,
             "gufo": {"cache_disk_hit": restore, "ttft_ms": 25 if restore else 1800, "cache_restore_bytes": 1024}}
    reply = {"choices": [{"index": 0, "delta": {"content": '{"status":"ready"}'}, "finish_reason": "stop"}],
             "usage": usage, "timings": {"cache_n": 2390 if restore else 0, "prompt_n": 10 if restore else 2400}}
    return b"data: " + json.dumps(reply).encode() + b"\n\ndata: [DONE]\n\n"


class SsdRestartTests(unittest.TestCase):
    def test_prepare_uses_private_64_gib_namespace_and_no_service(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "ssd"
            plan = PROBE["prepare"](HOS, frozen_fixture(base), root, "ssd-cpu-test", 16)
            self.assertEqual((plan["cache_cap_gib"], plan["minimum_start_gib"]), (64, 90))
            self.assertEqual(plan["settings"]["GUFO_SPECULATIVE"], "mtp")
            self.assertEqual(plan["settings"]["HOS_REPLAY_CACHE"], str(root / "cache"))
            self.assertEqual(set(path.name for path in root.iterdir()), {"plan.json"})
            body = json.loads(PROBE["request"]("ssd-cpu-test"))
            self.assertTrue(body["cache_persist"])
            self.assertTrue(body["cache_prompt"])
            self.assertEqual(body["tool_choice"], "none")

    def test_mock_loopback_reads_exact_count_and_native_disk_hit(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.path, raw))
                if self.path.endswith("/input_tokens"):
                    payload = b'{"object":"response.input_tokens","input_tokens":2400}'
                    content_type = "application/json"
                else:
                    payload = reply_usage(restore=len(requests) == 4)
                    content_type = "text/event-stream"
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            thread.start()
            try:
                raw = PROBE["request"]("wire-test")
                first = PROBE["measure"](server.server_port, raw)
                second = PROBE["measure"](server.server_port, raw, expected_prompt=2400)
                with self.assertRaisesRegex(RuntimeError, "Rendered input count changed"):
                    PROBE["measure"](server.server_port, raw, expected_prompt=899)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual([item[1] for item in requests], [raw] * 5)
        self.assertTrue(first["accepted"] and second["accepted"])
        self.assertEqual(first["cache_n"], 0)
        self.assertIs(first["cache_disk_hit"], False)
        self.assertEqual(second["cache_n"], 2390)
        self.assertIs(second["cache_disk_hit"], True)
        self.assertEqual(second["native_ttft_ms"], 25)
        self.assertEqual(first["answer_sha256"], second["answer_sha256"])

    def test_score_requires_owned_restart_and_native_disk_hit(self):
        plan = {"request_sha256": "fixture-sha"}
        requests = [{"request_sha256": "fixture-sha", "accepted": True, "cache_disk_hit": restore,
                     "cache_n": 100 if restore else 0, "rendered_input_tokens": 120, "prompt_tokens": 120}
                    for restore in (False, True)]
        rows = [dict(probe=probe, invocation=key * 32, namespace="c" * 24, released=True,
                     disk_after_stop={"files": 1, "allocated_bytes": 512}, memory={"samples": 20, "min_gib": 20},
                     cache_journal=PROBE["budget_events"]("plain journal noise")) for key, probe in zip("ab", requests)]
        result = PROBE["score"](rows, plan, 16)
        self.assertTrue(result["passed"])
        self.assertEqual(result["capacity_evidence"], "no_budget_eviction_observed")
        rows[1]["cache_journal"] = PROBE["budget_events"]("schema=component-cache-v1 event=disk_entry_evicted reason=admission")
        self.assertEqual(PROBE["score"](rows, plan, 16)["capacity_evidence"],
                         "investigate_evicted_checkpoint_before_comparing_128_gib")
        requests[1]["cache_disk_hit"] = None
        self.assertFalse(PROBE["score"](rows, plan, 16)["controls"]["native_disk_restore"])
        rows[1]["invocation"] = rows[0]["invocation"]
        self.assertFalse(PROBE["score"](rows, plan, 16)["controls"]["distinct_service_invocations"])

    def test_mock_run_uses_guarded_managed_service_twice_with_same_ssd_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "ssd"
            plan = PROBE["prepare"](HOS, frozen_fixture(base), root, "ssd-cpu-test", 16)
            cache_roots, measured = [], []
            hop = dict(HOS, require_exclusive_experiment_fds=Mock(), host_env=lambda: {}, assert_off=Mock(),
                       shared_registry=lambda: [], check_memory=Mock(), mem_available_gib=lambda: 99,
                       MemSampler=Mock(return_value=Mock(**{"finish.return_value": {"samples": 3, "min_gib": 20}})))

            @contextmanager
            def managed(hos, scratch, source, settings, container):
                cache = Path(settings["HOS_REPLAY_CACHE"])
                cache_roots.append(cache)
                if len(cache_roots) == 1:
                    (cache / "fixture-checkpoint").write_bytes(b"synthetic allocation")
                yield str(len(cache_roots)) * 32
                (scratch / "released").touch()

            def measure(port, raw, expected):
                measured.append((raw, expected))
                return {"request_sha256": plan["request_sha256"], "accepted": True,
                        "cache_disk_hit": expected is not None, "cache_n": 100 if expected else 0,
                        "rendered_input_tokens": 120, "prompt_tokens": 120}

            scope = PROBE["live"].__globals__
            with patch.dict(scope, {"live_identity": lambda *_: "c" * 24, "measure": measure,
                                    "native_events": lambda _: None}), patch.dict(PROBE["REPLAY"], {"managed": managed}):
                with redirect_stdout(io.StringIO()):
                    result = PROBE["live"](hop, root)
            self.assertEqual(cache_roots, [root / "cache", root / "cache"])
            self.assertEqual(measured, [(measured[0][0], None), (measured[0][0], 120)])
            self.assertTrue(result["passed"])
            self.assertTrue((root / "cache/fixture-checkpoint").exists())
            self.assertEqual(result["capacity_evidence"], "budget_eviction_unknown")
            hop["require_exclusive_experiment_fds"].assert_called_once()
            self.assertEqual(hop["check_memory"].call_count, 2)

    def test_run_refuses_unleased_before_opening_plan(self):
        guard = Mock(side_effect=RuntimeError("exclusive leases required"))
        with self.assertRaisesRegex(RuntimeError, "exclusive leases required"):
            PROBE["live"]({"require_exclusive_experiment_fds": guard}, Path("/unused"))
        guard.assert_called_once()
