#!/usr/bin/env python3
"""Freeze two existing HOS assignments for a matched routing pilot."""

import argparse
import ast
import hashlib
import json
import os
from pathlib import Path


REVISION = "6c963dfdf7b16cec1f5dce28b493d7ccbdd7d353"
SOURCE_DIGESTS = {
    "E1/assignment.txt": "9c27aacc902e93917a8627ee0de7a16e0eb235acaad0bbcdc9d148fe36ec2f30",
    "S3/assignment.txt": "d21230d3422b18d67b8778d92bde01ddfe7fcf02356f9873b69158d08a7c52eb",
    "S3/fixture.json": "03d8889215d39a4eacca4e550d9597bab8d294ccbf4066da013487e7f98d4b37",
}
SCHEDULE = (("E1", "cloud-first"), ("E1", "local-first"), ("S3", "local-first"), ("S3", "cloud-first"))


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def frozen_inputs(source):
    with source.open("rb") as stream:
        raw = stream.read((64 << 10) + 1)
    if len(raw) > 64 << 10:
        raise ValueError("frozen runner exceeds the bounded source size")
    fields = {"SHA", "TASKS", "FIXTURES"}
    values = {}
    for node in ast.parse(raw).body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            continue
        name = node.targets[0].id
        if name in fields:
            if name in values:
                raise ValueError("duplicate frozen benchmark declaration")
            values[name] = ast.literal_eval(node.value)
    if values.keys() != fields or values["SHA"] != REVISION:
        raise ValueError("runner does not declare the pinned HOS benchmark revision")
    files = {f"{name}/assignment.txt": (prompt + "\n").encode()
             for name, _, prompt in values["TASKS"] if name in {"E1", "S3"}}
    filename, content = values["FIXTURES"]["S3"]
    if filename != "fixture.json":
        raise ValueError("frozen S3 fixture name differs")
    files["S3/fixture.json"] = (json.dumps(content, indent=2) + "\n").encode()
    if {name: sha(data) for name, data in files.items()} != SOURCE_DIGESTS:
        raise ValueError("frozen assignment or fixture bytes differ")
    return files, sha(raw)


def prepare(source, output):
    files, runner_digest = frozen_inputs(source)
    protocol = Path(__file__).with_name("HOS_LOCAL_FIRST_PILOT.md")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, payload in files.items():
        path = output / name
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_bytes(payload)
    rounds = [{"order": position, "task": task, "strategy": arm, "escalation_planned": (task, arm) == ("S3", "local-first")}
              for position, (task, arm) in enumerate(SCHEDULE, 1)]
    manifest = {"source_revision": REVISION, "source_runner_sha256": runner_digest, "protocol_sha256": sha(protocol.read_bytes()),
                "inputs": SOURCE_DIGESTS, "per_arm_wall_limit_seconds": 600, "schedule": rounds}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    rows = [dict(trial, state="not_run", startup_seconds=None, wall_seconds=None, handback_seconds=None,
                 cloud_input_tokens=None, cloud_output_tokens=None, local_prompt_tokens=None, local_generated_tokens=None,
                 native_requests=None, operator_approvals=None, operator_interventions=None, effect_or_receipt_failures=None,
                 checkpoint_and_pending_report_verified=None, old_holder_fenced=None,
                 result_sha256=None, usage_sources=None) for trial in rounds]
    (output / "runs.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--frozen-runner", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        prepare(args.frozen_runner, args.output)
    except (OSError, SyntaxError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"pilot preparation failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
