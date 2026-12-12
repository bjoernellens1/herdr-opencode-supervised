import runpy
import unittest
from pathlib import Path
from unittest.mock import Mock


RUNNER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "docs/bench/gufo-gateway-pi-recovery.py"))
NativeBackend = RUNNER["NativeBackend"]


class NativeStopTests(unittest.TestCase):
    def setUp(self):
        self.unit = Mock()
        hooks = {"STALL": {}, "SCOPE": {"OFF": ("inactive", "failed"), "UNIT": "hos-gpu.service"}}
        self.backend = NativeBackend(hooks, self.unit, Mock(), None, 16)
        self.backend.off = Mock(return_value={"off": True})
        self.backend.identity = Mock(return_value={"unit": ["owned-invocation", 81, "start", "/owned"],
                                                   "gufo": ["owned-container", 91, "start", "/owned-container"]})

    def state(self, name="active", invocation="owned-invocation", pid="81"):
        self.unit.effects.service.return_value = {"ActiveState": name, "InvocationID": invocation, "MainPID": pid}

    def test_exact_native_scope_and_container_are_checked_before_stop(self):
        self.state()
        self.backend.identity.side_effect = lambda: {
            "unit": ["owned-invocation", 81, "start", "/owned"], "gufo": ["owned-container", 91, "start", "/owned-container"],
        } if not self.unit.ctl.called else self.fail("unit stopped before exact owner check")
        self.assertEqual(self.backend.transition("/fixture/stop"), {"off": True})
        self.unit.staged.assert_called_once_with()
        self.backend.identity.assert_called_once_with()
        self.unit.ctl.assert_called_once_with("stop", "hos-gpu.service")
        self.backend.off.assert_called_once_with()

    def test_foreign_invocation_pid_and_container_are_refused(self):
        for invocation, pid in (("foreign", "81"), ("owned-invocation", "99")):
            with self.subTest(invocation=invocation, pid=pid):
                self.state(invocation=invocation, pid=pid)
                with self.assertRaisesRegex(RuntimeError, "owner changed"):
                    self.backend.transition("/fixture/stop")
        self.state()
        self.backend.identity.side_effect = RuntimeError("container changed")
        with self.assertRaisesRegex(RuntimeError, "container changed"):
            self.backend.transition("/fixture/stop")
        self.unit.ctl.assert_not_called()
        self.backend.off.assert_not_called()

    def test_already_off_only_checks_cleanup(self):
        for state in ("inactive", "failed"):
            with self.subTest(state=state):
                self.state(name=state)
                self.assertEqual(self.backend.transition("/fixture/stop"), {"off": True})
        self.backend.identity.assert_not_called()
        self.unit.ctl.assert_not_called()

    def test_replacement_refuses_without_verified_native_failure(self):
        self.backend.owners = [{"unit": ["owned-invocation"]}]
        self.backend.requests = [{}, {}]
        self.backend.guard = Mock()
        with self.assertRaisesRegex(RuntimeError, "drained native scheduler failure"):
            self.backend.transition("/fixture/start")
        self.unit.ctl.assert_not_called()

    def test_model_inventory_is_available_only_for_the_attested_profile(self):
        self.assertEqual(self.backend.control("/v1/models"), {"data": [{"id": RUNNER["MODEL"]}]})
        self.backend.identity.assert_called_once_with(profile=True)
        self.backend.identity.side_effect = RuntimeError("model profile changed")
        with self.assertRaisesRegex(RuntimeError, "model profile changed"):
            self.backend.control("/v1/models")
