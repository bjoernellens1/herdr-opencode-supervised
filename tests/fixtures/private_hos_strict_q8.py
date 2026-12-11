#!/usr/bin/env python3
"""Verify one constrained native cancellation, send or rebind through the installed Q8 gateway."""

import argparse
from contextlib import ExitStack, closing, contextmanager, suppress
from http.server import BaseHTTPRequestHandler
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import shutil
import socket
import socketserver
import sqlite3
import subprocess as sp
import sys
import tempfile
import threading
import time
import uuid

from native_opencode_readiness import marker_ready
import private_hos_activation as activation
from private_hos_activation import CLOUD, DELEGATION_SCOPE, LOCAL, PROJECT, SCRIPTS, StaticGateway, load_launcher, probe
from private_hos_continuation import contains_json_object, scripted_stream
from private_hos_handback import save_checkpoint
from private_hos_managed_q8_gateway import InstalledLane, gpu_receipts_after, metric_boundary, private_environment, require, sha
from private_hos_running_worker_handback import actor, json_bytes, wait_for
from private_hos_scoped_q8_worker import native_export
from private_hos_send_recovery import MESSAGE as SEND_MARKER, START as SEND_START, setup as setup_send_target

ROOT = SCRIPTS.parent
CHAT = "/v1/chat/completions"
SCOPED_PREFIX = "hos-scope_"
PLUGIN = "hos-strict-scoped-gpu"
MANAGED = {SCOPED_PREFIX + name for name in ("hos_spawn", "hos_send", "hos_cancel", "hos_rebind")}


def strict_schemas(payload, schemas):
    tools = payload.get("tools", [])
    require(isinstance(tools, list), "tool declarations are malformed")
    selected, strict = {}, set()
    for spec in tools:
        function = spec.get("function") or {}
        name = function.get("name", "")
        if function.get("strict") is True:
            strict.add(name)
        if name.startswith(SCOPED_PREFIX):
            require(name not in selected and spec.get("type") == "function", "duplicate or malformed scoped schema")
            selected[name] = function
    if not selected:
        require(not tools, "request offered tools without the approved scoped schemas")
        return False
    require(set(selected) == strict == set(schemas) == MANAGED, "wrong set of strict scoped tools on the wire")
    require(all(selected[name].get("parameters") == {**schema, "additionalProperties": False}
                for name, schema in schemas.items()), "one of the four wire schemas differs from the real HOS MCP schema")
    return True


class WireGateway(BaseHTTPRequestHandler):
    """Owner-only Unix wire witness. The installed gateway receives the same body bytes."""

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path not in ("/v1/models", "/hos/status"):
            return self.send_error(404)
        self.forward(None)

    def do_POST(self):
        state = self.server
        try:
            size = int(self.headers.get("Content-Length", 0))
            require(self.path == CHAT and self.headers.get("Transfer-Encoding") is None and 1 <= size <= 256 * 1024,
                    "unexpected request route or framing")
            raw = self.rfile.read(size)
            require(len(raw) == size, "incomplete request body")
            payload = json.loads(raw)
            with state.guard:
                require(state.schemas is not None and payload.get("model") == "hos-qwen4"
                        and len(state.forwarded) < 3, "request preceded approval or exceeded the request budget")
                is_primary = strict_schemas(payload, state.schemas)
                previous = sum(item["strict_scoped"] == is_primary for item in state.forwarded)
                require(previous < (2 if is_primary else 1), "unexpected repeated primary or auxiliary request")
                if is_primary:
                    require(payload.get("stream") is True and sum(
                        state.prompt in str(message.get("content", "")) for message in payload["messages"]
                        if message["role"] == "user") == 1, "unexpected primary request or user prompt")
                    results = [message["content"] for message in payload["messages"] if message["role"] == "tool"]
                    require(len(results) == previous, "unexpected tool result count on the wire")
                    if previous:
                        receipt = state.read_receipt()
                        require(contains_json_object(results, receipt),
                                "the follow-up request did not carry the exact durable tool receipt")
                state.forwarded.append({"sha256": sha(raw), "bytes": size, "strict_scoped": is_primary})
        except (OSError, RuntimeError, TypeError, ValueError, AttributeError, KeyError, sp.SubprocessError) as error:
            state.errors.append(str(error))
            self.send_error(400, "private strict wire check failed")
            return
        try:
            self.forward(raw)
        except (OSError, http.client.HTTPException) as error:
            state.errors.append(f"gateway stream failed: {error}")
            self.close_connection = True

    def forward(self, body):
        upstream = http.client.HTTPConnection("127.0.0.1", self.server.upstream, timeout=self.server.seconds)
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            upstream.request(self.command, self.path, body, headers)
            with upstream.getresponse() as response:
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() in ("content-type", "retry-after"):
                        self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                while chunk := response.read1(8192):
                    self.wfile.write(chunk)
                    self.wfile.flush()
        finally:
            upstream.close()


@contextmanager
def wire_gateway(path, seconds):
    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    with Server(str(path), WireGateway) as server:
        path.chmod(0o600)
        server.guard = threading.Lock()
        server.schemas, server.prompt = None, None
        server.seconds, server.upstream = seconds, 18090
        server.forwarded, server.errors = [], []
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=3)


def run_relay(binary, worktree, path):
    require({name for _, name in socket.if_nameindex()} == {"lo"} and not any(
        Path("/dev", name).exists() for name in ("kfd", "dri", "accel")), "private relay needs loopback and no accelerator nodes")
    relay = sp.Popen(["socat", "TCP4-LISTEN:18090,bind=127.0.0.1,reuseaddr,fork", f"UNIX-CONNECT:{path}"],
                    stdin=sp.DEVNULL)
    try:
        def ready():
            require(relay.poll() is None, "private socket relay failed to start")
            with suppress(OSError), socket.create_connection(("127.0.0.1", 18090), .1):
                return True
            return False

        wait_for(ready, "private socket relay was unavailable", seconds=3)
        return sp.run([binary, "--standalone", worktree]).returncode
    finally:
        relay.terminate()
        try:
            relay.wait(timeout=3)
        except sp.TimeoutExpired:
            relay.kill()
            relay.wait(timeout=3)


def setup_child(root, checkout, env, args, bridge):
    config_dir = Path(env["XDG_CONFIG_HOME"]) / "opencode"
    config_dir.mkdir(mode=0o700)
    config = json.loads((ROOT / "config/opencode.json").read_bytes())
    config["small_model"] = "hos-gpu/worker"
    del config["providers"]["hos-npu"]
    config["policies"] = [row for row in config["policies"] if row["resource"] != "hos-npu"]
    (config_dir / "opencode.json").write_text(json.dumps(config))
    (config_dir / "cli.json").write_text('{"highlights":false}\n')
    with Path(env["HOS_HOST_ENV"]).open("a") as host:
        host.write("\nHOS_OPENCODE_STRICT_SCOPED_GPU=1\n")
    # Only the actual standalone TUI is placed in the egress namespace. Native
    # launcher diagnostics, PID checks and normal HOS accelerator locks run outside it.
    shim = root / "bin/opencode"
    shim.unlink()
    isolated = [shutil.which("bwrap"), "--die-with-parent", "--unshare-net", "--ro-bind", "/", "/", "--dev", "/dev",
                "--bind", str(root), str(root), "--", sys.executable, "-B", str(Path(__file__).resolve()),
                "--relay", str(args.opencode), str(checkout), bridge.server_address]
    shim.write_text(f"#!/bin/sh\nif [ \"$#\" -eq 2 ] && [ \"$1\" = --standalone ]; then\n"
                    f"  [ \"$2\" = {shlex.quote(str(checkout))} ] || exit 64\n"
                    f"  exec {shlex.join(isolated)}\nfi\nexec {shlex.quote(str(args.opencode))} \"$@\"\n")
    shim.chmod(0o700)


class StrictTrial:
    def __init__(self, args, wire, lane=None):
        self.args, self.wire, self.lane = args, wire, lane
        self.kind = args.action
        self.tool = f"{SCOPED_PREFIX}hos_{self.kind}"
        self.nonce = uuid.uuid4().hex[:12]
        if self.kind == "rebind":
            return  # The controller supplies the generation before the turn.
        self.spawn_id, self.action_id = f"fixture-spawn-{self.nonce}", f"fixture-{self.kind}-{self.nonce}"
        self.params = {"action_id": self.action_id, "spawn_action_id": self.spawn_id}
        if self.kind == "send":
            self.params["text"] = SEND_MARKER
            self.answer = f"Accepted send {self.nonce}"
            self.prompt = (f"The operator approved sending one harmless marker to a disposable HOS test worker. "
                           f"Call {self.tool} exactly once with these arguments: {json.dumps(self.params)}. Use only this tool. "
                           f"After its applied receipt, reply with this exact line and stop: {self.answer}")
        else:
            self.answer = f"Accepted cancellation {self.nonce}"
            self.prompt = (f"The operator approved one cancellation of a disposable HOS test worker. Call {self.tool} exactly once "
                           f"with action_id {self.action_id} and spawn_action_id {self.spawn_id}. Use only this tool. "
                           f"After its applied receipt, reply with this exact line and stop: {self.answer}")

    def tool_receipt(self, row):
        require(row and row.get("state") == "applied", "the approved action lacks a durable applied receipt")
        if self.kind == "send":
            ref = re.fullmatch(r"[a-f0-9]{32}:t[0-9a-z]+:turn:([0-9]{1,20})", row["reference"])
            require(ref is not None and int(ref[1]) < 2**64, "the durable send lacks an exact native submission turn")
            return {**row, "delivery": {"submitted": True, "turn": int(ref[1])}}
        return row

    def prepare(self, root, checkout, env, gateway, _controller):
        self.checkout, self.gateway = checkout, gateway
        if self.kind == "send":
            setup_send_target(root, checkout, env, gateway, _controller)
        setup_child(root, checkout, env, self.args, self.wire)
        if gateway is not None:
            gateway.trial, gateway.forwarded_hashes = self, []
            home = Path(env["HOME"])
            lib = home / ".local/lib/herdr-opencode-supervised"
            lib.mkdir(mode=0o700, parents=True)
            for name in ("hos", "hos-activate", "hos-supervisor", "hos-mcp"):
                shutil.copy2(SCRIPTS / name, lib / name)
            (lib / PLUGIN).mkdir(mode=0o700)
            source = lib / PLUGIN / "index.js"
            shutil.copyfile(ROOT / "opencode-plugins" / PLUGIN / "index.js", source)
            source.chmod(0o600)
            config = home / ".config/hos/opencode-v2/opencode"
            config.mkdir(mode=0o700, parents=True)
            shutil.copyfile(Path(env["XDG_CONFIG_HOME"]) / "opencode/opencode.json", config / "opencode.json")
            activation.SCRIPTS = lib

    def verify(self, root, worker, env, native, controller, attempt):
        generation, terminal = attempt["generation"], attempt["terminal"]
        pin = ("--holder", LOCAL, "--generation", str(generation))
        parent = native("get", terminal, "--json")
        core = native("server", "status", "--json")["core"]["id"]
        require(generation == 2 and attempt["profile"] == "q8" and attempt["backend"] == "gpu"
                and f"{DELEGATION_SCOPE}={worker}" in parent["argv"] and marker_ready(parent), "activation scope or readiness differs")
        if self.kind == "rebind":
            return self.verify_rebind(root, worker, env, native, controller, attempt, parent, core)
        # Seed the ledger with a disposable unprivileged process observed on the
        # private native core. The approval, model tool call and native action are real.
        worktree_key = sha(os.fsencode(worker))
        labels = {"hos-project": PROJECT, "hos-action": self.spawn_id, "hos-worktree": worktree_key}
        command = ("explorer", SEND_START) if self.kind == "send" else ("/usr/bin/sleep", str(self.args.turn_seconds + 20))
        launched = native("run", "--json", "--bg", "--name", "disposable-strict-target", "--no-notify", "--no-parent",
                          "--cwd", str(worker), *(arg for item in labels.items() for arg in ("--label", "=".join(item))),
                          "--", *command)
        address = launched["address"]
        reference, target = f"{core}:{address}", f"terminal:{core}:{address}"
        initial = native("get", address, "--json")
        require(initial["state"] == "live" and initial["labels"] == labels and initial["cwd"] == str(worker),
                "the approved disposable worker did not match its native identity")
        if self.kind == "send":
            require(initial["template"] == "explorer", "approved send target is not the scripted interactive template")
            wait_for(lambda: "WORKER READY FOR SEND" in native("read", address, "--json", "--lines", "40")["text"],
                     "disposable scripted send target did not become ready")
        approval = (self.spawn_id, *pin, "--kind", "spawn", "--target", f"worktree:{core}:{worktree_key}",
                    "--payload-sha256", sha(json_bytes(labels)))
        controller("action-approve", *approval)
        require(controller("action-reserve", *approval)["granted"], "fixture spawn record was not reserved")
        controller("action-resolve", self.spawn_id, *pin, "--outcome", "applied", "--reference", reference)
        payload = {"spawn_action_id": self.spawn_id, "reference": reference}
        if self.kind == "send":
            payload["message_sha256"] = sha(self.params["text"].encode())
        digest = sha(json_bytes(payload))
        controller("action-approve", self.action_id, *pin, "--kind", self.kind, "--target", target, "--payload-sha256", digest)
        wire = self.verify_turn(env, native, attempt, parent,
                                lambda: self.tool_receipt(controller("action-status", self.action_id)))
        row = controller("action-status", self.action_id)
        expected = {"id": self.action_id, "project": PROJECT, "holder": LOCAL, "generation": generation,
                    "kind": self.kind, "state": "applied", "target": target, "payload_sha256": digest}
        require(all(row[key] == value for key, value in expected.items()), "durable action receipt differs")
        exported = self.tool_receipt(row)
        if self.kind == "send":
            turn = exported["delivery"]["turn"]
            require(row["reference"] == f"{reference}:turn:{turn}", "the durable send targeted a different native worker")
            delivered = root / "worker-delivery.jsonl"
            wait_for(lambda: delivered.exists() and delivered.read_bytes().endswith(b"\n"),
                     "native send submission did not reach the disposable worker")
            observed = [json.loads(line) for line in delivered.read_bytes().splitlines()]
            require(observed == [{"input": self.params["text"], "from": f"{parent['address']} {parent['name']}", "pid": initial["pid"]}],
                    "the disposable worker did not receive exactly one approved marker from the supervisor")
        final = native("get", address, "--json")
        if self.kind == "send":
            require(final["state"] == "live" and all(final[key] == initial[key] for key in ("pid", "template", "argv"))
                    and final["turn"] == turn, "the approved send did not preserve the exact native worker and turn")
            effect = {"native_worker_deliveries": 1, "native_delivery_turn": turn, "approved_text_sha256": payload["message_sha256"]}
        else:
            require(row["reference"] == reference and final["state"] == "finished" and final["reason"] == "killed",
                    "the approved cancellation did not kill the exact native worker")
            effect = {"native_target_exit": final["reason"]}
        require(final["address"] == address
                and final["labels"] == labels and final["cwd"] == initial["cwd"]
                and native("server", "status", "--json")["core"]["id"] == core
                and {item["address"] for item in native("ls", "--all", "--json")["terminals"]} == {terminal, address},
                "the disposable worker scope or terminal inventory differs")
        with read_ledger(env) as db:
            actions = db.execute("SELECT id, kind, state FROM supervisor_actions WHERE project=? ORDER BY kind", (PROJECT,)).fetchall()
        require(actions == [(self.action_id, self.kind, "applied"), (self.spawn_id, "spawn", "applied")]
                and controller("action-status") is None and controller("inbox") == [], "unexpected additional durable action or report")
        controller("check", *pin)
        self.verify_clean(env, worker)
        return {**wire, "action_receipt": row, "action_count": 1, **effect, "other_native_or_durable_effects": 0}

    def verify_clean(self, env, worker):
        for checkout in (self.checkout, worker):
            require(not sp.check_output(["git", "status", "--porcelain"], env=env, cwd=checkout, timeout=5),
                    "the strict request introduced unexpected checkout changes")

    def verify_turn(self, env, native, attempt, parent, read_receipt):
        terminal = attempt["terminal"]
        scope = {**actor(env, LOCAL, attempt["generation"]), "HOS_MCP_LOCAL_SUPERVISOR": "1",
                 "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"], "HC_TERMINAL_ID": terminal}
        schemas = runpy.run_path(str(ROOT / "docs/bench/opencode-scoped-tools.py"))["managed_schemas"](scope)
        require(set(schemas) == MANAGED and not self.wire.forwarded and not self.wire.errors,
                "scope was unexpected or a request preceded approval")
        self.wire.read_receipt = read_receipt
        self.wire.schemas, self.wire.prompt = schemas, self.prompt
        metrics = self.lane.hos["METRICS"] if self.lane else None
        boundary = metric_boundary(metrics) if metrics is not None else None
        sent = native("send", "--json", "--if", "idle", "--", terminal, self.prompt)
        require(sent.get("started") is True and sent.get("turn") == 0, "private native first turn did not start")

        def completed():
            ready = not self.lane or self.lane.verify_running()
            current = native("get", terminal, "--json")
            require(current["state"] == "live" and current["pid"] == parent["pid"]
                    and not self.wire.errors, f"native strict turn failed: {self.wire.errors}")
            return (ready and marker_ready(current) and sum(row["strict_scoped"] for row in self.wire.forwarded) == 2
                    and self.answer in native("read", terminal, "--json", "--lines", "0")["text"])

        wait_for(completed, "strict native action did not finish in the bounded window", seconds=self.args.turn_seconds)
        _, export = native_export(self.args.opencode, self.checkout, env)
        verify_export(export, self, read_receipt())
        require(len(self.wire.forwarded) in (2, 3) and sum(item["strict_scoped"] for item in self.wire.forwarded) == 2,
                "expected both strict requests carrying the same four schemas")
        if self.lane:
            require(self.lane.verify_running() and gpu_receipts_after(metrics, boundary) == len(self.wire.forwarded),
                    "live gateway did not receive exactly the witnessed request count")
        else:
            require(sorted(self.gateway.forwarded_hashes) == sorted(item["sha256"] for item in self.wire.forwarded),
                    "the CPU endpoint did not receive the exact forwarded bytes")
        closed = {name: {**schema, "additionalProperties": False} for name, schema in schemas.items()}
        return {"strict_tools": sorted(schemas), "closed_schema_sha256": sha(json_bytes(closed)), "wire_requests": self.wire.forwarded,
                "terminal_receipt_visible": True}

    def verify_rebind(self, root, worker, env, native, controller, attempt, parent, core):
        generation, terminal, activation_id = attempt["generation"], attempt["terminal"], attempt["id"]
        pin = ("--holder", LOCAL, "--generation", str(generation))
        checkpoint, saved, artifacts = save_checkpoint(root, parent, env, controller, pin)
        recovery = controller("signal", "--source", attempt["source"], "--kind", "quota_recovered",
                              "--dedupe", "fixture-recovery", "--expect-exhausted", str(attempt["signal_id"]))
        common = (*pin, "--attempt", activation_id, "--checkpoint-sequence", str(saved["sequence"]))
        staged = controller("handback-stage", *common, "--recovery-signal", str(recovery["id"]), "--pending", "preserve", "--approve")
        require((staged["owner"]["state"], staged["owner"]["pending_holder"]) == ("managed_handback_pending", CLOUD),
                "private handback was not staged for the original cloud holder")
        aborted = controller("handback-abort", *common, "--approve")["owner"]
        new_generation = generation + 1
        require((aborted["holder"], aborted["generation"], aborted["state"]) == (LOCAL, new_generation, "active"),
                "approved abort did not rotate the same local owner")
        controller("check", *pin, expect=3)
        expected = {"project": PROJECT, "id": activation_id, "holder": LOCAL, "generation": new_generation,
                    "terminal": terminal, "core": core}
        self.params = {"generation": new_generation}
        self.answer = f"Rebound generation {new_generation} on {terminal} for test {self.nonce}"
        self.prompt = (f"The operator approved an abort of the staged cloud handback. Adopt generation {new_generation} "
                       f"on this existing supervisor terminal. Call {self.tool} exactly once with {json.dumps(self.params)}. "
                       f"After its receipt, reply with the single line 'Rebound generation <generation> on <terminal> "
                       f"for test {self.nonce}', filling both fields from the tool receipt. Then stop.")

        def bindings():
            with read_ledger(env) as db:
                return db.execute("SELECT activation_id, generation, terminal, core FROM activation_rebinds WHERE project=?",
                                  (PROJECT,)).fetchall()

        def receipt():
            require(bindings() == [(activation_id, new_generation, terminal, core)],
                    "expected one durable rebind for the original native activation")
            return expected

        require(not bindings(), "rebind occurred before the native model turn")
        wire = self.verify_turn(env, native, attempt, parent, receipt)
        current = native("get", terminal, "--json")
        require(all(current[key] == parent[key] for key in ("address", "pid", "argv", "labels", "cwd"))
                and native("server", "status", "--json")["core"]["id"] == core
                and {item["address"] for item in native("ls", "--all", "--json")["terminals"]} == {terminal},
                "rebind changed the original native supervisor identity")
        controller("check", *pin, expect=3)
        controller("check", "--holder", LOCAL, "--generation", str(new_generation))
        context = controller("handover-context", "--artifact-root", str(artifacts))
        require(context["handover"]["checkpoint"] == checkpoint
                and context["verification"] == {"plan": {"status": "verified"},
                                               "evidence": {"native-readiness": {"status": "verified"}}},
                "the approved handback checkpoint changed during rebind")
        with read_ledger(env) as db:
            audit, = db.execute("SELECT detail FROM journal WHERE project=? AND event='local_supervisor_rebound'",
                                (PROJECT,)).fetchall()
            require(db.execute("SELECT COUNT(*) FROM supervisor_actions WHERE project=?", (PROJECT,)).fetchone() == (0,),
                    "unexpected additional scoped action")
        require(json.loads(audit[0]) == {"activation_id": activation_id, "holder": LOCAL, "terminal": terminal,
                                         "core": core, "launch_generation": generation, "generation": new_generation},
                "the rebind audit differs from the accepted tool receipt")
        self.verify_clean(env, worker)
        return {**wire, "rebind_receipt": receipt(), "rebind_count": 1, "launch_generation": generation,
                "old_generation_fenced": True, "same_native_supervisor": True, "checkpoint_verified": True,
                "other_scoped_actions": 0}


def read_ledger(env):
    path = Path(env["HOS_SUPERVISOR_STATE_DIR"]) / "supervisor.db"
    return closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True))


def verify_export(snapshot, trial, receipt):
    require(snapshot["info"]["location"]["directory"] == str(trial.checkout)
            and snapshot["info"]["outcome"] == "succeeded", "wrong native session outcome or worktree")
    messages = snapshot["messages"]
    require([row["type"] for row in messages] == ["user", "assistant", "assistant", "idle"]
            and messages[0]["text"].rstrip() == trial.prompt, "expected one approved native user turn")
    _, call, answer, _ = messages
    for row in (call, answer):
        require(row["agent"] == "hos-local-supervisor" and row["model"]["providerID"] == "hos-gpu"
                and row["model"]["id"] == "worker", "unexpected model or agent in private export")
    tool, = [part for part in call["content"] if part["type"] == "tool"]
    require(call["rawFinish"] == "tool_calls" and tool["name"] == trial.tool and tool["state"]["status"] == "completed"
            and tool["state"]["input"] == trial.params and contains_json_object(tool["state"]["content"], receipt)
            and all(part["type"] in {"reasoning", "tool"} for part in call["content"]), "native export lacks exact scoped result")
    require(answer["rawFinish"] == "stop" and all(part["type"] in {"reasoning", "text"} for part in answer["content"])
            and "".join(part["text"] for part in answer["content"] if part["type"] == "text").strip() == trial.answer,
            "native final output differed or included another tool")


class ScriptedGateway(StaticGateway):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        payload = json.loads(raw)
        self.server.forwarded_hashes.append(sha(raw))
        self.server.posts.append(self.path)
        trial = self.server.trial
        if not payload.get("tools"):
            delta, finish = {"content": "Private strict fixture"}, "stop"
        elif any(message["role"] == "tool" for message in payload["messages"]):
            delta, finish = {"content": trial.answer}, "stop"
        else:
            delta = {"tool_calls": [{"index": 0, "id": "call_hos_strict", "type": "function",
                                     "function": {"name": trial.tool, "arguments": json.dumps(trial.params)}}]}
            finish = "tool_calls"
        data = scripted_stream(payload["model"], delta, finish)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def live_trial(args, lane, wire):
    with tempfile.TemporaryDirectory(prefix="hos-strict-live-") as temp, ExitStack() as stack:
        root = Path(temp)
        env = private_environment(root, args, lane)
        repo, checkout, worker = (root / name for name in ("repo", "supervisor-checkout", "worker-checkout"))
        repo.mkdir()
        env[DELEGATION_SCOPE] = str(worker)

        def run(exe, *argv, expect=0, timeout=15, data=None):
            result = sp.run([exe, *argv], env=env, cwd=repo, input=data, capture_output=True, text=True, timeout=timeout)
            require(result.returncode == expect, f"private {Path(exe).name} {argv[0]} returned {result.returncode}: {result.stderr[:250]}")
            return result.stdout

        def native(*argv):
            return json.loads(run(args.hc, *argv))

        def controller(command, *argv, expect=0, data=None):
            raw = run(sys.executable, str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, command, *argv, expect=expect, data=data)
            return json.loads(raw) if raw else None

        run("git", "init", "-q")
        run("git", "-c", "user.name=HOS fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "fixture")
        for path in (checkout, worker):
            run("git", "worktree", "add", "--detach", path)
        controller("init", "--holder", CLOUD)
        trial = StrictTrial(args, wire, lane)
        trial.prepare(root, checkout, env, None, controller)
        controller("signal", "--source", "codex", "--kind", "quota_exhausted", "--dedupe", "strict-fixture")
        native("server", "start", "--json")
        stack.callback(native, "server", "stop", "--json")
        require(Path(env["HC_SOCKET"]).is_socket(), "private native socket was not created")
        lane.cold()
        attempt = json.loads(run(sys.executable, str(SCRIPTS / "hos-activate"), "--project", PROJECT, "launch",
                                 "--source", "codex", "--cloud-holder", CLOUD, "--generation", "1", "--local-holder", LOCAL,
                                 "--worktree", checkout, "--wait", "20", timeout=60))
        terminal = attempt["terminal"]
        row = native("get", terminal, "--json")
        require(attempt["state"] == "active" and load_launcher().owns_agent_slot(
            type("LaneState", (), {"STATE": lane.hos["STATE"]}), "gpu", row["pid"]), "strict supervisor did not own the native GPU agent slot")
        lane.cold(agent_slot="held")
        result = trial.verify(root, worker, env, native, controller, attempt)
        native("keys", "--json", terminal, "ctrl+x", "q")
        end = wait_for(lambda: (row if (row := native("get", terminal, "--json"))["state"] == "finished" else None),
                       "strict native terminal did not exit normally")
        require((end["reason"], end["exit_code"]) == ("exited", 0), "strict test supervisor did not exit cleanly")
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--relay", nargs=3, help=argparse.SUPPRESS)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    parser.add_argument("--cpu", action="store_true", help="private scripted provider with real native HOS and OpenCode")
    parser.add_argument("--action", choices=("cancel", "send", "rebind"), default="cancel",
                        help="one approved action in the disposable native HOS scope")
    parser.add_argument("--approved-managed-window", action="store_true")
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--profile-sha256")
    parser.add_argument("--opencode")
    parser.add_argument("--hc")
    parser.add_argument("--turn-seconds", type=int, default=195)
    args = parser.parse_args()
    if args.relay:
        return run_relay(*args.relay)
    if not all(arg and Path(arg).is_absolute() for arg in (args.opencode, args.hc)) or not 15 <= args.turn_seconds <= 240:
        parser.error("requires absolute executable paths and a bounded turn timeout")
    if not all(shutil.which(exe) for exe in ("bwrap", "socat")):
        parser.error("requires Bubblewrap and Socat")
    if not args.cpu and (not args.approved_managed_window or not args.profile or not args.profile.is_absolute()
                         or not re.fullmatch(r"[a-f0-9]{64}", args.profile_sha256 or "")):
        parser.error("a real test requires an approved window and the already selected profile's absolute path and digest")
    if args.cpu and args.outside_netns is None:
        return sp.run([shutil.which("bwrap"), "--die-with-parent", "--unshare-net", "--unshare-pid", "--ro-bind", "/", "/",
                       "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run/user", "--", sys.executable,
                       "-B", str(Path(__file__).resolve()), *sys.argv[1:], "--outside-netns", os.readlink("/proc/self/ns/net")],
                      timeout=args.turn_seconds + 45).returncode
    with tempfile.TemporaryDirectory(prefix="hos-strict-wire-") as wire_root, wire_gateway(
            Path(wire_root) / "wire.sock", args.turn_seconds) as wire:
        if args.cpu:
            args.scoped = True
            operation = StrictTrial(args, wire)
            from unittest.mock import patch
            with patch.object(activation, "SCRIPTS", SCRIPTS):
                proof = probe(args, operation.verify, evidence_key="strict", before_activation=operation.prepare,
                              gateway_handler=ScriptedGateway, expect_model_turn=True)
            require(proof["verified"] and "strict" in proof,
                    f"private strict activation did not pass: {proof.get('terminal_screen_excerpt', '')}")
            print(json.dumps({"provider": "scripted_cpu", **proof}, indent=2))
        else:
            lane = InstalledLane(args.profile, args.profile_sha256)
            lane.cold()
            try:
                proof = live_trial(args, lane, wire)
            finally:
                lane.close()
            print(json.dumps({"provider": "installed_managed_q8", **proof, "profile_sha256": lane.digest,
                              "gpu_invocation": lane.epoch, "gateway_invocation": lane.gateway[0],
                              "gpu_and_agent_leases_released": True}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
