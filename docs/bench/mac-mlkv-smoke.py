#!/usr/bin/env python3
"""Guard one offline Qwen3.5-0.8B MLKV smoke on Apple Silicon."""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import platform
import pwd
import runpy
import signal
import stat
import subprocess
import sys
import tempfile
import time


PINS = Path(__file__).with_name("mac-mlkv-pins.json")
SYSCTL = "/usr/sbin/sysctl"
SANDBOX = "/usr/bin/sandbox-exec"
DEADLINE_SECONDS = 120
EXPECTED_ANSWER = "LIME"
TERMINATION_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


class PressureStop(ValueError):
    """The native pressure reading blocks this run."""


class AcceleratorBusy(ValueError):
    """A different operator or model holds the native Mac accelerator."""


class Admission:
    def __init__(self):
        self.pending_child = False
        self.child = None

    def spawn(self, *args, **kwargs):
        if self.child_unresolved():
            raise RuntimeError("The previous Core ML child has not been reaped")
        # A signal while Popen is returning leaves this reservation in place
        # until we have the exact child's handle and can prove its exit.
        self.child = None
        self.pending_child = True
        try:
            self.child = subprocess.Popen(*args, **kwargs)
        except (OSError, ValueError, subprocess.SubprocessError):
            self.pending_child = False
            raise
        self.pending_child = False
        return self.child

    def child_unresolved(self):
        return self.pending_child or (self.child is not None and self.child.poll() is None)


def benchmark_lease():
    adapter = Path(__file__).resolve().parents[2] / "scripts/hos-mac-gpu"
    functions = runpy.run_path(str(adapter))
    path = functions["benchmark_lease"]()
    functions["require_owned"](path.parent, stat.S_ISDIR)
    return path


@contextlib.contextmanager
def defer_termination():
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, TERMINATION_SIGNALS)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


@contextlib.contextmanager
def accelerator_lease():
    path = benchmark_lease()
    admission = Admission()
    fd = None
    try:
        with defer_termination():
            try:
                path.mkdir(mode=0o700)
            except FileExistsError as exc:
                raise AcceleratorBusy("Native Mac accelerator lease is already held") from exc
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        yield admission
    finally:
        if fd is not None:
            with defer_termination():
                try:
                    if admission.child_unresolved():
                        raise ValueError("Core ML child exit is unresolved; the Mac accelerator lease was retained")
                    original, current = os.fstat(fd), path.lstat()
                    if (original.st_dev, original.st_ino) != (current.st_dev, current.st_ino):
                        raise ValueError("Native Mac accelerator lease changed owner")
                    path.rmdir()
                finally:
                    os.close(fd)


@contextlib.contextmanager
def managed_admission():
    require_normal_pressure()
    previous = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGHUP, signal.SIGTERM)}
    try:
        with accelerator_lease() as admission:
            yield admission
    finally:
        for sig, old_handler in previous.items():
            signal.signal(sig, old_handler)


def require_normal_pressure():
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise ValueError("This smoke requires native Apple Silicon macOS")
    try:
        value = subprocess.check_output(
            (SYSCTL, "-n", "kern.memorystatus_vm_pressure_level"),
            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, text=True, timeout=1,
        ).strip()
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise PressureStop("Could not read native memory pressure") from exc
    if value in ("2", "4"):
        level = "warning" if value == "2" else "critical"
        raise PressureStop(f"Native memory pressure is {level} ({value})")
    if value != "1":
        raise PressureStop("Unexpected native memory pressure reading")


def stage_files(source, destination, files):
    source = source.resolve(strict=True)
    if not source.is_dir():
        raise ValueError("The artifact source must be a directory")
    for spec in files:
        require_normal_pressure()
        relative = Path(spec["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("The pinned path is outside the artifact root")
        artifact = source / relative
        if artifact.resolve(strict=True) != artifact or not artifact.is_file():
            raise ValueError(f"Expected a regular pinned file for {relative}")
        size = spec["size_bytes"]
        digest = hashlib.sha256() if "lfs_sha256" in spec else hashlib.sha1()
        if "lfs_sha256" not in spec:
            digest.update(f"blob {size}\0".encode())
        expected = spec.get("lfs_sha256", spec["git_blob_sha1"])
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(artifact, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as incoming, target.open("xb") as outgoing:
            info = os.fstat(incoming.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise ValueError(f"Unexpected size or file type for {relative}")
            copied = 0
            next_check = time.monotonic() + 0.25
            while copied < size:
                if time.monotonic() >= next_check:
                    require_normal_pressure()
                    next_check = time.monotonic() + 0.25
                data = incoming.read(min(size - copied, 8 * 1024 * 1024))
                if not data:
                    break
                digest.update(data)
                outgoing.write(data)
                copied += len(data)
            if copied != size or incoming.read(1) or digest.hexdigest() != expected:
                raise ValueError(f"Artifact digest or size mismatch for {relative}")


def stop_owned_child(child):
    if child.poll() is not None:
        return
    try:
        os.killpg(child.pid, signal.SIGTERM)
        child.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
    except ProcessLookupError:
        child.wait()


def run_child(binary, scratch, evidence, data, *, observe=None, admission=None):
    home = scratch / "home"
    temp = scratch / "tmp"
    home.mkdir()
    temp.mkdir()
    actual_home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    documents = [json.dumps(str(base / "Documents")) for base in (actual_home, home)]
    profile = ("(version 1) (allow default) (deny network*) "
               f"(deny file-read* (subpath {documents[0]}) (subpath {documents[1]}))")
    env = {"HOME": str(home), "TMPDIR": str(temp), "PATH": "/usr/bin:/bin",
           "CFFIXED_USER_HOME": str(home)}
    data["runner_sha256"] = hashlib.sha256(binary.read_bytes()).hexdigest()
    with (evidence / "runner.log").open("xb") as log:
        require_normal_pressure()
        start = time.monotonic()
        spawn = admission.spawn if admission is not None else subprocess.Popen
        with spawn(
            (SANDBOX, "-p", profile, str(binary), str(scratch / "model"), str(scratch / "tokenizer")),
            cwd=scratch, env=env, stdin=subprocess.DEVNULL, stdout=log,
            stderr=subprocess.STDOUT, start_new_session=True,
        ) as child:
            data["child_pid"] = child.pid
            data["child_started"] = True
            try:
                while child.poll() is None:
                    require_normal_pressure()
                    if time.monotonic() - start >= DEADLINE_SECONDS:
                        raise ValueError("The owned model child exceeded its deadline")
                    if observe is not None:
                        observe(child.pid)
                    time.sleep(0.25)
                data["child_exit"] = child.returncode
                require_normal_pressure()
                if child.returncode:
                    raise ValueError("The owned model child failed. See runner.log")
            finally:
                stop_owned_child(child)
                data["child_reaped"] = child.poll() is not None
                data["wall_seconds"] = round(time.monotonic() - start, 3)


def score(log):
    prefix = "HOS_MLKV_RESULT "
    results = [line[len(prefix):] for line in log.splitlines() if line.startswith(prefix)]
    if len(results) != 1:
        raise ValueError("Expected one native generation result")
    result = json.loads(results[0])
    if not isinstance(result, dict):
        raise ValueError("Expected a native generation result object")
    prompt, tokens, answer = (result.get(key) for key in ("prompt_tokens", "token_ids", "answer"))
    if (type(prompt) is not int or not 1 <= prompt <= 128 or
            not isinstance(tokens, list) or not 1 <= len(tokens) <= 16 or
            any(type(token) is not int or not 0 <= token < 248320 for token in tokens) or
            not isinstance(answer, str) or answer.strip() != EXPECTED_ANSWER):
        raise ValueError("Generation failed the exact answer or token checks")
    return result


def smoke(args):
    with managed_admission() as admission:
        smoke_with_admission(args, admission)


def smoke_with_admission(args, admission):
    binary = args.runner.resolve(strict=True)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("Supply the trusted executable built from the pinned source")
    pins = json.loads(PINS.read_text())
    evidence = args.evidence_dir
    evidence.mkdir(mode=0o700)
    data = {"runtime_source_pin": pins["runtime"]["revision"], "model": pins["model"]["revision"],
            "tokenizer": pins["tokenizer"]["revision"], "child_started": False,
            "ane_placement": "unverified", "accepted": False}
    try:
        with tempfile.TemporaryDirectory(prefix="hos-mac-mlkv-") as workdir:
            scratch = Path(workdir).resolve(strict=True)
            stage_files(args.model_dir, scratch / "model", pins["model"]["files"])
            stage_files(args.tokenizer_dir, scratch / "tokenizer", pins["tokenizer"]["files"])
            run_child(binary, scratch, evidence, data, admission=admission)
            data["result"] = score((evidence / "runner.log").read_text())
        data["accepted"] = True
    except (ValueError, OSError, KeyboardInterrupt) as exc:
        data["failure"] = str(exc) or "Interrupted"
        raise
    finally:
        (evidence / "receipt.json").write_text(json.dumps(data, indent=2) + "\n")


def interrupted(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="command", required=True)
    cmd.add_parser("preflight", help="check the native pressure gate without accessing artifacts")
    run = cmd.add_parser("run", help="one native smoke with previously verified offline build inputs")
    for option in ("model-dir", "tokenizer-dir", "runner", "evidence-dir"):
        run.add_argument(f"--{option}", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "preflight":
            require_normal_pressure()
            print("Native memory pressure is normal. No model or runtime was accessed.")
        else:
            smoke(args)
    except (PressureStop, AcceleratorBusy) as exc:
        parser.exit(75, f"mac-mlkv-smoke: {exc}\n")
    except (ValueError, OSError, KeyboardInterrupt) as exc:
        parser.exit(1, f"mac-mlkv-smoke: {str(exc) or 'Interrupted'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
