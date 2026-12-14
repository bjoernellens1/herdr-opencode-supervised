import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch


with patch.object(sys, "path", [str(Path(__file__).parent / "fixtures"), *sys.path]):
    import private_claude_ordinary_npu as fixture
    import private_codex_ordinary_npu as codex


class OrdinaryClaudeNpuTests(unittest.TestCase):
    def test_codex_slot_identity_cannot_use_claude_authority(self):
        checkout = Path("/fixture/worker")
        scope = codex.WORKER_SCOPE
        request = {"core": "fixture-core", "holder": scope["holder"], "generation": 3,
                   "profile": "light", "task": fixture.PROMPT}
        labels = {"hos-project": scope["project"], "hos-action": scope["action"],
                  "hos-worktree": hashlib.sha256(bytes(checkout)).hexdigest()}
        worker = {"state": "live", "cwd": str(checkout), "labels": labels}

        def native(*args):
            if args[0] == "ls":
                return {"terminals": [{"name": fixture.WORKER, "address": "t1"}]}
            self.assertEqual(args, ("get", "t1"))
            return {**worker, "argv": ["--request=" + json.dumps(request)]}

        self.assertEqual(fixture.attested_worker(native, request["core"], checkout, **scope)["labels"], labels)
        request["holder"] = "claude:private-resume"
        with self.assertRaisesRegex(RuntimeError, "approved profile or generation"):
            fixture.attested_worker(native, request["core"], checkout, **scope)

    def test_inventory_allows_a_larger_bounded_model_response(self):
        inventory = {"data": [{"id": fixture.MODEL}, {"id": "m" * 10000}]}
        payload = json.dumps(inventory).encode()
        response = MagicMock(status=200)
        response.read.side_effect = lambda limit: payload[:limit]
        with patch.object(fixture.http.client, "HTTPConnection") as connector:
            connector.return_value.getresponse.return_value.__enter__.return_value = response
            with self.assertRaisesRegex(RuntimeError, "/v1/models exceeded 8192 bytes"):
                fixture.request(18081, "/v1/models", 4)
            self.assertEqual(fixture.request(18081, "/v1/models", 4, bound=1024 * 1024), inventory)

    def test_auxiliary_retry_does_not_count_as_a_task_step(self):
        def metric(status, cap=None, effort=None, source="agent"):
            return {"status": status, "req_output_limit": cap, "req_reasoning_effort": effort, "source": source}

        step = metric(200, 2048)
        retry = metric(400, effort="low")
        recovered = metric(200)
        self.assertEqual(fixture.request_breakdown([step, retry, recovered, step], 2),
                         {"gateway_npu_requests": 4, "unclassified_ancillary_requests": 2, "ancillary_retry": True})
        for rows in ([step, retry, step], [step, metric(400, 2048), recovered],
                     [step, recovered, step, metric(200, source="foreign")], [step, step, step]):
            with self.subTest(rows=rows), self.assertRaisesRegex(RuntimeError, "unexpected native requests"):
                fixture.request_breakdown(rows, 2)
