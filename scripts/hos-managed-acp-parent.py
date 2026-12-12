"""Owner-checked parent boundary for a private managed ACP pipe.

The caller owns broker_call and broker_finished. Keep these functions and
all native handles private to the parent. Operator approval remains a
separate hos-supervisor action-approve before delivery.
"""

import hashlib
import json
from pathlib import Path
import re
import subprocess as sp


SCOPE_FIELDS = ("worker", "session", "invocation", "execution")
IDENTITY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
WORKER = re.compile(r"([a-f0-9]{32}):(t[0-9a-z]+)")
HEX_ID = re.compile(r"[a-f0-9]{32}")


def require_separate_workspace(worktree, *protected):
    """Keep operator executables and state outside the worker's writable mount."""
    for value in protected:
        path = Path(value)
        if (not path.is_absolute() or path.is_relative_to(worktree)
                or path.resolve().is_relative_to(worktree)):
            raise ValueError("Managed Chat runtime, operator state and worktree must be separate")


def operator_environment(environ):
    keys = ("HOME", "LANG", "LC_ALL", "HC_SOCKET", "HC_SESSION", "HC_TERMINAL_ID",
            "HOS_SUPERVISOR_STATE_DIR", "HOS_SUPERVISOR_POLICY", "HOS_SUPERVISOR_AUTO_FAILOVER")
    return {**{key: environ[key] for key in keys if key in environ}, "PATH": "/usr/bin:/bin"}


def supervisor_authority_paths(environ):
    state = Path(environ.get("HOS_SUPERVISOR_STATE_DIR") or Path.home() / ".local/state/hos/supervisor")
    return (state, *(state / f"supervisor.db{suffix}" for suffix in ("", "-journal", "-wal", "-shm")))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def action_identity(kind, scope, text=None):
    if kind not in ("send", "interrupt") or set(scope) != set(SCOPE_FIELDS):
        raise ValueError("a managed ACP action needs the exact execution scope and kind")
    payload = dict(scope, kind=kind)
    if kind == "send":
        if not isinstance(text, str) or not text.strip() or text.lstrip().startswith("/") or "\0" in text or len(text.encode()) > 24000:
            raise ValueError("managed ACP Send needs bounded non-command text")
        payload["message_sha256"] = hashlib.sha256(text.encode()).hexdigest()
    elif text is not None:
        raise ValueError("managed ACP Stop takes no message")
    return {"kind": kind, "target": "execution:" + digest(scope), "payload_sha256": digest(payload)}


class ManagedActions:
    def __init__(self, *, project, holder, generation, worker, worktree, revision, model, agent,
                 native, controller, broker_call, broker_finished, harness="opencode"):
        target = WORKER.fullmatch(worker)
        if (target is None or project == "default" or not IDENTITY.fullmatch(project) or not IDENTITY.fullmatch(holder)
                or type(generation) is not int or not 1 <= generation <= 2**63 - 1):
            raise ValueError("managed ACP needs an exact Herdr worker and a named project owner")
        self.project, self.holder, self.generation = project, holder, generation
        self.pin = ("--holder", holder, "--generation", str(generation))
        self.worker, self.worktree, self.revision = worker, str(Path(worktree).resolve(strict=True)), revision
        self.core, self.address = target.groups()
        self.native, self.controller = native, controller
        self.broker_call, self.broker_finished = broker_call, broker_finished
        self.controller("check", *self.pin)
        self.terminal = self.native_identity()
        broker = self.broker_call("scope", None)
        expected = {"worker": worker, "worktree": self.worktree, "revision": self.revision, "model": model, "agent": agent}
        if not isinstance(broker, dict) or any(broker.get(key) != value for key, value in expected.items()):
            raise RuntimeError("private broker does not match the pinned worker, checkout and local model role")
        session_patterns = {"opencode": r"ses_[0-9A-Za-z]+", "pi": r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}"}
        if harness not in session_patterns or broker.get("harness", "opencode") != harness:
            raise RuntimeError("private broker does not match the pinned harness")
        self.session = broker.get("session")
        self.invocation = broker.get("invocation")
        if (not isinstance(self.session, str) or not re.fullmatch(session_patterns[harness], self.session)
                or not isinstance(self.invocation, str) or not HEX_ID.fullmatch(self.invocation)):
            raise RuntimeError("private broker did not return valid native session and invocation IDs")

    def native_identity(self):
        def core():
            return self.native("server", "status", "--json")["core"]["id"]

        if core() != self.core:
            raise RuntimeError("private ACP worker belongs to a different Herdr core")
        terminal = self.native("get", self.address, "--json")
        labels = terminal.get("labels") or {}
        pid = terminal.get("pid")
        if ((terminal.get("address"), terminal.get("state"), terminal.get("cwd")) != (self.address, "live", self.worktree)
                or labels.get("hos-project") != self.project or labels.get("hos-managed-acp") != "1"
                or type(pid) is not int or pid < 1 or core() != self.core):
            raise RuntimeError("Herdr terminal is not the selected managed ACP worker")
        return self.core, self.address, pid, self.worktree

    def scope(self, execution):
        if not isinstance(execution, str) or not HEX_ID.fullmatch(execution):
            raise ValueError("managed ACP needs an exact execution ID")
        return {"worker": self.worker, "session": self.session, "invocation": self.invocation, "execution": execution}

    def approval(self, kind, execution, text=None):
        """Return the immutable fields an operator can supply to action-approve."""
        return action_identity(kind, self.scope(execution), text)

    def resolve(self, action, outcome, reference=None):
        args = ("--reference", reference) if reference is not None else ()
        return self.controller("action-resolve", action, *self.pin, "--outcome", outcome, *args)

    def execute(self, action, kind, execution, text=None):
        if not isinstance(action, str) or not IDENTITY.fullmatch(action):
            raise ValueError("managed ACP needs a named approved action")
        scope = self.scope(execution)
        identity = action_identity(kind, scope, text)
        grant = self.controller("action-reserve", action, *self.pin, "--kind", identity["kind"],
                                "--target", identity["target"], "--payload-sha256", identity["payload_sha256"])
        expected = dict(identity, id=action, project=self.project, holder=self.holder, generation=self.generation)
        row = grant.get("action")
        if not isinstance(row, dict) or any(row.get(key) != value for key, value in expected.items()):
            raise RuntimeError("controller did not return the exact managed ACP reservation")
        if grant.get("granted") is False:
            return row
        if grant.get("granted") is not True or row.get("state") != "reserved":
            raise RuntimeError("controller did not grant managed ACP delivery")
        try:
            if self.native_identity() != self.terminal:
                raise RuntimeError("selected native ACP worker changed")
            if kind == "interrupt":
                before = self.broker_call("status", scope)
                if before.get("execution") != execution or before.get("state") != "running":
                    raise RuntimeError("approved execution is no longer running")
        except (AttributeError, KeyError, ValueError, RuntimeError, OSError, sp.SubprocessError):
            return self.resolve(action, "absent")

        try:
            outcome = self.deliver(kind, scope, text)
            if self.native_identity() != self.terminal:
                raise RuntimeError("selected native ACP worker changed during delivery")
        except (AttributeError, KeyError, ValueError, RuntimeError, OSError, sp.SubprocessError):
            outcome = "unknown"
        reference = f"acp:{self.invocation}:{execution}:{kind}" if outcome == "applied" else None
        return self.resolve(action, outcome, reference)

    def deliver(self, kind, scope, text):
        execution = scope["execution"]
        if kind == "send":
            receipt = self.broker_call("prompt", dict(scope, text=text))
            if receipt.get("execution") != execution or receipt.get("state") != "starting":
                raise RuntimeError("broker did not acknowledge the exact Send admission")
            return "applied"

        receipt = self.broker_call("stop", scope)
        if (receipt.get("execution") == execution and receipt.get("replay") is True
                and receipt.get("state") in ("draining", "finished") and receipt.get("stop_sent") is False):
            return "absent"
        if (receipt.get("execution") != execution or receipt.get("state") != "stopping"
                or receipt.get("stop_sent") is not True or receipt.get("replay") is not False):
            raise RuntimeError("broker did not acknowledge a fresh exact Stop delivery")
        finished = self.broker_finished(execution)
        if (any(finished.get(key) != val for key, val in scope.items())
                or type(receipt.get("request")) is not int or finished.get("request") != receipt["request"]
                or finished.get("state") != "finished" or finished.get("stopReason") != "cancelled"
                or finished.get("native_reply") is not True or finished.get("retired") is not True):
            raise RuntimeError("broker did not prove exact native cancellation and retirement")
        return "applied"
