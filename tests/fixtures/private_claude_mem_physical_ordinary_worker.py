#!/usr/bin/env python3
"""Exercise native observer retry behind one ordinary, leased physical NPU worker."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import signal
import socket
import stat
import subprocess as sp
import sys
import tempfile
from threading import Event, Lock
import time
from types import SimpleNamespace

from private_claude_mem_physical_observer import (
    MODEL, REPO, ObserverServer, physical_observer_lane, require, serve, wait_for, worker_command,
)
from native_opencode_readiness import is_prompt
from private_hos_continuation import scripted_stream
from private_hos_managed_chat import LiveUpstream, MAX_BODY, stream_evidence


MARKER = "HOS_ORDINARY_NPU_54F1"
TASK = (f"Start with the exact line {MARKER}. Then write the numbers 1 through 120, one per line. "
        "Do not use tools or edit files.")
PROMPT = ("Execute the bounded task below; return a short evidence report. "
          "Do not launch GPU/NPU jobs or background processes (accelerators are hidden from your shell).\n\n" + TASK)
TITLE_REQUEST = f"Here is the first message of the conversation:\n\n<message>\n{PROMPT}\n</message>\n\nReply with only the title."
OBSERVER_TIMEOUT_MS = "55000"
OBSERVER_WALL_SECONDS = 165
PRIVATE_LOGS = ("ordinary.log", "observer.log", "observer.stderr", "metrics.jsonl", "foreground-receipt.json",
                "foreground-relay.json")


def holds_flock(pid, path):
    target = path.stat(follow_symlinks=False)
    require(stat.S_ISREG(target.st_mode) and target.st_nlink == 1, "invalid HOS lock file")
    proc = Path(f"/proc/{pid}")
    for info in (proc / "fdinfo").iterdir():
        try:
            identity = (proc / "fd" / info.name).stat()
            if (identity.st_dev, identity.st_ino) == (target.st_dev, target.st_ino) and re.search(
                    r"^lock:\s+\d+:\s+FLOCK\s+ADVISORY\s+WRITE\s+", info.read_text(), re.MULTILINE):
                return True
        except FileNotFoundError:
            continue
    return False


class Foreground(LiveUpstream):
    def forward(self, body=None, *, primary=False):
        authorize = getattr(self.server, "authorize", None)
        if authorize is not None:
            try:
                authorize()
            except (OSError, RuntimeError, sp.SubprocessError):
                return self.reject(503, "cannot attest the ordinary worker's NPU ownership")
        return super().forward(body, primary=primary)

    def do_POST(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.path != "/v1/chat/completions" or self.headers.get_all("Transfer-Encoding") or self.headers.get_all("Expect")
                or len(lengths) != 1 or not re.fullmatch(r"[1-9][0-9]{0,7}", lengths[0]) or int(lengths[0]) > MAX_BODY):
            return self.reject(reason="invalid foreground request framing")
        body = self.rfile.read(int(lengths[0]))
        try:
            payload = json.loads(body)
            messages = payload["messages"]
            users = [row["content"] for row in messages if row["role"] == "user"]
            title = any(row["role"] == "system" and str(row["content"]).startswith("You name conversations")
                        for row in messages)
            session = self.headers.get("x-opencode-session-id")
            if (len(body) != int(lengths[0]) or payload["model"] != self.server.model or payload["stream"] is not True
                    or not session or len(users) != 1 or not is_prompt(users[0], TITLE_REQUEST if title else PROMPT)):
                return self.reject(reason="unexpected foreground completion payload")
        except (ValueError, KeyError, TypeError, RecursionError):
            return self.reject(reason="invalid foreground completion body")
        kind = "title" if title else "primary"
        with self.server.request_lock:
            if any(previous == kind for previous, _ in self.server.requests):
                return self.reject(reason="repeated foreground completion")
            self.server.requests.append((kind, session))
        if not title:
            return self.forward(body, primary=True)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(scripted_stream(self.server.model, {"content": "Ordinary native fixture"}, "stop"))

    def forward_stream(self, response, primary):
        if not primary:
            return super().forward_stream(response, primary)

        def readline(size):
            line = response.readline(size)
            if len(line) <= MAX_BODY and stream_evidence(line)[0]:
                self.server.output_samples.append(time.monotonic())
            return line

        return super().forward_stream(SimpleNamespace(readline=readline), primary)


def private_opencode(argv):
    require(os.readlink("/proc/self/ns/net") != os.environ["FIXTURE_OUTER_NETNS"]
            and {name for _, name in socket.if_nameindex()} == {"lo"}
            and not any(Path("/dev", name).exists() for name in ("dri", "kfd", "accel")),
            "private OpenCode requires isolated loopback and no accelerator nodes")
    if argv == ["--version"]:
        return sp.run(["/opencode", *argv], timeout=5).returncode
    overlay = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])
    port = os.environ["FIXTURE_NPU_PORT"]
    require(overlay["providers"] == {"hos-npu": {"settings": {"baseURL": f"http://127.0.0.1:{port}/v1"}}}
            and overlay["default_agent"] == "hos-light-editor" and argv[-1] == PROMPT,
            "unexpected native worker overlay or prompt")
    overlay["small_model"] = overlay["model"]
    env = dict(os.environ, OPENCODE_CONFIG_CONTENT=json.dumps(overlay))
    relay = sp.Popen(["/usr/bin/socat", f"TCP4-LISTEN:{port},bind=127.0.0.1,reuseaddr,fork",
                      "UNIX-CONNECT:/foreground.sock"], stdin=sp.DEVNULL)
    try:
        def listening():
            require(relay.poll() is None, "private foreground relay exited")
            with socket.socket() as check:
                check.settimeout(.1)
                return check.connect_ex(("127.0.0.1", int(port))) == 0

        wait_for(listening, 3, "private foreground relay did not open")
        return sp.run(["/opencode", *argv], env=env, timeout=int(env["FIXTURE_FOREGROUND_TIMEOUT"])).returncode
    finally:
        relay.terminate()
        relay.wait(timeout=3)


def foreground_command(scratch, checkout, opencode, port, timeout=74):
    launcher = scratch / "opencode-private"
    argv = ["/usr/bin/bwrap", "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
            "--clearenv", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/scratch",
            "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--symlink", "usr/lib64", "/lib64", "--ro-bind", str(checkout), str(checkout),
            "--ro-bind", str(checkout.parent / "project"), str(checkout.parent / "project"),
            "--ro-bind", str(REPO / "tests/fixtures"), "/hos/tests/fixtures",
            "--ro-bind", str(REPO / "config/opencode.json"), "/scratch/home/.config/opencode/opencode.json",
            "--ro-bind", str(opencode.resolve(strict=True)), "/opencode",
            "--ro-bind", str(scratch / "foreground.sock"), "/foreground.sock", "--chdir", str(checkout),
            "--setenv", "HOME", "/scratch/home", "--setenv", "PATH", "/usr/bin:/bin",
            "--setenv", "FIXTURE_NPU_PORT", str(port), "--setenv", "FIXTURE_OUTER_NETNS", os.readlink("/proc/self/ns/net"),
            "--setenv", "FIXTURE_FOREGROUND_TIMEOUT", str(timeout)]
    for name in ("AUTOUPDATE", "MODELS_FETCH", "FREE_MODELS", "PROJECT_CONFIG", "CLAUDE_CODE"):
        argv.extend(("--setenv", f"OPENCODE_DISABLE_{name}", "1"))
    launcher.write_text("#!/bin/sh\nexec " + shlex.join(argv) + ' --setenv OPENCODE_CONFIG_CONTENT "${OPENCODE_CONFIG_CONTENT:-}"'
                        ' -- /usr/bin/python3 -B /hos/tests/fixtures/' + Path(__file__).name + ' --private-opencode "$@"\n')
    launcher.chmod(0o700)
    return launcher


def stop_foreground(child):
    if child.poll() is None:
        # SIGINT enters the ordinary worker's process-group and service cleanup.
        child.send_signal(signal.SIGINT)
        require(child.wait(timeout=105) in (0, 130), "ordinary worker cleanup failed")


def qualify(args, scratch, lock):
    with physical_observer_lane(scratch, ttl=4) as (hos, npu, lane, _, epochs):
        require(all(holds_flock(os.getpid(), hos.STATE / f"{name}.lock") for name in ("gpu", "experiment-gpu"))
                and all(hos.lease_status(name) == "free" for name in ("npu", "agent-npu", "experiment-npu")),
                "require inherited GPU-only `hos experiment --` leases and an idle NPU lane")
        require(hos.gateway_passthrough("npu") == 0, "public NPU gateway must be reachable and idle")
        selector = hos.STATE / "npu.env"
        saved = npu["selection_snapshot"](selector)
        model = hos.NPU_PROFILES[args.profile]
        # The ordinary worker writes the selected profile but does not restore a previous one.
        require(saved and saved[0] == f"FLM_MODEL={model}\n".encode()
                and not (hos.STATE / "npu.env.tmp").exists() and not (hos.STATE / "npu.env.tmp").is_symlink(),
                "the requested ordinary profile must already be selected")
        profile = hos.host_env()
        floor = hos.mem_floor_gib(profile)
        hos.check_memory(args.profile, profile)
        # Native v17.3.5 derives its buffered transport-resume delay from this
        # timeout, plus up to 25% jitter. Its 503 classification drops Retry-After.
        observer = [*worker_command(args, scratch, lock), "--inside-llm-timeout-ms", OBSERVER_TIMEOUT_MS]
        repository, checkout = scratch / "project", scratch / "checkout"
        repository.mkdir()
        worker_home = scratch / "worker-home"
        worker_home.mkdir(mode=0o700)
        worker_settings = scratch / "worker.host.env"
        worker_settings.write_text(f"HOS_MEM_FLOOR_GIB={floor}\n"
                                   f"HOS_NPU_FOOTPRINT_GIB={shlex.quote(profile.get('HOS_NPU_FOOTPRINT_GIB', ''))}\n")
        env = {"HOME": str(worker_home), "PATH": "/usr/bin:/bin", "XDG_RUNTIME_DIR": str(hos.STATE.parent),
               "HOS_HOST_ENV": str(worker_settings), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
               "LC_ALL": "C.UTF-8"}
        for git in (("init", "-q"), ("-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
                                     "commit", "--allow-empty", "-qm", "ordinary fixture"),
                    ("worktree", "add", "--detach", str(checkout))):
            sp.run(["git", *git], cwd=repository, env=env, check=True, capture_output=True, timeout=5)
        task = scratch / "task.txt"
        task.write_text(TASK)
        first_output_seconds, worker_seconds = (75, 105) if args.profile == "quality" else (45, 80)
        launcher = foreground_command(scratch, checkout, args.opencode, hos.PORTS["npu"], timeout=worker_seconds - 6)
        worktree_lock = "wt-" + hashlib.sha1(os.fsencode(checkout)).hexdigest()[:16]
        locks = ("npu", "agent-npu", worktree_lock)
        worker = [sys.executable, "-B", str(REPO / "scripts/hos"), "worker", "--backend", "npu", "--npu-profile",
                  args.profile, "--harness", "opencode", "--role", "light-editor", "--worktree", str(checkout),
                  "--task", str(task), "--opencode", str(launcher), "--timeout", str(worker_seconds)]

        def metrics():
            body = hos.METRICS.read_text() if hos.METRICS.is_file() else ""
            return [json.loads(line) for line in body.split("\n")[:-1]]

        def guarded_wait(predicate, seconds, message):
            def sample():
                require(hos.mem_available_gib() >= floor, "NPU trial crossed the installed memory floor")
                return predicate()
            return wait_for(sample, seconds, message)

        upstream = runpy.run_path(str(REPO / "scripts/hos-managed-chat-sandbox"))["GatewayRelay"]
        with ExitStack() as cleanup:
            physical_socket = scratch / "foreground-upstream.sock"
            cleanup.enter_context(serve(upstream(str(physical_socket), hos.PORTS["npu"], model)))
            relay = ObserverServer(str(scratch / "foreground.sock"), Foreground)
            relay.model, relay.prompt, relay.unix_upstream = model, PROMPT, physical_socket
            relay.request_lock, relay.requests, relay.unexpected, relay.output_samples = Lock(), [], [], []
            relay.admitted, relay.disconnected = Event(), Event()
            foreground_epochs = []

            def authorize():
                require(child.poll() is None and all(holds_flock(child.pid, hos.STATE / f"{name}.lock") for name in locks),
                        "ordinary worker did not acquire the real NPU, agent and checkout leases")
                current = npu["npu_invocation"](hos)[1]
                require(current and npu["require_invocation"](hos, current) == current, "foreground NPU invocation absent")
                if not foreground_epochs:
                    foreground_epochs.append(current)
                require(foreground_epochs == [current], "foreground NPU invocation changed")

            relay.authorize = authorize
            cleanup.enter_context(serve(relay))

            def save_relay():
                receipt = {"ordinary_model": model, "request_kinds": [kind for kind, _ in relay.requests],
                           "output_samples": len(relay.output_samples), "first_output_budget_s": first_output_seconds,
                           "worker_budget_s": worker_seconds, "unexpected": relay.unexpected}
                (scratch / "foreground-relay.json").write_text(json.dumps(receipt, indent=2) + "\n")

            cleanup.callback(save_relay)
            worker_log = cleanup.enter_context((scratch / "ordinary.log").open("w+"))
            # HOS uses the caller's umask when it updates the already-selected runtime profile.
            child = cleanup.enter_context(sp.Popen(worker, cwd=checkout, env=env, stdout=worker_log, stderr=sp.STDOUT,
                                                    start_new_session=True, umask=0o666 & ~saved[1]))
            cleanup.callback(stop_foreground, child)
            guarded_wait(lambda: relay.admitted.is_set() or child.poll() is not None, first_output_seconds,
                         "ordinary worker emitted no native output")
            require(relay.admitted.is_set() and child.poll() is None
                    and all(holds_flock(child.pid, hos.STATE / f"{name}.lock") for name in locks),
                    "ordinary HOS worker does not hold its own physical NPU, agent and checkout leases")
            epoch = npu["npu_invocation"](hos)[1]
            require(epoch and npu["require_invocation"](hos, epoch) == epoch, "ordinary NPU invocation could not be pinned")
            observer_log = cleanup.enter_context((scratch / "observer.log").open("w+"))
            observer_errors = cleanup.enter_context((scratch / "observer.stderr").open("w+"))
            observer_deadline = time.monotonic() + OBSERVER_WALL_SECONDS
            observation = cleanup.enter_context(sp.Popen(observer, cwd=scratch, stdout=observer_log, stderr=observer_errors,
                                                         text=True))

            def stop_observer():
                if observation.poll() is None:
                    observation.terminate()

            cleanup.callback(stop_observer)
            guarded_wait(lambda: metrics() or child.poll() is not None, 20,
                         "native observation did not reach the busy foreground")
            refused = time.monotonic()
            require(child.poll() is None and {row["status"] for row in metrics()} == {503}
                    and not epochs and not lane.held and npu["require_invocation"](hos, epoch) == epoch,
                    "observer did not defer while the original ordinary invocation was generating")
            guarded_wait(lambda: child.poll() is not None, min(worker_seconds, observer_deadline - time.monotonic()),
                         "ordinary native worker did not finish")
            worker_log.seek(0)
            require(child.returncode == 0 and MARKER in worker_log.read()
                    and relay.output_samples[0] < refused < relay.output_samples[-1]
                    and not relay.unexpected and [kind for kind, _ in relay.requests].count("primary") == 1,
                    "ordinary generation did not continue and finish after the deferral")
            foreground = {"ordinary_model": model, "ordinary_invocation": epoch, "ordinary_lease_attested": True,
                          "native_output_continued_after_deferral": True,
                          "first_output_s": relay.output_samples[0], "observer_deferral_observed_s": refused,
                          "last_output_s": relay.output_samples[-1]}
            (scratch / "foreground-receipt.json").write_text(json.dumps(foreground, indent=2) + "\n")
            guarded_wait(lambda: observation.poll() is not None, observer_deadline - time.monotonic(),
                         "native observation did not finish")
            observer_errors.seek(0)
            require(observation.returncode == 0, "native observation failed: " + observer_errors.read()[-2000:])
            observer_log.seek(0)
            receipt = json.load(observer_log)
            rows = metrics()
            statuses = [row["status"] for row in rows]
            require(len(epochs) == 1 and epochs[0] != epoch and statuses[-1:] == [200] and set(statuses[:-1]) == {503}
                    and rows[-1].get("completion_tokens", 0) > 0 and receipt["native_tool_use_committed"],
                    "expected one physical retry and one native observation")
            wait_for(lambda: lane.reap() or not lane.held, 12, "observer idle TTL did not release its own NPU")
            require(all(hos.lease_status(name) == "free" for name in locks), "NPU or worker lease leaked")
        restored = npu["selection_snapshot"](selector)
        require(restored and restored[:2] == saved[:2], "the original NPU selector bytes or mode changed")
    return {**receipt, **foreground, "observer_model": MODEL, "observer_invocation": epochs[0],
            "observer_statuses": statuses, "ordinary_and_observer_released": True}


def main():
    if sys.argv[1:2] == ["--private-opencode"]:
        return private_opencode(sys.argv[2:])
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("archive", "bun", "node", "opencode"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path, help="new private evidence directory")
    parser.add_argument("--profile", required=True, choices=("light", "balanced", "fast", "quality"))
    args = parser.parse_args()
    if not all(path.is_absolute() and path.is_file() for path in (args.archive, args.bun, args.node, args.opencode)):
        parser.error("provide absolute existing archive and runtime paths")
    if any(shutil.which(command) is None for command in ("bwrap", "socat")):
        parser.error("Bubblewrap and socat are required")

    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, interrupt)
    old_umask = os.umask(0o077)
    try:
        lock = json.loads((REPO / "docs/bench/claude-mem-observer.lock.json").read_text())
        args.output_dir.mkdir(mode=0o700)
        with tempfile.TemporaryDirectory(prefix="hos-physical-observer-ordinary-") as temporary:
            scratch = Path(temporary)
            try:
                result = json.dumps(qualify(args, scratch, lock), indent=2) + "\n"
                (args.output_dir / "verification.json").write_text(result)
                print(result, end="")
            finally:
                for name in PRIVATE_LOGS:
                    source = scratch / name
                    if source.is_file():
                        shutil.copyfile(source, args.output_dir / name)
                logs = list((scratch / "worker-home/.local/state/hos/jobs").glob("*.log"))
                if len(logs) == 1:
                    shutil.copyfile(logs[0], args.output_dir / "ordinary-native.jsonl")
    finally:
        os.umask(old_umask)
        signal.signal(signal.SIGTERM, previous)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, sp.SubprocessError) as error:
        sys.exit(f"physical ordinary worker: {error}")
