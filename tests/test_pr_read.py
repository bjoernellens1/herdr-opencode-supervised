import argparse, importlib.machinery, importlib.util, io, json, unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
ld = importlib.machinery.SourceFileLoader("hos_pr_read", str(ROOT / "scripts/hos"))
hos = importlib.util.module_from_spec(importlib.util.spec_from_loader(ld.name, ld)); ld.exec_module(hos)
ENV = {"HOS_GH_READ_REPOS": "owner/repo"}
R = lambda rc=0, out="", err="": SimpleNamespace(returncode=rc, stdout=out, stderr=err)
meta = lambda head="h1", n=2: R(0, json.dumps({"headRefOid": head, "changedFiles": n}))

class PrRead(unittest.TestCase):
    def run_kind(self, kind, replies, repo="owner/repo"):
        calls = []
        def fake(cmd, **kw):
            calls.append(cmd)
            return replies.pop(0)
        out = io.StringIO()
        with patch.object(hos, "host_env", return_value=ENV), patch.object(hos.sp, "run", side_effect=fake), redirect_stdout(out):
            rc = hos.pr_read(argparse.Namespace(repository=repo, number=114, kind=kind))
        return rc, out.getvalue(), calls

    def test_single_page_listing(self):
        rc, out, calls = self.run_kind("files", [meta(n=2), R(0, "a.py\nb.rs\n"), meta(n=2)])
        self.assertEqual(rc, 0); self.assertIn("a.py\nb.rs\n", out); self.assertIn("STATUS: OK files=2 expected=2 head=h1", out)
        api = calls[1]
        self.assertEqual(api[:5], ["gh", "api", "--hostname", "github.com", "--method"])
        self.assertIn("--paginate", api); self.assertIn("repos/owner/repo/pulls/114/files?per_page=100", api)
        self.assertEqual(api[api.index("--jq") + 1], ".[].filename")
        self.assertFalse(any("diff" in part for cmd in calls for part in cmd))

    def test_multi_page_255_files(self):
        names = "".join(f"src/f{i}.py\n" for i in range(255))
        rc, out, _ = self.run_kind("files", [meta(n=255), R(0, names), meta(n=255)])
        self.assertEqual(rc, 0); self.assertEqual(out.count("src/f"), 255); self.assertIn("files=255 expected=255", out)

    def test_incomplete_listing_is_not_complete(self):
        rc, out, _ = self.run_kind("files", [meta(n=255), R(0, "a.py\n" * 100), meta(n=255)])
        self.assertEqual(rc, 5); self.assertIn("STATUS: INCOMPLETE files=100 expected=255", out)

    def test_failed_pagination_is_request_error(self):
        rc, out, _ = self.run_kind("files", [meta(n=255), R(1, "a.py\n", "HTTP 502: Bad Gateway")])
        self.assertEqual(rc, 4); self.assertIn("STATUS: REQUEST_ERROR", out); self.assertNotIn("a.py", out)

    def test_revision_change_during_listing(self):
        rc, out, _ = self.run_kind("files", [meta("h1", 2), R(0, "a.py\nb.py\n"), meta("h2", 2)])
        self.assertEqual(rc, 6); self.assertIn("STATUS: REVISION_CHANGED head h1 -> h2", out)

    def test_github_3000_file_limit_reported(self):
        rc, out, _ = self.run_kind("files", [meta(n=3500), R(0, "x\n" * 3000), meta(n=3500)])
        self.assertEqual(rc, 5); self.assertIn("at most 3000 files", out)

    def test_metadata_has_revisions_and_count_without_file_list(self):
        rc, _, calls = self.run_kind("metadata", [R(0, "{}")])
        fields = calls[0][calls[0].index("--json") + 1].split(",")
        for f in ("headRefOid", "baseRefOid", "changedFiles"):
            self.assertIn(f, fields)
        self.assertNotIn("files", fields)

    def test_no_checks(self):
        rc, out, _ = self.run_kind("checks", [R(1, "", "no checks reported on the 'x' branch\n")])
        self.assertEqual(rc, 9); self.assertIn("STATUS: NO_CHECKS", out)
        rc, out, _ = self.run_kind("checks", [R(0, "[]")])
        self.assertEqual(rc, 9)

    def test_pass_fail_pending(self):
        c = lambda *b: json.dumps([{"name": f"c{i}", "state": x.upper(), "bucket": x} for i, x in enumerate(b)])
        self.assertEqual(self.run_kind("checks", [R(0, c("pass", "skipping"))])[0], 0)
        rc, out, _ = self.run_kind("checks", [R(1, c("pass", "fail"))]); self.assertEqual(rc, 1); self.assertIn("STATUS: FAIL", out)
        rc, out, _ = self.run_kind("checks", [R(8, c("pass", "pending"))]); self.assertEqual(rc, 8); self.assertIn("STATUS: PENDING", out)
        self.assertEqual(self.run_kind("checks", [R(1, c("cancel"))])[0], 1)

    def test_auth_and_network_errors_are_not_no_checks(self):
        for err in ("HTTP 401: Bad credentials", "To get started with GitHub CLI, please run:  gh auth login",
                    "dial tcp: lookup api.github.com: no such host"):
            rc, out, _ = self.run_kind("checks", [R(4 if "auth" in err else 1, "", err)])
            self.assertEqual(rc, 4, err); self.assertIn("STATUS: REQUEST_ERROR", out); self.assertNotIn("NO_CHECKS", out)
            rc, out, _ = self.run_kind("files", [R(1, "", err)])
            self.assertEqual(rc, 4, err)

    def test_gh_config_dir_survives_isolated_xdg(self):
        envs = []
        def fake(cmd, **kw):
            envs.append(kw["env"]); return R(0, "{}")
        with patch.dict(hos.os.environ, {"XDG_CONFIG_HOME": "/tmp/isolated"}, clear=False), patch.object(hos, "host_env", return_value=ENV), \
                patch.object(hos.sp, "run", side_effect=fake):
            hos.os.environ.pop("GH_CONFIG_DIR", None)
            hos.pr_read(argparse.Namespace(repository="owner/repo", number=114, kind="metadata"))
        self.assertEqual(envs[0]["GH_CONFIG_DIR"], str(Path.home() / ".config" / "gh"))
        self.assertNotIn("GH_TOKEN", {k for k in envs[0] if k not in hos.os.environ})

    def test_unapproved_repository_rejected_before_network(self):
        with patch.object(hos, "host_env", return_value=ENV), patch.object(hos.sp, "run") as run:
            for kind in ("metadata", "files", "checks", "diff"):
                with self.assertRaises(ValueError):
                    hos.pr_read(argparse.Namespace(repository="other/repo", number=114, kind=kind))
            self.assertEqual(run.call_count, 0)

    def test_permissions_unchanged_and_extended(self):
        base = [{"action": "*", "resource": "*", "effect": "deny"}, {"action": "shell", "resource": "git diff*", "effect": "allow"}]
        with patch.object(hos, "load_base_permissions", return_value=base), patch.object(hos, "load_base_agent", return_value={"system": "S"}):
            perms = hos.local_opencode_config("gpu", "reviewer", "hos-gpu/worker", env=ENV)["agents"]["hos-reviewer"]["permissions"]
        self.assertEqual(perms[:2], base); self.assertEqual(perms[2:], hos.gpu_pr_rules(ENV))
        self.assertFalse(any(r["effect"] == "allow" and "pr-read" in r["resource"] and "owner/repo" not in r["resource"] for r in perms))

if __name__ == "__main__":
    unittest.main()
