from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import runpy
import threading
import unittest


FIXTURE = Path(__file__).resolve().parents[1] / "docs" / "bench" / "gufo-structured-proposals.py"
BENCH = runpy.run_path(str(FIXTURE))
APPROVAL, OBSERVED = BENCH["APPROVAL"], BENCH["OBSERVED"]
ARGS = APPROVAL["args"]
ARGS_TEXT = json.dumps(ARGS)
FAIL = BENCH["FAIL"]


def frame(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def stream(events, done=True):
    data = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
    return data + (b"data: [DONE]\n\n" if done else b"")


def json_output(text=ARGS_TEXT, finish="stop", done=True):
    return stream([frame({"reasoning_content": "private reasoning"}), frame({"content": text[:17]}),
                   frame({"content": text[17:]}), frame({}, finish), {"choices": [], "usage": {}}], done)


def tool_begin(arguments="", name=BENCH["TOOL"]):
    return {"index": 0, "id": "call_fixture1", "type": "function", "function": {"name": name, "arguments": arguments}}


def tool_output():
    return stream([frame({"tool_calls": [tool_begin(ARGS_TEXT[:19])]}),
                   frame({"tool_calls": [{"index": 0, "function": {"arguments": ARGS_TEXT[19:]}}]}),
                   frame({}, "tool_calls"), {"choices": [], "usage": {}}])


class FixtureBackend(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, data))
        arm = "unsupported_field" if "logit_bias" in data else "strict_function" if "tools" in data else "strict_json"
        status, content_type, response = self.server.replies[arm]
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        try:
            self.wfile.write(response)
        except (BrokenPipeError, ConnectionResetError):
            pass


class StructuredProposal(unittest.TestCase):
    def setUp(self):
        self.backend = ThreadingHTTPServer(("127.0.0.1", 0), FixtureBackend)
        self.backend.requests = []
        self.backend.replies = {
            "strict_function": (200, "text/event-stream", tool_output()),
            "strict_json": (200, "text/event-stream", json_output()),
            "unsupported_field": (400, "application/json", b'{"error":{"message":"private unsupported field"}}'),
        }
        thread = threading.Thread(target=self.backend.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(self.backend.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.backend.shutdown)

    def qualify(self, expected):
        with redirect_stdout(io.StringIO()) as capture:
            status = BENCH["main"](["--port", str(self.backend.server_port)])
        self.assertEqual(status, expected)
        self.assertNotIn("private", capture.getvalue())
        self.assertNotIn(ARGS["task"], capture.getvalue())
        return json.loads(capture.getvalue())["cases"]

    def test_strict_tool_and_json_arms_use_the_managed_spawn_schema(self):
        result = self.qualify(0)
        self.assertEqual([x["status"] for x in result],
                         ["validated_fixture_proposal", "validated_fixture_proposal", "unsupported_field_rejected"])
        self.assertEqual(result[-1]["http_status"], 400)
        self.assertTrue(all(path == "/v1/chat/completions" for path, _ in self.backend.requests))
        tool, schema, unsupported = [request for _, request in self.backend.requests]
        definition = tool["tools"][0]["function"]
        response_format = schema["response_format"]["json_schema"]
        self.assertIs(definition["strict"], True)
        self.assertIs(response_format["strict"], True)
        self.assertEqual(tool["tool_choice"], "auto")
        self.assertNotIn("parallel_tool_calls", tool)
        self.assertEqual(definition["parameters"], response_format["schema"])
        self.assertEqual(set(definition["parameters"]["required"]), set(ARGS))
        self.assertEqual(unsupported, {**schema, "logit_bias": {"1": 1}})

    def test_rejection_has_no_unconstrained_retry(self):
        self.backend.replies["strict_function"] = (400, "application/json", b'{"error":"private strict error"}')
        self.assertEqual(self.qualify(1), [{"case": "strict_function", "http_status": 400, "status": "http_error"}])
        self.assertEqual(len(self.backend.requests), 1)

    def test_provider_accepting_the_unsupported_field_fails(self):
        self.backend.replies["unsupported_field"] = self.backend.replies["strict_json"]
        self.assertEqual(self.qualify(1)[-1]["status"], "unsupported_field_accepted")

    def test_semantically_unapproved_but_schema_valid_results_are_refused(self):
        validate = BENCH["validate_proposal"]
        for field in ("project", "holder", "generation", "state"):
            with self.subTest(field=field), self.assertRaisesRegex(FAIL, "ownership_changed"):
                validate(ARGS, APPROVAL, {**OBSERVED, field: "foreign"})
        with self.assertRaisesRegex(FAIL, "revision_changed"):
            validate({**ARGS, "expected_head": "a" * 40}, APPROVAL, OBSERVED)
        with self.assertRaisesRegex(FAIL, "revision_changed"):
            validate(ARGS, APPROVAL, {**OBSERVED, "head": "b" * 40})
        with self.assertRaisesRegex(FAIL, "duplicate_action"):
            validate(ARGS, APPROVAL, {**OBSERVED, "consumed": [ARGS["action_id"]]})
        with self.assertRaisesRegex(FAIL, "proposal_not_approved"):
            validate({**ARGS, "role": "implementer"}, APPROVAL, OBSERVED)
        with self.assertRaisesRegex(FAIL, "invalid_proposal_schema"):
            validate({**ARGS, "cwd": "/unapproved"}, APPROVAL, OBSERVED)
        self.backend.replies["strict_json"] = (200, "text/event-stream", json_output(json.dumps({
            **ARGS, "task": "Review a different task.",
        })))
        self.assertEqual(self.qualify(1)[-1]["status"], "proposal_not_approved")
        self.assertEqual(len(self.backend.requests), 2)

    def test_truncated_or_duplicate_json_never_becomes_a_proposal(self):
        parse = BENCH["streamed_proposal"]
        for data, error in (
            (json_output(done=False), "truncated_stream"),
            (json_output(finish="length"), "truncated_generation"),
            (json_output(text=ARGS_TEXT[:-1]), "invalid_proposal_json"),
            (json_output(text=ARGS_TEXT[:-1] + ', "role": "implementer"}'), "invalid_proposal_json"),
            (stream([frame({"content": ARGS_TEXT})]), "missing_finish"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(FAIL, error):
                parse(data, expect_tool=False)

    def test_duplicate_or_wrong_tool_calls_are_refused(self):
        parse = BENCH["streamed_proposal"]
        other = {**tool_begin(), "index": 1}
        for events, error in (
            ([frame({"tool_calls": [tool_begin(), other]})], "unexpected_tool_call"),
            ([frame({"tool_calls": [other]})], "duplicate_tool_call"),
            ([frame({"tool_calls": [tool_begin()]}), frame({"tool_calls": [tool_begin()]})], "duplicate_tool_call"),
            ([frame({"tool_calls": [tool_begin(name="foreign_tool")]})], "invalid_tool_call"),
            ([frame({"tool_calls": [tool_begin(ARGS_TEXT)]}), frame({}, "length")], "truncated_generation"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(FAIL, error):
                parse(stream(events), expect_tool=True)
