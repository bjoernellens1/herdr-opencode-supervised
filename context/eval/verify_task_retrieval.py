#!/usr/bin/env python3
"""Screen offline Memex retrieval on the frozen HOS task questions."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time

from hos_tasks import REPOSITORY, REVISION, TASKS
from verify_memex import jsonl, memex_pin, sandbox


ROOT = Path(__file__).resolve().parents[2]
EXCERPTS = (
    ("README.md", 3, "ad467e1b2919c85a7924f2bc6df1b64904666b7e0fd94d409a402226f5b1d693"),
    ("docs/SETUP.md", 3, "51b63cbe412aa8b08064fe91960000bece25a3c5b184d53c00374848e7ad8c47"),
    ("docs/ASSIGNMENTS.md", 8, "c058c11d545f87f0462e277397dc3437841f3a5bf33e62304c08de2d01f8c25a"),
    ("docs/GPU_PROFILES.md", 2, "893e5e69bc477052af91927aa1e2b96ee9638474a5d8b08b65b240fd7666340e"),
    ("docs/SCOPED_DELEGATION.md", 7, "fc6b5716cc5dafe0da97b0ad542924d329a28b2f4e3540474d62ca1145591907"),
    ("docs/CONTEXT_HANDOVER.md", 4, "720e2352d1a3aa089bdeeb2dde88362e0e96b246bab3db7ad10b0edb12ca10c4"),
)
STATIC_TOPICS = {
    "navigation": "docs/ASSIGNMENTS.md",
    "triage": "docs/GPU_PROFILES.md",
    "review": "docs/SCOPED_DELEGATION.md",
    "transfer": "docs/CONTEXT_HANDOVER.md",
}
STOP_WORDS = frozenset(
    "and are can does find for from had has have its locate may new one only return "
    "same set than that the them then this two use was when whether which who will with".split()
)
STAMP = "2026-07-14T10:01:00Z"
LIMIT = 3


def git(*args):
    env = {"PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.check_output(
        ["git", "-c", "protocol.allow=never", "-c", "protocol.file.allow=always",
         "-c", "core.hooksPath=/dev/null", *args], env=env, text=True, timeout=30
    )


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def task_query(request):
    question = request.split(" Return ", 1)[0]
    words = re.findall(r"[a-z][a-z0-9_]{2,}", question.lower())
    return " ".join(dict.fromkeys(word for word in words if word not in STOP_WORDS))


def build_index(binary, repository, scratch):
    pin = memex_pin(binary)
    source, linked, corpus = (scratch / name for name in ("source", "linked", "corpus"))
    git("clone", "--quiet", "--shared", "--no-checkout", "--", str(repository), str(source))
    git("-C", str(source), "remote", "set-url", "origin", REPOSITORY)
    git("-C", str(source), "checkout", "--quiet", "--detach", REVISION)
    git("-C", str(source), "worktree", "add", "--quiet", "--detach", str(linked), REVISION)

    records = {}
    for number, (path, last_line, excerpt_digest) in enumerate(EXCERPTS, 1):
        blob = git("-C", str(source), "show", f"{REVISION}:{path}")
        excerpt = "\n".join(blob.splitlines()[:last_line]).rstrip()
        if digest(excerpt) != excerpt_digest:
            raise ValueError(f"History excerpt differs from the original cold campaign: {path}")
        session = f"hos-frozen-history-{number}"
        transcript = corpus / "codex/sessions/2026/07/14" / f"rollout-{session}.jsonl"
        text = f"{path}\n{excerpt}"
        jsonl(transcript, [
            {"type": "session_meta", "timestamp": STAMP, "payload": {"id": session, "cwd": str(source)}},
            {"type": "response_item", "timestamp": STAMP, "payload": {
                "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}],
            }},
        ])
        records[session] = {"path": path, "source_path": str(transcript), "text": text,
                            "excerpt_sha256": excerpt_digest}

    index_root = scratch / "memex-state"
    native = sandbox(binary, corpus, source, index_root)
    if native("--version") != f"memex {pin['release'].removeprefix('v')}":
        raise ValueError("Memex version differs from the release pin")
    native("index", "--only-source", "codex", "--no-embeddings")
    # Initialize the SQLite sidecars while the scratch index is still writable.
    # The measured HOS lookups open the completed index read-only.
    native("search", "HOS", "--cwd", str(source), "--machine", "local", "--mode", "lexical",
           "--content", "conversations", "--limit", "1", "--format", "jsonl")
    lookup = [sys.executable, "-I", "-B", str(ROOT / "scripts/hos-context"), "memex-find",
              "--source-checkout", str(source), "--expect-revision", REVISION,
              "--memex", str(binary), "--index-root", str(index_root / "index"), "--limit", str(LIMIT)]
    return pin["release"], source, linked, records, lookup


def verified_hits(native_rows, seeded):
    hits = []
    seen = set()
    for row in map(json.loads, native_rows.splitlines()):
        record = seeded.get(row["session_id"])
        if (record is None or row["machine"] != "local" or row["source"] != "codex"
                or row["role"] != "assistant" or row["source_path"] != record["source_path"]
                or row["text"] != record["text"] or row["record_id"] in seen):
            raise ValueError("Memex returned a foreign, changed or repeated record")
        seen.add(row["record_id"])
        hits.append({"path": record["path"], "excerpt_sha256": record["excerpt_sha256"],
                     "session_id": row["session_id"], "record_id": row["record_id"],
                     "text_bytes": len(row["text"].encode("utf-8"))})
    return hits


def verify(binary, repository, scratch):
    release, source, linked, seeded, lookup = build_index(binary, repository, scratch)
    # Match the public corpus while asking through an invalid same-checkout scope.
    refusal = subprocess.run([*lookup, "--worktree", str(source), "--query", "HOS"],
                             capture_output=True, text=True, timeout=30)
    if refusal.returncode != 1 or refusal.stdout or "scoped Memex lookup refused" not in refusal.stderr:
        raise ValueError("HOS did not reject lookup outside the registered linked-worktree scope")

    rows = []
    for task, category, request, _ in TASKS:
        query = task_query(request)
        if not query:
            raise ValueError(f"No lexical query derived for {task}")
        started = time.monotonic()
        raw = subprocess.check_output([*lookup, "--worktree", str(linked), "--query", query], text=True, timeout=30)
        elapsed = time.monotonic() - started
        hits = verified_hits(raw, seeded)
        reference = STATIC_TOPICS[category]
        rank = next((position for position, hit in enumerate(hits, 1) if hit["path"] == reference), None)
        rows.append({"task": task, "query": query, "lookup_wall_s": round(elapsed, 6), "static_topic": reference,
                     "static_topic_rank": rank, "retrieved_text_bytes": sum(hit["text_bytes"] for hit in hits),
                     "hits": hits})
    return {
        "revision": REVISION, "memex_release": release, "provider_calls": 0, "linked_scope_refusal": True,
        "rows": rows, "summary": {
            "tasks": len(rows), "corpus_records": len(seeded), "limit": LIMIT,
            "with_hits": sum(bool(row["hits"]) for row in rows),
            "static_topic_first": sum(row["static_topic_rank"] == 1 for row in rows),
            "static_topic_retrieved": sum(row["static_topic_rank"] is not None for row in rows),
            "source_records_verified": sum(len(row["hits"]) for row in rows),
            "lookup_wall_s_median": round(statistics.median(row["lookup_wall_s"] for row in rows), 6),
            "retrieved_text_bytes_total": sum(row["retrieved_text_bytes"] for row in rows),
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path, help="Pinned Memex executable")
    parser.add_argument("--repository", default=ROOT, type=Path, help="Local clone containing the frozen revision")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(prefix="hos-task-retrieval-") as directory:
            result = verify(args.binary.resolve(strict=True), args.repository.resolve(strict=True), Path(directory))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Task retrieval verifier failed: {error}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
