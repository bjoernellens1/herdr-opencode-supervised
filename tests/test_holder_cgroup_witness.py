"""Offline controls for the private holder-loss cgroup witness."""

from dataclasses import replace
from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


WITNESS = runpy.run_path(str(Path(__file__).with_name("fixtures") / "private_hos_holder_cgroup.py"))
UNIT = "hos-holder-witness-" + "a" * 32 + ".scope"
INVOCATION = "b" * 32
GROUP = "/user.slice/user-1000.slice/user@1000.service/app.slice/" + UNIT
ACTIVE = {"Id": UNIT, "LoadState": "loaded", "ActiveState": "active", "Transient": "yes",
          "ControlGroup": GROUP, "InvocationID": INVOCATION, "Delegate": "no", "KillMode": "control-group"}


class HolderCgroupWitness(unittest.TestCase):
    def test_only_unique_kernel_population_zero_permits_release(self):
        WITNESS["require_empty"]("populated 0\nfrozen 0\n")
        with self.assertRaises(WITNESS["ScopePopulated"]):
            WITNESS["require_empty"]("populated 1\nfrozen 0\n")
        for malformed in ("", "populated 0\npopulated 1\n", "populated 2", "populated 0 extra"):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                WITNESS["require_empty"](malformed)

    def test_scope_identity_must_be_exact_non_delegated_and_control_group_stopped(self):
        self.assertEqual(WITNESS["scope_path"](ACTIVE, UNIT), Path("/sys/fs/cgroup") / GROUP.lstrip("/"))
        for changed in ({"Id": "another.scope"}, {"Delegate": "yes"}, {"Transient": "no"}, {"KillMode": "process"},
                        {"InvocationID": "0" * 32}, {"ControlGroup": "/" + GROUP},
                        {"ControlGroup": "/unrelated.scope"}, {"ControlGroup": "/../" + UNIT}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                WITNESS["scope_path"]({**ACTIVE, **changed}, UNIT)

    def test_changed_anchor_never_dispatches_stop(self):
        anchor = WITNESS["Scope"](UNIT, INVOCATION, GROUP, 1, 123, "boot")
        controller = Mock()
        stop = WITNESS["stop_exact"]
        with patch.dict(stop.__globals__, control=controller):
            for changed in (replace(anchor, invocation="c" * 32), replace(anchor, inode=456), replace(anchor, boot_id="later")):
                with self.subTest(changed=changed), patch.object(WITNESS["Scope"], "from_active", return_value=changed):
                    with self.assertRaisesRegex(ValueError, "replaced scope"):
                        stop({}, anchor)
            controller.assert_not_called()
            with patch.object(WITNESS["Scope"], "from_active", return_value=anchor):
                stop({}, anchor)
            controller.assert_called_once_with({}, "stop", "--job-mode=fail", "--", UNIT)
