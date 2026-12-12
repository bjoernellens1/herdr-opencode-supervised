import base64
from contextlib import redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


PATH = Path(__file__).resolve().parents[1] / "docs/bench/gufo-vision.py"
SPEC = importlib.util.spec_from_file_location("vision_fixture", PATH)
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


class VisionFixture(unittest.TestCase):
    def test_offline_manifest_uses_pinned_images_and_no_live_route(self):
        with redirect_stdout(io.StringIO()) as out, patch.object(bench, "load_hos") as runtime:
            self.assertEqual(bench.main([]), 0)
        runtime.assert_not_called()
        doc = json.loads(out.getvalue())
        self.assertIs(doc["executed"], False)
        self.assertEqual(len(doc["images"]), 3)
        self.assertEqual(sum(map(len, doc["cases"].values())), 14)

    def test_png_only_requests_and_both_mixed_orders(self):
        images = bench.load_images()
        for name, count in (("text", 0), ("screenshot", 1), ("diagram", 1), ("plot", 1), ("mixed", 2)):
            with self.subTest(case=name):
                payload = bench.request(name, images, 0)
                self.assertEqual(payload["reasoning_effort"], "high")
                self.assertEqual((payload["temperature"], payload["top_p"], payload["top_k"]), (1.0, 0.95, 20))
                content = payload["messages"][0]["content"]
                image_parts = content[1:] if isinstance(content, list) else []
                self.assertEqual(len(image_parts), count)
                for part in image_parts:
                    header, body = part["image_url"]["url"].split(",", 1)
                    self.assertEqual(header, "data:image/png;base64")
                    self.assertTrue(base64.b64decode(body, validate=True).startswith(b"\x89PNG\r\n\x1a\n"))
        a = bench.request("mixed", images, 0)["messages"][0]["content"]
        b = bench.request("mixed", images, 1)["messages"][0]["content"]
        self.assertEqual(a[0], b[0])
        self.assertEqual(a[1:], b[:0:-1])

    def test_dual_context_manifest_requires_distinct_batch_markers_and_256k(self):
        with redirect_stdout(io.StringIO()) as out, patch.object(bench, "load_hos") as runtime:
            self.assertEqual(bench.main(["--working-context", "--slots", "2", "--speculative", "mtp"]), 0)
        runtime.assert_not_called()
        cases = json.loads(out.getvalue())["cases"]
        first, second = "working_visual_recall", bench.DUAL_RECALL
        for case, other in ((first, second), (second, first)):
            prompt = bench.request(case, {}, 1)["messages"][0]["content"]
            self.assertEqual(prompt.count(cases[case]["batch"]), 1)
            self.assertNotIn(cases[other]["batch"], prompt)
            wrong_reply = json.dumps(cases[other])
            self.assertFalse(bench.score(wrong_reply, cases[case])["facts"]["batch"])
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            bench.main(["--working-context", "--context", "524288", "--slots", "2", "--speculative", "mtp"])

    def test_exact_facts_reject_duplicate_keys_extra_keys_and_wrong_types(self):
        expected = {"active": 1, "status": "READY"}
        for raw, earned, valid in ((json.dumps(expected), 2, True), ('{"active":true,"status":"READY"}', 1, True),
                                   ('{"active":1.0,"status":"READY"}', 1, True), ('{"active":1,"status":"ready"}', 1, True),
                                   ('{"active":0,"active":1,"status":"READY"}', 0, False),
                                   ('{"active":1,"status":"READY","extra":3}', 0, False), ("not JSON", 0, False)):
            with self.subTest(raw=raw):
                result = bench.score(raw, expected)
                self.assertEqual((result["earned"], result["possible"], result["format_valid"]), (earned, 2, valid))
        bad = {"choices": [{"finish_reason": "length", "message": {"content": '{"status":"route-ok"}'}}]}
        self.assertEqual(bench.score_response("text", bad)["earned"], 0)

    def test_native_candidate_requires_exact_vision_identity_and_existing_lease(self):
        props = {"model_alias": "hos-qwen4", "model_path": "/models/q8.gguf", "total_slots": 2,
                 "default_generation_settings": {"n_ctx": 524288}, "modalities": {"vision": True},
                 "build_info": "gufo 0.41.0"}
        bench.validate_props(props, 524288, 2, "/models/q8.gguf")
        for change in ({"model_alias": "other"}, {"model_path": "/models/q4.gguf"}, {"total_slots": 1},
                       {"default_generation_settings": {"n_ctx": 262144}}, {"modalities": {"vision": False}},
                       {"build_info": "gufo 0.41.01"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                bench.validate_props(dict(props, **change), 524288, 2, "/models/q8.gguf")
        launch = [b"--speculative", b"mtp", b"--mmproj", b"/models/mmproj.gguf"]
        bench.validate_launch(launch, "mtp", "/models/mmproj.gguf")
        bench.validate_launch([*launch, b"--cache-ram-bytes", b"off"], "mtp", "/models/mmproj.gguf", caches_disabled=True)
        for cache in ([], [b"--cache-ram-bytes", b"8589934592"],
                      [b"--cache-ram-bytes", b"off", b"--cache-disk", b"/cache"]):
            with self.subTest(cache=cache), self.assertRaisesRegex(ValueError, "disabled RAM and SSD"):
                bench.validate_launch([*launch, *cache], "mtp", "/models/mmproj.gguf", caches_disabled=True)
        with self.assertRaises(ValueError):
            bench.validate_launch([b"--speculative", b"mtp", b"--mmproj"], "mtp", "/models/mmproj.gguf")
        no_lease = SimpleNamespace(require_exclusive_experiment_fds=lambda: (_ for _ in ()).throw(RuntimeError()))
        with patch.object(bench.subprocess, "check_output") as systemctl, self.assertRaisesRegex(ValueError, "exclusive"):
            bench.verify_candidate(no_lease, None)
        systemctl.assert_not_called()

    def test_transport_uses_chat_route_and_loopback_png(self):
        seen = []

        class Capture(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                content = json.dumps({"choices": [{"finish_reason": "stop", "message": {
                    "content": json.dumps(bench.CASES["mixed"][2])}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Capture) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            worker.start()
            try:
                with patch.object(bench, "GUFO", ("127.0.0.1", server.server_port)):
                    status, reply = bench.post(bench.request("mixed", bench.load_images(), 0), timeout=1)
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual((status, bench.score_response("mixed", reply)["earned"]), (200, 3))
        self.assertEqual(seen[0][0], "/v1/chat/completions")
        self.assertEqual(len(seen[0][1]["messages"][0]["content"]), 3)

    def test_two_slots_run_text_and_mixed_together_and_refuse_stale_epoch(self):
        args = SimpleNamespace(rounds=1, slots=2, context=524288, speculative="dflash2", invocation="a" * 32)
        hos = SimpleNamespace(mem_available_gib=lambda: 32, gufo_service_epoch=lambda: ("active", args.invocation))
        together = threading.Barrier(2)

        def fake_post(payload):
            content = payload["messages"][0]["content"]
            text = content if isinstance(content, str) else content[0]["text"]
            name, case = next((name, case) for name, case in bench.CASES.items() if text.startswith(case[1]))
            if name in ("mixed", "text"):
                together.wait(timeout=1)
            return 200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(case[2])}}]}

        with patch.object(bench, "post", side_effect=fake_post):
            result = bench.run(hos, args, bench.load_images(), 16)
        self.assertTrue(result["passed"])
        self.assertEqual(sum(case["earned"] for case in result["results"]), 14)
        hos.gufo_service_epoch = lambda: ("active", "b" * 32)
        with patch.object(bench, "post") as no_request, self.assertRaises(RuntimeError):
            bench.run(hos, args, bench.load_images(), 16)
        no_request.assert_not_called()

    def test_sustained_pairs_keep_exact_history_and_stop_after_failed_turn(self):
        args = SimpleNamespace(sustained=True, slots=1, context=262144, speculative="mtp", invocation="a" * 32)
        hos = SimpleNamespace(mem_available_gib=lambda: 32, gufo_service_epoch=lambda: ("active", args.invocation))
        images = bench.load_images()
        cases = bench.CASES | bench.FOLLOWUPS
        posted = []

        def fake_post(payload):
            posted.append(payload)
            content = payload["messages"][-1]["content"]
            text = content if isinstance(content, str) else content[0]["text"]
            case = next(case for case in cases.values() if text.startswith(case[1]))
            return 200, {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(case[2])}}]}

        with patch.object(bench, "post", side_effect=fake_post):
            result = bench.run(hos, args, images, 16)
        self.assertTrue(result["passed"])
        self.assertEqual([row["case"] for row in result["results"]], [name for pair in bench.SUSTAINED_PAIRS for name in pair])
        self.assertEqual([row["new_images"] for row in result["results"]], [2, 0, 1, 0, 1, 0])
        self.assertEqual([row["history_messages"] for row in result["results"]], [0, 2, 4, 6, 8, 10])
        self.assertEqual(sum(row["earned"] for row in result["results"]), 14)
        self.assertTrue(all(len(json.dumps(payload).encode()) <= 256 << 10 for payload in posted))
        for previous, current in zip(posted, posted[1:]):
            self.assertEqual(previous["messages"], current["messages"][:-2])
            self.assertEqual(current["messages"][-2]["role"], "assistant")
        with patch.object(bench, "post", return_value=(200, {"choices": []})) as reject:
            self.assertFalse(bench.run(hos, args, images, 16)["passed"])
            reject.assert_called_once()
        hos.mem_available_gib = lambda: 15
        with patch.object(bench, "post") as no_request, self.assertRaises(RuntimeError):
            bench.run(hos, args, images, 16)
        no_request.assert_not_called()

    def test_opencode_receipt_requires_same_session_and_single_text_step(self):
        session = "ses_private"
        events = [{"type": "step_start", "sessionID": session, "part": {}},
                  {"type": "text", "sessionID": session, "part": {"text": '{"queued":3,"met_target":true}'}},
                  {"type": "step_finish", "sessionID": session, "part": {"reason": "stop", "tokens": {"input": 40, "output": 6}}}]
        packet = lambda rows: "\n".join(json.dumps(row) for row in rows).encode()
        observed, answer = bench.opencode_receipt(packet(events), session)
        self.assertEqual(observed, session)
        self.assertEqual(bench.score_response("mixed_followup", answer)["earned"], 2)
        with self.assertRaises(ValueError):
            bench.opencode_receipt(packet(events), "another_session")
        with self.assertRaises(ValueError):
            bench.opencode_receipt(packet([events[0], {**events[1], "type": "tool_use"}, events[2]]), session)

    def test_opencode_uses_native_json_constraint_with_pinned_attachments(self):
        payload = bench.request("mixed", bench.load_images(), 0)
        with TemporaryDirectory() as temporary, patch.object(bench.subprocess, "run") as execute:
            execute.return_value.returncode = 1
            native = bench.OpenCodeSession(Path("/opencode-fixture"), Path(temporary), 18080, 524288)
            self.assertEqual(native.reply(payload), (None, None))
            command, = execute.call_args.args
            config = json.loads(execute.call_args.kwargs["env"]["OPENCODE_CONFIG_CONTENT"])
            model = config["providers"]["hos-gpu"]["models"]["worker"]
            self.assertEqual(model["limit"]["context"], 524288)
            self.assertEqual(model["body"]["response_format"], payload["response_format"])
            self.assertEqual(model["body"]["seed"], payload["seed"])
            self.assertEqual(model["body"]["stream_options"], {"include_usage": True})
            self.assertEqual(config["agents"]["vision-check"]["steps"], 2)
            self.assertEqual(command.count("--file"), 2)

    def test_vision_relay_records_stop_length_and_missing_terminal_separately(self):
        expected = {**bench.request("mixed", bench.load_images(), 0), "reasoning_budget_tokens": 1024}
        outgoing = {**expected, "stream": True, "stream_options": {"include_usage": True}}
        encoded = json.dumps(outgoing).encode()
        for finish, done, usage, expected_error in (
                ("stop", True, True, None), ("length", True, True, "native_finish_length"),
                ("stop", False, True, "truncated_stream"), (None, True, True, "native_finish_missing"),
                ("stop", True, False, "native_usage_missing")):
            with self.subTest(finish=finish, done=done, usage=usage):
                output = 2048 if finish == "length" else 10
                raw = self.native_stream(finish, done=done, completion=output, usage=usage)
                with patch.object(bench.WIRE, "post", return_value=raw) as upstream, bench.vision_relay(18080, expected) as relay:
                    status, delivered = self.send_chat(relay.server_port, encoded)
                    retry, _ = self.send_chat(relay.server_port, encoded)
                    self.assertEqual(retry, 409)
                upstream.assert_called_once_with(18080, bench.ROUTE, encoded, 85, max_request=bench.WIRE_LIMIT)
                report = relay.evidence
                self.assertEqual((report["attempted_posts"], report["native_requests"]), (2, 1))
                self.assertTrue(report["duplicate_request"])
                self.assertEqual(report["finish_reason"], finish)
                self.assertEqual(report["stream_done"], done)
                self.assertEqual(report["error"], expected_error)
                if finish is not None and done and usage:
                    self.assertEqual(delivered, raw)
                    self.assertEqual((report["completion_tokens"], status), (output, 200))
                else:
                    self.assertEqual(status, 502)

    def test_relay_refuses_unmatched_history_without_opening_native_connection(self):
        expected = bench.request("mixed", bench.load_images(), 0)
        changed = {**expected, "stream": True, "stream_options": {"include_usage": True},
                   "messages": [*expected["messages"], {"role": "assistant", "content": "Unapproved fixture suffix"}]}
        with patch.object(bench.WIRE, "post") as upstream, bench.vision_relay(18080, expected) as relay:
            status, _ = self.send_chat(relay.server_port, json.dumps(changed).encode())
        upstream.assert_not_called()
        self.assertEqual(status, 400)
        self.assertEqual(relay.evidence["error"], "request_scope_mismatch")
        self.assertEqual(relay.evidence["native_requests"], 0)

    def test_working_relay_counts_exact_native_body_and_refuses_parity_or_scope_errors(self):
        seed, recall = bench.WORKING_PROFILES[262144]["cases"]
        ack = json.dumps(bench.WORKING_CASES[seed][2])
        payload = bench.request(recall, bench.load_images(), 1)
        payload["messages"] = [bench.request(seed, bench.load_images(), 0)["messages"][0],
                               {"role": "assistant", "content": ack}, *payload["messages"]]
        outgoing = {**payload, "stream": True, "stream_options": {"include_usage": True}}
        encoded = json.dumps(outgoing).encode()
        self.assertGreater(len(encoded), bench.WIRE_LIMIT)
        self.assertLess(len(encoded), bench.WORKING_WIRE_LIMIT)
        self.assertEqual(outgoing["messages"][-1]["content"].count(" note"), 100000)
        for count, native, status, error, calls in (
                (101327, 101327, 200, None, 2),
                (101327, 101328, 502, "working_context_count_mismatch", 2),
                (94999, 101327, 400, "working_context_out_of_range", 1)):
            with self.subTest(count=count, native=native):
                count_body = json.dumps({"object": "response.input_tokens", "input_tokens": count}).encode()
                stream = self.native_stream("stop", prompt=native)
                with patch.object(bench.WIRE, "post", side_effect=[count_body, stream]) as upstream, \
                        bench.vision_relay(18080, payload, count_context=262144) as relay:
                    self.assertEqual(self.send_chat(relay.server_port, encoded, timeout=5)[0], status)
                observed = [call.args[1:3] for call in upstream.call_args_list]
                self.assertEqual(observed, [(bench.WIRE.COUNT_ROUTE, encoded), (bench.ROUTE, encoded)][:calls])
                self.assertEqual(relay.evidence["error"], error)
                self.assertEqual(relay.evidence["counted_prompt_tokens"], count)

        for index, change in (
                (0, {"role": "user", "content": outgoing["messages"][0]["content"][:1]}),
                (1, {"role": "assistant", "content": ack, "reasoning_content": "Vision facts in prior reasoning"}),
                (2, {"role": "user", "content": outgoing["messages"][0]["content"]})):
            with self.subTest(index=index):
                messages = list(outgoing["messages"])
                messages[index] = change
                with patch.object(bench.WIRE, "post") as upstream, \
                        bench.vision_relay(18080, payload, count_context=262144) as relay:
                    body = json.dumps({**outgoing, "messages": messages}).encode()
                    self.assertEqual(self.send_chat(relay.server_port, body, timeout=5)[0], 400)
                upstream.assert_not_called()
                self.assertEqual(relay.evidence["error"], "request_scope_mismatch")

    def test_high_working_recall_markers_bounds_and_count_parity(self):
        profile = bench.WORKING_PROFILES[bench.HIGH_CONTEXT]
        seed, recall = profile["cases"]
        images = bench.load_images()
        payload = bench.request(recall, images, 1)
        prompt = payload["messages"][0]["content"]
        head, region, tail = prompt.partition("\naudit_region=amber-472\n")
        middle, batch, end = tail.partition("\narchive_batch=indigo-825\n")
        self.assertEqual([part.count(" note") for part in (head, middle, end)], [80000, 160000, 80000])
        self.assertTrue(region and batch and "HOS-VS-27" not in prompt)
        self.assertEqual(set(bench.WORKING_CASES[recall][2]), {"receipt", "warm_ms", "audit_region", "archive_batch"})
        payload["messages"][:0] = [bench.request(seed, images, 0)["messages"][0],
                                  {"role": "assistant", "content": json.dumps(bench.WORKING_CASES[seed][2])}]
        raw = json.dumps({**payload, "stream": True, "stream_options": {"include_usage": True}}).encode()
        self.assertGreater(len(raw), bench.WORKING_WIRE_LIMIT)
        self.assertLess(len(raw), profile["wire_limit"])
        for count, native, status, error in ((300000, 300000, 200, None), (350000, 350000, 200, None),
                                              (299999, 300000, 400, "working_context_out_of_range"),
                                              (350001, 350001, 400, "working_context_out_of_range"),
                                              (320000, 319999, 502, "working_context_count_mismatch")):
            count_body = json.dumps({"object": "response.input_tokens", "input_tokens": count}).encode()
            with self.subTest(count=count, native=native):
                with patch.object(bench.WIRE, "post", side_effect=[count_body, self.native_stream("stop", prompt=native)]) as upstream, \
                        bench.vision_relay(18080, payload, count_context=bench.HIGH_CONTEXT) as relay:
                    self.assertEqual(self.send_chat(relay.server_port, raw)[0], status)
                self.assertEqual(relay.evidence["error"], error)
                self.assertEqual(relay.evidence["request_body_bytes"], len(raw))
                calls = [(bench.WIRE.COUNT_ROUTE, raw, 10)]
                if status != 400:
                    calls.append((bench.ROUTE, raw, profile["generation_timeout"]))
                self.assertEqual([call.args[1:] for call in upstream.call_args_list], calls)

        with redirect_stdout(io.StringIO()) as out, patch.object(bench, "load_hos") as runtime:
            self.assertEqual(bench.main(["--working-context", "--context", "524288", "--speculative", "mtp"]), 0)
        runtime.assert_not_called()
        self.assertEqual(json.loads(out.getvalue())["count_target_tokens"], [300000, 350000])

    @unittest.skipUnless(os.environ.get("HOS_TEST_OPENCODE"), "set HOS_TEST_OPENCODE to a local OpenCode V2 executable")
    def test_working_context_with_real_opencode_and_scripted_provider(self):
        for context, counted in ((262144, 101327), (bench.HIGH_CONTEXT, 321658)):
            with self.subTest(context=context):
                self.check_working_context(context, counted)

    @unittest.skipUnless(os.environ.get("HOS_TEST_OPENCODE"), "set HOS_TEST_OPENCODE to a local OpenCode V2 executable")
    def test_dual_counted_recall_observes_two_native_slots_and_checks_each_session(self):
        counted = 101327
        context = 262144
        recall_cases = ("working_visual_recall", bench.DUAL_RECALL)
        args = SimpleNamespace(working_context=True, context=context, slots=2, speculative="mtp",
                               invocation="f" * 32, reasoning_budget_tokens=1024)
        runtime = bench.load_hos()
        runtime.mem_available_gib = lambda: 60
        runtime.gufo_service_epoch = lambda: ("active", args.invocation)
        lock, sampled = threading.Lock(), threading.Event()
        active = 0
        counted_bodies = set()
        recall_bodies = set()

        def telemetry(path):
            if path == "/metrics":
                return 200, b"llamacpp:requests_deferred 0\n"
            with lock:
                if active == 2:
                    sampled.set()
                return 200, json.dumps([{"is_processing": i < active} for i in range(2)]).encode()

        runtime.gufo_probe = telemetry

        class Capture(BaseHTTPRequestHandler):
            def do_POST(self):
                nonlocal active
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                recall = next((name for name in recall_cases if bench.WORKING_CASES[name][2]["batch"].encode() in raw), None)
                if self.path == bench.WIRE.COUNT_ROUTE:
                    counted_bodies.add(raw)
                    content_type = "application/json"
                    body = json.dumps({"object": "response.input_tokens", "input_tokens": counted}).encode()
                else:
                    if recall:
                        recall_bodies.add(raw)
                        with lock:
                            active += 1
                        try:
                            if not sampled.wait(5):
                                self.send_error(504)
                                return
                        finally:
                            with lock:
                                active -= 1
                    answer = json.dumps(bench.WORKING_CASES[recall or "working_image_seed"][2])
                    content_type = "text/event-stream"
                    body = VisionFixture.native_stream("stop", prompt=counted if recall else 1196, answer=answer)
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        with TemporaryDirectory() as state, ThreadingHTTPServer(("127.0.0.1", 0), Capture) as server:
            sessions = []
            for name in ("first", "second"):
                root = Path(state, name)
                root.mkdir()
                sessions.append(bench.OpenCodeSession(Path(os.environ["HOS_TEST_OPENCODE"]), root, server.server_port,
                                                      context, working_context=True))
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            worker.start()
            try:
                result = bench.run(runtime, args, bench.load_images(), 16, sessions[0], peer=sessions[1])
            finally:
                server.shutdown()
                worker.join()
        self.assertTrue(result["passed"], result)
        self.assertTrue(result["distinct_sessions"])
        self.assertEqual(result["peak_processing_slots"], 2)
        self.assertEqual(result["initial_slots"], result["final_slots"])
        self.assertEqual(counted_bodies, recall_bodies)
        self.assertEqual(len(recall_bodies), 2)
        self.assertEqual([(row["session"], row["earned"]) for row in result["results"]], [(1, 1), (2, 1), (1, 3), (2, 3)])
        self.assertEqual([row["case"] for row in result["results"][-2:]], list(recall_cases))

    def check_working_context(self, context, counted):
        seen = []
        args = SimpleNamespace(working_context=True, context=context, slots=1, speculative="mtp",
                               invocation="f" * 32, reasoning_budget_tokens=1024)
        names = bench.WORKING_PROFILES[context]["cases"]
        runtime = bench.load_hos()
        runtime.mem_available_gib = lambda: 60
        runtime.gufo_service_epoch = lambda: ("active", args.invocation)
        idle = {"/slots": b'[{"is_processing":false}]', "/metrics": b"llamacpp:requests_deferred 0\n"}
        runtime.gufo_probe = lambda path: (200, idle[path])

        class Capture(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append((self.path, raw))
                is_seed = len(seen) == 1
                if self.path == bench.WIRE.COUNT_ROUTE:
                    content_type = "application/json"
                    body = json.dumps({"object": "response.input_tokens", "input_tokens": counted}).encode()
                else:
                    content_type = "text/event-stream"
                    answer = json.dumps(bench.WORKING_CASES[names[0 if is_seed else 1]][2])
                    body = VisionFixture.native_stream("stop", prompt=1196 if is_seed else counted, answer=answer)
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        with TemporaryDirectory() as state, ThreadingHTTPServer(("127.0.0.1", 0), Capture) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
            worker.start()
            try:
                session = bench.OpenCodeSession(Path(os.environ["HOS_TEST_OPENCODE"]), Path(state), server.server_port,
                                                context, working_context=True)
                result = bench.run(runtime, args, bench.load_images(), 16, session)
            finally:
                server.shutdown()
                worker.join()
        self.assertTrue(result["passed"], result)
        self.assertEqual([path for path, _ in seen], [bench.ROUTE, bench.WIRE.COUNT_ROUTE, bench.ROUTE])
        self.assertEqual(seen[1][1], seen[2][1])
        self.assertEqual(result["initial_slots"], result["final_slots"])
        self.assertEqual(result["results"][-1]["native_chat"]["prompt_tokens"], counted)
        self.assertEqual([(row["earned"], row["history_messages"], row["new_images"]) for row in result["results"]],
                         [(1, 0, 2), (len(bench.WORKING_CASES[names[-1]][2]), 2, 0)])

    @staticmethod
    def native_stream(finish, *, done=True, prompt=100, completion=10, usage=True, answer="{}"):
        choices = [{"index": 0, "finish_reason": finish, "delta": {"content": answer}}]
        frames = [{"choices": choices}]
        if usage:
            frames.append({"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                                                    "total_tokens": prompt + completion}})
        metadata = {"id": "chatcmpl-fixture", "object": "chat.completion.chunk", "created": 1, "model": bench.MODEL}
        raw = b"".join(b"data: " + json.dumps({**metadata, **frame}).encode() + b"\n\n" for frame in frames)
        return raw + (b"data: [DONE]\n\n" if done else b"")

    @staticmethod
    def send_chat(port, raw, *, timeout=1):
        connection = HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            connection.request("POST", bench.ROUTE, body=raw, headers={"Content-Type": "application/json"})
            reply = connection.getresponse()
            return reply.status, reply.read()
        finally:
            connection.close()
