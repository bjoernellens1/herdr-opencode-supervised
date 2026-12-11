#!/usr/bin/env python3
"""Prepare and measure an isolated Q8 MTP/DFlash2 HOS agent probe."""

import argparse
import hashlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time


SCHEDULE = ((0, "q8-mtp", "E1"), (1, "q8", "E1"), (2, "q8", "I3"), (3, "q8-mtp", "I3"))
BUDGET_SCHEDULE = ((0, "q8-mtp", "I3"), (1, "q8-mtp", "I3"), (2, "q8-mtp", "R3"), (3, "q8-mtp", "R3"))
BUDGET_ROLES = {"implementer": ("medium", 16384, 384, 4096), "reviewer": ("xhigh", 32768, 3072, 8192)}
BUDGETED_BLOCKS = {1, 2}
BUDGET_RERUN_BLOCKS = {0, 3}
R3_RERUN_BRIEF = (
    "Compare two concrete SSE examples with the same prompt and completion usage: one with no cache measurement, "
    "and one with a separate native timing frame reporting a measured zero. Show the frame and the resulting "
    "cached_tokens field before and after the proposal in each case. Explain the effect on interpreting or "
    "aggregating cache hits, and cite the affected source path. Keep the checkout clean."
)
BACKEND_BUILD = "0.41.0 (06aea4c)"
OPENCODE_VERSION = "opencode v2.5.1"
GREEDY_RANGE = (8128, 8256)
GREEDY_LIMIT = 256
GREEDY_SEED = 309
GREEDY_TIMINGS = ("cache_n", "prompt_n", "prompt_ms", "predicted_n", "predicted_ms", "predicted_per_second")
FROZEN_COMMIT = "6c963dfdf7b16cec1f5dce28b493d7ccbdd7d353"
PHASES = {"llamacpp:prompt_seconds_total": "prefill_seconds_sum",
          "llamacpp:tokens_predicted_seconds_total": "decode_seconds_sum"}
COUNTERS = ("queue_samples", "queue_seconds_sum", "ttft_samples", "ttft_seconds_sum",
            "prefill_tokens_total", "cached_prompt_tokens_total", "generated_tokens_total",
            "prefill_seconds_sum", "decode_seconds_sum", "draft_tokens_proposed_total",
            "draft_tokens_accepted_total", "device_losses_total")
PROFILE = {"HOS_GPU_QUANTIZATION": "q8", "HOS_GPU_CONTEXT": "262144", "HOS_GPU_SESSIONS": "1",
           "HOS_GPU_CACHE_RAM_GIB": "0", "HOS_GPU_CACHE_DISK_GIB": "0", "HOS_GPU_THINK": "auto",
           "HOS_GPU_VISION": "0"}


def load_script(name, path):
    loader = SourceFileLoader(name, str(path))
    module = module_from_spec(spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path, value):
    with path.open("x") as stream:
        print(json.dumps(value, indent=2, allow_nan=False), file=stream)


def pinned_replace(value, old, new):
    if value.count(old) != 1:
        raise ValueError(f"Frozen launcher anchor changed: {old}")
    return value.replace(old, new)


def profiles(source):
    result = {}
    required = PROFILE.keys() | {"GUFO_MODEL_REL", "GUFO_DRAFT_REL", "GUFO_IMAGE", "GUFO_MODEL_DIR"}
    common = None
    for arm, expected in (("q8-mtp", "mtp"), ("q8", "dflash2")):
        path = source / "profiles" / (arm + ".env")
        settings = {}
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line == 'source "$HOME/.config/hos/host.env"':
                continue
            key, _, value = line.partition("=")
            if ((key not in (required | {"GUFO_SPECULATIVE"})) or
                    (not re.fullmatch(r"[A-Za-z0-9_.:/@-]+", value) and
                     (key, value) != ("GUFO_MODEL_DIR", '"$HOME/.local/share/hos/models"')) or
                    settings.setdefault(key, value) != value):
                raise ValueError("Unexpected variable or value in frozen Q8 profile")
        if (settings.pop("GUFO_SPECULATIVE", None) != expected or settings.keys() != required
                or any(settings[k] != v for k, v in PROFILE.items())):
            raise ValueError("Invalid frozen Q8 profile")
        if common is not None and settings != common:
            raise ValueError("Q8 profiles differ beyond speculation")
        common = settings
        result[path] = dict(settings, GUFO_SPECULATIVE=expected)
    return result


def prepare(source, target, control, *, budget_eval=False, budget_rerun=False):
    source, target = source.resolve(strict=True), target.resolve()
    if source.is_relative_to(target) or target.is_relative_to(source):
        raise ValueError("Probe directory must be separate from the frozen campaign")
    if not all(c.isalnum() or c in "/._-" for c in str(target)):
        raise ValueError("Use a probe directory path suitable for a systemd runtime drop-in")
    original_profiles = profiles(source)
    inputs = [source / name for name in ("agent_trials.py", "arm.sh", "frozen-gpu-server", "score_repairs.py")]
    launcher = (source / "arm.sh").read_text()
    launcher = pinned_replace(launcher, 'bench="$HOME/.local/state/hos/benchmarks/q4-q8-agent-6c963df"',
                              'bench=$(cd -- "$(dirname -- "$0")" && pwd -P)')
    launcher = pinned_replace(launcher, '"$repo/scripts/hos"', '"$bench/hos-control"')
    dropin = "94-hos-q8-budget-probe.conf" if budget_eval else "93-hos-q8-phase-probe.conf"
    launcher = pinned_replace(launcher, "92-hos-agent-quality.conf", dropin)
    launcher = pinned_replace(launcher, 'python "$bench/agent_trials.py" --block "$block" --arm "$arm"',
                              'python3 "$bench/probe.py" trial --root "$bench" --block "$block" --arm "$arm"')
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    (target / "profiles").mkdir(mode=0o700)
    for path in inputs:
        shutil.copy2(path, target / path.relative_to(source))
    for path, settings in original_profiles.items():
        (target / path.relative_to(source)).write_text("".join(f"{key}={value}\n" for key, value in settings.items()))
    (target / "arm.sh").write_text(launcher)
    shutil.copyfile(control, target / "hos-control")
    shutil.copyfile(__file__, target / "probe.py")
    shutil.copyfile(Path(__file__).with_name("gufo-token-count.py"), target / "gufo-token-count.py")
    staged = {str(path.relative_to(target)): file_hash(path) for path in target.rglob("*") if path.is_file()}
    schedule = BUDGET_SCHEDULE if budget_eval else SCHEDULE
    write_json(target / "manifest.json", {"schedule": schedule, "budget_eval": budget_eval,
                                          **({"budget_rerun": True, "capped_blocks": sorted(BUDGET_RERUN_BLOCKS)} if budget_rerun else {}),
                                          "source_commit": FROZEN_COMMIT, "staged": staged,
                                          "inputs": {str(p.relative_to(source)): file_hash(p) for p in inputs + list(original_profiles)}})


def measurement(hos):
    before_state, before_epoch = hos.gufo_service_epoch()
    if before_state != "active" or before_epoch is None:
        return None, {}
    status, body = hos.gufo_probe("/metrics")
    after_state, after_epoch = hos.gufo_service_epoch()
    if status != 200 or not body or (before_state, before_epoch) != (after_state, after_epoch):
        return None, {}
    metrics = hos.gufo_metric_totals(body)
    return before_epoch, {key: metrics.get(key) for key in COUNTERS}


def timing(before, after):
    epoch, initial = before
    end_epoch, final = after
    counters = dict.fromkeys(COUNTERS)
    if epoch and epoch == end_epoch:
        for key in counters:
            start, end = initial.get(key), final.get(key)
            if start is not None and end is not None and end >= start:
                counters[key] = end - start
    for name in ("ttft", "queue"):
        seconds, samples = counters[name + "_seconds_sum"], counters[name + "_samples"]
        counters[name + "_mean_seconds"] = seconds / samples if seconds is not None and samples else None
    for name, tokens_key in (("prefill", "prefill_tokens_total"), ("decode", "generated_tokens_total")):
        seconds, tokens = counters[name + "_seconds_sum"], counters[tokens_key]
        counters[name + "_tokens_per_second"] = tokens / seconds if seconds and tokens is not None else None
    drafted, accepted = counters["draft_tokens_proposed_total"], counters["draft_tokens_accepted_total"]
    counters["draft_acceptance"] = accepted / drafted if drafted and accepted is not None and accepted <= drafted else None
    return {"same_provider_epoch": bool(epoch and epoch == end_epoch), "provider_counters": counters}


def greedy_payload(lines):
    body = "\n".join(f'    {i}: ({i % 13}, "route_{i:04d}", {i % 29 == 0}),' for i in range(lines))
    messages = [
        {"role": "system", "content": "Implement Python code for this synthetic routing table. Return Python code only."},
        {"role": "user", "content": f"ROUTES = {{\n{body}\n}}\n\n"
         "Implement index_routes and select_route, then generate a comprehensive unittest class. Include at least "
         "twenty distinct tests of indexing, lookups, edge cases and bad inputs."},
    ]
    request = {"model": "hos-qwen4", "messages": messages, "max_completion_tokens": GREEDY_LIMIT,
               "temperature": 0, "presence_penalty": 0, "reasoning_effort": "none", "seed": GREEDY_SEED,
               "cache_prompt": False, "cache_persist": False,
               "stream": True, "stream_options": {"include_usage": True}}
    return json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()


def greedy_request(state_path, count):
    lower, upper = GREEDY_RANGE
    if state_path.exists():
        frozen = json.loads(state_path.read_text())
        lines = frozen["fixture_lines"]
        if type(lines) is not int or not 1 <= lines <= 1024:
            raise ValueError("Invalid greedy fixture length")
        payload = greedy_payload(lines)
        rendered = count(payload)
        if (hashlib.sha256(payload).hexdigest() != frozen["request_sha256"] or
                rendered != frozen["rendered_prompt_tokens"] or not lower <= rendered <= upper):
            raise ValueError("Greedy request or rendered size differs from the frozen control")
        return payload, frozen
    lo, hi = 1, 1024
    while lo <= hi:
        lines = (lo + hi) // 2
        payload = greedy_payload(lines)
        rendered = count(payload)
        if lower <= rendered <= upper:
            frozen = {"fixture_lines": lines, "request_sha256": hashlib.sha256(payload).hexdigest(),
                      "rendered_prompt_tokens": rendered}
            write_json(state_path, frozen)
            return payload, frozen
        if rendered < lower:
            lo = lines + 1
        else:
            hi = lines - 1
    raise ValueError("Greedy fixture could not render within the 8K window")


def greedy_stream(transport, payload, expected_prompt_tokens):
    counts = transport.completion_usage(payload)
    content, reasoning, finish, native = [], False, None, {}
    for event in transport.stream_events(payload):
        choices = event.get("choices", [])
        if not isinstance(choices, list):
            raise transport.ProbeFailure("unexpected_choice")
        for choice in choices:
            delta = choice.get("delta", {}) if isinstance(choice, dict) else None
            if not isinstance(delta, dict) or choice.get("index") != 0 or delta.get("tool_calls"):
                raise transport.ProbeFailure("unexpected_choice")
            if isinstance(delta.get("content"), str):
                content.append(delta["content"])
            if delta.get("reasoning_content") or delta.get("reasoning"):
                reasoning = True
            reason = choice.get("finish_reason")
            if reason is not None:
                if finish is not None or reason not in {"length", "stop", "content_filter"}:
                    raise transport.ProbeFailure("unexpected_finish")
                finish = reason
        values = event.get("timings")
        if isinstance(values, dict):
            native.update({key: value for key, value in values.items() if key in GREEDY_TIMINGS
                           and type(value) in (int, float) and math.isfinite(value) and value >= 0})
    if finish is None:
        raise transport.ProbeFailure("missing_finish")
    output = "".join(content).encode()
    passed = (counts["prompt_tokens"] == expected_prompt_tokens and bool(output) and not reasoning
              and finish == "length" and counts["completion_tokens"] == GREEDY_LIMIT)
    return {**counts, "finish_reason": finish, "output_sha256": hashlib.sha256(output).hexdigest(),
            "thinking_observed": reasoning, "passed_completion": passed, "native_timings": native}


def run_greedy(root, hos, agent_epoch):
    transport = load_script("speculation_token_count", root / "gufo-token-count.py")
    transport.MAX_REQUEST = 64 * 1024
    transport.PROBE_OUTPUT = GREEDY_LIMIT
    port = hos.PORTS["gpu"]

    def count(body):
        return transport.rendered_count(transport.post(port, transport.COUNT_ROUTE, body, 15))

    result = {"passed_completion": False}
    try:
        if not agent_epoch or hos.gufo_service_epoch() != ("active", agent_epoch):
            raise transport.ProbeFailure("agent_provider_epoch_changed")
        payload, frozen = greedy_request(root / "greedy-input.json", count)
        result.update(frozen)
        before = measurement(hos)
        if hos.gufo_service_epoch() != ("active", agent_epoch):
            raise transport.ProbeFailure("agent_provider_epoch_changed")
        started = time.monotonic()
        try:
            raw = transport.post(port, transport.CHAT_ROUTE, payload, 90)
            result.update(greedy_stream(transport, raw, frozen["rendered_prompt_tokens"]))
        finally:
            result["client_wall_seconds"] = round(time.monotonic() - started, 3)
            result["phase"] = timing(before, measurement(hos))
            if hos.gufo_service_epoch() != ("active", agent_epoch):
                result["passed_completion"] = False
                result["error"] = "agent_provider_epoch_changed"
    except transport.ProbeFailure as exc:
        result["error"] = exc.outcome
    return result


def trial_path(root, block, arm, task):
    return root / "results" / f"block-{block}" / arm / task


def budget_config(hos, block, role, *, budget_rerun=False):
    effort, output, budget, reserve = BUDGET_ROLES[role]
    original = hos.local_opencode_config
    limit = budget if block in (BUDGET_RERUN_BLOCKS if budget_rerun else BUDGETED_BLOCKS) else None

    def configure(backend, actual_role, *args, **kwargs):
        overlay = original(backend, actual_role, *args, **kwargs)
        worker = overlay["providers"]["hos-gpu"]["models"]["worker"]
        if ((backend, actual_role, worker["body"]["reasoning_effort"], worker["limit"]["output"]) !=
                ("gpu", role, effort, output) or "reasoning_budget_tokens" in worker["body"]):
            raise RuntimeError("The matched trial requires its original effort and output cap")
        # Set the same explicit Chat cap in both arms. OpenCode's advertised model limit
        # alone does not guarantee a max_completion_tokens field on the HTTP request.
        worker["body"]["max_completion_tokens"] = output
        if limit is not None:
            hos.preview_reasoning_budget(overlay, {"effort": effort}, limit, reserve)
        return overlay

    hos.local_opencode_config = configure
    return {"arm": "capped" if limit is not None else "control", "role": role,
            "effort": effort, "output_cap": output, "reasoning_budget_tokens": limit, "visible_tool_reserve": reserve}


def budget_completion(path, policy):
    steps = []
    visible_messages = set()
    final_visible = False
    with path.open() as stream:
        for line in stream:
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                return {"steps": len(steps), "usage_complete": False, "completion_qualified": False}
            part = event.get("part")
            message = part.get("messageID") if isinstance(part, dict) else None
            if event.get("type") == "text" and isinstance(message, str):
                text = part.get("text")
                if isinstance(text, str) and text.strip():
                    visible_messages.add(message)
            elif event.get("type") == "step_finish":
                tokens = part.get("tokens") if isinstance(part, dict) else None
                if not isinstance(tokens, dict):
                    return {"steps": len(steps) + 1, "usage_complete": False, "completion_qualified": False}
                steps.append((part.get("reason"), tokens.get("reasoning"), tokens.get("output")))
                final_visible = isinstance(message, str) and message in visible_messages
    available = bool(steps) and all(type(value) is int and value >= 0 for _, *counters in steps for value in counters)
    if not available:
        return {"steps": len(steps), "usage_complete": False, "completion_qualified": False}
    generation, reasoning_limit = policy["output_cap"], policy["reasoning_budget_tokens"]
    peak_reasoning = max(reasoning for _, reasoning, _ in steps)
    finish_ok = (len(steps) > 1 and steps[-1][0] == "stop" and steps[-1][2] > 0 and final_visible
                 and all(why == "tool-calls" for why, *_ in steps[:-1]))
    return {"steps": len(steps), "usage_complete": True, "final_stop": steps[-1][0] == "stop", "final_visible": final_visible,
            "tool_call_steps": sum(why == "tool-calls" for why, *_ in steps),
            "reasoning_tokens": sum(reasoning for _, reasoning, _ in steps),
            "output_tokens": sum(output for _, _, output in steps), "peak_reasoning": peak_reasoning,
            "completion_qualified": finish_ok
            and all(reasoning + output <= generation for _, reasoning, output in steps)
            and (reasoning_limit is None or peak_reasoning <= reasoning_limit + 8)}


def run_trial(root, block, arm, *, budget_eval=False, budget_rerun=False):
    schedule = BUDGET_SCHEDULE if budget_eval else SCHEDULE
    task = next((task for b, a, task in schedule if (b, a) == (block, arm)), None)
    if task is None:
        raise ValueError("Trial is outside the frozen schedule")
    source = load_script("speculation_agent_trials", root / "agent_trials.py")
    if source.SHA != FROZEN_COMMIT:
        raise ValueError("Unexpected frozen HOS source commit")
    hos = load_script("speculation_control", root / "hos-control")
    hos.GUFO_MEASUREMENTS.update(PHASES)
    hos.require_exclusive_experiment_fds()
    version = source.assert_reserved(hos, arm)
    if version != BACKEND_BUILD:
        raise RuntimeError("Wrong Gufo build for this probe")
    expected = "mtp" if arm == "q8-mtp" else "dflash2"
    env = hos.host_env()
    if env.get("GUFO_SPECULATIVE") != expected or any(env.get(k) != v for k, v in PROFILE.items()):
        raise RuntimeError("Host probe settings differ from the frozen profile")
    _, role, prompt = next(item for item in source.TASKS if item[0] == task)
    if budget_rerun and task == "R3":
        prompt = pinned_replace(prompt, "Include one concrete SSE evidence case. Make no edits.", R3_RERUN_BRIEF)
    policy = budget_config(hos, block, role, budget_rerun=budget_rerun) if budget_eval else None
    original_run, original_version_check = hos.run_child, hos.require_opencode_v2
    sample = {}

    def pinned_version(cli):
        version = original_version_check(cli)
        if version != OPENCODE_VERSION:
            raise RuntimeError("Wrong OpenCode version for this probe")
        return version

    def timed_run(argv, *args, **kwargs):
        sample["before"] = measurement(hos)
        state, epoch = hos.gufo_service_epoch()
        sample["agent_epoch"] = epoch if state == "active" else None
        if policy is not None:
            argv = [*argv[:-1], "--archived", "--title", "HOS reasoning budget fixture", argv[-1]]
        started = time.monotonic()
        try:
            return original_run(argv, *args, **kwargs)
        finally:
            sample["cli_wall_seconds"] = round(time.monotonic() - started, 3)
            sample["after"] = measurement(hos)

    # Hook the model subprocess so workspace setup and post-run scoring stay outside the measured provider window.
    hos.run_child = timed_run
    hos.require_opencode_v2 = pinned_version
    source.run_trial(hos, version, block, arm, task, role, prompt)
    phase = timing(sample["before"], sample["after"])
    phase["cli_wall_seconds"] = sample["cli_wall_seconds"]
    path = trial_path(root, block, arm, task)
    write_json(path / "phase.json", phase)
    if policy is None:
        write_json(path / "greedy.json", run_greedy(root, hos, sample["agent_epoch"]))
    else:
        completion = budget_completion(path / "native.jsonl", policy)
        native = json.loads((path / "result.json").read_text())
        reconciled = completion["steps"] == native["completed_requests"]
        generated_agrees = completion["usage_complete"] and (
            completion["reasoning_tokens"] + completion["output_tokens"] == native["generated_tokens"])
        completion["request_count_agrees"] = reconciled
        completion["generated_token_count_agrees"] = generated_agrees
        completion["completion_qualified"] &= (
            reconciled and generated_agrees and phase["same_provider_epoch"] and native["exit_status"] == 0
            and native["native_sessions"] == 1 and native["error_events"] == 0 and native["tool_events"] > 0
        )
        write_json(path / "budget.json", {"policy": policy, "completion": completion})


def report(root, *, budget_eval=False):
    result = []
    input_path = root / "greedy-input.json"
    frozen = json.loads(input_path.read_text()) if input_path.is_file() else {}
    schedule = BUDGET_SCHEDULE if budget_eval else SCHEDULE
    for block, arm, task in schedule:
        path = trial_path(root, block, arm, task)
        row = {"block": block, "arm": arm, "task": task}
        if (path / "result.json").is_file():
            native = json.loads((path / "result.json").read_text())
            if (native["block"], native["arm"], native["task"], native["source_commit"]) != (block, arm, task, FROZEN_COMMIT):
                raise ValueError("Probe result identity differs from the schedule")
            row.update({key: native[key] for key in ("wall_seconds", "exit_status", "native_sessions", "effort",
                                                     "opencode_version", "completed_requests", "generated_tokens")})
        phase_path, acceptance_path = path / "phase.json", path / "acceptance.json"
        row["phase"] = json.loads(phase_path.read_text()) if phase_path.is_file() else None
        greedy_path = path / "greedy.json"
        greedy = json.loads(greedy_path.read_text()) if greedy_path.is_file() else None
        if greedy and "request_sha256" in greedy and any(greedy.get(key) != frozen.get(key)
                for key in ("request_sha256", "rendered_prompt_tokens")):
            raise ValueError("A recorded greedy control differs from the shared input")
        row["greedy_control"] = greedy
        if budget_eval:
            budget = path / "budget.json"
            row["budget"] = json.loads(budget.read_text()) if budget.is_file() else None
        row["accepted"] = None
        if acceptance_path.is_file():
            decision = json.loads(acceptance_path.read_text()).get("accepted")
            completed = (row.get("exit_status"), row.get("native_sessions")) == (0, 1)
            if type(decision) is not bool or (decision and not completed):
                raise ValueError("Invalid acceptance for this probe trial")
            row["accepted"] = decision
        result.append(row)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "prepare", "run", "trial", "report"))
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--block", type=int)
    parser.add_argument("--arm")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--budget-eval", action="store_true", help="plan or prepare the original matched I3/R3 budget cases")
    modes.add_argument("--budget-rerun", action="store_true", help="plan or prepare the reversed I3/R3 budget follow-up")
    parser.add_argument("--hos", type=Path, default=Path.home() / ".local/bin/hos")
    args = parser.parse_args()
    root = args.root.resolve()
    budget_eval = args.budget_eval or args.budget_rerun
    if budget_eval and args.action not in ("plan", "prepare"):
        parser.error("budget options apply to plan or prepare; other actions use the staged plan")
    if args.action == "plan":
        schedule = BUDGET_SCHEDULE if budget_eval else SCHEDULE
        capped = sorted(BUDGET_RERUN_BLOCKS if args.budget_rerun else BUDGETED_BLOCKS)
        print(json.dumps({"schedule": schedule, "profile": PROFILE,
                          **({"capped_blocks": capped, "roles": BUDGET_ROLES} if budget_eval else {})}, indent=2))
    elif args.action == "prepare":
        if args.source is None:
            parser.error("prepare requires --source")
        prepare(args.source, root, Path(__file__).resolve().parents[2] / "scripts/hos",
                budget_eval=budget_eval, budget_rerun=args.budget_rerun)
    elif args.action == "run":
        if (root / "results").exists():
            parser.error("Use a fresh staged probe directory for a new run")
        manifest = json.loads((root / "manifest.json").read_text())
        if any(file_hash(root / name) != checksum for name, checksum in manifest["staged"].items()):
            parser.error("A staged probe input changed after preparation")
        schedule = BUDGET_SCHEDULE if manifest.get("budget_eval") is True else SCHEDULE
        if manifest["schedule"] != [list(row) for row in schedule]:
            parser.error("Prepared schedule changed")
        if manifest.get("budget_rerun") is True and (
                manifest.get("budget_eval") is not True or manifest.get("capped_blocks") != sorted(BUDGET_RERUN_BLOCKS)):
            parser.error("Prepared reasoning budget order changed")
        for block, arm, _ in schedule:
            subprocess.run([str(args.hos.resolve(strict=True)), "experiment", "--exclusive", "--",
                            str(root / "arm.sh"), str(block), arm], check=True)
        subprocess.run([sys.executable, str(root / "score_repairs.py")], check=True)
    elif args.action == "trial":
        manifest = json.loads((root / "manifest.json").read_text())
        run_trial(root, args.block, args.arm, budget_eval=manifest.get("budget_eval") is True,
                  budget_rerun=manifest.get("budget_rerun") is True)
    else:
        manifest_path = root / "manifest.json"
        manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
        print(json.dumps(report(root, budget_eval=manifest.get("budget_eval") is True), indent=2, allow_nan=False))


if __name__ == "__main__":
    os.umask(0o077)
    sys.dont_write_bytecode = True
    main()
