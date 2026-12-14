#!/usr/bin/env python3
"""Verify one measured E1 pair offline and prepare blind review copies."""

import argparse
import json
import os
from pathlib import Path
import random
import re
import runpy
import stat
import subprocess
import uuid


HERE = Path(__file__).resolve().parent
DRIVER = runpy.run_path(str(HERE / "hos-local-first-e1.py"))
PI_VERIFY = runpy.run_path(str(HERE / "hos-local-first-e1-pi-verify.py"))["verify"]
EVAL = runpy.run_path(str(HERE.parents[1] / "scripts/hos-context-eval"))
require, sha = DRIVER["require"], DRIVER["sha"]


def read(path, limit):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_size <= limit, f"invalid {path.name}")
        data = stream.read(limit + 1)
        require(len(data) <= limit, f"oversized {path.name}")
        return data


def verify_cloud(receipt, capture):
    require(type(receipt.get("schema_version")) is int and receipt["schema_version"] == 1
            and receipt.get("arm") == "cloud-first" and receipt.get("task") == "E1"
            and receipt.get("mode") == "live" and receipt.get("completed") is True
            and receipt.get("provider_retry_policy") == "native-default" and receipt["provider_requests"] is None
            and receipt.get("sparse_patterns") == ["/*", "!/PLAN.md", "!/docs/bench/"]
            and receipt.get("enrollment_session_matched") is True and receipt.get("permission_preflight") is True
            and type(receipt.get("native_turns")) is int and receipt["native_turns"] == 1
            and type(receipt.get("exit_code")) is int and receipt["exit_code"] == 0
            and "failure_stage" not in receipt, "expected a completed live E1 cloud capture")
    prompt = read(capture / "prompt.txt", 1024)
    require(sha(prompt) == DRIVER["PROMPT"], "saved cloud prompt differs from frozen E1")
    answer = read(capture / "result", 65536)
    native = read(capture / "native.jsonl", 8 * 1024 * 1024)
    usage, _ = EVAL["codex_receipt"](native, answer)
    require(receipt.get("native_usage") == usage and receipt.get("native_receipt_sha256") == sha(native),
            "saved cloud native evidence differs from its receipt")
    return prompt, answer


def verify_local(receipt, capture, checkout, prompt):
    require(receipt.get("state") == "ready_for_blind_grading"
            and receipt.get("activation_native_session_match") is True
            and receipt.get("normal_idle_cleanup_verified") is True
            and type(receipt.get("native_turn")) is int and receipt["native_turn"] == 0
            and all(isinstance(receipt.get(field), str) and receipt[field]
                    for field in ("native_core", "native_terminal", "activation_id", "gpu_invocation", "gateway_invocation"))
            and re.fullmatch(r"[a-f0-9]{64}", receipt.get("profile_sha256") or ""),
            "expected a completed native local E1 capture and cleanup")
    count, ids = receipt.get("native_requests"), receipt.get("native_request_ids")
    require(type(count) is int and count > 0 and isinstance(ids, list)
            and all(isinstance(item, str) and re.fullmatch(r"r[1-9][0-9]{0,11}", item) for item in ids)
            and len(ids) == len(set(ids)) == count,
            "local E1 receipt lacks a matching set of native inference requests")
    stats = ("local_prompt_tokens", "local_generated_tokens", "cached_prompt_tokens", "reasoning_tokens")
    attribution = receipt.get("gateway_session_digest_verified")
    require(type(attribution) is bool and all(receipt[field] is None or
            (attribution and type(receipt[field]) is int and receipt[field] >= 0) for field in stats),
            "local token counters are invalid or lack native session attribution")
    snapshot = json.loads(read(capture / "native-export.json", 8 * 1024 * 1024))
    handover = runpy.run_path(str(HERE.parents[1] / "scripts/hos"))["HANDOVER_MCP_ACTION"]
    answer, digest = DRIVER["response"](snapshot, receipt["native_session"], checkout, prompt,
                                        {"read", "glob", "grep", handover})
    require(answer == read(capture / "answer.txt", 131072) and receipt.get("native_prompt_sha256") == digest,
            "saved local answer or prompt differs from its native export")
    return answer


def verify_physical_pi(capture, checkout, assignment, index):
    verified = PI_VERIFY(capture, checkout, assignment)
    window_digest = sha(read(capture / "window.json", 65536))
    raw = read(capture / "host-completion.json", 65536)
    completion = json.loads(raw, object_pairs_hook=EVAL["unique_fields"])
    physical = verified.get("physical")
    require(verified["source_index_sha256"] == index and isinstance(physical, dict)
            and completion.get("state") == "private_physical_capture"
            and completion.get("container_id") == physical["container_id"]
            and completion.get("window_sha256") == window_digest
            and completion.get("host_owned_sha256") == physical["sha256"]
            and type(completion.get("requests")) is int and completion["requests"] == verified["native_requests"]
            and completion.get("container_released") is True
            and completion.get("installed_profile_unchanged") is True,
            "expected one verified physical Pi E1 capture and cleanup")
    answer = read(capture / "answer.txt", 131072)
    require(verified["answer_sha256"] == sha(answer), "saved Pi answer differs from its verified transcript")
    return raw, answer


def prepare(cloud, local, checkout, output, local_pi_assignment=None):
    require(output.is_absolute() and output.parent.resolve(strict=True) == output.parent
            and not any(os.path.lexists(parent / ".git") for parent in output.parents),
            "place the fresh review packet outside Git checkouts")
    index = DRIVER["frozen_checkout"](checkout)
    rows = []
    for arm, capture in (("cloud-first", cloud), ("local-first", local)):
        prefix = b"/scratch/checkout/" if arm == "cloud-first" else os.fsencode(checkout) + b"/"
        if arm == "local-first" and local_pi_assignment is not None:
            raw, answer = verify_physical_pi(capture, checkout, local_pi_assignment, index)
        else:
            raw = read(capture / "receipt.json", 65536)
            receipt = json.loads(raw, object_pairs_hook=EVAL["unique_fields"])
            require(isinstance(receipt, dict) and receipt.get("checkout_unchanged") is True
                    and receipt.get("source_revision") == DRIVER["REVISION"]
                    and receipt.get("prompt_sha256") == DRIVER["PROMPT"]
                    and receipt.get("source_index_sha256") == index, "receipt differs from the clean frozen E1 inputs")
            if arm == "cloud-first":
                prompt, answer = verify_cloud(receipt, capture)
            else:
                answer = verify_local(receipt, capture, checkout, prompt)
            require(receipt.get("visible_result_sha256") == sha(answer), "saved answer differs from its receipt digest")
        review_copy = answer.replace(b"file://" + prefix, b"").replace(prefix, b"")
        rows.append((review_copy, {"arm": arm, "capture": str(capture.resolve()),
                                   "receipt_sha256": sha(raw), "visible_result_sha256": sha(answer),
                                   "review_copy_sha256": sha(review_copy)}))

    random.SystemRandom().shuffle(rows)
    output.mkdir(mode=0o700)
    review = output / "review"
    review.mkdir(mode=0o700)
    key = {}
    for answer, record in rows:
        name = f"{uuid.uuid4().hex}.txt"
        with (review / name).open("xb") as stream:
            stream.write(answer)
        key[name] = record
    with os.fdopen(os.open(output / "operator-key.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump(key, stream, indent=2)
        stream.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("cloud-capture", "local-capture", "local-checkout", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--local-pi-assignment", type=Path,
                        help="frozen assignment file for a physical Pi local capture")
    args = parser.parse_args()
    try:
        prepare(args.cloud_capture, args.local_capture, args.local_checkout, args.output, args.local_pi_assignment)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"E1 review packet refused: {error}\n")


if __name__ == "__main__":
    main()
