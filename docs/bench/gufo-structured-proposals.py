#!/usr/bin/env python3
"""Qualify structured Gufo output against a synthetic approved HOS worker proposal."""

import argparse
import json
import math
from pathlib import Path
import re
import runpy


WIRE = runpy.run_path(str(Path(__file__).with_name("gufo-token-count.py")))
FAIL = WIRE["ProbeFailure"]
TOOL = "propose_hos_spawn"
IDENTITY = r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}"
NAME = r"[a-z0-9][a-z0-9_-]{0,31}"
REVISION = r"(?:[a-f0-9]{40}|[a-f0-9]{64})"
ROLES = ("implementer", "tester", "reviewer", "explorer", "triage", "documenter")
FIELDS = {
    "action_id": {"type": "string", "pattern": f"^{IDENTITY}$"},
    "role": {"type": "string", "enum": list(ROLES)},
    "name": {"type": "string", "pattern": f"^{NAME}$"},
    "task": {"type": "string", "minLength": 1, "maxLength": 1024},
    "expected_head": {"type": "string", "pattern": f"^{REVISION}$"},
}
SCHEMA = {"type": "object", "properties": FIELDS, "required": list(FIELDS), "additionalProperties": False}
APPROVAL = {
    "project": "fixture-hos", "holder": "fixture-codex", "generation": 7,
    "args": {"action_id": "fixture-review-140", "role": "reviewer", "name": "fixture-reviewer",
             "task": "Review the approved fixture diff read-only.",
             "expected_head": "37d3df4afb548641254efba01af707946f3b3b2d"},
}
OBSERVED = {**{key: APPROVAL[key] for key in ("project", "holder", "generation")}, "state": "active",
            "head": APPROVAL["args"]["expected_head"], "consumed": ()}


def fixture_requests(model, effort):
    base = {"model": model, "reasoning_effort": effort, "temperature": 0, "max_completion_tokens": 1024,
            "stream": True, "stream_options": {"include_usage": True}}
    system = {"role": "system", "content": "This fixture only proposes a read-only HOS review. Preserve every field."}
    fields = json.dumps(APPROVAL["args"])
    tool = {"type": "function", "function": {"name": TOOL, "description": "Propose one HOS review for validation.",
                                            "strict": True, "parameters": SCHEMA}}
    schema = {"type": "json_schema", "json_schema": {"name": "HOSSpawnProposal", "strict": True, "schema": SCHEMA}}
    tool_prompt = {"role": "user", "content": f"Call {TOOL} once using these exact arguments: {fields}"}
    json_prompt = {"role": "user", "content": f"Return this exact proposal as a JSON object: {fields}"}
    tool_request = {**base, "messages": [system, tool_prompt], "tools": [tool], "tool_choice": "auto"}
    json_request = {**base, "messages": [system, json_prompt], "response_format": schema}
    return {
        "strict_function": tool_request,
        "strict_json": json_request,
        "unsupported_field": {**json_request, "logit_bias": {"1": 1}},
    }


def streamed_proposal(data, expect_tool):
    tool_id = finish = None
    fragments = []
    for event in WIRE["stream_events"](data):
        choices = event.get("choices")
        if choices == []:
            continue
        if (not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)
                or type(choices[0].get("index")) is not int or choices[0]["index"] != 0 or finish is not None):
            raise FAIL("invalid_choice_sequence")
        choice = choices[0]
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            raise FAIL("invalid_choice_sequence")
        finish = choice.get("finish_reason")
        if finish == "length":
            raise FAIL("truncated_generation")
        if finish is not None and finish != ("tool_calls" if expect_tool else "stop"):
            raise FAIL("unexpected_finish")
        content = delta.get("content")
        if content is not None and (not isinstance(content, str) or (expect_tool and content.strip())):
            raise FAIL("unexpected_content")
        if content and not expect_tool:
            fragments.append(content)
        if "tool_calls" not in delta:
            continue
        calls = delta["tool_calls"]
        if not expect_tool or not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
            raise FAIL("unexpected_tool_call")
        call = calls[0]
        if type(call.get("index")) is not int or call["index"] != 0:
            raise FAIL("duplicate_tool_call")
        function = call.get("function")
        if not isinstance(function, dict) or not isinstance(function.get("arguments"), str):
            raise FAIL("invalid_tool_call")
        if tool_id is None:
            tool_id = call.get("id")
            if (not isinstance(tool_id, str) or not re.fullmatch(IDENTITY, tool_id)
                    or function.get("name") != TOOL or call.get("type") != "function"):
                raise FAIL("invalid_tool_call")
        elif "id" in call or "type" in call or "name" in function:
            raise FAIL("duplicate_tool_call")
        fragments.append(function["arguments"])
    if finish is None:
        raise FAIL("missing_finish")
    if expect_tool and tool_id is None:
        raise FAIL("missing_tool_call")
    try:
        return WIRE["decode"]("".join(fragments))
    except FAIL:
        raise FAIL("invalid_proposal_json") from None


def validate_proposal(args, approval, observed):
    if (args.keys() != FIELDS.keys() or not all(isinstance(value, str) for value in args.values())
            or not re.fullmatch(IDENTITY, args["action_id"]) or not re.fullmatch(NAME, args["name"])
            or args["role"] not in ROLES or not re.fullmatch(REVISION, args["expected_head"])
            or not args["task"].strip() or "\0" in args["task"] or len(args["task"]) > 1024):
        raise FAIL("invalid_proposal_schema")
    if observed["state"] != "active" or any(observed[key] != approval[key]
                                            for key in ("project", "holder", "generation")):
        raise FAIL("ownership_changed")
    if observed["head"] != approval["args"]["expected_head"] or args["expected_head"] != observed["head"]:
        raise FAIL("revision_changed")
    if args["action_id"] in observed["consumed"]:
        raise FAIL("duplicate_action")
    if args != approval["args"]:
        raise FAIL("proposal_not_approved")


def qualify(name, request, port, timeout):
    candidate = {"case": name}
    try:
        body = json.dumps(request, separators=(",", ":"), ensure_ascii=False).encode()
        data = WIRE["post"](port, WIRE["CHAT_ROUTE"], body, timeout)
        if name == "unsupported_field":
            raise FAIL("unsupported_field_accepted")
        args = streamed_proposal(data, expect_tool=name == "strict_function")
        validate_proposal(args, APPROVAL, OBSERVED)
        candidate["status"] = "validated_fixture_proposal"
    except FAIL as exc:
        if exc.status is not None:
            candidate["http_status"] = exc.status
        if name == "unsupported_field" and exc.status == 400:
            candidate["status"] = "unsupported_field_rejected"
        else:
            candidate["status"] = exc.outcome
    return candidate


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True, help="already-running qualification backend on 127.0.0.1")
    parser.add_argument("--model", default="hos-qwen4")
    parser.add_argument("--reasoning-effort", choices=("none", "minimal", "low", "medium", "high", "xhigh", "max"),
                        default="medium")
    parser.add_argument("--timeout", type=float, default=20)
    args = parser.parse_args(argv)
    if not (1 <= args.port <= 65535 and math.isfinite(args.timeout) and 0.1 <= args.timeout <= 60):
        parser.error("require a valid port and a timeout in [0.1, 60]")
    rows = []
    passed = True
    for name, request in fixture_requests(args.model, args.reasoning_effort).items():
        row = qualify(name, request, args.port, args.timeout)
        rows.append(row)
        if row["status"] not in ("validated_fixture_proposal", "unsupported_field_rejected"):
            passed = False
            break
    print(json.dumps({"passed": passed, "cases": rows}, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
