import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hos-plan-attribution"
PLAN = "## Component {#component}\n- [~] Verify local SIDs {#local-sid}\n  by: check-hos\n"


@pytest.fixture
def paths(tmp_path):
    repo = tmp_path / "hos"
    worker = tmp_path / "hos-worktree"
    foreign = tmp_path / "hos-other"
    assignments = tmp_path / "assignments"
    assignments.mkdir()
    for root in (repo, foreign):
        subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=HOS Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "fixture"], check=True,
    )
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "--detach", str(worker)], check=True)
    (repo / "PLAN.md").write_text(PLAN)
    (assignments / "check-hos.json").write_text(json.dumps({
        "name": "check-hos", "worktree": str(worker), "session": "ses_demo1",
        "log": "/do/not/access/private-transcript", "task_file": "/do/not/access/private-task",
    }))
    return repo, worker, foreign, assignments


def export(paths, task="local-sid", env=None):
    repo, _, _, assignments = paths
    return subprocess.run([sys.executable, str(SCRIPT), "--repo", str(repo), "--task", task,
                           "--assignments-dir", str(assignments)], capture_output=True, text=True, env=env, timeout=30)


def test_exports_only_explicit_binding_across_linked_worktrees(paths):
    _, _, foreign, _ = paths
    result = export(paths, env=dict(os.environ, GIT_DIR=str(foreign / ".git")))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "task_id": "local-sid", "assignment": "check-hos", "session_id": "ses_demo1", "agent": "opencode",
    }


@pytest.mark.parametrize("plan", [
    PLAN.replace("  by: check-hos\n", ""),
    PLAN + "  by: another-agent\n",
    PLAN + "- [x] Conflicting duplicate {#local-sid}\n  by: another-agent\n",
    "## Local SID {#local-sid}\n  by: check-hos\n",
    PLAN.replace("check-hos", "../outside"),
    "```markdown\n" + PLAN + "```\n",
    "## decisions\n" + PLAN.split("\n", 1)[1],
])
def test_rejects_missing_ambiguous_or_unscoped_plan_owner(paths, plan):
    (paths[0] / "PLAN.md").write_text(plan)
    result = export(paths)
    assert result.returncode == 2
    assert not result.stdout


def test_refuses_unrelated_project_with_shared_path_prefix(paths):
    _, _, foreign, assignments = paths
    (assignments / "check-hos.json").write_text(json.dumps({
        "name": "check-hos", "worktree": str(foreign), "session": "ses_private",
    }))
    result = export(paths)
    assert result.returncode == 2
    assert "another Git project" in result.stderr
    assert "ses_private" not in result.stderr + result.stdout


@pytest.mark.parametrize("session", [None, "../private", {"id": "ses_private"}])
def test_unknown_sessions_do_not_emit_a_binding(paths, session):
    _, worker, _, assignments = paths
    (assignments / "check-hos.json").write_text(json.dumps({
        "name": "check-hos", "worktree": str(worker), "session": session,
    }))
    result = export(paths)
    assert result.returncode == 2
    assert "no recorded OpenCode session" in result.stderr
    assert not result.stdout


def test_rejects_symlinked_assignment_metadata(paths):
    assignments = paths[3]
    original = assignments / "check-hos.json"
    target = assignments / "elsewhere.json"
    original.rename(target)
    original.symlink_to(target)
    result = export(paths)
    assert result.returncode == 2
    assert not result.stdout
