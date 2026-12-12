import fcntl
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import hos_rocp_session as session


CGROUP = "/user.slice/user-1000.slice/libpod-test.scope"
PID_NAMESPACE = "pid:[4026533007]"
TIME_NAMESPACE = "time:[4026531834]"


class ProcFixture(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name).resolve()
        self.proc = self.root / "proc"
        self.proc.mkdir()

    def process(self, pid, parent, start, nspid, executable, *, group=CGROUP, pid_namespace=PID_NAMESPACE,
                time_namespace=TIME_NAMESPACE, uid=None, state="S"):
        process = self.proc / str(pid)
        process.mkdir(exist_ok=True)
        uid = os.getuid() if uid is None else uid
        fields = [state, str(parent)] + ["0"] * 17 + [str(start)]
        (process / "stat").write_text(f"{pid} (test proc (nested)) {' '.join(fields)}\n")
        (process / "status").write_text(
            f"Name:\ttest\nPid:\t{pid}\nTgid:\t{pid}\nPPid:\t{parent}\n"
            f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\nNSpid:\t{pid}\t{nspid}\n"
        )
        (process / "cgroup").write_text(f"0::{group}\n")
        (process / "ns").mkdir(exist_ok=True)
        for key, value in (("pid", pid_namespace), ("time", time_namespace)):
            path = process / "ns" / key
            path.unlink(missing_ok=True)
            path.symlink_to(value)
        binary = self.root / executable
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.touch()
        binary.chmod(0o755)
        path = process / "exe"
        path.unlink(missing_ok=True)
        path.symlink_to(binary)
        return process


class RocpProcessTests(ProcFixture):
    def setUp(self):
        super().setUp()
        self.anchor = 4100
        self.gufo = 4200
        self.members = {self.anchor: "790", self.gufo: "792"}
        self.process(self.anchor, 33, 790, 1, "run/podman-init")
        self.process(self.gufo, self.anchor, 792, 2, "nix/store/gufo/.gufo-wrapped")

    def attest(self, **overrides):
        fields = dict(anchor_pid=self.anchor, pid_namespace=PID_NAMESPACE, time_namespace=TIME_NAMESPACE,
                      cgroup=CGROUP, proc_root=self.proc)
        fields.update(overrides)
        members = fields.pop("members", self.members)
        return session.attest_rocp_process(members, **fields)

    def test_selects_gufo_namespace_pid_and_verifies_same_receipt(self):
        receipt = self.attest()
        self.assertEqual((receipt.host_pid, receipt.start, receipt.trace_pid), (4200, "792", 2))
        self.assertEqual((receipt.anchor_pid, receipt.anchor_start), (4100, "790"))
        self.assertEqual(self.attest(previous=receipt), receipt)

    def test_rejects_replaced_init_or_engine_executable_with_same_pid_and_start(self):
        receipt = self.attest()
        self.process(self.gufo, self.anchor, 792, 2, "nix/store/replacement/.gufo-wrapped")
        with self.assertRaisesRegex(ValueError, "receipt changed"):
            self.attest(previous=receipt)
        self.process(self.gufo, self.anchor, 792, 2, "nix/store/gufo/.gufo-wrapped")
        self.process(self.anchor, 33, 790, 1, "alternate/podman-init")
        with self.assertRaisesRegex(ValueError, "receipt changed"):
            self.attest(previous=receipt)

    def test_rejects_bad_process_ownership_namespace_and_cgroup(self):
        tests = (
            ({"uid": os.getuid() + 1}, "status ownership"),
            ({"pid_namespace": "pid:[99]"}, "namespace changed"),
            ({"time_namespace": "time:[99]"}, "namespace changed"),
            ({"group": "other"}, "unified cgroup"),
            ({"state": "Z"}, "inactive"),
        )
        for changes, reason in tests:
            self.process(self.gufo, self.anchor, 792, 2, "nix/store/gufo/.gufo-wrapped", **changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, reason):
                self.attest()

    def test_rejects_host_pid_reuse_and_namespace_collisions(self):
        self.process(self.gufo, self.anchor, 3000, 7, "nix/store/gufo/.gufo-wrapped")
        with self.assertRaisesRegex(ValueError, "start time changed"):
            self.attest()
        self.process(self.gufo, self.anchor, 792, 1, "nix/store/gufo/.gufo-wrapped")
        with self.assertRaisesRegex(ValueError, "PID collision"):
            self.attest()

    def test_rejects_wrong_init_ancestry_or_extra_gufo(self):
        self.process(self.anchor, 33, 790, 1, "run/not-podman-init")
        with self.assertRaisesRegex(ValueError, "anchor"):
            self.attest()
        self.process(self.anchor, 33, 790, 1, "run/podman-init")
        self.process(self.gufo, 4000, 792, 2, "nix/store/gufo/.gufo-wrapped")
        with self.assertRaisesRegex(ValueError, "ancestry"):
            self.attest()
        self.process(self.gufo, self.anchor, 792, 2, "nix/store/gufo/.gufo-wrapped")
        self.process(4300, self.anchor, 793, 3, "nix/store/gufo/.gufo-wrapped")
        self.members[4300] = "793"
        with self.assertRaisesRegex(ValueError, "one exact Gufo engine"):
            self.attest()

    def test_rejects_changes_during_snapshot(self):
        contained = session._contained_process

        def mutate_after_read(proc_root, pid, *args):
            entry = contained(proc_root, pid, *args)
            if pid == self.gufo:
                self.process(self.gufo, self.anchor, 792, 3, "nix/store/gufo/.gufo-wrapped")
            return entry

        with patch.object(session, "_contained_process", side_effect=mutate_after_read):
            with self.assertRaisesRegex(ValueError, "during observation"):
                self.attest()


class GuardTests(ProcFixture):
    def setUp(self):
        super().setUp()
        self.trace = self.root / "trace"
        self.trace.mkdir(mode=0o700)
        self.marker = self.trace / ".owner"
        self.marker.touch(0o600)
        self.runtime = self.root / "runtime"
        self.state = self.runtime / "hos"
        self.state.mkdir(mode=0o700, parents=True)
        self.pid = 6100
        self.process_dir = self.process(self.pid, 3, 781, 2, "bin/python")
        (self.process_dir / "fd").mkdir()
        (self.process_dir / "fdinfo").mkdir()
        (self.process_dir / "fd" / "5").symlink_to(self.marker)
        self.guard = f"{self.pid}:781:5"
        self.locks = {}
        for fd, name in enumerate(("gpu.lock", "npu.lock", "experiment-gpu.lock", "experiment-npu.lock"), 10):
            lock = self.state / name
            lock.touch(0o600)
            self.locks[name] = lock
            (self.process_dir / "fd" / str(fd)).symlink_to(lock)
            info = lock.stat()
            line = f"1: FLOCK ADVISORY WRITE -1 {os.major(info.st_dev):x}:{os.minor(info.st_dev):x}:{info.st_ino} 0 EOF"
            (self.process_dir / "fdinfo" / str(fd)).write_text(f"pos:\t0\nlock:\t{line}\n")

    def verify(self, guard=None):
        return session.verify_rocp_guard(guard or self.guard, self.trace, proc_root=self.proc, state_dir=self.state)

    def test_requires_exact_owner_marker_and_four_write_flock_open_descriptions(self):
        self.verify()
        for guard, reason in (("abc:781:5", "receipt"), (f"{self.pid}:782:5", "owner process"),
                              (f"{self.pid}:781:10", "open marker")):
            with self.subTest(guard=guard), self.assertRaisesRegex(ValueError, reason):
                self.verify(guard)
        for token in ("POSIX ADVISORY WRITE", "FLOCK ADVISORY READ", "FLOCK ADVISORY WRITE"):
            info = (self.process_dir / "fdinfo" / "13")
            original = info.read_text()
            invalid = (original.replace("FLOCK ADVISORY WRITE", token)
                       if token != "FLOCK ADVISORY WRITE" else original.replace("0 EOF", "0 1"))
            info.write_text(invalid)
            with self.subTest(token=token), self.assertRaisesRegex(ValueError, "four exclusive"):
                self.verify()
            info.write_text(original)

    def test_rejects_wrong_lock_identity_and_unsafe_layout(self):
        info = self.process_dir / "fdinfo" / "13"
        original = info.read_text()
        ino = self.locks["experiment-npu.lock"].stat().st_ino
        info.write_text(original.replace(f":{ino} 0 EOF", f":{ino + 1} 0 EOF"))
        with self.assertRaisesRegex(ValueError, "four exclusive"):
            self.verify()
        info.write_text(original)
        (self.trace / "output").mkdir()
        with self.assertRaisesRegex(ValueError, "only the host guard marker"):
            self.verify()
        (self.trace / "output").rmdir()
        self.marker.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "Unsafe profiler guard file"):
            self.verify()

    def test_real_kernel_flock_and_guard_cli(self):
        command = [sys.executable, "-B", session.__file__, "check-guard"]
        env = os.environ | {"XDG_RUNTIME_DIR": str(self.runtime)}
        owner_pid = os.getpid()
        owner_stat = Path(f"/proc/{owner_pid}/stat").read_text()
        owner_start = owner_stat.rsplit(")", 1)[1].split()[19]
        with ExitStack() as stack:
            marker = stack.enter_context(self.marker.open("rb"))
            locks = [stack.enter_context(path.open("rb+")) for path in self.locks.values()]
            for lock in locks:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            args = [*command, f"{owner_pid}:{owner_start}:{marker.fileno()}", str(self.trace)]
            verified = subprocess.run(args, env=env, capture_output=True, text=True, timeout=5)
            self.assertEqual(verified.returncode, 0, verified.stderr)
            fcntl.flock(locks[-1], fcntl.LOCK_UN)
            refused = subprocess.run(args, env=env, capture_output=True, text=True, timeout=5)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("four exclusive HOS write FLOCKs", refused.stderr)
