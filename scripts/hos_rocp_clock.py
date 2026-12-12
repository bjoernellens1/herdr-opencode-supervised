"""Measure and bound the pinned ROCprofiler GPU clock under validation leases."""

import json
import math
import os
from pathlib import Path
import re
import runpy
import secrets
import shlex
import stat
import subprocess
import time

_DIGEST = "sha256:1e28365e3d4ad9b763670f7fb7206aeb8fc05d0efe47f53355b1ba7c13a3e777"
_IMAGE = f"ghcr.io/gufo-org/toolboxes/gufo-dev@{_DIGEST}"
_LABEL = "io.hos.overlap-clock"
_CID = re.compile(r"[0-9a-f]{64}")
_MAX_RANGE_NS = 2_000_000


def _witness_file():
    here = Path(__file__).resolve().parent
    installed = here / "gufo-profiler-clock.py"
    source = here.parent / "docs" / "bench" / installed.name
    return (installed if installed.is_file() else source).resolve(strict=True)


def _environment(hos):
    result = hos["ctl"]("show", "-p", "Environment", "--value", hos["unit"]("gpu"))
    overrides = [entry.partition("=")[2] for entry in shlex.split(result.stdout)
                 if entry.startswith("CONTAINERS_CONF_OVERRIDE=")]
    environment = dict(os.environ)
    for name in ("CONTAINER_HOST", "CONTAINER_CONNECTION", "CONTAINERS_CONF_OVERRIDE"):
        environment.pop(name, None)
    if overrides:
        expected = Path(hos["CONFIG"]) / "gufo-containers.conf"
        if overrides != [str(expected)] or not expected.is_file():
            raise RuntimeError("Unexpected Gufo container labels policy for clock calibration")
        environment["CONTAINERS_CONF_OVERRIDE"] = str(expected)
    return environment


def _podman(*args, environment, timeout=10, **kwargs):
    if "stdout" not in kwargs:
        kwargs["capture_output"] = True
    return subprocess.run(["/usr/bin/podman", "--remote=false", *args], env=environment, timeout=timeout,
                          text=True, **kwargs)


def _read_cid(receipt):
    try:
        fd = os.open(receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or not 64 <= info.st_size <= 65):
            raise RuntimeError("Unverified clock witness container ID file")
        value = stream.read(66).strip()
    if not _CID.fullmatch(value):
        raise RuntimeError("Invalid clock witness container ID file")
    return value


def _owned_state(cid, name, token, environment):
    result = _podman("container", "inspect", cid, environment=environment, check=True)
    records = json.loads(result.stdout)
    if len(records) != 1:
        raise RuntimeError("Cannot verify clock witness container ownership")
    record = records[0]
    if (record.get("Id") != cid or record.get("Name") != name or record.get("ImageDigest") != _DIGEST
            or record.get("Config", {}).get("Labels", {}).get(_LABEL) != token):
        raise RuntimeError("Clock witness container identity changed")
    return record["State"]


def _remove_witness(cid, receipt, name, token, environment):
    cid = cid or _read_cid(receipt)
    exists = _podman("container", "exists", cid or name, environment=environment).returncode
    if exists == 1:
        return
    if exists != 0 or cid is None:
        raise RuntimeError("Cannot verify clock witness cleanup without an owned container ID")
    state = _owned_state(cid, name, token, environment)
    options = ["--force", "--time", "2"] if state["Running"] else []
    _podman("rm", *options, cid, environment=environment, check=True)
    if _podman("container", "exists", cid, environment=environment).returncode != 1:
        raise RuntimeError("Clock witness container cleanup could not be verified")


def _run_witness(directory, witness, environment, cleanup):
    token = secrets.token_hex(12)
    name = f"hos-rocp-clock-{token}"
    receipt = directory / "cid"
    trace = directory / "trace"
    trace.mkdir(mode=0o700)
    create = ["create", "--name", name, "--cidfile", str(receipt), "--label", f"{_LABEL}={token}",
              "--init", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
              "--timeout=20", "--userns=keep-id:uid=1000,gid=1000", "--group-add=keep-groups",
              "--device=/dev/kfd", "--device=/dev/dri/renderD128", "--ulimit=core=0",
              "--tmpfs=/tmp:rw,nosuid,nodev,size=256m,mode=1777",
              "--tmpfs=/home/gufo:rw,nosuid,nodev,size=256m,mode=1777", "--env=ROCPROF_AGENT_INDEX=relative",
              "-v", f"{witness}:/probe.py:ro", "-v", f"{trace}:/trace:rw", "--entrypoint=/bin/rocprofv3",
              _IMAGE, "--kernel-trace", "--output-format", "csv", "-d", "/trace", "--",
              "/bin/python3", "/probe.py", "capture"]
    cid = None

    def release():
        try:
            _remove_witness(cid, receipt, name, token, environment)
        except BaseException as error:
            if cleanup is not None:
                cleanup["errors"].append({"backend": "gpu", "error": f"Clock witness cleanup: {error!r}"})
            raise

    try:
        created = _podman(*create, environment=environment, check=True)
        returned = created.stdout.strip()
        if not _CID.fullmatch(returned):
            raise RuntimeError("Clock witness launch did not return a full container ID")
        cid = returned
        if _read_cid(receipt) != cid:
            raise RuntimeError("Clock witness launch disagrees with its container ID receipt")
        _owned_state(cid, name, token, environment)
        with (directory / "capture.json").open("x") as capture, (directory / "container.log").open("x") as log:
            started = time.monotonic_ns()
            _podman("start", "--attach", cid, environment=environment, timeout=25,
                    stdout=capture, stderr=log, check=True)
            ended = time.monotonic_ns()
        state = _owned_state(cid, name, token, environment)
        if state["Running"] or state.get("Status") != "exited" or state.get("ExitCode") != 0:
            raise RuntimeError("Clock witness profiler did not exit successfully")
    except BaseException as primary:
        try:
            release()
        except BaseException as error:
            raise primary from error
        raise
    release()
    return started, ended


def _bounds(receipt):
    start, end = receipt["started_ns"], receipt["ended_ns"]
    lower, upper = receipt["min_offset_ns"], receipt["max_offset_ns"]
    if (any(type(value) is not int for value in (start, end, lower, upper))
            or not 0 < start < end or not 0 <= upper - lower <= _MAX_RANGE_NS
            or receipt["time_namespace"] != os.readlink("/proc/self/ns/time")):
        raise RuntimeError("Invalid clock witness bounds or time namespace")
    return start, end, lower, upper


def capture_clock(hos, directory, *, cleanup=None):
    """Run one private GPU-only witness and return the verified clock receipt."""
    hos["require_exclusive_experiment_fds"]("ROCprofiler clock calibration")
    hos["assert_off"]("gpu")
    directory = Path(directory)
    directory = directory.parent.resolve(strict=True) / directory.name
    parent = directory.parent.stat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.getuid() or parent.st_mode & 0o022:
        raise ValueError("Clock witness needs an owned evidence parent directory")
    witness = _witness_file()
    if any(":" in str(path) or any(ord(char) < 32 or ord(char) == 127 for char in str(path))
           for path in (directory, witness)):
        raise ValueError("Invalid clock witness mount path")
    directory.mkdir(mode=0o700)
    started, ended = _run_witness(directory, witness, _environment(hos), cleanup)
    capture = directory / "capture.json"
    traces = list((directory / "trace").glob("*/*_kernel_trace.csv"))
    if len(traces) != 1:
        raise RuntimeError("Clock witness did not emit exactly one owned dispatch trace")
    for path in (capture, traces[0]):
        info = path.lstat()
        if (path.resolve(strict=True) != path or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid() or info.st_nlink != 1 or not 0 < info.st_size <= 128 * 1024):
            raise RuntimeError("Invalid clock witness capture or dispatch trace file")
    score = runpy.run_path(str(witness))["score"]
    receipt = score(capture, traces[0])
    measured_start, measured_end, _, _ = _bounds(receipt)
    if not started <= measured_start < measured_end <= ended:
        raise RuntimeError("Clock witness timestamps fall outside the host launch interval")
    (directory / "calibration.json").write_text(json.dumps(receipt, indent=2) + "\n")
    hos["assert_off"]("gpu")
    return receipt


def _ns_range(seconds):
    if type(seconds) not in (int, float) or (type(seconds) is float and not math.isfinite(seconds)):
        raise RuntimeError("Invalid request clock bounds")
    numerator, denominator = seconds.as_integer_ratio()
    lower, remainder = divmod(numerator * 1_000_000_000, denominator)
    return lower, lower + bool(remainder)


def clock_bounds(before, after, spans):
    """Return a conservative clock offset and uncertainty for enclosed requests."""
    _, envelope_start, before_low, before_high = _bounds(before)
    envelope_end, _, after_low, after_high = _bounds(after)
    if envelope_start >= envelope_end or max(before_low, after_low) > min(before_high, after_high):
        raise RuntimeError("GPU clock witness bounds disagree before and after the benchmark")
    lower, upper = min(before_low, after_low), max(before_high, after_high)
    if upper - lower > _MAX_RANGE_NS:
        raise RuntimeError("Combined GPU and host clock uncertainty exceeds the validation limit")
    spans = list(spans)
    if not spans:
        raise RuntimeError("Clock validation needs at least one successful Gufo request span")
    for first, last in spans:
        start, _ = _ns_range(first)
        _, end = _ns_range(last)
        if not (first < last and envelope_start <= start < end <= envelope_end):
            raise RuntimeError("Successful Gufo request timing falls outside the calibration envelope")
    offset = (lower + upper) // 2
    return offset, max(offset - lower, upper - offset), [lower, upper]
