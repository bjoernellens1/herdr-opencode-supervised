import os, stat, subprocess, tempfile, unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hos-install"


class InstallRoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        t = self.tmp
        self.bin = t / "fakebin"; self.bin.mkdir()
        (self.bin / "systemctl").write_text("#!/bin/sh\nexit 0\n")
        self.hos = self.bin / "hos"
        self.hos.write_text('#!/bin/sh\necho \'{"assignments": []}\'\n')
        for p in (self.bin / "systemctl", self.hos):
            p.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        HOS_LIB_DIR=str(t / "lib"), HOS_BIN_DIR=str(t / "bin"),
                        HOS_OPENCODE_CONFIG_DIR=str(t / "cfg"), HOS_SYSTEMD_DIR=str(t / "sd"),
                        HOS_STATE_DIR=str(t / "state"), HOS_HOST_ENV=str(t / "host.env"))
        for d in ("lib", "bin", "cfg", "sd"):
            (t / d).mkdir()
        (t / "lib" / "hos").write_text("old-hos\n")
        (t / "cfg" / "opencode.json").write_text('{"old": true}')
        (t / "host.env").write_text("SECRET=1\n")
        repo = t / "repo"; repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        self.repo = repo

    def run_cmd(self, *a, env=None):
        return subprocess.run([str(SCRIPT), *a], env=env or self.env, capture_output=True, text=True)

    def test_backup_then_rollback_restores_and_spares_host_env(self):
        r = self.run_cmd("backup", "--repo", str(self.repo)); self.assertEqual(r.returncode, 0, r.stderr)
        (self.tmp / "lib" / "hos").write_text("new-hos\n")
        (self.tmp / "cfg" / "opencode.json").write_text('{"new": true}')
        (self.tmp / "host.env").write_text("SECRET=changed\n")
        r = self.run_cmd("rollback"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.tmp / "lib" / "hos").read_text(), "old-hos\n")
        self.assertEqual((self.tmp / "cfg" / "opencode.json").read_text(), '{"old": true}')
        self.assertEqual((self.tmp / "host.env").read_text(), "SECRET=changed\n")

    def test_rollback_removes_files_absent_before(self):
        self.run_cmd("backup", "--repo", str(self.repo))
        (self.tmp / "lib" / "gpu-server").write_text("added later")
        r = self.run_cmd("rollback"); self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.tmp / "lib" / "gpu-server").exists())

    def test_refuses_when_agent_active(self):
        self.run_cmd("backup", "--repo", str(self.repo))
        self.hos.write_text('#!/bin/sh\necho \'{"assignments": [{"state": "running"}]}\'\n')
        r = self.run_cmd("rollback")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("active agent", r.stderr)

    def test_backup_dir_is_private(self):
        self.run_cmd("backup", "--repo", str(self.repo))
        d = next((self.tmp / "state" / "repair-backups").iterdir())
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)

    def test_paths_with_spaces_roundtrip(self):
        t = self.tmp
        spaced = t / "My Tools" / "lib"; spaced.mkdir(parents=True)
        (spaced / "hos").write_text("old\n")
        env = dict(self.env, HOS_LIB_DIR=str(spaced))
        self.assertEqual(self.run_cmd("backup", "--repo", str(self.repo), env=env).returncode, 0)
        (spaced / "hos").write_text("new\n")
        r = self.run_cmd("rollback", env=env); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((spaced / "hos").read_text(), "old\n")
        self.assertFalse((t / "My").exists())

    def test_fails_closed_when_hos_unreadable(self):
        self.run_cmd("backup", "--repo", str(self.repo))
        self.hos.write_text("#!/bin/sh\nexit 3\n")
        r = self.run_cmd("rollback")
        self.assertNotEqual(r.returncode, 0); self.assertIn("unknown", r.stderr)
        self.hos.write_text("#!/bin/sh\necho not-json\n")
        r = self.run_cmd("rollback")
        self.assertNotEqual(r.returncode, 0); self.assertIn("unknown", r.stderr)

    def test_no_backup_reports_error_not_silent_exit(self):
        r = self.run_cmd("rollback")
        self.assertNotEqual(r.returncode, 0); self.assertIn("no complete backup", r.stderr)

    def test_incomplete_backup_is_never_latest(self):
        self.run_cmd("backup", "--repo", str(self.repo))
        good = next((self.tmp / "state" / "repair-backups").iterdir())
        partial = good.parent / "zzz-partial"; partial.mkdir()
        (partial / "manifest.txt").write_text("# HOS backup\nFILE\tlib/hos\t/nonexistent\t644\tdead\n")
        os.utime(partial, (9999999999, 9999999999))
        (self.tmp / "lib" / "hos").write_text("changed\n")
        r = self.run_cmd("rollback"); self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.tmp / "lib" / "hos").read_text(), "old-hos\n")

    def test_activate_failure_triggers_automatic_rollback(self):
        import shutil
        repo = self.tmp / "arepo"
        (repo / "scripts").mkdir(parents=True); (repo / "systemd").mkdir(); (repo / "tests").mkdir()
        for n in "hos gpu-server npu-server hos-mirror hos-dash hos-gateway hos-mcp hos-acp hos-transcript-follow".split():
            (repo / "scripts" / n).write_text("#!/bin/sh\necho NEW\n")
        (repo / "scripts" / "opencode-wrapper.sh").write_text("#!/bin/sh\necho NEW\n")
        (repo / "tests" / "test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n")
        g = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(g + ["add", "-A"], check=True); subprocess.run(g + ["commit", "-q", "-m", "x"], check=True)
        (self.bin / "systemctl").write_text("#!/bin/sh\nexit 1\n")   # daemon-reload fails after files were replaced
        r = self.run_cmd("activate", "--repo", str(repo))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("automatic rollback complete", r.stderr)
        self.assertEqual((self.tmp / "lib" / "hos").read_text(), "old-hos\n")
        self.assertFalse((self.tmp / "lib" / "gpu-server").exists())


if __name__ == "__main__":
    unittest.main()
