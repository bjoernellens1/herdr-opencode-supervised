#!/usr/bin/env python3
"""Reconcile saved Codex captures against a frozen campaign without running inference."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import runpy
import tempfile


EVAL = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "hos-context-eval"))
EVIDENCE_ERRORS = (ValueError, OSError, TypeError, KeyError, OverflowError, RecursionError)


def read_artifact(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Expected a regular capture file: {path.name}")
    if not path.exists():
        raise FileNotFoundError(path.name)
    return path.read_bytes()


def read_attempt(directory, campaign, baseline):
    if directory.is_symlink():
        raise ValueError("Capture directory is a symbolic link")
    capture = json.loads(read_artifact(directory / "capture.json"), object_pairs_hook=EVAL["unique_fields"])
    if not isinstance(capture, dict):
        raise ValueError("Capture metadata must be an object")
    rollout = directory / "rollout.jsonl"
    warm = capture.get("cold_or_warm") == "warm"
    receipt = read_artifact(directory / "native.jsonl")
    row = EVAL["ingest_codex"](
        campaign, receipt, capture,
        read_artifact(directory / "prompt.txt"), read_artifact(directory / "result"), baseline,
        rollout=read_artifact(rollout) if warm or rollout.exists() or rollout.is_symlink() else None,
    )
    if warm:
        return row, (capture["thread_id"], capture["turn_id"])
    # Cold captures each identify one fresh thread. Whitespace changes in an
    # otherwise valid copy do not create a new native execution.
    thread_id = next(event["thread_id"] for _, event in EVAL["codex_jsonl"](receipt, "receipt")
                     if event["type"] == "thread.started")
    return row, (thread_id, None)


def collect(campaign, captures, baseline):
    _, pairs, _ = EVAL["campaign_pairs"](campaign, baseline)
    slots = {(key, arm): dict(zip(EVAL["PAIR_IDENTITY"], key), arm=arm, position=position)
             for key, spec in pairs.items() for position, arm in enumerate(spec["order"], start=1)}
    attempts, candidates = [], defaultdict(list)
    for directory in sorted(captures.iterdir()):
        if not directory.is_dir() and not directory.is_symlink():
            continue
        attempt = {"directory": directory.name}
        attempts.append(attempt)
        try:
            row, proof = read_attempt(directory, campaign, baseline)
        except FileNotFoundError as exc:
            attempt.update(status="incomplete", reason=str(exc))
        except EVIDENCE_ERRORS as exc:
            attempt.update(status="invalid", reason=str(exc))
        else:
            key = EVAL["pair_key"](row), row["arm"]
            attempt.update(slot=slots[key], run_id=row["run_id"])
            candidates[key].append((attempt, row, proof))

    # A native thread and run ID can each identify only one slot. Within a slot,
    # the exact turn distinguishes a duplicate warm capture from a new attempt.
    owners = defaultdict(set)
    for key, entries in candidates.items():
        for _, row, (thread_id, _) in entries:
            owners[("run", row["run_id"])].add(key)
            owners[("thread", thread_id)].add(key)

    rows, unresolved = [], []
    for key, slot in slots.items():
        entries = candidates.get(key, [])
        if not entries:
            unresolved.append({**slot, "status": "missing"})
            continue
        first_attempt, first_row, first_proof = entries[0]
        collision = any(len(owners[("run", row["run_id"])]) != 1 or len(owners[("thread", thread_id)]) != 1
                        for _, row, (thread_id, _) in entries)
        if collision or any(row != first_row or proof != first_proof for _, row, proof in entries):
            reason = "Run ID or native thread reused across slots" if collision else "Different captures for one slot"
            unresolved.append({**slot, "status": "conflict"})
            for attempt, _, _ in entries:
                attempt.update(status="conflict", reason=reason)
            continue
        first_attempt["status"] = "imported"
        rows.append(first_row)
        for attempt, _, _ in entries[1:]:
            attempt.update(status="duplicate", duplicate_of=first_attempt["directory"])

    return {"planned_slots": len(slots), "imported_slots": len(rows), "unresolved_slots": unresolved,
            "attempts": attempts, "runs": rows}


def atomic_write(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(data, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", required=True, type=Path, help="frozen manifest JSON")
    parser.add_argument("--campaign-sha256", required=True, help="manifest digest recorded before execution")
    parser.add_argument("--captures", required=True, type=Path, help="directory of saved capture attempts")
    parser.add_argument("--output", required=True, type=Path, help="private JSON coverage and usage report")
    parser.add_argument("--acceptance", type=Path, help="independent grade records JSONL for strict scoring")
    parser.add_argument("--baseline", default="baseline")
    args = parser.parse_args(argv)
    try:
        if (args.output.resolve().is_relative_to(args.captures.resolve())
                or any(path and args.output.resolve() == path.resolve() for path in (args.campaign, args.acceptance))):
            raise ValueError("Write the report outside the capture directory and input files")
        campaign = EVAL["read_campaign"](args.campaign, args.campaign_sha256)
        report = collect(campaign, args.captures, args.baseline)
        report.update(schema_version=1, manifest_sha256=args.campaign_sha256)
        if args.acceptance:
            try:
                if report["unresolved_slots"] or any(attempt["status"] in {"incomplete", "invalid"}
                                                      for attempt in report["attempts"]):
                    raise ValueError("Resolve incomplete, invalid or conflicting capture evidence before scoring")
                report["score"] = EVAL["evaluate_campaign"](campaign, report["runs"],
                                                            EVAL["read_jsonl"](args.acceptance), args.baseline)
                report["score"]["campaign"]["manifest_sha256"] = args.campaign_sha256
            except EVIDENCE_ERRORS as exc:
                report["score_error"] = str(exc)
        atomic_write(args.output, report)
    except EVIDENCE_ERRORS as exc:
        parser.exit(1, f"collect-codex-campaign: {exc}\n")
    if "score_error" in report:
        parser.exit(1, f"collect-codex-campaign: {report['score_error']}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
