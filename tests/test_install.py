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


if __name__ == "__main__":
    unittest.main()
