"""Native Pi adapter for an already-owned HOS worker."""

import argparse
import base64
from contextlib import ExitStack, contextmanager, closing
from dataclasses import dataclass
from enum import Enum
import fcntl
from fnmatch import fnmatchcase
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler
import json
import math
import os
from pathlib import Path
import re
import runpy
import select
import shutil
import socket
import socketserver
import stat
import struct
import subprocess as sp
import sys
import tempfile
import threading
import time
import uuid


VERSION = "1.10.0"
PACKAGE = "@earendil-works/pi-coding-agent"
INTEGRITY = "sha512-9300XHCA+1ZeRH8QeDhA2JVKhDhRAtyUZ5/goIzDMy0dfmNH+K4/wtLZczrSy10KyULW3c2a6E8XLmHqr6rArg=="
NODE = "/usr/bin/node"
SCRIPTS = Path(__file__).resolve().parent
MODEL = "hos-qwen4"
BRIDGE_PORT = 18377
MAX_JSON = 8 * 1024 * 1024
MAX_IMAGE_FILES = 3
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_IMAGE_SIDE = 4096
PNG_DATA_URL = "data:image/png;base64,"
BASE_TOOLS = ("read", "grep", "find", "ls", "bash")
ROLES = {"implementer", "tester", "reviewer", "explorer", "triage", "documenter", "light-editor"}
WRITE_ROLES = {"implementer", "tester", "documenter", "light-editor"}
TEST_ROLES = {"implementer", "tester"}
PRIVATE_ENTRIES = {".git", ".pi"}
SESSION_BOOT = """
import {SessionManager} from 'file:///package/node_modules/@earendil-works/pi-coding-agent/dist/index.js';
console.log(SessionManager.create('/work', '/session').getSessionId());
"""
RELAY_ENTRY = r'''set -eu
umask 077
/usr/bin/socat "TCP4-LISTEN:$1,bind=127.0.0.1,reuseaddr,fork,max-children=2" UNIX-CONNECT:/model.sock &
relay=$!
/usr/bin/python3 - "$1" "$relay" <<'WAIT'
import os, socket, sys, time
port, relay = map(int, sys.argv[1:])
for _ in range(50):
    os.kill(relay, 0)
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=.1):
            break
    except OSError:
        time.sleep(.025)
else:
    raise SystemExit('Pi model relay did not become ready')
WAIT
shift
exec "$@"
'''
SHELL_GUARD = r'''#!/usr/bin/python3 -I
from fnmatch import fnmatchcase
import json
import os
import re
import shlex
import sys

def refuse(detail=""):
    sys.exit("HOS Pi role denied the shell command" + detail)

if len(sys.argv) != 3 or sys.argv[1] != "-c":
    refuse()
command = sys.argv[2]
if "\n" in command or "\r" in command or "\0" in command or re.search(r"`|\$\(", command):
    refuse()
lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
lexer.whitespace_split = True
lexer.commenters = ""
try:
    args = list(lexer)
except ValueError:
    refuse()
# One native read/test command per tool call. No shell expansion or compound
# commands. Execute argv directly after applying the trusted HOS role rules.
if any(re.fullmatch(r"[();<>|&]+", token) for token in args):
    refuse(". Run one allowed command per call from /work, for example: git rev-parse HEAD")
if not args:
    refuse()
if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]*", args[0]):
    refuse()
effect = "deny"
for rule in json.load(open("/control/shell-rules.json")):
    if fnmatchcase(command.strip(), rule["resource"]):
        effect = rule["effect"]
if effect != "allow":
    refuse()
os.execvpe(args[0], args, os.environ)
'''
TUI_GUARDS = r'''
    // The sandbox has a separate session, so terminal resizes only signal
    // the outer pane. Refresh Node's TTY size when the shared PTY changes.
    const resize = setInterval(() => process.emit("SIGWINCH"), 250).unref();
    pi.on("session_shutdown", () => clearInterval(resize));
    for (const name of ["session_before_switch", "session_before_fork", "session_before_tree"]) {
        pi.on(name, () => ({ cancel: true }));
    }
'''
TUI_EVENTS = "export default function (pi) {\n" + TUI_GUARDS + r'''
    const emit = (event) => process.stderr.write("HOS_PI_EVENT " + JSON.stringify(event) + "\n");
    pi.on("agent_start", () => emit({ type: "agent_start" }));
    pi.on("message_end", ({ message }) => {
        if (message.role === "assistant") {
            const { stopReason, errorMessage, content } = message;
            emit({ type: "message_end", message: { role: "assistant", stopReason, errorMessage,
                content: content.filter(({ type }) => type === "text") } });
        }
    });
    pi.on("tool_execution_start", ({ toolName, args }) => emit({
        type: "tool_execution_start", toolName, args: toolName === "read" ? { path: args?.path } : undefined,
    }));
    pi.on("tool_execution_end", ({ toolName, isError, result }) => {
        if (isError && (toolName === "edit" || toolName === "write")) {
            emit({ type: "tool_execution_end", toolName, isError, result });
        }
    });
    pi.on("agent_settled", ({ aborted }, ctx) => {
        emit({ type: "agent_settled", aborted });
        ctx.shutdown();
    });
}
'''

DISCOVERY_BUDGET = r'''
export default function (pi) {
    const discovery = new Set(["read", "grep", "find", "ls"]);
    const pageBytes = PAGE_BYTES;
    const phaseBytes = 8 * pageBytes;
    const exhausted = "HOS inspection budget reached. Make the next approved edit with the evidence you " +
        "have, or report BLOCKED with the specific evidence you still need.";
    let remaining = phaseBytes;

    pi.on("tool_call", ({ toolName }) => {
        if (remaining === 0 && discovery.has(toolName)) return { block: true, reason: exhausted };
    });

    pi.on("tool_result", ({ toolName, content, isError }) => {
        if (!isError && (toolName === "edit" || toolName === "write")) remaining = phaseBytes;
        if (isError || !discovery.has(toolName) || content.length !== 1 || content[0].type !== "text") return;

        const [block] = content;
        const bytes = Buffer.from(block.text);
        const allowance = Math.min(pageBytes, remaining);
        remaining -= Math.min(bytes.length, allowance);
        if (bytes.length <= allowance && remaining > 0) return;

        let text = bytes.subarray(0, allowance).toString("utf8");
        let notice = exhausted;
        if (remaining > 0) {
            const lastBreak = text.lastIndexOf("\n");
            if (lastBreak >= 0) text = text.slice(0, lastBreak);
            notice = "HOS shortened this result. Request a smaller range if needed.";
            const lastLine = /(?:^|\n)(\d+): [^\n]*$/.exec(text);
            if (toolName === "read" && lastBreak >= 0 && lastLine) {
                notice += " Continue with read offset=" + (Number(lastLine[1]) + 1) + " and a smaller limit.";
            }
        }
        return { content: [{ type: "text", text: text ? text + "\n\n[" + notice + "]" : notice }] };
    });
}
'''


class PiBackend(Enum):
    GPU = "gpu"
    NPU = "npu"


@dataclass(frozen=True)
class PiWorkerSpec:
    worktree: Path
    state_dir: Path
    package_prefix: Path
    role: str
    context: int
    effort: str
    output_limit: int
    step_limit: int
    writable_files: tuple[Path, ...] = ()
    backend: PiBackend = PiBackend.GPU
    shared: bool = False
    image_files: tuple[Path, ...] = ()
    npu_profile: str | None = None
    npu_model: str | None = None
    python_packages: tuple[str, ...] = ()


@dataclass(frozen=True)
class PiRunResult:
    status: int
    session_id: str | None


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def native_uuid(value):
    try:
        parsed = uuid.UUID(value)
        return isinstance(value, str) and str(parsed) == value and parsed.variant == uuid.RFC_4122 and parsed.version == 7
    except (ValueError, AttributeError, TypeError):
        return False


def canonical(path):
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path, "Pi requires canonical absolute paths")
    return path


def private(path, directory, *, mode=None):
    info = path.lstat()
    right_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    require(right_type and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) & 0o077 == 0
            and (mode is None or stat.S_IMODE(info.st_mode) == mode), "Pi state must be private and user-owned")
    return info


def runtime_policy():
    source = SCRIPTS.parent / "config/opencode.json"
    if not source.is_file():
        source = SCRIPTS / "context/managed-chat-opencode.json"
    require(source.is_file(), "trusted HOS role policy is missing")
    return json.loads(canonical(source).read_text())


def role_policy(role):
    return runtime_policy()["agents"]["hos-" + role]


def npu_policy(profile):
    return runtime_policy()["providers"]["hos-npu"]["models"][profile]


def model_id(spec):
    return spec.npu_model if spec.backend is PiBackend.NPU else MODEL


def numbered_read_extension():
    source = SCRIPTS.parent / "pi-extensions/hos-numbered-read.mjs"
    if not source.is_file():
        source = SCRIPTS / "hos-numbered-read.mjs"
    require(source.is_file(), "trusted HOS numbered-read extension is missing")
    return canonical(source).read_bytes()


def permits(policy, action, relative, *, directory=False):
    # Match the role's workspace-relative file rules. Also supply an explicit
    # relative prefix so */.ssh/* covers a checkout-root credential directory.
    value = relative.as_posix() + ("/" if directory else "")
    effect = "deny"
    for rule in policy["permissions"]:
        if rule["action"] in {action, "*"} and any(
            fnmatchcase(path, rule["resource"]) for path in (value, "./" + value)
        ):
            effect = rule["effect"]
    return effect == "allow"


def readable(policy, relative, *, directory=False):
    return (not PRIVATE_ENTRIES.intersection(relative.parts)
            and all(permits(policy, "read", parent, directory=True) for parent in relative.parents if parent != Path("."))
            and permits(policy, "read", relative, directory=directory))


def validate(spec):
    require(isinstance(spec.backend, PiBackend) and spec.role in ROLES and type(spec.shared) is bool,
            "unsupported Pi backend, role, or sharing mode")
    require(spec.context in {32768, 131072, 262144} and spec.effort in {"off", "low", "medium", "high", "xhigh"}
            and type(spec.output_limit) is int and 1 <= spec.output_limit <= 32768
            and type(spec.step_limit) is int and 1 <= spec.step_limit <= 200,
            "unsupported Pi context, reasoning or role limits")
    if spec.backend is PiBackend.NPU:
        require(not spec.shared and not spec.image_files and isinstance(spec.npu_profile, str),
                "Pi NPU requires its standalone text profile")
        model = npu_policy(spec.npu_profile)
        require((spec.npu_model, spec.context, spec.output_limit, spec.effort) ==
                (model["modelID"], model["limit"]["context"], model["limit"]["output"],
                 model.get("body", {}).get("reasoning_effort", "off")),
                "Pi NPU does not match the pinned FastFlowLM model and limits")
    else:
        require(spec.context in {131072, 262144} and spec.npu_profile is None and spec.npu_model is None,
                "Pi GPU requires its pinned Gufo context and model")
    worktree, package = canonical(spec.worktree), canonical(spec.package_prefix)
    state = Path(spec.state_dir)
    require(state.is_absolute() and canonical(state.parent) / state.name == state,
            "Pi state parent must be an existing canonical directory")
    for first, second in ((worktree, state), (worktree, package), (state, package)):
        require(not first.is_relative_to(second) and not second.is_relative_to(first), "Pi mounts must be separate")
    require(not SCRIPTS.is_relative_to(worktree) and worktree.is_dir() and package.is_dir(),
            "Pi requires a workspace separate from its trusted runtime")
    require(not spec.writable_files or spec.role in WRITE_ROLES, "read-only Pi role cannot modify workspace files")
    validate_python_packages(spec.role, spec.python_packages)
    policy = role_policy(spec.role)
    writes = tuple(Path(item) for item in spec.writable_files)
    images = tuple(Path(item) for item in spec.image_files)
    require(len(writes) == len(set(writes)) and len(writes) <= 64, "invalid Pi writable file scope")
    for relative in writes:
        require(not relative.is_absolute() and relative.parts and ".." not in relative.parts
                and ".git" not in relative.parts and ".pi" not in relative.parts, "invalid Pi writable file")
        require(readable(policy, relative) and permits(policy, "edit", relative),
                "HOS role policy denies the requested Pi writable file")
        path = canonical(worktree / relative)
        info = path.stat()
        require(path.is_file() and info.st_nlink == 1 and info.st_uid == os.getuid(), "Pi can edit only owned existing files")
    if images:
        require(not spec.shared and spec.context == 262144, "Pi image input requires the standalone 256K vision profile")
        require(len(images) == len(set(images)) <= MAX_IMAGE_FILES, "invalid Pi image file scope")
        for relative in images:
            require(not relative.is_absolute() and ".." not in relative.parts and relative.suffix.lower() == ".png",
                    "Pi image inputs must be workspace-relative PNGs")
            require(readable(policy, relative), "HOS role policy denies the requested Pi image file")
    work_info = worktree.stat()
    identity = {"backend": spec.backend.value, "workspace": str(worktree), "workspace_identity": [work_info.st_dev, work_info.st_ino],
                "role": spec.role, "context": spec.context, "effort": spec.effort, "output_limit": spec.output_limit,
                "step_limit": spec.step_limit, "writable_files": sorted(map(str, writes)), "package": str(package),
                "pi_version": VERSION,
                "role_policy_sha256": hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest(),
                "numbered_read_sha256": hashlib.sha256(numbered_read_extension()).hexdigest()}
    if spec.backend is PiBackend.NPU:
        identity.update(npu_profile=spec.npu_profile, npu_model=spec.npu_model)
    if spec.shared:
        identity["shared"] = True
    if images:
        identity["image_files"] = list(map(str, images))
    if spec.python_packages:
        identity["python_packages"] = list(spec.python_packages)
    return identity


def check_image_files(spec):
    remaining = MAX_IMAGE_BYTES
    for relative in spec.image_files:
        info = canonical(spec.worktree / relative).stat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Pi image inputs must be regular files without aliases")
        remaining -= info.st_size
        require(remaining >= 0, "Pi image inputs exceed the combined byte limit")


def check_mounts(root):
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        mount = Path(re.sub(r"\\([0-7]{3})", lambda value: chr(int(value[1], 8)), line.split()[4]))
        require(mount == root or not mount.is_relative_to(root), "Pi mount contains a nested mount")
    for directory, folders, files in os.walk(root, followlinks=False):
        folders[:] = [name for name in folders if name not in PRIVATE_ENTRIES]
        for name in files:
            require(not stat.S_ISSOCK((Path(directory) / name).lstat().st_mode), "Pi workspace contains a Unix socket")


def check_leases(worktree, fds, *, shared=False, backend=PiBackend.GPU):
    state = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "hos"
    worktree_id = hashlib.sha1(str(worktree).encode()).hexdigest()[:16]
    expected = set()
    if shared:
        require(len(fds) == 1, "Shared Pi inherits only its exact HOS worktree lease")
    lane = backend.value
    names = ("wt-" + worktree_id,) if shared else (lane, "agent-" + lane, "wt-" + worktree_id)
    for name in names:
        info = (state / (name + ".lock")).lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid(),
                "invalid HOS lock file")
        expected.add((info.st_dev, info.st_ino))
    for fd in fds:
        info = os.fstat(fd)
        lines = Path(f"/proc/self/fdinfo/{fd}").read_text()
        if re.search(r"^lock:\s+\d+:\s+FLOCK\s+ADVISORY\s+WRITE\s+", lines, re.MULTILINE):
            expected.discard((info.st_dev, info.st_ino))
    detail = ("Shared Pi requires the HOS worktree lease" if shared else
              f"Pi candidate requires the HOS {lane.upper()}, agent-{lane} and worktree leases")
    require(not expected, detail)


def shared_route(spec, registration):
    require(isinstance(registration, tuple) and len(registration) == 2, "Shared Pi requires its launcher registration")
    hos = runpy.run_path(str(SCRIPTS / "hos"))
    pin = hos["pi_shared_registration"](*registration, parent=os.getppid(), worktree=spec.worktree)
    require(pin.get("context", 131072) == spec.context, "The registered Pi context changed before launch")
    require(hos["pi_shared_owner"]() == pin["owner"], "The shared Pi GPU owner changed before launch")
    return hos["GATEWAY_PORTS"]["gpu"], hos["PI_SHARED_CHAT"], dict(zip(hos["PI_SHARED_HEADERS"], registration))


def package_cli(package):
    pin = json.loads((package / "package-lock.json").read_text())["packages"]["node_modules/" + PACKAGE]
    root = package / "node_modules" / PACKAGE
    module = json.loads((root / "package.json").read_text())
    require(pin.get("version") == module.get("version") == VERSION and pin.get("integrity") == INTEGRITY
            and module.get("name") == PACKAGE, "Pi runtime is not the pinned npm release")
    entry = module["bin"]["pi"] if isinstance(module["bin"], dict) else module["bin"]
    require(Path(entry) == Path("dist/bundle/cli.js") and canonical(root / entry).is_file(),
            "unexpected Pi native entry point")
    return [NODE, "/package/node_modules/" + PACKAGE + "/" + entry]


def owner_record(spec, identity):
    path = spec.state_dir / "owner.json"
    if not path.exists() and not path.is_symlink():
        return None
    private(path, False, mode=0o600)
    require(path.stat().st_size <= 16 * 1024, "oversized Pi owner record")
    record = json.loads(path.read_text())
    fields = {"identity", "session_id"}
    if spec.image_files:
        fields.add("image_urls_sha256")
    require(isinstance(record, dict) and record.keys() == fields and record["identity"] == identity
            and native_uuid(record["session_id"]), "Pi session is owned by a different assignment specification")
    if spec.image_files:
        digests = record["image_urls_sha256"]
        require(isinstance(digests, list) and len(digests) == len(spec.image_files)
                and all(isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest) for digest in digests),
                "Pi session has invalid approved image digests")
    return record


def native_session(directory, session_id):
    private(directory, True, mode=0o700)
    entries = list(directory.iterdir())
    if not entries:
        return None
    require(len(entries) == 1, "Pi assignment has ambiguous native session files")
    path = entries[0]
    private(path, False)
    require(path.name.endswith("_" + session_id + ".jsonl"), "Pi session filename does not match the owned UUID")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) & 0o077 == 0, "unsafe Pi transcript open")
        raw = stream.readline(4097)
    require(len(raw) <= 4096 and raw.endswith(b"\n"), "invalid Pi native session header")
    header = json.loads(raw)
    require(header.get("type") == "session" and header.get("version") == 3 and header.get("id") == session_id
            and header.get("cwd") == "/work" and "parentSession" not in header, "Pi native session identity does not match")
    return path


def transcript_prefix(path, size=None):
    """Bind the preceding session bytes before Pi appends a resumed turn."""
    digest = hashlib.sha256()
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid(),
                "unsafe Pi transcript fingerprint")
        length = info.st_size if size is None else size
        remaining = length
        while remaining:
            piece = stream.read(min(remaining, 1024 * 1024))
            require(bool(piece), "Pi replaced or truncated the preceding session")
            digest.update(piece)
            remaining -= len(piece)
        return (length, info.st_dev, info.st_ino, digest.hexdigest())


def read_session_id(spec):
    """Return the exact native UUID once its owned Pi transcript exists."""
    identity = validate(spec)
    if not spec.state_dir.exists() and not spec.state_dir.is_symlink():
        return None
    private(spec.state_dir, True, mode=0o700)
    owner = owner_record(spec, identity)
    if owner is None:
        return None
    session_id = owner["session_id"]
    return session_id if native_session(spec.state_dir / "sessions", session_id) is not None else None


def write_json(path, value):
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.write("\n")


@contextmanager
def assignment(spec):
    spec.state_dir.mkdir(mode=0o700, exist_ok=True)
    private(spec.state_dir, True, mode=0o700)
    descriptor = os.open(spec.state_dir / "run.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        private(spec.state_dir / "run.lock", False, mode=0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except BlockingIOError as exc:
        raise RuntimeError("another Pi turn owns this assignment") from exc
    finally:
        os.close(descriptor)


CONTINUATION_INTENT = "continuation-intent.json"
CONTINUATION_SCOPE = ("project", "target", "session", "job")
CONTINUATION_FIELDS = {*CONTINUATION_SCOPE, "version", "action_id", "generation", "reference",
                       "payload_sha256", "source_action_id", "evidence"}
CONTINUATION_WORKER_FIELDS = {"pid", "start", "boot_id", "pid_namespace"}


def committed_fingerprint(committed):
    require(isinstance(committed, (list, tuple)) and len(committed) == 4,
            "invalid committed Pi transcript fingerprint")
    length, device, inode, digest = committed
    require(all(type(value) is int and value >= 0 for value in (length, device, inode))
            and length > 0 and inode > 0 and isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest),
            "invalid committed Pi transcript fingerprint")
    return length, device, inode, digest


def state_directory(spec):
    return os.open(spec.state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


def file_stamp(info):
    return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def verify_named_file(state, name, stream, before):
    named = os.stat(name, dir_fd=state, follow_symlinks=False)
    require(file_stamp(named) == file_stamp(os.fstat(stream.fileno())) == file_stamp(before),
            "private Pi continuation state changed during recovery")


def owned_stage(state, name, stream):
    before = os.fstat(stream.fileno())
    require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid()
            and stat.S_IMODE(before.st_mode) == 0o600 and before.st_nlink in (1, 2),
            "unsafe private Pi continuation state")
    alias = None
    if before.st_nlink == 2:
        # A crash can leave the exclusive publication's temporary link behind.
        candidates = [entry for entry in os.listdir(state) if re.fullmatch(rf"\.{re.escape(name)}\.[a-f0-9]{{32}}\.tmp", entry)
                      and file_stamp(os.stat(entry, dir_fd=state, follow_symlinks=False)) == file_stamp(before)]
        require(len(candidates) == 1, "unexpected link to private Pi continuation state")
        alias = candidates[0]
    verify_named_file(state, name, stream, before)
    return before, alias


def stage_name(name):
    return f".{name}.{uuid.uuid4().hex}.tmp"


def open_stage(state, name):
    return os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=state), "rb")


def create_stage(state, name):
    return os.fdopen(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=state), "wb")


def validate_continuation(spec, intent):
    def matches(key, pattern):
        return isinstance(intent[key], str) and re.fullmatch(pattern, intent[key])

    identifier = r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}"
    require(spec.shared and isinstance(intent, dict) and type(intent.get("version")) is int
            and ((intent["version"] == 1 and intent.keys() == CONTINUATION_FIELDS)
                 or (intent["version"] == 2 and intent.keys() == CONTINUATION_FIELDS | {"worker"}))
            and all(matches(key, identifier) for key in ("project", "action_id", "source_action_id"))
            and intent["action_id"] != intent["source_action_id"]
            and type(intent["generation"]) is int and intent["generation"] > 0
            and native_uuid(intent["session"]) and intent["job"] == spec.state_dir.name
            and matches("job", r"[a-f0-9]{32}") and matches("reference", r"[a-f0-9]{32}:t[0-9a-z]+")
            and intent["target"] == (f"worktree:{intent['reference'].split(':')[0]}:"
                                     + hashlib.sha256(os.fsencode(spec.worktree)).hexdigest())
            and matches("payload_sha256", r"[a-f0-9]{64}"), "invalid Pi continuation intent")
    committed_fingerprint(intent["evidence"])
    if intent["version"] == 2:
        validate_continuation_worker(intent["worker"])


def validate_continuation_worker(worker):
    require(isinstance(worker, dict) and worker.keys() == CONTINUATION_WORKER_FIELDS
            and type(worker["pid"]) is int and 1 < worker["pid"] < 2**31
            and isinstance(worker["start"], str) and re.fullmatch(r"[1-9][0-9]{0,19}", worker["start"])
            and isinstance(worker["boot_id"], str)
            and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", worker["boot_id"])
            and isinstance(worker["pid_namespace"], list) and len(worker["pid_namespace"]) == 2
            and all(type(value) is int and value > 0 for value in worker["pid_namespace"]),
            "invalid scoped Pi worker process witness")


def continuation_bytes(intent):
    return (json.dumps(intent, sort_keys=True, separators=(",", ":")) + "\n").encode()


def continuation_digest(intent):
    return hashlib.sha256(continuation_bytes(intent)).hexdigest()


def read_continuation(state, spec):
    try:
        stream = open_stage(state, CONTINUATION_INTENT)
    except FileNotFoundError:
        return None
    with stream:
        before, _ = owned_stage(state, CONTINUATION_INTENT, stream)
        raw = stream.read(4097)
        require(len(raw) <= 4096, "oversized Pi continuation intent")
        intent = json.loads(raw)
        validate_continuation(spec, intent)
        require(raw == continuation_bytes(intent), "noncanonical Pi continuation intent")
        verify_named_file(state, CONTINUATION_INTENT, stream, before)
        return intent


def publish_private_bytes(state, name, data):
    temporary = stage_name(name)
    with create_stage(state, temporary) as stream:
        try:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.link(temporary, name, src_dir_fd=state, dst_dir_fd=state, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=state)
    os.fsync(state)


def clear_continuation(state, spec, intent):
    require(read_continuation(state, spec) == intent, "Pi continuation intent changed before completion")
    with open_stage(state, CONTINUATION_INTENT) as stream:
        _, alias = owned_stage(state, CONTINUATION_INTENT, stream)
        require(stream.read(4097) == continuation_bytes(intent), "Pi continuation intent changed before removal")
        if alias is not None:
            os.unlink(alias, dir_fd=state)
        os.unlink(CONTINUATION_INTENT, dir_fd=state)
    os.fsync(state)


def continuation_transcript(spec, session_id):
    owner = owner_record(spec, validate(spec))
    require(owner is not None and owner["session_id"] == session_id, "the fenced Pi session is no longer owned")
    path = native_session(spec.state_dir / "sessions", session_id)
    require(path is not None, "the fenced Pi session transcript is missing")
    return path


def begin_managed_continuation(spec, intent, custody, archived_action, prove_abandoned, *, pin_current=None):
    """Resolve an older durable intent under the checkout and assignment locks."""
    validate_continuation(spec, intent)
    with assignment(spec), closing_fd(state_directory(spec)) as state:
        session = intent["session"]
        path = continuation_transcript(spec, session)
        committed = tuple(intent["evidence"])
        pending = read_continuation(state, spec)
        if pending is not None:
            require(all(pending[key] == intent[key] for key in CONTINUATION_SCOPE),
                    "pending Pi continuation has different custody")
            if pending["action_id"] == intent["source_action_id"]:
                # The last report committed, but the retired worker never removed
                # its intent. Fresh exact custody must already describe all bytes.
                require(pending["generation"] == custody["generation"] and pending["reference"] == custody["reference"]
                        and transcript_prefix(path) == committed,
                        "pending Pi continuation does not match the committed source")
            else:
                eligible_generation = pending["generation"] < intent["generation"] or (
                    pending["generation"] == intent["generation"] and pending["version"] == intent["version"] == 2)
                require(pending["action_id"] != intent["action_id"] and eligible_generation
                        and pending["source_action_id"] == intent["source_action_id"]
                        and pending["evidence"] == intent["evidence"],
                        "pending Pi continuation requires older fenced custody or a certified terminated worker")
                prove_abandoned(pending)
                restore_continuation_locked(spec, session, committed, archived_action(pending["action_id"]), replay=True)
            clear_continuation(state, spec, pending)
        require(transcript_prefix(path) == committed, "Scoped Pi source session changed since the approved completion")
        if pin_current is not None:
            pin_current()
        publish_private_bytes(state, CONTINUATION_INTENT, continuation_bytes(intent))


@contextmanager
def closing_fd(descriptor):
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def end_managed_continuation(spec, intent, *, fenced_action=None):
    validate_continuation(spec, intent)
    with assignment(spec), closing_fd(state_directory(spec)) as state:
        require(read_continuation(state, spec) == intent, "Pi continuation intent changed before completion")
        if fenced_action is not None:
            restore_continuation_locked(spec, intent["session"], intent["evidence"], fenced_action, replay=True)
        clear_continuation(state, spec, intent)


def archive_fenced_continuation(spec, session_id, committed, action):
    """Keep the retired transcript before restoring the last committed prefix."""
    with assignment(spec):
        restore_continuation_locked(spec, session_id, committed, action)


def restore_continuation_locked(spec, session_id, committed, action, *, replay=False):
    require(spec.shared and native_uuid(session_id) and re.fullmatch(r"[a-f0-9]{32}", action),
            "invalid fenced Pi continuation scope")
    length, device, inode, digest = committed_fingerprint(committed)
    path = continuation_transcript(spec, session_id)
    with ExitStack() as cleanup:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        state = cleanup.enter_context(closing_fd(state_directory(spec)))
        sessions = os.open("sessions", flags, dir_fd=state)
        cleanup.callback(os.close, sessions)
        descriptor = os.open(path.name, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sessions)
        source = cleanup.enter_context(os.fdopen(descriptor, "r+b"))
        before = os.fstat(source.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_uid == os.getuid()
                and stat.S_IMODE(before.st_mode) & 0o077 == 0 and (before.st_dev, before.st_ino) == (device, inode)
                and (before.st_size >= length if replay else before.st_size > length),
                "the fenced Pi transcript has no valid appended turn on the committed inode")

        def verify_source():
            for directory, named in ((state, spec.state_dir.lstat()), (sessions, path.parent.lstat())):
                opened = os.fstat(directory)
                require(stat.S_ISDIR(named.st_mode) and stat.S_IMODE(named.st_mode) == 0o700 and named.st_uid == os.getuid()
                        and (named.st_dev, named.st_ino) == (opened.st_dev, opened.st_ino),
                        "the private Pi session directory changed during recovery")

            require(os.listdir(sessions) == [path.name], "the fenced Pi transcript changed during recovery")
            verify_named_file(sessions, path.name, source, before)

        verify_source()
        name = f"retired-{action}.jsonl"
        if replay:
            try:
                archive = open_stage(state, name)
            except FileNotFoundError:
                require(name + ".sha256" not in os.listdir(state), "the retired Pi audit is missing")
                if before.st_size == length:
                    require(transcript_prefix(path) == (length, device, inode, digest),
                            "the committed Pi transcript prefix digest changed")
                    verify_source()
                    return
            else:
                with archive:
                    verify_retired_archive(state, name, archive, source, before.st_size, length, digest)
                verify_source()
                if before.st_size > length:
                    os.ftruncate(source.fileno(), length)
                os.fsync(source.fileno())
                return
        temporary = stage_name(name)
        archive = create_stage(state, temporary)
        full = hashlib.sha256()
        try:
            with archive:
                os.fchmod(archive.fileno(), 0o600)
                remaining, prefix_left = before.st_size, length
                prefix = hashlib.sha256()
                while remaining:
                    block = source.read(min(remaining, 1024 * 1024))
                    require(bool(block), "the fenced Pi transcript was truncated during recovery")
                    if prefix_left:
                        boundary = min(len(block), prefix_left)
                        prefix.update(block[:boundary])
                        prefix_left -= boundary
                    archive.write(block)
                    if replay:
                        full.update(block)
                    remaining -= len(block)
                require(prefix.hexdigest() == digest, "the committed Pi transcript prefix digest changed")
                archive.flush()
                os.fsync(archive.fileno())
                copied = os.fstat(archive.fileno())
                verify_source()
                # Atomic, exclusive publication. An earlier audit is never replaced.
                os.link(temporary, name, src_dir_fd=state, dst_dir_fd=state, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=state)
        os.fsync(state)
        archive = os.stat(name, dir_fd=state, follow_symlinks=False)
        require(stat.S_ISREG(archive.st_mode) and archive.st_nlink == 1 and archive.st_uid == os.getuid()
                and stat.S_IMODE(archive.st_mode) == 0o600 and archive.st_size == before.st_size
                and (archive.st_dev, archive.st_ino, archive.st_mtime_ns) == (copied.st_dev, copied.st_ino, copied.st_mtime_ns),
                "the retired Pi audit file changed before restoration")
        if replay:
            verify_retired_seal(state, name, archive.st_size, full.hexdigest(), may_create=True)
        verify_source()
        os.ftruncate(source.fileno(), length)
        os.fsync(source.fileno())


def verify_retired_archive(state, name, archive, source, source_size, length, digest):
    before, alias = owned_stage(state, name, archive)
    require(before.st_size > length and (source_size == length or before.st_size == source_size),
            "the existing retired Pi audit has the wrong length")
    prefix = hashlib.sha256()
    full = hashlib.sha256()
    prefix_left = length
    remaining = source_size
    while remaining:
        block = source.read(min(remaining, 1024 * 1024))
        require(bool(block) and block == archive.read(len(block)), "the existing retired Pi audit differs from the transcript")
        boundary = min(len(block), prefix_left)
        prefix.update(block[:boundary])
        prefix_left -= boundary
        full.update(block)
        remaining -= len(block)
    require(prefix.hexdigest() == digest, "the committed Pi transcript prefix digest changed")
    remaining = before.st_size - source_size
    while remaining:
        block = archive.read(min(remaining, 1024 * 1024))
        require(bool(block), "the existing retired Pi audit was truncated")
        full.update(block)
        remaining -= len(block)
    verify_named_file(state, name, archive, before)
    if alias is not None:
        os.unlink(alias, dir_fd=state)
    os.fsync(archive.fileno())
    os.fsync(state)
    verify_retired_seal(state, name, before.st_size, full.hexdigest(), may_create=source_size > length)
    stable = os.fstat(archive.fileno())
    require((stable.st_size, stable.st_mtime_ns) == (before.st_size, before.st_mtime_ns),
            "the retired Pi audit changed before restoration")
    verify_named_file(state, name, archive, stable)


def verify_retired_seal(state, name, size, digest, *, may_create):
    # After truncation the audited bytes are the sole copy of the retired tail.
    # Seal the verified length and digest while the original still exists.
    seal = name + ".sha256"
    expected = f"{digest} {size}\n".encode()
    try:
        stream = open_stage(state, seal)
    except FileNotFoundError:
        require(may_create, "the retired Pi audit has no completion seal")
        publish_private_bytes(state, seal, expected)
        return
    with stream:
        before, alias = owned_stage(state, seal, stream)
        require(stream.read(len(expected) + 1) == expected, "the retired Pi audit seal does not match")
        verify_named_file(state, seal, stream, before)
        if alias is not None:
            os.unlink(alias, dir_fd=state)
        os.fsync(stream.fileno())
        os.fsync(state)


def validate_python_packages(role, names):
    require(not names or role in TEST_ROLES, "Additional Pi Python packages require a testing-capable role")
    require(isinstance(names, (list, tuple)) and len(names) <= 16
            and all(isinstance(name, str) and re.fullmatch(r"[a-zA-Z_]\w{0,63}", name, re.ASCII) for name in names)
            and len(set(names)) == len(names), "Use distinct top-level Pi Python package names, up to 16")


def test_user_packages(extra=()):
    """Find approved testing packages from the sandbox interpreter's user site."""
    home = Path.home().resolve()
    try:
        site = Path(sp.check_output(
            ["/usr/bin/python3", "-I", "-S", "-c", "import site; print(site.getusersitepackages())"],
            env={"HOME": str(home)}, text=True, timeout=5,
        ).strip())
        if not site.is_relative_to(home / ".local") or site.resolve(strict=True) != site:
            raise OSError("noncanonical user site")
    except (OSError, sp.SubprocessError, RuntimeError):
        require(not extra, "Requested Pi Python packages require a canonical /usr/bin/python3 user site")
        return ()

    pytest_dependencies = ("iniconfig", "packaging", "pluggy", "pygments", "py.py")
    if site.parent.name == "python3.10":
        pytest_dependencies += ("exceptiongroup", "tomli", "typing_extensions.py")
    groups = [(("pytest", "_pytest"), pytest_dependencies)]
    groups.extend(((name,), (f"{name}.libs",)) for name in extra)
    packages = {}
    for required, dependencies in groups:
        selected = {}
        for name in required + dependencies:
            path = site / name
            try:
                info = path.lstat()
            except OSError:
                continue
            if name.endswith(".py"):
                expected = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            else:
                expected = stat.S_ISDIR(info.st_mode)
            if expected and info.st_uid == os.getuid():
                selected[name] = path
        if all(name in selected for name in required):
            packages.update(selected)
    missing = [name for name in extra if name not in packages]
    require(not missing, "Requested Pi Python packages are missing or unsafe: " + ", ".join(missing))
    return tuple(packages.values())


def configure(control, spec):
    policy = role_policy(spec.role)
    config = control / "pi"
    config.mkdir(mode=0o700)
    role_prompt = policy["system"]
    if spec.backend is PiBackend.NPU:
        role_prompt += ("\n\nKeep reads small on the NPU. Search for relevant lines first, then use read with "
                        "offset and limit (start with 80 lines). Inspect one source at a time and write or "
                        "report incrementally. Avoid reading many complete files before taking action.")
    if spec.role in WRITE_ROLES:
        scope = json.dumps([path.as_posix() for path in spec.writable_files])
        role_prompt += (f"\n\nYou may edit only the paths in this list {scope}. "
                        "If a required edit is outside this scope or is refused by the sandbox, "
                        "stop and start your final report with BLOCKED: followed by the file and reason. "
                        "Do not retry the denied edit "
                        "or try to write it through another tool.")
    if spec.writable_files:
        page_bytes = 2048 if spec.backend is PiBackend.NPU else 8192
        (control / "hos-discovery-budget.mjs").write_text(DISCOVERY_BUDGET.replace("PAGE_BYTES", str(page_bytes)))
        role_prompt += ("\n\nRead only the ranges needed for the next scoped edit. Make one change at a time "
                        "and run its targeted check. If the inspection budget runs out, make the next approved "
                        "edit or explain what is missing in a BLOCKED report.")
    (control / "role.txt").write_text(role_prompt)
    (control / "hos-numbered-read.mjs").write_bytes(numbered_read_extension())
    (control / "shell").write_text(SHELL_GUARD)
    (control / "shell").chmod(0o500)
    write_json(control / "shell-rules.json", [rule for rule in policy["permissions"] if rule["action"] in ("shell", "*")])
    settings = {"shellPath": "/control/shell", "quietStartup": True,
                "retry": {"enabled": False, "provider": {"maxRetries": 0}}}
    if spec.image_files:
        settings["images"] = {"autoResize": False}
    write_json(config / "settings.json", settings)
    model = {"id": model_id(spec), "name": model_id(spec), "reasoning": spec.effort != "off", "input": ["text"],
             "contextWindow": spec.context, "maxTokens": spec.output_limit}
    if spec.image_files:
        model["input"].append("image")
    write_json(config / "models.json", {"providers": {"hos": {"baseUrl": f"http://127.0.0.1:{BRIDGE_PORT}/v1",
               "apiKey": "local-placeholder", "api": "openai-completions", "models": [model]}}})
    packages = test_user_packages(spec.python_packages) if spec.role in TEST_ROLES else ()
    if any(path.name == "pytest" for path in packages):
        tools = control / "bin"
        tools.mkdir(mode=0o700)
        launcher = tools / "pytest"
        launcher.write_text('#!/bin/sh\nexec /usr/bin/python3 -m pytest "$@"\n')
        launcher.chmod(0o500)
    return packages


def snapshot_workspace(spec, view, policy, mounts, *, initial_images=False):
    """Copy allowed checkout bytes without exposing denied inodes to any child."""
    root = spec.worktree
    view.mkdir(mode=0o700)
    omitted, links, writable = set(), [], {}
    bounded_images = set(spec.image_files) if initial_images else set()
    remaining = MAX_IMAGE_BYTES
    for directory, folders, files, dirfd in os.fwalk(root, follow_symlinks=False):
        relative = Path(directory).relative_to(root)
        for name in folders + files:
            path = relative / name
            info = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
            is_dir = stat.S_ISDIR(info.st_mode)
            if not readable(policy, path, directory=is_dir):
                omitted.add(path)
                if name in folders:
                    folders.remove(name)
                continue
            destination = view / path
            if is_dir:
                destination.mkdir(mode=0o700)
            elif stat.S_ISLNK(info.st_mode):
                links.append(path)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
                with os.fdopen(descriptor, "rb") as source, destination.open("xb") as target:
                    opened = os.fstat(source.fileno())
                    require(stat.S_ISREG(opened.st_mode) and opened.st_nlink == 1
                            and (opened.st_dev, opened.st_ino) == (info.st_dev, info.st_ino),
                            "Pi workspace file changed during policy projection")
                    if path in bounded_images:
                        data = source.read(remaining + 1)
                        require(len(data) <= remaining, "Pi image inputs exceed the combined byte limit")
                        target.write(data)
                        remaining -= len(data)
                    else:
                        shutil.copyfileobj(source, target)
                    target.flush()
                    os.fchmod(target.fileno(), (info.st_mode & 0o500) | 0o400)
                    if path in spec.writable_files:
                        writable[path] = os.dup(source.fileno())
                        mounts.callback(os.close, writable[path])
            else:
                omitted.add(path)
    for path in links:
        try:
            target = (root / path).resolve(strict=True).relative_to(root)
        except (OSError, ValueError, RuntimeError):
            omitted.add(path)
            continue
        if readable(policy, target) and (view / target).exists():
            (view / path).symlink_to(os.path.relpath(target, path.parent))
        else:
            omitted.add(path)
    require(writable.keys() == set(spec.writable_files), "Pi writable file was excluded by the workspace policy")
    return omitted, writable


def sandbox(spec, control, argv, relay=None, *, writable=None, test_packages=(), interactive=False):
    args = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--assert-userns-disabled",
            "--die-with-parent", "--new-session", "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--ro-bind", "/usr", "/usr", "--tmpfs", "/usr/local", "--symlink", "usr/bin", "/bin",
            "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--ro-bind", str(control / "work"), "/work", "--ro-bind", str(spec.package_prefix), "/package",
            "--ro-bind", str(control), "/control", "--bind", str(spec.state_dir / "sessions"), "/session",
            "--tmpfs", "/agent", "--tmpfs", "/home/pi", "--chdir", "/work"]
    for name in ("models.json", "settings.json"):
        args += ["--ro-bind", str(control / "pi" / name), "/agent/" + name]
    fd_tool = spec.package_prefix / "bin/fd"
    if fd_tool.exists() or fd_tool.is_symlink():
        info = fd_tool.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.getuid())
                and not info.st_mode & 0o022 and os.access(fd_tool, os.X_OK)
                and fd_tool.resolve(strict=True) == fd_tool, "Pi requires an owned executable at bin/fd")
        # Pi checks its private bin before the system PATH.
        args += ["--dir", "/agent/bin", "--symlink", "/package/bin/fd", "/agent/bin/fd"]
    for path, descriptor in (writable or {}).items():
        require((control / "work" / path).is_file() and not (control / "work" / path).is_symlink(),
                "Pi writable file was excluded by the workspace policy")
        args += ["--bind", f"/proc/self/fd/{descriptor}", "/work/" + str(path)]
    env = {"HOME": "/home/pi", "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin",
           "TERM": "xterm-256color" if interactive else "dumb", "PI_OFFLINE": "1",
           "PI_CODING_AGENT_DIR": "/agent", "XDG_CACHE_HOME": "/tmp", "XDG_STATE_HOME": "/tmp",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
           "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    if getattr(spec, "role", None) in TEST_ROLES:
        env["PYTEST_ADDOPTS"] = "-p no:cacheprovider"
    if test_packages:
        for path in test_packages:
            args += ["--ro-bind", str(path), "/test-deps/" + path.name]
        env["PYTHONPATH"] = "/test-deps"
    if (control / "bin/pytest").is_file():
        env.update(PATH="/control/bin:/usr/bin:/bin", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    if (control / "git").is_dir():
        env.update(GIT_DIR="/control/git", GIT_WORK_TREE="/work")
    for key, value in env.items():
        args += ["--setenv", key, value]
    if relay is None:
        return args + ["--", *argv]
    args += ["--ro-bind", str(relay), "/model.sock", "--", "/usr/bin/bash", "-ec",
             RELAY_ENTRY, "pi-relay", str(BRIDGE_PORT), *argv]
    return args


def git_view(worktree, target, policy, omitted):
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_ALLOW_PROTOCOL": "file", "GIT_TERMINAL_PROMPT": "0"}
    common = ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
    actual = sp.check_output(common + ["rev-parse", "--show-toplevel", "HEAD", "HEAD^{tree}"], cwd=worktree, env=env,
                             timeout=10, text=True).splitlines()
    require(len(actual) == 3 and actual[0] == str(worktree) and all(re.fullmatch(r"[a-f0-9]{40}", ref) for ref in actual[1:]),
            "Pi requires an exact Git workspace and committed HEAD")
    head, tree = actual[1:]
    objects, denied, hidden = {head, tree}, set(), []
    entries = sp.check_output(common + ["ls-tree", "-r", "-t", "-z", "--full-tree", head],
                              cwd=worktree, env=env, timeout=15)
    blobs = []
    for entry in entries.split(b"\0"):
        if not entry:
            continue
        description, path = entry.split(b"\t", 1)
        _, kind, oid = description.decode("ascii").split()
        require(re.fullmatch(r"[a-f0-9]{40}", oid), "invalid private Git object id")
        if kind == "tree":
            objects.add(oid)
        elif kind == "blob":
            relative = Path(os.fsdecode(path))
            blocked = not readable(policy, relative) or relative in omitted or any(
                parent in omitted for parent in relative.parents)
            if blocked:
                denied.add(oid)
            blobs.append((oid, path, blocked))
    for oid, path, blocked in blobs:
        if blocked or oid in denied:
            hidden.append(path)
        else:
            objects.add(oid)
    sp.run(common + ["init", "-q", "--bare", str(target)], env=env, check=True, timeout=10)
    git = common + ["--git-dir", str(target)]
    # Pack exactly the selected object IDs, without traversal or reusing
    # deltas that could include an excluded file as their base.
    with tempfile.TemporaryFile() as pack:
        sp.run(common + ["pack-objects", "--stdout", "--window=0", "--no-reuse-object", "--no-reuse-delta"],
               cwd=worktree, env=env, input=("\n".join(sorted(objects)) + "\n").encode(),
               stdout=pack, check=True, timeout=30)
        pack.seek(0)
        sp.run(git + ["index-pack", "--stdin"], env=env, stdin=pack, stdout=sp.DEVNULL, check=True, timeout=20)
    (target / "shallow").write_text(head + "\n")
    sp.run(git + ["update-ref", "HEAD", head], env=env, check=True, timeout=10)
    sp.run(git + ["config", "core.bare", "false"], env=env, check=True, timeout=10)
    sp.run(git + ["read-tree", head], env=env, check=True, timeout=10)
    if hidden:
        sp.run(git + ["update-index", "--skip-worktree", "-z", "--stdin"], env=env,
               input=b"\0".join(hidden) + b"\0", check=True, timeout=10)
    aliases = {Path(os.fsdecode(path)) for oid, path, blocked in blobs if not blocked and oid in denied}
    return head, aliases


def stage_image_files(control, image_files):
    """Stage only bounded bytes from the policy-filtered, read-only view."""
    view = control / "work"
    attachments = control / "images"
    attachments.mkdir(mode=0o700)
    paths, digests = [], []
    remaining = MAX_IMAGE_BYTES
    for index, relative in enumerate(image_files, 1):
        source = canonical(view / relative)
        require(source.is_file(), "Pi image input was excluded by the workspace policy")
        with source.open("rb") as stream:
            data = stream.read(remaining + 1)
        require(len(data) <= remaining, "Pi image inputs exceed the combined byte limit")
        require(len(data) >= 33 and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"),
                "invalid Pi PNG input")
        width, height = struct.unpack_from(">II", data, 16)
        require(0 < width <= MAX_IMAGE_SIDE and 0 < height <= MAX_IMAGE_SIDE,
                "Pi PNG input exceeds the dimension limit")
        destination = attachments / f"{index}.png"
        destination.write_bytes(data)
        remaining -= len(data)
        paths.append(f"@/control/images/{destination.name}")
        digests.append(hashlib.sha256(PNG_DATA_URL.encode("ascii") + base64.b64encode(data)).hexdigest())
    return paths, digests


def valid_messages(messages, image_digests=(), *, require_images=False):
    if not isinstance(messages, list) or not messages:
        return False
    seen_user = False
    observed_images = []
    for item in messages:
        if not isinstance(item, dict) or item.get("role") not in {"system", "developer", "user", "assistant", "tool"}:
            return False
        first_user = item["role"] == "user" and not seen_user
        seen_user = seen_user or first_user
        content = item.get("content")
        if content is None and item["role"] == "assistant":
            continue
        if isinstance(content, str):
            continue
        if not isinstance(content, list):
            return False
        for part in content:
            if not isinstance(part, dict):
                return False
            if part.get("type") == "text" and isinstance(part.get("text"), str):
                continue
            if not (first_user and image_digests and part.get("type") == "image_url"
                    and part.keys() == {"type", "image_url"}):
                return False
            image = part["image_url"]
            if not isinstance(image, dict) or image.keys() != {"url"}:
                return False
            url = image["url"]
            if not isinstance(url, str) or not url.startswith(PNG_DATA_URL):
                return False
            observed_images.append(hashlib.sha256(url.encode()).hexdigest())
    if not observed_images:
        return not require_images
    return tuple(observed_images) == tuple(image_digests)


class ModelRelay(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path != "/v1/models":
            return self.send_error(404)
        body = json.dumps({"object": "list", "data": [{"id": self.server.model, "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.path != "/v1/chat/completions" or self.headers.get_all("Transfer-Encoding")
                or self.headers.get_all("Expect") or len(lengths) != 1 or not re.fullmatch(r"[1-9][0-9]{0,7}", lengths[0])):
            return self.send_error(400)
        size = int(lengths[0])
        if size > MAX_JSON:
            return self.send_error(413)
        try:
            raw = self.rfile.read(size)
            request = json.loads(raw)
            tools = request.get("tools") or []
            names = [entry["function"]["name"] for entry in tools]
            valid = (len(raw) == size and request.get("model") == self.server.model and request.get("stream") is True
                     and valid_messages(request.get("messages"), self.server.image_digests,
                                        require_images=self.server.require_images)
                     and len(set(names)) == len(names)
                     and set(names) <= self.server.tools)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return self.send_error(400)
        if not valid:
            return self.send_error(400)
        if not self.server.admit.acquire(blocking=False):
            return self.send_error(429)
        try:
            if self.server.authorize is not None:
                try:
                    self.server.authorize()
                except (OSError, ValueError, RuntimeError, sp.SubprocessError):
                    return self.send_error(403)
            if self.server.persistent:
                users = [row["content"] for row in request["messages"] if row["role"] == "user"]
                turn = (len(users), hashlib.sha256(json.dumps(users[-1:]).encode()).digest())
                if turn != self.server.turn:
                    self.server.turn, self.server.requests = turn, 0
            if self.server.requests >= self.server.spec.step_limit + 1:
                return self.send_error(429, "HOS Pi step limit reached")
            self.server.requests += 1
            self.forward(request)
        finally:
            self.server.admit.release()

    def forward(self, request):
        spec = self.server.spec
        # The worker does not select endpoint, model, reasoning level or completed output bound.
        request = {key: request[key] for key in ("model", "messages", "tools", "stream", "tool_choice",
                                                 "parallel_tool_calls") if key in request}
        request.update(max_tokens=spec.output_limit, stream_options={"include_usage": True})
        request.update(self.server.model_args)
        started = False
        peer = None
        port, route, shared_headers = self.server.target
        try:
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as upstream:
                upstream.response_class = self.server.response_class
                upstream.connect()
                peer = upstream.sock
                peer.settimeout(self.server.upstream_timeout)
                peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                with self.server.connections_lock:
                    if self.server.closing:
                        return
                    self.server.connections.add(peer)
                upstream.request("POST", route, json.dumps(request),
                                 {"Content-Type": "application/json", "X-Session-Id": self.server.session_id, **shared_headers})
                with upstream.getresponse() as response:
                    content = response.getheader("Content-Type") or ""
                    successful = 200 <= response.status < 300
                    if successful and content.partition(";")[0].strip().lower() != "text/event-stream":
                        return self.send_error(502, "Pi requires an upstream event stream")
                    stream = self.server.stream_class() if successful else None
                    started = True
                    self.send_response(response.status)
                    self.send_header("Content-Type", content)
                    self.end_headers()
                    while block := response.read1(8192):
                        if stream is not None:
                            block = stream.feed(block)
                        if block:
                            self.wfile.write(block)
                            self.wfile.flush()
                    if response.length:
                        raise http.client.IncompleteRead(b"", response.length)
                    if stream is not None:
                        finish = stream.take_finish()
                        if finish is None:
                            return
                        self.wfile.write(finish)
                        self.wfile.flush()
                    peer.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 0, 0))
        except (OSError, http.client.HTTPException):
            if not started:
                self.send_error(502)
        finally:
            with self.server.connections_lock:
                self.server.connections.discard(peer)


@contextmanager
def model_relay(path, spec, tools, session_id, timeout, *, target=None, image_digests=(), require_images=False,
                authorize=None, persistent=False):
    class PrivateRelay(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    # Both files are installed together. Reuse the gateway's framing checks
    # even when the standalone worker connects directly to Gufo.
    transport = runpy.run_path(str(SCRIPTS / "hos-gateway"))
    with PrivateRelay(str(path), ModelRelay) as server:
        server.spec, server.tools, server.session_id = spec, set(tools), session_id
        server.authorize, server.persistent, server.turn = authorize, persistent, None
        server.model = model_id(spec)
        if spec.backend is PiBackend.NPU:
            server.model_args = ({"chat_template_kwargs": {"enable_thinking": False}} if spec.effort == "off"
                                 else {"reasoning_effort": spec.effort})
            require(target is None, "Pi NPU uses only its local FastFlowLM endpoint")
            server.target = (18081, "/v1/chat/completions", {})
        else:
            server.model_args = {"reasoning_effort": "none" if spec.effort == "off" else spec.effort}
            server.target = target or (18080, "/v1/chat/completions", {})
        server.image_digests, server.require_images = image_digests, require_images
        server.response_class, server.stream_class = transport["PiHTTPResponse"], transport["PiSSEStream"]
        server.requests, server.admit, server.upstream_timeout = 0, threading.Lock(), timeout
        server.connections, server.connections_lock, server.closing = set(), threading.Lock(), False
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .025}, daemon=True)
        thread.start()
        try:
            yield
        finally:
            with server.connections_lock:
                server.closing = True
                for peer in server.connections:
                    try:
                        peer.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
            server.shutdown()
            thread.join(2)


RAW_TOOL_CALL = re.compile(r"<(?:tool_call>|function=[A-Za-z_][A-Za-z0-9_.-]*>)")


def unexecuted_tool_text(text):
    fence = None
    for line in text.splitlines():
        content = line.lstrip()
        marker = re.match(r"`{3,}|~{3,}", content)
        if marker:
            delimiter = marker.group()
            if fence is None:
                fence = delimiter
            elif delimiter.startswith(fence) and not content[marker.end():].strip():
                fence = None
        elif fence is None and RAW_TOOL_CALL.match(content):
            return True
    return False


class PiWriteBlocked(Exception):
    """The native edit or write tool hit a filesystem permission boundary."""


def denied_write(row):
    if row.get("toolName") not in {"edit", "write"} or row.get("isError") is not True:
        return False
    result = row.get("result")
    content = result.get("content") if isinstance(result, dict) else None
    return isinstance(content, list) and any(
        isinstance(part, dict) and isinstance(part.get("text"), str)
        and re.match(r"^(?:EACCES|EPERM|EROFS):", part["text"].lstrip())
        for part in content
    )


def pi_notice(stream, session_id, text, kind="text"):
    print(json.dumps({"type": kind, "sessionID": session_id, "part": {"text": text}}),
          file=stream, flush=True)


def pi_request_failure(stop, detail):
    """Classify native request errors without copying provider response bodies."""
    detail = detail if isinstance(detail, str) else ""
    overflow = re.search(
        r"Prompt does not fit in the context window: (\d{1,9}) new prompt tokens on top of the "
        r"(\d{1,9}) already held exceed the context length of (\d{1,9}) tokens", detail)
    if overflow:
        new, held, limit = map(int, overflow.groups())
        return (f"context_exhausted: The model needed {new + held:,} tokens for a {limit:,}-token context. "
                "Reduce the amount of source read or use a profile with a larger context.")
    if "HOS Pi step limit reached" in detail:
        return "step_limit: The assignment used its available model requests."
    if stop == "length":
        return "output_limit: The model used its output token budget before completing the report."
    if stop == "aborted":
        return "aborted: Pi aborted the turn."
    return "model_error: Pi's model request failed. See the native session for the provider detail."


def normalized_output(lines, stream, session_id, *, require_settled=False):
    error = False
    reported = False
    settled = False
    request_failure = None

    def emit(text, kind="text"):
        pi_notice(stream, session_id, text, kind)

    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        kind = row.get("type")
        if kind == "agent_settled":
            settled = row.get("aborted") is False
        if kind == "agent_start":
            emit("Pi is running the assignment.", "pi_progress")
        elif kind == "tool_execution_start" and row.get("toolName") in (*BASE_TOOLS, "edit", "write"):
            args = row.get("args")
            path = args.get("path") if row["toolName"] == "read" and isinstance(args, dict) else None
            if isinstance(path, str):
                path = path.removeprefix("/work/").removeprefix("./")
            if (isinstance(path, str) and re.fullmatch(r"[a-zA-Z0-9._/-]{1,180}", path)
                    and not path.startswith("/") and ".." not in path.split("/")):
                emit("Pi is reading " + path + ".", "pi_progress")
            else:
                emit("Pi is running " + row["toolName"] + ".", "pi_progress")
        elif kind == "tool_execution_end" and denied_write(row):
            emit("BLOCKED: Pi's write or edit tool was denied access. Check the assignment's approved writable files.")
            raise PiWriteBlocked
        if kind != "message_end":
            continue
        message = row.get("message", {})
        if message.get("role") != "assistant":
            continue
        stop = message.get("stopReason")
        detail = message.get("errorMessage")
        if stop in {"error", "aborted", "length"} or detail:
            error = True
            request_failure = pi_request_failure(stop, detail)
        parts = [part["text"] for part in message.get("content", [])
                 if part.get("type") == "text" and isinstance(part.get("text"), str)]
        if unexecuted_tool_text("\n".join(parts)):
            error = True
            emit("Pi emitted an unexecuted tool call as text. Assignment failed.")
            continue
        if stop != "toolUse":
            reported = any(text.strip() for text in parts)
            report = "\n".join(parts).lstrip()
            if report.startswith("BLOCKED:"):
                error = True
                reason = "".join(char for char in report.splitlines()[0][8:] if char.isprintable()).strip()[:300]
                request_failure = request_failure or "blocked: " + (reason or "See the worker report.")
        for text in parts:
            emit(text)
    if request_failure:
        emit(request_failure, "pi_failure")
    if not reported and not error:
        emit("missing_report: Pi ended without a final assistant report.", "pi_failure")
    if require_settled and not settled:
        emit("Pi closed before the assignment settled.")
    return error or not reported or (require_settled and not settled)


def pi_event_lines(stream, args, deadline, timeout, *, diagnostics=None):
    """Read native events incrementally from the headless or terminal channel."""
    fd = stream.fileno()
    pending = b""
    prefix = b"HOS_PI_EVENT "

    def event(line):
        if diagnostics is None:
            return line
        if line.startswith(prefix):
            return line[len(prefix):]
        print(line.decode(errors="replace"), file=diagnostics, flush=True)
        return b""

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise sp.TimeoutExpired(args, timeout)
        chunk = os.read(fd, 65536)
        if not chunk:
            if pending:
                yield event(pending)
            return
        *lines, pending = (pending + chunk).split(b"\n")
        require(len(pending) <= MAX_JSON and all(len(line) <= MAX_JSON for line in lines),
                "Pi emitted a native event beyond the supported size")
        yield from map(event, lines)


def run(spec, prompt, stdout, stderr, *, session_id=None, timeout=None, lease_fds=(), shared_registration=None,
        managed_continuation=None, pane_fd=None):
    """Run one private Pi turn with either exclusive leases or a live shared registration."""
    identity = validate(spec)
    require(isinstance(prompt, str) and bool(prompt.strip()) and len(prompt.encode()) <= 32000 and "\0" not in prompt,
            "Pi requires a bounded nonempty worker prompt")
    timeout = 420 if timeout is None else timeout
    require(type(timeout) in (float, int) and math.isfinite(timeout) and 0 < timeout <= 3600, "invalid Pi timeout")
    require(session_id is None or native_uuid(session_id), "Pi resume requires an exact canonical native UUID")
    require(spec.shared == (shared_registration is not None), "Pi sharing mode does not match the launcher registration")
    require(pane_fd is None or os.isatty(pane_fd), "Pi interaction requires the assignment terminal")
    require(managed_continuation is None or (spec.shared and session_id is not None and
            re.fullmatch(r"[a-f0-9]{64}", managed_continuation)), "invalid scoped Pi continuation pin")
    check_leases(spec.worktree, lease_fds, shared=spec.shared, backend=spec.backend)
    target = shared_route(spec, shared_registration) if spec.shared else None
    check_mounts(spec.worktree)
    pi = package_cli(spec.package_prefix)
    with assignment(spec), tempfile.TemporaryDirectory(prefix="hos-pi-worker-") as directory, ExitStack() as mounts:
        owner = owner_record(spec, identity)
        sessions = spec.state_dir / "sessions"
        previous = None
        if owner is None:
            require(session_id is None, "no owned session exists for this Pi resume")
            sessions.mkdir(mode=0o700, exist_ok=True)
            private(sessions, True, mode=0o700)
            require(not any(sessions.iterdir()), "unowned Pi transcripts exist")
        else:
            require(session_id == owner["session_id"], "Pi assignment already exists; resume its exact native session")
            previous = native_session(sessions, session_id)
            require(previous is not None, "the native transcript for this Pi assignment is missing")
            prefix = transcript_prefix(previous)
        with closing_fd(state_directory(spec)) as state:
            intent = read_continuation(state, spec)
        require((intent is None and managed_continuation is None) or (
            intent is not None and continuation_digest(intent) == managed_continuation
            and intent["session"] == session_id and previous is not None and tuple(intent["evidence"]) == prefix),
            "Pi cannot append without the exact pending continuation and committed transcript")
        control = Path(directory) / "control"
        control.mkdir(mode=0o700)
        test_packages = configure(control, spec)
        policy = role_policy(spec.role)
        view = control / "work"
        omitted, writable = snapshot_workspace(spec, view, policy, mounts, initial_images=owner is None)
        if spec.python_packages:
            probe = sandbox(spec, control, [
                "/usr/bin/python3", "-I", "-B", "-c",
                "import importlib, sys\nsys.path.insert(0, '/test-deps')\n"
                "for name in sys.argv[1:]: importlib.import_module(name)",
                *spec.python_packages,
            ], test_packages=test_packages)
            try:
                result = sp.run(probe, stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=15, check=False)
                imported = result.returncode == 0
            except sp.TimeoutExpired:
                imported = False
            if not imported:
                pi_notice(stdout, session_id,
                          "python_dependency: Pi could not import the requested Python packages in its sandbox: "
                          + ", ".join(spec.python_packages), "pi_failure")
                return PiRunResult(1, session_id)
        head, aliases = git_view(spec.worktree, control / "git", policy, omitted)
        with (control / "role.txt").open("a") as instructions:
            instructions.write(
                f"\n\nHOS verified the assigned checkout at Git HEAD {head} and projected it at /work. "
                "Compare any revision requested in the task against this verified HEAD. "
                "The shell already starts in /work. Run git rev-parse HEAD or git status --short "
                "as separate calls, without cd, chaining, or pipes."
            )
        for alias in aliases:
            entry = view / alias
            if entry.is_file() or entry.is_symlink():
                entry.unlink()
            require(alias not in writable, "Pi writable file aliases an object excluded by the workspace policy")
        file_arguments, image_digests = [], []
        if spec.image_files:
            if owner is None:
                file_arguments, image_digests = stage_image_files(control, spec.image_files)
            else:
                image_digests = owner["image_urls_sha256"]
        if owner is None:
            create = sandbox(spec, control, [NODE, "--input-type=module", "-e", SESSION_BOOT])
            session_id = sp.check_output(create, text=True, timeout=15).strip()
            require(native_uuid(session_id), "Pi SDK did not return a canonical native UUID")
            record = {"identity": identity, "session_id": session_id}
            if spec.image_files:
                record["image_urls_sha256"] = image_digests
            write_json(spec.state_dir / "owner.json", record)
        print(json.dumps({"type": "pi_session", "sessionID": session_id}), file=stdout, flush=True)
        tools = BASE_TOOLS + (("edit", "write") if spec.writable_files else ())
        selector = ["--session", "/session/" + previous.name] if previous is not None else ["--session-id", session_id]
        interactive = pane_fd is not None
        cli = [*pi, "--provider", "hos", "--model", model_id(spec), "--thinking", spec.effort,
               "--append-system-prompt", "/control/role.txt", "--session-dir", "/session", *selector,
               "--tools", ",".join(tools), "--offline", "--no-approve", "--no-extensions",
               "--extension", "/control/hos-numbered-read.mjs", "--no-skills",
               "--no-mcp", "--no-context-files", "--no-prompt-templates", "--no-themes"]
        if spec.writable_files:
            cli.extend(("--extension", "/control/hos-discovery-budget.mjs"))
        if interactive:
            (control / "hos-terminal-events.mjs").write_text(TUI_EVENTS)
            cli.extend(("--extension", "/control/hos-terminal-events.mjs"))
        else:
            cli.extend(("--mode", "json"))
        cli.extend([*file_arguments, "--", prompt])
        relay = Path(directory) / "model.sock"
        with model_relay(relay, spec, tools, session_id, timeout, target=target, image_digests=image_digests,
                         require_images=bool(file_arguments)):
            command = sandbox(spec, control, cli, relay, writable=writable, test_packages=test_packages,
                              interactive=interactive)
            child = sp.Popen(command, stdin=pane_fd if interactive else sp.DEVNULL,
                             stdout=pane_fd if interactive else sp.PIPE,
                             stderr=sp.PIPE if interactive else stderr,
                             env={"PATH": "/usr/bin:/bin"}, start_new_session=True,
                             pass_fds=tuple(writable.values()))
            deadline = time.monotonic() + timeout
            events = child.stderr if interactive else child.stdout
            try:
                lines = pi_event_lines(events, child.args, deadline, timeout,
                                       diagnostics=stderr if interactive else None)
                error = normalized_output(lines, stdout, session_id, require_settled=interactive)
                status = child.wait(timeout=max(0, deadline - time.monotonic()))
            except PiWriteBlocked:
                error = True
                status = 1
            except sp.TimeoutExpired:
                report = f"timeout: Pi exceeded the assignment deadline of {timeout:g} seconds."
                pi_notice(stdout, session_id, report, "pi_failure")
                error = True
                status = 124
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=3)
                    except sp.TimeoutExpired:
                        child.kill()
                        child.wait()
                events.close()
        attested = native_session(sessions, session_id)
        if previous is not None:
            require(attested == previous and transcript_prefix(attested, prefix[0]) == prefix,
                    "resumed Pi turn replaced or modified the preceding session")
        if status == 0 and (error or attested is None):
            status = 1
        return PiRunResult(status, session_id if attested else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for path in ("worktree", "state-dir", "package-prefix"):
        parser.add_argument("--" + path, type=Path, required=True)
    parser.add_argument("--role", choices=sorted(ROLES), required=True)
    parser.add_argument("--context", type=int, required=True)
    parser.add_argument("--effort", required=True)
    parser.add_argument("--output-limit", type=int, required=True)
    parser.add_argument("--step-limit", type=int, required=True)
    parser.add_argument("--backend", choices=[backend.value for backend in PiBackend], default="gpu")
    parser.add_argument("--npu-profile")
    parser.add_argument("--npu-model")
    parser.add_argument("--lease-fd", type=int, action="append", default=[])
    parser.add_argument("--writable-file", type=Path, action="append", default=[])
    parser.add_argument("--image-file", type=Path, action="append", default=[])
    parser.add_argument("--python-package", action="append", default=[])
    parser.add_argument("--session-id")
    parser.add_argument("--shared-worker")
    parser.add_argument("--shared-registration")
    parser.add_argument("--managed-continuation")
    parser.add_argument("--pane-fd", type=int)
    parser.add_argument("--timeout", type=float)
    args = parser.parse_args()
    shared = args.shared_worker is not None or args.shared_registration is not None
    if shared and (not args.shared_worker or not args.shared_registration):
        parser.error("Shared Pi requires both launcher registration fields")
    registration = (args.shared_worker, args.shared_registration) if shared else None
    spec = PiWorkerSpec(args.worktree, args.state_dir, args.package_prefix, args.role, args.context,
                        args.effort, args.output_limit, args.step_limit, tuple(args.writable_file),
                        backend=PiBackend(args.backend), shared=shared, image_files=tuple(args.image_file),
                        npu_profile=args.npu_profile, npu_model=args.npu_model, python_packages=tuple(args.python_package))
    try:
        prompt = sys.stdin.buffer.read(32001).decode("utf-8")
        result = run(spec, prompt, sys.stdout, sys.stderr, session_id=args.session_id,
                     timeout=args.timeout, lease_fds=args.lease_fd, shared_registration=registration,
                     managed_continuation=args.managed_continuation, pane_fd=args.pane_fd)
        return result.status
    except (OSError, KeyError, ValueError, RuntimeError, sp.SubprocessError) as error:
        print(f"Pi worker refused: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    os.umask(0o077)
    raise SystemExit(main())
