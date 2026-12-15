"""install.sh inventory: fresh setup seeds the full HOS file set, re-runs preserve user files.

Companion to tests/test_install.py (which covers scripts/hos-install backup/activate/rollback).
Both installers must leave a working host: the backend-aware OpenCode wrapper, the isolated
HOS OpenCode config (~/.config/hos/opencode-v2/opencode/opencode.json, what the wrapper and
`hos agent` read), herdr templates and supervisor skills.
"""
import json, os, subprocess, tempfile, unittest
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
        self.env.pop("HOS_HOST_ENV", None)
        self.env.pop("HOS_WORKER_HARNESS_POLICY", None)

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
                     "hos-transcript-follow", "hos-context", "hos-context-eval", "hos-cloud-resume",
                     "hos-cloud-session-hook", "hos-handover-capture", "hos-plan-attribution"):
            self.assertTrue((home / LIB / name).is_file(), name)
        self.assertTrue(os.access(home / LIB / "hos", os.X_OK))
        driver = ROOT / "scripts/hos_pi_worker.py"
        self.assertEqual((home / LIB / driver.name).read_bytes(), driver.read_bytes())
        for name in ("hos-pi-acp", "hos-pi-supervisor", "hos-pi-supervisor-bridge", "hos-native-report", "hos-remote-scope"):
            self.assertEqual((home / LIB / name).read_bytes(), (ROOT / "scripts" / name).read_bytes())
            self.assertTrue(os.access(home / LIB / name, os.X_OK))
        for name in ("hos-numbered-read.mjs", "hos-supervisor.mjs"):
            extension = ROOT / "pi-extensions" / name
            self.assertEqual((home / LIB / extension.name).read_bytes(), extension.read_bytes())
        profiler_sources = [ROOT / "scripts" / f"hos_rocp_{name}.py"
                            for name in ("session", "unit", "activity", "lifecycle", "clock")]
        profiler_sources.append(ROOT / "docs/bench/gufo-profiler-clock.py")
        for source in profiler_sources:
            installed = home / LIB / source.name
            self.assertEqual(installed.read_bytes(), source.read_bytes(), source.name)
            self.assertTrue(os.access(installed, os.X_OK), source.name)
        self.assertEqual((home / ".local/bin/hos-activate").resolve(), home / LIB / "hos-activate")
        self.assertEqual((home / ".local/bin/hos-quota-hook").readlink(), home / LIB / "hos-quota-hook")
        self.assertEqual((home / ".local/bin/hos-cloud-resume").readlink(), home / LIB / "hos-cloud-resume")
        resume_help = subprocess.run([home / ".local/bin/hos-cloud-resume", "--help"], env=self.env,
                                     capture_output=True, text=True, timeout=5, check=True)
        self.assertIn("--expect-sequence", resume_help.stdout)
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
        self.assertEqual((home / LIB / "context" / "release-extensions.json").read_bytes(),
                         (ROOT / "context" / "extensions.json").read_bytes())
        self.assertTrue((home / LIB / "context" / "claude-mem.json").is_file())
        self.assertEqual(os.stat(home / LIB / "context" / "extensions.json").st_mode & 0o777, 0o600)
        # systemd units
        self.assertTrue((home / ".config" / "systemd" / "user" / "hos-gateway.service").is_file())

    def test_pi_only_does_not_seed_opencode_launchers(self):
        config = self.home / ".config/hos"
        config.mkdir(parents=True)
        (config / "host.env").write_text("HOS_WORKER_HARNESS_POLICY=pi-only\n")
        installed = self.run_install()
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        self.assertFalse((self.home / ".local/bin/opencode").exists())
        names = {path.stem for path in (self.home / ".config/herdr-core/templates").glob("*.md")}
        self.assertEqual(names, {"local-chat", "supervisor-claude", "supervisor-codex"})

    def test_rerun_preserves_user_files(self):
        self.assertEqual(self.run_install().returncode, 0)
        home = self.home
        (home / ".local" / "bin" / "opencode").write_text("#!/bin/sh\n# user shim\n")
        (home / ".config" / "herdr-core" / "templates" / "implementer.md").write_text("user-edited\n")
        (home / ".claude" / "skills" / "local-worker" / "SKILL.md").write_text("user skill\n")
        iso = home / ".config" / "hos" / "opencode-v2" / "opencode" / "opencode.json"
        iso.write_text('{"user": true}')
        (home / ".config" / "hos" / "host.env").write_text("SECRET=kept\n")
        hook = home / ".local/bin/hos-quota-hook"
        hook.unlink()
        hook.write_text("#!/bin/sh\n# manual quota hook\n")
        hook.chmod(0o751)
        resume = home / ".local/bin/hos-cloud-resume"
        resume.unlink()
        resume.symlink_to("manual-resume-target")
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((home / ".local" / "bin" / "opencode").read_text(), "#!/bin/sh\n# user shim\n")
        self.assertEqual((home / ".config" / "herdr-core" / "templates" / "implementer.md").read_text(),
                         "user-edited\n")
        self.assertEqual((home / ".claude" / "skills" / "local-worker" / "SKILL.md").read_text(), "user skill\n")
        self.assertEqual(iso.read_text(), '{"user": true}')
        self.assertEqual((home / ".config" / "hos" / "host.env").read_text(), "SECRET=kept\n")
        self.assertFalse(hook.is_symlink())
        self.assertEqual(hook.read_text(), "#!/bin/sh\n# manual quota hook\n")
        self.assertEqual(hook.stat().st_mode & 0o777, 0o751)
        self.assertEqual(resume.readlink(), Path("manual-resume-target"))
        self.assertIn("preserved", r.stdout)

        hook.unlink()
        hook.symlink_to("manual-hook-target")
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(hook.readlink(), Path("manual-hook-target"))

    def test_installed_quota_hook_on_path_reaches_its_private_supervisor(self):
        result = self.run_install()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        supervisor = self.home / LIB / "hos-supervisor"
        env = dict(self.env, PATH=f"{self.home / '.local/bin'}:{self.env['PATH']}",
                   HOS_SUPERVISOR_STATE_DIR=str(self.tmp / "quota-state"), HOS_SUPERVISOR_PROJECT="installer-fixture",
                   HOS_SUPERVISOR_ID="claude:fixture", HOS_SUPERVISOR_GEN="1")
        subprocess.run([supervisor, "init", "--holder", "claude:fixture"], env=env, check=True, capture_output=True)
        event = {"hook_event_name": "StopFailure", "session_id": "installer-fixture", "error": "rate_limit"}
        # A loaded runner can exhaust the hook's production deadline. Replay the
        # same event only on that diagnostic and verify the durable dedupe below.
        for _ in range(3):
            hook = subprocess.run(["hos-quota-hook", "claude", "--pinned"], env=env, input=json.dumps(event),
                                  check=True, capture_output=True, text=True, timeout=5)
            if (hook.stdout, hook.stderr) != ("", "hos-quota-hook: claude signal timed out\n"):
                break
        self.assertEqual((hook.stdout, hook.stderr), ("", ""))
        raw = subprocess.check_output([supervisor, "quota-status", "--source", "claude", "--include-signal"],
                                      env=env, text=True, timeout=5)
        state = json.loads(raw)
        self.assertEqual((state["status"], state["owner_pin"], state["detail"]),
                         ("exhausted", {"holder": "claude:fixture", "generation": 1},
                          {"error": "rate_limit", "session_id": "installer-fixture"}))
        signals = subprocess.check_output([supervisor, "signals", "--source", "claude"], env=env, text=True, timeout=5)
        self.assertEqual([row["dedupe_key"] for row in json.loads(signals)], ["installer-fixture|rate_limit"])


if __name__ == "__main__":
    unittest.main()
