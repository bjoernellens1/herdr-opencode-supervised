#!/usr/bin/env python3
"""Verify two native Pi turns on one reserved physical FastFlowLM invocation."""

import argparse
from contextlib import ExitStack, suppress
import hashlib
import io
import json
import os
from pathlib import Path
import re
import runpy
import signal
import tempfile
import threading
import time
import uuid
from unittest.mock import patch

from native_opencode_readiness import is_prompt
from private_hos_managed_chat_panel import interrupted, reserved_npu, SCRIPTS
from private_managed_acp import require


MODEL = "qwen3.5:4b"
MARKER = "81527"
PROMPTS = (f"Remember the numeric verification key {MARKER}. Reply with only {MARKER}. Use no tools.",
           "Recall the numeric verification key from my first message. Reply with only that number. Use no tools.")


def inherited_npu_fd(hos):
    protected = (hos.STATE / "npu.lock").lstat()
    for path in Path("/proc/self/fdinfo").iterdir():
        with suppress(OSError):
            descriptor = int(path.name)
            info = os.fstat(descriptor)
            if ((info.st_dev, info.st_ino) == (protected.st_dev, protected.st_ino)
                    and re.search(r"^lock:\s+\d+:\s+FLOCK\s+ADVISORY\s+WRITE\s+", path.read_text(), re.MULTILINE)):
                return descriptor
    raise RuntimeError("The exact NPU experiment lease was not inherited")


def request_progress(samples, started, ended):
    active = [row["completed"] for row in samples if started <= row["started_ns"] <= row["ended_ns"] <= ended]
    deltas = [right[key] - left[key] for left, right in zip(active, active[1:]) for key in left.keys() & right.keys()]
    require(deltas and all(delta >= 0 for delta in deltas) and sum(deltas) > 0,
            f"No verified owned XDNA completions during the Pi request ({len(active)} samples)")
    return {"native_xdna_samples_in_request": len(active), "native_xdna_completions": sum(deltas)}


def native_turn(driver, spec, fds, session, prompts, sample, verify_reply):
    samples, errors, requests = [], [], []
    done = threading.Event()
    original = driver.ModelRelay.forward

    def observe():
        try:
            while not done.is_set():
                samples.append(sample())
                done.wait(.025)
        except Exception as error:
            errors.append(error)

    def forward(relay, request):
        users = [row["content"] for row in request["messages"] if row["role"] == "user"]
        require(not requests and relay.server.target == (18081, "/v1/chat/completions", {})
                and relay.server.model_args == {"chat_template_kwargs": {"enable_thinking": False}}
                and request["model"] == MODEL and len(users) == len(prompts)
                and all(is_prompt(content, prompt) for content, prompt in zip(users, prompts)),
                "The Pi relay did not receive the exact approved FastFlowLM text turn")
        observed = {"started_ns": time.monotonic_ns(), "session": relay.server.session_id}
        requests.append(observed)
        try:
            return original(relay, request)
        finally:
            observed["ended_ns"] = time.monotonic_ns()

    monitor = threading.Thread(target=observe, daemon=True)
    monitor.start()
    try:
        stdout = io.StringIO()
        with patch.object(driver.ModelRelay, "forward", forward), tempfile.TemporaryFile() as stderr:
            result = driver.run(spec, prompts[-1], stdout, stderr, session_id=session, timeout=30, lease_fds=fds)
            if result.status != 0:
                stderr.seek(0)
                detail = stderr.read(1024).decode(errors="replace").strip()
                raise RuntimeError(f"Native Pi turn failed with status {result.status}: {detail}")
    finally:
        done.set()
        monitor.join(5)
        require(not monitor.is_alive(), "The owned FastFlowLM sampler did not stop")
    if errors:
        raise RuntimeError("Failed to sample the owned FastFlowLM invocation") from errors[0]
    require(result.session_id and session in (None, result.session_id) and len(requests) == 1
            and requests[0]["session"] == result.session_id, "The Pi turn did not retain the exact native session")
    require(verify_reply(stdout.getvalue().encode(), result.session_id) == MARKER, "Native Pi returned the wrong marker")
    started, ended = (requests[0][field] for field in ("started_ns", "ended_ns"))
    return result.session_id, {"wire_interval_ns": [started, ended], **request_progress(samples, started, ended)}


def benchmark(package):
    root = SCRIPTS.parent
    npu = runpy.run_path(str(root / "docs/bench/npu-qualification.py"))
    verify_reply = runpy.run_path(str(root / "docs/bench/gufo-managed-worker-restart.py"))["native_pi_reply"]
    hos = npu["load_script"]("physical_pi_npu_hos", SCRIPTS / "hos")
    hos.require_exclusive_experiment_fds("Physical native Pi on FastFlowLM")
    require(not os.environ.get("HOS_HOST_ENV"), "Use the installed host defaults for FastFlowLM")
    config = hos.CONFIG / "host.env"
    original_config = hashlib.sha256(config.read_bytes()).digest()
    driver = hos.pi_driver()
    driver.package_cli(package)
    with tempfile.TemporaryDirectory(prefix="hos-physical-pi-npu-") as directory:
        private = Path(directory)
        repo, checkout = private / "source", private / "worker"
        repo.mkdir(mode=0o700)
        git = npu["git"]
        git(repo, "init", "-q")
        git(repo, "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-qm", "Pin private Pi NPU trial")
        git(repo, "worktree", "add", "-q", "--detach", str(checkout))
        checkout = hos.check_worktree(checkout)
        args = argparse.Namespace(harness="pi", backend="npu", npu_profile="light", role="explorer",
                                  share=False, pi_package=str(package))
        options = hos.pi_worker_options(args, checkout)
        require((options["npu_model"], options["context"], options["output_limit"]) == (MODEL, 32768, 2048),
                "The Pi candidate did not bind the exact FastFlowLM Light configuration")
        hos.ASSIGNMENTS = private / "assignments"
        spec = hos.prepare_pi_job(checkout, args.role, uuid.uuid4().hex, options)
        worktree_lease = "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]
        turns, readings = [], []
        with ExitStack() as locks:
            fds = (inherited_npu_fd(hos), *hos.acquire(locks, ["agent-npu"]), *hos.worktree_lock(locks, checkout))
            with reserved_npu() as (owner, model, epoch, floor, read_activity):
                require(model == MODEL, "The exact owned FastFlowLM model changed")

                def sample():
                    available = owner.mem_available_gib()
                    require(available >= floor, "Native Pi crossed the NPU memory floor")
                    readings.append(available)
                    return read_activity()

                session, first = native_turn(driver, spec, fds, None, PROMPTS[:1], sample, verify_reply)
                path = driver.native_session(spec.state_dir / "sessions", session)
                prefix = driver.transcript_prefix(path)
                continued, second = native_turn(driver, spec, fds, session, PROMPTS, sample, verify_reply)
                require(continued == session and driver.transcript_prefix(path, prefix[0]) == prefix
                        and driver.transcript_prefix(path)[0] > prefix[0],
                        "The native Pi transcript did not append to the original session")
                sample()
                turns.extend((first, second))
                require(not git(checkout, "status", "--porcelain"), "The read-only Pi fixture changed its worktree")
        require(all(hos.lease_status(name) == "free" for name in ("agent-npu", worktree_lease)),
                "The private Pi worker or checkout retained a lease")
    require(hashlib.sha256(config.read_bytes()).digest() == original_config, "The installed host profile changed")
    return {"verified": True, "backend": "physical FastFlowLM", "model": MODEL, "context": spec.context,
            "npu_invocation": epoch, "pi_session": session, "same_native_session_and_transcript": True,
            "turns": turns, "minimum_available_gib": min(readings), "memory_floor_gib": floor,
            "managed_npu_released_and_selector_restored": True, "worker_and_worktree_leases_released": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pi-prefix", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    require(args.pi_prefix.is_absolute() and args.pi_prefix.resolve(strict=True) == args.pi_prefix,
            "Supply the canonical pinned Pi package path")
    require(args.output.is_absolute() and not args.output.exists() and not args.output.is_symlink(),
            "Supply a new absolute receipt path")
    os.umask(0o077)
    previous = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGHUP, signal.SIGTERM)}
    try:
        result = benchmark(args.pi_prefix)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    with args.output.open("x") as stream:
        print(json.dumps(result, indent=2, allow_nan=False), file=stream)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
