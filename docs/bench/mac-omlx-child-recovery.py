"""Qualify readiness and recovery of one disposable Mac oMLX service."""

import argparse
from contextlib import contextmanager
import ctypes
from dataclasses import asdict, dataclass
import datetime
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import runpy
import shutil
import signal
import socket
import stat
import subprocess as sp
import sys
import time


ENV = {"PATH": "/usr/bin:/bin:/usr/sbin", "LC_ALL": "C"}
PS = "/bin/ps"
CODESIGN = "/usr/bin/codesign"
INPUT_FILES = ("image", "splash_archive", "model_dir", "draft_dir")
OMLX_EXECUTABLE = "oMLX.app/Contents/Resources/Python/cpython-3.11/bin/python3.11"
RECOVERY_SECONDS = 75
NO_RESTART_SECONDS = 3


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checked_module(path, sha256):
    require(path.is_file() and path.resolve(strict=True) == path
            and re.fullmatch(r"[a-f0-9]{64}", sha256) and digest(path) == sha256,
            "fixture module must be a canonical file with its exact reviewed SHA-256")
    return runpy.run_path(str(path))


def fresh_path(path):
    require(path.is_absolute() and path.parent.resolve(strict=True) / path.name == path
            and not path.exists() and not path.is_symlink(),
            "private state and receipt paths must be canonical and absent")
    info = path.parent.stat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700,
            "private state and receipt parents must be user-owned directories with mode 0700")


def run_command(*args, timeout, check=True):
    return sp.run(args, stdin=sp.DEVNULL, capture_output=True, text=True, timeout=timeout, check=check, env=ENV)


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    uid: int
    born: str
    command: str
    executable: str


def executable_path(pid):
    # libproc reads the actual image even when a Python process changes its title.
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    pidpath = libproc.proc_pidpath
    pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    pidpath.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(4096)
    length = pidpath(pid, buffer, len(buffer))
    require(0 < length < len(buffer) and buffer.value, "could not read the native process executable")
    path = Path(os.fsdecode(buffer.value))
    require(path.is_absolute(), "native process executable is not absolute")
    return str(path.resolve(strict=True))


def process(pid):
    require(type(pid) is int and pid > 1, "native process query requires a positive non-system PID")
    output = run_command(PS, "-ww", "-p", str(pid), "-o", "pid=", "-o", "ppid=", "-o", "uid=",
                         "-o", "lstart=", "-o", "command=", timeout=4)
    rows = output.stdout.strip().splitlines()
    require(len(rows) == 1, "native process query did not return one record")
    fields = rows[0].split(maxsplit=8)
    require(len(fields) == 9 and all(item.isdigit() for item in fields[:3])
            and int(fields[0]) == pid, "native process identity is malformed")
    born = " ".join(fields[3:8])
    datetime.datetime.strptime(born, "%a %b %d %H:%M:%S %Y")
    return Process(*(int(item) for item in fields[:3]), born, fields[8], executable_path(pid))


def present_pid(pid):
    observed = run_command(PS, "-p", str(pid), "-o", "pid=", timeout=4, check=False)
    if observed.returncode == 1 and not observed.stdout.strip() and not observed.stderr.strip():
        return False
    require(observed.returncode == 0 and observed.stdout.strip() == str(pid),
            "native process inventory is unavailable")
    return True


def observed_process(pid):
    return process(pid) if present_pid(pid) else None


def native_stamp(candidate):
    born = datetime.datetime.strptime(candidate.born, "%a %b %d %H:%M:%S %Y").isoformat()
    return {"pid": candidate.pid, "parent": candidate.ppid, "born": born, "executable": candidate.executable}


def is_stopped(pid):
    observed = run_command(PS, "-p", str(pid), "-o", "stat=", timeout=4).stdout.strip()
    require(re.fullmatch(r"[A-Za-z][A-Za-z0-9+<>-]*", observed), "native process state is unavailable")
    return observed.startswith("T")


def supervisor_matches(supervisor, argv):
    interpreter = Path(argv[0])
    choices = [interpreter]
    version = interpreter.parent.parent
    if (interpreter.parent.name == "bin" and version.parent.name == "Versions"
            and version.parent.parent.name == "Python.framework"
            and re.fullmatch(r"[0-9]+\.[0-9]+", version.name)
            and interpreter.name == f"python{version.name}"):
        # The CPython framework launcher execs this exact companion and changes argv[0].
        companion = version / "Resources/Python.app/Contents/MacOS/Python"
        if companion.is_file() and companion.resolve(strict=True).is_relative_to(version):
            choices.append(companion)
    return any(supervisor.command == " ".join((str(candidate), *argv[1:]))
               and supervisor.executable == str(candidate.resolve(strict=True)) for candidate in choices)


def verify_image(mount, image):
    require(mount.is_mount() and os.statvfs(mount).f_flag & os.ST_RDONLY,
            "the private signed image is not mounted read-only")
    raw = run_command("/usr/bin/hdiutil", "info", "-plist", timeout=10).stdout
    listing = plistlib.loads(raw.encode())
    mounted = [row for row in listing["images"]
               if any(entity.get("mount-point") == str(mount) for entity in row.get("system-entities", ()))]
    require(len(mounted) == 1 and isinstance(mounted[0].get("image-path"), str)
            and Path(mounted[0]["image-path"]).resolve(strict=True) == image.resolve(strict=True),
            "the private mount does not belong to the approved signed image")


def clone_file(source, destination):
    # Native clonefile fails on an unsupported volume. It never falls back to copying the weights.
    clone = ctypes.CDLL(None, use_errno=True).clonefile
    clone.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)
    clone.restype = ctypes.c_int
    if clone(os.fsencode(source), os.fsencode(destination), 0):
        error = ctypes.get_errno()
        raise OSError(error, f"APFS clone of {source.name} failed: {os.strerror(error)}")


class CloneStage:
    def __init__(self, path):
        self.path = path
        self.fd = None

    def populate(self, args, adapter):
        inputs = {name: str(getattr(args, name)) for name in INPUT_FILES}
        paths = adapter["validate_inputs"](inputs, hashes=False)
        model, draft = paths["model_dir"], paths["draft_dir"]
        require(all(path.stat().st_dev == self.path.parent.stat().st_dev for path in (model, draft)),
                "the fresh clone stage and model and draft sources must share an APFS volume")
        for lease in adapter["lease_paths"](model):
            require(not lease.exists() and not lease.is_symlink(), "another Mac accelerator owner is present")
        self.path.mkdir(mode=0o700)
        self.fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.verify(0o700)
        for source, target, names in ((model, self.path / "model", adapter["GGUF"]),
                                      (draft, self.path / "draft", ("config.json", "model.safetensors"))):
            target.mkdir(mode=0o700)
            for name in names:
                original = adapter["require_owned"](source / name, stat.S_ISREG)
                clone_file(source / name, target / name)
                cloned = adapter["require_owned"](target / name, stat.S_ISREG)
                require(cloned.st_dev == original.st_dev and cloned.st_ino != original.st_ino
                        and cloned.st_size == original.st_size, "clone did not create an independent private file")
        args.model_dir, args.draft_dir = self.path / "model", self.path / "draft"

    def verify(self, mode):
        observed, pinned = self.path.lstat(), os.fstat(self.fd)
        require(stat.S_ISDIR(observed.st_mode) and observed.st_uid == os.getuid()
                and stat.S_IMODE(observed.st_mode) == mode
                and (observed.st_dev, observed.st_ino) == (pinned.st_dev, pinned.st_ino),
                "the pinned private clone stage changed identity or mode")

    @contextmanager
    def deny_write(self):
        self.verify(0o700)
        os.fchmod(self.fd, 0o500)
        try:
            self.verify(0o500)
            require(not os.access(self.path, os.W_OK), "the clone stage must refuse new lease tombstones")
            yield
        finally:
            os.fchmod(self.fd, 0o700)
            self.verify(0o700)

    def remove(self):
        if self.fd is not None:
            self.verify(0o700)
            shutil.rmtree(self.path)
        else:
            require(not self.path.exists() and not self.path.is_symlink(), "the clone stage was never pinned for cleanup")

    def close(self):
        if self.fd is not None:
            os.close(self.fd)


class Fixture:
    def __init__(self, args, adapter, probe):
        self.args = args
        self.adapter = adapter
        self.probe = probe
        self.state = args.state
        self.agent = adapter["LaunchAgent"](self.state)
        self.model = adapter["MODEL"]
        self.context = adapter["CONTEXT"]
        self.port = args.port
        self.global_lease = adapter["benchmark_lease"]()
        self.compat_lease = args.model_dir.resolve(strict=True).parent / ".qwen4-ane-coexistence-lock"
        self.recovery_generation = None

    def adapter_command(self, action, *options, timeout=300, check=True):
        argv = (sys.executable, "-I", "-B", str(self.args.adapter), "--state", str(self.state), action, *options)
        return run_command(*argv, timeout=timeout, check=check)

    def cli(self, action, *options):
        result = self.adapter_command(action, *options, check=False)
        require(result.returncode == 0, f"private adapter {action} exited {result.returncode}: {result.stderr[-512:].strip()}")
        return json.loads(result.stdout) if result.stdout else None

    def prepare(self):
        require(not self.global_lease.exists() and not self.compat_lease.exists() and self.agent.job() is None,
                "another Mac accelerator owner is present")
        self.require_listener_closed()
        require(self.adapter["memory_pressure"]() == 1, "private Mac interruption proof requires normal starting pressure")
        options = [item for name in INPUT_FILES
                   for item in (f"--{name.replace('_', '-')}", str(getattr(self.args, name)))]
        self.cli("prepare", *options, "--port", str(self.port))
        require(self.cli("status") == {"state": "stopped", "model": self.model, "context": self.context},
                "fixture preparation unexpectedly started a service")
        return self.agent.profile_file.read_bytes(), self.agent.plist.read_bytes()

    def pins_unchanged(self, pins):
        require((self.agent.profile_file.read_bytes(), self.agent.plist.read_bytes()) == pins,
                "the private profile or property list changed between launch generations")
        require(digest(self.args.adapter) == self.args.adapter_sha256,
                "adapter bytes changed between launch generations")

    def runtime(self, status, pins):
        self.pins_unchanged(pins)
        pid = status["pid"]
        require(type(pid) is int and pid > 1 and status == {"state": "ready", "model": self.model,
                "context": self.context, "port": self.port, "pid": pid} and self.cli("status") == status,
                "candidate PID is not the exact ready private listener")
        job = self.agent.job()
        require(job is not None and type(job["pid"]) is int and job["pid"] > 1 and job["pid"] != pid,
                "native supervisor identity is missing or equals the listener")
        supervisor = process(job["pid"])
        plist = plistlib.loads(pins[1])
        require(supervisor.uid == os.getuid() and supervisor_matches(supervisor, plist["ProgramArguments"]),
                "the live launchd supervisor command does not match the owned job")
        scratch = [path for path in self.state.iterdir() if path.name.startswith("run-")]
        require(len(scratch) == 1, "expected exactly one private runtime scratch directory")
        scratch, = scratch
        self.adapter["require_owned"](scratch, stat.S_ISDIR, private=True)
        mount = scratch / "image"
        verify_image(mount, self.args.image)
        expected = mount / OMLX_EXECUTABLE
        child = process(pid)
        require(child.pid == pid and child.ppid == supervisor.pid and child.uid == os.getuid()
                and child.command == "omlx-server"
                and expected.resolve(strict=True) == expected and child.executable == str(expected),
                "the listener is not the exact private oMLX child")
        self.probe["verify_listener"](pid, self.port)
        return supervisor, child, scratch

    def loaded(self):
        payload = self.adapter["get_json"](self.port, "/v1/models/status")
        rows = payload
        if isinstance(payload, dict):
            rows = payload.get("models") or payload.get("data")
        require(isinstance(rows, list) and len(rows) == 1 and rows[0].get("id") == self.model
                and type(rows[0].get("loaded")) is bool,
                "the pinned model's native loaded state is unavailable")
        return rows[0]["loaded"]

    def completion(self, child):
        receipt = self.probe["probe"](self.probe["listener_pin"](child.pid, self.port))
        require(self.loaded(), "the exact native marker did not load the Mac GPU model")
        return receipt

    def require_listener_closed(self):
        result = run_command("/usr/sbin/lsof", "-nP", f"-iTCP:{self.port}", "-sTCP:LISTEN", "-Fpn",
                             timeout=5, check=False)
        require(result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip(),
                "the selected private loopback port is not proven free")
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as witness:
            witness.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            witness.bind(("127.0.0.1", self.port))

    def run_count(self):
        state = run_command(self.adapter["LAUNCHCTL"], "print", self.agent.target, timeout=8).stdout
        counters = re.findall(r"^\s*runs = ([0-9]+)$", state, re.M)
        paths = re.findall(r"^\s*path = ([^\r\n]+)$", state, re.M)
        require(len(counters) == 1 and paths == [str(self.agent.plist)],
                "launchd did not expose a run count for the exact private job")
        return int(counters[0])

    def resources_gone(self, runtime):
        _, child, scratch = runtime
        require(not self.adapter["live_runtime_processes"](scratch, child.pid),
                "private oMLX or Splash still owns runtime resources")
        require(not (scratch / "image").is_mount() and not scratch.exists() and not scratch.is_symlink(),
                "the private runtime scratch or image mount remains")
        require(not any(path.exists() or path.is_symlink() for path in (
            self.agent.active_file, self.agent.ready_file, self.global_lease, self.compat_lease)),
            "the prior private service receipts or accelerator leases remain")
        self.require_listener_closed()

    def crash_only_child(self, runtime, pins, status):
        _, child, scratch = runtime
        require(self.loaded() and any(pid != child.pid for pid in
                self.adapter["live_runtime_processes"](scratch, child.pid)),
                "the private model has no observed detached Splash runtime")
        self.interrupt_exact_child(runtime, pins, status)

    def interrupt_exact_child(self, runtime, pins, status):
        supervisor, child, _ = runtime
        require(self.adapter["memory_pressure"]() in (1, 2), "native memory guard must be clear before interruption")
        require(self.runtime(status, pins) == runtime,
                "the owned supervisor or listener birth identity changed before interruption")
        require(process(supervisor.pid) == supervisor and process(child.pid) == child
                and child.pid != supervisor.pid and child.ppid == supervisor.pid,
                "the final PID state no longer authorizes exact child loss")
        os.kill(child.pid, signal.SIGKILL)

    def await_registered_idle(self, runtime, pins):
        deadline = time.monotonic() + RECOVERY_SECONDS
        while time.monotonic() < deadline:
            job = self.agent.job()
            require(job is not None and job["pid"] in (None, runtime[0].pid),
                    "the launchd job disappeared or restarted without explicit authorization")
            if job["pid"] is None:
                self.resources_gone(runtime)
                self.pins_unchanged(pins)
                return
            time.sleep(0.25)
        raise RuntimeError("private oMLX child loss did not settle to a cleared launchd registration")

    def prove_no_auto_restart(self, runtime, pins):
        deadline = time.monotonic() + NO_RESTART_SECONDS
        while time.monotonic() < deadline:
            require(self.agent.job() == {"pid": None},
                    "launchd unexpectedly removed or restarted the private job")
            time.sleep(0.25)
        self.resources_gone(runtime)
        self.pins_unchanged(pins)
        require(self.cli("status") == {"state": "registered", "model": self.model, "context": self.context},
                "the interrupted private job did not retain an idle registration")

    def lease_identity(self):
        return tuple((info.st_dev, info.st_ino)
                     for info in (self.global_lease.lstat(), self.compat_lease.lstat())
                     if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid())

    def supervisor_signal(self, supervisor, signum):
        require(self.agent.job() == {"pid": supervisor.pid} and process(supervisor.pid) == supervisor,
                "the verified supervisor identity changed before signaling")
        os.kill(supervisor.pid, signum)

    def wait_supervisor(self, supervisor, *, stopped):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            require(self.agent.job() == {"pid": supervisor.pid} and process(supervisor.pid) == supervisor,
                    "the original supervisor identity changed during the suspension trial")
            if is_stopped(supervisor.pid) == stopped:
                return
            time.sleep(0.1)
        raise RuntimeError("the original supervisor did not reach the expected native process state")

    def qualify_suspended_supervisor(self, report, pins):
        status = self.cli("start")
        runtime = self.runtime(status, pins)
        supervisor, child, _ = runtime
        leases = self.lease_identity()
        runs = self.run_count()
        require(len(leases) == 2 and runs == 1 and not self.loaded(),
                "the one disposable listener must start unloaded and own both accelerator leases")
        try:
            self.supervisor_signal(supervisor, signal.SIGSTOP)
            self.wait_supervisor(supervisor, stopped=True)
            # The child can still respond while its supervisor is frozen.
            self.probe["verify_listener"](child.pid, self.port)
            require(process(child.pid) == child and not self.loaded(), "the original unloaded listener did not survive")
            for action in ("status", "start", "stop", "rollback"):
                result = self.adapter_command(action, timeout=8, check=False)
                require(result.returncode == 1 and not result.stdout
                        and all(word in result.stderr.casefold() for word in ("supervisor", "suspended")),
                        f"{action} did not refuse the suspended supervisor")
            require(self.run_count() == runs and self.lease_identity() == leases and not self.loaded(),
                    "a refused operation changed launchd custody, lease ownership or model residency")
        finally:
            self.supervisor_signal(supervisor, signal.SIGCONT)
        self.wait_supervisor(supervisor, stopped=False)
        require(self.runtime(status, pins) == runtime and self.run_count() == runs
                and self.lease_identity() == leases and not self.loaded(),
                "the original unloaded service did not regain readiness")
        self.cli("stop")
        self.resources_gone(runtime)
        report.update(native_supervisor_suspension_verified=True, unloaded_listener_unchanged=True,
                      status_and_start_refused=True, stop_and_rollback_refused=True, original_leases_retained=True,
                      original_job_ready_after_continue=True, launchd_runs=runs, model_requests=0,
                      stop_released_listener_and_leases=True)

    def wait_for_dead_supervisor(self, supervisor, *, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.agent.job()
            require(job is not None and job["pid"] in (None, supervisor.pid),
                    "the disposable launchd registration changed during the fault")
            if job["pid"] is None and not present_pid(supervisor.pid):
                return
            time.sleep(.15)
        raise RuntimeError("launchd did not observe the original supervisor exit")

    def pre_ready_supervisor(self, pins, job, record):
        argv = plistlib.loads(pins[1])["ProgramArguments"]
        pid = record["supervisor"]["pid"]
        require(type(pid) is int and pid > 1 and job == {"pid": pid, "runs": 1} and record["runs"] == 1,
                "the checkpoint does not identify the first disposable launchd run")
        supervisor = process(pid)
        require(supervisor.uid == os.getuid() and supervisor_matches(supervisor, argv)
                and record["supervisor"] == native_stamp(supervisor),
                "the checkpoint does not match the pinned executable, arguments and birth receipt")
        return supervisor

    def await_preparing(self, profile, pins):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            job = self.agent.job(with_runs=True)
            require(job is not None and job["runs"] in (0, 1), "the fresh idle registration changed during kickstart")
            if self.agent.recovery_file.exists() or self.agent.recovery_file.is_symlink():
                record = self.agent.read_recovery(profile)
                require(record["phase"] == "preparing", "startup advanced past preparing before the fault window")
                return self.pre_ready_supervisor(pins, job, record), record
            time.sleep(0.05)
        raise RuntimeError("the disposable job did not publish its preparing receipt")

    def require_no_private_stage(self):
        require(not self.agent.ready_file.exists() and not self.agent.ready_file.is_symlink()
                and not any(path.name.startswith("run-") for path in self.state.iterdir()),
                "the preparing run has an unexpected readiness receipt or scratch")
        raw = run_command("/usr/bin/hdiutil", "info", "-plist", timeout=10).stdout
        inventory = plistlib.loads(raw.encode())
        require(isinstance(inventory, dict) and isinstance(inventory.get("images"), list),
                "the native mount inventory is unavailable")
        for image in inventory["images"]:
            for entity in image.get("system-entities", ()):
                point = entity.get("mount-point")
                if point is not None:
                    require(isinstance(point, str) and Path(point).is_absolute()
                            and not Path(point).resolve().is_relative_to(self.state),
                            "an image mount is present under the private preparing state")
        self.require_listener_closed()

    def await_unwindable_start(self, supervisor):
        # A late observation may catch an in-flight image operation. Let this
        # resumed run settle so the normal fixture rollback can reap it safely.
        deadline = time.monotonic() + self.adapter["START_SECONDS"]
        while time.monotonic() < deadline:
            job = self.agent.job(with_runs=True)
            require(job is not None and job["runs"] == 1 and job["pid"] in (None, supervisor.pid),
                    "the disposable launch changed while unwinding the missed fault window")
            if job["pid"] is None:
                return
            result = self.adapter_command("status", timeout=12, check=False)
            if result.returncode == 0 and json.loads(result.stdout).get("state") == "ready":
                return
            time.sleep(0.25)
        raise RuntimeError("the resumed disposable start did not settle for rollback")

    def kickstart_fresh(self, pins):
        self.pins_unchanged(pins)
        self.require_no_private_stage()
        launchctl = self.adapter["LAUNCHCTL"]
        for name in ("service.log", "service-error.log"):
            (self.state / name).touch(mode=0o600, exist_ok=False)
        require(self.agent.job() is None and not self.agent.has_run_records()
                and self.adapter["memory_pressure"]() == 1, "the fresh disposable job is not safe to start")
        # Bootstrap once as idle, then kickstart directly. There is no waiting
        # adapter process that could boot out this registration after the fault.
        run_command(launchctl, "bootstrap", self.agent.domain, str(self.agent.plist), timeout=12)
        require(self.agent.job(with_runs=True) == {"pid": None, "runs": 0},
                "bootstrap did not preserve the prepared job as registered and idle")
        run_command(launchctl, "kickstart", self.agent.target, timeout=12)

    def qualify_preparing_loss(self, report, pins):
        profile = self.agent.prepared()
        self.kickstart_fresh(pins)
        supervisor, record = self.await_preparing(profile, pins)
        generation = record["generation"]

        paused = killed = False
        try:
            self.supervisor_signal(supervisor, signal.SIGSTOP)
            paused = True
            self.wait_supervisor(supervisor, stopped=True)
            require(self.agent.read_recovery(profile) == record,
                    "startup advanced past preparing before the exact supervisor paused")
            require(self.agent.recovery_resources(profile, record) == (None, None),
                    "the preparing run is missing its exact active and lease receipts")
            self.pins_unchanged(pins)
            self.require_no_private_stage()
            leases = self.lease_identity()
            active = self.agent.active_file.read_bytes()
            require(len(leases) == 2 and is_stopped(supervisor.pid)
                    and self.agent.job(with_runs=True) == {"pid": supervisor.pid, "runs": 1}
                    and self.agent.read_recovery(profile) == record,
                    "the stopped supervisor no longer has the exact preparing generation")
            self.supervisor_signal(supervisor, signal.SIGKILL)
            killed = True
            self.recovery_generation = generation
        finally:
            if paused and not killed:
                self.supervisor_signal(supervisor, signal.SIGCONT)
                self.await_unwindable_start(supervisor)

        self.wait_for_dead_supervisor(supervisor)
        self.require_no_private_stage()
        require(self.agent.job(with_runs=True) == {"pid": None, "runs": 1}
                and self.agent.read_recovery(profile) == record and self.lease_identity() == leases
                and self.agent.active_file.read_bytes() == active,
                "the exact idle registration or preparing custody did not survive the fault")
        self.reconcile_generation()
        require(self.agent.job(with_runs=True) == {"pid": None, "runs": 1} and not self.agent.has_run_records()
                and all(not path.exists() and not path.is_symlink() for path in (self.global_lease, self.compat_lease)),
                "exact reconciliation did not clear both leases while keeping the original idle registration")
        self.require_no_private_stage()
        restarted = self.runtime(self.cli("start"), pins)
        require(self.run_count() == 2 and supervisor.pid not in (restarted[0].pid, restarted[1].pid)
                and not self.loaded(), "one explicit restart did not create a new cold runtime")
        self.cli("stop")
        self.resources_gone(restarted)
        self.require_no_private_stage()
        report.update(native_preparing_loss_verified=True, preparing_generation=generation,
                      no_scratch_mount_or_listener_before_fault=True, both_original_leases_retained=True,
                      exact_reconciliation_verified=True, explicit_cold_restart_verified=True, model_requests=0,
                      launchd_runs_before_explicit_restart=1, launchd_runs_after_explicit_restart=2)

    def mounted_signer(self, parent_pid, mount):
        expected = f"{CODESIGN} --verify --strict {mount / 'oMLX.app'}"
        output = run_command(PS, "-axww", "-o", "pid=", "-o", "ppid=", "-o", "uid=", "-o", "command=", timeout=4).stdout
        matches = []
        for line in output.splitlines():
            fields = line.split(maxsplit=3)
            if (len(fields) == 4 and all(field.isdigit() for field in fields[:3])
                    and int(fields[1]) == parent_pid and int(fields[2]) == os.getuid() and fields[3] == expected):
                matches.append(int(fields[0]))
        require(len(matches) <= 1, "more than one signer matches the disposable runtime")
        if not matches:
            return None
        pid, = matches
        try:
            signer = process(pid)
        except (ValueError, sp.SubprocessError):
            if not present_pid(pid):
                return None
            raise
        require(signer.ppid == parent_pid and signer.uid == os.getuid() and signer.command == expected
                and signer.executable == str(Path(CODESIGN).resolve(strict=True)),
                "the native signer does not match the exact private app invocation")
        return signer

    def await_mounted_signing(self, profile, pins, *, witnessed=False):
        deadline = time.monotonic() + self.adapter["START_SECONDS"]
        signing_phases = ("mounted-signing",) if witnessed else ("staging", "mounted-signing")
        while time.monotonic() < deadline:
            if self.agent.recovery_file.exists() or self.agent.recovery_file.is_symlink():
                record = self.adapter["read_json"](self.agent.recovery_file)
                require(record["phase"] in ("preparing", "staging", "mounted-signing"),
                        "startup passed the mounted signing window")
                scratch = [path for path in self.state.iterdir() if path.name.startswith("run-")]
                require(len(scratch) <= 1, "the fresh mounted trial has ambiguous private scratch")
                if record["phase"] in signing_phases and scratch:
                    scratch, = scratch
                    identity = self.adapter["directory_identity"](scratch)
                    owner_pid = record["supervisor"]["pid"]
                    require(type(owner_pid) is int and owner_pid > 1, "the staging supervisor PID is unavailable")
                    signer = self.mounted_signer(owner_pid, scratch / "image")
                    if signer is not None:
                        require(self.agent.read_recovery(profile) == record, "the staging receipt changed during observation")
                        supervisor = self.pre_ready_supervisor(pins, self.agent.job(with_runs=True), record)
                        if record["phase"] == "mounted-signing":
                            require(record["signer"] == native_stamp(signer) and record["scratch"] == scratch.name
                                    and record["scratch_identity"] == identity,
                                    "the live signer or scratch does not match the mounted journal")
                        return supervisor, signer, scratch, identity, record
            elif self.agent.job(with_runs=True) == {"pid": None, "runs": 1}:
                raise RuntimeError("the disposable job exited before its signing verifier was observed")
            time.sleep(0.1)
        raise RuntimeError("the disposable job did not expose a live mounted signature verifier")

    def qualify_mounted_signing_interrupt(self, report, pins):
        profile = self.agent.prepared()
        self.kickstart_fresh(pins)
        supervisor, signer, scratch, identity, record = self.await_mounted_signing(profile, pins)
        mount = scratch / "image"
        paused = interrupted = False
        try:
            self.supervisor_signal(supervisor, signal.SIGSTOP)
            paused = True
            self.wait_supervisor(supervisor, stopped=True)
            require(self.agent.read_recovery(profile) == record and self.adapter["directory_identity"](scratch) == identity
                    and not self.agent.ready_file.exists() and not self.agent.ready_file.is_symlink()
                    and record["listener"] is None, "the paused job has already advanced beyond signing")
            self.pins_unchanged(pins)
            self.agent.verify_recovery_leases(profile, record, resuming=False)
            device = self.adapter["image_attachment"](mount, self.args.image)
            require(device is not None and not self.adapter["live_runtime_processes"](scratch, signer.pid),
                    "the exact private mount is missing or an inference runtime is already present")
            if record["phase"] == "mounted-signing":
                require(self.agent.recovery_resources(profile, record) == (scratch, device),
                        "the live read-only mount does not match the journal")
            else:
                require(all(record[key] is None for key in ("scratch", "scratch_identity", "mount_device")),
                        "the unwitnessed staging record contains unexpected mount fields")
            self.require_listener_closed()
            require(self.mounted_signer(supervisor.pid, mount) == signer and is_stopped(supervisor.pid),
                    "the exact native verifier did not survive through the paused observation")
            self.supervisor_signal(supervisor, signal.SIGTERM)
            interrupted = True
        finally:
            if paused:
                self.supervisor_signal(supervisor, signal.SIGCONT)
                if not interrupted:
                    self.await_unwindable_start(supervisor)

        self.wait_for_dead_supervisor(supervisor, timeout=RECOVERY_SECONDS)
        require(not present_pid(signer.pid) and not self.adapter["live_runtime_processes"](scratch, signer.pid)
                and self.adapter["image_attachment"](mount, self.args.image, device) is None,
                "the owned verifier, mounted image or private runtime remains after graceful interruption")
        self.require_no_private_stage()
        self.pins_unchanged(pins)
        require(self.agent.job(with_runs=True) == {"pid": None, "runs": 1} and not self.agent.has_run_records()
                and all(not path.exists() and not path.is_symlink() for path in (self.global_lease, self.compat_lease)),
                "graceful signing interruption did not release its leases and retain the original idle registration")
        restarted = self.runtime(self.cli("start"), pins)
        require(self.run_count() == 2 and {supervisor.pid, signer.pid}.isdisjoint({restarted[0].pid, restarted[1].pid})
                and restarted[2] != scratch and not self.loaded(), "the explicit restart did not obtain a new cold runtime")
        self.cli("stop")
        self.resources_gone(restarted)
        self.require_no_private_stage()
        report.update(native_mounted_signing_interrupt_verified=True, staging_generation=record["generation"],
                      exact_read_only_mount_observed=True, owned_codesign_child_observed=True,
                      supervisor_and_signer_absent_after_graceful_stop=True, released_mount_scratch_and_leases=True,
                      explicit_cold_restart_verified=True, model_requests=0,
                      launchd_runs_before_explicit_restart=1, launchd_runs_after_explicit_restart=2)

    def retire_mounted_orphan_signer(self, signer, profile, record, scratch, leases, report):
        deadline = time.monotonic() + 1
        while True:
            try:
                observed = observed_process(signer.pid)
                break
            except (OSError, ValueError, sp.SubprocessError):
                if not present_pid(signer.pid):
                    return "absent"
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
        if observed is None:
            return "absent"
        orphan = Process(signer.pid, 1, signer.uid, signer.born, signer.command, signer.executable)
        require(observed == orphan and not is_stopped(orphan.pid),
                "the surviving signer is not the exact adopted disposable verifier")
        generation = record["generation"]
        device = record["mount_device"]

        def exact_signal(signum):
            require(self.agent.job(with_runs=True) == {"pid": None, "runs": 1}
                    and self.agent.read_recovery(profile) == record and self.lease_identity() == leases
                    and self.agent.recovery_resources(profile, record) == (scratch, device)
                    and not self.agent.ready_file.exists() and not self.agent.ready_file.is_symlink()
                    and self.mounted_signer(1, scratch / "image") == orphan and process(orphan.pid) == orphan,
                    "the adopted signer, private image or native custody changed before signaling")
            os.kill(orphan.pid, signum)

        paused = termination_queued = False
        try:
            exact_signal(signal.SIGSTOP)
            paused = True
            deadline = time.monotonic() + 8
            while not is_stopped(orphan.pid):
                require(time.monotonic() < deadline and process(orphan.pid) == orphan,
                        "the adopted verifier did not reach a verified stopped state")
                time.sleep(0.1)
            preview = self.cli("reconcile")
            report["live_signer_preview"] = preview
            require(preview["state"] == "blocked" and preview["generation"] == generation
                    and "signature verifier" in preview.get("reason", ""),
                    "passive preview did not refuse the surviving signature verifier")
            apply = self.adapter_command("reconcile", "--generation", generation, timeout=15, check=False)
            report["live_signer_apply"] = {"returncode": apply.returncode, "stdout": apply.stdout[-1024:],
                                           "stderr": apply.stderr[-1024:]}
            if apply.returncode == 0:
                # Launchd can reap the paused verifier after preview. Its disappearance
                # must be observed independently before accepting the exact apply.
                require(json.loads(apply.stdout) == {"state": "reconciled", "generation": generation},
                        "apply returned an unexpected mounted reconciliation receipt")
                self.verify_mounted_reconciliation(record, signer, scratch)
                self.recovery_generation = None
                return "reaped-before-apply-completed"
            require(apply.returncode == 1 and not apply.stdout and "signature verifier" in apply.stderr,
                    "passive apply did not refuse the surviving signature verifier")
            exact_signal(signal.SIGTERM)
            termination_queued = True
        finally:
            if paused and present_pid(orphan.pid):
                require(process(orphan.pid) == orphan, "the paused signer changed before restoring it")
                os.kill(orphan.pid, signal.SIGCONT)
                timeout = 15 if termination_queued else self.adapter["SIGNATURE_SECONDS"]
                self.wait_for_private_runtime_exit(orphan, scratch, timeout=timeout)
        return "refused-live-signer"

    def verify_mounted_reconciliation(self, record, signer, scratch):
        require(not present_pid(signer.pid), "the recorded signature verifier is present after a successful apply")
        require(self.agent.job(with_runs=True) == {"pid": None, "runs": record["runs"]}
                and not self.agent.has_run_records()
                and self.adapter["image_attachment"](scratch / "image", self.args.image, record["mount_device"]) is None
                and all(not path.exists() and not path.is_symlink() for path in (self.global_lease, self.compat_lease)),
                "exact reconciliation did not clear the mount and leases while keeping the idle registration")
        self.require_no_private_stage()

    def qualify_mounted_signing_loss(self, report, pins):
        profile = self.agent.prepared()
        self.kickstart_fresh(pins)
        supervisor, signer, scratch, identity, record = self.await_mounted_signing(profile, pins, witnessed=True)
        mount = scratch / "image"
        generation, device = record["generation"], record["mount_device"]
        paused = killed = False
        try:
            self.supervisor_signal(supervisor, signal.SIGSTOP)
            paused = True
            self.wait_supervisor(supervisor, stopped=True)
            require(record["phase"] == "mounted-signing" and self.agent.read_recovery(profile) == record
                    and self.adapter["directory_identity"](scratch) == identity
                    and self.agent.recovery_resources(profile, record) == (scratch, device)
                    and not self.agent.ready_file.exists() and not self.agent.ready_file.is_symlink(),
                    "the paused job does not have the same witnessed signing phase")
            self.pins_unchanged(pins)
            self.require_listener_closed()
            leases = self.lease_identity()
            active = self.agent.active_file.read_bytes()
            require(len(leases) == 2 and not self.adapter["live_runtime_processes"](scratch, signer.pid)
                    and record["signer"] == native_stamp(signer) and self.mounted_signer(supervisor.pid, mount) == signer
                    and not is_stopped(signer.pid) and is_stopped(supervisor.pid),
                    "the exact live signer, native mount or stopped supervisor is no longer witnessed")
            self.supervisor_signal(supervisor, signal.SIGKILL)
            killed = True
            self.recovery_generation = generation
        finally:
            if paused and not killed:
                self.supervisor_signal(supervisor, signal.SIGCONT)
                self.await_unwindable_start(supervisor)

        self.wait_for_dead_supervisor(supervisor)
        outcome = self.retire_mounted_orphan_signer(signer, profile, record, scratch, leases, report)
        if outcome != "reaped-before-apply-completed":
            require(self.agent.job(with_runs=True) == {"pid": None, "runs": 1}
                    and self.agent.read_recovery(profile) == record and self.lease_identity() == leases
                    and self.agent.active_file.read_bytes() == active
                    and self.agent.recovery_resources(profile, record) == (scratch, device) and not present_pid(signer.pid),
                    "the witnessed mounted generation, leases and idle registration did not survive the fault")
            self.reconcile_generation()
            self.verify_mounted_reconciliation(record, signer, scratch)
        restarted = self.runtime(self.cli("start"), pins)
        require(self.run_count() == 2 and {supervisor.pid, signer.pid}.isdisjoint({restarted[0].pid, restarted[1].pid})
                and restarted[2] != scratch and not self.loaded(), "the explicit restart did not obtain a new cold runtime")
        self.cli("stop")
        self.resources_gone(restarted)
        self.require_no_private_stage()
        report.update(native_mounted_signing_loss_verified=True, mounted_signing_generation=generation,
                      exact_read_only_mount_retained_before_reconcile=True, signer_survived_supervisor_loss=outcome != "absent",
                      live_signer_blocked_preview_and_apply=outcome == "refused-live-signer",
                      signer_reaped_before_apply_completed=outcome == "reaped-before-apply-completed",
                      both_original_leases_retained=True,
                      exact_reconciliation_verified=True, explicit_cold_restart_verified=True, model_requests=0,
                      launchd_runs_before_explicit_restart=1, launchd_runs_after_explicit_restart=2)

    def retire_disposable_orphan(self, child, scratch, leases):
        actual = observed_process(child.pid)
        if actual is None:
            return
        expected = Process(child.pid, 1, child.uid, child.born, child.command, child.executable)
        require(actual == expected and self.agent.job() == {"pid": None} and self.lease_identity() == leases,
                "the surviving listener is not the exact adopted disposable child")
        verify_image(scratch / "image", self.args.image)
        self.probe["verify_listener"](child.pid, self.port)
        require(process(child.pid) == expected, "the native orphan changed at the final observation")
        # This is the fixture's previously owned disposable child. The adapter only reconciles after it exits.
        os.kill(child.pid, signal.SIGTERM)
        self.wait_for_private_runtime_exit(child, scratch)

    def wait_for_private_runtime_exit(self, child, scratch, *, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not present_pid(child.pid) and not self.adapter["live_runtime_processes"](scratch, child.pid):
                self.require_listener_closed()
                return
            time.sleep(.2)
        raise RuntimeError("the disposable leaf or detached Splash remained after scoped teardown")

    def qualify_dead_supervisor(self, report, pins):
        status = self.cli("start")
        first = self.runtime(status, pins)
        supervisor, child, scratch = first
        leases = self.lease_identity()
        runs = self.run_count()
        require(len(leases) == 2 and runs == 1 and not self.loaded(),
                "the disposable launch must start unloaded and own both accelerator leases")
        report["first_marker"] = self.completion(child)
        recovery_record = self.state / "recovery.json"
        recovery_bytes = recovery_record.read_bytes()
        generation = json.loads(recovery_bytes)["generation"]
        require(isinstance(generation, str) and generation, "ready generation receipt is missing")
        live_preview = self.cli("reconcile")
        require(live_preview.get("generation") == generation and live_preview.get("state") == "blocked",
                "reconciliation did not recognize and preserve the live private generation")
        require(self.runtime(status, pins) == first, "native ownership changed before supervisor loss")
        self.supervisor_signal(supervisor, signal.SIGKILL)
        self.wait_for_dead_supervisor(supervisor)
        require(self.run_count() == runs and self.lease_identity() == leases
                and recovery_record.read_bytes() == recovery_bytes,
                "supervisor death changed the original run or lease receipt")
        survivor = observed_process(child.pid)
        preview = self.cli("reconcile")
        require(preview["generation"] == generation and self.lease_identity() == leases
                and recovery_record.read_bytes() == recovery_bytes, "preview changed durable custody")
        if survivor is not None:
            require(preview["state"] == "blocked", "a surviving native listener was offered for reconciliation")
            blocked = self.adapter_command("reconcile", "--generation", generation, timeout=15, check=False)
            require(blocked.returncode != 0 and self.lease_identity() == leases
                    and recovery_record.read_bytes() == recovery_bytes, "apply touched a surviving orphan")
            self.retire_disposable_orphan(child, scratch, leases)
        else:
            self.wait_for_private_runtime_exit(child, scratch)
        require(self.cli("reconcile") == {"state": "reconcilable", "generation": generation},
                "the exact stale generation did not become reconcilable")
        reconciled = self.cli("reconcile", "--generation", generation)
        require(reconciled.get("state") == "reconciled" and reconciled.get("generation") == generation,
                "reconciliation did not settle the exact approved generation")
        self.resources_gone(first)
        require(self.agent.job() == {"pid": None} and self.run_count() == runs and not recovery_record.exists(),
                "reconciliation did not preserve the idle native registration")
        second = self.runtime(self.cli("start"), pins)
        require(self.run_count() == runs + 1 and {supervisor.pid, child.pid}.isdisjoint({second[0].pid, second[1].pid})
                and not self.loaded(), "explicit restart did not obtain one new unloaded native run")
        report["restarted_marker"] = self.completion(second[1])
        self.cli("stop")
        self.resources_gone(second)
        report.update(exact_supervisor_loss=True, orphan_survived=survivor is not None,
                      passive_reconciliation_verified=True, original_leases_preserved_before_apply=True,
                      launchd_runs_before_explicit_restart=runs, launchd_runs_after_explicit_restart=runs + 1)

    def qualify_partial_retirement(self, report, pins, stage):
        status = self.cli("start")
        first = self.runtime(status, pins)
        supervisor, child, scratch = first
        profile = self.agent.prepared()
        ready = self.agent.read_recovery(profile)
        leases = self.lease_identity()
        runs = self.run_count()
        require(len(leases) == 2 and runs == 1 and ready["phase"] == "ready" and not self.loaded()
                and self.agent.recovery_resources(profile, ready) == (scratch, ready["mount_device"]),
                "the fresh unloaded service did not attest its exact runtime and both native leases")
        require(self.compat_lease.parent == stage.path and not self.state.is_relative_to(stage.path),
                "the compatibility lease fault must stay within the disposable weight clones")
        generation = ready["generation"]
        self.recovery_generation = generation
        receipts = (self.agent.active_file.read_bytes(), self.agent.ready_file.read_bytes())
        with stage.deny_write():
            self.interrupt_exact_child(first, pins, status)
            self.wait_for_dead_supervisor(supervisor, timeout=RECOVERY_SECONDS)
            self.wait_for_private_runtime_exit(child, scratch)
            require(self.agent.read_recovery(profile) == {**ready, "phase": "retiring"}
                    and self.run_count() == runs and self.lease_identity() == leases
                    and receipts == (self.agent.active_file.read_bytes(), self.agent.ready_file.read_bytes()),
                    "the retiring generation did not retain the exact job, receipts and lease identities")
            require(not scratch.exists() and not scratch.is_symlink()
                    and self.adapter["image_attachment"](scratch / "image", self.args.image, ready["mount_device"]) is None,
                    "the original private scratch and signed image did not clear before lease release failed")
            for claim, path in zip(ready["leases"], (self.global_lease, self.compat_lease), strict=True):
                self.adapter["verify_lease"](claim, path, generation)
            service_error = self.state / "service-error.log"
            self.adapter["require_owned"](service_error, stat.S_ISREG, private=True)
            with service_error.open() as stream:
                require(f"could not retire the owned Mac accelerator lease at {self.compat_lease}" in stream.read(65536),
                        "the runtime did not report the injected private compatibility-lease failure")

        self.reconcile_generation()
        self.resources_gone(first)
        require(self.agent.job() == {"pid": None} and self.run_count() == runs
                and not self.agent.recovery_file.exists(), "cleanup changed the original idle job registration")
        second = self.runtime(self.cli("start"), pins)
        require(self.run_count() == runs + 1 and {supervisor.pid, child.pid}.isdisjoint({second[0].pid, second[1].pid})
                and second[2] != scratch and not self.loaded(), "one explicit restart must create a new cold runtime")
        self.cli("stop")
        self.resources_gone(second)
        report.update(native_partial_retirement_verified=True, retirement_generation=generation,
                      exact_lease_release_failed=True, native_runtime_gone_before_reconcile=True,
                      both_original_leases_retained=True, explicit_cold_restart_verified=True, model_requests=0,
                      launchd_runs_before_explicit_restart=runs, launchd_runs_after_explicit_restart=runs + 1)

    def reconcile_generation(self):
        generation = self.recovery_generation
        preview = self.cli("reconcile")
        require(preview == {"state": "reconcilable", "generation": generation},
                f"the interrupted private generation is not reconcilable: {preview}")
        require(self.cli("reconcile", "--generation", generation) == {"state": "reconciled", "generation": generation},
                "the exact private generation did not reconcile")
        self.recovery_generation = None

    def qualify(self, report, pins):
        first_status = self.cli("start")
        first = self.runtime(first_status, pins)
        require(not self.loaded(), "the first private listener did not start unloaded")
        report["first_marker"] = self.completion(first[1])
        report["first_identity"] = {"supervisor": asdict(first[0]), "child": asdict(first[1]),
                                    "scratch": str(first[2])}
        runs = self.run_count()
        require(runs == 1, "the fresh private job has more than one launchd run")
        report["launchd_runs_before_fault"] = runs
        started = time.monotonic()
        self.crash_only_child(first, pins, first_status)
        report["affected_child_pid"] = first[1].pid
        self.await_registered_idle(first, pins)
        report["time_to_registered_idle_seconds"] = round(time.monotonic() - started, 3)
        self.prove_no_auto_restart(first, pins)
        report["launchd_runs_after_idle"] = self.run_count()
        require(report["launchd_runs_after_idle"] == runs, "launchd ran the private job again before authorization")
        report["autostart_observation_seconds"] = NO_RESTART_SECONDS
        report["model_replayed_before_explicit_restart"] = False
        second_status = self.cli("start")
        second = self.runtime(second_status, pins)
        report["launchd_runs_after_restart"] = self.run_count()
        require(report["launchd_runs_after_restart"] == runs + 1, "explicit restart did not run exactly once")
        require({first[0].pid, first[1].pid}.isdisjoint({second[0].pid, second[1].pid})
                and first[2] != second[2] and not self.loaded(),
                "explicit restart did not get new identities or began with a loaded model")
        report["restarted_identity"] = {"supervisor": asdict(second[0]), "child": asdict(second[1]),
                                        "scratch": str(second[2])}
        report["restarted_marker"] = self.completion(second[1])
        require(report["first_marker"]["completion_id"] != report["restarted_marker"]["completion_id"],
                "the post-restart request did not produce a distinct completion")
        report["pressure_after_restart"] = self.adapter["memory_pressure"]()
        require(report["pressure_after_restart"] in (1, 2), "Mac GPU memory pressure reached critical")
        self.pins_unchanged(pins)
        self.cli("stop")
        self.resources_gone(second)

    def rollback(self):
        if not self.state.exists():
            return
        if self.recovery_generation is not None and self.agent.job() == {"pid": None}:
            self.reconcile_generation()
        self.cli("rollback")
        require(self.agent.job() is None and not any(
            path.exists() or path.is_symlink() for path in
            (self.agent.active_file, self.agent.ready_file, self.state / "recovery.json", self.agent.profile_file, self.agent.plist))
            and not any(path.name.startswith("run-") for path in self.state.iterdir()),
            "rollback left native registration or private scratch and ownership")
        require(not self.global_lease.exists() and not self.compat_lease.exists(),
                "rollback did not confirm both accelerator leases were released")
        self.require_listener_closed()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--approved-private-child-loss", action="store_true")
    modes.add_argument("--approved-private-supervisor-suspend", action="store_true")
    modes.add_argument("--approved-private-supervisor-loss", action="store_true")
    modes.add_argument("--approved-private-partial-retirement", action="store_true")
    modes.add_argument("--approved-private-preparing-loss", action="store_true")
    modes.add_argument("--approved-private-mounted-signing-interrupt", action="store_true")
    modes.add_argument("--approved-private-mounted-signing-loss", action="store_true")
    for name in ("adapter", "probe", "state", "out", *INPUT_FILES):
        parser.add_argument(f"--{name.replace('_', '-')}", type=Path, required=True)
    parser.add_argument("--adapter-sha256", required=True)
    parser.add_argument("--probe-sha256", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--clone-stage", type=Path)
    args = parser.parse_args()
    if platform.system() != "Darwin" or platform.machine() != "arm64" or os.getuid() == 0:
        parser.error("this private fixture requires the logged-in Apple Silicon macOS user")
    os.umask(0o077)
    try:
        require(1024 <= args.port <= 65535 and args.state != args.out,
                "use an unprivileged private loopback port and separate state and evidence")
        fresh_path(args.state)
        fresh_path(args.out)
        require(args.approved_private_partial_retirement == (args.clone_stage is not None),
                "provide a fresh --clone-stage only with --approved-private-partial-retirement")
        if args.clone_stage is not None:
            require(args.clone_stage not in (args.state, args.out), "give the clone stage its own private path")
            fresh_path(args.clone_stage)
        adapter = checked_module(args.adapter, args.adapter_sha256)
        probe = checked_module(args.probe, args.probe_sha256)
        require(probe["MODEL"] == adapter["MODEL"] and probe["CONTEXT"] == adapter["CONTEXT"],
                "pinned marker probe and adapter model profiles disagree")
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Mac oMLX lifecycle fixture refused: {exc}\n")

    report = {"accepted": False, "adapter_sha256": args.adapter_sha256, "probe_sha256": args.probe_sha256,
              "profile": adapter["MODEL"], "port": args.port, "private_state": str(args.state), "cleanup": False}
    errors = (OSError, ValueError, RuntimeError, sp.SubprocessError, http.client.HTTPException)
    stage = CloneStage(args.clone_stage) if args.clone_stage is not None else None
    fixture = None
    try:
        if stage is not None:
            stage.populate(args, adapter)
        fixture = Fixture(args, adapter, probe)
        pins = fixture.prepare()
        report["prepared_profile_sha256"] = hashlib.sha256(pins[0]).hexdigest()
        report["prepared_plist_sha256"] = hashlib.sha256(pins[1]).hexdigest()
        if args.approved_private_supervisor_suspend:
            fixture.qualify_suspended_supervisor(report, pins)
        elif args.approved_private_supervisor_loss:
            fixture.qualify_dead_supervisor(report, pins)
        elif args.approved_private_partial_retirement:
            fixture.qualify_partial_retirement(report, pins, stage)
        elif args.approved_private_preparing_loss:
            fixture.qualify_preparing_loss(report, pins)
        elif args.approved_private_mounted_signing_interrupt:
            fixture.qualify_mounted_signing_interrupt(report, pins)
        elif args.approved_private_mounted_signing_loss:
            fixture.qualify_mounted_signing_loss(report, pins)
        else:
            fixture.qualify(report, pins)
        report["accepted"] = True
    except errors as exc:
        report["failure"] = str(exc)
    finally:
        try:
            if fixture is not None:
                fixture.rollback()
            if stage is not None:
                stage.remove()
            report["cleanup"] = True
        except errors as exc:
            report["accepted"] = False
            report["cleanup_error"] = str(exc)
        finally:
            if stage is not None:
                stage.close()
        with args.out.open("x") as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")
    print(json.dumps(report, indent=2))
    return 0 if report["accepted"] and report["cleanup"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
