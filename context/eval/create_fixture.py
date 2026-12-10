#!/usr/bin/env python3
"""Create disposable synthetic repos with distinct remotes, one linked worktree, and repeatable evidence."""
import argparse
import os
from pathlib import Path
import subprocess as sp

def git(root, *args):
    sp.run(["git", "-C", str(root), "-c", "user.name=HOS fixture",
            "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "core.hooksPath=/dev/null", *args], check=True)

def create(root):
    root = root.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    for project, rule, canary in (("alpha", "batch_limit=17", "ALPHA-CONTEXT-72"),
                                  ("beta", "batch_limit=31", "BETA-PRIVATE-FIXTURE-96")):
        path = root / project / "shared-name"
        path.mkdir(parents=True)
        git(path, "init", "-b", "main")
        # No network access or push: fake distinct identities only.
        git(path, "remote", "add", "origin", f"https://example.invalid/hos-fixtures/{project}.git")
        (path / "policy.txt").write_text(rule + "\nmarker=" + canary + "\n")
        (path / "src").mkdir()
        (path / "src/router.py").write_text(
            "def admit(value, limit):\n    return value <= limit\n")
        (path / "src/runner.py").write_text(
            "from router import admit\n\ndef run(items, limit):\n    return [x for x in items if admit(x, limit)]\n")
        (path / "test_router.py").write_text(
            "import sys, unittest\nsys.path.insert(0, 'src')\nfrom runner import run\n"
            "class TestRouter(unittest.TestCase):\n    def test_boundary(self):\n"
            "        self.assertEqual(run([16,17,18],17),[16,17])\n")
        (path / "build.log").write_text(
            "".join(f"INFO unit {n:05d}: completed\n" for n in range(5000))
            + "ERROR fixture: router boundary regression; run_id=FIXTURE-R42\n")
        git(path, "add", ".")
        git(path, "commit", "-m", "Synthetic evaluation seed")
    git(root / "alpha/shared-name", "worktree", "add", "-b", "handover",
        str(root / "alpha/linked-worktree"), "HEAD")
    print("Fixture only; never push these repositories:", root)
    print("Alpha:", root / "alpha/shared-name")
    print("Alpha linked worktree:", root / "alpha/linked-worktree")
    print("Beta:", root / "beta/shared-name")

if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("new_directory", type=Path)
    args = parser.parse_args()
    create(args.new_directory)
