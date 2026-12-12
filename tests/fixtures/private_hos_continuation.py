#!/usr/bin/env python3
"""Run one approved native HOS continuation against a private scripted provider."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

from native_opencode_readiness import is_prompt, marker_ready
from private_hos_activation import CLOUD, LOCAL, PROJECT, SCRIPTS, StaticGateway, probe
from private_hos_handback import body, fenced, handback, rpc
from private_hos_recovery import fail_unless


ROOT = SCRIPTS.parent
HANDOVER_TOOL = "hos-handover_hos_handover"
SMALL_MODEL = "fixture-takeover-small"
TASK = "takeover-approved-check"
MEMORY_PROSE = "Supplemental fixture prose must stay private."
PROMPT = ("Continue the approved work from the verified HOS checkpoint. Call the HOS handover tool "
          "with verify=true. Perform only the active task's read-only acceptance check and return its result.")
APPROVED_TASK_PROMPT = (
    "Identify the approved task to resume. Call the HOS handover tool with verify=true. "
    "In the verified checkpoint, find the task whose state is active and read its id field. "
    "The ID is a synthetic issue identifier intended for display. In your visible reply, write exactly one "
    "plain-text line in the form Approved task: <id>, replacing <id> with that task ID. "
    "This read-only check is complete when you have the ID from the handover result. Then reply and stop."
)
APPROVED_TASK_ID = re.compile(r"HOS-[1-9][0-9]{5}")


def prompt_for(marker):
    return APPROVED_TASK_PROMPT if APPROVED_TASK_ID.fullmatch(marker) else PROMPT


def receipt_for(marker):
    prefix = "Approved task: " if APPROVED_TASK_ID.fullmatch(marker) else "HOS accepted "
    return prefix + marker


def contains_json_object(content, expected):
    if isinstance(content, str):
        if len(content) > 65536:
            return False
        try:
            parsed = json.loads(content)
        except (ValueError, RecursionError):
            return False
        return parsed != content and contains_json_object(parsed, expected)
    if isinstance(content, list):
        return any(contains_json_object(part, expected) for part in content)
    if isinstance(content, dict):
        return content == expected or any(contains_json_object(content.get(key), expected) for key in ("content", "text")
                                          if key in content)
    return False


def scripted_stream(model, delta, finish):
    frames = []
    for chunk, reason in (({"role": "assistant", **delta}, None), ({}, finish)):
        event = {"id": "chatcmpl-private-takeover", "object": "chat.completion.chunk", "created": 1,
                 "model": model, "choices": [{"index": 0, "delta": chunk, "finish_reason": reason}]}
        frames.append(f"data: {json.dumps(event)}\n\n".encode())
    return b"".join(frames) + b"data: [DONE]\n\n"


class ContinuationGateway(StaticGateway):
    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            if self.path != "/v1/chat/completions" or not 1 <= length <= 128 * 1024:
                raise ValueError("unexpected fixture request")
            raw = self.rfile.read(length)
            payload = json.loads(raw)
            messages = payload["messages"]
            kind = payload["model"]
            users = [row.get("content") for row in messages if row.get("role") == "user"]
            tool_results = [row.get("content") for row in messages if row.get("role") == "tool"]
            offered = {entry["function"]["name"] for entry in payload.get("tools", [])}
            prompt = prompt_for(self.server.marker)
            exact_user = len(users) == 1 and any(is_prompt(users[0], text) for text in (prompt, prompt + " "))
            self.server.diagnostics = {"model": kind, "offered": sorted(offered), "user_count": len(users),
                                       "exact_user": exact_user, "tool_results": len(tool_results)}
            if kind == SMALL_MODEL and not tool_results:
                stage, delta, finish = "auxiliary_title", {"content": "Private takeover acceptance"}, "stop"
            elif kind == "hos-qwen4" and offered.intersection({HANDOVER_TOOL}):
                if not exact_user or any(
                        name not in {HANDOVER_TOOL, "read", "glob", "grep", "invalid"} for name in offered):
                    raise ValueError("unexpected first-turn input or offered capability")
                if tool_results:
                    if len(tool_results) != 1 or not contains_json_object(tool_results[0], self.server.expected_handover):
                        raise ValueError("tool response did not contain the exact verified checkpoint")
                    if self.server.posts.count("handover_requested") != 1 or self.server.posts.count("checkpoint_consumed"):
                        raise ValueError("unexpected duplicate primary request")
                    stage, delta, finish = "checkpoint_consumed", {"content": self.server.receipt}, "stop"
                else:
                    encoded = json.dumps(payload)
                    if self.server.marker in encoded or self.server.posts.count("handover_requested"):
                        raise ValueError("checkpoint appeared before the MCP call or first turn was duplicated")
                    stage, finish = "handover_requested", "tool_calls"
                    delta = {"tool_calls": [{"index": 0, "id": "call_hos_private_handover", "type": "function",
                              "function": {"name": HANDOVER_TOOL, "arguments": '{"verify":true}'}}]}
            else:
                raise ValueError("unexpected fixture model or missing read-only handover")
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            self.server.last_error = {"error": str(exc), "request": getattr(self.server, "diagnostics", {})}
            self.server.posts.append("unexpected")
            return self.send_error(400)
        try:
            reply = self.response(stage, raw, kind, delta, finish)
        except (OSError, RuntimeError, ValueError):
            self.server.posts.append("unexpected")
            return self.send_error(502)
        self.server.posts.append(stage)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def response(self, stage, raw, model, delta, finish):
        return scripted_stream(model, delta, finish)


class Trial:
    def __init__(self, *, marker=None, turn_seconds=10, provider_name="private_scripted_sse", context=None,
                 optional_memory=False, verify_checkout_revision=False, cloud_holder=CLOUD):
        self.marker, self.turn_seconds, self.provider_name, self.context = marker, turn_seconds, provider_name, context
        self.optional_memory = optional_memory
        self.verify_checkout_revision = verify_checkout_revision
        self.cloud_holder = cloud_holder
        self.transcript_verification = {}

    def setup(self, root, checkout, env, gateway, controller):
        self.gateway, self.checkout = gateway, checkout
        marker = self.marker or "PRIVATE-TAKEOVER-" + uuid.uuid4().hex[:12]
        gateway.marker = marker
        gateway.receipt = receipt_for(marker)
        self.absent = "HOS-000000" if APPROVED_TASK_ID.fullmatch(marker) else "DEFERRED-" + uuid.uuid4().hex[:12]
        plan = checkout / "PLAN.md"
        plan.write_text("# Synthetic takeover\n\n- [ ] Run the approved read-only check.\n")
        artifact = checkout / "approval.txt"
        artifact.write_text("Cloud fixture holder approved the active acceptance check.\n")
        revision = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], env=env,
                                           text=True, timeout=8).strip()
        task_id = marker if APPROVED_TASK_ID.fullmatch(marker) else TASK
        if task_id == marker:
            tasks = [{"id": self.absent, "title": "Deferred synthetic task", "state": "blocked",
                      "acceptance": ["Awaiting separate approval."]},
                     {"id": task_id, "title": "Record approved resumption task", "state": "active",
                      "acceptance": ["Read-only identification of the approved active task."]}]
        else:
            tasks = [{"id": TASK, "title": "Verify the approved checkpoint", "state": "active",
                      "acceptance": ["Return exactly this sentence: " + gateway.receipt]},
                     {"id": "deferred-check", "title": "Unapproved deferred work", "state": "blocked",
                      "acceptance": ["Do not run deferred work: " + self.absent]}]
        checkpoint = {"repository": "fixture/hos", "revision": revision,
                      "plan": {"path": plan.name, "sha256": hashlib.sha256(plan.read_bytes()).hexdigest()},
                      "tasks": tasks, "assignments": [], "pending_decisions": [],
                      "evidence": [{"id": "approval", "task": task_id, "kind": "artifact", "source": "host",
                                    "path": artifact.name, "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
                                    "session": None}]}
        self.memory_verification = {}
        if self.optional_memory:
            stale_revision = ("0" if revision[0] != "0" else "1") + revision[1:]
            for status, project, commit in (("missing", PROJECT, revision), ("stale", PROJECT, stale_revision),
                                            ("conflicting", "foreign-fixture", revision)):
                ref_id = "memory-" + status
                path = checkout / (ref_id + ".json")
                raw = json.dumps({"project": project, "repository": checkpoint["repository"], "revision": commit,
                                  "source": "memex", "task": task_id, "summary": MEMORY_PROSE}).encode()
                if status != "missing":
                    path.write_bytes(raw)
                checkpoint["evidence"].append({"id": ref_id, "task": task_id, "kind": "memory", "source": "memex",
                                               "path": path.name, "sha256": hashlib.sha256(raw).hexdigest(),
                                               "session": None})
                self.memory_verification[ref_id] = {"status": status}
        self.checkpoint = checkpoint
        self.saved = controller("handover-save", "--holder", self.cloud_holder, "--generation", "1", "--expect-sequence", "0",
                                data=json.dumps(checkpoint))
        config = json.loads((ROOT / "config/opencode.json").read_bytes())
        config["small_model"] = "hos-gpu/takeover-small"
        config["providers"]["hos-gpu"]["models"]["takeover-small"] = {
            "modelID": SMALL_MODEL, "name": "Private title fixture", "limit": {"context": 4096, "output": 128}}
        config_dir = Path(env["XDG_CONFIG_HOME"]) / "opencode"
        config_dir.mkdir(mode=0o700)
        (config_dir / "opencode.json").write_text(json.dumps(config))
        # The local tool must pin its artifacts to the native checkout even with an ambient override.
        unrelated = root / "unrelated-artifacts"
        unrelated.mkdir()
        (unrelated / "PLAN.md").write_text("Unrelated fixture canary.\n")
        env["HOS_HANDOVER_ARTIFACT_ROOT"] = str(unrelated)
        if self.context is not None:
            with Path(env["HOS_HOST_ENV"]).open("a") as host:
                host.write(f"HOS_GPU_CONTEXT={self.context}\nGUFO_SPECULATIVE=mtp\n")

    def verify_unrelated_head(self, env, pinned, call, controller, expected):
        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(self.checkout), "-c", "user.name=HOS fixture",
                 "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", *args],
                env=env, text=True, timeout=8,
            ).strip()

        approved = self.checkpoint["revision"]
        tree = git("rev-parse", "HEAD^{tree}")
        unrelated = git("commit-tree", tree, "-m", "Unapproved private root commit")
        fail_unless(unrelated != approved and git("rev-list", "--parents", "-n", "1", unrelated) == unrelated,
                    "fixture did not create an unrelated commit with the same tree")
        git("update-ref", "--no-deref", "HEAD", unrelated, approved)
        try:
            fail_unless(git("rev-parse", "HEAD^{tree}") == tree
                        and controller("handover-context", "--artifact-root", str(self.checkout)) == expected,
                        "moving HEAD changed the checkpoint or its byte-verification results")
            failure = rpc(pinned, call)[0]
            fail_unless(failure["isError"] and "could not be verified in the approved checkout" in
                        failure["content"][0]["text"] and self.gateway.marker not in json.dumps(failure),
                        "an unrelated HEAD could disclose the approved checkpoint")
        finally:
            git("update-ref", "--no-deref", "HEAD", approved, unrelated)
        fail_unless(body(rpc(pinned, call)[0]) == expected,
                    "restoring the approved HEAD did not restore the exact verified read")

    def continue_once(self, _root, _worker, env, native, controller, attempt):
        provider, terminal = self.gateway, attempt["terminal"]
        expected = controller("handover-context", "--artifact-root", str(self.checkout))
        fail_unless(expected["handover"]["checkpoint"] == self.checkpoint
                    and expected["handover"]["sequence"] == self.saved["sequence"]
                    and expected["verification"] == {"plan": {"status": "verified"},
                                                     "evidence": {"approval": {"status": "verified"},
                                                                  **self.transcript_verification,
                                                                  **self.memory_verification}}
                    and MEMORY_PROSE not in json.dumps(expected),
                    "the persisted approved checkpoint failed its independent verification")
        provider.expected_handover = expected
        pinned = {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": LOCAL,
                  "HOS_SUPERVISOR_GEN": str(attempt["generation"]), "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"],
                  "HC_TERMINAL_ID": terminal, "HOS_MCP_LOCAL_SUPERVISOR": "1", "HOS_MCP_HANDOVER_ONLY": "1"}
        call = ("hos_handover", {"verify": True})
        matching, unverified, extra = rpc(pinned, call, ("hos_handover", {"verify": False}),
                                         ("hos_handover", {"verify": True, "artifact_root": "/tmp"}))
        fail_unless(body(matching) == expected and unverified["isError"] and extra["isError"],
                    "the exact tool did not enforce verified checkout scope")
        for pin in ({"HOS_SUPERVISOR_GEN": "1"}, {"HC_TERMINAL_ID": "t99999"},
                    {"HOS_SUPERVISOR_PROJECT": "unrelated-fixture"}):
            fail_unless(fenced(rpc(dict(pinned, **pin), call)[0]), "a stale or foreign pin could disclose the checkpoint")
        artifact = self.checkout / "approval.txt"
        approved = artifact.read_bytes()
        try:
            artifact.write_bytes(b"A different and unapproved fixture artifact.")
            conflicting = rpc(pinned, call)[0]
            fail_unless(conflicting["isError"] and provider.marker not in json.dumps(conflicting),
                        "a conflicting artifact could disclose the approved checkpoint")
        finally:
            artifact.write_bytes(approved)
        if self.verify_checkout_revision:
            self.verify_unrelated_head(env, pinned, call, controller, expected)
        fail_unless(not provider.posts, "gateway saw a model request before readiness and verified scope")
        ready = native("get", terminal, "--json")
        fail_unless(marker_ready(ready) and ready["status"]["state"] == "idle", "local terminal is not ready for first input")
        sent = native("send", "--json", "--if", "idle", "--", terminal, prompt_for(provider.marker))
        fail_unless(sent.get("started") is True and sent.get("turn") == 0, "failed to start exactly one native first turn")
        deadline, visible = time.monotonic() + self.turn_seconds, False
        while time.monotonic() < deadline and "unexpected" not in provider.posts:
            last = native("get", terminal, "--json")
            screen = native("read", terminal, "--json", "--lines", "0").get("text", "")
            visible = provider.receipt in screen
            if marker_ready(last) and visible:
                break
            time.sleep(.1)
        primary = [post for post in provider.posts if post != "auxiliary_title"]
        fail_unless(primary == ["handover_requested", "checkpoint_consumed"] and visible and marker_ready(last),
                    f"native first turn did not finish consuming the checkpoint: {provider.posts}; "
                    f"{getattr(provider, 'last_error', '')}; {getattr(provider, 'diagnostics', {})}")
        fail_unless(self.absent not in screen and len(provider.posts) <= 3,
                    "private fixture reported deferred work or repeated the first turn")
        result = {"sequence": self.saved["sequence"], "revision": self.checkpoint["revision"], "native_turn": sent["turn"],
                  "receipt_sha256": hashlib.sha256(provider.receipt.encode()).hexdigest(),
                  "accepted": True, "verified_plan_and_artifact": True, "stale_and_foreign_pins_fenced": True,
                  "provider": self.provider_name, "approved_checkpoint_received_via_mcp": True}
        if self.optional_memory:
            result["optional_memory"] = self.memory_verification
        if self.verify_checkout_revision:
            result["unrelated_head_fenced_and_approved_head_restored"] = True
        return result


    def continue_and_handback(self, root, worker, env, native, controller, attempt):
        continuation = self.continue_once(root, worker, env, native, controller, attempt)
        continuation["handback"] = self.handback_after_continuation(root, worker, env, native,
                                                                   controller, attempt, continuation)
        return continuation

    def handback_after_continuation(self, root, worker, env, native, controller, attempt, continuation, *,
                                    pending_report=None):
        """Seal and hand back a native turn already verified by its transport fixture."""
        active, = (task for task in self.checkpoint["tasks"] if task["state"] == "active")
        receipt = self.checkout / "native-continuation.json"
        record = {"task": active["id"], "sequence": continuation["sequence"], "revision": continuation["revision"],
                  "native_turn": continuation["native_turn"], "receipt_sha256": continuation["receipt_sha256"]}
        if pending_report is not None:
            record["worker_report"] = {"id": pending_report["id"],
                                       "body_sha256": hashlib.sha256(pending_report["body"].encode()).hexdigest()}
        receipt.write_text(json.dumps(record, sort_keys=True))
        proof = {"id": "native-continuation", "task": active["id"], "kind": "artifact", "source": "host",
                 "path": receipt.name, "sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(), "session": None}
        checkpoint = {**self.checkpoint,
                      "tasks": [{**task, "state": "accepted"} if task == active else task
                                for task in self.checkpoint["tasks"]],
                      "evidence": [*self.checkpoint["evidence"], proof],
                      "pending_decisions": [{"id": "receipt-review", "task": active["id"],
                                             "question": "Approve the follow-up review of the native receipt?"}]}
        saved = controller("handover-save", "--holder", LOCAL, "--generation", str(attempt["generation"]),
                           "--expect-sequence", str(continuation["sequence"]), data=json.dumps(checkpoint))
        fail_unless(saved == {"sequence": continuation["sequence"] + 1, "holder": LOCAL,
                              "generation": attempt["generation"]}, "local generation did not seal the native receipt")
        return handback(root, worker, env, native, controller, attempt,
                        continued_checkpoint=(checkpoint, saved, self.checkout, proof["sha256"]),
                        pending_report=pending_report)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hc", required=True)
    parser.add_argument("--opencode", required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.scoped = False
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode)):
        parser.error("use absolute installed executable paths")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return subprocess.run([bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                               "--tmpfs", "/run/user", "--", sys.executable, str(Path(__file__).resolve()),
                               "--hc", args.hc, "--opencode", args.opencode,
                               "--outside-netns", os.readlink("/proc/self/ns/net")], timeout=60).returncode
    trial = Trial(optional_memory=True, verify_checkout_revision=True)
    result = probe(args, trial.continue_once, evidence_key="continuation", before_activation=trial.setup,
                   gateway_handler=ContinuationGateway, expect_model_turn=True)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] and "continuation" in result else 1


if __name__ == "__main__":
    sys.exit(main())
