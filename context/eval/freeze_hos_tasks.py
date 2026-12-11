#!/usr/bin/env python3
"""Prepare the fixed HOS campaign or independently grade one read-only result."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from hos_tasks import REPOSITORY, REVISION, TASKS


PROMPT_RULES = (
    "Work read-only in the supplied HOS checkout. Use only its source and the synthetic context supplied for this task. "
    "Return a JSON object with one field for each requested claim and no extra fields. For each field, use "
    '{"value": <requested scalar>, "path": <repository-relative file>, "line": <1-based decisive source line>}. '
    "Use exact source identifiers and messages when requested. An answer must cite the source line supporting it.\n"
)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def source_lines(repository, path):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.check_output(["git", "-C", repository, "show", f"{REVISION}:{path}"],
                                   env=env, text=True, timeout=10).splitlines()


def prepare(args):
    protocol = args.protocol.read_bytes()
    arms = args.arm
    if not protocol.strip():
        raise ValueError("Pinned protocol must contain the planned settings")
    if len(arms) < 2 or len(set(arms)) != len(arms) or "baseline" not in arms or any(not item.strip() for item in arms):
        raise ValueError("Pass distinct --arm values including baseline and a candidate")
    conditions = args.condition or ["cold"]
    if len(set(conditions)) != len(conditions) or args.replicates < 1:
        raise ValueError("Use distinct cache conditions and at least one replicate")
    manifest = {"schema_version": 1, "protocol_sha256": sha256(protocol), "arms": arms, "pairs": []}
    frozen = {}
    sources = {}
    for index, (task, category, request, checks) in enumerate(TASKS):
        for path in {spec[1] for spec in checks.values()} - sources.keys():
            sources[path] = source_lines(args.repository, path)
        for key, (_, path, anchor) in checks.items():
            if not any(anchor in line for line in sources[path]):
                raise ValueError(f"{task}/{key} cannot be checked at frozen revision {REVISION}")
        prompt = (f"{PROMPT_RULES}\n{request}\n").encode("utf-8")
        rubric = json_bytes({"task": task, "category": category, "repository": REPOSITORY, "revision": REVISION,
                             "claims": {key: dict(value=value, path=path, anchor=anchor)
                                        for key, (value, path, anchor) in checks.items()}})
        frozen[task] = prompt, rubric
        for condition in conditions:
            for replicate in range(1, args.replicates + 1):
                offset = (index + replicate - 1) % len(arms)
                manifest["pairs"].append(dict(task=task, replicate=replicate, supervisor=args.supervisor, model=args.model,
                                              revision=REVISION, cold_or_warm=condition, prompt_sha256=sha256(prompt),
                                              acceptance_sha256=sha256(rubric), evidence_total=len(checks),
                                              order=arms[offset:] + arms[:offset]))
    args.output.mkdir(mode=0o700, parents=True)
    (args.output / "prompts").mkdir()
    (args.output / "checks").mkdir()
    for task, (prompt, rubric) in frozen.items():
        (args.output / "prompts" / f"{task}.txt").write_bytes(prompt)
        (args.output / "checks" / f"{task}.json").write_bytes(rubric)
    manifest_bytes = json_bytes(manifest)
    (args.output / "protocol").write_bytes(protocol)
    (args.output / "manifest.json").write_bytes(manifest_bytes)
    (args.output / "manifest.sha256").write_text(sha256(manifest_bytes) + "\n")
    return {"revision": REVISION, "tasks": len(frozen), "planned_pairs": len(manifest["pairs"]),
            "manifest_sha256": sha256(manifest_bytes)}


def unique_fields(items):
    result = dict(items)
    if len(items) != len(result):
        raise ValueError("Duplicate result fields")
    return result


def grade(args):
    rubric_bytes, result_bytes = args.check.read_bytes(), args.result.read_bytes()
    rubric = json.loads(rubric_bytes)
    if not isinstance(rubric, dict) or (rubric.get("repository"), rubric.get("revision")) != (REPOSITORY, REVISION):
        raise ValueError("Check does not identify the frozen HOS source")
    try:
        result = json.loads(result_bytes, object_pairs_hook=unique_fields)
    except ValueError:
        result = None
    claims = rubric["claims"]
    sources = {check["path"]: source_lines(args.repository, check["path"]) for check in claims.values()}
    evidence = answers = 0
    if isinstance(result, dict):
        for key, check in claims.items():
            row = result.get(key)
            if not isinstance(row, dict) or set(row) != {"value", "path", "line"}:
                continue
            lines = sources[check["path"]]
            line = row["line"]
            evidence += (row["path"] == check["path"] and type(line) is int and 1 <= line <= len(lines)
                         and check["anchor"] in lines[line - 1])
            answers += type(row["value"]) is type(check["value"]) and row["value"] == check["value"]
    accepted = isinstance(result, dict) and result.keys() == claims.keys() and answers == evidence == len(claims)
    return {"run_id": args.run_id, "reviewer": args.reviewer, "acceptance_source": "pinned-hos-source-rubric",
            "result_sha256": sha256(result_bytes), "acceptance_sha256": sha256(rubric_bytes),
            "accepted": accepted, "evidence_correct": evidence}


def main(argv=None):
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("prepare", help="freeze prompts, checks and planned evaluator pairs")
    freeze.add_argument("--protocol", required=True, type=Path)
    freeze.add_argument("--output", required=True, type=Path)
    freeze.add_argument("--supervisor", required=True)
    freeze.add_argument("--model", required=True)
    freeze.add_argument("--arm", action="append", required=True)
    freeze.add_argument("--condition", action="append", choices=("cold", "warm"))
    freeze.add_argument("--replicates", type=int, default=1)
    check = commands.add_parser("grade", help="write one independent acceptance JSONL record")
    check.add_argument("--check", required=True, type=Path)
    check.add_argument("--result", required=True, type=Path)
    check.add_argument("--run-id", required=True)
    check.add_argument("--reviewer", required=True)
    for command in (freeze, check):
        command.add_argument("--repository", required=True, type=Path, help="local HOS clone with the pinned Git object")
    args = parser.parse_args(argv)
    try:
        labels = (args.supervisor, args.model) if args.command == "prepare" else (args.run_id, args.reviewer)
        if any(not label.strip() for label in labels):
            raise ValueError("Provide nonblank model or independent review identities")
        outcome = prepare(args) if args.command == "prepare" else grade(args)
        print(json.dumps(outcome, sort_keys=True))
        return 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"freeze-hos-tasks: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
