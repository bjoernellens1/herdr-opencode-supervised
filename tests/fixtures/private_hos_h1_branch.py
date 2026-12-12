#!/usr/bin/env python3
"""Resume an incomplete named branch from native Codex in private Herdr/OpenCode."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from unittest.mock import patch

import private_cloud_session_lifecycle as codex_source
from private_hos_activation import CLOUD, LOCAL, PROJECT, SCRIPTS, probe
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


def native_source(root, checkout, env, revision, codex):
    profile = root / "codex-source"
    profile.mkdir(mode=0o700)
    source = {"branch": BRANCH, "head": revision, "task": TASK, "goal": GOAL, "remaining": REMAINING,
              "state": "incomplete", "preflight_sha256": digest((checkout / "preflight.txt").read_bytes())}
    reply = json.dumps(source, sort_keys=True)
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
    return version, session, actual, digest(raw)


class BranchGateway(ContinuationGateway):
    def response(self, stage, raw, model, delta, finish):
        if stage == "handover_requested":
            fail_unless(all(value.encode() not in raw for value in (SOURCE_PROMPT, self.server.source_session, GOAL, REMAINING)),
                        "the first recipient request already contained source transcript or checkpoint details")
        if stage == "checkpoint_consumed":
            checkpoint = self.server.expected_handover["handover"]["checkpoint"]
            task, = [item for item in checkpoint["tasks"] if item["state"] == "active"]
            proof, = checkpoint["evidence"]
            fail_unless(task["id"] == TASK and task["title"] == GOAL and task["acceptance"] == [REMAINING, BRANCH]
                        and proof["sha256"] == self.server.source_evidence, "received checkpoint lost remaining work or evidence")
            self.server.visible_fields = (task["title"], task["acceptance"][1], checkpoint["revision"],
                                          task["acceptance"][0], proof["sha256"])
            delta = {"content": "\n".join((self.server.receipt, *self.server.visible_fields))}
        return super().response(stage, raw, model, delta, finish)


class BranchTrial(Trial):
    def __init__(self, codex):
        super().__init__(marker=TASK)
        self.codex = codex

    def setup(self, root, checkout, env, gateway, controller):
        git(checkout, env, "switch", "-q", "-c", BRANCH)
        (checkout / "preflight.txt").write_text("First branch preflight completed; final report verification remains pending.\n")
        git(checkout, env, "add", "preflight.txt")
        git(checkout, env, "commit", "-qm", "Record incomplete fixture branch preflight")
        revision = git(checkout, env, "rev-parse", "HEAD")
        self.codex_version, session, source_text, self.source_log_sha = native_source(root, checkout, env, revision, self.codex)
        gateway.source_session = session
        gateway.source_evidence = digest(source_text.encode())

        def save_source(command, *args, data=None):
            fail_unless(command == "handover-save" and args == ("--holder", CLOUD, "--generation", "1", "--expect-sequence", "0")
                        and json.loads(data) == self.checkpoint, "unexpected fixture setup call")
            source = json.loads(source_text)
            plan = checkout / "PLAN.md"
            plan.write_text(f"# {source['goal']}\n\n- [~] {source['remaining']} {{#{source['task']}}}\n")
            (checkout / "approval.txt").write_bytes(source_text.encode())
            checkpoint = self.checkpoint
            checkpoint["branch"] = "refs/heads/" + source["branch"]
            checkpoint["plan"]["sha256"] = digest(plan.read_bytes())
            active, = [item for item in checkpoint["tasks"] if item["state"] == "active"]
            active.update(title=source["goal"], acceptance=[source["remaining"], source["branch"]])
            checkpoint["assignments"] = [{"name": "branch-codex", "task": source["task"], "source": "codex", "session": session}]
            checkpoint["evidence"][0]["sha256"] = gateway.source_evidence
            fail_unless(checkpoint["revision"] == source["head"] and source["state"] == "incomplete",
                        "approved checkpoint did not keep the original incomplete branch state")
            return controller(command, *args, "--checkout", str(checkout), data=json.dumps(checkpoint))

        super().setup(root, checkout, env, gateway, save_source)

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
        fail_unless(body(rpc(pinned, call)[0]) == expected, "restoring the branch did not restore the exact checkpoint")
        result = super().continue_once(root, worker, env, native, controller, attempt)
        screen = native("read", attempt["terminal"], "--json", "--lines", "0")["text"]
        saved = controller("handover-read")["handover"]
        fail_unless(all(value in screen for value in self.gateway.visible_fields)
                    and git(self.checkout, env, "branch", "--show-current") == BRANCH
                    and git(self.checkout, env, "rev-parse", "HEAD") == self.checkpoint["revision"]
                    and saved["checkpoint"] == self.checkpoint and saved["sequence"] == self.saved["sequence"],
                    f"native receiver did not visibly preserve exact unfinished branch details: {screen[-2000:]}")
        return {**result, "gate": "H1", "source_codex": self.codex_version, "source_session": self.gateway.source_session,
                "source_transcript_sha256": self.source_log_sha, "branch": BRANCH, "goal": GOAL, "remaining_task": TASK,
                "remaining_check": REMAINING, "remaining_state": "active", "evidence_sha256": self.gateway.source_evidence,
                "first_request_contained_no_pasted_checkpoint": True, "native_branch_and_head_verified": True,
                "same_head_alias_refused_and_approved_branch_restored": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for binary in ("hc", "opencode", "codex"):
        parser.add_argument(f"--{binary}", required=True)
    parser.add_argument("--outside-netns", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.scoped = False
    if not all(Path(exe).is_absolute() for exe in (args.hc, args.opencode, args.codex)):
        parser.error("use absolute installed executable paths")
    if args.outside_netns is None:
        bwrap = shutil.which("bwrap")
        if not bwrap:
            parser.error("Bubblewrap is required")
        return subprocess.run((bwrap, "--die-with-parent", "--new-session", "--unshare-pid", "--unshare-net", "--unshare-ipc",
                               "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                               "--tmpfs", "/run/user", "--", sys.executable, "-B", str(Path(__file__).resolve()),
                               *sys.argv[1:], "--outside-netns", os.readlink("/proc/self/ns/net")), timeout=60).returncode
    trial = BranchTrial(args.codex)
    result = probe(args, trial.continue_once, evidence_key="continuation", before_activation=trial.setup,
                   gateway_handler=BranchGateway, expect_model_turn=True)
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] and "continuation" in result else 1


if __name__ == "__main__":
    sys.exit(main())
