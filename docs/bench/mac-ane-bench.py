#!/usr/bin/env python3
"""Run a guarded, counterbalanced Mac ANE comparison and score it offline."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
from statistics import median
import subprocess
import sys
import tempfile
import threading


HERE = Path(__file__).resolve().parent
MODELS = ("qwen-0.8b", "qwen-2b")
ARTIFACTS = ("model", "tokenizer")
METRICS = ("elapsed_ms", "ttft_ms", "prefill_ms", "decode_ms_avg", "prompt_tokens", "generated_tokens")


def parse_unique(text):
    def fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON field")
        return result

    return json.loads(text, object_pairs_hook=fields)


def load_pins():
    manifests = ("mac-mlkv-pins.json", "mac-ane-2b-pins.json")
    return {model: parse_unique((HERE / manifest).read_text()) for model, manifest in zip(MODELS, manifests)}


def input_revisions(files):
    return {kind: files[kind]["revision"] for kind in ARTIFACTS}


def prompts(path, *, rubric=False):
    rows = parse_unique(path.read_text())
    keys = {"id", "prompt", "states", "expected"} if rubric else {"id", "prompt"}
    if not isinstance(rows, list) or len(rows) != 12:
        raise ValueError("Expected 12 frozen HOS cases")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or row.keys() != keys
                or not isinstance(row["id"], str) or not re.fullmatch(r"[a-z0-9-]{1,48}", row["id"])
                or row["id"] in seen or not isinstance(row["prompt"], str) or not 1 <= len(row["prompt"]) <= 4096):
            raise ValueError("Invalid benchmark case")
        seen.add(row["id"])
        if rubric and (
            not isinstance(row["states"], list) or not row["states"]
            or any(not isinstance(state, str) or not state for state in row["states"])
            or not schema_decision(row["expected"], row["states"])
        ):
            raise ValueError("Invalid benchmark answer key")
    return rows


def bare_decision(row):
    return (isinstance(row, dict) and row.keys() == {"state", "line", "escalate"}
            and isinstance(row["state"], str) and type(row["line"]) is int and type(row["escalate"]) is bool)


def schema_decision(row, states):
    return bare_decision(row) and row["state"] in states and 1 <= row["line"] <= 5


def frozen_inputs(rows):
    return json.dumps([{key: row[key] for key in ("id", "prompt")} for row in rows], indent=2) + "\n"


def freeze(args):
    print(frozen_inputs(prompts(args.cases, rubric=True)), end="")


def probe(command):
    try:
        return subprocess.check_output(command, timeout=1, text=True, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""


def host_sample(pid=None):
    free = re.search(r"System-wide memory free percentage: (\d+)%", probe(("/usr/bin/memory_pressure", "-Q")))
    swap = re.search(r"\bused\s*=\s*([0-9.]+)([KMG])", probe(("/usr/sbin/sysctl", "-n", "vm.swapusage")))
    rss = probe(("/bin/ps", "-o", "rss=", "-p", str(pid))).strip() if pid is not None else ""
    return {
        "free_percent": int(free[1]) if free else None,
        "swap_bytes": round(float(swap[1]) * 1024 ** ("KMG".index(swap[2]) + 1)) if swap else None,
        "rss_bytes": int(rss) * 1024 if rss.isdecimal() else None,
    }


def extremes(samples, key, choose):
    values = [sample[key] for sample in samples if sample[key] is not None]
    return choose(values) if values else None


def nonnegative_number(value):
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max


def validate_native(load, turns, ids):
    if not isinstance(load, dict) or not all(nonnegative_number(load.get(key)) for key in ("compile_ms", "load_ms")):
        raise ValueError("Invalid native load evidence")
    if (not isinstance(turns, list) or not all(isinstance(row, dict) for row in turns)
            or [row.get("id") for row in turns] != ids):
        raise ValueError("Native turns do not match the ordered private batch")
    for row in turns:
        if (not isinstance(row.get("answer"), str) or type(row.get("eos")) is not bool
                or type(row.get("prompt_tokens")) is not int or not 1 <= row["prompt_tokens"] <= 2000
                or type(row.get("generated_tokens")) is not int or not 1 <= row["generated_tokens"] <= 48
                or not all(nonnegative_number(row.get(key)) for key in METRICS[:-2])
                or row["ttft_ms"] > row["elapsed_ms"]):
            raise ValueError("Invalid native turn evidence")


def read_native(path, ids):
    records = {"HOS_ANE_LOAD": [], "HOS_ANE_TURN": []}
    for line in path.read_text().splitlines():
        key, _, content = line.partition(" ")
        if key in records:
            records[key].append(parse_unique(content))
    load, turns = records.values()
    if len(load) != 1:
        raise ValueError("Expected one native load")
    validate_native(load[0], turns, ids)
    return {"load": load[0], "turns": turns}


def run_batch(guard, binary, group, files, inputs, evidence, *, admission=None):
    evidence.mkdir(mode=0o700)
    data = {"inputs": input_revisions(files), "verified": False}
    samples = []
    try:
        with tempfile.TemporaryDirectory(prefix="hos-mac-ane-batch-") as directory:
            scratch = Path(directory).resolve()
            for kind in ARTIFACTS:
                guard["stage_files"](group[kind], scratch / kind, files[kind]["files"])
            (scratch / "prompts.json").write_text(json.dumps(inputs))
            samples.append(host_sample())
            stop_sampling = threading.Event()
            sampler = None
            sample_errors = []

            def sample(pid):
                try:
                    while not stop_sampling.is_set():
                        samples.append(host_sample(pid))
                        stop_sampling.wait(1)
                except Exception as error:
                    sample_errors.append(error)

            def observe(pid):
                nonlocal sampler
                if sampler is None:
                    observer = threading.Thread(target=sample, args=(pid,), name="hos-mac-ane-telemetry")
                    observer.start()
                    sampler = observer

            try:
                guard["run_child"](binary, scratch, evidence, data, observe=observe, admission=admission)
            finally:
                stop_sampling.set()
                if sampler is not None:
                    sampler.join()
            if sample_errors:
                raise sample_errors[0]
            samples.append(host_sample())
        data.update(read_native(evidence / "runner.log", [row["id"] for row in inputs]))
        data["verified"] = True
        return data
    finally:
        data["host"] = {
            "minimum_free_percent": extremes(samples, "free_percent", min),
            "peak_process_rss_bytes": extremes(samples, "rss_bytes", max),
            "initial_swap_bytes": samples[0]["swap_bytes"] if samples else None,
            "peak_swap_bytes": extremes(samples, "swap_bytes", max),
        }
        (evidence / "receipt.json").write_text(json.dumps(data, indent=2) + "\n")


def run(args):
    guard = runpy.run_path(str(HERE / "mac-mlkv-smoke.py"))
    try:
        with guard["managed_admission"]() as admission:
            run_comparison(args, guard, admission)
    except (guard["PressureStop"], guard["AcceleratorBusy"]) as exc:
        print(f"mac-ane-bench: {exc}", file=sys.stderr)
        return 75
    return 0


def run_comparison(args, guard, admission):
    binary = args.runner.resolve(strict=True)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("Supply the runner built with the pinned Swift runtime")
    inputs = prompts(args.prompts)
    roots = dict(zip(MODELS, (dict(zip(ARTIFACTS, (args.model_08b, args.tokenizer_08b))),
                              dict(zip(ARTIFACTS, (args.model_2b, args.tokenizer_2b))))))
    pins = load_pins()
    args.output.mkdir(mode=0o700)
    campaign = {"prompts_sha256": hashlib.sha256(args.prompts.read_bytes()).hexdigest(),
                "verified": False, "batches": []}
    try:
        for batch, order in enumerate((MODELS, MODELS[::-1])):
            selected = inputs[batch * 6:batch * 6 + 6]
            for model in order:
                guard["require_normal_pressure"]()
                receipt = run_batch(guard, binary, roots[model], pins[model], selected,
                                    args.output / f"{batch + 1}-{model}", admission=admission)
                campaign["batches"].append({"model": model, "receipt": receipt})
        campaign["verified"] = True
    finally:
        (args.output / "campaign.json").write_text(json.dumps(campaign, indent=2) + "\n")


def grade_cases(cases, answers):
    if answers.keys() != {row["id"] for row in cases}:
        raise ValueError("Model did not cover the frozen cases exactly once")
    checks = {}
    for row in cases:
        case, truth, states = row["id"], row["expected"], row["states"]
        try:
            decision = parse_unique(answers[case])
        except ValueError:
            decision = None
        bare = bare_decision(decision)
        valid = schema_decision(decision, states)
        checks[case] = {"bare_json": bare, "schema": valid, "accepted": valid and decision == truth,
                        "state_correct": bare and decision["state"] == truth["state"],
                        "line_correct": bare and decision["line"] == truth["line"],
                        "escalation": decision["escalate"] if valid else None}
    return checks


def validated_campaign(cases, campaign):
    if campaign.get("verified") is not True or [b["model"] for b in campaign["batches"]] != [*MODELS, *MODELS[::-1]]:
        raise ValueError("Expected all four counterbalanced batches")
    if campaign.get("prompts_sha256") != hashlib.sha256(frozen_inputs(cases).encode()).hexdigest():
        raise ValueError("Native campaign does not use this frozen prompt set")
    pins = load_pins()
    runner_digests = set()
    ids = [row["id"] for row in cases]
    for index, batch in enumerate(campaign["batches"]):
        begin = 6 * (index // 2)
        model, receipt = batch["model"], batch["receipt"]
        if not isinstance(receipt, dict) or receipt.get("inputs") != input_revisions(pins[model]):
            raise ValueError("Native receipt does not match the pinned model and tokenizer")
        digest, wall = receipt.get("runner_sha256"), receipt.get("wall_seconds")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Native receipt does not identify a valid runner digest")
        runner_digests.add(digest)
        if (receipt.get("verified") is not True or receipt.get("child_started") is not True
                or type(receipt.get("child_exit")) is not int or receipt["child_exit"] != 0
                or receipt.get("child_reaped") is not True or not nonnegative_number(wall) or wall == 0):
            raise ValueError("Native receipt does not show a clean, reaped run with positive wall time")
        validate_native(receipt.get("load"), receipt.get("turns"), ids[begin:begin + 6])
    if len(runner_digests) != 1:
        raise ValueError("Native campaign used different runners")
    return campaign["batches"]


def score(args):
    cases = prompts(args.cases, rubric=True)
    expected = {row["id"]: (row["expected"], row["states"]) for row in cases}
    batches_in_order = validated_campaign(cases, parse_unique(args.campaign.read_text()))
    summaries = {}
    for model in MODELS:
        batches = [b["receipt"] for b in batches_in_order if b["model"] == model]
        turns = {row["id"]: row for batch in batches for row in batch["turns"]}
        if sum(len(batch["turns"]) for batch in batches) != len(expected):
            raise ValueError("Model did not cover the frozen cases exactly once")
        checks = grade_cases(cases, {case: turn["answer"] for case, turn in turns.items()})
        tested = list(turns.values())
        accepted = sum(row["accepted"] for row in checks.values())
        elapsed = sum(row["elapsed_ms"] for row in tested)
        occupied = sum(batch["wall_seconds"] for batch in batches)
        true_escalations = sum(row["escalation"] is True and expected[case][0]["escalate"] for case, row in checks.items())
        proposed_escalations = sum(row["escalation"] is True for row in checks.values())
        required_escalations = sum(truth["escalate"] for truth, _ in expected.values())
        summaries[model] = {
            "cases": checks,
            "accepted": accepted,
            "bare_json": sum(row["bare_json"] for row in checks.values()),
            "valid_schema": sum(row["schema"] for row in checks.values()),
            "correct_state": sum(row["state_correct"] for row in checks.values()),
            "correct_line": sum(row["line_correct"] for row in checks.values()),
            "escalation_precision": true_escalations / proposed_escalations if proposed_escalations else None,
            "escalation_recall": true_escalations / required_escalations if required_escalations else None,
            "turn_total_ms": elapsed,
            "occupied_seconds": occupied,
            "seconds_per_accept": occupied / accepted if accepted else None,
            "accepts_per_hour": 3600 * accepted / occupied if occupied else None,
            "median": {key: median(row[key] for row in tested) for key in METRICS},
            "load": [row["load"] for row in batches],
            "host": [row["host"] for row in batches],
        }
    print(json.dumps(summaries, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    prepare = commands.add_parser("freeze")
    prepare.add_argument("--cases", required=True, type=Path)
    prepare.set_defaults(action=freeze)
    bench = commands.add_parser("run")
    for key in ("prompts", "model-08b", "tokenizer-08b", "model-2b", "tokenizer-2b", "runner", "output"):
        bench.add_argument(f"--{key}", required=True, type=Path)
    bench.set_defaults(action=run)
    evaluate = commands.add_parser("score")
    evaluate.add_argument("--cases", required=True, type=Path)
    evaluate.add_argument("--campaign", required=True, type=Path)
    evaluate.set_defaults(action=score)
    args = parser.parse_args()
    try:
        return args.action(args)
    except KeyboardInterrupt:
        parser.exit(1, "mac-ane-bench: Interrupted\n")


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
