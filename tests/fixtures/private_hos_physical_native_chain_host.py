"""Private host-side service ownership for the two serial accelerator requests."""

from contextlib import closing, contextmanager, ExitStack, suppress
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import subprocess as sp
import sys
import time
import uuid


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
BENCH = ROOT / "docs/bench"
PORTS = {"gpu": 18080, "npu": 18081}
MODELS = {"gpu": "hos-qwen4", "npu": "qwen3.5:4b"}
GPU_IMAGE = "ghcr.io/gufo-org/toolboxes/gufo-runtime@sha256:d7dd91fb093320dd655deaf8bf8a6c58ae38e383aaf5272c774ccf6a6a0a15c3"
GPU_ENGINE = "06aea4c2a05a199eb053e10a14ec6ee4b858673f"
DEVICE = Path("/dev/accel/accel0")
OFF = {"inactive", "failed", "none"}


def require(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def output(*argv, timeout=5):
    return sp.check_output(argv, stdin=sp.DEVNULL, stderr=sp.PIPE, text=True, timeout=timeout).strip()


def no_hip_holder():
    result = sp.run(["/usr/bin/fuser", "/dev/kfd"], capture_output=True, timeout=5)
    require(result.returncode == 1 and not (result.stdout or result.stderr),
            "unable to verify an idle HIP device")


def container_exists(reference):
    status = sp.run(["/usr/bin/podman", "container", "exists", reference],
                    capture_output=True, timeout=5).returncode
    require(status in (0, 1), "cannot verify the private Gufo container state")
    return status == 0


def reap_launcher(process):
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=10)
    except sp.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def file_pin(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        def metadata():
            info = os.fstat(stream.fileno())
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

        before = metadata()
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        require(metadata() == before, "private executable changed while hashing")
    return before, digest


def gufo_service_override(config_root):
    variables = shlex.split(output("/usr/bin/systemctl", "--user", "show", "hos-gpu.service",
                                   "--property=Environment", "--value"))
    selected = [variable.split("=", 1)[1] for variable in variables
                if variable.startswith("CONTAINERS_CONF_OVERRIDE=")]
    if not selected:
        return None
    require(len(selected) == 1, "Gufo service has ambiguous Podman configuration")
    path = Path(selected[0])
    require(path.is_absolute() and path.resolve(strict=True) == path and path.is_relative_to(config_root)
            and path.is_file(), "Gufo service override must be a canonical HOS configuration file")
    info = path.stat()
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
            "Gufo service override must be private and owner-controlled")
    return path, file_pin(path)


def wait_ready(probe, verify, stopped, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not stopped.is_set():
        verify()
        if probe():
            return
        if stopped.wait(.15):
            break
    raise RuntimeError("private accelerator failed to reach readiness within its deadline")


class Host:
    def __init__(self, scratch, profile, flm, stopped, *, verify_experiment=None):
        self.root, self.stopped = scratch, stopped
        self.hos = runpy.run_path(str(SCRIPTS / "hos"))
        self.verify_experiment = verify_experiment or (
            lambda hos: hos["require_exclusive_experiment_fds"]("Native scoped chain")
        )
        self.verify_experiment(self.hos)
        require(not os.environ.get("HOS_HOST_ENV"), "use --gpu-profile with an unmodified host environment")
        self.site = self.hos["host_env"]()
        self.npu_proof = runpy.run_path(str(BENCH / "npu-qualification.py"))
        self.read_xdna = runpy.run_path(str(SCRIPTS / "hos_xdna_activity.py"))["read_xdna_activity"]
        self.selector = self.hos["STATE"] / "npu.env"
        self.original_selector = self.npu_proof["selection_snapshot"](self.selector)
        self.floor = max(16, self.hos["mem_floor_gib"](self.site))
        profile = profile.resolve(strict=True)
        require(profile.is_file() and profile != self.hos["CONFIG"] / "host.env",
                "supply a staged private Q8 profile")
        # Use the launcher's existing trusted host-profile parsing semantics in a clean child.
        self.gpu = json.loads(sp.check_output(
            ["/usr/bin/python3", "-B", "-c",
             "import json,runpy,sys; print(json.dumps(runpy.run_path(sys.argv[1])['host_env']()))",
             str(SCRIPTS / "hos")], env={**os.environ, "HOS_HOST_ENV": str(profile)}, timeout=10,
        ))
        h = self.hos
        require((h["gpu_quantization"](self.gpu), h["gpu_speculative"](self.gpu), h["gpu_context"](self.gpu),
                 h["gpu_sessions"](self.gpu), h["gpu_vision"](self.gpu), h["gpu_cache_ram_gib"](self.gpu),
                 h["gpu_cache_disk_gib"](self.gpu), h["gpu_cache_ram_reserve_gib"](self.gpu))
                == ("q8", "mtp", 262144, 1, False, 0, 0, None) and self.gpu.get("GUFO_IMAGE") == GPU_IMAGE,
                "Q8 needs the pinned 256K one-slot MTP text profile with caches disabled")
        self.gpu["HOS_MEM_FLOOR_GIB"] = str(self.floor)
        if self.site.get("HOS_GPU_FOOTPRINT_GIB"):
            self.gpu["HOS_GPU_FOOTPRINT_GIB"] = self.site["HOS_GPU_FOOTPRINT_GIB"]
        self.model_identity = runpy.run_path(str(BENCH / "gufo-ssd-restart.py"))["model_identity"]
        self.q8_weights = self.model_identity(self.gpu)
        self.gpu_props = runpy.run_path(str(BENCH / "gufo-prefix-budget.py"))["verify_props"]
        image, digest, engine = output("/usr/bin/podman", "image", "inspect", "--format",
                                      '{{.Id}} {{.Digest}} {{index .Labels "org.gufo.engine.revision"}}', GPU_IMAGE).split()
        self.gpu_image_id = image.removeprefix("sha256:")
        require(re.fullmatch(r"[a-f0-9]{64}", self.gpu_image_id)
                and (digest, engine) == (GPU_IMAGE.split("@")[1], GPU_ENGINE), "local Gufo image identity changed")
        self.flm = flm.resolve(strict=True)
        require(self.flm == Path.home() / ".local/lib/fastflowlm-1.0.15/flm"
                and self.flm.is_file() and os.access(self.flm, os.X_OK), "use the pinned private FastFlowLM 1.0.15 binary")
        self.flm_real = self.flm.with_name("flm-real")
        require(self.flm_real.resolve(strict=True) == self.flm_real and self.flm_real.is_file()
                and os.access(self.flm_real, os.X_OK), "FastFlowLM needs its bundled canonical executable")
        self.flm_wrapper_pin = file_pin(self.flm)
        self.flm_real_pin = file_pin(self.flm_real)
        self.gufo_override = gufo_service_override(self.hos["CONFIG"])
        self.check_cold()
        self.gufo_launch = runpy.run_path(str(BENCH / "gufo-stall-replay.py"))["stage_launcher"]
        self.minimum = self.hos["mem_available_gib"]()

    def check_cold(self):
        for lane in PORTS:
            self.hos["assert_off"](lane)
        require(not self.hos["shared_registry"](), "shared registrations remain in the host lane")
        no_hip_holder()
        self.npu_proof["require_npu_no_visible_holders"]()
        require(not self.read_xdna(DEVICE), "existing XDNA contexts prevent independent ownership")
        require(self.npu_proof["selection_snapshot"](self.selector) == self.original_selector,
                "the production NPU selector changed")

    def memory(self):
        require(not self.stopped.is_set(), "the native chain was interrupted")
        available = self.hos["mem_available_gib"]()
        self.minimum = min(self.minimum, available)
        require(available >= self.floor, "host memory crossed the verified floor")

    @contextmanager
    def owned(self, lane):
        self.verify_experiment(self.hos)
        self.check_cold()
        self.memory()
        h = self.hos
        try:
            with ExitStack() as stack:
                with h["start_admission"](stack):
                    h["guard_exclusive_start"](lane)
                    settings = self.gpu if lane == "gpu" else {**self.site, "HOS_MEM_FLOOR_GIB": str(self.floor)}
                    h["check_memory"]("gpu" if lane == "gpu" else "light", settings)
                    model = stack.enter_context(self.gpu_process() if lane == "gpu" else self.npu_process())
                yield model
        finally:
            self.verify_experiment(self.hos)
            self.check_cold()

    def gpu_inspect(self, reference, name, tag):
        require(reference == name or re.fullmatch(r"[a-f0-9]{64}", reference), "private Gufo CID receipt is malformed")
        row, = json.loads(output("/usr/bin/podman", "container", "inspect", reference))
        cid = row.get("Id", "")
        require(re.fullmatch(r"[a-f0-9]{64}", cid) and reference in (cid, name) and row.get("Name") == name
                and row.get("Image", "").removeprefix("sha256:") == self.gpu_image_id
                and (row.get("Config", {}).get("Labels") or {}).get("io.hos.native-chain") == tag,
                "the Gufo CID no longer matches the private launch")
        return cid, row["State"]

    def cleanup_gpu(self, process, name, cid_file, tag):
        cid = None
        joined = False
        try:
            reference = None
            with suppress(FileNotFoundError, UnicodeError):
                reference = cid_file.read_text().strip()
            if not reference or not re.fullmatch(r"[a-f0-9]{64}", reference):
                # Do not resolve the name while the exact launcher can still
                # create or publish the container.
                reap_launcher(process)
                joined = True
                reference = name
            if container_exists(reference):
                cid, state = self.gpu_inspect(reference, name, tag)
                if state.get("Running") is True:
                    output("/usr/bin/podman", "stop", "-t", "8", cid, timeout=14)
        finally:
            if not joined:
                reap_launcher(process)
        if cid is not None and container_exists(cid):
            _, stopped = self.gpu_inspect(cid, name, tag)
            require(stopped.get("Running") is False, "private Gufo is still running after stop")
            output("/usr/bin/podman", "rm", cid, timeout=8)
        require(not container_exists(name), "private Gufo container survived cleanup")

    @contextmanager
    def gpu_process(self):
        nonce = uuid.uuid4().hex[:12]
        name = f"hos-gufo-native-chain-{nonce}"
        cid_file = self.root / "gufo.cid"
        profile = self.root / "q8.env"
        require(self.model_identity(self.gpu) == self.q8_weights, "Q8 shard identity changed before launch")
        keys = ("GUFO_IMAGE", "GUFO_MODEL_DIR", "GUFO_MODEL_REL", "GUFO_SPECULATIVE",
                "HOS_GPU_QUANTIZATION", "HOS_GPU_CONTEXT", "HOS_GPU_SESSIONS", "HOS_GPU_THINK",
                "HOS_GPU_CACHE_RAM_GIB", "HOS_GPU_CACHE_DISK_GIB", "HOS_GPU_VISION", "HOS_GPU_STALL_TIMEOUT_MS",
                "HOS_GPU_FOOTPRINT_GIB", "HOS_MEM_FLOOR_GIB")
        profile.write_text("".join(f"{key}={shlex.quote(self.gpu[key])}\n" for key in keys if key in self.gpu))
        require(not container_exists(name), "private Gufo container name is not free")
        launch = self.root / "gpu-launch"
        launcher = self.gufo_launch((SCRIPTS / "gpu-server").read_text(), name)
        anchor = f"--name {name} --pull=never"
        require(launcher.count(anchor) == 1, "GPU launch receipt insertion did not match exactly once")
        launch.write_text(launcher.replace(anchor, anchor + " " + shlex.join(
            ["--cidfile", str(cid_file), "--label", f"io.hos.native-chain={nonce}"])))
        env = {key: value for key, value in self.hos["local_env"]().items()
               if not key.startswith(("GUFO_", "HOS_GPU_", "CONTAINERS_CONF"))
               and key not in {"CONTAINER_HOST", "CONTAINER_CONNECTION"}}
        env["HOS_HOST_ENV"] = str(profile)
        require(gufo_service_override(self.hos["CONFIG"]) == self.gufo_override,
                "Gufo service override changed before private startup")
        if self.gufo_override is not None:
            env["CONTAINERS_CONF_OVERRIDE"] = str(self.gufo_override[0])
        log_path = self.root / "gufo.log"
        with log_path.open("xb") as log:
            process = sp.Popen(["/usr/bin/bash", str(launch)], env=env, stdin=sp.DEVNULL,
                               stdout=log, stderr=sp.STDOUT, start_new_session=True)
            print("native-chain: private Q8 startup", file=sys.stderr, flush=True)
            try:
                def alive():
                    self.memory()
                    status = process.poll()
                    if status is not None:
                        with log_path.open("rb") as diagnostic:
                            diagnostic.seek(max(0, log_path.stat().st_size - 32768))
                            tail = diagnostic.read(32768)
                        if b"Memory critical error" in tail and b"Reason: Memory in use." in tail:
                            raise RuntimeError(f"owned Gufo exited ({status}) after a HIP memory-in-use fault")
                        raise RuntimeError(f"owned Gufo launcher exited ({status})")

                def identify():
                    alive()
                    reference = cid_file.read_text().strip()
                    require(re.fullmatch(r"[a-f0-9]{64}", reference), "private Gufo CID receipt is malformed")
                    cid, state = self.gpu_inspect(reference, name, nonce)
                    pid = state.get("Pid")
                    require(state.get("Running") is True and type(pid) is int and pid > 1,
                            "private Gufo container is not running")
                    start = self.hos["proc_start"](pid)
                    group = self.hos["overlap_process_group"](pid)
                    allowed = {f"libpod-{cid}.scope", f"libpod-{cid}", f"libpod-payload-{cid}"}
                    require(start is not None and allowed.intersection(Path(group).parts),
                            "Gufo process does not belong to the attested container")
                    value = {"cid": cid, "pid": pid, "start": start, "cgroup": group}
                    if self.gufo_override is not None:
                        value["podman_config_sha256"] = self.gufo_override[1][1]
                    return value

                wait_ready(lambda: cid_file.is_file() and self.hos["gufo_probe"]("/ready")[0] == 200,
                           alive, self.stopped, 135)
                identity = identify()
                address = output("/usr/bin/podman", "port", identity["cid"], "8080/tcp")
                require(address == "127.0.0.1:18080", "Gufo did not publish the exact private host loopback binding")
                self.gpu_props(self.hos, self.gpu["GUFO_MODEL_REL"])

                def verify():
                    require(identify() == identity, "Gufo process identity changed during the approved request")
                    members = self.hos["overlap_scope_pids"](identity["cgroup"], identity["pid"], identity["start"])
                    observed = sp.run(["/usr/bin/fuser", "/dev/kfd"], capture_output=True, timeout=5)
                    holders = observed.stdout.split()
                    require(observed.returncode == 0 and holders and all(pid.isdigit() for pid in holders)
                            and {int(pid) for pid in holders} <= members.keys(),
                            "an unrelated or unverifiable HIP holder appeared during the Q8 request")

                yield identity, verify
            finally:
                self.cleanup_gpu(process, name, cid_file, nonce)

    @contextmanager
    def npu_process(self):
        unit = f"hos-native-chain-npu-{uuid.uuid4().hex[:12]}.service"
        argv = [str(self.flm), "serve", MODELS["npu"], "--host", "127.0.0.1", "--port", "18081",
                "--ctx-len", "32768"]
        expected_argv = [str(self.flm_real), *argv[1:]]
        token = unit.removesuffix(".service")

        def unit_row():
            return dict(row.split("=", 1) for row in output(
                "/usr/bin/systemctl", "--user", "show", unit,
                *[f"--property={key}" for key in ("Description", "ActiveState", "InvocationID", "MainPID", "ControlGroup")],
            ).splitlines() if "=" in row)

        def identify():
            self.memory()
            row = unit_row()
            pid = int(row.get("MainPID") or "0")
            epoch = row.get("InvocationID") or ""
            group = row.get("ControlGroup") or ""
            require(row.get("ActiveState") == "active" and row.get("Description") == token and pid > 1
                    and re.fullmatch(r"[a-f0-9]{32}", epoch) and epoch != "0" * 32 and Path(group).name == unit,
                    "private NPU service identity is unavailable")
            proc = Path("/proc") / str(pid)
            recorded = os.fsdecode((proc / "cmdline").read_bytes()).rstrip("\0").split("\0")
            start = self.hos["proc_start"](pid, live=True)
            require(recorded == expected_argv and (proc / "exe").samefile(self.flm_real) and start
                    and self.hos["overlap_process_group"](pid) == group,
                    "private NPU process changed command, executable or cgroup")
            return {"unit": unit, "invocation": epoch, "pid": pid, "start": start, "cgroup": group,
                    "flm_wrapper_sha256": self.flm_wrapper_pin[1], "flm_sha256": self.flm_real_pin[1]}

        require(unit_row().get("ActiveState") in {"inactive", "none"}, "private NPU unit name is not free")
        require(file_pin(self.flm) == self.flm_wrapper_pin and file_pin(self.flm_real) == self.flm_real_pin,
                "FastFlowLM wrapper or bundled executable changed before the transient launch")
        owned = None
        try:
            output("/usr/bin/systemd-run", "--user", "--collect", "--unit", unit, "--description", token,
                   "--property=Type=exec", "--property=LimitMEMLOCK=infinity", "--property=KillMode=control-group",
                   "--property=RuntimeMaxSec=110", "--property=TimeoutStopSec=15",
                   "/usr/bin/env", "-i", f"HOME={Path.home()}", "PATH=/usr/bin:/bin", "LANG=C.UTF-8",
                   "FLM_DISABLE_UPDATE_CHECK=1", *argv,
                   timeout=15)
            deadline = time.monotonic() + 3
            while owned is None:
                try:
                    owned = identify()
                except (OSError, RuntimeError):
                    if time.monotonic() >= deadline or self.stopped.wait(.05):
                        raise
            print("native-chain: private NPU startup", file=sys.stderr, flush=True)

            def same_process():
                require(identify() == owned, "NPU process identity changed during the approved request")

            def ready():
                with suppress(OSError, ValueError, http.client.HTTPException):
                    with closing(http.client.HTTPConnection("127.0.0.1", 18081, timeout=1)) as conn:
                        conn.request("GET", "/v1/models")
                        with conn.getresponse() as response:
                            if response.status == 200:
                                body = json.loads(response.read(65536))
                                return MODELS["npu"] in [item["id"] for item in body["data"]]
                return False

            wait_ready(ready, same_process, self.stopped, 35)

            def verify():
                same_process()
                listeners = output("/usr/bin/ss", "-H", "-ltnp", "sport = :18081").splitlines()
                require(len(listeners) == 1 and "127.0.0.1:18081" in listeners[0]
                        and re.search(rf"\bpid={owned['pid']},", listeners[0]), "NPU listener is not the owned process")

            def sample():
                started = time.monotonic_ns()
                same_process()
                members = self.hos["overlap_scope_pids"](owned["cgroup"], owned["pid"], owned["start"])
                rows = self.read_xdna(DEVICE)
                require(all(pid in members for pid, _ in rows), "foreign XDNA context appeared during the worker request")
                require(self.hos["overlap_scope_pids"](owned["cgroup"], owned["pid"], owned["start"]) == members,
                        "NPU process membership changed while sampling")
                return started, time.monotonic_ns(), {key: counters[0] for key, counters in rows.items()}

            yield owned, verify, sample
        finally:
            row = unit_row()
            if row.get("ActiveState") not in OFF:
                require(row.get("Description") == token and (owned is None or row.get("InvocationID") == owned["invocation"]),
                        "refusing to stop a changed NPU unit")
                output("/usr/bin/systemctl", "--user", "stop", unit, timeout=20)
            require(unit_row().get("ActiveState") in OFF, "owned NPU service did not stop")
