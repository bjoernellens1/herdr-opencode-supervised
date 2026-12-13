"""Exercise offline collection with synthetic capture artifacts."""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

import test_codex_context_usage as native


COLLECTOR = Path(__file__).resolve().parents[1] / "context/eval/collect_codex_campaign.py"


class CollectCodexCampaign(unittest.TestCase):
    def setUp(self):
        self.fixture = native.CodexUsageIngest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.root = self.fixture.root
        self.captures = self.root / "captures"
        self.captures.mkdir()
        self.output = self.root / "intake.json"

    def attempt(self, name, capture=None, receipt=None, rollout=None):
        path = self.captures / name
        path.mkdir()
        fields = {**self.fixture.metadata, **(capture or {})}
        if receipt is None:
            events = self.fixture.events(self.fixture.usage)
            events[0]["thread_id"] = fields["run_id"]
            receipt = self.fixture.encoded(events)
        fields["receipt_sha256"] = native.sha256(receipt)
        if rollout is not None:
            fields["rollout_sha256"] = native.sha256(rollout)
            (path / "rollout.jsonl").write_bytes(rollout)
        (path / "capture.json").write_text(json.dumps(fields))
        (path / "native.jsonl").write_bytes(receipt)
        (path / "prompt.txt").write_bytes(self.fixture.prompt)
        (path / "result").write_bytes(self.fixture.result)
        return path

    def collect(self, *extra, code=0):
        manifest = self.root / "manifest.json"
        manifest.write_bytes(self.fixture.manifest)
        response = subprocess.run([sys.executable, COLLECTOR, "--captures", self.captures,
                                   "--campaign", manifest, "--campaign-sha256", native.sha256(self.fixture.manifest),
                                   "--output", self.output, *extra], capture_output=True, text=True, timeout=10)
        self.assertEqual(response.returncode, code, response.stderr)
        return json.loads(self.output.read_text())

    def test_partial_and_repeated_intake_with_exact_warm_and_cold_usage(self):
        identity, wire, rollout = self.fixture.warm_fixture()
        cold = self.attempt("cold", {"task": "fixture-1", "run_id": "fixture-1-memory"})
        shutil.copytree(cold, self.captures / "copy")
        warm = self.attempt("warm", identity, self.fixture.encoded(wire), self.fixture.encoded(rollout))
        pending = warm / "rollout.jsonl"
        exact_rollout = pending.read_bytes()
        pending.unlink()
        initial = self.collect()
        self.assertEqual(initial["planned_slots"], 40)
        self.assertEqual(initial["imported_slots"], 1)
        self.assertEqual([attempt["status"] for attempt in initial["attempts"]],
                         ["imported", "duplicate", "incomplete"])

        pending.write_bytes(exact_rollout)
        complete = self.collect()
        self.assertEqual(complete, self.collect())
        self.assertEqual(complete["imported_slots"], 2)
        self.assertEqual([row["input_total"] for row in complete["runs"]], [200, 100])
        self.assertNotIn("score", complete)

    def test_conflicting_native_evidence_is_withheld_for_both_slots(self):
        one = self.attempt("one")
        self.attempt("replay", {"task": "fixture-1", "run_id": "replayed-turn"},
                     (one / "native.jsonl").read_bytes() + b"\n")
        self.attempt("two", {"run_id": "other-turn-for-same-slot"})
        report = self.collect()
        self.assertEqual(report["runs"], [])
        self.assertEqual([attempt["status"] for attempt in report["attempts"]], ["conflict"] * 3)
        self.assertEqual(sum(slot["status"] == "conflict" for slot in report["unresolved_slots"]), 2)

    def test_distinct_warm_turns_on_one_thread_cannot_fill_both_arms(self):
        identity, wire, rollout = self.fixture.warm_fixture()
        receipt, records = self.fixture.encoded(wire), self.fixture.encoded(rollout)
        first = self.attempt("first", identity, receipt, records)
        shutil.copytree(first, self.captures / "retry")
        repeated = self.collect()
        self.assertEqual(repeated["imported_slots"], 1)
        self.assertEqual([attempt["status"] for attempt in repeated["attempts"]], ["imported", "duplicate"])

        baseline = dict(identity, run_id="different-root-turn", arm="baseline", position=1, turn_id="next-turn")
        self.attempt("second", baseline, receipt.replace(b"target-turn", b"next-turn"),
                     records.replace(b"target-turn", b"next-turn"))
        conflict = self.collect()
        self.assertFalse(conflict["runs"])
        self.assertEqual([attempt["status"] for attempt in conflict["attempts"]], ["conflict"] * 3)
        self.assertEqual(sum(slot["status"] == "conflict" for slot in conflict["unresolved_slots"]), 2)
        self.assertNotIn(identity["thread_id"], json.dumps(conflict))
        self.assertNotIn(identity["turn_id"], json.dumps(conflict))

    def test_cold_and_warm_cannot_share_one_thread_across_slots(self):
        identity, wire, rollout = self.fixture.warm_fixture()
        self.attempt("warm", identity, self.fixture.encoded(wire), self.fixture.encoded(rollout))
        events = self.fixture.events(self.fixture.usage)
        events[0]["thread_id"] = identity["thread_id"]
        self.attempt("cold", {"task": "fixture-1", "run_id": "cold-run"}, self.fixture.encoded(events))
        conflict = self.collect()
        self.assertFalse(conflict["runs"])
        self.assertEqual([attempt["status"] for attempt in conflict["attempts"]], ["conflict"] * 2)
        self.assertEqual(sum(slot["status"] == "conflict" for slot in conflict["unresolved_slots"]), 2)

    def test_full_score_requires_independent_matching_grades(self):
        for task_index in range(20):
            task = f"fixture-{task_index}"
            for position, arm in enumerate(("baseline", "memory"), start=1):
                run_id = f"{task}-{arm}"
                self.attempt(run_id, {"task": task, "arm": arm, "position": position, "run_id": run_id})
        report = self.collect()
        self.assertEqual(report["imported_slots"], 40)
        self.assertNotIn("score", report)
        grades = self.root / "grades.jsonl"
        rows = [{"run_id": row["run_id"], "result_sha256": row["result_sha256"], "acceptance_sha256": "c" * 64,
                 "reviewer": "independent", "acceptance_source": "frozen-rubric", "accepted": True,
                 "evidence_correct": 1} for row in report["runs"]]
        grades.write_bytes(self.fixture.encoded(rows[:-1]))
        partial = self.collect("--acceptance", grades, code=1)
        self.assertIn("Missing independent", partial["score_error"])
        self.assertNotIn("score", partial)
        self.assertEqual(partial["runs"], report["runs"])

        grades.write_bytes(self.fixture.encoded(rows))
        scored = self.collect("--acceptance", grades)
        self.assertEqual(scored["score"]["campaign"]["run_records"], 40)
        self.assertNotIn("score_error", scored)

        (self.captures / "interrupted").mkdir()
        unverified = self.collect("--acceptance", grades, code=1)
        self.assertEqual(unverified["imported_slots"], 40)
        self.assertNotIn("score", unverified)
        self.assertIn("incomplete", unverified["score_error"])
