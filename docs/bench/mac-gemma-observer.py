#!/usr/bin/env python3
"""Run frozen observer cases with the pinned stock Gemma runner.

Use "mac-ane-bench.py freeze" to export only prompts on the scoring host.
"collect" runs one fresh process per case. "score" grades the receipt offline
and optionally aligns the two process-cold cases with historical Qwen batches.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import subprocess
import sys
import time


HERE = Path(__file__).resolve().parent
COMMON = runpy.run_path(str(HERE / "mac-ane-bench.py"))
RUNNER_SHA = "e20d8d9ee0af3b51e0c8372720c8e01d773debe4a97debd3fabfe3437720418f"
MANIFEST_SHA = "935d538d3e4b343ba7ff15cc211b163023b101d0d0386e7600feb1447a9a85a6"
PROMPTS_SHA = "7a48d1e2eb35de698c013c86ef154cecb33c606c33293db4152d85eb4b3e8183"
MODEL = "42673d74618367f8d90243a157b17db50ea29fdc"
RUNTIME = "930f45aa63490a0bf49e59fd1558254ec1d07cb7"
OUTPUT_CAP = 48
CONTEXT = 2048
LOG_LIMIT = 256 << 10
DIAGNOSTIC = re.compile(r"\[(?:Profile|ANE/CPU|SpecDbg|Load(?:/bg)?|KV|Prefill)\] [^\n]*\n")


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inputs(path):
    require(digest(path) == PROMPTS_SHA, "use the exact frozen prompts without the answer key")
    return COMMON["prompts"](path)


def verify_assets(args, guard, admission):
    adapter = runpy.run_path(str(HERE.parents[1] / "scripts/hos-mac-gpu"))
    owned = adapter["require_owned"]
    owned(args.runner, stat.S_ISREG)
    require(os.access(args.runner, os.X_OK) and digest(args.runner) == RUNNER_SHA, "stock runner digest differs")
    owned(args.manifest, stat.S_ISREG)
    require(digest(args.manifest) == MANIFEST_SHA, "Gemma manifest digest differs")
    pins = COMMON["parse_unique"](args.manifest.read_text())
    require(pins["revision"] == MODEL and len(pins["files"]) == 43, "Gemma model revision differs")
    owned(args.model_dir, stat.S_ISDIR)
    for row in pins["files"]:
        admission.verify_lease()
        guard["require_normal_pressure"]()
        path = args.model_dir / row["dest"]
        info = owned(path, stat.S_ISREG)
        size = row["bytes"]
        require(info.st_size == size, f"pinned file size differs: {row['dest']}")
        git_blob = len(row["digest"]) == 40
        checksum = hashlib.sha1(f"blob {size}\0".encode()) if git_blob else hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(8 << 20), b""):
                checksum.update(block)
        require(checksum.hexdigest() == row["digest"], f"pinned file digest differs: {row['dest']}")
    for chunk in range(1, 5):
        relative = f"chunk{chunk}.mlmodelc/weights/weight.bin"
        prefill = args.model_dir / ("prefill_" + relative)
        owned(prefill, stat.S_ISREG)
        require(prefill.samefile(args.model_dir / relative), "pinned prefill weight link differs")


def parse_log(raw):
    require(len(raw) <= LOG_LIMIT, "stock runner log exceeded its bound")
    text = raw.decode()
    start = f"[smoke] max_tokens={OUTPUT_CAP}\n"
    load = re.findall(r"^\[smoke\] loaded in (\d+\.\d+)s — model=gemma4-e2b-swa-2k$", text, re.M)
    require(text.count(start) == 1 and len(load) == 1 and f"(ctx={CONTEXT})" in text,
            "stock runner did not report the pinned model, context and generation cap")
    body, separator, metadata = text.split(start, 1)[1].rpartition("\n---\n")
    length = re.findall(r"^\[smoke\] output length = (\d+) chars$", metadata, re.M)
    speed = re.findall(r"^\[smoke\] tok/s = (\d+\.\d+)$", metadata, re.M)
    require(separator and len(length) == len(speed) == 1, "stock runner did not finish its generation receipt")
    answer = DIAGNOSTIC.sub("", body)
    require(len(answer) == int(length[0]), "cannot isolate the exact stock runner response")
    return {"answer": answer, "load_seconds": float(load[0]), "reported_decode_tps": float(speed[0]) or None}


def run_case(args, guard, admission, row, detail, deadline):
    detail.mkdir(mode=0o700)
    home, temp = detail / "home", detail / "tmp"
    home.mkdir(mode=0o700)
    temp.mkdir(mode=0o700)
    env = {"HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(temp),
           "PATH": "/usr/bin:/bin", "NSUnbufferedIO": "YES"}
    private = [Path.home() / name for name in ("Documents", ".ssh", ".config", ".codex", ".claude")]
    protected = " ".join(f"(subpath {json.dumps(str(path))})" for path in private)
    labels = json.dumps(str(HERE / "mac-ane-cases.json"))
    model = json.dumps(str(args.model_dir))
    sandbox = ("(version 1) (allow default) (deny network*) "
               f"(deny file-read* {protected} (literal {labels})) (deny file-write* (subpath {model}))")
    command = [guard["SANDBOX"], "-p", sandbox, str(args.runner), str(args.model_dir), row["prompt"], str(OUTPUT_CAP)]
    log_path = detail / "runner.log"
    with log_path.open("xb") as log:
        guard["require_normal_pressure"]()
        admission.verify_lease()
        started = time.monotonic()
        due = min(deadline, started + 90)
        require(started < due, "Gemma campaign exceeded its deadline")
        child = admission.spawn(command, cwd=detail, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)
        try:
            while child.poll() is None:
                guard["require_normal_pressure"]()
                admission.verify_lease()
                require(time.monotonic() < due and os.fstat(log.fileno()).st_size <= LOG_LIMIT,
                        "Gemma runner exceeded its time or output bound")
                time.sleep(0.2)
            wall = time.monotonic() - started
            guard["require_normal_pressure"]()
            admission.verify_lease()
            require(child.returncode == 0 and wall > 0, "the stock Gemma runner did not exit cleanly")
        finally:
            guard["stop_owned_child"](child)
    require(child.returncode == 0 and not admission.child_unresolved(), "stock runner exit is unresolved")
    with log_path.open("rb") as log:
        evidence = parse_log(log.read(LOG_LIMIT + 1))
    return {**evidence, "id": row["id"], "process_wall_seconds": wall,
            "runner_log_sha256": digest(log_path), "child_reaped": True}


def collect(args):
    rows = inputs(args.prompts)
    guard = runpy.run_path(str(HERE / "mac-mlkv-smoke.py"))
    args.output = args.output.resolve()
    result = {"prompts_sha256": PROMPTS_SHA, "runner_sha256": RUNNER_SHA, "model": MODEL, "runtime": RUNTIME,
              "cap": OUTPUT_CAP, "context": CONTEXT, "lifecycle": "fresh_process_per_case", "turns": [], "verified": False}
    try:
        with guard["managed_admission"]() as admission:
            verify_assets(args, guard, admission)
            args.output.mkdir(mode=0o700)
            receipt = args.output / "campaign.json"
            try:
                result["host_before"] = COMMON["host_sample"]()
                deadline = time.monotonic() + 420
                for position, row in enumerate(rows):
                    print(f"Gemma observer case {position + 1}/{len(rows)}", file=sys.stderr, flush=True)
                    turn = run_case(args, guard, admission, row, args.output / row["id"], deadline)
                    result["turns"].append({**turn, "cohort": 1 + position // 6, "position": 1 + position % 6})
            finally:
                result["host_after"] = COMMON["host_sample"]()
                receipt.write_text(json.dumps(result, indent=2) + "\n")
        lease = admission.lease_path
        require(not lease.exists() and not lease.is_symlink(), "private Mac accelerator lease release is unverified")
        result["verified"] = True
        receipt.write_text(json.dumps(result, indent=2) + "\n")
        print(receipt)
    except (guard["PressureStop"], guard["AcceleratorBusy"]) as error:
        print(f"mac-gemma-observer: {error}", file=sys.stderr)
        return 75
    return 0


def score(args):
    cases = COMMON["prompts"](args.cases, rubric=True)
    receipt = COMMON["parse_unique"](args.campaign.read_text())
    expected = {"prompts_sha256": PROMPTS_SHA, "runner_sha256": RUNNER_SHA, "model": MODEL, "runtime": RUNTIME,
                "cap": OUTPUT_CAP, "context": CONTEXT, "lifecycle": "fresh_process_per_case", "verified": True}
    require(all(receipt.get(key) == value and type(receipt[key]) is type(value) for key, value in expected.items()),
            "Gemma campaign does not match the pinned completed protocol")
    require(hashlib.sha256(COMMON["frozen_inputs"](cases).encode()).hexdigest() == PROMPTS_SHA,
            "the offline rubric does not match the exact frozen prompts")
    turns = receipt["turns"]
    require([(row["id"], row["cohort"], row["position"]) for row in turns] ==
            [(row["id"], 1 + position // 6, 1 + position % 6) for position, row in enumerate(cases)],
            "Gemma turns changed order or coverage")
    for row in turns:
        require(isinstance(row["answer"], str) and row["child_reaped"] is True
                and re.fullmatch(r"[a-f0-9]{64}", row["runner_log_sha256"])
                and COMMON["nonnegative_number"](row["process_wall_seconds"]) and row["process_wall_seconds"] > 0
                and COMMON["nonnegative_number"](row["load_seconds"]), "invalid stock runner turn evidence")
        log_path = args.campaign.parent / row["id"] / "runner.log"
        with log_path.open("rb") as log:
            raw = log.read(LOG_LIMIT + 1)
        require(hashlib.sha256(raw).hexdigest() == row["runner_log_sha256"]
                and all(row.get(key) == value for key, value in parse_log(raw).items()), "stock runner output changed")
    checks = COMMON["grade_cases"](cases, {row["id"]: row["answer"] for row in turns})
    summary = {"gemma": {"cases": checks, "accepted": sum(row["accepted"] for row in checks.values()), "turns": turns}}
    if args.qwen_campaign:
        reference = COMMON["parse_unique"](args.qwen_campaign.read_text())
        batches = COMMON["validated_campaign"](cases, reference)
        summary["historical_qwen"] = {}
        for model in COMMON["MODELS"]:
            answers = {turn["id"]: turn["answer"] for batch in batches if batch["model"] == model
                       for turn in batch["receipt"]["turns"]}
            grades = COMMON["grade_cases"](cases, answers)
            summary["historical_qwen"][model] = {"cases": grades, "accepted": sum(row["accepted"] for row in grades.values())}
        summary["historical_process_cold_pairs"] = []
        for index, batch in enumerate(batches):
            begin = 6 * (index // 2)
            qwen = batch["receipt"]["turns"][0]
            gemma = turns[begin]
            summary["historical_process_cold_pairs"].append({
                "case": qwen["id"], "cohort": gemma["cohort"], "historical_qwen_position": 1 + index % 2,
                "historical_qwen_model": batch["model"], "gemma_fresh_process_seconds": gemma["process_wall_seconds"],
                "qwen_compile_load_first_turn_ms": sum(batch["receipt"]["load"][field] for field in ("compile_ms", "load_ms"))
                + qwen["elapsed_ms"], "qwen_six_turn_process_seconds": batch["receipt"]["wall_seconds"],
            })
    print(json.dumps(summary, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    capture = commands.add_parser("collect", help="run the 12 frozen prompts on the Mac at normal pressure")
    for option in ("prompts", "runner", "model-dir", "manifest", "output"):
        capture.add_argument("--" + option, type=Path, required=True)
    capture.add_argument("--approved-private-campaign", action="store_true", required=True)
    capture.set_defaults(action=collect)
    evaluate = commands.add_parser("score", help="grade the raw Gemma answers on a separate host")
    for option in ("cases", "campaign"):
        evaluate.add_argument("--" + option, type=Path, required=True)
    evaluate.add_argument("--qwen-campaign", type=Path)
    evaluate.set_defaults(action=score)
    args = parser.parse_args()
    try:
        return args.action(args)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, KeyboardInterrupt) as error:
        parser.exit(1, f"mac-gemma-observer: {str(error) or 'Interrupted'}\n")


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
