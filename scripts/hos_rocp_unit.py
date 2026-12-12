"""Publish an owned runtime drop-in for a leased Gufo profiler invocation."""

from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import re
import secrets
import stat


_UNIT = "hos-gpu.service"
_DROPIN = "99-hos-overlap-profiler.conf"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_SAFE_PATH = re.compile(r"/[0-9A-Za-z._/-]+")
_GUARD = re.compile(r"([1-9][0-9]*):([1-9][0-9]*):([0-9]+)")
_PROPERTIES = ("Id", "LoadState", "ActiveState", "NeedDaemonReload", "DropInPaths", "ExecStart",
               "ExecCondition", "ExecStop", "ExecStopPost", "Restart", "SuccessExitStatus")


class ProfilerUnitCleanupError(RuntimeError):
    """The owned runtime override could not be verified and removed."""


def _safe_path(value):
    path = Path(value)
    if not _SAFE_PATH.fullmatch(str(path)) or path.resolve(strict=True) != path:
        raise ValueError(f"Unverified systemd argument path: {path}")
    return path


def _identity(info):
    return info.st_dev, info.st_ino


def _require_directory(info, *, private=False):
    unsafe_mode = 0o077 if private else 0o022
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & unsafe_mode:
        raise RuntimeError("Unsafe ownership or permissions on profiler directory")


@contextmanager
def _dropin_directory(runtime):
    with ExitStack() as stack:
        path = runtime
        directory = os.open(path, _DIR_FLAGS)
        stack.callback(os.close, directory)
        _require_directory(os.fstat(directory), private=True)
        for part in ("systemd", "user", _UNIT + ".d"):
            try:
                os.mkdir(part, mode=0o700, dir_fd=directory)
            except FileExistsError:
                pass
            directory = os.open(part, _DIR_FLAGS, dir_fd=directory)
            stack.callback(os.close, directory)
            _require_directory(os.fstat(directory))
            path /= part
        yield path, directory


def _read_unit(ctl):
    raw = ctl("show", _UNIT, "--all", "--property=" + ",".join(_PROPERTIES)).stdout
    properties = {}
    for line in raw.splitlines():
        field, separator, value = line.partition("=")
        if not separator or field in properties or field not in _PROPERTIES:
            raise RuntimeError("Malformed systemd GPU unit properties")
        properties[field] = value
    if properties.get("Id") != _UNIT or properties.get("LoadState") != "loaded":
        raise RuntimeError("Cannot verify the managed GPU unit")
    return properties


def _require_off(ctl, assert_off):
    if _read_unit(ctl).get("ActiveState") not in {"inactive", "failed"}:
        raise RuntimeError("Profiler drop-in requires a stopped managed GPU unit")
    assert_off("gpu")


def _command_loaded(value, command, *, only):
    path = command.split(" ", 1)[0]
    expected = f"{{ path={path} ; argv[]={command} ; ignore_errors=no ;"
    if only:
        return value.startswith(expected) and value.endswith(" }") and value.count("{ path=") == 1
    return expected in value


def _verify_loaded(ctl, dropin, command, condition):
    values = _read_unit(ctl)
    if (str(dropin) not in values.get("DropInPaths", "").split()
            or values.get("NeedDaemonReload") != "no"
            or values.get("Restart") != "no" or values.get("SuccessExitStatus") != "143"
            or values.get("ExecStop") or values.get("ExecStopPost")
            or not _command_loaded(values.get("ExecStart", ""), command, only=True)
            or not _command_loaded(values.get("ExecCondition", ""), condition, only=False)):
        raise RuntimeError("Cannot verify effective Gufo profiler drop-in settings")


def _require_same_directory(path, directory):
    if path.resolve(strict=True) != path or _identity(path.lstat()) != _identity(os.fstat(directory)):
        raise RuntimeError("Profiler drop-in directory changed")


def _unlink_owned(directory, name, identity, content=None):
    fd = os.open(name, _FILE_FLAGS, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or _identity(info) != identity
                or (content is not None and stream.read(len(content) + 1) != content)
                or _identity(os.stat(name, dir_fd=directory, follow_symlinks=False)) != identity):
            raise RuntimeError("Profiler drop-in changed, cleanup ownership is unverified")
        os.unlink(name, dir_fd=directory)


@contextmanager
def profiler_unit(trace_dir, guard, *, ctl, assert_off, runtime_dir=None, launcher=None):
    """Expose the profiler launch under the caller's held GPU/NPU leases.

    The caller keeps its guard descriptor open, starts the service and cleans
    up the attributed container before leaving the context. This helper owns
    the drop-in only. It never issues a service start or stop.
    """
    parsed = _GUARD.fullmatch(guard)
    if parsed is None:
        raise ValueError("Invalid profiler owner guard, expected PID:START:FD")
    pid, _, fd = parsed.groups()
    trace_dir = _safe_path(trace_dir)
    _require_directory(trace_dir.lstat(), private=True)
    launcher = _safe_path(launcher if launcher is not None else Path(__file__).with_name("gpu-server"))
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        raise ValueError("The Gufo profiler launcher must be a local executable")
    runtime = _safe_path(runtime_dir if runtime_dir is not None else os.environ.get("XDG_RUNTIME_DIR", ""))
    command = f"{launcher} --overlap-profiler {trace_dir} {guard}"
    condition = f"/usr/bin/test /proc/{pid}/fd/{fd} -ef {trace_dir / '.owner'}"
    content = (f"[Service]\nExecCondition={condition}\nExecStart=\nExecStart={command}\n"
               "ExecStop=\nExecStopPost=\nRestart=no\nSuccessExitStatus=\nSuccessExitStatus=143\n").encode()

    _require_off(ctl, assert_off)
    with _dropin_directory(runtime) as (folder, directory):
        _require_same_directory(folder, directory)
        stage = ".hos-overlap-profiler-" + secrets.token_hex(8)
        descriptor = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             mode=0o600, dir_fd=directory)
        identity = _identity(os.fstat(descriptor))
        staged, published = True, False
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
            os.link(stage, _DROPIN, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            published = True
            _unlink_owned(directory, stage, identity, content)
            staged = False
            dropin = folder / _DROPIN
            ctl("daemon-reload")
            _verify_loaded(ctl, dropin, command, condition)
            _require_off(ctl, assert_off)
            yield dropin
        finally:
            try:
                if staged:
                    _unlink_owned(directory, stage, identity)
                if published:
                    _require_off(ctl, assert_off)
                    _require_same_directory(folder, directory)
                    _unlink_owned(directory, _DROPIN, identity, content)
                    ctl("daemon-reload")
            except BaseException as error:
                raise ProfilerUnitCleanupError(str(error)) from error
