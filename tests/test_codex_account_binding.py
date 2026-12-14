"""Verify the standalone account probe with a scripted private app-server socket."""

import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import signal
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "tests" / "fixtures" / "codex_account_binding.py"
HOOK = ROOT / "scripts" / "hos-quota-hook"
SUPERVISOR = ROOT / "scripts" / "hos-supervisor"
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


def scoped_quota(used, allowed, reset=None, account=WORKSPACE):
    snapshot = {"limitId": "codex", "primary": {"usedPercent": used, "windowDurationMins": 10080,
                                               "resetsAt": reset or int(time.time()) + 3600},
                "secondary": None, "rateLimitReachedType": None}
    return dict(quota(account=account, allowed=allowed), rateLimits=snapshot,
                rateLimitsByLimitId={"codex": snapshot})


def poll(start, result, after=None):
    return {start: [reply(start, active_session())],
            start + 1: [reply(start + 1, result)],
            start + 2: [reply(start + 2, after or active_session())]}


def routing_ready(**overrides):
    return {"method": "account/updated", "params": {"reason": "workspaceRoutingReady", **overrides}}


def run_delayed_signal(boundary, reset, argv):
    """Run the actual controller with the reset crossing at a specified boundary."""
    from types import SimpleNamespace

    main = runpy.run_path(str(SUPERVISOR))["main"]
    namespace = main.__globals__
    reset_clock = SimpleNamespace(time=lambda: float(reset))
    if boundary == "insert":
        namespace["time"] = reset_clock
    elif boundary == "commit":
        journal = namespace["journal"]

        def cross_reset(*args):
            journal(*args)
            namespace["time"] = reset_clock

        namespace["journal"] = cross_reset
    else:
        raise ValueError(f"unknown fault boundary {boundary}")
    sys.exit(main(argv))


def observe_recovery_write(mode, argv):
    """Expose the real controller write response to the fault test parent."""
    main = runpy.run_path(str(HOOK))["main"]
    namespace = main.__globals__
    run_supervisor = namespace["run_supervisor"]
    namespace["ACCOUNT_POLL_SECONDS"] = 0.01
    delay = mode.split(":")[1:] if mode.startswith("reset:") else None

    def observe(source, operation, *args):
        nonlocal delay
        is_recovery = source == "codex" and operation == "signal" and args[:2] == ("--kind", "quota_recovered")
        if is_recovery and delay is not None:
            # The watcher already validated the provider read. Advance only the
            # ledger writer's clock to simulate crossing a reset while waiting.
            response = subprocess.run(
                [sys.executable, "-B", "-c",
                 "import runpy, sys; runpy.run_path(sys.argv[1])['run_delayed_signal'](*sys.argv[2:4], sys.argv[4:])",
                 __file__, *delay, operation, "--source", source, *args],
                capture_output=True, text=True, timeout=5, check=True,
            )
            result = json.loads(response.stdout)
            delay = None
        else:
            result = run_supervisor(source, operation, *args)
        if is_recovery:
            print(json.dumps(result), flush=True)
            if mode == "crash":
                sys.stdin.buffer.read(1)
                raise RuntimeError("fault fixture resumed past the recovery commit boundary")
        return result

    namespace["run_supervisor"] = observe
    sys.exit(main(argv))


class ScriptedAppServer(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(6)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.upgrade()
            while (request := self.read_message()) is not None:
                self.server.received.append(request)
                if request == {"method": "initialized"}:
                    continue
                frames = self.server.responses.get(request.get("id"), [])
                if callable(frames):
                    frames = frames()
                self.wfile.write(b"".join(self.frame(frame if isinstance(frame, bytes) else json.dumps(frame).encode())
                                          for frame in frames))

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

    def frame(self, body):
        size = len(body)
        if size < 126:
            header = bytes((0x81, size))
        elif size <= 65535:
            header = b"\x81\x7e" + size.to_bytes(2, "big")
        else:
            header = b"\x81\x7f" + size.to_bytes(8, "big")
        return header + body


class AccountProbe(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.socket = root / "probe.sock"
        self.scope = root / "scope.json"
        self.scope.write_text(json.dumps({"userId": USER, "workspaceAccountId": WORKSPACE}))
        self.scope.chmod(0o600)

        self.env = {"PATH": os.defpath, "HOS_SUPERVISOR_PROJECT": "scoped-codex-fixture",
                    "HOS_SUPERVISOR_STATE_DIR": str(root / "state"), "HOS_SUPERVISOR_POLICY": "auto-failover"}

    @contextlib.contextmanager
    def server(self, responses, *, invalid_upgrade=False, path=None):
        path = self.socket if path is None else path
        try:
            with socketserver.UnixStreamServer(str(path), ScriptedAppServer) as server:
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
            path.unlink(missing_ok=True)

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


    def supervisor(self, *args, input_data=None):
        process = subprocess.run([sys.executable, "-B", str(SUPERVISOR), *args], input=input_data,
                                 env=self.env, check=True, capture_output=True, text=True, timeout=5)
        return json.loads(process.stdout)

    def watch_command(self, *, test_interval=True, path=None):
        if test_interval:
            command = [sys.executable, "-B", "-c",
                       "import runpy, sys; hook = runpy.run_path(sys.argv[1])['main']; "
                       "hook.__globals__['ACCOUNT_POLL_SECONDS'] = 0.01; sys.exit(hook(sys.argv[1:]))"]
        else:
            command = [sys.executable, "-B"]
        return [*command, str(HOOK), "codex", "--watch-account", "--socket",
                str(self.socket if path is None else path), "--expected-scope-file", str(self.scope)]

    def run_watch(self, *, status=0, reason=None, test_interval=True, path=None):
        process = subprocess.run(self.watch_command(test_interval=test_interval, path=path),
                                 env=self.env, capture_output=True, text=True, timeout=7)
        self.assertEqual(process.returncode, status, process.stderr)
        self.assertEqual(process.stdout, "")
        expected = "" if reason is None else f"hos-quota-hook: codex watch-account {reason}\n"
        self.assertEqual(process.stderr, expected)
        for canary in (USER, WORKSPACE, SESSION, EMAIL, RPC_ERROR):
            self.assertNotIn(canary, process.stderr)

    def check_reads(self, received, cycles):
        self.assertEqual([request["method"] for request in received],
                         ["initialize", "initialized"] +
                         ["accountSession/list", "account/rateLimits/read", "accountSession/list"] * cycles)
        self.assertEqual(received[0]["params"]["capabilities"], {"experimentalApi": True})
        for request in received[2:]:
            expected = ({"refreshWorkspaceMetadata": False} if request["method"] == "accountSession/list"
                        else {"excludeResetCreditDetails": True, "supportsLunaReserve": False})
            self.assertEqual(request["params"], expected)

    def signals(self):
        return self.supervisor("signals", "--source", "codex")

    def start_episode(self):
        self.supervisor("init", "--holder", "codex:cloud")
        with self.server({**poll(1, scoped_quota(100, False)),
                          4: [{"method": "account/login/completed"}]}) as received:
            self.run_watch(status=1, reason="account_changed")
        self.check_reads(received[:-1], 1)
        self.assertEqual(received[-1]["method"], "accountSession/list")
        record, = self.signals()
        self.assertEqual(record["kind"], "quota_exhausted")
        return record["id"]

    def verified_takeover(self):
        episode = self.start_episode()
        attempt = self.supervisor("activation-reserve", "--source", "codex", "--verified-feed",
                                  "--cloud-holder", "codex:cloud", "--local-holder", "local-supervisor",
                                  "--generation", "1", "--signal-id", str(episode),
                                  "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')["attempt"]
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.supervisor("activation-finalize", "--receipt", json.dumps(dict(receipt, outcome="ready", terminal="t9")))
        self.env.update(HOS_SUPERVISOR_ID="codex:cloud", HOS_SUPERVISOR_GEN="1")
        exhausted, = self.signals()
        reset = json.loads(exhausted["detail"])["windows"]["primary"]["resetsAt"]
        return episode, attempt, reset

    def save_checkpoint(self, generation, previous_sequence):
        checkpoint = {"repository": "team/hos", "revision": "a" * 40, "plan": {"path": "PLAN.md", "sha256": "a" * 64},
                      "tasks": [], "assignments": [], "pending_decisions": [], "evidence": []}
        self.supervisor("handover-save", "--holder", "local-supervisor", "--generation", str(generation),
                        "--expect-sequence", str(previous_sequence), input_data=json.dumps(checkpoint))

    def watch_verified_observation(self, payload):
        # A scoped watcher remains active while the exact pending recovery can be reviewed.
        with self.server({**poll(1, payload), 4: [{"method": "account/login/completed"}]}) as received:
            self.run_watch(status=1, reason="account_changed")
        self.check_reads(received[:-1], 1)

    def test_scoped_watch_brackets_each_read_and_records_only_matching_evidence(self):
        self.supervisor("init", "--holder", "codex:cloud")
        reset = int(time.time()) + 3600
        with self.server({**poll(1, scoped_quota(100, False, reset)),
                          **poll(4, scoped_quota(10, True, reset)),
                          7: [{"method": "account/login/completed"}]}) as received:
            self.run_watch(status=1, reason="account_changed")
        self.check_reads(received[:-1], 2)
        exhausted, recovered = self.signals()
        self.assertEqual((exhausted["kind"], recovered["kind"]), ("quota_exhausted", "quota_recovered"))
        self.assertEqual(recovered["dedupe_key"], f"ok|{exhausted['id']}")
        with contextlib.closing(sqlite3.connect(Path(self.env["HOS_SUPERVISOR_STATE_DIR"]) / "supervisor.db")) as db:
            bindings = db.execute("SELECT signal_id, scope FROM quota_account_evidence ORDER BY signal_id").fetchall()
            self.assertEqual([row[0] for row in bindings], [exhausted["id"], recovered["id"]])
            self.assertRegex(bindings[0][1], "^[a-f0-9]{64}$")
            self.assertEqual(bindings[0][1], bindings[1][1])
            ledger = "\n".join(db.iterdump())
        for canary in (USER, WORKSPACE, SESSION, EMAIL, RPC_ERROR):
            self.assertNotIn(canary, ledger)

    def test_scoped_recovery_refuses_a_snapshot_after_its_earliest_reset_at_write(self):
        self.check_scoped_recovery_reset_race("insert")

    def test_scoped_recovery_rolls_back_if_its_earliest_reset_passes_before_commit(self):
        self.check_scoped_recovery_reset_race("commit")

    def check_scoped_recovery_reset_race(self, boundary):
        episode = self.start_episode()
        exhausted = self.supervisor("quota-status", "--source", "codex", "--include-signal")
        reset = exhausted["detail"]["windows"]["primary"]["resetsAt"]
        earlier_reset = reset - 1800
        original = scoped_quota(20, True, reset)
        fresh = scoped_quota(20, True, reset)
        for result, secondary_reset in ((original, earlier_reset), (fresh, reset)):
            result["rateLimits"]["secondary"] = {
                "usedPercent": 5, "windowDurationMins": 300, "resetsAt": secondary_reset,
            }
        with self.server({**poll(1, original), **poll(4, fresh),
                          7: [{"method": "account/login/completed"}]}) as received:
            watcher = subprocess.run(
                [sys.executable, "-B", "-c",
                 "import runpy, sys; runpy.run_path(sys.argv[1])['observe_recovery_write'](sys.argv[2], sys.argv[3:])",
                 __file__, f"reset:{boundary}:{earlier_reset}", *self.watch_command(test_interval=False)[2:]],
                env=self.env, capture_output=True, text=True, timeout=7,
            )
        self.assertEqual(watcher.returncode, 1, watcher.stderr)
        self.assertEqual(watcher.stderr, "hos-quota-hook: codex watch-account account_changed\n")
        self.check_reads(received[:-1], 2)
        results = [json.loads(line) for line in watcher.stdout.splitlines()]
        self.assertEqual(results[0], {"stale": True})
        self.assertEqual(len(results), 2)
        recorded = results[1]
        self.assertIs(recorded["duplicate"], False)
        rows = self.signals()
        self.assertEqual([(row["id"], row["kind"]) for row in rows],
                         [(episode, "quota_exhausted"), (recorded["id"], "quota_recovered")])
        self.assertEqual(rows[1]["dedupe_key"], f"ok|{episode}")
        signals = [json.loads(row["detail"]) for row in self.supervisor("journal") if row["event"] == "signal"]
        self.assertEqual([row["id"] for row in signals], [episode, recorded["id"]])
        self.assertEqual(signals[-1]["observation_expires_at"], reset)

    def test_scoped_watch_accepts_routing_readiness_before_its_first_bracket(self):
        self.supervisor("init", "--holder", "codex:cloud")
        notice = routing_ready(authMode="chatgpt", planType="plus")
        with self.server({0: [reply(0, {}), notice], **poll(1, scoped_quota(100, False)),
                          4: [{"method": "account/login/completed"}]}) as received:
            self.run_watch(status=1, reason="account_changed")
        self.check_reads(received[:-1], 1)
        self.assertEqual([row["kind"] for row in self.signals()], ["quota_exhausted"])

    def test_scoped_watch_discards_any_bracket_racing_routing_readiness(self):
        self.supervisor("init", "--holder", "codex:cloud")
        for read in (1, 2, 3):
            with self.subTest(read=read):
                responses = {**poll(1, scoped_quota(100, False)), **poll(4, scoped_quota(10, True)),
                             7: [{"method": "account/login/completed"}]}
                # The after-response frame also checks the explicit queued-notice drain.
                responses[read].append(routing_ready())
                with self.server(responses) as received:
                    self.run_watch(status=1, reason="account_changed")
                self.check_reads(received[:-1], 2)
                self.assertEqual([request["id"] for request in received[2:]], list(range(1, 8)))
                self.assertEqual(self.signals(), [])

    def test_scoped_watch_limits_repeated_routing_readiness(self):
        self.supervisor("init", "--holder", "codex:cloud")
        responses = {}
        for attempt in (1, 4, 7):
            responses.update(poll(attempt, scoped_quota(100, False)))
            responses[attempt + 1].insert(0, routing_ready())
        with self.server(responses) as received:
            self.run_watch(status=1, reason="too_many_routing_ready_notices")
        self.assertEqual([request["id"] for request in received[2:]], list(range(1, 9)))
        self.assertEqual(self.signals(), [])

    def test_scoped_watch_refuses_account_changes_before_during_and_after_read(self):
        self.supervisor("init", "--holder", "codex:cloud")
        result = scoped_quota(100, False)
        cases = (
            ({1: [reply(1, active_session(workspace="foreign-workspace"))]}, "account_mismatch", 1),
            (poll(1, result, after=active_session(session_id="replacement-login")), "account_changed", 3),
            ({**poll(1, result), 2: [reply(2, scoped_quota(100, False, account="foreign-workspace"))]},
             "quota_scope_mismatch", 2),
            ({**poll(1, result), 2: [routing_ready(reason="other"), reply(2, result)]}, "account_changed", 2),
            ({**poll(1, result), 2: [routing_ready(workspaceAccountId="foreign-workspace"), reply(2, result)]},
             "account_changed", 2),
            ({**poll(1, result), 3: [reply(3, active_session()), {"method": "account/login/completed"}]},
             "account_changed", 3),
        )
        for responses, reason, requests in cases:
            with self.subTest(reason=reason, requests=requests), self.server(responses) as received:
                self.run_watch(status=1, reason=reason)
                self.assertEqual(len(received), requests + 2)
                self.assertEqual(self.signals(), [])

    def test_scoped_watch_rejects_replaced_login_after_routing_readiness(self):
        self.supervisor("init", "--holder", "codex:cloud")
        for read in (3, 4):
            responses = {**poll(1, scoped_quota(100, False)),
                         4: [reply(4, active_session(session_id="replacement-login"))]}
            responses[2].append(routing_ready())
            responses[read] = [reply(read, active_session(session_id="replacement-login"))]
            with self.subTest(read=read), self.server(responses) as received:
                self.run_watch(status=1, reason="account_changed")
                self.assertEqual([request["id"] for request in received[2:]], list(range(1, read + 1)))
                self.assertEqual(self.signals(), [])

    def test_scoped_watch_does_not_follow_replaced_login_between_cycles(self):
        self.supervisor("init", "--holder", "codex:cloud")
        with self.server({**poll(1, scoped_quota(100, False)),
                          4: [reply(4, active_session(session_id="replacement-login"))]}) as received:
            self.run_watch(status=1, reason="account_changed")
        self.check_reads(received[:-1], 1)
        self.assertEqual([row["kind"] for row in self.signals()], ["quota_exhausted"])

    def test_scoped_watch_ignores_expired_windows_and_unproved_exhaustion(self):
        self.supervisor("init", "--holder", "codex:cloud")
        cases = (scoped_quota(100, False, reset=int(time.time()) - 1), scoped_quota(100, True),
                 scoped_quota(20, False))
        for response in cases:
            with self.subTest(response=response), self.server({**poll(1, response),
                    4: [{"method": "account/login/completed"}]}) as received:
                self.run_watch(status=1, reason="account_changed")
                self.check_reads(received[:-1], 1)
                self.assertEqual(self.signals(), [])

    def test_scoped_watch_recovers_aged_active_takeover_without_exhausting_retired_owner(self):
        episode = self.start_episode()
        attempt = self.supervisor("activation-reserve", "--source", "codex", "--cloud-holder", "codex:cloud",
                                  "--local-holder", "local-supervisor", "--generation", "1",
                                  "--signal-id", str(episode),
                                  "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')["attempt"]
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        result = self.supervisor("activation-finalize", "--receipt",
                                 json.dumps(dict(receipt, outcome="ready", terminal="fixture-local")))
        self.assertEqual(result["state"], "active")
        elapsed = 3 * 86400
        with contextlib.closing(sqlite3.connect(Path(self.env["HOS_SUPERVISOR_STATE_DIR"]) / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET ts=ts-?", (elapsed,))
            db.execute("UPDATE activations SET created=created-?, updated=updated-?", (elapsed, elapsed))
        self.env.update(HOS_SUPERVISOR_ID="codex:cloud", HOS_SUPERVISOR_GEN="1")
        later = int(time.time()) + 7200
        with self.server({**poll(1, scoped_quota(100, False, later)), **poll(4, scoped_quota(20, True, later))}) as received:
            self.run_watch()
        self.check_reads(received, 2)
        exhausted, recovered = self.signals()
        self.assertEqual(exhausted["id"], episode)
        self.assertEqual((recovered["kind"], recovered["dedupe_key"]), ("quota_recovered", f"ok|{episode}"))
        self.assertEqual(self.supervisor("owner")["holder"], "local-supervisor")

        checkpoint = {"repository": "team/hos", "revision": "a" * 40, "plan": {"path": "PLAN.md", "sha256": "a" * 64},
                      "tasks": [], "assignments": [], "pending_decisions": [], "evidence": []}
        self.supervisor("handover-save", "--holder", "local-supervisor", "--generation", "2",
                        "--expect-sequence", "0", input_data=json.dumps(checkpoint))
        handback = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", "1", "--approve")
        staged = self.supervisor("handback-stage", *handback, "--holder", "local-supervisor",
                                 "--pending", "preserve", "--recovery-signal", str(recovered["id"]))
        self.assertEqual(staged["owner"]["state"], "managed_handback_pending")
        owner = self.supervisor("handback-claim", *handback, "--holder", "codex:cloud")["owner"]
        self.assertEqual((owner["holder"], owner["generation"], owner["state"]), ("codex:cloud", 3, "active"))

    def test_scoped_recovery_cannot_follow_owner_transfer_during_verified_read(self):
        self.start_episode()
        def transferred():
            self.supervisor("transfer", "--to", "codex:replacement")
            return [reply(3, active_session())]
        self.env.update(HOS_SUPERVISOR_ID="codex:cloud", HOS_SUPERVISOR_GEN="1")
        with self.server({**poll(1, scoped_quota(20, True, int(time.time()) + 7200)), 3: transferred}) as received:
            self.run_watch()
        self.check_reads(received, 1)
        self.assertEqual([row["kind"] for row in self.signals()], ["quota_exhausted"])

    def test_scoped_watch_revokes_staged_recovery_and_records_fresh_recovery(self):
        episode, attempt, reset = self.verified_takeover()
        self.save_checkpoint(2, 0)
        self.supervisor("report", "--worker", "local-reviewer", "--id", "fixture-pending", "--text", "keep this report")
        pending = self.supervisor("inbox", "--unacked")
        handback = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", "1", "--approve")
        observed = {}

        def stage_after_observing_first_recovery():
            exhausted, recovered = self.signals()
            self.assertEqual(exhausted["id"], episode)
            self.assertEqual(recovered["kind"], "quota_recovered")
            observed["recovery"] = recovered["id"]
            staged = self.supervisor("handback-stage", *handback, "--holder", "local-supervisor",
                                     "--pending", "preserve", "--recovery-signal", str(recovered["id"]))
            observed["owner"] = staged["owner"]
            self.assertEqual(observed["owner"]["state"], "managed_handback_pending")
            return [reply(4, active_session())]

        def reject_retired_observation_before_next_read():
            old_exhaustion, old_recovery, renewed = self.signals()
            self.assertEqual(old_exhaustion["id"], episode)
            self.assertEqual(old_recovery["id"], observed["recovery"])
            self.assertEqual(renewed["kind"], "quota_exhausted")
            self.assertEqual(renewed["recovery_id"], old_recovery["id"])
            with self.assertRaises(subprocess.CalledProcessError) as revoked:
                self.supervisor("handback-claim", *handback, "--holder", "codex:cloud")
            self.assertEqual(revoked.exception.returncode, 4)
            self.assertEqual(self.supervisor("owner"), observed["owner"])
            return [reply(10, active_session())]

        def verify_older_windows_did_not_revoke_recovery():
            self.assertEqual(len(self.signals()), 2)
            self.assertEqual(self.supervisor("owner"), observed["owner"])
            return [reply(7, active_session())]

        renewed_reset = reset + 1800
        responses = {**poll(1, scoped_quota(20, True, renewed_reset)),
                     **poll(4, scoped_quota(100, False, reset)),
                     **poll(7, scoped_quota(100, False, renewed_reset)),
                     **poll(10, scoped_quota(20, True, renewed_reset)),
                     4: stage_after_observing_first_recovery, 7: verify_older_windows_did_not_revoke_recovery,
                     10: reject_retired_observation_before_next_read, 13: [{"method": "account/login/completed"}]}
        with self.server(responses) as received:
            self.run_watch(status=1, reason="account_changed")
        self.check_reads(received[:-1], 4)
        _, old_recovery, renewed, latest = self.signals()
        self.assertEqual((latest["kind"], latest["dedupe_key"]), ("quota_recovered", f"ok|{renewed['id']}"))
        with contextlib.closing(sqlite3.connect(Path(self.env["HOS_SUPERVISOR_STATE_DIR"]) / "supervisor.db")) as db:
            self.assertEqual(db.execute("SELECT signal_id, attempt_id FROM verified_codex_renewed_failures").fetchall(),
                             [(renewed["id"], attempt["id"])])
            self.assertEqual(db.execute("SELECT signal_id, exhausted_id FROM quota_recoveries ORDER BY signal_id").fetchall(),
                             [(old_recovery["id"], episode), (latest["id"], renewed["id"])])
            account, = db.execute("SELECT scope FROM quota_account_evidence WHERE signal_id=?", (latest["id"],)).fetchone()
        repeat = ("signal", "--source", "codex", "--kind", "quota_exhausted", "--expect-holder", "codex:cloud",
                  "--detail", renewed["detail"], "--dedupe", renewed["natural_key"],
                  "--observation-expires-at", str(renewed_reset))
        for stale_id, scope, generation in (
                (old_recovery["id"], account, "1"), (latest["id"], "0" * 64, "1"), (latest["id"], account, "2")):
            with self.subTest(stale_id=stale_id, scope_matches=scope == account, generation=generation):
                result = self.supervisor(*repeat, "--expect-revoked-recovery", str(stale_id),
                                         "--account-scope", scope, "--expect-generation", generation)
                self.assertEqual(result, {"stale": True})
        self.assertEqual(len(self.signals()), 4)
        journal = [json.loads(row["detail"]) for row in self.supervisor("journal") if row["event"] == "signal"]
        self.assertEqual(journal[-2]["revoked_recovery_id"], old_recovery["id"])
        self.assertEqual(self.supervisor("owner"), observed["owner"])
        with self.assertRaises(subprocess.CalledProcessError) as superseded:
            self.supervisor("handback-claim", *handback, "--holder", "codex:cloud")
        self.assertEqual(superseded.exception.returncode, 4)
        self.supervisor("handback-abort", *handback, "--holder", "local-supervisor")
        self.save_checkpoint(3, 1)
        restage = ("--attempt", attempt["id"], "--generation", "3", "--checkpoint-sequence", "2", "--approve")
        self.supervisor("handback-stage", *restage, "--holder", "local-supervisor",
                        "--pending", "preserve", "--recovery-signal", str(latest["id"]))
        owner = self.supervisor("handback-claim", *restage, "--holder", "codex:cloud")["owner"]
        self.assertEqual((owner["holder"], owner["generation"], owner["state"]), ("codex:cloud", 4, "active"))
        self.assertEqual(self.supervisor("inbox", "--unacked"), pending)

    def test_scoped_handback_stops_at_verified_provider_reset(self):
        _, attempt, reset = self.verified_takeover()
        observed = scoped_quota(20, True, reset + 3600)
        observed["rateLimits"]["secondary"] = {"usedPercent": 5, "windowDurationMins": 300, "resetsAt": reset}
        self.watch_verified_observation(observed)
        recovered = self.signals()[-1]
        self.save_checkpoint(2, 0)
        handback = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", "1", "--approve")
        stage = ("handback-stage", *handback, "--holder", "local-supervisor",
                 "--pending", "preserve", "--recovery-signal", str(recovered["id"]))
        claim = ("handback-claim", *handback, "--holder", "codex:cloud")

        def assert_reset_fenced(command):
            owner = self.supervisor("owner")
            journal = self.supervisor("journal")
            for boundary in ("insert", "commit"):
                with self.subTest(command=command[0], boundary=boundary):
                    result = subprocess.run(
                        [sys.executable, "-B", "-c",
                         "import runpy, sys; runpy.run_path(sys.argv[1])['run_delayed_signal'](*sys.argv[2:4], sys.argv[4:])",
                         __file__, boundary, str(reset), *command],
                        env=self.env, capture_output=True, text=True, timeout=5,
                    )
                    self.assertEqual(result.returncode, 4, result.stderr)
                    self.assertIn("verified provider reset", result.stderr)
                    self.assertEqual(self.supervisor("owner"), owner)
                    self.assertEqual(self.supervisor("journal"), journal)

        assert_reset_fenced(stage)
        self.supervisor(*stage)
        assert_reset_fenced(claim)
        self.assertEqual(self.supervisor(*claim)["owner"]["generation"], 3)

    def test_scoped_watch_refreshes_provider_expired_recovery_before_staging(self):
        episode, attempt, reset = self.verified_takeover()
        self.watch_verified_observation(scoped_quota(20, True, reset))
        first = self.signals()[-1]
        db_path = Path(self.env["HOS_SUPERVISOR_STATE_DIR"]) / "supervisor.db"
        with contextlib.closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE journal SET detail=json_set(detail,'$.observation_expires_at',?) "
                       "WHERE event='signal' AND json_extract(detail,'$.id')=?",
                       (int(time.time()), first["id"]))
        self.watch_verified_observation(scoped_quota(20, True, reset + 3600))
        _, previous, renewed = self.signals()
        self.assertEqual(previous, first)
        self.assertEqual(renewed["kind"], "quota_recovered")
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            self.assertEqual(db.execute("SELECT signal_id, exhausted_id FROM quota_recoveries ORDER BY signal_id").fetchall(),
                             [(first["id"], episode), (renewed["id"], episode)])
        self.save_checkpoint(2, 0)
        handback = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", "1", "--approve")
        self.supervisor("handback-stage", *handback, "--holder", "local-supervisor",
                        "--pending", "preserve", "--recovery-signal", str(renewed["id"]))
        self.assertEqual(self.supervisor("handback-claim", *handback, "--holder", "codex:cloud")["owner"]["generation"], 3)

    def test_scoped_watch_renews_expired_recovery_after_audited_handback_abort(self):
        episode = self.start_episode()
        attempt = self.supervisor("activation-reserve", "--source", "codex", "--verified-feed",
                                  "--cloud-holder", "codex:cloud", "--local-holder", "local-supervisor",
                                  "--generation", "1", "--signal-id", str(episode),
                                  "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')["attempt"]
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.supervisor("activation-finalize", "--receipt",
                        json.dumps(dict(receipt, outcome="ready", terminal="t9")))
        self.env.update(HOS_SUPERVISOR_ID="codex:cloud", HOS_SUPERVISOR_GEN="1")
        later = int(time.time()) + 7200
        self.watch_verified_observation(scoped_quota(20, True, later))
        exhausted, original_recovery = self.signals()
        self.assertEqual(exhausted["id"], episode)

        checkpoint = {"repository": "team/hos", "revision": "a" * 40, "plan": {"path": "PLAN.md", "sha256": "a" * 64},
                      "tasks": [], "assignments": [], "pending_decisions": [], "evidence": []}
        self.supervisor("handover-save", "--holder", "local-supervisor", "--generation", "2",
                        "--expect-sequence", "0", input_data=json.dumps(checkpoint))
        handback = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", "1", "--approve")
        self.supervisor("handback-stage", *handback, "--holder", "local-supervisor",
                        "--pending", "preserve", "--recovery-signal", str(original_recovery["id"]))
        state = Path(self.env["HOS_SUPERVISOR_STATE_DIR"])
        with contextlib.closing(sqlite3.connect(state / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET ts=ts-25200")
            db.execute("UPDATE activations SET created=created-25200, updated=updated-25200")
        with self.assertRaises(subprocess.CalledProcessError) as expired:
            self.supervisor("handback-claim", *handback, "--holder", "codex:cloud")
        self.assertEqual(expired.exception.returncode, 4)
        self.supervisor("handback-abort", *handback, "--holder", "local-supervisor")
        status = ("quota-status", "--source", "codex", "--include-signal", "--for-recovery",
                  "--require-recovery-authority")
        self.assertEqual(self.supervisor(*status)["status"], "unknown")

        core = "b" * 32
        checkout = str(self.scope.parent)
        argv = ["/opt/hos/hos", "agent", checkout]
        launches = state / "launches"
        launches.mkdir()
        (launches / f"{attempt['id']}.json").write_text(json.dumps(dict(
            receipt, core=core, phase="submitted", argv=argv, root=checkout, terminal="t9")))
        proof = {"id": attempt["id"], "holder": "local-supervisor", "launch_generation": 2, "generation": 3,
                 "terminal": "t9", "core": core, "cwd": checkout,
                 "argv_sha256": hashlib.sha256(json.dumps(argv, separators=(",", ":")).encode()).hexdigest()}
        self.supervisor("activation-rebind", "--proof", json.dumps(proof))
        renewable = self.supervisor(*status)
        self.assertEqual((renewable["status"], renewable["signal_id"]), ("exhausted", episode))
        observed_receipt = ("--expect-superseded-recovery", str(original_recovery["id"]))
        self.assertEqual(renewable["supersedes_recovery"], original_recovery["id"])
        self.assertEqual(self.supervisor("quota-status", "--source", "codex", "--for-recovery")["status"], "unknown")
        replacement = ("signal", "--source", "codex", "--kind", "quota_recovered", "--dedupe", f"ok|{episode}",
                       "--expect-exhausted", str(episode), "--expect-holder", "codex:cloud", "--expect-generation", "1")
        self.assertEqual(self.supervisor(*replacement, *observed_receipt, "--account-scope", "0" * 64), {"stale": True})
        self.assertEqual(self.supervisor(*replacement, "--account-scope", renewable["account_scope"]), {"stale": True})

        self.watch_verified_observation(scoped_quota(20, True, later))
        _, historical, renewed = self.signals()
        self.assertEqual(historical["id"], original_recovery["id"])
        self.assertEqual(renewed["kind"], "quota_recovered")
        last_signal = [event for event in self.supervisor("journal") if event["event"] == "signal"][-1]
        self.assertEqual(json.loads(last_signal["detail"])["supersedes_recovery_id"], original_recovery["id"])
        self.assertEqual(self.supervisor(*replacement, *observed_receipt, "--account-scope", renewable["account_scope"]),
                         {"stale": True})
        with contextlib.closing(sqlite3.connect(state / "supervisor.db")) as db, db:
            db.execute("UPDATE signals SET ts=ts-25200")
            db.execute("UPDATE activations SET created=created-25200, updated=updated-25200")
        self.assertEqual(self.supervisor(*status)["supersedes_recovery"], renewed["id"])
        self.assertEqual(self.supervisor(*replacement, *observed_receipt, "--account-scope", renewable["account_scope"]),
                         {"stale": True})
        self.watch_verified_observation(scoped_quota(20, True, later))
        _, _, _, renewed = self.signals()
        self.assertEqual(self.supervisor("owner")["generation"], 3)
        self.supervisor("handover-save", "--holder", "local-supervisor", "--generation", "3",
                        "--expect-sequence", "1", input_data=json.dumps(checkpoint))
        handback = ("--attempt", attempt["id"], "--generation", "3", "--checkpoint-sequence", "2", "--approve")
        self.supervisor("handback-stage", *handback, "--holder", "local-supervisor",
                        "--pending", "preserve", "--recovery-signal", str(renewed["id"]))
        owner = self.supervisor("handback-claim", *handback, "--holder", "codex:cloud")["owner"]
        self.assertEqual((owner["holder"], owner["generation"], owner["state"]), ("codex:cloud", 4, "active"))

    def test_scoped_recovery_survives_watcher_kill_and_overlapping_duplicate(self):
        episode = self.start_episode()
        exhausted = self.supervisor("quota-status", "--source", "codex", "--include-signal",
                                    "--require-recovery-authority")
        reset = exhausted["detail"]["windows"]["primary"]["resetsAt"]
        attempt = self.supervisor("activation-reserve", "--source", "codex", "--cloud-holder", "codex:cloud",
                                  "--local-holder", "local-supervisor", "--generation", "1",
                                  "--signal-id", str(episode),
                                  "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')["attempt"]
        receipt = {key: attempt[key] for key in ("id", "project", "generation", "local_holder", "backend", "profile")}
        self.supervisor("activation-finalize", "--receipt",
                        json.dumps(dict(receipt, outcome="ready", terminal="fixture-local")))
        before_owner = self.supervisor("owner")
        self.supervisor("report", "--worker", "local-reviewer", "--id", "fixture-pending", "--text", "keep this report")
        pending = self.supervisor("inbox", "--unacked")
        self.env.update(HOS_SUPERVISOR_ID="codex:cloud", HOS_SUPERVISOR_GEN="1")
        recovery = poll(1, scoped_quota(20, True, reset))
        overlap_path = self.socket.with_name("overlap.sock")
        overlap_started = threading.Event()
        release_overlap = threading.Event()

        def finish_duplicate_bracket():
            overlap_started.set()
            if not release_overlap.wait(5):
                raise TimeoutError("test did not release the overlapping quota bracket")
            return recovery[3]

        def watch_recovery(mode, path):
            return [sys.executable, "-B", "-u", "-c",
                    "import runpy, sys; runpy.run_path(sys.argv[1])['observe_recovery_write'](sys.argv[2], sys.argv[3:])",
                    __file__, mode, *self.watch_command(test_interval=False, path=path)[2:]]

        with self.server({**recovery, 3: finish_duplicate_bracket}, path=overlap_path) as duplicate_reads:
            with subprocess.Popen(watch_recovery("overlap", overlap_path), env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as duplicate:
                try:
                    self.assertTrue(overlap_started.wait(5), "second watcher did not start its authorized bracket")
                    with self.server(recovery) as first_reads, subprocess.Popen(
                            watch_recovery("crash", self.socket), env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True) as watcher:
                        try:
                            self.assertTrue(select.select([watcher.stdout], [], [], 5)[0],
                                            "first watcher did not reach the post-commit boundary")
                            line = watcher.stdout.readline()
                            self.assertTrue(line, "first watcher exited before committing recovery")
                            committed = json.loads(line)
                            self.assertIs(committed["duplicate"], False)
                            recovery_id = committed["id"]
                            watcher.kill()
                            self.assertEqual(watcher.wait(timeout=5), -signal.SIGKILL)
                        finally:
                            if watcher.poll() is None:
                                watcher.kill()
                                watcher.wait(timeout=5)
                    self.check_reads(first_reads, 1)
                    release_overlap.set()
                    stdout, stderr = duplicate.communicate(timeout=5)
                    self.assertEqual(stderr, "")
                    self.assertEqual(json.loads(stdout), {"stale": True})
                    self.assertEqual(duplicate.returncode, 0)
                finally:
                    release_overlap.set()
                    if duplicate.poll() is None:
                        duplicate.kill()
                        duplicate.wait(timeout=5)
        self.check_reads(duplicate_reads, 1)

        with self.server(recovery) as restarted_reads:
            self.run_watch(status=1, reason="owner_changed")
        self.assertEqual(restarted_reads, [])
        rows = self.signals()
        self.assertEqual([(row["id"], row["kind"]) for row in rows],
                         [(episode, "quota_exhausted"), (recovery_id, "quota_recovered")])
        self.assertEqual(rows[1]["dedupe_key"], f"ok|{episode}")
        with contextlib.closing(sqlite3.connect(Path(self.env["HOS_SUPERVISOR_STATE_DIR"]) / "supervisor.db")) as db:
            self.assertEqual(db.execute("SELECT signal_id, exhausted_id FROM quota_recoveries").fetchall(),
                             [(recovery_id, episode)])
            bindings = db.execute("SELECT signal_id, scope FROM quota_account_evidence ORDER BY signal_id").fetchall()
            self.assertEqual(bindings, [(episode, exhausted["account_scope"]), (recovery_id, exhausted["account_scope"])])
        self.assertEqual(self.supervisor("owner"), before_owner)
        self.assertEqual(self.supervisor("inbox", "--unacked"), pending)

        checkpoint = {"repository": "team/hos", "revision": "a" * 40, "plan": {"path": "PLAN.md", "sha256": "a" * 64},
                      "tasks": [], "assignments": [], "pending_decisions": [], "evidence": []}
        self.supervisor("handover-save", "--holder", "local-supervisor", "--generation", "2",
                        "--expect-sequence", "0", input_data=json.dumps(checkpoint))
        handback = ("--attempt", attempt["id"], "--generation", "2", "--checkpoint-sequence", "1", "--approve")
        self.supervisor("handback-stage", *handback, "--holder", "local-supervisor",
                        "--pending", "preserve", "--recovery-signal", str(recovery_id))
        claimed = self.supervisor("handback-claim", *handback, "--holder", "codex:cloud")["owner"]
        self.assertEqual((claimed["holder"], claimed["generation"], claimed["state"]), ("codex:cloud", 3, "active"))
        self.assertEqual(self.supervisor("inbox", "--unacked"), pending)
        new_exhaustion = poll(1, scoped_quota(100, False, reset + 3600))
        self.env["HOS_SUPERVISOR_GEN"] = "3"
        with self.server({**new_exhaustion, 4: [{"method": "account/login/completed"}]}):
            self.run_watch(status=1, reason="account_changed")
        later = self.supervisor("quota-status", "--source", "codex", "--include-signal")
        self.assertEqual(later["owner_pin"], {"holder": "codex:cloud", "generation": 3})
        self.assertGreater(later["signal_id"], recovery_id)
        self.env["HOS_SUPERVISOR_GEN"] = "1"
        with self.server(recovery) as retired_reads:
            self.run_watch(status=1, reason="owner_changed")
        self.assertEqual(retired_reads, [])
        signals = self.signals()
        self.assertEqual(signals[:-1], rows)
        self.assertEqual((signals[-1]["id"], signals[-1]["kind"]), (later["signal_id"], "quota_exhausted"))

    def test_routing_ready_retry_does_not_authorize_transferred_owner(self):
        self.supervisor("init", "--holder", "codex:cloud")
        self.env.update(HOS_SUPERVISOR_ID="codex:cloud", HOS_SUPERVISOR_GEN="1")

        def transferred():
            self.supervisor("transfer", "--to", "codex:replacement")
            return [reply(3, active_session()), routing_ready()]

        snapshot = scoped_quota(100, False)
        with self.server({**poll(1, snapshot), 3: transferred, **poll(4, snapshot)}) as received:
            self.run_watch()
        self.check_reads(received, 2)
        self.assertEqual(self.signals(), [])

    def test_scoped_watch_rejects_another_scope_before_reading_any_account(self):
        self.start_episode()
        self.scope.write_text(json.dumps({"userId": USER, "workspaceAccountId": "foreign-workspace"}))
        with self.server({}) as received:
            self.run_watch(status=1, reason="quota_scope_mismatch", test_interval=False)
            self.assertEqual(received, [])
        self.assertEqual([row["kind"] for row in self.signals()], ["quota_exhausted"])

    def test_scoped_activation_uses_scoped_evidence_and_refuses_unscoped_recovery(self):
        self.supervisor("init", "--holder", "codex:cloud")
        legacy = self.supervisor("signal", "--source", "codex", "--kind", "quota_exhausted")["id"]
        with self.server({**poll(1, scoped_quota(100, False)),
                          4: [{"method": "account/login/completed"}]}):
            self.run_watch(status=1, reason="account_changed")
        _, scoped = self.signals()
        plan = self.supervisor("activation-plan", "--source", "codex", "--cloud-holder", "codex:cloud",
                               "--local-holder", "local-supervisor", "--generation", "1",
                               "--lanes", '{"gpu":{"state":"ready","profile":"q8","qualified":true}}')
        self.assertNotEqual(scoped["id"], legacy)
        self.assertEqual(plan["signal_id"], scoped["id"])
        pin = ("--source", "codex", "--expect-holder", "codex:cloud", "--expect-generation", "1")
        self.assertEqual(self.supervisor("signal", *pin, "--kind", "quota_recovered",
                                         "--expect-exhausted", str(scoped["id"])), {"stale": True})
        self.assertEqual(self.supervisor("signal", *pin, "--kind", "quota_exhausted",
                                         "--account-scope", "d" * 64), {"stale": True})
        self.assertEqual(len(self.signals()), 2)

    def test_scoped_watch_requires_managed_owner(self):
        with self.server({}) as received:
            self.run_watch(status=1, reason="owner_required", test_interval=False)
            self.assertEqual(received, [])
