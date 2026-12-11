"""install.sh inventory: fresh setup seeds the full HOS file set, re-runs preserve user files.

Companion to tests/test_install.py (which covers scripts/hos-install backup/activate/rollback).
Both installers must leave a working host: the backend-aware OpenCode wrapper, the isolated
HOS OpenCode config (~/.config/hos/opencode-v2/opencode/opencode.json, what the wrapper and
`hos agent` read), herdr templates and supervisor skills.
"""
import os, subprocess, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts" / "install.sh"
LIB = ".local/lib/herdr-opencode-supervised"


class InstallShTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        t = self.tmp
        self.home = t / "home"; self.home.mkdir()
        fakebin = t / "fakebin"; fakebin.mkdir()
        systemctl = fakebin / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 0\n")
        systemctl.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{fakebin}:{os.environ['PATH']}", HOME=str(self.home))
        self.env.pop("CLAUDE_CONFIG_DIR", None)

    def run_install(self):
        return subprocess.run(["bash", str(INSTALL)], env=self.env, capture_output=True, text=True)

    def test_fresh_install_seeds_full_inventory(self):
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        home = self.home
        # backend-aware wrapper (routes `opencode --backend <gpu|npu>` through hos agent)
        wrapper = home / ".local" / "bin" / "opencode"
        self.assertTrue(wrapper.is_file())
        self.assertTrue(os.access(wrapper, os.X_OK))
        self.assertIn("HOS OpenCode wrapper", wrapper.read_text())
        # runtime scripts
        for name in ("hos", "hos-gateway", "hos-supervisor", "hos-activate", "hos-quota-hook", "gpu-server",
                     "npu-server", "hos-mirror", "hos-dash", "hos-mcp", "hos-acp",
                     "hos-transcript-follow", "hos-context", "hos-context-eval"):
            self.assertTrue((home / LIB / name).is_file(), name)
        self.assertTrue(os.access(home / LIB / "hos", os.X_OK))
        self.assertEqual((home / ".local/bin/hos-activate").resolve(), home / LIB / "hos-activate")
        plugin = home / LIB / "hos-strict-scoped-gpu/index.js"
        self.assertEqual(plugin.read_bytes(), (ROOT / "opencode-plugins/hos-strict-scoped-gpu/index.js").read_bytes())
        self.assertEqual(plugin.stat().st_mode & 0o777, 0o600)
        # isolated HOS OpenCode config (XDG_CONFIG_HOME=~/.config/hos/opencode-v2) + standard location
        repo_config = (ROOT / "config" / "opencode.json").read_text()
        iso = home / ".config" / "hos" / "opencode-v2" / "opencode" / "opencode.json"
        self.assertEqual(iso.read_text(), repo_config)
        self.assertEqual((home / ".config" / "opencode" / "opencode.json").read_text(), repo_config)
        # herdr templates
        repo_tpls = sorted(p.name for p in (ROOT / "herdr" / "templates").glob("*.md"))
        self.assertTrue(repo_tpls)
        self.assertEqual(sorted(p.name for p in (home / ".config" / "herdr-core" / "templates").glob("*.md")),
                         repo_tpls)
        # supervisor skills (Claude + Codex/agents), shared context in both
        for base in (home / ".claude", home / ".agents"):
            self.assertTrue((base / "skills" / "local-worker" / "SKILL.md").is_file(), base)
            self.assertTrue((base / "skills" / "shared-context" / "SKILL.md").is_file(), base)
        # host settings and context data
        self.assertTrue((home / ".config" / "hos" / "host.env").is_file())
        self.assertTrue((home / LIB / "context" / "extensions.json").is_file())
        self.assertTrue((home / LIB / "context" / "claude-mem.json").is_file())
        self.assertEqual(os.stat(home / LIB / "context" / "extensions.json").st_mode & 0o777, 0o600)
        # systemd units
        self.assertTrue((home / ".config" / "systemd" / "user" / "hos-gateway.service").is_file())

    def test_rerun_preserves_user_files(self):
        self.assertEqual(self.run_install().returncode, 0)
        home = self.home
        (home / ".local" / "bin" / "opencode").write_text("#!/bin/sh\n# user shim\n")
        (home / ".config" / "herdr-core" / "templates" / "implementer.md").write_text("user-edited\n")
        (home / ".claude" / "skills" / "local-worker" / "SKILL.md").write_text("user skill\n")
        iso = home / ".config" / "hos" / "opencode-v2" / "opencode" / "opencode.json"
        iso.write_text('{"user": true}')
        (home / ".config" / "hos" / "host.env").write_text("SECRET=kept\n")
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((home / ".local" / "bin" / "opencode").read_text(), "#!/bin/sh\n# user shim\n")
        self.assertEqual((home / ".config" / "herdr-core" / "templates" / "implementer.md").read_text(),
                         "user-edited\n")
        self.assertEqual((home / ".claude" / "skills" / "local-worker" / "SKILL.md").read_text(), "user skill\n")
        self.assertEqual(iso.read_text(), '{"user": true}')
        self.assertEqual((home / ".config" / "hos" / "host.env").read_text(), "SECRET=kept\n")
        self.assertIn("preserved", r.stdout)


if __name__ == "__main__":
    unittest.main()
