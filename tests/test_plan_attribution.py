import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hos-plan-attribution"
PLAN = "## Component {#component}\n- [~] Verify local SIDs {#local-sid}\n  by: check-hos\n"


class PlanAttribution(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temp)
        self.repo = root / "hos"
        self.worker = root / "hos-worktree"
        self.foreign = root / "hos-other"
        self.assignments = root / "assignments"
        self.assignments.mkdir()
        for path in (self.repo, self.foreign):
            subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=HOS Fixture", "-c", "user.email=fixture@example.invalid",
             "commit", "-q", "--allow-empty", "-m", "fixture"], check=True,
        )
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "--detach", str(self.worker)], check=True)
        self.plan = self.repo / "PLAN.md"
        self.plan.write_text(PLAN)
        self.metadata = self.assignments / "check-hos.json"
        self.write_metadata(self.worker, "ses_demo1")

    def write_metadata(self, worktree, session):
        self.metadata.write_text(json.dumps({
            "name": "check-hos", "worktree": str(worktree), "session": session,
            "log": "/do/not/access/private-transcript", "task_file": "/do/not/access/private-task",
        }))

    def export(self, env=None):
        return subprocess.run([sys.executable, str(SCRIPT), "--repo", str(self.repo), "--task", "local-sid",
                               "--assignments-dir", str(self.assignments)], capture_output=True, text=True,
                              env=env, timeout=30)

    def test_exports_only_explicit_binding_across_linked_worktrees(self):
        result = self.export(env=dict(os.environ, GIT_DIR=str(self.foreign / ".git")))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "task_id": "local-sid", "assignment": "check-hos", "session_id": "ses_demo1", "agent": "opencode",
        })

    def test_rejects_missing_ambiguous_or_unscoped_plan_owner(self):
        cases = {
            "missing": PLAN.replace("  by: check-hos\n", ""),
            "ambiguous": PLAN + "  by: another-agent\n",
            "duplicate": PLAN + "- [x] Conflicting duplicate {#local-sid}\n  by: another-agent\n",
            "component": "## Local SID {#local-sid}\n  by: check-hos\n",
            "foreign": PLAN.replace("check-hos", "../outside"),
            "code fence": "```markdown\n" + PLAN + "```\n",
            "decision": "## decisions\n" + PLAN.split("\n", 1)[1],
        }
        for name, plan in cases.items():
            with self.subTest(case=name):
                self.plan.write_text(plan)
                result = self.export()
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stdout)

    def test_refuses_unrelated_project_with_shared_path_prefix(self):
        self.write_metadata(self.foreign, "ses_private")
        result = self.export()
        self.assertEqual(result.returncode, 2)
        self.assertIn("another Git project", result.stderr)
        self.assertNotIn("ses_private", result.stderr + result.stdout)

    def test_unknown_sessions_do_not_emit_a_binding(self):
        for session in (None, "../private", {"id": "ses_private"}):
            with self.subTest(session=session):
                self.write_metadata(self.worker, session)
                result = self.export()
                self.assertEqual(result.returncode, 2)
                self.assertIn("no recorded OpenCode session", result.stderr)
                self.assertFalse(result.stdout)

    def test_rejects_symlinked_assignment_metadata(self):
        target = self.assignments / "elsewhere.json"
        self.metadata.rename(target)
        self.metadata.symlink_to(target)
        result = self.export()
        self.assertEqual(result.returncode, 2)
        self.assertFalse(result.stdout)
