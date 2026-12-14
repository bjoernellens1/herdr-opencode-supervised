import contextlib
from io import StringIO
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "docs/bench"
GEMMA = runpy.run_path(str(BENCH / "mac-gemma-observer.py"))
CASES = BENCH / "mac-ane-cases.json"
COMMON = GEMMA["COMMON"]


def executable(path, text):
    path.write_text(text)
    path.chmod(0o700)
    return path


class PrivateAdmission:
    def __init__(self, path):
        self.lease_path = path
        self.child = None

    def verify_lease(self):
        assert self.lease_path.is_dir()

    def spawn(self, *args, **kwargs):
        assert not self.child_unresolved()
        self.child = subprocess.Popen(*args, **kwargs)
        return self.child

    def child_unresolved(self):
        return self.child is not None and self.child.poll() is None

    @contextlib.contextmanager
    def managed(self):
        self.lease_path.mkdir()
        try:
            yield self
        finally:
            if self.child_unresolved():
                self.child.kill()
                self.child.wait(timeout=5)
            self.lease_path.rmdir()


class GemmaObserverTests(unittest.TestCase):
    def test_exact_frozen_prompts_and_raw_answers_through_fake_runner(self):
        cases = COMMON["prompts"](CASES, rubric=True)
        with tempfile.TemporaryDirectory() as work:
            work = Path(work).resolve()
            prompts = work / "prompts.json"
            prompts.write_text(COMMON["frozen_inputs"](cases))
            sandbox = executable(work / "sandbox", '#!/bin/sh\n[ "$1" = -p ] || exit 8\nshift 2\nexec "$@"\n')
            stock = executable(work / "coreml-llm-smoke", '''#!/usr/bin/python3
import json, sys
from pathlib import Path
_, model, prompt, cap = sys.argv
Path("launch.json").write_text(json.dumps({"prompt": prompt, "cap": cap}))
print("[KV] Allocating cache (ctx=2048)")
print("[smoke] loaded in 1.0s — model=gemma4-e2b-swa-2k")
print("[smoke] max_tokens=" + cap)
print('{"state":', end="")
print("[SpecDbg] didFirstDecode set true (tokenCount=1)")
print("[Load/bg] Deferred prefill ready")
print('"unknown","line":2,"escalate":false}')
print("---")
print("[smoke] tok/s = 28.14")
print("[smoke] output length = 45 chars")
''')
            admission = PrivateAdmission(work / "lease")
            pressure_checks = []
            guard = {
                "managed_admission": admission.managed, "require_normal_pressure": lambda: pressure_checks.append(True),
                "SANDBOX": str(sandbox), "stop_owned_child": lambda child: child.wait(timeout=5),
                "PressureStop": PermissionError, "AcceleratorBusy": BlockingIOError,
            }
            output = work / "capture"
            args = SimpleNamespace(prompts=prompts, runner=stock, model_dir=work / "model", output=output)
            with patch.dict(GEMMA["collect"].__globals__, {"runpy": SimpleNamespace(run_path=lambda _: guard),
                                                            "verify_assets": lambda *_: admission.verify_lease()}):
                self.assertEqual(GEMMA["collect"](args), 0)
            receipt = output / "campaign.json"
            data = json.loads(receipt.read_text())
            self.assertTrue(data["verified"])
            self.assertFalse(admission.lease_path.exists())
            self.assertEqual([row["id"] for row in data["turns"]], [row["id"] for row in cases])
            self.assertEqual([(row["cohort"], row["position"]) for row in data["turns"]],
                             [(cohort, position) for cohort in (1, 2) for position in range(1, 7)])
            for case in cases:
                launch = json.loads((output / case["id"] / "launch.json").read_text())
                self.assertEqual(launch, {"prompt": case["prompt"], "cap": "48"})
            self.assertGreaterEqual(len(pressure_checks), 24)

            stream = StringIO()
            scoring = SimpleNamespace(cases=CASES, campaign=receipt, qwen_campaign=None)
            with contextlib.redirect_stdout(stream):
                GEMMA["score"](scoring)
            score = json.loads(stream.getvalue())["gemma"]
            self.assertEqual(score["accepted"], 0)
            self.assertTrue(score["cases"]["causal-confirmed"]["bare_json"])
            tainted = output / cases[0]["id"] / "runner.log"
            with tainted.open("a") as log:
                log.write("unsealed")
            with self.assertRaisesRegex(ValueError, "output changed"):
                GEMMA["score"](scoring)

    def test_collection_refuses_answer_key_and_changed_prompts(self):
        with self.assertRaisesRegex(ValueError, "without the answer key"):
            GEMMA["inputs"](CASES)


if __name__ == "__main__":
    unittest.main()
