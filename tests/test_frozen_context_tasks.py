"""Check the frozen read-only campaign and the existing strict evaluator together."""

import collections
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FREEZE = ROOT / "context/eval/freeze_hos_tasks.py"
EVAL = ROOT / "scripts/hos-context-eval"


class FrozenTasks(unittest.TestCase):
    def command(self, *args):
        return json.loads(subprocess.check_output([sys.executable, *args], cwd=ROOT, text=True, timeout=30))

    def prepare(self, root, *args):
        protocol = root / "protocol.txt"
        protocol.write_text("Synthetic protocol for schema verification. No workload executed.\n")
        frozen = root / "campaign"
        receipt = self.command(FREEZE, "prepare", "--repository", ROOT, "--protocol", protocol, "--output", frozen,
                               "--model", "fixture-model", "--supervisor", "fixture", "--arm", "baseline",
                               "--arm", "memory", *args)
        return frozen, receipt

    def test_strict_manifest_counterbalances_twenty_tasks_with_stable_identity(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            frozen, receipt = self.prepare(root)
            raw = (frozen / "manifest.json").read_bytes()
            manifest = json.loads(raw)
            self.assertEqual(receipt["manifest_sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(len(manifest["pairs"]), 20)
            self.assertEqual(collections.Counter(tuple(spec["order"]) for spec in manifest["pairs"]),
                             {("baseline", "memory"): 10, ("memory", "baseline"): 10})
            runs, reviews, categories = [], [], collections.Counter()
            for spec in manifest["pairs"]:
                prompt = (frozen / "prompts" / f"{spec['task']}.txt").read_bytes()
                rubric = (frozen / "checks" / f"{spec['task']}.json").read_bytes()
                categories[json.loads(rubric)["category"]] += 1
                self.assertEqual(hashlib.sha256(prompt).hexdigest(), spec["prompt_sha256"])
                self.assertEqual(hashlib.sha256(rubric).hexdigest(), spec["acceptance_sha256"])
                for position, arm in enumerate(spec["order"], start=1):
                    run_id = f"{spec['task']}-{arm}"
                    result = hashlib.sha256(run_id.encode()).hexdigest()
                    keys = ("task", "replicate", "supervisor", "model", "revision", "cold_or_warm", "prompt_sha256")
                    runs.append(dict({key: spec[key] for key in keys}, run_id=run_id, arm=arm, position=position,
                                     result_sha256=result, wall_s=1, usage_source="synthetic-schema-test",
                                     input_uncached=1, cache_read=0, cache_write=0, output=1, retries=0,
                                     manual_handover_tokens=0))
                    reviews.append(dict(run_id=run_id, result_sha256=result, reviewer="fixture-checker",
                                        acceptance_source="synthetic-schema-test", acceptance_sha256=spec["acceptance_sha256"],
                                        accepted=True, evidence_correct=spec["evidence_total"]))
            self.assertEqual(categories, {"navigation": 5, "triage": 5, "review": 5, "transfer": 5})
            for file, records in (("runs.jsonl", runs), ("reviews.jsonl", reviews)):
                (root / file).write_text("".join(json.dumps(row) + "\n" for row in records))
            report = self.command(EVAL, root / "runs.jsonl", "--campaign", frozen / "manifest.json",
                                  "--campaign-sha256", receipt["manifest_sha256"], "--acceptance", root / "reviews.jsonl")
            self.assertEqual(report["campaign"]["distinct_tasks"], 20)
            self.assertEqual(report["campaign"]["run_records"], 40)

    def test_grade_requires_correct_typed_values_and_cites_pinned_lines(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            frozen, _ = self.prepare(root)
            check = frozen / "checks/triage-cache-fallback.json"
            rubric = json.loads(check.read_text())
            result = root / "result.json"
            claims = {}
            for key, spec in rubric["claims"].items():
                source = subprocess.check_output(["git", "show", f"{rubric['revision']}:{spec['path']}"],
                                                 text=True, cwd=ROOT, timeout=5).splitlines()
                line = next(number for number, line in enumerate(source, 1) if spec["anchor"] in line)
                claims[key] = {"value": spec["value"], "path": spec["path"], "line": line}

            def grade():
                result.write_text(json.dumps(claims))
                return self.command(FREEZE, "grade", "--repository", ROOT, "--check", check, "--result", result,
                                    "--run-id", "schema-check", "--reviewer", "fixture-checker")

            accepted = grade()
            self.assertTrue(accepted["accepted"])
            self.assertEqual(accepted["result_sha256"], hashlib.sha256(result.read_bytes()).hexdigest())
            self.assertEqual(accepted["acceptance_sha256"], hashlib.sha256(check.read_bytes()).hexdigest())
            claims["cached_tokens"]["value"] = "120"
            denied = grade()
            self.assertFalse(denied["accepted"])
            self.assertEqual(denied["evidence_correct"], 2)
            claims["cached_tokens"]["line"] = 1
            self.assertEqual(grade()["evidence_correct"], 1)
