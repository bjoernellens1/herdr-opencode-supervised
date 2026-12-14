"""Provider-free checks for the authenticated Mac oMLX proof arm."""

import importlib.util
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch


FIXTURES = Path(__file__).with_name("fixtures")
PROBE_SPEC = importlib.util.spec_from_file_location("private_hc_mac_model_probe", FIXTURES / "private_hc_mac_model_probe.py")
PROBE = importlib.util.module_from_spec(PROBE_SPEC)
PROBE_SPEC.loader.exec_module(PROBE)


class MacRemoteModelProbe(unittest.TestCase):
    pid = 19101
    port = 19102
    usage = {"prompt_tokens": 33, "completion_tokens": 3, "total_tokens": 36}

    def test_exact_listener_required_before_and_after_one_fixed_turn(self):
        health = {"pid": self.pid}
        metadata = {"data": [{"id": PROBE.MODEL, "owned_by": "omlx", "max_model_len": PROBE.CONTEXT}]}
        completion = {"id": "chatcmpl-mock", "object": "chat.completion", "model": PROBE.MODEL,
                      "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "LIME"}}],
                      "usage": self.usage}
        with patch.object(PROBE, "verify_listener") as verify, \
             patch.object(PROBE.http.client, "HTTPConnection") as connection, \
             patch.object(PROBE, "request", side_effect=[health, metadata, completion, health]) as send:
            pin = PROBE.listener_pin(self.pid, self.port)
            witness = PROBE.probe(pin)
        self.assertEqual(verify.call_args_list, [call(self.pid, self.port), call(self.pid, self.port)])
        connection.assert_called_once_with("127.0.0.1", self.port, timeout=50)
        connection.return_value.close.assert_called_once()
        self.assertEqual([operation.args[1:3] for operation in send.call_args_list], [
            ("GET", "/health"), ("GET", "/v1/models"), ("POST", "/v1/chat/completions"), ("GET", "/health"),
        ])
        payload = send.call_args_list[2].args[3]
        self.assertEqual((payload["model"], payload["max_tokens"], payload["stream"]), (PROBE.MODEL, 16, False))
        self.assertIn("The active code is LIME", payload["messages"][0]["content"])
        self.assertEqual(witness, {**pin, "model": PROBE.MODEL, "context_tokens": 8192,
                                   "marker_sha256": PROBE.MARKER_SHA256, "completion_id": "chatcmpl-mock",
                                   "usage": self.usage})

    def test_listener_refuses_wildcard_extra_interface_or_wrong_pid(self):
        for rows in (f"p{self.pid}\nn*:{self.port}\n",
                     f"p{self.pid}\nn127.0.0.1:{self.port}\nn[::1]:{self.port}\n",
                     f"p{self.pid + 1}\nn127.0.0.1:{self.port}\n"):
            with self.subTest(rows=rows), \
                 patch.object(PROBE.subprocess, "run", return_value=SimpleNamespace(stdout=rows, returncode=0)), \
                 patch.object(PROBE.http.client, "HTTPConnection") as connection:
                with self.assertRaisesRegex(ValueError, "pinned PID and IPv4 loopback endpoint"):
                    PROBE.probe(PROBE.listener_pin(self.pid, self.port))
                connection.assert_not_called()

    def test_report_independently_rejects_altered_witness_or_usage(self):
        pin = PROBE.listener_pin(self.pid, self.port)
        witness = {**pin, "model": PROBE.MODEL, "context_tokens": 8192, "marker_sha256": PROBE.MARKER_SHA256,
                   "completion_id": "chatcmpl-mock", "usage": self.usage}
        for drift in ({"model": "alternate"}, {"listener_pid": self.pid + 1}, {"listener_port": self.port + 1},
                      {"marker_sha256": "0" * 64}, {"completion_id": "absolute/path"},
                      {"usage": {**self.usage, "total_tokens": 44}},
                      {"usage": {"prompt_tokens": 33, "completion_tokens": 17, "total_tokens": 50}},
                      {"usage": {"prompt_tokens": True, "completion_tokens": 3, "total_tokens": 4}}):
            with self.subTest(drift=drift), self.assertRaises(ValueError):
                PROBE.verify_witness(pin, {**witness, **drift})

    def test_pi_report_binds_source_session_and_accounting(self):
        pin = PROBE.listener_pin(self.pid, self.port)
        source, edited = "a" * 64, "b" * 64
        row = {"input": 10, "output": 5, "cacheRead": 7, "cacheWrite": 0, "totalTokens": 22}
        witness = {**pin, "model": PROBE.MODEL, "context_tokens": 8192, "pi_version": "1.10.0",
                   "source_sha256": source, "edited_sha256": edited, "checks": list(PROBE.PI_CHECKS),
                   "session_id": "019f5418-dda2-7cc1-bb2a-3f6051591b8d", "session_sha256": "1" * 64,
                   "native_sha256": "2" * 64, "usage": [row, row]}
        self.assertEqual(PROBE.verify_pi_witness(pin, witness, source, edited), witness)
        for drift in ({"edited_sha256": source}, {"checks": []}, {"session_id": "not-native"},
                      {"native_sha256": "m" * 64}, {"usage": [row, {**row, "totalTokens": 23}]},
                      {"usage": [row, {**row, "cacheRead": 8192, "totalTokens": 8207}]}):
            with self.subTest(drift=drift), self.assertRaises(ValueError):
                PROBE.verify_pi_witness(pin, {**witness, **drift}, source, edited)

    def test_cli_rejects_provider_probe_outside_explicit_darwin_arm(self):
        base = [sys.executable, "-B", str(FIXTURES / "private_hc_authenticated_partition.py"), "--hc", "/no-hc"]
        for flags, error in ((["--local", "--ssh-timeout", "30"], "only supported on the Darwin SSH arm"),
                             (["--ssh-timeout", "61"], "between 12 and 60"),
                             (["--mac-omlx-listener", "19101", "19102"], "--dispatch-remote-spawn"),
                             (["--linux-ssh", "--dispatch-remote-spawn", "--mac-omlx-listener", "19101", "19102"],
                              "requires the Darwin SSH arm"),
                             (["--dispatch-remote-spawn", "--mac-omlx-listener", "19101", "65536"],
                              "requires a positive listener PID and a numeric TCP port"),
                             (["--mac-pi-runtime", "/private/runtime"], "requires an absolute Mac path and --mac-omlx-listener")):
            with self.subTest(flags=flags):
                rejected = subprocess.run([*base, *flags], capture_output=True, text=True, timeout=4)
                self.assertEqual(rejected.returncode, 2, rejected.stderr)
                self.assertIn(error, rejected.stderr)


if __name__ == "__main__":
    unittest.main()
