"""Verify the standalone account probe with a scripted private app-server socket."""

import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest


PROBE = Path(__file__).resolve().parent / "fixtures" / "codex_account_binding.py"
USER = "private-user-canary"
WORKSPACE = "private-workspace-canary"
SESSION = "private-session-canary"
EMAIL = "private-email-canary@example.invalid"
RPC_ERROR = "private-error-canary"


def reply(request_id, result):
    return {"id": request_id, "result": result}


def active_session(user=USER, workspace=WORKSPACE, session_id=SESSION):
    return {"activeSessionId": session_id, "sessions": [{
        "isActive": True, "sessionId": session_id, "userId": user,
        "selectedWorkspaceAccountId": workspace, "email": EMAIL,
    }]}


def quota(account=WORKSPACE, allowed=True):
    return {"accountId": account, "ordinaryUsageAllowed": allowed,
            "rateLimits": {"limitId": "codex", "primary": {"usedPercent": 13, "resetsAt": 60}}}


class ScriptedAppServer(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(6)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.upgrade()
            while (request := self.read_message()) is not None:
                self.server.received.append(request)
                if request == {"method": "initialized"}:
                    continue
                for frame in self.server.responses.get(request.get("id"), []):
                    self.send_message(frame if isinstance(frame, bytes) else json.dumps(frame).encode())

    def upgrade(self):
        assert self.rfile.readline(512) == b"GET /rpc HTTP/1.1\r\n"
        headers = {}
        while (line := self.rfile.readline(512)) != b"\r\n":
            name, colon, value = line.partition(b":")
            assert colon
            headers[name.lower()] = value.strip()
        key = headers[b"sec-websocket-key"]
        accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11",
                                              usedforsecurity=False).digest())
        if self.server.invalid_upgrade:
            accept = b"unrelated-private-nonce"
        self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\n"
                         b"Upgrade: websocket\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n")

    def read_message(self):
        head = self.rfile.read(2)
        if not head:
            return None
        first, length = head
        assert first == 0x81 and length & 0x80
        length &= 0x7f
        if length == 126:
            length = int.from_bytes(self.rfile.read(2), "big")
        elif length == 127:
            length = int.from_bytes(self.rfile.read(8), "big")
        assert length < 4096
        mask = self.rfile.read(4)
        return json.loads(bytes(byte ^ mask[index % 4] for index, byte in enumerate(self.rfile.read(length))))

    def send_message(self, body):
        size = len(body)
        if size < 126:
            header = bytes((0x81, size))
        elif size <= 65535:
            header = b"\x81\x7e" + size.to_bytes(2, "big")
        else:
            header = b"\x81\x7f" + size.to_bytes(8, "big")
        self.wfile.write(header + body)


class AccountProbe(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.socket = root / "probe.sock"
        self.scope = root / "scope.json"
        self.scope.write_text(json.dumps({"userId": USER, "workspaceAccountId": WORKSPACE}))
        self.scope.chmod(0o600)

    @contextlib.contextmanager
    def server(self, responses, *, invalid_upgrade=False):
        try:
            with socketserver.UnixStreamServer(str(self.socket), ScriptedAppServer) as server:
                server.responses = {0: [reply(0, {})], **responses}
                server.received = []
                server.invalid_upgrade = invalid_upgrade
                thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
                thread.start()
                try:
                    yield server.received
                finally:
                    server.shutdown()
                    thread.join(timeout=2)
        finally:
            self.socket.unlink(missing_ok=True)

    def run_probe(self, *options, status="matched", reason=None, path=None):
        result = subprocess.run([sys.executable, "-B", str(PROBE), "--socket", str(path or self.socket),
                                 "--expected-scope-file", str(self.scope), *options],
                                env={"PATH": os.defpath}, capture_output=True, text=True, timeout=7)
        self.assertEqual(result.returncode, 0 if status == "matched" else 1)
        self.assertEqual(result.stderr, "")
        for canary in (USER, WORKSPACE, SESSION, EMAIL, RPC_ERROR):
            self.assertNotIn(canary, result.stdout)
        expected = {"status": status, "check": "account_and_quota" if "--check-quota" in options else "account"}
        if reason is not None:
            expected["reason"] = reason
        self.assertEqual(json.loads(result.stdout), expected)

    def test_account_only_uses_cached_session_metadata(self):
        with self.server({1: [reply(1, active_session())]}) as received:
            self.run_probe()
        self.assertEqual([request["method"] for request in received],
                         ["initialize", "initialized", "accountSession/list"])
        self.assertEqual(received[0]["params"]["capabilities"], {"experimentalApi": True})
        self.assertEqual(received[2]["params"], {"refreshWorkspaceMetadata": False})

    def test_quota_check_compares_workspace_and_brackets_the_read(self):
        for allowed in (True, False):
            with self.subTest(allowed=allowed), self.server({
                1: [reply(1, active_session())],
                2: [{"method": "account/updated", "params": {"reason": "workspaceRoutingReady"}},
                    reply(92, quota(account="another-workspace")), reply(2, quota(allowed=allowed))],
                3: [reply(3, active_session())],
            }) as received:
                self.run_probe("--check-quota")
                self.assertEqual([request["method"] for request in received], [
                    "initialize", "initialized", "accountSession/list", "account/rateLimits/read", "accountSession/list",
                ])
                self.assertEqual(received[3]["params"], {"excludeResetCreditDetails": True, "supportsLunaReserve": False})

    def test_unavailable_or_mismatched_account_never_reads_quota(self):
        for result, reason in (
            (active_session(user="another-user"), "account_mismatch"),
            (active_session(workspace="another-workspace"), "account_mismatch"),
            (active_session(workspace=None), "account_unavailable"),
            ({"activeSessionId": None, "sessions": []}, "account_unavailable"),
            (dict(active_session(), sessions=active_session()["sessions"] * 2), "account_unavailable"),
        ):
            with self.subTest(reason=reason), self.server({1: [reply(1, result)]}) as received:
                self.run_probe("--check-quota", status="unverified", reason=reason)
                self.assertEqual([request["method"] for request in received],
                                 ["initialize", "initialized", "accountSession/list"])

    def test_missing_or_unproven_quota_identity_fails_closed(self):
        for result, reason in (
            (quota(account=None), "quota_scope_unavailable"),
            (quota(account="another-workspace"), "quota_scope_mismatch"),
            (quota(allowed=None), "quota_scope_unavailable"),
            (dict(quota(), rateLimits={"limitId": "some-other-provider"}), "quota_scope_unavailable"),
            (dict(quota(), rateLimits=None), "quota_scope_unavailable"),
        ):
            with self.subTest(reason=reason), self.server({
                1: [reply(1, active_session())], 2: [reply(2, result)],
            }):
                self.run_probe("--check-quota", status="unverified", reason=reason)

    def test_account_update_or_changed_session_invalidates_check(self):
        for responses in (
            {2: [{"method": "account/updated", "params": {"reason": None}}, reply(2, quota())]},
            {2: [reply(2, quota())], 3: [reply(3, active_session(session_id="replacement-session"))]},
        ):
            with self.subTest(responses=responses), self.server({1: [reply(1, active_session())], **responses}):
                self.run_probe("--check-quota", status="unverified", reason="account_changed")

    def test_unsupported_method_and_oversized_frame_are_sanitized(self):
        with self.server({1: [{"id": 1, "error": {"code": -32601, "message": RPC_ERROR}}]}):
            self.run_probe(status="unverified", reason="rpc_unavailable")
        with self.server({1: [b"x" * (256 * 1024 + 1)]}):
            self.run_probe(status="unverified", reason="invalid_frame")

    def test_bad_upgrade_and_non_json_frames_fail_closed(self):
        with self.server({}, invalid_upgrade=True) as received:
            self.run_probe(status="unverified", reason="invalid_frame")
            self.assertEqual(received, [])
        with self.server({1: [b"private malformed message", reply(1, active_session())]}):
            self.run_probe(status="unverified", reason="invalid_frame")

    def test_requires_private_scope_and_direct_socket(self):
        with self.server({}) as received:
            link = self.socket.with_suffix(".link")
            link.symlink_to(self.socket)
            self.run_probe(status="unverified", reason="socket_untrusted", path=link)
            self.scope.chmod(0o644)
            self.run_probe(status="unverified", reason="invalid_scope_file")
            self.assertEqual(received, [])
