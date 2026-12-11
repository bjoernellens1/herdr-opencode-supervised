import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import subprocess as sp
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
def load(name, script):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / "scripts" / script))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec); loader.exec_module(mod)
    return mod
ctx = load("hos_context", "hos-context")
ev = load("hos_context_eval", "hos-context-eval")
memex = load("hos_memex_fixture", "../context/eval/verify_memex.py")

class SettingsTests(unittest.TestCase):
    def test_local_settings(self):
        config = ctx.memory_overlay("quality")
        self.assertEqual(config["CLAUDE_MEM_OPENAI_COMPAT_MODEL"], "qwen4:35b-a3b")
        self.assertEqual(config["CLAUDE_MEM_OBSERVER_ENABLED"], "false")
        self.assertEqual(config["CLAUDE_MEM_QUOTA_FALLBACK_PROVIDER"], "off")
        self.assertEqual(config["CLAUDE_MEM_CLOUD_SYNC_HUB_URL"], "")
        self.assertEqual(config["CLAUDE_MEM_PROJECT_NAME_SOURCE"], "git-remote")
        self.assertEqual(ctx.memory_problems(config, config, {}), [])
        self.assertIn("environment:CLAUDE_MEM_PROVIDER",
                      ctx.memory_problems(config, config, {"CLAUDE_MEM_PROVIDER":"claude"}))

    def test_atomic_backup_preserves_other_keys_and_rejects_stale(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "settings.json"
            old = {"unrelated": 42}
            path.write_text(json.dumps(old))
            updated = {**old, **ctx.memory_overlay("balanced")}
            backup = ctx.write_config(path, old, updated)
            self.assertEqual(json.loads(backup.read_text()), old)
            self.assertEqual(json.loads(path.read_text())["unrelated"], 42)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(RuntimeError):
                ctx.write_config(path, old, old)

    def test_symlink_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "real"; target.write_text("{}")
            link = Path(temp) / "link"; link.symlink_to(target)
            with self.assertRaises(ValueError):
                ctx.load_json(link)

    def test_native_v2_graft_only(self):
        base = {"policies":[{"action":"provider.use","resource":"*","effect":"deny"}],
                "agents":{"hos-explorer":{"permissions":[{"action":"*","resource":"*","effect":"deny"}]}}}
        before = json.loads(json.dumps(base))
        wired = ctx.graft_wiring(base, "/usr/local/bin/graft")
        self.assertEqual(wired["policies"], before["policies"])
        self.assertEqual(wired["agents"]["hos-explorer"]["permissions"][0], before["agents"]["hos-explorer"]["permissions"][0])
        rules = wired["agents"]["hos-explorer"]["permissions"][1:]
        self.assertEqual({r["action"] for r in rules}, {"hos-graft_" + t for t in ctx.GRAFT_READ})
        self.assertEqual(ctx.graft_wiring(wired, "/usr/local/bin/graft"), wired)
        with self.assertRaises(ValueError):
            ctx.graft_wiring({"mcp":{"legacy":{"command":"x"}}}, "/x")

    def test_observer_stats_separates_local_agents_and_missing_usage(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "metrics.jsonl"
            rows = [
                {"source":"agent","status":200,"prompt_tokens":999},
                {"source":"observer","status":503,"seconds":0},
                {"source":"observer","status":200,"seconds":2},
                {"source":"observer","status":200,"seconds":4,"prompt_tokens":30,"completion_tokens":2,"cached_tokens":15},
            ]
            path.write_text("\n".join(json.dumps(r) for r in rows) + "\nmalformed\n")
            result = ctx.observer_stats(path)
            self.assertEqual(result["recorded_requests"], 3)
            self.assertEqual(result["deferred_503"], 1)
            self.assertEqual(result["usage_reported"], 1)
            self.assertEqual(result["known_token_totals"]["prompt_tokens"], 30)
            self.assertEqual(result["median_success_seconds"], 3)
            self.assertEqual(result["malformed_lines"], 1)

    def test_manifest(self):
        entries = json.loads((ctx.DATA / "extensions.json").read_text())
        self.assertEqual(len({x["id"] for x in entries}), len(entries))
        self.assertTrue({"memex","claude-mem","graft","rtk","context-mode","open-handoff","serena","agent-chat","agent-usage"} <= {x["id"] for x in entries})

class FixtureTests(unittest.TestCase):
    def test_memex_pin_rejects_an_unrelated_binary(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "memex"
            path.write_bytes(b"not the pinned binary")
            with self.assertRaisesRegex(ValueError, "differs from the pinned"):
                memex.memex_pin(path)

    def test_memex_usage_requires_scope_and_disjoint_native_token_buckets(self):
        with tempfile.TemporaryDirectory() as temp:
            corpus = Path(temp) / "alpha"
            expected = {"claude": (11, 13, 17, 7), "codex": (60, 40, 0, 25), "opencode": (19, 23, 29, 13)}
            keys = ("uncached_input", "cache_read", "cache_write", "output")
            events = [{"source": source, "session_id": "fixture-" + source + "-alpha",
                       "source_path": str(corpus / source), "token_usage_available": True,
                       "tokens": dict(zip(keys, values, strict=True))} for source, values in expected.items()]
            report = {"events": 3, "details": events, "total_tokens": 257}
            self.assertEqual(memex.verify_tokens(report, corpus)["codex"]["uncached_input"], 60)
            with self.assertRaisesRegex(ValueError, "exactly one usage event"):
                memex.verify_tokens({**report, "total_tokens": 297}, corpus)
            events[1]["tokens"]["uncached_input"] = 100
            with self.assertRaisesRegex(ValueError, "token buckets for codex"):
                memex.verify_tokens(report, corpus)
            events[1]["tokens"]["uncached_input"] = 60
            events[1]["source_path"] = str(corpus / ".." / "beta" / "codex")
            with self.assertRaisesRegex(ValueError, "outside the selected fixture"):
                memex.verify_tokens(report, corpus)

    def test_disposable_two_project_fixture_and_tests(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "fixture"
            result = sp.run([sys.executable, str(ROOT / "context/eval/create_fixture.py"), str(path)],
                            capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            alpha = path / "alpha/shared-name"
            beta = path / "beta/shared-name"
            worktree = path / "alpha/linked-worktree"
            self.assertTrue((worktree / ".git").is_file())
            self.assertIn("ALPHA-CONTEXT-72", (worktree / "policy.txt").read_text())
            self.assertIn("BETA-PRIVATE-FIXTURE-96", (beta / "policy.txt").read_text())
            remotes = [sp.check_output(["git", "-C", str(p), "remote", "get-url", "origin"],
                                       text=True, timeout=10).strip() for p in (alpha, beta, worktree)]
            self.assertEqual(remotes[0], remotes[2])
            self.assertNotEqual(remotes[0], remotes[1])
            self.assertTrue(remotes[0].startswith("https://example.invalid/"))
            self.assertIn("FIXTURE-R42", (alpha / "build.log").read_text())
            run = sp.run([sys.executable, "-m", "unittest", "discover"], cwd=alpha,
                         capture_output=True, text=True, timeout=10)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn("Ran 1 test", run.stderr)


class ScopedMemexTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "alpha/shared-name"
        self.source.mkdir(parents=True)
        self.git(self.source, "init", "-q")
        self.git(self.source, "commit", "-qm", "approved", "--allow-empty")
        self.revision = self.git(self.source, "rev-parse", "HEAD").strip()
        self.worktree = self.root / "alpha/private linked"
        self.git(self.source, "worktree", "add", "--detach", "-q", str(self.worktree), self.revision)
        self.index = self.root / "index"
        self.index.mkdir(mode=0o700)
        self.binary = self.root / "memex-private"
        self.binary.write_text("#!/bin/sh\nexit 97\n")
        self.binary.chmod(0o700)
        self.args = SimpleNamespace(source_checkout=str(self.source), worktree=str(self.worktree),
                                    expect_revision=self.revision, index_root=str(self.index), memex=str(self.binary),
                                    query="--literal search fixture", limit=2)
        self.record = {"machine": "local", "role": "assistant", "source": "claude", "text": "private exact marker",
                       "source_path": str(self.root / "source record.jsonl"), "session_id": "fixture", "record_id": "receipt"}

    def git(self, cwd, *args):
        return sp.check_output(("git", "-C", str(cwd), "-c", "user.name=Fixture", "-c",
                                "user.email=fixture@example.invalid", *args), text=True, stderr=sp.PIPE, timeout=5)

    def find(self, **changes):
        args = SimpleNamespace(**(vars(self.args) | changes))
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = ctx.memex_find(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_exact_linked_source_returns_the_scoped_rows(self):
        with patch.object(ctx, "memex_search", return_value=json.dumps(self.record).encode()) as search:
            code, stdout, stderr = self.find()
        self.assertEqual((code, json.loads(stdout), stderr), (0, self.record, ""))
        search.assert_called_once_with(self.binary, self.index, self.source, self.args.query, 2)
        with patch.object(ctx, "memex_search", return_value=b"") as search:
            self.assertEqual(self.find(), (0, "", ""))
        search.assert_called_once()

    def test_independent_same_name_clone_with_same_commit_is_refused(self):
        unrelated = self.root / "beta/shared-name"
        unrelated.parent.mkdir()
        self.git(self.root, "clone", "-q", str(self.source), str(unrelated))
        self.assertEqual(self.git(unrelated, "rev-parse", "HEAD").strip(), self.revision)
        other_worktree = unrelated.parent / "linked"
        self.git(unrelated, "worktree", "add", "--detach", "-q", str(other_worktree), self.revision)
        with patch.object(ctx, "memex_search") as search:
            self.assertEqual(self.find(worktree=str(other_worktree))[:2], (1, ""))
        search.assert_not_called()

    def test_path_revision_and_limit_checks_precede_search(self):
        alias = self.root / "alias"
        alias.symlink_to(self.worktree, target_is_directory=True)
        nested = self.source / "nested"
        nested.mkdir()
        failures = ({"worktree": str(alias)}, {"source_checkout": str(nested)},
                    {"worktree": f"{self.worktree}/../{self.worktree.name}"}, {"worktree": str(self.source)},
                    {"expect_revision": self.revision[:12]}, {"expect_revision": "0" * 40},
                    {"limit": 0}, {"limit": 13}, {"query": "a" * 1025})
        with patch.object(ctx, "memex_search") as search:
            for changes in failures:
                with self.subTest(changes=changes):
                    self.assertEqual(self.find(**changes)[:2], (1, ""))
        search.assert_not_called()

    def test_changed_head_after_retrieval_withholds_all_output(self):
        def revision_changed(*args):
            self.git(self.worktree, "commit", "-qm", "new revision", "--allow-empty")
            return json.dumps(self.record).encode()

        with patch.object(ctx, "memex_search", side_effect=revision_changed):
            result = self.find()
        self.assertEqual(result, (1, "", "FAILED: scoped Memex lookup refused or unavailable\n"))

    def test_malformed_excess_or_nonlocal_rows_are_never_printed(self):
        valid = json.dumps(self.record).encode()
        wrong_machine = json.dumps(dict(self.record, machine="remote-secret")).encode()
        for raw in (wrong_machine, b'{"text":"hidden payload"}', b'\n'.join((valid,) * 3), valid + b'\ninvalid'):
            with self.subTest(raw=raw), patch.object(ctx, "memex_search", return_value=raw):
                self.assertEqual(self.find(), (1, "", "FAILED: scoped Memex lookup refused or unavailable\n"))

    def test_unpinned_memex_and_broad_index_mode_never_launch_sandbox(self):
        with patch.object(ctx.shutil, "which", return_value="/usr/bin/bwrap"), patch.object(ctx, "bounded_command") as run:
            with self.assertRaisesRegex(ValueError, "differs from the HOS pin"):
                ctx.memex_search(self.binary, self.index, self.source, "marker", 2)
            self.index.chmod(0o755)
            with self.assertRaisesRegex(ValueError, "must be owner-only"):
                ctx.memex_search(self.binary, self.index, self.source, "marker", 2)
        run.assert_not_called()

    def test_installed_lookup_uses_release_pins_with_an_older_context_catalog(self):
        installed = self.root / "installed"
        data = installed / "context"
        data.mkdir(parents=True)
        (data / "extensions.json").write_text('[{"id":"memex"}]')
        digest = hashlib.sha256(self.binary.read_bytes()).hexdigest()
        (data / "release-extensions.json").write_text(json.dumps([{"id": "memex", "linux_x86_64_binary_sha256": digest}]))
        expected = json.dumps(self.record).encode()
        with patch.object(ctx, "HERE", installed), patch.object(ctx, "DATA", data), \
                patch.object(ctx.shutil, "which", return_value="/usr/bin/bwrap"), \
                patch.object(ctx, "bounded_command", return_value=expected) as run:
            self.assertEqual(ctx.memex_search(self.binary, self.index, self.source, "marker", 2), expected)
        run.assert_called_once()

    def test_bounded_subprocess_rejects_an_oversize_stream(self):
        with self.assertRaisesRegex(ValueError, "byte limit"):
            ctx.bounded_command((sys.executable, "-c", "print('a' * 32768)"), env={}, limit=128, timeout=5)


class EvalTests(unittest.TestCase):
    def row(self, arm, n=1000, accepted=True):
        return {"task":"fixture", "replicate":1, "supervisor":"claude", "model":"pinned",
                "revision":"abc", "arm":arm, "accepted":accepted, "wall_s":10,
                "usage_source":"synthetic test", "cold_or_warm":"cold", "input_uncached":n,
                "cache_read":100, "cache_write":100, "output":100, "retries":0,
                "evidence_correct":2, "evidence_total":2, "manual_handover_tokens":0}
    def test_paired_failure_is_not_hidden(self):
        result = ev.evaluate([self.row("baseline"), self.row("memory", 200, False)])
        row = result["strata"][0]["arms"]["memory"]
        self.assertIsNone(row["cloud_tokens_per_accepted"])
        self.assertIsNone(row["relative_cloud_tokens_per_accepted_reduction_pct"])
        self.assertEqual(row["acceptance_delta"], -1)
        self.assertEqual(row["baseline_pass_candidate_fail"], 1)
        self.assertAlmostEqual(row["relative_cloud_token_reduction_pct"], 800/1300*100)
    def test_unpaired_and_unknown_rejected(self):
        with self.assertRaises(ValueError):
            ev.evaluate([self.row("baseline"), {**self.row("memory"), "revision":"other"}])
        with self.assertRaises(ValueError):
            ev.evaluate([self.row("baseline"), {**self.row("memory"), "cache_read":None}])
        with self.assertRaises(ValueError):
            ev.evaluate([self.row("baseline"), self.row("baseline"), self.row("memory")])
        with self.assertRaises(ValueError):
            ev.evaluate([self.row("baseline"), {**self.row("memory"), "evidence_total": 3}])

    def campaign_fixture(self):
        manifest = {"schema_version": 1, "protocol_sha256": "a" * 64, "arms": ["baseline", "memory"], "pairs": []}
        runs, reviews = [], []
        for n in range(20):
            spec = {"task": f"fixture-{n}", "replicate": 1, "supervisor": "claude", "model": "pinned",
                    "revision": "b" * 40, "cold_or_warm": "cold", "prompt_sha256": f"{n:064x}",
                    "acceptance_sha256": f"{n + 20:064x}", "evidence_total": 2,
                    "order": manifest["arms"][::1 if n % 2 == 0 else -1]}
            manifest["pairs"].append(spec)
            for position, arm in enumerate(spec["order"], 1):
                run = self.row(arm, 1000 if arm == "baseline" else 350)
                for field in ("accepted", "evidence_correct", "evidence_total"):
                    del run[field]
                run.update({key: spec[key] for key in (*ev.PAIR_IDENTITY, "prompt_sha256")})
                run_id = f"{spec['task']}-{arm}"
                result = hashlib.sha256(run_id.encode()).hexdigest()
                accepted = arm == "baseline" or n % 2 == 0
                runs.append(dict(run, run_id=run_id, result_sha256=result, position=position))
                reviews.append({"run_id": run_id, "result_sha256": result, "accepted": accepted,
                                "acceptance_sha256": spec["acceptance_sha256"], "reviewer": "fixture-checker",
                                "acceptance_source": f"fixture://acceptance/{run_id}", "evidence_correct": 2 if accepted else 1})
        return manifest, runs, reviews

    def test_campaign_uses_only_independent_verdicts_and_counts_failed_spend(self):
        manifest, runs, reviews = self.campaign_fixture()
        report = ev.evaluate_campaign(manifest, runs, list(reversed(reviews)), "baseline")
        self.assertEqual(report["campaign"]["distinct_tasks"], 20)
        self.assertEqual(report["campaign"]["run_records"], 40)
        memory = report["strata"][0]["arms"]["memory"]
        self.assertEqual(memory["accepted"], 10)
        self.assertEqual(memory["cloud_tokens_total"], 13000)
        self.assertAlmostEqual(memory["relative_cloud_token_reduction_pct"], 50)
        self.assertEqual(memory["cloud_tokens_per_accepted"], 1300)
        self.assertAlmostEqual(memory["relative_cloud_tokens_per_accepted_reduction_pct"], 0)
        self.assertEqual(memory["baseline_pass_candidate_fail"], 10)
        self.assertEqual(memory["evidence_recall"], .75)

    def test_campaign_refuses_dropped_pairs_mismatches_and_inline_acceptance(self):
        manifest, runs, reviews = self.campaign_fixture()
        cases = (
            ("distinct frozen tasks", {**manifest, "pairs": manifest["pairs"][:-1]}, runs[:-2], reviews[:-2]),
            ("Missing frozen campaign runs", manifest, runs[:-2], reviews[:-2]),
            ("frozen prompt or arm order", manifest, [{**runs[0], "prompt_sha256": "b" * 64}, *runs[1:]], reviews),
            ("frozen prompt or arm order", manifest, [{**runs[0], "position": 2}, *runs[1:]], reviews),
            ("separate acceptance", manifest, [{**runs[0], "accepted": True}, *runs[1:]], reviews),
            ("Missing independent acceptance", manifest, runs, reviews[1:]),
            ("Duplicate independent acceptance", manifest, runs, [*reviews, reviews[0]]),
            ("differs from result or frozen check", manifest, runs, [{**reviews[0], "result_sha256": "b" * 64}, *reviews[1:]]),
            ("differs from result or frozen check", manifest, runs, [{**reviews[0], "acceptance_sha256": "b" * 64}, *reviews[1:]]),
            ("unknown is not zero", manifest, [{**runs[0], "cache_read": None}, *runs[1:]], reviews),
        )
        for index, (error, campaign, observed, verdicts) in enumerate(cases):
            with self.subTest(case=index), self.assertRaisesRegex(ValueError, error):
                ev.evaluate_campaign(campaign, observed, verdicts, "baseline")

    def test_campaign_cli_verifies_exact_pre_recorded_manifest_bytes(self):
        manifest, runs, reviews = self.campaign_fixture()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            frozen, observed, verdicts = (path / name for name in ("manifest.json", "runs.jsonl", "acceptance.jsonl"))
            frozen.write_text(json.dumps(manifest))
            for file, records in ((observed, runs), (verdicts, reviews)):
                file.write_text("\n".join(json.dumps(row) for row in records))
            digest = hashlib.sha256(frozen.read_bytes()).hexdigest()
            command = [sys.executable, str(ROOT / "scripts/hos-context-eval"), str(observed),
                       "--campaign", str(frozen), "--campaign-sha256", digest, "--acceptance", str(verdicts)]
            result = sp.run(command, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["campaign"]["manifest_sha256"], digest)
            frozen.write_text(frozen.read_text() + "\n")
            changed = sp.run(command, capture_output=True, text=True, timeout=5)
            self.assertEqual(changed.returncode, 1)
            self.assertIn("Campaign digest differs", changed.stderr)

if __name__ == "__main__":
    unittest.main()
