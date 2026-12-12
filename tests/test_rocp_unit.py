from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace
import unittest


UNIT = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/hos_rocp_unit.py"))
PROFILER = UNIT["profiler_unit"]
GUARD = "910:811:17"


class UnitHarness:
    def __init__(self, base):
        self.runtime = base / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.trace = base / "trace"
        self.trace.mkdir(mode=0o700)
        self.marker = self.trace / ".owner"
        self.marker.touch(mode=0o600)
        self.launcher = base / "gpu-server"
        self.launcher.touch(mode=0o700)
        self.dropin = self.runtime / "systemd/user/hos-gpu.service.d/99-hos-overlap-profiler.conf"
        self.calls = []
        self.state = "inactive"
        self.bad_settings = {}
        self.fail_reload_once = False
        self.backend_checks = []
        self.container_exists = False

    def ctl(self, *args):
        self.calls.append(args)
        if args == ("daemon-reload",):
            if self.fail_reload_once:
                self.fail_reload_once = False
                raise RuntimeError("injected manager failure")
            return SimpleNamespace(stdout="")
        if args[0:3] != ("show", "hos-gpu.service", "--all"):
            raise AssertionError(f"unpermitted command {args}")
        record = {"Id": "hos-gpu.service", "LoadState": "loaded", "ActiveState": self.state,
                  "NeedDaemonReload": "no", "Restart": "no"}
        if self.dropin.is_file():
            launch = f"{self.launcher} --overlap-profiler {self.trace} {GUARD}"
            condition = f"/usr/bin/test /proc/910/fd/17 -ef {self.marker}"
            record.update({
                "DropInPaths": f"/site/10-gufo.conf {self.dropin}",
                "ExecStart": self._execution(launch),
                "ExecCondition": self._execution("/usr/bin/true") + " ; " + self._execution(condition),
                "SuccessExitStatus": "143",
            })
            record.update(self.bad_settings)
        return SimpleNamespace(stdout="".join(f"{key}={value}\n" for key, value in record.items()))

    @staticmethod
    def _execution(command):
        path = command.split(" ", 1)[0]
        return f"{{ path={path} ; argv[]={command} ; ignore_errors=no ; status=0/0 }}"

    def assert_off(self, backend):
        self.backend_checks.append(backend)
        if self.state not in {"inactive", "failed"}:
            raise RuntimeError("worker active")
        if self.container_exists:
            raise RuntimeError("container absence unverified")

    def scope(self):
        return PROFILER(self.trace, GUARD, ctl=self.ctl, assert_off=self.assert_off,
                        runtime_dir=self.runtime, launcher=self.launcher)


class ProfilerUnitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.harness = UnitHarness(Path(temp.name))

    def test_publishes_and_removes_only_the_guarded_dropin(self):
        service = self.harness
        service.dropin.parent.mkdir(parents=True)
        other = service.dropin.with_name("10-existing.conf")
        other.write_text("[Service]\nEnvironment=SITE_SETTING=1\n")

        with service.scope() as path:
            self.assertEqual(path, service.dropin)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertIn(f"ExecStart={service.launcher} --overlap-profiler {service.trace} {GUARD}\n",
                          path.read_text())
            self.assertIn(f"ExecCondition=/usr/bin/test /proc/910/fd/17 -ef {service.marker}\n", path.read_text())
            self.assertIn("ExecStop=\nExecStopPost=\nRestart=no\nSuccessExitStatus=\nSuccessExitStatus=143\n",
                          path.read_text())

        self.assertFalse(service.dropin.exists())
        self.assertEqual(list(service.dropin.parent.iterdir()), [other])
        self.assertEqual(other.read_text(), "[Service]\nEnvironment=SITE_SETTING=1\n")
        self.assertEqual(service.calls.count(("daemon-reload",)), 2)
        self.assertEqual(service.backend_checks, ["gpu"] * 3)
        self.assertTrue(all(call[0] in {"show", "daemon-reload"} for call in service.calls))

    def test_rolls_back_if_stop_commands_or_effective_settings_survive(self):
        service = self.harness
        for field, value in (("ExecStop", service._execution("/usr/bin/podman stop hos-gufo")),
                             ("ExecStopPost", service._execution("/usr/bin/podman rm -f hos-gufo")),
                             ("Restart", "always"), ("SuccessExitStatus", "143 1"),
                             ("ExecStart", service._execution("/usr/bin/true")),
                             ("ExecCondition", service._execution("/usr/bin/true")),
                             ("NeedDaemonReload", "yes"), ("DropInPaths", "/site/10-gufo.conf")):
            with self.subTest(field=field):
                service.bad_settings = {field: value}
                with self.assertRaisesRegex(RuntimeError, "effective"):
                    with service.scope():
                        self.fail("unsafe settings must prevent invocation")
                self.assertEqual(list(service.dropin.parent.iterdir()), [])

    def test_rolls_back_if_manager_reload_fails(self):
        service = self.harness
        service.fail_reload_once = True
        with self.assertRaisesRegex(RuntimeError, "injected manager failure"):
            with service.scope():
                self.fail("publication failed")
        self.assertFalse(service.dropin.exists())
        self.assertEqual(service.calls.count(("daemon-reload",)), 2)

    def test_preserves_body_error_and_removes_idle_dropin(self):
        service = self.harness
        with self.assertRaisesRegex(ValueError, "body failed"):
            with service.scope():
                service.state = "failed"
                raise ValueError("body failed")
        self.assertFalse(service.dropin.exists())

    def test_leaves_the_override_if_gpu_is_active_or_absence_is_unverified(self):
        service = self.harness
        for state in ("active", "deactivating", "unknown"):
            with self.subTest(state=state):
                with self.assertRaisesRegex(RuntimeError, "stopped managed GPU unit"):
                    with service.scope():
                        service.state = state
                self.assertTrue(service.dropin.is_file())
                service.dropin.unlink()
                service.state = "inactive"

        with self.assertRaisesRegex(RuntimeError, "container absence unverified"):
            with service.scope():
                service.container_exists = True
        self.assertTrue(service.dropin.is_file())

    def test_leaves_a_concurrently_replaced_or_changed_dropin(self):
        service = self.harness
        for replace in (False, True):
            with self.subTest(replace=replace):
                with self.assertRaisesRegex(RuntimeError, "ownership"):
                    with service.scope():
                        replacement = b"[Service]\nRestart=always\n"
                        if replace:
                            stage = service.dropin.with_name("new")
                            stage.write_bytes(replacement)
                            stage.replace(service.dropin)
                        else:
                            service.dropin.write_bytes(replacement)
                self.assertEqual(service.dropin.read_bytes(), replacement)
                service.dropin.unlink()

    def test_refuses_a_preexisting_path_without_overwriting(self):
        service = self.harness
        service.dropin.parent.mkdir(parents=True)
        service.dropin.write_text("existing owner")
        with self.assertRaises(FileExistsError):
            with service.scope():
                self.fail("unowned override conflict")
        self.assertEqual(service.dropin.read_text(), "existing owner")
        self.assertEqual(list(service.dropin.parent.iterdir()), [service.dropin])
        self.assertNotIn(("daemon-reload",), service.calls)

    def test_refuses_a_linked_dropin_directory(self):
        service = self.harness
        other = service.runtime.parent / "other"
        other.mkdir()
        service.dropin.parent.parent.mkdir(parents=True)
        service.dropin.parent.symlink_to(other, target_is_directory=True)
        with self.assertRaises(OSError):
            with service.scope():
                self.fail("linked drop-in directory")
        self.assertEqual(list(other.iterdir()), [])
