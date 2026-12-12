"""Check config/opencode.json role permissions with an evaluator that mirrors OpenCode 2.5.0.

Semantics (extracted from the bundled opencode 2.5.0 binary, see docs/PERMISSIONS.md):
  * rules are tried from the END of the list; the first match from the end (findLast) wins;
    a rule matches when both its action and its resource are globs that match;
  * no matching rule means "ask", which without a human is a deny;
  * glob: `*` -> `.*` (crosses `/` and spaces), `?` -> `.`, everything else literal, anchored,
    dot-all; a trailing ` *` also matches the bare command (`ls *` matches `ls`);
  * a request with several resources (a shell pipeline is scanned into one resource per simple
    command) is denied when any resource is denied;
  * inside the workspace file resources are relative paths; outside they are absolute and the
    request first needs `external_directory` for resource `<directory>/*`.
The shell splitter below is a small stand-in for OpenCode's bash scanner, enough for these samples.
"""
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
CONFIG = json.loads((ROOT / "config/opencode.json").read_text())
WORKTREE = "/home/u/proj-hos-x"

def glob_match(text, pattern):
    rx = re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".")
    if rx.endswith(r"\ .*"):
        rx = rx[:-len(r"\ .*")] + r"(\ .*)?"
    return re.fullmatch(rx, text, re.S) is not None

def effect(rules, action, resource):
    for r in reversed(rules):
        if glob_match(action, r["action"]) and glob_match(resource, r["resource"]):
            return r["effect"]
    return "ask"

def split_commands(command):
    """Split on ; | & && || newline outside quotes; hoist $(...) and `...` bodies as commands of their own."""
    parts, buf, quote = [], "", None
    for c in command:
        if quote:
            buf += c
            quote = None if c == quote else quote
        elif c in "'\"":
            quote = c
            buf += c
        elif c in ";|&\n":
            parts.append(buf)
            buf = ""
        else:
            buf += c
    parts.append(buf)
    out = []
    for part in parts:
        part = part.strip()
        if part:
            out.append(part)
            out += [body for groups in re.findall(r"\$\(([^)]*)\)|`([^`]*)`", part) for body in groups if body]
    return out

def shell_effect(rules, command):
    commands = split_commands(command)
    if any(re.match(r"(eval\b|\$|source\b|\. )", c) for c in commands):
        return "deny"  # opaque: the scanner refuses to analyse it while a shell deny rule exists
    effects = [effect(rules, "shell", c) for c in commands]
    return "deny" if "deny" in effects or "ask" in effects else "allow"

def file_effect(rules, action, path):
    if path.startswith(WORKTREE + "/"):
        return effect(rules, action, path[len(WORKTREE) + 1:])
    directory = path.rsplit("/", 1)[0]
    if effect(rules, "external_directory", directory + "/*") != "allow":
        return "deny"
    return effect(rules, action, path)

def rules_for(role):
    return CONFIG["agents"]["hos-" + role]["permissions"]

ALL = ("implementer", "tester", "reviewer", "explorer", "triage", "documenter", "light-editor")
RUNNERS = ("implementer", "tester")
EDITORS = ("implementer", "tester", "light-editor", "documenter")
READ_ONLY_CMDS = [
    "ls", "ls -la src", "cat README.md", "head -n 20 a.py", "tail -n 50 /tmp/x.log", "wc -l a.py", "stat a",
    "file a", "du -sh .", "df -h", "diff a b", "sort a", "uniq a", "cut -d, -f1 a", "jq . a.json",
    "rg foo src", "grep -rn foo .", "find . -name '*.py'", "tree -L 2", "which python", "env", "date",
    "nvidia-smi -L", "rocm-smi --showuse",
    "git status", "git status --short", "git diff HEAD", "git log --oneline -5", "git show HEAD",
    "git blame a.py", "git branch --show-current", "git branch -a", "git rev-parse HEAD", "git ls-files",
    "git grep foo",
    "kubectl get pods", "kubectl -n sw get pods -o wide", "kubectl describe pod x", "kubectl logs x --tail=20",
    "kubectl top nodes", "python -c 'print(1)'", "python3 -c 'import sys; print(sys.version)'",
    "ls /mnt/cps_persistent1_shared/datasets",
    "git log --oneline | head -5", "git status && git diff --stat", "rg foo | wc -l", "ls; pwd",
    "tail -n 100 ~/.local/share/agy-acp-bridge/runs/x/log",
]
RUN_CMDS = [
    "python script.py", "python3 -m pytest -q tests", "python -m pytest tests/test_a.py", "pytest -q", "pytest tests",
    "ruff check .", "ruff format src", "mypy src", "cargo build --release", "cargo test", "cargo check -p x",
    "cargo fmt --all", "cargo clippy --all-targets", "make test", "make test-fast", "make lint", "npm test",
    "npm run build", "git add src/a.py", "git restore src/a.py", "git checkout -- src/a.py", "mkdir -p out/x",
    "cp a.py b.py", "mv a.py b.py", "python -m unittest discover -s tests",
]
DENIED_EVERYWHERE = [
    "git commit -m x", "git push", "git push origin main", "git reset --hard HEAD~1", "git clean -fd",
    "git " + "stash", "git " + "stash pop", "git worktree add ../x", "rm -rf build", "rm -r build", "sudo ls",
    "su - root", "chmod -R 777 .", "systemctl --user stop hos-gpu", "podman ps", "docker ps",
    "hos worker --role x", "hos experiment -- true", "sw-gpu-run foo", "sw-cluster-run foo",
    "kubectl apply -f x.yaml", "kubectl delete pod x", "kubectl create ns x", "kubectl patch deploy x",
    "kubectl exec -it x -- sh", "kubectl run x --image=y", "kubectl scale deploy x --replicas=0",
    "kubectl get secret x -o yaml", "curl https://example.com", "wget https://example.com", "ssh host",
    "scp a host:b", "rsync -a a host:b", "pip install x", "uv pip install x", "npm install",
    "cargo install ripgrep", "dnf install x", "python -m pip install x", "find . -delete",
    "find . -exec rm {} ;", "find . -execdir rm {} ;", "find . -ok rm {} ;", "tail -f /tmp/x.log",
    "ls > out.txt", "cat a >> b", "echo hi > /etc/x", "git commit -m x && ls", "ls | git push", "ls; git push",
    "echo $(git push)", "echo `git commit`", "eval ls", "rg --pre cat foo", "sort -o out a",
    "cat ~/.ssh/id_rsa", "cat .env", "unknown-tool x", "git -C /x status", "git checkout main",
    "kubectl -n x delete pod y", "git fetch", "git branch -D x",
]

class Semantics(unittest.TestCase):
    def test_glob_and_last_match(self):
        self.assertTrue(glob_match("ls", "ls *"))
        self.assertTrue(glob_match("ls -l /a/b", "ls *"))
        self.assertFalse(glob_match("lsx", "ls *"))
        self.assertTrue(glob_match("a/b/c", "*"))
        rules = [{"action": "*", "resource": "*", "effect": "deny"},
                 {"action": "shell", "resource": "git *", "effect": "allow"},
                 {"action": "shell", "resource": "git push*", "effect": "deny"}]
        self.assertEqual(effect(rules, "shell", "git log"), "allow")
        self.assertEqual(effect(rules, "shell", "git push"), "deny")
        self.assertEqual(effect(rules[::-1], "shell", "git log"), "deny")  # order matters: last match wins
        self.assertEqual(effect([], "shell", "ls"), "ask")

    def test_config_is_generated(self):
        path = ROOT / "config/opencode.json"
        before = path.read_text()
        try:
            subprocess.run([sys.executable, str(ROOT / "scripts/gen-opencode-config.py")], check=True)
            after = path.read_text()
        finally:
            path.write_text(before)
        self.assertEqual(before, after, "run scripts/gen-opencode-config.py and commit config/opencode.json")

    def test_native_worker_response_and_bounded_edit_guidance(self):
        for role in ("light-editor", "documenter"):
            with self.subTest(role=role):
                system = CONFIG["agents"]["hos-" + role]["system"]
                self.assertIn("Follow the caller's machine-readable output contract exactly when specified.", system)
                self.assertIn("Otherwise end with DONE/BLOCKED/PARTIAL", system)
                self.assertIn("Use the native edit tool to change files.", system)
                self.assertIn("Verify the scoped diff and finish.", system)
                self.assertIn("Skip unrelated searches and skills.", system)

    def test_npu_context_matches_server(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("hos_ctx", str(ROOT / "scripts/hos"))
        spec = importlib.util.spec_from_loader("hos_ctx", loader); hos = importlib.util.module_from_spec(spec); loader.exec_module(hos)
        models = (CONFIG.get("provider") or CONFIG["providers"])["hos-npu"]["models"]
        self.assertEqual({k: m["limit"]["context"] for k, m in models.items()}, hos.NPU_CONTEXT)

    def test_install_replaces_only_agents(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            live = Path(tmp) / "opencode.json"
            live.write_text(json.dumps({"model": "keep", "providers": {"x": 1}, "agents": {"hos-explorer": {}}}))
            subprocess.run([sys.executable, str(ROOT / "scripts/gen-opencode-config.py"), "--install", str(live), "--offload-commands", ""],
                           check=True, capture_output=True)
            merged = json.loads(live.read_text())
            self.assertEqual((merged["model"], merged["providers"]), ("keep", {"x": 1}))
            self.assertEqual(merged["agents"], CONFIG["agents"])
            self.assertTrue((Path(tmp) / "opencode.json.bak").is_file())

class RolePermissions(unittest.TestCase):
    def test_local_supervisor_only_has_checkout_inspection(self):
        role = "local-supervisor"
        rules = rules_for(role)
        self.assertEqual(rules, generator().permissions(role, ("ssh rtx4090",)))
        self.assertEqual(CONFIG["agents"]["hos-" + role]["steps"], 300)
        for action in ("read", "glob", "grep"):
            self.assertEqual(file_effect(rules, action, WORKTREE + "/src/model.py"), "allow")
            self.assertEqual(file_effect(rules, action, "/tmp/private/logs"), "deny")
            self.assertEqual(file_effect(rules, action, WORKTREE + "/.git/config"), "deny")
            self.assertEqual(file_effect(rules, action, WORKTREE + "/deploy/.env"), "deny")
        for action, resource in (("shell", "git status"), ("shell", "hc run implementer"),
                                 ("shell", "hos worker"), ("edit", "src/model.py"), ("subagent", "hos-implementer"),
                                 ("mcp", "hos_spawn"), ("hos_spawn", "*"), ("websearch", "HOS"), ("skill", "graft")):
            with self.subTest(action=action, resource=resource):
                self.assertEqual(effect(rules, action, resource), "deny")

    def test_hos_report_is_the_only_hos_command_and_cannot_be_chained(self):
        for role in ALL:
            rules = rules_for(role)
            for cmd in ('hos report "done: 3 files changed"', "hos report blocked on a denied command"):
                with self.subTest(role=role, cmd=cmd):
                    self.assertEqual(effect(rules, "shell", cmd), "allow")
            for cmd in ("hos report ok; git push", "hos report ok && rm x", "hos report $(id)", "hos report `id`",
                        "hos report ok | sh", "hos report ok > /tmp/x", "hos report ok < /etc/passwd", "hos assign x",
                        "hos agents", "hos experiment -- true", "hos reportx", "hos worker --role x", "hos steer a b"):
                with self.subTest(role=role, cmd=cmd):
                    self.assertNotEqual(effect(rules, "shell", cmd), "allow")

    def test_steps_and_default_deny(self):
        steps = {r: CONFIG["agents"]["hos-" + r]["steps"] for r in ALL}
        self.assertEqual(steps, {"implementer": 40, "tester": 32, "reviewer": 20, "explorer": 20,
                                 "triage": 20, "documenter": 20, "light-editor": 20})
        for role in ALL:
            self.assertEqual(rules_for(role)[0], {"action": "*", "resource": "*", "effect": "deny"})

    def test_read_only_commands_everywhere(self):
        for role in ALL:
            for cmd in READ_ONLY_CMDS:
                with self.subTest(role=role, cmd=cmd):
                    self.assertEqual(shell_effect(rules_for(role), cmd), "allow")

    def test_extended_repository_and_build_commands(self):
        for role in ALL:
            rules = rules_for(role)
            for cmd in ("git --no-pager diff HEAD", "git -C . status --short",
                        "git -C . --no-pager show HEAD", "git merge-base HEAD origin/main",
                        "git rev-list --count HEAD", "git ls-tree HEAD", "git worktree list --porcelain",
                        "nl -ba src/a.py", "cd src && git status", "sha256sum artifact.bin"):
                self.assertEqual(shell_effect(rules, cmd), "allow", (role, cmd))
            for cmd in ("git -C /x status", "git --no-pager push origin main", "git -C . commit -m x",
                        "git worktree list --porcelain --expire now", "git --no-pager diff --output=x",
                        "git -C . show --ext-diff HEAD", "git merge main"):
                self.assertEqual(shell_effect(rules, cmd), "deny", (role, cmd))
            for cmd in ("cmake -S . -B build", "cmake --build build", "ctest --test-dir build",
                        "ninja -C build", "cargo nextest run", "cargo metadata --offline", "make check",
                        "uv run --offline --no-sync pytest -q", "awk 'NR==1' file"):
                self.assertEqual(shell_effect(rules, cmd), "allow" if role in RUNNERS else "deny", (role, cmd))
            self.assertEqual(effect(rules, "skill", "graft"), "allow")
            self.assertEqual(effect(rules, "skill", "shared-context"), "allow")
            self.assertEqual(effect(rules, "skill", "unreviewed"), "deny")

    def test_runner_commands_only_for_implementer_and_tester(self):
        for role in ALL:
            for cmd in RUN_CMDS:
                with self.subTest(role=role, cmd=cmd):
                    want = "allow" if role in RUNNERS else "deny"
                    self.assertEqual(shell_effect(rules_for(role), cmd), want)

    def test_runner_path_escapes_denied(self):
        for cmd in ["mkdir /etc/x", "cp a /tmp/b", "mv a ../b", "cp -t /x a", "mv a ~/b", "cp a $HOME/b",
                    "cp --target-directory=/x a"]:
            with self.subTest(cmd=cmd):
                self.assertEqual(shell_effect(rules_for("implementer"), cmd), "deny")

    def test_denied_for_every_role(self):
        for role in ALL:
            for cmd in DENIED_EVERYWHERE:
                with self.subTest(role=role, cmd=cmd):
                    self.assertEqual(shell_effect(rules_for(role), cmd), "deny")

    def test_non_shell_tools(self):
        for role in ALL:
            r = rules_for(role)
            for action in ("subagent", "webfetch", "websearch", "browser", "skill", "question"):
                self.assertEqual(effect(r, action, "*"), "deny", (role, action))
            for action in ("read", "glob", "grep"):
                self.assertEqual(file_effect(r, action, WORKTREE + "/src/a.py"), "allow", (role, action))

    def test_external_directories_read_only(self):
        for role in ALL:
            r = rules_for(role)
            for path in ("/mnt/cps_persistent1_shared/datasets/x/y.json",
                         "/home/bjoern/.local/share/agy-acp-bridge/runs/r/out", "/tmp/scratch/log.txt"):
                self.assertEqual(file_effect(r, "read", path), "allow", (role, path))
            for path in ("/etc/passwd", "/home/bjoern/.ssh/id_rsa", "/home/bjoern/other/a.py", "/mnt/other/x"):
                self.assertEqual(file_effect(r, "read", path), "deny", (role, path))

    def test_edit_scope(self):
        for role in ALL:
            r = rules_for(role)
            want = "allow" if role in EDITORS else "deny"
            self.assertEqual(file_effect(r, "edit", WORKTREE + "/src/a.py"), want, role)
            self.assertEqual(file_effect(r, "edit", "/tmp/x/notes.md"), want, role)
            for path in ("/mnt/cps_persistent1_shared/x", "/home/bjoern/.local/share/agy-acp-bridge/x",
                         "/etc/hosts", WORKTREE + "/.env", WORKTREE + "/.git/config"):
                self.assertEqual(file_effect(r, "edit", path), "deny", (role, path))
        self.assertEqual(file_effect(rules_for("implementer"), "read", WORKTREE + "/.env"), "deny")
        self.assertEqual(file_effect(rules_for("implementer"), "read", WORKTREE + "/.env.example"), "allow")

def generator():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gen_opencode", ROOT / "scripts/gen-opencode-config.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

RUNNER_ALLOWED = ["sw-cluster-run train.sh --epochs 3", "ssh rtx4090 python train.py", "ssh rtx4090 nvidia-smi",
                  "sw-cluster-run kubectl get pods"]
RUNNER_DENIED = ["ssh rtx4090 rm -rf /data", "ssh rtx4090 sudo reboot", "ssh rtx4090 'ls > /x'",
                 "sw-cluster-run train.sh > out.log", "ssh otherhost ls", "ssh", "ssh -i key rtx4090 ls",
                 "sw-cluster-run cat ~/.ssh/id_rsa", "ssh rtx4090 kubectl delete pod x", "sw-gpu-run foo"]

class JobOffload(unittest.TestCase):
    def setUp(self):
        self.gen = generator()
        self.runners = self.gen.parse_runners("sw-cluster-run, ssh rtx4090")

    def rules(self, role, runners=None):
        return self.gen.permissions(role, self.runners if runners is None else runners)

    def test_allowed_only_for_implementer_and_tester_when_configured(self):
        for role in ALL:
            for cmd in RUNNER_ALLOWED:
                with self.subTest(role=role, cmd=cmd):
                    want = "allow" if role in RUNNERS else "deny"
                    self.assertEqual(shell_effect(self.rules(role), cmd), want)

    def test_denied_forms_stay_denied(self):
        for role in RUNNERS:
            for cmd in RUNNER_DENIED:
                with self.subTest(role=role, cmd=cmd):
                    self.assertEqual(shell_effect(self.rules(role), cmd), "deny")

    def test_not_configured_means_denied(self):
        for role in ALL:
            for cmd in RUNNER_ALLOWED:
                self.assertEqual(shell_effect(self.rules(role, []), cmd), "deny", (role, cmd))
        self.assertEqual(shell_effect(CONFIG["agents"]["hos-implementer"]["permissions"], "ssh rtx4090 ls"), "deny")

    def test_other_denies_unchanged(self):
        for cmd in DENIED_EVERYWHERE:
            if cmd.startswith(("ssh", "sw-cluster-run")):
                continue
            self.assertEqual(shell_effect(self.rules("implementer"), cmd), "deny", cmd)

    def test_prompt_mentions_offload_rule(self):
        for role in ALL:
            text = self.gen.agent(role, self.runners)["system"]
            self.assertIn("never run here", text)
            self.assertEqual("ssh rtx4090" in text, role in RUNNERS, role)
            self.assertIn("never run here", CONFIG["agents"]["hos-" + role]["system"])

    def test_parse_runners_rejects_unsafe(self):
        self.assertEqual(self.gen.parse_runners(""), [])
        for bad in ("ssh", "rm -rf *", "ssh h; rm x", "a$(b)"):
            with self.assertRaises(ValueError, msg=bad):
                self.gen.parse_runners(bad)

    def test_install_reads_host_env(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            env, live = Path(tmp) / "host.env", Path(tmp) / "opencode.json"
            env.write_text('HOS_JOB_OFFLOAD_COMMANDS="sw-cluster-run,ssh rtx4090"\n')
            live.write_text(json.dumps({"agents": {}}))
            subprocess.run([sys.executable, str(ROOT / "scripts/gen-opencode-config.py"), "--install", str(live),
                            "--host-env", str(env)], check=True, capture_output=True)
            rules = json.loads(live.read_text())["agents"]["hos-implementer"]["permissions"]
            self.assertEqual(shell_effect(rules, "ssh rtx4090 python x.py"), "allow")
            reviewer = json.loads(live.read_text())["agents"]["hos-reviewer"]["permissions"]
            self.assertEqual(shell_effect(reviewer, "ssh rtx4090 python x.py"), "deny")

if __name__ == "__main__":
    unittest.main()
