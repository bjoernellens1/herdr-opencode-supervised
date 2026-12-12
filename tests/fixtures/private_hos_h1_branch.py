#!/usr/bin/env python3
"""Resume an incomplete named branch from native Codex or Claude in private Herdr/OpenCode."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import uuid
from unittest.mock import patch

import private_claude_handover as claude_source
import private_cloud_session_lifecycle as codex_source
from private_hos_activation import LOCAL, PROJECT, SCRIPTS, probe
from private_hos_continuation import ContinuationGateway, Trial
from private_hos_handback import body, rpc
from private_hos_recovery import fail_unless


BRANCH = "fixture/retain-queue-check"
TASK = "HOS-621309"
GOAL = "Verify the deferred queue report"
REMAINING = "Check the retained report counter."
SOURCE_PROMPT = "Record the approved incomplete branch task and its exact evidence."


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def git(checkout, env, *args):
    return subprocess.check_output(("git", "-C", str(checkout), "-c", "user.name=HOS fixture", "-c",
                                    "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "-c",
                                    "core.hooksPath=/dev/null", *args), env=env, text=True, timeout=8).strip()


def native_codex_source(root, checkout, env, revision, codex, reply):
    profile = root / "codex-source"
    profile.mkdir(mode=0o700)
    with codex_source.provider(codex_source.FixtureResponses) as server, \
            patch.object(codex_source, "CODEX_PROMPT", SOURCE_PROMPT), patch.object(codex_source, "CODEX_ANSWER", reply):
        (profile / "config.toml").write_text(f'''
model = "{codex_source.CODEX_MODEL}"
model_provider = "private_fixture"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
check_for_update_on_startup = false
[model_providers.private_fixture]
name = "Private branch checkpoint"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
''')
        native_env = {**env, "CODEX_HOME": str(profile)}
        version = codex_source.command(codex, "--version", env=native_env, cwd=checkout)
        fail_unless(version == "codex-cli 0.177.1", "require native Codex 0.177.1")
        wire = codex_source.command(codex, "exec", "--json", SOURCE_PROMPT, env=native_env, cwd=checkout, data="")
        events = [json.loads(line) for line in wire.splitlines()]
        fail_unless(server.requests == 1, "native Codex did not record one original incomplete task")
    session, = [event["thread_id"] for event in events if event["type"] == "thread.started"]
    completed = [event["item"] for event in events if event["type"] == "item.completed"]
    text, = [item["text"] for item in completed if item["type"] == "agent_message"]
    fail_unless(text == reply and not any(item["type"] == "command_execution" for item in completed),
                "native Codex produced a different source receipt")
    sessions = profile / "sessions"
    rollout, = sessions.rglob(f"rollout-*-{session}.jsonl")
    capture = runpy.run_path(str(SCRIPTS / "hos-handover-capture"))
    raw = capture["codex_log"](sessions, rollout, session, checkout, revision)
    records = [json.loads(line) for line in raw.splitlines()]
    actual, = [piece["text"] for row in records if row["type"] == "response_item"
               and row["payload"].get("role") == "assistant" for piece in row["payload"]["content"]
               if piece.get("type") == "output_text"]
    fail_unless(actual == text, "native Codex rollout disagreed with its source receipt")
    return version, session, digest(raw), None


def native_claude_source(root, checkout, env, revision, claude, reply):
    profile = root / "claude-source"
    profile.mkdir(mode=0o700)
    session = str(uuid.uuid4())
    with codex_source.provider(claude_source.FixtureMessages) as server, \
            patch.object(claude_source, "USER_TEXT", SOURCE_PROMPT), patch.object(claude_source, "ASSISTANT_TEXT", reply):
        native_env = {**env, "HOME": str(profile), "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                      "ANTHROPIC_API_KEY": "synthetic-private-fixture-key", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        version = codex_source.command(claude, "--version", env=native_env, cwd=checkout)
        fail_unless(version.startswith("2.1.345 "), "require native Claude Code 2.1.345")
        result = json.loads(codex_source.command(
            claude, "-p", "--model", claude_source.MODEL, "--session-id", session, "--output-format", "json",
            "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--setting-sources", "user", SOURCE_PROMPT, env=native_env, cwd=checkout))
        fail_unless(server.requests == 1 and result.get("result") == reply and result.get("session_id") == session,
                    "native Claude did not return the exact private branch receipt in its enrolled session")
    rollout, = (profile / ".claude" / "projects").glob(f"*/{session}.jsonl")
    raw = rollout.read_bytes()
    records = [json.loads(line) for line in raw.splitlines()]
    actual, = [part["text"] for row in records if row.get("type") == "assistant"
               for part in row.get("message", {}).get("content", []) if part.get("type") == "text"]
    fail_unless(actual == reply and SOURCE_PROMPT.encode() in raw, "native Claude rollout did not contain both turns")
    source_digest = digest(raw)
    task = json.loads(reply)["task"]
    state = root / "claude-capture"
    state.mkdir(mode=0o700)
    (state / "assignments").mkdir(mode=0o700)
    assignment = {"name": "branch-claude", "source": "claude", "project": PROJECT, "task": task,
                  "worktree": str(checkout), "session": session, "revision": revision,
                  "log": str(rollout), "log_sha256": source_digest}
    (state / "assignments" / "branch-claude.json").write_text(json.dumps(assignment))

    def capture():
        projection = json.loads(codex_source.command(
            sys.executable, "-B", str(SCRIPTS / "hos-handover-capture"), "--project", PROJECT,
            "--repo", str(checkout), "--task", task, "--hos-state", str(state), "--artifact-root", str(checkout),
            "--claude-project-dir", str(rollout.parent), env=env, cwd=checkout))
        evidence = projection["evidence"]
        artifact = (checkout / evidence["path"]).read_bytes()
        header = json.loads(artifact.splitlines()[0])
        fail_unless(projection["assistant_events"] == 1 and evidence["session"] == session
                    and digest(artifact) == evidence["sha256"] and header["source_sha256"] == source_digest
                    and header.get("revision") == revision
                    and all(value.encode() not in artifact for value in (SOURCE_PROMPT, reply, str(rollout))),
                    "Claude capture did not yield exact metadata-only evidence for the approved branch")
        return projection

    return version, session, source_digest, capture


class BranchGateway(ContinuationGateway):
    def response(self, stage, raw, model, delta, finish):
        fail_unless(SOURCE_PROMPT.encode() not in raw and self.server.source_transcript_marker not in raw,
                    "the native source transcript appeared in the recipient provider request")
        if stage == "handover_requested":
            fail_unless(all(value.encode() not in raw for value in (self.server.source_session, GOAL, REMAINING)),
                        "the first recipient request already contained source transcript or checkpoint details")
        if stage == "checkpoint_consumed":
            checkpoint = self.server.expected_handover["handover"]["checkpoint"]
            task, = [item for item in checkpoint["tasks"] if item["state"] == "active"]
            proof, = [item for item in checkpoint["evidence"] if item["id"] == self.server.source_evidence_id]
            assignment, = checkpoint["assignments"]
            fail_unless(task["id"] == self.server.source_task and task["title"] == GOAL
                        and task["acceptance"] == [REMAINING, BRANCH]
                        and assignment["session"] == self.server.source_session
                        and proof["sha256"] == self.server.source_evidence, "received checkpoint lost remaining work or evidence")
            self.server.visible_fields = (task["id"], task["title"], task["acceptance"][1], checkpoint["revision"],
                                          task["acceptance"][0], assignment["session"], proof["sha256"])
            delta = {"content": "\n".join((self.server.receipt, *self.server.visible_fields))}
        return super().response(stage, raw, model, delta, finish)


class BranchTrial(Trial):
    def __init__(self, source, executable):
        # The production capture tool validates PLAN.md's lowercase task IDs.
        self.task = "retained-queue-check" if source == "claude" else TASK
        super().__init__(marker=self.task, cloud_holder=f"{source}:fixture")
        self.source, self.executable = source, executable

    def setup(self, root, checkout, env, gateway, controller):
        git(checkout, env, "switch", "-q", "-c", BRANCH)
        (checkout / "preflight.txt").write_text("First branch preflight completed; final report verification remains pending.\n")
        git(checkout, env, "add", "preflight.txt")
        git(checkout, env, "commit", "-qm", "Record incomplete fixture branch preflight")
        revision = git(checkout, env, "rev-parse", "HEAD")
        name = f"branch-{self.source}"
        source = {"branch": BRANCH, "head": revision, "task": self.task, "goal": GOAL, "remaining": REMAINING,
                  "state": "incomplete", "preflight_sha256": digest((checkout / "preflight.txt").read_bytes()),
                  "private_transcript_text": "The original source commentary stays private in this test."}
        source_text = json.dumps(source, sort_keys=True)
        launch = native_claude_source if self.source == "claude" else native_codex_source
        self.source_version, session, self.source_log_sha, capture = launch(
            root, checkout, env, revision, self.executable, source_text)
        gateway.source_session = session
        gateway.source_task = self.task
        gateway.source_transcript_marker = source.pop("private_transcript_text").encode()

        def save_source(command, *args, data=None):
            fail_unless(command == "handover-save" and args == ("--holder", self.cloud_holder, "--generation", "1",
                                                                 "--expect-sequence", "0")
                        and json.loads(data) == self.checkpoint, "unexpected fixture setup call")
            plan = checkout / "PLAN.md"
            plan.write_text(f"# {source['goal']}\n\n- [~] {source['remaining']} {{#{source['task']}}}\n  by: {name}\n")
            approval = json.dumps(source, sort_keys=True).encode()
            (checkout / "approval.txt").write_bytes(approval)
            checkpoint = self.checkpoint
            checkpoint["branch"] = "refs/heads/" + source["branch"]
            checkpoint["plan"]["sha256"] = digest(plan.read_bytes())
            active, = [item for item in checkpoint["tasks"] if item["state"] == "active"]
            active.update(id=source["task"], title=source["goal"], acceptance=[source["remaining"], source["branch"]])
            assignment = {"name": name, "task": source["task"], "source": self.source, "session": session}
            checkpoint["assignments"] = [assignment]
            checkpoint["evidence"][0]["sha256"] = digest(approval)
            proof = checkpoint["evidence"][0]
            proof["task"] = source["task"]
            if capture is not None:
                projection = capture()
                fail_unless(projection["assignment"] == assignment, "Claude capture changed the exact approved assignment")
                proof = projection["evidence"]
                checkpoint["evidence"].append(proof)
                self.transcript_verification[proof["id"]] = {
                    "status": "verified", "session": session, "assistant_events": projection["assistant_events"]}
            gateway.source_evidence, gateway.source_evidence_id = proof["sha256"], proof["id"]
            fail_unless(checkpoint["revision"] == source["head"] and source["state"] == "incomplete",
                        "approved checkpoint did not keep the original incomplete branch state")
            return controller(command, *args, "--checkout", str(checkout), data=json.dumps(checkpoint))

        super().setup(root, checkout, env, gateway, save_source)
        controller("report", "--worker", name, "--id", "h1-reviewed", "--text", "Fixture preflight reviewed.")
        controller("ack", "h1-reviewed", "--holder", self.cloud_holder, "--generation", "1")
        controller("report", "--worker", name, "--id", "h1-pending", "--text", "Fixture counter check remains pending.")
        self.original_inbox = controller("inbox")
        fail_unless([report["id"] for report in controller("inbox", "--unacked")] == ["h1-pending"],
                    "H1 fixture did not establish its acknowledged and pending reports")

    def continue_once(self, root, worker, env, native, controller, attempt):
        terminal = native("get", attempt["terminal"], "--json")
        fail_unless(terminal["cwd"] == str(self.checkout) and git(self.checkout, env, "branch", "--show-current") == BRANCH
                    and git(self.checkout, env, "rev-parse", "HEAD") == self.checkpoint["revision"],
                    "native receiver is outside the saved branch and HEAD")
        pinned = {**env, "HOS_SUPERVISOR_PROJECT": PROJECT, "HOS_SUPERVISOR_ID": LOCAL,
                  "HOS_SUPERVISOR_GEN": str(attempt["generation"]), "HOS_SUPERVISOR_ACTIVATION_ID": attempt["id"],
                  "HC_TERMINAL_ID": attempt["terminal"], "HOS_MCP_LOCAL_SUPERVISOR": "1", "HOS_MCP_HANDOVER_ONLY": "1"}
        call = ("hos_handover", {"verify": True})
        expected = body(rpc(pinned, call)[0])
        git(self.checkout, env, "switch", "-q", "-c", "fixture/same-head-alias")
        try:
            fail_unless(git(self.checkout, env, "rev-parse", "HEAD") == self.checkpoint["revision"],
                        "alias must retain the approved HEAD")
            refused = rpc(pinned, call)[0]
            fail_unless(refused["isError"] and "branch does not match" in refused["content"][0]["text"]
                        and GOAL not in json.dumps(refused), "same-HEAD branch disclosed the checkpoint")
        finally:
            git(self.checkout, env, "switch", "-q", BRANCH)
        if self.transcript_verification:
            proof, = [item for item in self.checkpoint["evidence"] if item["id"] in self.transcript_verification]
            artifact = self.checkout / proof["path"]
            original = artifact.read_bytes()
            try:
                artifact.write_bytes(original + b"\n")
                refused = rpc(pinned, call)[0]
                fail_unless(refused["isError"] and self.gateway.source_session not in json.dumps(refused),
                            "changed Claude transcript evidence disclosed the checkpoint")
            finally:
                artifact.write_bytes(original)
        fail_unless(body(rpc(pinned, call)[0]) == expected, "restoring the branch did not restore the exact checkpoint")
        result = super().continue_once(root, worker, env, native, controller, attempt)
        screen = native("read", attempt["terminal"], "--json", "--lines", "0")["text"]
        saved = controller("handover-read")["handover"]
        fail_unless(all(value in screen for value in self.gateway.visible_fields)
                    and git(self.checkout, env, "branch", "--show-current") == BRANCH
                    and git(self.checkout, env, "rev-parse", "HEAD") == self.checkpoint["revision"]
                    and saved["checkpoint"] == self.checkpoint and saved["sequence"] == self.saved["sequence"]
                    and controller("inbox") == self.original_inbox,
                    f"native receiver did not visibly preserve exact unfinished branch details: {screen[-2000:]}")
        return {**result, "gate": "H1", f"source_{self.source}": self.source_version,
                "source_session": self.gateway.source_session, "source_evidence_id": self.gateway.source_evidence_id,
                "source_transcript_sha256": self.source_log_sha, "branch": BRANCH, "goal": GOAL, "remaining_task": self.task,
                "remaining_check": REMAINING, "remaining_state": "active", "evidence_sha256": self.gateway.source_evidence,
                "first_request_contained_no_pasted_checkpoint": True, "native_branch_and_head_verified": True,
                "same_head_alias_refused_and_approved_branch_restored": True,
                "no_raw_source_transcript_in_receiver_requests": True, "prior_report_acknowledgements_unchanged": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for binary in ("hc", "opencode"):
        parser.add_argument(f"--{binary}", required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--codex")
    source.add_argument("--claude")
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.scoped = False
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode, args.codex or args.claude)):
        parser.error("use absolute installed executable paths")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return subprocess.run((bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                               "--tmpfs", "/run/user", "--", sys.executable, "-B", str(Path(__file__).resolve()),
                               *sys.argv[1:], "--outside-netns", os.readlink("/proc/self/ns/net")), timeout=60).returncode
    trial = BranchTrial("codex", args.codex) if args.codex else BranchTrial("claude", args.claude)
    result = probe(args, trial.continue_once, evidence_key="continuation", before_activation=trial.setup,
                   gateway_handler=BranchGateway, expect_model_turn=True, cloud_source=trial.source)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] and "continuation" in result else 1


if __name__ == "__main__":
    sys.exit(main())
