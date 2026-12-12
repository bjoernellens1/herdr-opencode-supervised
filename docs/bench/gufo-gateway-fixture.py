"""Fixture-only ownership controls for an exact private HOS GPU gateway lane."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import stat
import subprocess
import sys
import uuid


HERE = Path(__file__).resolve().parent
REPLAY = runpy.run_path(str(HERE / "gufo-stall-replay.py"))
LAUNCH = runpy.run_path(str(HERE / "gufo-gateway-launch.py"))
require = LAUNCH["require"]
UNIT = "hos-gpu.service"
CONTAINER = "hos-gufo"
CID = re.compile(r"[0-9a-f]{64}")
LABEL = "io.hos.gateway-test"
OFF = ("inactive", "failed")
PROFILE_KEYS = {
    "GUFO_IMAGE", "GUFO_MODEL_DIR", "GUFO_MODEL_REL", "GUFO_SPECULATIVE",
    "HOS_GPU_CONTEXT", "HOS_GPU_QUANTIZATION", "HOS_GPU_SESSIONS", "HOS_GPU_VISION",
    "HOS_GPU_THINK", "HOS_GPU_MAX_PENDING", "HOS_GPU_STALL_TIMEOUT_MS",
    "HOS_GPU_CACHE_RAM_GIB", "HOS_GPU_CACHE_RAM_RESERVE_GIB", "HOS_GPU_CACHE_DISK_GIB",
    "HOS_GPU_FOOTPRINT_GIB", "HOS_MEM_FLOOR_GIB", "HOS_REPLAY_CACHE",
}


class Systemd:
    """Keep actual systemd and Podman calls separate from the ownership checks."""

    def __init__(self, real_hos):
        self.ctl = real_hos.ctl
        self.assert_off = real_hos.assert_off
        self.service = REPLAY["service"]
        self.require_real_leases = real_hos.require_exclusive_experiment_fds

    def container(self):
        result = subprocess.run(["/usr/bin/podman", "container", "exists", CONTAINER],
                                capture_output=True, timeout=5)
        if result.returncode == 1 and not (result.stdout or result.stderr):
            return None
        require(result.returncode == 0, "could not verify the managed Gufo container state")
        observed = subprocess.check_output(["/usr/bin/podman", "container", "inspect", CONTAINER],
                                           text=True, timeout=5)
        container, = json.loads(observed)
        return container


def bus_identity(runtime):
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    path = runtime / "bus"
    require(address in (None, f"unix:path={path}"), "the fixture needs the existing systemd user bus")
    observed = path.stat(follow_symlinks=False)
    require(stat.S_ISSOCK(observed.st_mode) and observed.st_uid == os.geteuid(),
            "the existing systemd user bus is unverified")
    return address, observed.st_dev, observed.st_ino


def stage_launcher(source, root, phase, run_id):
    staged = REPLAY["stage_launcher"](source, CONTAINER)
    anchor = "--name hos-gufo --pull=never"
    require(staged.count(anchor) == 1, "the Gufo container launcher changed")
    fixed = shlex.join(["--cidfile", str(root / f"{phase}.cid"), "--label", f"{LABEL}.run={run_id}",
                       "--label", f"{LABEL}.phase={phase}"])
    dynamic = f' --label "{LABEL}.invocation=${{INVOCATION_ID:?}}"'
    return staged.replace(anchor, f"{anchor} {fixed}{dynamic}")


class GatewayUnit:
    """Fence exact Lane lifecycle calls to two staged systemd invocations."""

    def __init__(self, root, runtime, effects, image_id):
        self.root, self.runtime, self.effects = root, runtime, effects
        self.image_id = image_id.removeprefix("sha256:")
        require(CID.fullmatch(self.image_id), "the local pinned Gufo image ID is invalid")
        self.run_id = uuid.uuid4().hex[:12]
        self.bus = None
        self.dropin = None
        self.profile = root / "profile.env"
        self.scope = None
        self.verified = {}

    def check_context(self):
        self.effects.require_real_leases("private Gufo gateway recovery fixture")
        require(os.environ.get("XDG_RUNTIME_DIR") == str(self.runtime)
                and bus_identity(self.runtime) == self.bus, "the systemd user runtime or bus changed")

    def check_dropin(self):
        require(self.dropin is not None
                and LAUNCH["file_id"](self.dropin) == self.dropin_id
                and self.dropin.read_text() == self.dropin_content,
                "owned gateway test drop-in changed")

    def staged(self):
        self.check_context()
        self.check_dropin()
        require(LAUNCH["read_receipt"](self.root / "scope.json") == self.scope
                and all(LAUNCH["digest"](self.root / name) == expected
                        for name, expected in self.scope["entrypoint_sha256"].items())
                and LAUNCH["digest"](self.profile) == self.scope["profile_sha256"],
                "the private gateway launch files changed")
        LAUNCH["verify_guard"](self.root, self.scope, os.environ)

    @contextmanager
    def stage(self, source, fault_source, settings):
        self.effects.require_real_leases("private Gufo gateway recovery fixture")
        require(self.root.is_absolute() and REPLAY["PATH"].fullmatch(str(self.root))
                and self.root.parent.resolve(strict=True) == self.root.parent
                and self.runtime.is_absolute() and REPLAY["PATH"].fullmatch(str(self.runtime))
                and self.runtime.resolve(strict=True) == self.runtime
                and os.environ.get("XDG_RUNTIME_DIR") == str(self.runtime),
                "use an absolute private fixture path in the existing user runtime")
        require(os.environ.get("HOS_HOST_ENV") is None, "start from the installed HOS profile")
        self.bus = bus_identity(self.runtime)
        leases = LAUNCH["lease_rows"](self.runtime / "hos")
        for backend in ("gpu", "npu"):
            self.effects.assert_off(backend)
        self.initial_state = self.effects.service(timeout=5)["ActiveState"]
        require(self.initial_state in OFF, "the GPU unit changed before fixture staging")
        self.root.mkdir(mode=0o700)
        with (self.root / "runner.guard").open("x") as guard:
            snapshot = {key: value for key, value in settings.items() if key in PROFILE_KEYS}
            self.profile.write_text("".join(f"{key}={shlex.quote(value)}\n" for key, value in snapshot.items()))
            private = self.root / "gufo-gateway-launch.py"
            private.write_bytes((HERE / private.name).read_bytes())
            entrypoint = self.root / "launch"
            entrypoint.write_text("#!/bin/sh\nexec " + shlex.join([sys.executable, "-I", "-B", str(private), str(self.root)]) + "\n")
            entrypoint.chmod(0o700)
            self.scope = {"owner_pid": os.getpid(), "guard_fd": guard.fileno(), "leases": leases,
                          "runtime": str(self.runtime), "run": self.run_id,
                          "entrypoint_sha256": {file.name: LAUNCH["digest"](file) for file in (private, entrypoint)},
                          "profile_sha256": LAUNCH["digest"](self.profile), "launcher_sha256": {}}
            for phase, script in (("fault", fault_source), ("fresh", source)):
                path = self.root / f"{phase}-server"
                path.write_text(stage_launcher(script, self.root, phase, self.run_id))
                path.chmod(0o700)
                self.scope["launcher_sha256"][phase] = LAUNCH["digest"](path)
            LAUNCH["write_receipt"](self.root / "scope.json", self.scope)
            owner_guard = f"/usr/bin/test /proc/{os.getpid()}/fd/{guard.fileno()} -ef {guard.name}"
            folder = self.runtime / "systemd/user/hos-gpu.service.d"
            folder.mkdir(parents=True, exist_ok=True)
            require(folder.resolve(strict=True) == folder, "the systemd drop-in directory is a link")
            dropin = folder / f"99-hos-gateway-test-{self.run_id}.conf"
            self.dropin_content = REPLAY["dropin_content"](entrypoint, self.profile, CONTAINER, owner_guard)
            self.dropin_content += f"Environment=XDG_RUNTIME_DIR={self.runtime}\n"
            with dropin.open("x") as stream:
                stream.write(self.dropin_content)
            self.dropin, self.dropin_id = dropin, LAUNCH["file_id"](dropin)
            os.environ["HOS_HOST_ENV"] = str(self.profile)
            try:
                self.staged()
                self.effects.ctl("daemon-reload")
                effective = self.effects.ctl("show", UNIT,
                                             "--property=ExecStart,ExecStop,ExecStopPost,ExecCondition,Restart,DropInPaths").stdout
                require(all(part in effective for part in (str(dropin), f"path={entrypoint} ;", "Restart=no\n",
                        f"{owner_guard} ;", f"stop -t 15 {CONTAINER} ;", f"rm -f {CONTAINER} ;")),
                        "systemd did not select the owned guarded gateway fixture")
                yield self
            finally:
                try:
                    self.close()
                finally:
                    os.environ.pop("HOS_HOST_ENV", None)

    def launch(self, phase):
        row = LAUNCH["read_receipt"](self.root / f"{phase}.launch.json")
        if row is not None:
            require(row["phase"] == phase and row["run"] == self.run_id and
                    LAUNCH["INVOCATION"].fullmatch(row["invocation"]) and row["invocation"] != "0" * 32
                    and type(row["pid"]) is int and row["pid"] > 1, "managed launch receipt is invalid")
        return row

    def verify_running(self, phase, *, must_exist=True):
        self.staged()
        row = self.launch(phase)
        state = self.effects.service(timeout=5)
        require(row is not None and state["ActiveState"] in ("active", "activating", "deactivating")
                and state["InvocationID"] == row["invocation"] and int(state["MainPID"]) == row["pid"],
                "the active systemd invocation is not owned by this gateway fixture")
        container = self.effects.container()
        if container is None and not must_exist:
            return row
        require(container is not None, "the managed Gufo container was not observed")
        path = self.root / f"{phase}.cid"
        LAUNCH["file_id"](path)
        cid = path.read_text().strip()
        labels = container["Config"]["Labels"]
        require(CID.fullmatch(cid) and container["Id"] == cid
                and container["Image"].removeprefix("sha256:") == self.image_id
                and labels.get(f"{LABEL}.run") == self.run_id and labels.get(f"{LABEL}.phase") == phase
                and labels.get(f"{LABEL}.invocation") == row["invocation"], "managed Gufo container identity differs")
        if must_exist:
            require(container["State"]["Running"] is True, "the managed Gufo container is not running")
        return {**row, "container_id": cid, "image_id": self.image_id}

    def attest(self, phase):
        receipt = self.verify_running(phase)
        require(phase not in self.verified and all(row["invocation"] != receipt["invocation"]
                and row["container_id"] != receipt["container_id"] for row in self.verified.values()),
                "a managed systemd invocation or container identity was reused")
        self.verified[phase] = receipt
        LAUNCH["write_receipt"](self.root / f"{phase}.verified.json", receipt)
        return receipt

    def allow_fresh(self):
        self.staged()
        old = self.verified.get("fault")
        state = self.effects.service(timeout=5)
        require(old is not None and state["ActiveState"] == "failed"
                and state["InvocationID"] in (old["invocation"], "", "0" * 32)
                and (state["ExecMainCode"], state["ExecMainStatus"], state["MainPID"]) == ("1", "75", "0"),
                "replacement requires the attested original invocation to exit normally with status 75")
        self.effects.assert_off("gpu")
        LAUNCH["write_receipt"](self.root / "fresh.allowed.json", {"prior_invocation": old["invocation"]})

    def ctl(self, command, *args, **options):
        if command == "show":
            return self.effects.ctl(command, *args, **options)
        require(command in ("start", "stop") and args == (UNIT,), "unsupported gateway fixture unit operation")
        self.staged()
        if command == "start":
            self.effects.assert_off("gpu")
            require(self.launch("fresh") is None, "the two Gufo gateway starts were exhausted")
            old = self.launch("fault")
            if old is not None:
                require(LAUNCH["read_receipt"](self.root / "fresh.allowed.json") ==
                        {"prior_invocation": old["invocation"]}, "fresh Gufo start is not authorized")
        else:
            state = self.effects.service(timeout=5)
            if state["ActiveState"] not in OFF:
                phase = "fresh" if self.launch("fresh") is not None else "fault"
                self.verify_running(phase, must_exist=False)
            else:
                self.effects.assert_off("gpu")
                return subprocess.CompletedProcess([command, *args], 0, stdout="", stderr="")
        return self.effects.ctl(command, *args, **options)

    def private_lane(self, gateway):
        self.staged()
        hos = gateway["load_hos"]()
        require(hos.STATE == self.runtime / "hos", "the gateway's original runtime differs from the leased state")
        hos.STATE = self.root / "lane"
        hos.METRICS = self.root / "metrics.jsonl"
        hos.ctl = self.ctl
        lane = gateway["Lane"](hos, "gpu", ttl=600)
        handler = type("PrivateGpuGateway", (gateway["Handler"],),
                       {"lane": lane, "watchdog_config": {"first_output": 150, "idle_output": 150, "total": 180}})
        return lane, handler

    def close(self):
        self.staged()
        state = self.effects.service(timeout=5)
        if state["ActiveState"] not in OFF:
            self.ctl("stop", UNIT)
        self.effects.assert_off("gpu")
        failed = self.effects.service(timeout=5)
        if failed["ActiveState"] == "failed":
            phase = "fresh" if self.launch("fresh") is not None else "fault"
            witness = self.verified.get(phase)
            exact = witness is not None and failed["InvocationID"] == witness["invocation"]
            reset = exact and self.initial_state == "inactive"
            LAUNCH["write_receipt"](self.root / "failed-state.json", {
                "initial_state": self.initial_state, "observed": failed, "attested": witness,
                "same_invocation": exact, "reset_authorized": reset,
            })
            if reset:
                # The experiment leases still fence all ordinary GPU starters.
                self.staged()
                require(self.effects.service(timeout=5) == failed, "failed invocation changed before reset")
                self.effects.ctl("reset-failed", UNIT)
                require(self.effects.service(timeout=5)["ActiveState"] == "inactive",
                        "the attested failed invocation did not reset to the original inactive state")
        self.check_dropin()
        self.dropin.unlink()
        self.effects.ctl("daemon-reload")
        (self.root / "released").touch(exist_ok=False)
