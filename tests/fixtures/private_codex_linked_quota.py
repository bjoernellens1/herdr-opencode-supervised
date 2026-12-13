"""Private quota observer for the opt-in native Codex handback fixture."""

from contextlib import contextmanager
import hashlib
from itertools import count
import json
import os
import runpy
import socket
import socketserver
import stat
import struct
import subprocess
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from private_codex_attested_resume import CLOUD, LOCAL, PROJECT, ROOT, SCRIPTS, require

ACCOUNT_DIR = ROOT / "quota-account"
SCOPE_FILE = ACCOUNT_DIR / "expected-scope.json"


@contextmanager
def native_socket(trial):
    runtime = ACCOUNT_DIR / "runtime"
    runtime.mkdir(mode=0o700)
    alias = ACCOUNT_DIR / "control.sock"
    daemon = subprocess.Popen(
        ["/codex", "app-server", "--listen", f"unix://{alias}"], cwd=trial.repo,
        env={**trial.env, "XDG_RUNTIME_DIR": str(runtime)}, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 15
        while daemon.poll() is None and time.monotonic() < deadline:
            try:
                path = alias.resolve(strict=True)
                info = path.lstat()
            except FileNotFoundError:
                time.sleep(0.05)
            else:
                require((path.is_relative_to(ACCOUNT_DIR) or path.is_relative_to("/tmp"))
                        and info.st_uid == os.geteuid() and stat.S_ISSOCK(info.st_mode),
                        "native Codex account socket was outside the private runtime")
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(2)
                    peer.connect(str(path))
                    identity = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    pid, uid, _ = struct.unpack("3i", identity)
                    require((pid, uid) == (daemon.pid, os.geteuid())
                            and os.path.samestat(info, path.lstat()),
                            "private account socket did not belong to the exact App Server")
                yield path
                return
        raise RuntimeError("native Codex account socket did not become ready")
    finally:
        if daemon.poll() is None:
            daemon.terminate()
            try:
                daemon.wait(timeout=2)
            except subprocess.TimeoutExpired:
                daemon.kill()
                daemon.wait(timeout=2)
        alias.unlink(missing_ok=True)


class LinkedQuota:
    def __init__(self, path):
        self.path = path
        self.hook = runpy.run_path(str(SCRIPTS / "hos-quota-hook"))
        self.scope = self.hook["read_codex_account_scope"](SCOPE_FILE)
        self.digest = hashlib.sha256(json.dumps([PROJECT, *self.scope]).encode()).hexdigest()
        self.session = None

    def attest(self):
        try:
            with self.hook["codex_account_connection"](
                    self.path, "hos_private_linked_handback", strict_account_notices=True) as connection:
                self.session, payload = self.hook["poll_scoped_codex"](connection, count(1), self.scope, self.session)
        except self.hook["CodexAccountError"] as exc:
            raise RuntimeError(f"private Codex account attestation failed: {exc}") from None
        require(self.hook["scoped_observation_deadline"](payload, time.time()) is not None
                and payload["result"]["ordinaryUsageAllowed"] is True,
                "same-account quota is unavailable for the synthetic exhaustion episode")
        return self.hook["codex_snapshot"](payload)

    def exhaust(self, trial):
        snapshot = self.attest()
        windows = {key: {field: value[field] for field in ("resetsAt", "windowDurationMins")}
                   for key in ("primary", "secondary") if (value := snapshot[key]) is not None}
        detail = {"windows": windows, "exhausted": [next(iter(windows))], "reached": "rate_limit_reached"}
        return trial.controller("signal", "--source", "codex", "--kind", "quota_exhausted",
                                "--dedupe", "fixture-exhaustion", "--expect-holder", CLOUD,
                                "--expect-generation", "1", "--account-scope", self.digest,
                                "--detail", json.dumps(detail))

    def recover(self, trial, exhausted):
        local = trial.controller("owner")
        require(tuple(local[key] for key in ("project", "holder", "generation", "state", "pending_holder"))
                == (PROJECT, LOCAL, 2, "active", None), "private local actor did not own generation 2")
        namespace = self.hook["watch_scoped_codex"].__globals__
        poll = namespace["poll_scoped_codex"]
        cycles = []

        def same_session(connection, request_ids, scope, session):
            require(scope == self.scope and session is None, "watcher exceeded the one scoped poll")
            return poll(connection, request_ids, scope, self.session)

        def stop_after_poll(interval):
            cycles.append(interval)
            raise KeyboardInterrupt

        clock = SimpleNamespace(monotonic=time.monotonic, time=time.time, sleep=stop_after_poll)
        env = dict(trial.env, HOS_SUPERVISOR_PROJECT=PROJECT, HOS_SUPERVISOR_ID=CLOUD,
                   HOS_SUPERVISOR_GEN="1", HOS_SUPERVISOR_POLICY="auto-failover")
        with patch.dict(os.environ, env, clear=True), patch.dict(
                namespace, {"time": clock, "poll_scoped_codex": same_session}):
            require(self.hook["watch_scoped_codex"](self.path, SCOPE_FILE) == 0
                    and cycles == [self.hook["ACCOUNT_POLL_SECONDS"]],
                    "private account watcher did not complete one exact scoped poll")
        require(trial.controller("owner") == local, "watcher changed the active local owner")
        signals = trial.controller("signals", "--source", "codex")
        require(len(signals) == 2 and signals[0]["id"] == exhausted["id"]
                and signals[1]["kind"] == "quota_recovered"
                and signals[1]["dedupe_key"] == f"ok|{exhausted['id']}",
                "watcher did not record exactly one linked quota recovery")
        status = trial.controller("quota-status", "--source", "codex", "--include-signal",
                                  "--require-recovery-authority")
        require(status.get("status") == "ok" and status.get("signal_id") == signals[1]["id"]
                and status.get("account_scope") == self.digest,
                "recovery did not persist the original account scope")
        return signals[1]


def provider_free_check(trial, *, worker=None):
    script = runpy.run_path("/hos/tests/test_codex_account_binding.py")
    scope = (script["USER"], script["WORKSPACE"])
    SCOPE_FILE.write_text(json.dumps(dict(zip(("userId", "workspaceAccountId"), scope))))
    hook = runpy.run_path(str(SCRIPTS / "hos-quota-hook"))
    with native_socket(trial) as path, hook["codex_account_connection"](
            path, "hos_private_linked_check", strict_account_notices=True) as connection:
        try:
            hook["codex_active_session"](connection, 1, scope)
        except hook["CodexAccountError"] as exc:
            require(str(exc) == "account_unavailable", "credentials-free native account check failed unexpectedly")
        else:
            raise RuntimeError("credentials-free native Codex reported an active account")
    path = ACCOUNT_DIR / "scripted.sock"
    with socketserver.UnixStreamServer(str(path), script["ScriptedAppServer"]) as server:
        server.invalid_upgrade = False
        server.received = []
        server.responses = {0: [script["reply"](0, {}), script["routing_ready"]()],
                            **script["poll"](1, script["scoped_quota"](30, True))}
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            quota = LinkedQuota(path)
            quota.attest()
            trial.controller("init", "--holder", CLOUD)
            trial.save(CLOUD, 1, 0)
            claimed, _, sequence = trial.claim_handback(
                "00000000-0000-4000-8000-000000000001", None, quota=quota, worker=worker)
            require(tuple(claimed["owner"][key] for key in ("holder", "generation", "state", "pending_holder"))
                    == (CLOUD, 3, "active", None) and sequence == 2,
                    "private scripted recovery did not return authority to the selected owner")
        finally:
            server.shutdown()
            thread.join(timeout=2)
    path.unlink()
    return {"native_socket_refused_missing_account": True, "scripted_same_ledger_recovery": True,
            "explicit_private_handback_generation": 3}
