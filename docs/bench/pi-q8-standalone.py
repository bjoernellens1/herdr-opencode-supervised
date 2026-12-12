#!/usr/bin/env python3
"""Verify an explicitly pinned Q8 Pi worker with a private native session."""

import argparse
from contextlib import ExitStack, suppress
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tempfile
import uuid


ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
KEY = "HOS-Q8-PI-71"


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def inherited_gpu_fd(hos):
    pin = (hos["STATE"] / "gpu.lock").stat()
    for path in Path("/proc/self/fd").iterdir():
        with suppress(OSError):
            entry = path.stat()
            if (entry.st_dev, entry.st_ino) == (pin.st_dev, pin.st_ino):
                return int(path.name)
    raise RuntimeError("The GPU experiment lease is not inherited")


def benchmark(package, vision=False):
    hos = runpy.run_path(str(ROOT / "scripts/hos"))
    replay = runpy.run_path(str(HERE / "gufo-stall-replay.py"))
    profile = runpy.run_path(str(HERE / "gufo-projector-overhead.py"))
    replies = runpy.run_path(str(HERE / "gufo-managed-worker-restart.py"))
    visual = profile["VISION"]
    hos["require_exclusive_experiment_fds"]("Q8 standalone Pi qualification")
    require(not os.environ.get("HOS_HOST_ENV"), "use the installed host defaults outside the candidate")
    host = hos["host_env"]()
    floor = hos["mem_floor_gib"](host)
    models = hos["model_roots"](host)[0]["gufo"].resolve(strict=True)
    if vision:
        with (models / profile["PROJECTOR"]).open("rb") as projector:
            require(hashlib.file_digest(projector, "sha256").hexdigest() == visual["PROJECTOR_SHA256"],
                    "unexpected BF16 projector bytes")
    image = subprocess.check_output(
        ["podman", "image", "inspect", "--format", '{{.Digest}} {{index .Labels "org.gufo.engine.revision"}}',
         profile["IMAGE"]], text=True, timeout=5).strip()
    require(image == f"{profile['IMAGE'].split('@', 1)[1]} {profile['REVISION']}", "unexpected Gufo image")
    for backend in ("gpu", "npu"):
        hos["assert_off"](backend)
        require(not hos["shared_active"](backend), "active HOS shared session")
    holders = subprocess.run(["fuser", "/dev/kfd"], capture_output=True, timeout=5)
    require(holders.returncode == 1 and not (holders.stdout or holders.stderr), "physical GPU has unverifiable holders")
    config = hos["CONFIG"] / "host.env"
    original_config = hashlib.sha256(config.read_bytes()).digest()

    with tempfile.TemporaryDirectory(prefix="hos-pi-q8-") as directory, ExitStack() as locks:
        root = Path(directory)
        repo, checkout, cache = (root / part for part in ("repo", "checkout", "cache"))
        repo.mkdir()
        cache.mkdir()
        git = ["git", "-C", str(repo), "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
               "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
        subprocess.run([*git, "init", "-q"], check=True)
        images = []
        if vision:
            visual["load_images"]()
            images = [f"{name}.png" for name in visual["CASES"]["mixed"][0]]
            for name in images:
                shutil.copyfile(HERE / "vision-fixtures" / name, repo / name)
            subprocess.run([*git, "add", "--", *images], check=True)
        subprocess.run([*git, "commit", "--allow-empty", "-qm", "Pi Q8 fixture"], check=True)
        subprocess.run([*git, "worktree", "add", "-q", "--detach", str(checkout)], check=True)
        checkout = hos["check_worktree"](checkout)
        fds = [inherited_gpu_fd(hos), *hos["acquire"](locks, ["agent-gpu"]), *hos["worktree_lock"](locks, checkout)]
        settings = profile["private_profile"](models, cache, vision, host, floor)
        hos["check_memory"]("gpu", settings)
        with (profile["watch_memory"](hos, floor) as readings,
              replay["managed"](hos, root, (ROOT / "scripts/gpu-server").read_text(), settings, "hos-gufo") as epoch):
            args = argparse.Namespace(harness="pi", backend="gpu", role="explorer", share=False,
                                      pi_package=str(package), effort="medium" if vision else "off", pi_image=images)
            options = hos["pi_worker_options"](args, checkout)
            relative = Path(options["model_relative"])
            projector = Path(options["projector_relative"]) if vision else None
            host_identity = hos["attest_pi_gpu_profile"](relative, 262144, projector=projector)
            require(host_identity["unit"][0] == epoch, "Pi did not attest the owned Q8 invocation")
            job = uuid.uuid4().hex
            hos["prepare_pi_job"].__globals__["ASSIGNMENTS"] = root / "assignments"
            spec = hos["prepare_pi_job"](checkout, args.role, job, options)
            session = None
            prompts = (
                f"Remember verification key {KEY}. Return only that key and use no tools.",
                "Return only the exact verification key from my first message. Use no tools.",
            )
            scores = []
            if vision:
                cases = (visual["CASES"]["mixed"], visual["FOLLOWUPS"]["mixed_followup"])
                prompts = tuple(f"{case[1]} Reply with only a JSON object using the named keys. Use no tools."
                                for case in cases)
            for turn, prompt in enumerate(prompts):
                require(hos["attest_pi_gpu_profile"](relative, spec.context, projector=projector) == host_identity,
                        "Q8 invocation changed before its Pi turn")
                argv = hos["pi_worker_command"](spec, session, 40, fds)
                result = subprocess.run(argv, cwd=checkout, input=prompt.encode(), capture_output=True,
                                        pass_fds=fds, timeout=50)
                require(result.returncode == 0, f"Native Pi turn failed with exit {result.returncode}")
                rows = [json.loads(line) for line in result.stdout.splitlines() if line.startswith(b"{")]
                observed, = [row["sessionID"] for row in rows if row.get("type") == "pi_session"]
                require(session is None or session == observed, "Pi did not resume the exact Q8 native session")
                reply = replies["native_pi_reply"](result.stdout, observed)
                if vision:
                    score = visual["score"](reply, cases[turn][2])
                    require(score["earned"] == score["possible"], f"native Pi vision failed its fact checks: {score}")
                    scores.append(score)
                else:
                    require(reply == KEY, "native Pi returned the wrong verification key")
                session = observed
            require(hos["attest_pi_gpu_profile"](relative, spec.context, projector=projector) == host_identity,
                    "the native Q8 owner changed during the two turns")
            status, body = hos["gufo_probe"]("/slots")
            require(status == 200 and hos["gufo_slot_totals"](body)["processing_slots"] == 0,
                    "the native GPU slot did not drain")
            require(not subprocess.check_output(["git", "-C", str(checkout), "status", "--porcelain"]),
                    "the read-only Pi fixture changed its worktree")
    require(hashlib.sha256(config.read_bytes()).digest() == original_config, "the installed host profile changed")
    return {"verified": True, "backend": "physical Gufo Q8/MTP", "context": 262144, "slots": 1,
            "pi_session": session, "same_native_session": True, "turns": len(prompts),
            "vision": vision, "vision_scores": scores, "min_available_gib": min(readings), "owned_cleanup_verified": True}


if __name__ == "__main__":
    parse = argparse.ArgumentParser(description=__doc__)
    parse.add_argument("--pi-prefix", type=Path, required=True)
    parse.add_argument("--vision", action="store_true", help="qualify two PNGs and a native same-session visual recall")
    options = parse.parse_args()
    require(options.pi_prefix.is_absolute(), "use an absolute pinned Pi install path")
    print(json.dumps(benchmark(options.pi_prefix, options.vision), indent=2))
