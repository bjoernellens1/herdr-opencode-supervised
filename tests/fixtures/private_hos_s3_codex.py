"""Fresh native Codex G2 enrollment for the private strict-Pi S3 rehearsal."""

import hashlib
import json
from pathlib import Path
import runpy
import subprocess

from private_hos_activation import SCRIPTS
from private_hos_recovery import fail_unless
import private_cloud_session_lifecycle as scripted


HOLDER = "codex:private-s3"
TASK = "s3-reconcile"
ASSIGNMENT = "s3-final-review"
PIN = ("--holder", HOLDER, "--generation", "2")


class S3Responses(scripted.FixtureResponses):
    def do_POST(self):
        self.server.attempts += 1
        if self.server.attempts != 1:
            return self.send_error(429)
        return super().do_POST()


def native_g2(codex, repo, checkout, project, checkpoint, report, env, controller, inherited_sequence):
    root = Path("/run/hos-s3/codex-g2")
    root.mkdir(mode=0o700)
    sessions, evidence = root / "sessions", root / "evidence"
    for path in (sessions, evidence):
        path.mkdir(mode=0o700)
    manifest = root / "manifest.json"
    original_report = controller("inbox", "--unacked")
    fail_unless(len(original_report) == 1 and original_report[0]["id"] == report,
                "fresh S3 enrollment requires the original unacknowledged report")

    # The native enrollment pins PLAN.md at the repository root as well as the
    # adopted linked checkout. Keep these review bytes identical.
    plan = checkout / "PLAN.md"
    (repo / plan.name).write_bytes(plan.read_bytes())
    enroll = ("cloud-session-enroll", *PIN, "--source", "codex", "--task", TASK, "--assignment", ASSIGNMENT,
              "--repo", str(repo), "--worktree", str(checkout), "--provider-root", str(sessions))
    controller(*enroll, "--expect-sequence", str(inherited_sequence), "--approve", expect=4)
    approved = {**checkpoint, "assignments": [*checkpoint["assignments"],
                {"name": ASSIGNMENT, "task": TASK, "source": "codex", "session": None}]}
    saved = controller("handover-save", *PIN, "--expect-sequence", str(inherited_sequence), data=json.dumps(approved))
    sequence = inherited_sequence + 1
    fail_unless(saved == {"sequence": sequence, "holder": HOLDER, "generation": 2},
                "the selected G2 holder did not seal the reviewed S3 checkpoint")
    controller(*enroll, "--expect-sequence", str(sequence), expect=2)
    enrollment = controller(*enroll, "--expect-sequence", str(sequence), "--approve")
    fail_unless(enrollment == {"id": enrollment["id"], "generation": 2, "sequence": sequence,
                               "session": None, "path_bound": False}, "S3 requires a fresh native cloud enrollment")
    manifest.write_text(json.dumps({"project": project, "holder": HOLDER, "generation": 2, "provider": "codex",
                                   "enrollment": enrollment["id"], "worktree": str(checkout),
                                   "state_dir": env["HOS_SUPERVISOR_STATE_DIR"], "evidence_root": str(evidence)}))
    manifest.chmod(0o600)
    launch_env = {**env, "CODEX_HOME": str(root), "HOS_CODEX_SESSION_MANIFEST": str(manifest)}
    prompt = (checkout / "assignment.txt").read_bytes()
    scripted.CODEX_PROMPT = prompt.decode()
    scripted.CODEX_ANSWER = "Scripted S3 G2 enrollment completed."
    frozen = tuple((checkout / item["path"]).read_bytes() for item in checkpoint["evidence"])

    def invoke(*args, data=None):
        proc = subprocess.run((codex, *args), cwd=checkout, env=launch_env, input=data, capture_output=True, timeout=30)
        fail_unless(proc.returncode == 0, f"private native Codex failed ({proc.returncode}): {proc.stderr[-500:].decode(errors='replace')}")
        return proc.stdout

    version = invoke("--version").decode().strip()
    fail_unless(version == "codex-cli 0.177.4" and not any(root.glob("auth*.json")),
                "the fixture needs the pinned credential-free Codex 0.177.4 capsule")
    with scripted.provider(S3Responses) as api:
        api.attempts = 0
        profile = "hos-s3-fresh-g2"
        config = f"""
model = "{scripted.CODEX_MODEL}"
model_provider = "private_s3"
model_reasoning_effort = "high"
approval_policy = "never"
default_permissions = "{profile}"
web_search = "disabled"
check_for_update_on_startup = false

[projects."{checkout}"]
trust_level = "trusted"

[permissions.{profile}.filesystem]
":minimal" = "read"
"{checkout}" = "read"
"{checkout}/.git" = "deny"
"{codex}" = "read"
"{codex.with_name('codex-code-mode-host')}" = "read"
"{repo}" = "deny"
"{root}" = "deny"
"{env['HOS_SUPERVISOR_STATE_DIR']}" = "deny"

[permissions.{profile}.network]
enabled = false

[model_providers.private_s3]
name = "Private S3 fixture"
base_url = "http://127.0.0.1:{api.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
"""
        (root / "config.toml").write_text(config)
        invoke("sandbox", "-P", profile, "--", "/bin/sh", "-ec",
               'test -r assignment.txt && test ! -w assignment.txt && test ! -w src/planner.py && '
               'test ! -r "$HOS_CODEX_SESSION_MANIFEST" && test ! -r .git')
        result = root / "answer.txt"
        raw = invoke("exec", "--json", "--output-last-message", str(result), "-", data=prompt)
        fail_unless(api.attempts == api.requests == 1 and raw
                    and len(raw) <= 8 << 20 and result.stat().st_size <= 64 << 10,
                    "private S3 requires one bounded credential-free native request")
    evaluate = runpy.run_path(str(SCRIPTS / "hos-context-eval"))
    usage, _ = evaluate["codex_receipt"](raw, result.read_bytes())
    session, = [event["thread_id"] for _, event in evaluate["codex_jsonl"](raw, "S3 custody")
                if event["type"] == "thread.started"]
    fail_unless(controller(*enroll, "--expect-sequence", str(sequence), "--approve") ==
                {**enrollment, "session": session, "path_bound": True}, "the S3 native thread was not durably bound at G2")
    current = controller("handover-context", "--artifact-root", str(checkout))
    fail_unless(current["handover"]["checkpoint"] == approved
                and current["verification"]["plan"] == {"status": "verified"}
                and all(item["status"] == "verified" for item in current["verification"]["evidence"].values())
                and tuple((checkout / item["path"]).read_bytes() for item in checkpoint["evidence"]) == frozen
                and controller("inbox", "--unacked") == original_report,
                "native Codex changed the original S3 checkpoint artifacts or unacknowledged report")
    return {"codex": version, "owner_generation": 2, "checkpoint_sequence": sequence, "fresh_native_enrollment": True,
            "inherited_checkpoint_enrollment_refused": True, "benchmark_assignment": ASSIGNMENT,
            "scripted_cloud_requests": 1, "scripted_native_usage": usage,
            "native_receipt_sha256": hashlib.sha256(raw).hexdigest(),
            "answer_sha256": hashlib.sha256(result.read_bytes()).hexdigest()}
