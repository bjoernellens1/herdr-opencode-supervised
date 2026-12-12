import runpy
from pathlib import Path
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
OVERHEAD = runpy.run_path(str(ROOT / "docs" / "bench" / "gufo-projector-overhead.py"))


class ProjectorOverheadTests(unittest.TestCase):
    def candidate(self, vision):
        props = {"model_alias": "hos-qwen4", "model_path": "/models/" + OVERHEAD["MODEL"],
                 "build_info": OVERHEAD["BUILD"], "total_slots": 1,
                 "default_generation_settings": {"n_ctx": 262144}, "modalities": {"vision": vision}}
        command = ["--context", "262144", "--sessions", "1", "--think", "auto", "--speculative", "mtp",
                   "--cache-ram-bytes", "off"]
        if vision:
            command.extend(["--mmproj", "/models/" + OVERHEAD["PROJECTOR"]])
        return props, command

    def test_candidate_rejects_mismatched_context_projector_and_cache(self):
        validate = OVERHEAD["validate_candidate"]
        for vision in (False, True):
            props, command = self.candidate(vision)
            validate(props, command, vision)
            with self.assertRaises(ValueError):
                validate({**props, "total_slots": 2}, command, vision)
            with self.assertRaises(ValueError):
                validate(props, command, not vision)
            with self.assertRaises(ValueError):
                validate(props, command + ["--cache-disk", "/tmp/cache"], vision)
        props, command = self.candidate(False)
        with self.assertRaises(ValueError):
            validate(props, command + ["--mmproj", "/models/" + OVERHEAD["PROJECTOR"]], False)

    def test_case_requires_attributable_ttft_and_zero_prompt_reuse(self):
        run_case = OVERHEAD["run_case"]
        payload = OVERHEAD["text_case"]({}, 0)
        reply = {
            "choices": [{"message": {"content": '{"status":"route-ok"}'}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 25, "completion_tokens": 8},
            "timings": {"prompt_ms": 8, "predicted_ms": 10, "cache_n": 0},
        }
        before = {"ttft_samples": 1, "ttft_seconds_sum": .50, "cached_prompt_tokens_total": 0}
        after = {"ttft_samples": 2, "ttft_seconds_sum": .75, "cached_prompt_tokens_total": 0}
        hos = {"mem_available_gib": lambda: 40.0}
        with patch.dict(OVERHEAD["VISION"], {"post": lambda *args, **kwargs: (200, reply)}):
            with patch.dict(run_case.__globals__, {"metric_sample": lambda *args: next(samples)}):
                samples = iter((before, after))
                result = run_case(hos, "invocation", "text", payload, 16)
                self.assertEqual(result["native_ttft_seconds"], .25)
                samples = iter((before, {**after, "ttft_samples": 3}))
                with self.assertRaisesRegex(ValueError, "exactly one request"):
                    run_case(hos, "invocation", "text", payload, 16)
                samples = iter((before, {**after, "cached_prompt_tokens_total": 1}))
                with self.assertRaisesRegex(ValueError, "cached prompt state"):
                    run_case(hos, "invocation", "text", payload, 16)

    def test_four_pairs_require_matching_token_counts(self):
        def row(seed, elapsed):
            return {"seed": seed, "wall_seconds": elapsed, "native_ttft_seconds": .1,
                    "prompt_ms": 10, "predicted_ms": 1, "prompt_tokens": 20,
                    "completion_tokens": 10, "min_available_gib": 40}

        off = [row(seed, 1) for seed in range(4)]
        on = [row(seed, 2) for seed in range(4)]
        loads = [{"vision": False, "matched_text": off[:2], "startup_pressure_gib": 18},
                 {"vision": True, "matched_text": on, "startup_pressure_gib": 22},
                 {"vision": False, "matched_text": off[2:], "startup_pressure_gib": 20}]
        result = OVERHEAD["summarize"](loads)
        self.assertEqual(result["matched_text_pairs"], 4)
        self.assertEqual(result["ready_startup_pressure_delta_gib"], 3)
        self.assertEqual(result["matched_text_median"]["wall_seconds"]["paired_delta_on_minus_off"], 1)
        on[3]["prompt_tokens"] += 1
        with self.assertRaisesRegex(ValueError, "token counts differ"):
            OVERHEAD["summarize"](loads)


if __name__ == "__main__":
    unittest.main()
