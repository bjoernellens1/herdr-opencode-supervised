"""Verify the gateway fixture can scope unit operations with synthetic effects."""

from contextlib import contextmanager
import os
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCOPE = runpy.run_path(str(ROOT / "docs/bench/gufo-gateway-fixture.py"))["GatewayUnit"].__init__.__globals__
LAUNCH = SCOPE["LAUNCH"]
IMAGE = "a" * 64
UNIT = SCOPE["UNIT"]


def stopped(epoch="", status="0"):
    return {"ActiveState": "failed" if status != "0" else "inactive", "InvocationID": epoch,
            "MainPID": "0", "ExecMainCode": "1", "ExecMainStatus": status}


class Effects:
    def __init__(self):
        self.state = stopped()
        self.current = None
        self.owners = []
        self.calls = []
        self.leases = True

    def require_real_leases(self, _purpose):
        if not self.leases:
            raise RuntimeError("real lease proof missing")

    def assert_off(self, _backend):
        if self.state["ActiveState"] not in SCOPE["OFF"] or self.current is not None:
            raise RuntimeError("managed container not released")

    def service(self, *, timeout):
        return self.state.copy()

    def container(self):
        return self.current

    def ctl(self, command, *args, **_options):
        self.calls.append((command, args))
        if command == "show":
            content = self.fixture.dropin.read_text()
            effective = [f"DropInPaths={self.fixture.dropin}", "Restart=no"]
            for key, path in (line.split("=", 1) for line in content.splitlines() if "=" in line):
                if key.startswith("Exec") and path:
                    effective.append(f"{key}=path={path} ;")
            return SimpleNamespace(stdout="\n".join(effective) + "\n")
        if command == "start":
            name, epoch, cid = (("fault", "1" * 32, "b" * 64), ("fresh", "2" * 32, "c" * 64))[len(self.owners)]
            pid = 123 + len(self.owners)
            env = {**os.environ, "INVOCATION_ID": epoch}
            actual = LAUNCH["launch_claim"](self.fixture.root, self.fixture.scope, env, pid)
            assert actual.name == f"{name}-server"
            (self.fixture.root / f"{name}.cid").write_text(cid)
            self.owners.append(epoch)
            self.state.update(ActiveState="active", InvocationID=epoch, MainPID=str(pid))
            label = SCOPE["LABEL"]
            self.current = {"Id": cid, "Image": "sha256:" + IMAGE, "State": {"Running": True},
                            "Config": {"Labels": {f"{label}.phase": name, f"{label}.run": self.fixture.run_id,
                                                  f"{label}.invocation": epoch}}}
        if command in ("stop", "reset-failed"):
            self.state = stopped()
            self.current = None
        return SimpleNamespace(stdout="")


@contextmanager
def controls():
    with TemporaryDirectory() as temporary:
        path = Path(temporary)
        runtime = path / "runtime"
        runtime.mkdir()
        effects = Effects()
        fixture = effects.fixture = SCOPE["GatewayUnit"](path / "private", runtime, effects, IMAGE)
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(runtime)}, clear=True), \
                patch.dict(SCOPE, {"bus_identity": lambda _runtime: ("bus", 7, 9)}), \
                patch.dict(LAUNCH, {"lease_rows": lambda _root: {}, "verify_guard": lambda *_args: None}), \
                patch.dict(LAUNCH["launch_claim"].__globals__, {"verify_guard": lambda *_args: None}):
            yield fixture, effects


def stage(fixture):
    source = (ROOT / "scripts" / "gpu-server").read_text()
    return fixture.stage(source, source, {"GUFO_IMAGE": "private-image", "FIXTURE_SECRET": "not for staging"})


class GufoGatewayFixture(unittest.TestCase):
    def test_leases_are_required_before_any_unit_mutation(self):
        with controls() as (fixture, effects):
            effects.leases = False
            with self.assertRaisesRegex(RuntimeError, "real lease proof"):
                with stage(fixture):
                    self.fail("entered private scope without leases")
            self.assertEqual(effects.calls, [])
            self.assertFalse(fixture.root.exists())

    def test_exact_lane_is_private_and_two_attested_starts_are_fenced(self):
        gateway = runpy.run_path(str(ROOT / "scripts" / "hos-gateway"))
        with controls() as (fixture, effects):
            with stage(fixture):
                lane, handler = fixture.private_lane(gateway)
                self.assertIs(type(lane), gateway["Lane"])
                self.assertEqual(handler.__bases__, (gateway["Handler"],))
                self.assertIs(handler.lane, lane)
                self.assertEqual(lane.hos.STATE, fixture.root / "lane")
                self.assertEqual(lane.hos.METRICS, fixture.root / "metrics.jsonl")
                self.assertNotIn("FIXTURE_SECRET", fixture.profile.read_text())
                fixture.ctl("start", UNIT)
                old = fixture.attest("fault")
                self.assertEqual(old["container_id"], "b" * 64)
                effects.state, effects.current = stopped(old["invocation"], "143"), None
                with self.assertRaisesRegex(RuntimeError, "exit normally with status 75"):
                    fixture.allow_fresh()
                with self.assertRaisesRegex(RuntimeError, "not authorized"):
                    fixture.ctl("start", UNIT)
                effects.state = stopped(old["invocation"], "75")
                fixture.allow_fresh()
                fixture.ctl("start", UNIT)
                new = fixture.attest("fresh")
                self.assertNotEqual(new["invocation"], old["invocation"])
                self.assertNotEqual(new["container_id"], old["container_id"])
                self.assertEqual(effects.owners, [old["invocation"], new["invocation"]])
                with self.assertRaisesRegex(RuntimeError, "both managed launch permits"):
                    LAUNCH["launch_claim"](fixture.root, fixture.scope, {**os.environ, "INVOCATION_ID": "3" * 32}, 200)
            self.assertTrue((fixture.root / "released").is_file())
            self.assertFalse(fixture.dropin.exists())
            self.assertNotIn("HOS_HOST_ENV", os.environ)

    def test_fresh_permission_rejects_an_unreleased_container(self):
        with controls() as (fixture, effects):
            with stage(fixture):
                fixture.ctl("start", UNIT)
                old = fixture.attest("fault")
                effects.state = stopped(old["invocation"], "75")
                with self.assertRaisesRegex(RuntimeError, "container not released"):
                    fixture.allow_fresh()
                self.assertFalse((fixture.root / "fresh.allowed.json").exists())
                effects.current = None

    def test_cleanup_resets_only_the_exact_attested_failure(self):
        for known in (True, False):
            with self.subTest(known=known), controls() as (fixture, effects):
                with stage(fixture):
                    fixture.ctl("start", UNIT)
                    old = fixture.attest("fault")
                    effects.state = stopped(old["invocation"] if known else "", "75")
                    effects.current = None
                proof = LAUNCH["read_receipt"](fixture.root / "failed-state.json")
                self.assertEqual(proof["attested"], old)
                self.assertEqual(proof["same_invocation"], known)
                self.assertEqual(("reset-failed", (UNIT,)) in effects.calls, known)
                self.assertEqual(effects.state["ActiveState"], "inactive" if known else "failed")

    def test_cleanup_refuses_unowned_invocation_and_foreign_container(self):
        for mismatch in ("unit", "container"):
            with self.subTest(mismatch=mismatch), controls() as (fixture, effects):
                with self.assertRaisesRegex(RuntimeError, "not owned|container identity differs"):
                    with stage(fixture):
                        fixture.ctl("start", UNIT)
                        fixture.attest("fault")
                        if mismatch == "unit":
                            effects.state["InvocationID"] = "9" * 32
                        else:
                            effects.current["Config"]["Labels"][SCOPE["LABEL"] + ".run"] = "another-run"
                self.assertNotIn(("stop", (UNIT,)), effects.calls)
                self.assertTrue(fixture.dropin.exists())
                self.assertFalse((fixture.root / "released").exists())

    def test_changed_dropin_or_lost_leases_prevent_further_unit_mutation(self):
        for mismatch in ("dropin", "leases", "launch"):
            with self.subTest(mismatch=mismatch), controls() as (fixture, effects):
                with self.assertRaisesRegex(RuntimeError, "drop-in changed|real lease proof|launch files changed"):
                    with stage(fixture):
                        if mismatch == "dropin":
                            fixture.dropin.write_text("changed")
                        elif mismatch == "leases":
                            effects.leases = False
                        else:
                            (fixture.root / "gufo-gateway-launch.py").write_text("changed")
                        fixture.ctl("start", UNIT)
                self.assertNotIn(("start", (UNIT,)), effects.calls)
                self.assertEqual(effects.calls.count(("daemon-reload", ())), 1)

    def test_service_launcher_verifies_lease_and_profile_before_claiming(self):
        guard = LAUNCH["verify_guard"]
        with controls() as (fixture, effects), stage(fixture):
            scope = {**fixture.scope, "leases": {name: {"fd": index + 10, "id": [1, index]}
                                               for index, name in enumerate(LAUNCH["LEASE_NAMES"])}}
            env = {**os.environ, "INVOCATION_ID": "3" * 32}
            native = guard.__globals__

            def identify(path):
                by_name = {f"{name}.lock": [1, index] for index, name in enumerate(LAUNCH["LEASE_NAMES"])}
                return by_name[path.name] if path.name in by_name else LAUNCH["file_id"](path)

            with patch.dict(LAUNCH["launch_claim"].__globals__, {
                    "verify_guard": guard, "file_id": identify,
                    "fd_matches": lambda _pid, fd, _identity, **_kw: fd != 13}):
                self.assertIs(native, LAUNCH["launch_claim"].__globals__)
                with self.assertRaisesRegex(RuntimeError, "lock changed or closed"):
                    LAUNCH["launch_claim"](fixture.root, scope, env, 200)
                self.assertFalse((fixture.root / "fault.launch.json").exists())
            wrong_env = {**env, "HOS_HOST_ENV": "/outside/profile.env"}
            with self.assertRaisesRegex(RuntimeError, "private Gufo profile changed"):
                LAUNCH["launch_claim"](fixture.root, fixture.scope, wrong_env, 200)
            self.assertFalse((fixture.root / "fault.launch.json").exists())
            self.assertEqual(effects.owners, [])


if __name__ == "__main__":
    unittest.main()
