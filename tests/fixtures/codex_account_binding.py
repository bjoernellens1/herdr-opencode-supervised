#!/usr/bin/env python3
"""Check a trusted local app-server connection against an independently supplied account scope."""

import argparse
import json
import os
from pathlib import Path
import runpy
import socket
import stat
import struct
import time


HOOK = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts" / "hos-quota-hook"))
DEADLINE_SECONDS = 5
MAX_SCOPE = 4096
MAX_FRAMES_PER_REQUEST = 128


class ProbeError(Exception):
    """A fixed diagnostic code safe to print."""


def valid_id(value):
    return isinstance(value, str) and 0 < len(value) <= 256 and value == value.strip()


def read_scope(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ProbeError("invalid_scope_file")
        raw = stream.read(MAX_SCOPE + 1)
    if len(raw) > MAX_SCOPE:
        raise ProbeError("invalid_scope_file")
    scope = HOOK["json_object"](raw)
    if scope is None or set(scope) != {"userId", "workspaceAccountId"} or not all(map(valid_id, scope.values())):
        raise ProbeError("invalid_scope_file")
    return scope["userId"], scope["workspaceAccountId"]


class Connection:
    def __init__(self, sock, deadline):
        self.socket = sock
        self.deadline = deadline
        self.buffer = bytearray()

    def set_remaining_timeout(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ProbeError("timed_out")
        self.socket.settimeout(remaining)

    def send(self, message):
        self.set_remaining_timeout()
        self.socket.sendall(json.dumps(message).encode() + b"\n")

    def read_frame(self):
        limit = HOOK["MAX_INPUT"]
        while True:
            end = self.buffer.find(b"\n")
            if end >= 0:
                if end > limit:
                    raise ProbeError("invalid_frame")
                message = HOOK["json_object"](self.buffer[:end])
                del self.buffer[:end + 1]
                if message is None:
                    raise ProbeError("invalid_frame")
                return message
            if len(self.buffer) > limit:
                raise ProbeError("invalid_frame")
            self.set_remaining_timeout()
            chunk = self.socket.recv(8192)
            if not chunk:
                raise ProbeError("connection_closed")
            self.buffer.extend(chunk)

    def request(self, request_id, method, params):
        self.send({"id": request_id, "method": method, "params": params})
        for _ in range(MAX_FRAMES_PER_REQUEST):
            message = self.read_frame()
            event = message.get("method")
            if "id" not in message and event == "account/updated":
                details = message.get("params")
                if not isinstance(details, dict) or details.get("reason") != "workspaceRoutingReady":
                    raise ProbeError("account_changed")
            if "id" not in message and event == "account/login/completed":
                raise ProbeError("account_changed")
            if type(message.get("id")) is not int or message["id"] != request_id:
                continue
            if "method" in message or "error" in message or not isinstance(message.get("result"), dict):
                raise ProbeError("rpc_unavailable")
            return message["result"]
        raise ProbeError("too_many_frames")


def active_session(connection, request_id, expected_scope):
    result = connection.request(request_id, "accountSession/list", {"refreshWorkspaceMetadata": False})
    session_id, sessions = result.get("activeSessionId"), result.get("sessions")
    if not valid_id(session_id) or not isinstance(sessions, list) or not all(isinstance(row, dict) for row in sessions):
        raise ProbeError("account_unavailable")
    active = [row for row in sessions if row.get("isActive") is True]
    if len(active) != 1 or active[0].get("sessionId") != session_id:
        raise ProbeError("account_unavailable")
    scope = active[0].get("userId"), active[0].get("selectedWorkspaceAccountId")
    if not all(map(valid_id, scope)):
        raise ProbeError("account_unavailable")
    if scope != expected_scope:
        raise ProbeError("account_mismatch")
    return session_id


def probe(path, expected_scope, check_quota):
    if not path.is_absolute() or not hasattr(socket, "SO_PEERCRED"):
        raise ProbeError("socket_untrusted")
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise ProbeError("socket_untrusted")
    deadline = time.monotonic() + DEADLINE_SECONDS
    with socket.socket(socket.AF_UNIX) as sock:
        connection = Connection(sock, deadline)
        connection.set_remaining_timeout()
        sock.connect(str(path))
        peer = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        if struct.unpack("3i", peer)[1] != os.geteuid():
            raise ProbeError("socket_untrusted")
        connection.request(0, "initialize", {
            "clientInfo": {"name": "hos_codex_account_probe", "version": "1"},
            "capabilities": {"experimentalApi": True},
        })
        connection.send({"method": "initialized"})
        first_session = active_session(connection, 1, expected_scope)
        if check_quota:
            result = connection.request(2, "account/rateLimits/read", {
                "excludeResetCreditDetails": True, "supportsLunaReserve": False,
            })
            if not valid_id(result.get("accountId")):
                raise ProbeError("quota_scope_unavailable")
            if result["accountId"] != expected_scope[1]:
                raise ProbeError("quota_scope_mismatch")
            if (type(result.get("ordinaryUsageAllowed")) is not bool or not isinstance(result.get("rateLimits"), dict)
                    or HOOK["codex_snapshot"]({"id": 2, "result": result}) is None):
                raise ProbeError("quota_scope_unavailable")
            if active_session(connection, 3, expected_scope) != first_session:
                raise ProbeError("account_changed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, required=True, help="absolute path to the trusted existing local socket")
    parser.add_argument("--expected-scope-file", type=Path, required=True,
                        help="owner-only JSON with the expected userId and workspaceAccountId")
    parser.add_argument("--check-quota", action="store_true", help="also request one authenticated backend quota snapshot")
    args = parser.parse_args()
    check = "account_and_quota" if args.check_quota else "account"
    try:
        expected_scope = read_scope(args.expected_scope_file)
        probe(args.socket, expected_scope, args.check_quota)
    except ProbeError as error:
        result = {"status": "unverified", "check": check, "reason": str(error)}
    except TimeoutError:
        result = {"status": "unverified", "check": check, "reason": "timed_out"}
    except (OSError, ValueError):
        result = {"status": "unverified", "check": check, "reason": "input_or_connection_unavailable"}
    else:
        result = {"status": "matched", "check": check}
    print(json.dumps(result))
    return 0 if result["status"] == "matched" else 1


if __name__ == "__main__":
    raise SystemExit(main())
