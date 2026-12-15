import json, os, stat, subprocess, tempfile, unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "hos-install"
IDLE_STATUS = """gpu: server inactive, lease free, assignments: -
npu: server inactive, lease free, assignments: -
admission lease: free
gpu lease: free
npu lease: free
gpu inactive listening: False
npu inactive listening: False
"""
FREE_LANES = {"gpu": "free", "npu": "free"}
IDLE_AGENTS = {"assignments": [], "leases": FREE_LANES, "agent_slots": FREE_LANES, "terminals": []}
PROFILER_SOURCES = tuple(
    Path("scripts") / f"hos_rocp_{name}.py"
    for name in ("session", "unit", "activity", "lifecycle", "clock")
) + (Path("docs/bench/gufo-profiler-clock.py"),)


class InstallRoundTrip(unittest.TestCase):
    def setUp(self):
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.tmp = Path(tempdir.name)
        t = self.tmp
        self.bin = t / "fakebin"; self.bin.mkdir()
        (self.bin / "systemctl").write_text("#!/bin/sh\nexit 0\n")
        self.hos = self.bin / "hos"
        self.set_runtime()
        for p in (self.bin / "systemctl", self.hos):
            p.chmod(0o755)
        self.env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}",
                        HOS_LIB_DIR=str(t / "lib"), HOS_BIN_DIR=str(t / "bin"),
                        HOS_OPENCODE_CONFIG_DIR=str(t / "cfg"), HOS_SYSTEMD_DIR=str(t / "sd"),
                        HOS_STATE_DIR=str(t / "state"), HOS_HOST_ENV=str(t / "host.env"),
                        HOME=str(t / "home"), CLAUDE_CONFIG_DIR=str(t / "claude-cfg"),
                        HOS_AGENTS_DIR=str(t / "agents-cfg"))
        for d in ("lib", "bin", "cfg", "sd", "home", "claude-cfg", "agents-cfg"):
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

    def set_runtime(self, agents=IDLE_AGENTS, status=IDLE_STATUS):
        self.hos.write_text(
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "agents) cat <<'JSON'\n"
            f"{json.dumps(agents)}\nJSON\n;;\n"
            "status) cat <<'STATUS'\n"
            f"{status.rstrip()}\nSTATUS\n;;\n"
            "esac\n"
        )

    def make_full_repo(self, name):
        repo = self.tmp / name
        for d in ("scripts", "systemd", "tests", "context", "config"):
            (repo / d).mkdir(parents=True)
        scripts = ("hos hos-supervisor hos-activate hos-quota-hook gpu-server npu-server hos-mirror hos-dash "
                   "hos-gateway hos-mcp hos-acp hos-transcript-follow hos-context hos-context-eval "
                   "hos-cloud-resume hos-cloud-session-hook hos-handover-capture hos-plan-attribution "
                   "hos-managed-chat hos-managed-chat-sandbox hos-managed-acp hos-managed-acp-parent.py hos-pi-acp "
                   "hos-pi-supervisor hos-pi-supervisor-bridge hos-native-report "
                   "hos-remote-scope "
                   "hos_pi_worker.py hos_gpu_activity.py hos_xdna_activity.py hos_overlap_measure.py")
        for n in scripts.split():
            (repo / "scripts" / n).write_text("#!/bin/sh\necho NEW\n")
        for source in PROFILER_SOURCES:
            path = repo / source
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"# Fixture for {source}\n")
        (repo / "scripts" / "opencode-wrapper.sh").write_text("#!/bin/sh\necho NEW\n")
        plugin = repo / "opencode-plugins/hos-strict-scoped-gpu"
        plugin.mkdir(parents=True)
        (plugin / "index.js").write_text("fixture plugin\n")
        extension = repo / "pi-extensions/hos-numbered-read.mjs"
        extension.parent.mkdir()
        extension.write_text("// fixture Pi extension\n")
        (extension.parent / "hos-supervisor.mjs").write_text("// fixture Pi supervisor extension\n")
        (repo / "context" / "extensions.json").write_text('{"ext": "repo"}')
        (repo / "context" / "claude-mem.json").write_text('{"mem": "repo"}')
        (repo / "config" / "opencode.json").write_text('{"models": "release"}')
        (repo / "herdr" / "templates").mkdir(parents=True)
        for n in ("implementer", "newrole"):
            (repo / "herdr" / "templates" / f"{n}.md").write_text(f"template {n}\n")
        (repo / "claude" / "skills" / "local-worker").mkdir(parents=True)
        (repo / "claude" / "skills" / "local-worker" / "SKILL.md").write_text("claude skill repo\n")
        (repo / "codex" / "skills" / "local-worker").mkdir(parents=True)
        (repo / "codex" / "skills" / "local-worker" / "SKILL.md").write_text("codex skill repo\n")
        (repo / "context" / "skills" / "shared-context").mkdir(parents=True)
        (repo / "context" / "skills" / "shared-context" / "SKILL.md").write_text("shared context repo\n")
        (repo / "tests" / "test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n")
        g = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(g + ["add", "-A"], check=True); subprocess.run(g + ["commit", "-q", "-m", "x"], check=True)
        return repo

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

    def test_strict_plugin_activation_and_rollback(self):
        repo = self.make_full_repo("plugin-repo")
        plugin = self.tmp / "lib/hos-strict-scoped-gpu/index.js"
        for existing in (False, True):
            with self.subTest(existing=existing):
                backup = self.tmp / f"plugin-backup-{existing}"
                if existing:
                    plugin.write_text("previous plugin\n")
                    plugin.chmod(0o640)
                result = self.run_cmd("backup", "--repo", str(repo), "--backup", str(backup))
                self.assertEqual(result.returncode, 0, result.stderr)
                result = self.run_cmd("activate", "--repo", str(repo), "--backup", str(backup))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(plugin.read_text(), "fixture plugin\n")
                self.assertEqual(stat.S_IMODE(plugin.stat().st_mode), 0o600)
                result = self.run_cmd("rollback", "--backup", str(backup))
                self.assertEqual(result.returncode, 0, result.stderr)
                if existing:
                    self.assertEqual(plugin.read_text(), "previous plugin\n")
                    self.assertEqual(stat.S_IMODE(plugin.stat().st_mode), 0o640)
                else:
                    self.assertFalse(plugin.exists())

    def test_profiler_activation_and_rollback(self):
        repo = self.make_full_repo("profiler-repo")
        runtime = self.tmp / "lib"
        previous = runtime / "gufo-profiler-clock.py"
        previous.write_text("# Previous clock witness\n")
        previous.chmod(0o640)
        backup = self.tmp / "profiler-backup"
        result = self.run_cmd("backup", "--repo", str(repo), "--backup", str(backup))
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_cmd("activate", "--repo", str(repo), "--backup", str(backup))
        self.assertEqual(result.returncode, 0, result.stderr)
        for source in PROFILER_SOURCES:
            installed = runtime / source.name
            self.assertEqual(installed.read_bytes(), (repo / source).read_bytes())
            self.assertEqual(stat.S_IMODE(installed.stat().st_mode), 0o755)
        result = self.run_cmd("rollback", "--backup", str(backup))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(previous.read_text(), "# Previous clock witness\n")
        self.assertEqual(stat.S_IMODE(previous.stat().st_mode), 0o640)
        for source in PROFILER_SOURCES[:-1]:
            self.assertFalse((runtime / source.name).exists(), source.name)

    def test_refuses_when_agent_active(self):
        self.run_cmd("backup", "--repo", str(self.repo))
        self.set_runtime({**IDLE_AGENTS, "assignments": [{"state": "running", "holds_lease": False}]})
        r = self.run_cmd("rollback")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("active agent", r.stderr)

    def test_backup_dir_is_private(self):
        self.run_cmd("backup", "--repo", str(self.repo))
        d = next((self.tmp / "state" / "repair-backups").iterdir())
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)

    def test_release_and_tests_share_private_scratch(self):
        repo = self.make_full_repo("scratch-repo")
        runtime = self.tmp / "run"
        runtime.mkdir(mode=0o700)
        fallback = self.tmp / "fallback"
        fallback.mkdir()
        shared = self.tmp / "shared"
        shared.mkdir()
        # The CI harness uses umask 077. Keep this fixture deliberately shared.
        shared.chmod(0o755)
        alias = self.tmp / "runtime-alias"
        alias.symlink_to(runtime)
        (repo / "tests/test_scratch.py").write_text(
            "import os, stat, tempfile, unittest\n"
            "from pathlib import Path\n"
            "class Scratch(unittest.TestCase):\n"
            "    def test_private_stage(self):\n"
            "        tmp = Path(tempfile.gettempdir())\n"
            "        self.assertEqual(tmp.parent.parent, Path(os.environ['INSTALLER_EXPECTED_TMP']))\n"
            "        self.assertEqual(stat.S_IMODE(tmp.parent.stat().st_mode), 0o700)\n"
            "        staged = tmp.parent / 'release/scripts/hos'\n"
            "        self.assertEqual(staged.read_bytes(), Path('scripts/hos').read_bytes())\n"
        )
        for candidate, expected in ((runtime, runtime), (shared, fallback),
                                    (alias, fallback), (self.tmp / "missing", fallback)):
            with self.subTest(runtime=candidate.name):
                env = dict(self.env, TMPDIR=str(fallback), XDG_RUNTIME_DIR=str(candidate),
                           INSTALLER_EXPECTED_TMP=str(expected))
                result = self.run_cmd("activate", "--repo", str(repo), env=env)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(list(runtime.iterdir()), [])
                self.assertEqual(list(fallback.iterdir()), [])

    def test_activation_tests_isolate_harness_policy_from_live_checks(self):
        repo = self.make_full_repo("policy-repo")
        runtime = self.tmp / "run"
        runtime.mkdir(mode=0o700)
        host_profile = Path(self.env["HOS_HOST_ENV"])
        profile_text = "HOS_WORKER_HARNESS_POLICY=pi-only\nSECRET=fixture\n"
        host_profile.write_text(profile_text)
        trace = self.tmp / "policy-trace"
        shebang, body = self.hos.read_text().split("\n", 1)
        self.hos.write_text(
            shebang + "\n"
            "printf '%s\\t%s\\t%s\\n' \"$1\" \"$HOS_HOST_ENV\" \"$HOS_WORKER_HARNESS_POLICY\" "
            '>> "$INSTALLER_POLICY_TRACE"\n' + body
        )
        (repo / "tests/test_profile_scope.py").write_text(
            "import os, stat, tempfile, unittest\n"
            "from pathlib import Path\n"
            "class ProfileScope(unittest.TestCase):\n"
            "    def test_private_mixed_profile(self):\n"
            "        profile = Path(os.environ['HOS_HOST_ENV'])\n"
            "        mode = profile.lstat().st_mode\n"
            "        self.assertTrue(stat.S_ISREG(mode))\n"
            "        self.assertEqual(stat.S_IMODE(mode), 0o600)\n"
            "        self.assertEqual(profile.parent, Path(tempfile.gettempdir()).parent)\n"
            "        self.assertEqual(profile.read_bytes(), b'')\n"
            "        self.assertEqual(os.environ['HOS_WORKER_HARNESS_POLICY'], 'mixed')\n"
            "        with Path(os.environ['INSTALLER_POLICY_TRACE']).open('a') as trace:\n"
            "            trace.write('tests\\n')\n"
        )
        env = dict(self.env, HOS_WORKER_HARNESS_POLICY="pi-only",
                   XDG_RUNTIME_DIR=str(runtime), INSTALLER_POLICY_TRACE=str(trace))
        result = self.run_cmd("activate", "--repo", str(repo), env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("hos doctor ok", result.stdout)
        self.assertEqual(trace.read_text().splitlines(), [
            f"agents\t{host_profile}\tpi-only", f"status\t{host_profile}\tpi-only",
            "tests",
            f"agents\t{host_profile}\tpi-only", f"status\t{host_profile}\tpi-only",
            f"doctor\t{host_profile}\tpi-only",
        ])
        self.assertEqual(host_profile.read_text(), profile_text)
        saved_profile, = (self.tmp / "state/repair-backups").glob("*/config/host.env")
        self.assertEqual(saved_profile.read_text(), profile_text)
        self.assertEqual(list(runtime.iterdir()), [])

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

    def test_roundtrip_restores_regular_alias_without_following_current_link(self):
        repo = self.make_full_repo("aliasrepo")
        lib = self.tmp / "lib" / "hos"
        bindir = self.tmp / "bin"
        bin_hos = bindir / "hos"
        bin_hos.write_text("original alias content\n")
        bin_hos.chmod(0o751)
        (bindir / "hos-context").symlink_to("dangling-context")
        result = self.run_cmd("activate", "--repo", str(repo))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(bin_hos.readlink(), lib)
        result = self.run_cmd("rollback")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(bin_hos.is_symlink())
        self.assertEqual(bin_hos.read_text(), "original alias content\n")
        self.assertEqual(stat.S_IMODE(bin_hos.stat().st_mode), 0o751)
        self.assertEqual(lib.read_text(), "old-hos\n")
        self.assertEqual((bindir / "hos-context").readlink(), Path("dangling-context"))

    def test_invalid_backup_keeps_installed_files_untouched(self):
        lib = self.tmp / "lib" / "hos"
        (self.tmp / "bin" / "hos-context").symlink_to("old-context")
        for case in ("missing file", "mode", "digest", "missing link", "wrong link", "missing row"):
            with self.subTest(case=case):
                backup = self.tmp / case
                lib.write_text("old-hos\n")
                result = self.run_cmd("backup", "--repo", str(self.repo), "--backup", str(backup))
                self.assertEqual(result.returncode, 0, result.stderr)
                lib.write_text("new-hos\n")
                saved_link = backup / "bin" / "hos-context"
                saved_file = backup / "lib" / "hos"
                if case == "missing file":
                    saved_file.unlink()
                elif case == "mode":
                    saved_file.chmod(0o751)
                elif case == "digest":
                    saved_file.write_text("damaged\n")
                elif case in ("missing link", "wrong link"):
                    saved_link.unlink()
                    if case == "wrong link":
                        saved_link.symlink_to("another-context")
                else:
                    manifest = backup / "manifest.txt"
                    manifest.write_text("".join(
                        line for line in manifest.read_text().splitlines(keepends=True)
                        if "\tbin/hos-context\t" not in line
                    ))
                result = self.run_cmd("rollback", "--backup", str(backup))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("inventory verification failed", result.stderr)
                self.assertEqual(lib.read_text(), "new-hos\n")

    def test_legacy_manifest_rolls_back_but_cannot_cover_new_activation_targets(self):
        repo = self.make_full_repo("legacyrepo")
        backup = self.tmp / "legacy"
        self.assertEqual(self.run_cmd("backup", "--repo", str(repo), "--backup", str(backup)).returncode, 0)
        manifest = backup / "manifest.txt"
        manifest.write_text("".join(
            line for line in manifest.read_text().splitlines(keepends=True)
            if not line.startswith(("# inventory:", "# inventory-sha256:")) and "hos-activate\t" not in line
        ))
        result = self.run_cmd("activate", "--repo", str(repo), "--backup", str(backup))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("activation snapshot verification", result.stderr)
        self.assertIn("missing activation target: lib/hos-activate", result.stderr)
        lib = self.tmp / "lib" / "hos"
        self.assertEqual(lib.read_text(), "old-hos\n")
        lib.write_text("new-hos\n")
        result = self.run_cmd("rollback", "--backup", str(backup))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(lib.read_text(), "old-hos\n")

    def test_idle_preflight_requires_complete_unambiguous_evidence(self):
        repo = self.make_full_repo("idleeprepo")
        cases = (
            ({}, IDLE_STATUS),
            ({**IDLE_AGENTS, "assignments": {}}, IDLE_STATUS),
            ({**IDLE_AGENTS, "assignments": [{"state": "done", "holds_lease": "false"}]}, IDLE_STATUS),
            ({**IDLE_AGENTS, "agent_slots": {"gpu": "held", "npu": "free"}}, IDLE_STATUS),
            (IDLE_AGENTS, "status unavailable"),
            (IDLE_AGENTS, IDLE_STATUS.replace("gpu inactive listening: False", "gpu inactive listening: True")),
            (IDLE_AGENTS, IDLE_STATUS.replace("gpu: server inactive", "gpu: server deactivating")),
            (IDLE_AGENTS, IDLE_STATUS + "admission lease: held\n"),
            (IDLE_AGENTS, IDLE_STATUS.replace("assignments: -", "assignments: -, shared: worker")),
        )
        for agents, status in cases:
            with self.subTest(agents=agents, status=status):
                self.set_runtime(agents, status)
                result = self.run_cmd("activate", "--repo", str(repo))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("activation initial idle check", result.stderr)
                self.assertIn("refusing", result.stderr)
                self.assertEqual((self.tmp / "lib" / "hos").read_text(), "old-hos\n")
                self.assertFalse((self.tmp / "state" / "repair-backups").exists())

    def test_bad_preflight_reports_stage_without_dumping_configuration(self):
        repo = self.make_full_repo("cfgrepo")
        config = self.tmp / "bad.json"
        config.write_text('"credential-canary" broken JSON')
        result = self.run_cmd("activate", "--repo", str(repo), "--config", str(config))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("activation configuration preflight", result.stderr)
        self.assertNotIn("credential-canary", result.stderr)
        repo = self.tmp / "unknown_repo"
        result = self.run_cmd("activate", "--repo", str(repo))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("activation repository preflight", result.stderr)

    def test_failed_tests_keep_one_private_bounded_diagnostic(self):
        repo = self.make_full_repo("failrepo")
        # Discovery includes new test fixtures without marking the tracked checkout dirty.
        (repo / "tests/test_failure.py").write_text(
            "import sys, unittest\n"
            "class Failure(unittest.TestCase):\n"
            "    def test_install_failure(self):\n"
            "        sys.stderr.write('A' * 200000 + 'stdout-secret-canary\\n')\n"
            "        for i in range(1000):\n"
            "            with self.subTest(secret='subject-secret-canary', attempt=i):\n"
            "                self.fail('credential-canary, host-state-canary')\n"
        )
        backup = self.tmp / "custom snapshot"
        self.assertEqual(self.run_cmd("backup", "--repo", str(repo), "--backup", str(backup)).returncode, 0)
        runtime = self.tmp / "run"
        runtime.mkdir(mode=0o700)
        result = self.run_cmd("activate", "--repo", str(repo), "--backup", str(backup),
                              env=dict(self.env, XDG_RUNTIME_DIR=str(runtime)))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("activation tests", result.stderr)
        self.assertIn("test suite failed (exit 1)", result.stderr)
        self.assertEqual(list(runtime.iterdir()), [])
        log, = backup.glob("activation-tests.*.log")
        self.assertIn(str(log), result.stderr)
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertLessEqual(log.stat().st_size, 65536)
        text = log.read_text()
        self.assertIn("FAIL: test_install_failure (test_failure.Failure.test_install_failure)", text)
        self.assertIn("tests/test_failure.py:7", text)
        self.assertIn("AssertionError", text)
        self.assertIn("diagnostic log truncated", text)
        self.assertNotIn("-secret-canary", result.stdout + result.stderr + text)
        self.assertNotIn("credential-canary", result.stdout + result.stderr + text)
        self.assertNotIn("host-state-canary", result.stdout + result.stderr + text)
        self.assertEqual((self.tmp / "lib/hos").read_text(), "old-hos\n")
        self.assertFalse((self.tmp / "bin/hos").exists())
        self.assertEqual(self.run_cmd("rollback", "--backup", str(backup)).returncode, 0)

    def test_final_idle_failure_has_own_stage_and_no_host_output(self):
        repo = self.make_full_repo("finalidle")
        original = self.hos.read_text()
        marker = self.tmp / "first status"
        self.hos.write_text(original.replace("status) cat <<'STATUS'", f"""status)
if [ -e '{marker}' ]; then
  printf '%s\\n' 'HOST-STATE-CANARY'
  exit 1
fi
touch '{marker}'
cat <<'STATUS'"""))
        result = self.run_cmd("activate", "--repo", str(repo))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("activation final idle check", result.stderr)
        self.assertNotIn("HOST-STATE-CANARY", result.stdout + result.stderr)
        self.assertFalse(list((self.tmp / "state/repair-backups").glob("*/activation-tests.*.log")))
        self.assertEqual((self.tmp / "lib/hos").read_text(), "old-hos\n")

    def ci_release(self):
        repo = self.make_full_repo("ci-release")
        (repo / "scripts/hos-install").write_bytes(SCRIPT.read_bytes())
        (repo / "tests/test_ok.py").write_text(
            "import unittest\nclass LocalSuite(unittest.TestCase):\n"
            "    def test_local_suite_ran(self): self.fail()\n"
        )
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "CI fixture release"], check=True)
        revision = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        repository = "bjoernellens1/herdr-opencode-supervised"
        endpoint = f"repos/{repository}/actions/runs/42"
        gh = self.bin / "gh"
        gh.write_text(
            "#!/usr/bin/env python3\nimport json, os, sys\n"
            "if sys.argv[1:4] != ['api', '--hostname', 'github.com']: sys.exit(1)\n"
            "print(json.dumps(json.loads(os.environ['TEST_CI_RESPONSES'])[sys.argv[4]]))\n"
        )
        gh.chmod(0o755)
        completion = {"head_sha": revision, "status": "completed", "conclusion": "success"}
        run = {**completion, "id": 42, "event": "push", "head_branch": "main",
               "path": ".github/workflows/check.yml", "run_attempt": 2,
               "repository": {"full_name": repository}, "head_repository": {"full_name": repository}}
        job = {**completion, "name": "checks", "run_id": 42, "run_attempt": 2}
        return repo, endpoint, run, job

    def test_activation_reuses_exact_ci_checks_and_keeps_final_idle_check(self):
        repo, endpoint, run, job = self.ci_release()
        env = dict(self.env, TEST_CI_RESPONSES=json.dumps({
            endpoint: run, f"{endpoint}/attempts/2/jobs": {"jobs": [job]},
        }))
        status = self.hos.read_text()
        marker = self.tmp / "checked-initial-idle"
        self.hos.write_text(status.replace("status) cat <<'STATUS'", f"""status)
test ! -e '{marker}' || exit 1
touch '{marker}'
cat <<'STATUS'"""))
        args = ("activate", "--repo", str(repo), "--ci-run", "42")
        result = self.run_cmd(*args, env=env)
        self.assertIn(f"Verified offline checks for {run['head_sha']}", result.stdout)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("activation final idle check", result.stderr)
        self.assertEqual((self.tmp / "lib/hos").read_text(), "old-hos\n")

        self.hos.write_text(status)
        other_installer = self.tmp / "other-hos-install"
        other_installer.write_bytes(SCRIPT.read_bytes() + b"\n")
        other_installer.chmod(0o755)
        result = subprocess.run([str(other_installer), *args], env=env, capture_output=True, text=True)
        self.assertIn("running local offline tests", result.stdout)
        self.assertIn("test suite failed", result.stderr)

        result = self.run_cmd(*args, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.tmp / "lib/hos").read_bytes(), (repo / "scripts/hos").read_bytes())

    def test_activation_reruns_local_suite_when_ci_does_not_prove_release(self):
        repo, endpoint, run, job = self.ci_release()
        cases = {
            "wrong revision": ({**run, "head_sha": "1" * 40}, [job]),
            "PR merge checkout": ({**run, "event": "pull_request"}, [job]),
            "other workflow": ({**run, "path": ".github/workflows/other.yml"}, [job]),
            "fork": ({**run, "head_repository": {"full_name": "other/repo"}}, [job]),
            "failed run": ({**run, "conclusion": "failure"}, [job]),
            "skipped gate": (run, [{**job, "conclusion": "skipped"}]),
            "stale attempt": (run, [{**job, "run_attempt": 1}]),
            "missing gate": (run, []),
            "API unavailable": (None, []),
        }
        backup = self.tmp / "ci-fallback-backup"
        before = self.run_cmd("backup", "--repo", str(repo), "--backup", str(backup))
        self.assertEqual(before.returncode, 0, before.stderr)
        for label, (response, jobs) in cases.items():
            with self.subTest(label=label):
                responses = {endpoint: response, f"{endpoint}/attempts/2/jobs": {"jobs": jobs}} if response else {}
                env = dict(self.env, TEST_CI_RESPONSES=json.dumps(responses))
                result = self.run_cmd("activate", "--repo", str(repo), "--backup", str(backup), "--ci-run", "42", env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("running local offline tests", result.stdout)
                self.assertIn("test suite failed", result.stderr)
                self.assertEqual((self.tmp / "lib/hos").read_text(), "old-hos\n")

    def test_activate_installs_context_scripts_data_and_bin_links(self):
        repo = self.make_full_repo("ctxrepo")
        r = self.run_cmd("activate", "--repo", str(repo)); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(list((self.tmp / "state/repair-backups").glob("*/activation-tests.*.log")))
        lib, bindir = self.tmp / "lib", self.tmp / "bin"
        for n in ("hos-activate", "hos-context", "hos-context-eval"):
            self.assertTrue((lib / n).is_file(), n)
            self.assertTrue(os.access(lib / n, os.X_OK), n)
            self.assertTrue(os.path.islink(bindir / n), n)
            self.assertEqual(os.readlink(bindir / n), str(lib / n))
        driver = repo / "scripts" / "hos_pi_worker.py"
        self.assertEqual((lib / driver.name).read_bytes(), driver.read_bytes())
        for name in ("hos-pi-acp", "hos-pi-supervisor", "hos-pi-supervisor-bridge", "hos-native-report", "hos-remote-scope"):
            self.assertEqual((lib / name).read_bytes(), (repo / "scripts" / name).read_bytes())
            self.assertTrue(os.access(lib / name, os.X_OK))
        for name in ("hos-numbered-read.mjs", "hos-supervisor.mjs"):
            extension = repo / "pi-extensions" / name
            self.assertEqual((lib / extension.name).read_bytes(), extension.read_bytes())
        self.assertEqual((lib / "context" / "extensions.json").read_text(), '{"ext": "repo"}')
        self.assertEqual((lib / "context" / "claude-mem.json").read_text(), '{"mem": "repo"}')
        m = next((self.tmp / "state" / "repair-backups").iterdir()) / "manifest.txt"
        for rel in ("lib/hos-activate\t", "bin/hos-activate\t", "lib/hos-context\t", "lib/hos-context-eval\t",
                    "lib/hos_pi_worker.py\t", "lib/hos-numbered-read.mjs\t", "lib/hos-supervisor.mjs\t",
                    "lib/hos-pi-supervisor\t", "lib/hos-pi-supervisor-bridge\t", "lib/hos-remote-scope\t",
                    "bin/hos-context\t", "bin/hos-context-eval\t",
                    "context/extensions.json\t", "context/claude-mem.json\t", "context/release-extensions.json\t"):
            self.assertIn(rel, m.read_text(), rel)

    def test_activate_keeps_existing_context_data(self):
        repo = self.make_full_repo("ctxrepo2")
        (self.tmp / "lib" / "context").mkdir()
        (self.tmp / "lib" / "context" / "extensions.json").write_text('{"ext": "local"}')
        r = self.run_cmd("activate", "--repo", str(repo)); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((self.tmp / "lib" / "context" / "extensions.json").read_text(), '{"ext": "local"}')
        self.assertEqual((self.tmp / "lib" / "context" / "claude-mem.json").read_text(), '{"mem": "repo"}')
        self.assertEqual((self.tmp / "lib" / "context" / "release-extensions.json").read_text(), '{"ext": "repo"}')

    def test_additive_commands_are_reinstalled_and_rolled_back_from_sealed_snapshots(self):
        repo = self.make_full_repo("quota-hook-repo")
        hook = self.tmp / "bin/hos-quota-hook"
        target = self.tmp / "lib/hos-quota-hook"
        resume, resume_target = self.tmp / "bin/hos-cloud-resume", self.tmp / "lib/hos-cloud-resume"
        other = self.tmp / "bin/local-hook"
        other.write_text("unrelated fixture\n")
        before, installed = self.tmp / "before", self.tmp / "installed"
        for backup, kind in ((before, "ABSENT"), (installed, "SYMLINK")):
            result = self.run_cmd("backup", "--repo", str(repo), "--backup", str(backup))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"{kind}\tbin/hos-quota-hook\t{hook}", (backup / "manifest.txt").read_text())
            self.assertIn(f"{kind}\tbin/hos-cloud-resume\t{resume}", (backup / "manifest.txt").read_text())
            result = self.run_cmd("activate", "--repo", str(repo), "--backup", str(backup))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(hook.readlink(), target)
            self.assertEqual(resume.readlink(), resume_target)
        hook.unlink()
        resume.unlink()
        result = self.run_cmd("rollback", "--backup", str(installed))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(hook.readlink(), target)
        self.assertEqual(resume.readlink(), resume_target)
        result = self.run_cmd("rollback", "--backup", str(before))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(os.path.lexists(hook))
        self.assertFalse(target.exists())
        self.assertFalse(os.path.lexists(resume))
        self.assertFalse(resume_target.exists())
        self.assertEqual(other.read_text(), "unrelated fixture\n")

    def test_quota_hook_preserves_manually_installed_file_and_dangling_link(self):
        repo = self.make_full_repo("quota-hook-preserve-repo")
        hook = self.tmp / "bin/hos-quota-hook"
        for kind in ("FILE", "SYMLINK"):
            with self.subTest(kind=kind):
                hook.unlink(missing_ok=True)
                if kind == "FILE":
                    hook.write_text("#!/bin/sh\n# manual hook\n")
                    hook.chmod(0o751)
                else:
                    hook.symlink_to("manual-hook-target")
                backup = self.tmp / kind
                result = self.run_cmd("backup", "--repo", str(repo), "--backup", str(backup))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"{kind}\tbin/hos-quota-hook\t{hook}", (backup / "manifest.txt").read_text())
                original = hook.lstat()
                result = self.run_cmd("activate", "--repo", str(repo), "--backup", str(backup))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((hook.lstat().st_ino, hook.lstat().st_mtime_ns), (original.st_ino, original.st_mtime_ns))
                hook.unlink()
                result = self.run_cmd("rollback", "--backup", str(backup))
                self.assertEqual(result.returncode, 0, result.stderr)
                if kind == "FILE":
                    self.assertFalse(hook.is_symlink())
                    self.assertEqual(hook.read_text(), "#!/bin/sh\n# manual hook\n")
                    self.assertEqual(stat.S_IMODE(hook.stat().st_mode), 0o751)
                else:
                    self.assertEqual(hook.readlink(), Path("manual-hook-target"))

    def test_context_roundtrip_second_activate_rollback_restores_state(self):
        repo = self.make_full_repo("ctxrepo3")
        lib, bindir = self.tmp / "lib", self.tmp / "bin"
        self.assertEqual(self.run_cmd("activate", "--repo", str(repo)).returncode, 0)
        self.assertEqual(self.run_cmd("activate", "--repo", str(repo)).returncode, 0)  # latest backup now holds the activated state
        (lib / "hos-context").write_text("tampered\n")
        (lib / "context" / "extensions.json").write_text("tampered\n")
        os.unlink(bindir / "hos-context")
        os.unlink(lib / "context" / "claude-mem.json")
        r = self.run_cmd("rollback"); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((lib / "hos-context").read_text(), "#!/bin/sh\necho NEW\n")
        self.assertEqual((lib / "context" / "extensions.json").read_text(), '{"ext": "repo"}')
        self.assertEqual((lib / "context" / "claude-mem.json").read_text(), '{"mem": "repo"}')
        self.assertEqual(os.readlink(bindir / "hos-context"), str(lib / "hos-context"))
        self.assertTrue((lib / "hos-context-eval").is_file())
        self.assertTrue(os.path.islink(bindir / "hos-context-eval"))

    def test_activate_failure_triggers_automatic_rollback(self):
        repo = self.make_full_repo("arepo")
        (self.bin / "systemctl").write_text("#!/bin/sh\nexit 1\n")   # daemon-reload fails after files were replaced
        r = self.run_cmd("activate", "--repo", str(repo))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("automatic rollback complete", r.stderr)
        self.assertEqual((self.tmp / "lib" / "hos").read_text(), "old-hos\n")
        self.assertFalse((self.tmp / "lib" / "gpu-server").exists())
        self.assertFalse((self.tmp / "lib" / "hos-context").exists())
        self.assertFalse((self.tmp / "lib" / "hos-remote-scope").exists())
        self.assertFalse(os.path.lexists(self.tmp / "bin" / "hos-context"))
        self.assertFalse(os.path.lexists(self.tmp / "bin" / "hos-quota-hook"))
        self.assertFalse(os.path.lexists(self.tmp / "bin" / "hos-cloud-resume"))
        self.assertFalse((self.tmp / "lib" / "context" / "extensions.json").exists())
        self.assertFalse((self.tmp / "lib" / "context" / "claude-mem.json").exists())
        # additive files installed before the failure must be removed by the rollback
        tpl = self.tmp / "home" / ".config" / "herdr-core" / "templates"
        self.assertFalse((tpl / "newrole.md").exists())
        self.assertFalse((self.tmp / "claude-cfg" / "skills" / "local-worker" / "SKILL.md").exists())
        self.assertFalse((self.tmp / "agents-cfg" / "skills" / "shared-context" / "SKILL.md").exists())

    def test_activate_adds_templates_and_skills_preserving_existing(self):
        repo = self.make_full_repo("tplrepo")
        tpl = self.tmp / "home" / ".config" / "herdr-core" / "templates"
        tpl.mkdir(parents=True)
        (tpl / "implementer.md").write_text("user-edited template\n")
        claude_skill = self.tmp / "claude-cfg" / "skills" / "local-worker"
        claude_skill.mkdir(parents=True)
        (claude_skill / "SKILL.md").write_text("user-edited skill\n")
        r = self.run_cmd("activate", "--repo", str(repo))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((tpl / "implementer.md").read_text(), "user-edited template\n")
        self.assertEqual((tpl / "newrole.md").read_text(), "template newrole\n")
        self.assertEqual((claude_skill / "SKILL.md").read_text(), "user-edited skill\n")
        self.assertEqual((self.tmp / "claude-cfg" / "skills" / "shared-context" / "SKILL.md").read_text(),
                         "shared context repo\n")
        self.assertEqual((self.tmp / "agents-cfg" / "skills" / "local-worker" / "SKILL.md").read_text(),
                         "codex skill repo\n")
        self.assertEqual((self.tmp / "agents-cfg" / "skills" / "shared-context" / "SKILL.md").read_text(),
                         "shared context repo\n")

    def test_pi_only_retires_stock_opencode_launchers_and_rollback_restores_them(self):
        repo = self.make_full_repo("pi-templates")
        shipped = repo / "herdr" / "templates"
        templates = self.tmp / "home/.config/herdr-core/templates"
        templates.mkdir(parents=True)
        for role in ("implementer", "tester"):
            (shipped / f"{role}.md").write_bytes(
                (SCRIPT.parent.parent / "herdr/templates" / f"{role}.md").read_bytes()
            )
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(git + ["add", "herdr/templates"], check=True)
        subprocess.run(git + ["commit", "-qm", "Include old worker templates"], check=True)
        stock = (shipped / "implementer.md").read_bytes()
        stock_wrapper = (repo / "scripts/opencode-wrapper.sh").read_bytes()
        wrapper = self.tmp / "bin/opencode"
        wrapper.write_bytes(stock_wrapper)
        (templates / "implementer.md").write_bytes(stock)
        (templates / "tester.md").write_text("operator override\n")
        (self.tmp / "host.env").write_text("HOS_WORKER_HARNESS_POLICY=pi-only\n")

        activation = self.run_cmd("activate", "--repo", str(repo))
        self.assertEqual(activation.returncode, 0, activation.stderr)
        self.assertFalse((templates / "implementer.md").exists())
        self.assertFalse(wrapper.exists())
        self.assertEqual((templates / "tester.md").read_text(), "operator override\n")
        self.assertTrue((templates / "newrole.md").is_file())

        rollback = self.run_cmd("rollback")
        self.assertEqual(rollback.returncode, 0, rollback.stderr)
        self.assertEqual((templates / "implementer.md").read_bytes(), stock)
        self.assertEqual(wrapper.read_bytes(), stock_wrapper)
        self.assertEqual((templates / "tester.md").read_text(), "operator override\n")

    def test_backup_and_activate_use_the_same_reviewed_package_inventory(self):
        repo = self.make_full_repo("pinned-package")
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(git + ["mv", "herdr/templates/newrole.md", "herdr/templates/pinned-role.md"], check=True)
        (repo / "systemd/hos-reviewed.timer").write_text("[Timer]\nOnBootSec=5min\n")
        (repo / ".gitignore").write_text("systemd/local.timer\n")
        subprocess.run(git + ["add", ".gitignore", "systemd/hos-reviewed.timer"], check=True)
        subprocess.run(git + ["commit", "-qm", "Rename role and add reviewed timer"], check=True)
        revision = subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip()
        (repo / "herdr/templates/local.md").write_text("local notes\n")
        (repo / "systemd/local.timer").write_text("# local fixture\n")
        (repo / "harmless.txt").write_text("untracked notes\n")
        backup = self.tmp / "pinned-backup"
        result = self.run_cmd("backup", "--repo", str(repo), "--backup", str(backup))
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = (backup / "manifest.txt").read_text()
        self.assertIn(f"# repo_commit: {revision}\n", manifest)
        self.assertIn("templates/pinned-role.md\t", manifest)
        self.assertIn("systemd/hos-reviewed.timer\t", manifest)
        self.assertNotIn("templates/local.md\t", manifest)
        self.assertNotIn("systemd/local.timer\t", manifest)

        result = self.run_cmd("activate", "--repo", str(repo), "--expect", revision, "--backup", str(backup))
        self.assertEqual(result.returncode, 0, result.stderr)
        tpl = self.tmp / "home/.config/herdr-core/templates"
        self.assertEqual((tpl / "pinned-role.md").read_text(), "template newrole\n")
        self.assertFalse((tpl / "newrole.md").exists())
        self.assertFalse((tpl / "local.md").exists())
        self.assertEqual((self.tmp / "sd/hos-reviewed.timer").read_text(), "[Timer]\nOnBootSec=5min\n")
        self.assertFalse((self.tmp / "sd/local.timer").exists())
        self.assertEqual(self.run_cmd("rollback", "--backup", str(backup)).returncode, 0)
        self.assertFalse((tpl / "pinned-role.md").exists())
        self.assertFalse((self.tmp / "sd/hos-reviewed.timer").exists())

    def test_activate_refuses_missing_reviewed_required_package_file(self):
        repo = self.make_full_repo("missing-release-file")
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(git + ["rm", "-q", "scripts/hos-supervisor"], check=True)
        subprocess.run(git + ["commit", "-qm", "Remove supervisor from fixture revision"], check=True)
        (repo / "scripts/hos-supervisor").write_text("# untracked fixture\n")
        result = self.run_cmd("activate", "--repo", str(repo))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("reviewed release is missing scripts/hos-supervisor", result.stderr)
        self.assertEqual((self.tmp / "lib/hos").read_text(), "old-hos\n")
        self.assertFalse((self.tmp / "state/repair-backups").exists())

    def test_activate_rechecks_the_checkout_after_running_tests(self):
        repo = self.make_full_repo("checkout-changed")
        (repo / "tests/test_updates_fixture.py").write_text(
            "from pathlib import Path\n"
            "import unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_update_fixture(self):\n"
            "        Path('herdr/templates/newrole.md').write_text('updated fixture\\n')\n"
        )
        result = self.run_cmd("activate", "--repo", str(repo))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("activation final repository check", result.stderr)
        self.assertIn("uncommitted tracked changes", result.stderr)
        self.assertEqual((self.tmp / "lib/hos").read_text(), "old-hos\n")

    def test_templates_and_skills_backup_and_rollback(self):
        repo = self.make_full_repo("tplrepo2")
        tpl = self.tmp / "home" / ".config" / "herdr-core" / "templates"
        tpl.mkdir(parents=True)
        (tpl / "implementer.md").write_text("user-edited template\n")
        self.assertEqual(self.run_cmd("backup", "--repo", str(repo)).returncode, 0)
        m = next((self.tmp / "state" / "repair-backups").iterdir()) / "manifest.txt"
        text = m.read_text()
        for rel in ("templates/implementer.md\t", "templates/newrole.md\t",
                    "skills/claude-local-worker\t", "skills/agents-local-worker\t",
                    "skills/claude-shared-context\t", "skills/agents-shared-context\t"):
            self.assertIn(rel, text, rel)
        self.assertEqual(self.run_cmd("activate", "--repo", str(repo)).returncode, 0)
        # tamper with what existed before, keep what activate added
        (tpl / "implementer.md").write_text("tampered\n")
        (tpl / "newrole.md").write_text("tampered\n")
        r = self.run_cmd("rollback")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((tpl / "implementer.md").read_text(), "user-edited template\n")
        self.assertFalse((tpl / "newrole.md").exists())   # absent before activate -> removed
        self.assertFalse((self.tmp / "agents-cfg" / "skills" / "local-worker" / "SKILL.md").exists())


if __name__ == "__main__":
    unittest.main()
