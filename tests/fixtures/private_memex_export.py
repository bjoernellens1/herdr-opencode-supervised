#!/usr/bin/env python3
"""Verify one named private Memex export with no inference or production history."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(ROOT / "context" / "eval"))
from verify_memex import ALPHA, STAMP, jsonl, sandbox

PROJECT = "memex-export-fixture"
HOLDER = "codex:export-fixture"
TASK = "private-exact-memory"
SESSION = "550e8400-e29b-41d4-a716-446655440000"
DREAM_TEXT = "Private generated memory must not leave the index."


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def verify(root, binary):
    checkout, linked, artifacts = root / "alpha", root / "linked", root / "approved-artifacts"
    checkout.mkdir()
    artifacts.mkdir()
    corpus, scratch = root / "corpus", root / "private-named-index"
    provider_root = corpus / "codex" / "sessions"
    provider_root.mkdir(parents=True)
    transcript = provider_root / "2026/07/14" / f"rollout-2026-07-14T10-01-00-{SESSION}.jsonl"
    env = {"PATH": os.defpath, "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "HOS_SUPERVISOR_STATE_DIR": str(root / "ledger")}

    def run(*argv, data=None, expected=0):
        result = subprocess.run(argv, cwd=checkout, env=env, input=data, text=True, capture_output=True, timeout=16)
        require(result.returncode == expected, f"private {Path(argv[0]).name} exit {result.returncode}: {result.stderr[:300]}")
        if expected != 0:
            require(ALPHA not in result.stderr and DREAM_TEXT not in result.stderr, "failure leaked private content")
        return result.stdout.strip()

    def ctl(*argv, data=None):
        return json.loads(run(str(SCRIPTS / "hos-supervisor"), "--project", PROJECT, *argv, data=data))

    run("git", "init", "-q")
    plan = f"- [~] Verify one native memory {{#{TASK}}}\n  by: review-worker\n".encode()
    (checkout / "PLAN.md").write_bytes(plan)
    run("git", "add", "PLAN.md")
    run("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "approved")
    revision = run("git", "rev-parse", "HEAD")
    run("git", "worktree", "add", "-q", "--detach", str(linked))
    approved = {"repository": "fixture/hos", "revision": revision,
                "plan": {"path": "PLAN.md", "sha256": hashlib.sha256(plan).hexdigest()},
                "tasks": [{"id": TASK, "title": "Verify one memory", "state": "active",
                           "acceptance": ["Verify the original cited record."]}],
                "assignments": [{"name": "review-worker", "task": TASK, "source": "codex", "session": None}],
                "pending_decisions": [], "evidence": []}
    pin = ("--holder", HOLDER, "--generation", "1")
    cloud_pin = (*pin, "--source", "codex")
    ctl("init", "--holder", HOLDER)
    ctl("handover-save", *pin, "--expect-sequence", "0", data=json.dumps(approved))
    enroll = ctl("cloud-session-enroll", *cloud_pin, "--approve", "--expect-sequence", "1", "--task", TASK,
                 "--assignment", "review-worker", "--repo", str(checkout), "--worktree", str(checkout),
                 "--provider-root", str(provider_root))
    jsonl(transcript, [
        {"type": "session_meta", "timestamp": STAMP, "payload": {"id": SESSION, "cwd": str(checkout),
                                                               "git": {"commit_hash": revision}}},
        {"type": "turn_context", "timestamp": STAMP, "payload": {"cwd": str(checkout), "model": "fixture"}},
        {"type": "response_item", "timestamp": STAMP,
         "payload": {"type": "message", "id": "fixture-native-result", "role": "assistant",
                     "content": [{"type": "output_text", "text": ALPHA}]}},
    ])
    ctl("cloud-session-bind", *cloud_pin, "--enrollment", enroll["id"],
        data=json.dumps({"session_id": SESSION, "cwd": str(checkout), "transcript_path": str(transcript),
                         "hook_event_name": "SessionStart", "source": "startup"}))
    publication = json.loads(run(str(SCRIPTS / "hos-handover-capture"), "--project", PROJECT, *cloud_pin,
                                 "--enrollment", enroll["id"], "--artifact-root", str(artifacts)))
    ctl("cloud-capture-attach", *cloud_pin, "--approve", "--expect-sequence", "1",
        "--artifact-root", str(artifacts), data=json.dumps(publication))

    # Seed only this disposable index with a deterministic proposal.
    memex = sandbox(binary, corpus, checkout, scratch)
    index = scratch / "index"
    executor = scratch / "fixture-executor.py"
    op = {"op": "add", "kind": "project_fact", "text": DREAM_TEXT, "project": "alpha", "evidence": ["r1"]}
    executor.write_text(f"import sys\nassert {ALPHA!r} in sys.stdin.read()\nprint({json.dumps({'ops': [op]})!r})\n")
    with (index / "config.toml").open("a") as config:
        command = json.dumps(["/usr/bin/python3", str(executor)])
        config.write(f'\n[dream]\nenabled = true\ntimeout_secs = 3\ncommand = {command}\n')
    memex("index", "--only-source", "codex", "--no-embeddings")
    generation = json.loads(memex("dream", "run", "--source", "codex", "--since", "2026-07-13T00:00:00Z",
                                  "--format", "json"))
    dream, = json.loads(memex("dream", "show", "--format", "json"))["dreams"]
    citation, = dream["citations"]

    def index_bytes():
        return {file.relative_to(index): hashlib.sha256(file.read_bytes()).digest()
                for file in index.rglob("*") if file.is_file()}

    index_before = index_bytes()
    existing = run(str(SCRIPTS / "hos-context"), "memex-find", "--source-checkout", str(checkout),
                   "--worktree", str(linked), "--expect-revision", revision, "--index-root", str(index),
                   "--memex", str(binary), "--query", ALPHA)
    row, = [json.loads(line) for line in existing.splitlines()]
    require(row["record_id"] == citation["rid"] and row["text"] == ALPHA, "existing private Memex lookup changed")
    before = ctl("handover-read")
    ledger = root / "ledger" / "supervisor.db"
    ledger_bytes = ledger.read_bytes()
    options = {
        "project": PROJECT, "holder": HOLDER, "generation": "1", "expect-sequence": "2", "task": TASK,
        "checkout": str(checkout), "artifact-root": str(artifacts), "index-root": str(index), "memex": str(binary),
        "dream-id": dream["id"], "dream-generation": generation["generation"], "record-id": citation["rid"],
        "native-transcript": str(transcript), "transcript-evidence": publication["evidence"]["id"],
    }

    def export(*, expected=0, **changes):
        argv = [arg for key, value in (options | changes).items() for arg in ("--" + key, value)]
        raw = run(str(SCRIPTS / "hos-context"), "memex-export", "--approve", *argv, expected=expected)
        require(ALPHA not in raw and DREAM_TEXT not in raw and citation["rid"] not in raw, "export disclosed native content")
        return json.loads(raw) if expected == 0 else raw

    require(export(expected=1, **{"expect-sequence": "1"}) == "", "stale scope exported")
    require(export(expected=1, holder="codex:other") == "", "other holder exported")
    require(export(expected=1, **{"record-id": "rid1_" + "0" * 64}) == "", "wrong exact record exported")
    index.chmod(0o755)
    require(export(expected=1) == "", "nonprivate index exported")
    index.chmod(0o700)
    original = transcript.read_bytes()
    transcript.write_bytes(original + b"\n")
    require(export(expected=1) == "", "changed captured rollout exported")
    transcript.write_bytes(original)
    first = export()
    require(export() == first and ctl("handover-read") == before and ledger.read_bytes() == ledger_bytes
            and index_bytes() == index_before, "export changed ledger/index or did not reuse the content-addressed file")
    artifact = artifacts / first["path"]
    raw = artifact.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == first["sha256"] and artifact.stat().st_mode & 0o777 == 0o600
            and all(value.encode() not in raw for value in (ALPHA, DREAM_TEXT, citation["rid"], str(transcript))),
            "private artifact exposed model content or mismatched digest")
    ctl("handover-memory-attach", *pin, "--approve", "--expect-sequence", "2", "--checkout", str(checkout),
        "--artifact-root", str(artifacts), "--id", first["id"], "--task", TASK, "--source", "memex",
        "--path", first["path"], "--sha256", first["sha256"])
    checked = ctl("handover-context", "--artifact-root", str(artifacts))
    require(checked["handover"]["sequence"] == 3 and checked["verification"]["evidence"][first["id"]] == {"status": "verified"},
            "separate explicit memory attachment did not verify")
    return {"same_named_native_record": True, "export_only_before_approval": True, "attachment_verified": True,
            "wrong_record_changed_native_file_and_stale_sequence_refused": True,
            "wrong_holder_and_nonprivate_index_refused": True, "private_metadata_only": True,
            "existing_pinned_lookup_unchanged": True, "index_bytes_unchanged": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--memex", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="hos-private-memex-export-") as directory:
        print(json.dumps(verify(Path(directory), args.memex.resolve(strict=True))))


if __name__ == "__main__":
    main()
