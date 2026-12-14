"""CPU checks for the managed Q4 sharing acceptance driver."""
import importlib.util
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from test_shared_gateway_lifecycle import running_server


path = Path(__file__).resolve().parents[1] / "docs/bench/gufo-managed-q4-sharing.py"
spec = importlib.util.spec_from_file_location("q4_sharing_probe", path)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def snapshot(active=0, pending=0, processing=0, memory=80):
    return {"active": active, "pending": pending, "processing": processing, "memory": memory}


class ScriptedQueue(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        marker = data["messages"][0]["content"].splitlines()[0].split()[-1].removesuffix(".")
        role = marker.split("-")[2]
        state = self.server.state
        with state.lock:
            state.receipts.append(role)
            if role == "OVERFLOW":
                assert state.active == 2 and state.pending == 1 and state.task_id == 17
                body = b'{"error":{"message":"queue full"}}'
                self.send_response(429)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            state.active += 1
            if role == "HOLDER":
                state.task_id = 17
            elif role == "WAITER":
                state.pending = 1

        if role == "WAITER":
            try:
                self.connection.settimeout(2)
                self.connection.recv(1, socket.MSG_PEEK)
            except ConnectionResetError:
                with state.lock:
                    state.reset = True
                    state.active -= 1
                    state.pending = 0
                    if state.swap_task:
                        state.task_id = 18  # An idle gauge alone cannot distinguish removal from admission.
            except TimeoutError:
                pass
            return

        if role == "REPLACEMENT":
            state.release_holder.set()
            state.holder_done.wait(1)
        else:
            state.release_holder.wait(1)
        with state.lock:
            state.active -= 1
            if role == "HOLDER":
                state.task_id = None
                state.holder_done.set()
        body = json.dumps({"choices": [{"message": {"content": marker}, "finish_reason": "stop"}],
                           "usage": {"prompt_tokens": 30_000 if role == "HOLDER" else 25}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ManagedQ4SharingProbeTest(unittest.TestCase):
    def test_pair_requires_native_serialization_and_drains(self):
        both = threading.Event()
        release = threading.Event()
        terminals = []
        serial = threading.Lock()
        calls = 0

        def submit(marker):
            with serial:
                terminals.append(marker)
                if len(terminals) == 2:
                    both.set()
            self.assertTrue(release.wait(2))
            return {"marker": marker}

        def sample():
            nonlocal calls
            calls += 1
            if calls == 1:
                return snapshot()
            if calls == 2:
                self.assertTrue(both.wait(2))
                release.set()
                return snapshot(active=2, pending=1, processing=1, memory=77)
            return snapshot()

        result = probe.measure_pair(sample, submit, "SYNTHETIC")
        self.assertEqual(sorted(terminals), ["HOS-Q4-OWNER-SYNTHETIC", "HOS-Q4-WORKER-SYNTHETIC"])
        self.assertEqual(result["minimum_available_gib"], 77)
        self.assertTrue(result["shared_queue_observed"])

    def test_fast_success_without_observed_overlap_stays_unqualified(self):
        with self.assertRaisesRegex(RuntimeError, "did not observe two gateway requests"):
            probe.measure_pair(snapshot, lambda marker: {"marker": marker}, "SYNTHETIC")

    def test_pending_cancel_requires_reset_and_the_same_active_native_task(self):
        for swap_task, verify_overflow in ((False, False), (True, False), (False, True)):
            with self.subTest(swap_task=swap_task, verify_overflow=verify_overflow), running_server(ScriptedQueue) as server:
                state = server.state = SimpleNamespace(lock=threading.Lock(), release_holder=threading.Event(),
                                                       holder_done=threading.Event(),
                                                       active=0, pending=0, task_id=None, receipts=[], reset=False,
                                                       swap_task=swap_task)

                def sample():
                    with state.lock:
                        return {**snapshot(state.active, state.pending, int(state.task_id is not None)),
                                "task_id": state.task_id}

                def exercise():
                    return probe.measure_pending_cancel(sample, server.server_port, "SYNTHETIC", transition_timeout=0.8,
                                                        verify_overflow=verify_overflow)

                if swap_task:
                    with self.assertRaisesRegex(RuntimeError, "active native task changed"):
                        exercise()
                    self.assertEqual(state.receipts, ["HOLDER", "WAITER"])
                else:
                    result = exercise()
                    cancel = result["native_pending_cancellation"]
                    self.assertEqual((cancel["task_id"], cancel["pending_before"], cancel["pending_after"]), (17, 1, 0))
                    self.assertTrue(cancel["holder_processing"])
                    expected = ["HOLDER", "WAITER"] + (["OVERFLOW"] if verify_overflow else []) + ["REPLACEMENT"]
                    self.assertEqual(state.receipts, expected)
                    self.assertEqual(result.get("native_queue_overflow_status"), 429 if verify_overflow else None)
                    self.assertEqual(set(result["results"]), {"holder", "replacement"})
                self.assertTrue(state.reset, "native fixture did not receive a TCP reset")

    def test_mismatched_response_fails_marker_or_stop_gate(self):
        response = {"choices": [{"message": {"content": "HOS-Q4-WORKER-SYNTHETIC"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 1220}}
        with patch.object(probe, "request", return_value=json.dumps(response).encode()) as mocked:
            self.assertEqual(probe.marker_request(18090, "HOS-Q4-WORKER-SYNTHETIC")["prompt_tokens"], 1220)
            self.assertIn("WORKER archive", mocked.call_args.kwargs["payload"]["messages"][0]["content"])
            with self.assertRaisesRegex(RuntimeError, "exact distinct marker"):
                probe.marker_request(18090, "HOS-Q4-OWNER-SYNTHETIC")
            response["choices"][0]["finish_reason"] = "length"
            mocked.return_value = json.dumps(response).encode()
            with self.assertRaisesRegex(RuntimeError, "exact distinct marker"):
                probe.marker_request(18090, "HOS-Q4-WORKER-SYNTHETIC")

    def test_gateway_status_requires_exact_counter_and_no_external_owner(self):
        row = {"backend": "gpu", "held": True, "active": 2, "passthrough_active": 0}
        self.assertEqual(probe.checked_status(json.dumps(row)), row)
        for replacement in ({"backend": "npu"}, {"active": False}, {"passthrough_active": 1}, {"held": 1}):
            with self.subTest(replacement=replacement), self.assertRaises(RuntimeError):
                probe.checked_status(json.dumps({**row, **replacement}))

    def test_release_checks_normal_unload_and_fails_closed_on_new_owner(self):
        assertion = Mock()
        probe.release(lambda: {"held": False, "active": 0}, lambda: ("inactive", None),
                      assertion, lambda: ("gateway", 42), ("gateway", 42), "gpu-epoch", 1)
        assertion.assert_called_once_with()
        assertion.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "invocation.*changed"):
            probe.release(lambda: {"held": True, "active": 0}, lambda: ("active", "other"),
                          assertion, lambda: ("gateway", 42), ("gateway", 42), "gpu-epoch", 1)
        assertion.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "finished in failed state"):
            probe.release(lambda: {"held": False, "active": 0}, lambda: ("failed", "gpu-epoch"),
                          assertion, lambda: ("gateway", 42), ("gateway", 42), "gpu-epoch", 1)

    def test_healthy_pi_cleanup_stays_until_unload_but_rejects_late_competing_work(self):
        gateway, invocation = ("gateway", 42), "gpu-epoch"
        cases = ((0, [True] * 5, True), (1, [True] * 5, False),
                 (0, [False, True, True, True, True], False), (0, [True, False, True, True, True], False),
                 (0, [True, True, True, True, False], False))
        for active, observations, valid in cases:
            with self.subTest(active=active, observations=observations), patch.object(probe.time, "sleep"):
                sample = Mock(side_effect=[{"held": True, "active": active}, {"held": False, "active": 0}])
                state = Mock(side_effect=[("active", invocation), ("inactive", None)])
                assertion = Mock()
                idle = Mock(side_effect=observations)
                if valid:
                    probe.release(sample, state, assertion, lambda: gateway, gateway, invocation, 1, idle_check=idle)
                else:
                    with self.assertRaisesRegex(RuntimeError, "competing traffic, registration or reservation"):
                        probe.release(sample, state, assertion, lambda: gateway, gateway, invocation, 1, idle_check=idle)
                self.assertEqual(sample.call_count, 2)
                assertion.assert_called_once_with()

    def test_wrong_profile_fails_before_network_or_lease(self):
        marker = "HOS_MANAGED_GATEWAY_EXPERIMENT_FD"
        fake = {"MANAGED_GATEWAY_EXPERIMENT_FD": marker, "host_env": lambda: {},
                "gpu_quantization": lambda _: "q8", "gpu_context": lambda _: 131072,
                "gpu_sessions": lambda _: 1, "gpu_speculative": lambda _: "mtp", "gpu_vision": lambda _: False,
                "acquire": Mock(), "require_managed_gateway_experiment_fd": Mock()}
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            profile = home / ".config/hos/host.env"
            profile.parent.mkdir(parents=True)
            profile.write_text("synthetic\n")
            gpu = "Environment=\nPassEnvironment=\nUnsetEnvironment=\n"
            gateway = f"EnvironmentFiles={profile} (ignore_errors=yes)\n"

            def ctl(command, unit=None, *options):
                if command == "show-environment":
                    return SimpleNamespace(stdout=f"HOME={home}\n")
                if unit == "hos-gpu.service":
                    return SimpleNamespace(stdout=gpu)
                return SimpleNamespace(stdout=f"{gateway}ActiveState=active\nInvocationID={'a' * 32}\nMainPID=51\n")

            fake.update(HOME=home, STATE=home / "runtime/hos", GATEWAY_PORTS={"gpu": 18090},
                        ctl=ctl, gufo_service_epoch=Mock())
            gateway_env = {"HOME": str(home), "XDG_RUNTIME_DIR": str(home / "runtime")}
            with patch.dict(probe.os.environ), patch.object(probe.runpy, "run_path", return_value=fake) as load, \
                    patch.object(probe, "process_environment", return_value=gateway_env), \
                    patch.object(probe, "request") as network:
                probe.os.environ.pop(marker, None)
                with self.assertRaisesRegex(RuntimeError, "pinned Qwen4"):
                    probe.live_probe(None)
                fake["acquire"].assert_not_called()
                network.assert_not_called()
                with patch.dict(gateway_env, XDG_RUNTIME_DIR=str(home / "unsafe-namespace")), \
                        self.assertRaisesRegex(RuntimeError, "same HOS home and runtime lease directory"):
                    probe.live_probe(None)
                fake["acquire"].assert_not_called()
                network.assert_not_called()

                fake.update(host_env=lambda: {"GUFO_MODEL_REL": probe.Q4_SHARD}, gpu_quantization=lambda _: "q4",
                            mem_floor_gib=lambda _: 16, lease_status=lambda _: "free", preempt_requested=lambda _: True)
                fake["gufo_service_epoch"].return_value = ("inactive", None)
                network.return_value = json.dumps({"backend": "gpu", "held": False, "active": 0,
                                                   "passthrough_active": 0}).encode()
                with self.assertRaisesRegex(RuntimeError, "not cold, free and unreserved"):
                    probe.live_probe(None)
                self.assertEqual(fake["acquire"].call_args.args[1], ["agent-gpu"])
                network.assert_called_once_with(18090, "/hos/status")

                fake["acquire"].reset_mock()
                network.reset_mock()
                validate = fake["require_managed_gateway_experiment_fd"]
                probe.os.environ[marker] = "41"
                with self.assertRaisesRegex(RuntimeError, "requires the healthy --shared-pi arm"):
                    probe.live_probe(None)
                validate.assert_not_called()
                network.assert_not_called()
                shared_pi = (Path(sys.executable), home / "pi")
                probe.os.environ[marker] = "bad"
                validate.side_effect = RuntimeError("rejected lease")
                with self.assertRaisesRegex(RuntimeError, "rejected lease"):
                    probe.live_probe(None, shared_pi=shared_pi)
                self.assertNotIn(marker, probe.os.environ)
                network.assert_not_called()

                validate.reset_mock(side_effect=True)
                validate.return_value = 41
                read_bytes = Path.read_bytes
                installed = home / ".local/lib/herdr-opencode-supervised/hos-gateway"
                load.side_effect = [fake, {"verify_assets": Mock()}, {"package_cli": Mock()}]
                with patch.object(Path, "read_bytes", lambda p: probe.os.fsencode(installed)
                                  if str(p) == "/proc/51/cmdline" else read_bytes(p)), \
                        patch.object(probe.os, "close") as close:
                    probe.os.environ[marker] = "41"
                    with self.assertRaisesRegex(RuntimeError, "not cold, free and unreserved"):
                        probe.live_probe(None, shared_pi=shared_pi)
                    close.assert_called_once_with(41)
                validate.assert_called_once_with("41")
                fake["acquire"].assert_not_called()
                network.assert_called_once_with(18090, "/hos/status")

    def test_standard_profile_requires_the_same_unit_home_and_no_manager_override(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            profile = home / ".config/hos/host.env"
            profile.parent.mkdir(parents=True)
            profile.touch()
            gateway_env = {"HOME": str(home)}
            gateway_unit = {"EnvironmentFiles": f"{profile} (ignore_errors=yes)"}
            gpu = {"Environment": "CONTAINERS_CONF_OVERRIDE=/tmp/podman", "EnvironmentFiles": "",
                   "PassEnvironment": "", "UnsetEnvironment": ""}
            self.assertEqual(probe.profile_contract(None, gateway_env, gateway_unit, gpu, {}),
                             (profile, home, None))
            for drift in ({"HOS_HOST_ENV": "/tmp/different.env"}, {"HOME": "/tmp/not-gateway-home"}):
                with self.subTest(drift=drift), self.assertRaisesRegex(RuntimeError, "do not agree"):
                    probe.profile_contract(None, gateway_env, gateway_unit, gpu, drift)
            with self.assertRaisesRegex(RuntimeError, "optional EnvironmentFile"):
                probe.profile_contract(None, gateway_env, {"EnvironmentFiles": ""}, gpu, {})
            with self.assertRaisesRegex(RuntimeError, "environment overlay"):
                probe.profile_contract(None, gateway_env, gateway_unit, {**gpu, "EnvironmentFiles": "/tmp/extra"}, {})
            explicit = {**gateway_env, "HOS_HOST_ENV": str(profile)}
            gpu["Environment"] = f"HOS_HOST_ENV={profile}"
            self.assertEqual(probe.profile_contract(profile, explicit, gateway_unit, gpu, {}),
                             (profile, home, str(profile)))

    def test_gpu_invocation_checks_default_process_home_and_effective_command(self):
        gpu = {"ActiveState": "active", "InvocationID": "q4"}
        home, relative = Path("/home/fixture"), Path(probe.Q4_SHARD)
        launch = ["podman", "run", "--speculative", "mtp", "--context", "131072", "--sessions", "1",
                  "--served-model-name", "hos-qwen4", "--model", f"/models/{relative}"]
        env = {"HOME": str(home)}
        probe.verify_gpu_process(gpu, "q4", env, launch, home, None, relative)
        for drift in ({"HOME": "/tmp/other-home"}, {"HOS_HOST_ENV": "/tmp/other-profile"}):
            with self.subTest(drift=drift), self.assertRaisesRegex(RuntimeError, "different default HOME or profile"):
                probe.verify_gpu_process(gpu, "q4", {**env, **drift}, launch, home, None, relative)
        with self.assertRaisesRegex(RuntimeError, "process arguments differ"):
            probe.verify_gpu_process(gpu, "q4", env, launch + ["--sessions", "2"], home, None, relative)

    def test_native_watchdog_requires_one_exact_process_flag(self):
        command = ["gufo", "serve", "llm"]
        flag = ["--stall-timeout-ms", "300000"]
        probe.verify_native_watchdog(command + flag, 300000)
        for bad in (command, command + flag[:-1], command + flag + flag, command + flag + flag[:-1],
                    command + ["--stall-timeout-ms", "60000"]):
            with self.subTest(bad=bad), self.assertRaisesRegex(RuntimeError, "approved native watchdog timeout"):
                probe.verify_native_watchdog(bad, 300000)


if __name__ == "__main__":
    unittest.main()
