#!/usr/bin/env python3
"""Verify native Memex retrieval and token buckets using disposable HOS-format records."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

STAMP = "2026-07-14T10:01:00Z"
MILLIS = 1784023260000
EXPECTED = {"claude": (11, 13, 17, 7), "codex": (60, 40, 0, 25), "opencode": (19, 23, 29, 13)}
ALPHA = "Alpha HOS boundary fixture marker 72"
BETA = "Beta HOS boundary fixture marker 96"


def jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


def seed_sources(root, projects):
    opencode = root / "opencode"
    opencode.mkdir(parents=True)
    db = sqlite3.connect(opencode / "opencode.db")
    try:
        db.executescript("""
            CREATE TABLE session_v2(id TEXT PRIMARY KEY, parent_id TEXT, directory TEXT,
                                    time_created INTEGER, time_updated INTEGER);
            CREATE TABLE session_message(id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER,
                                         time_created INTEGER, time_updated INTEGER, data TEXT);
        """)
        for project, checkout in projects.items():
            cwd = str(checkout)
            marker = ALPHA if project == "alpha" else BETA
            claude_id = f"fixture-claude-{project}"
            codex_id = f"fixture-codex-{project}"
            opencode_id = f"fixture-opencode-{project}"
            jsonl(root / "claude/projects" / project / (claude_id + ".jsonl"), [{
                "type": "assistant", "uuid": claude_id + "-answer", "sessionId": claude_id, "cwd": cwd,
                "timestamp": STAMP, "message": {"id": claude_id + "-message", "role": "assistant",
                    "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": marker}],
                    "usage": {"input_tokens": 11, "cache_read_input_tokens": 13,
                              "cache_creation_input_tokens": 17, "output_tokens": 7}},
            }])
            usage = {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 25}
            jsonl(root / "codex/sessions/2026/07/14" / ("rollout-fixture-" + project + ".jsonl"), [
                {"type": "session_meta", "timestamp": STAMP, "payload": {"id": codex_id, "cwd": cwd}},
                {"type": "turn_context", "timestamp": STAMP, "payload": {"cwd": cwd, "model": "gpt-5.4"}},
                {"type": "response_item", "timestamp": STAMP, "payload": {"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": marker}]}},
                {"type": "event_msg", "timestamp": STAMP, "payload": {"type": "token_count", "info": {
                    "last_token_usage": usage, "total_token_usage": usage}}},
            ])
            db.execute("INSERT INTO session_v2 VALUES (?, NULL, ?, ?, ?)", (opencode_id, cwd, MILLIS, MILLIS))
            answer = {"agent": "hos-explorer", "model": {"providerID": "hos-gpu", "id": "worker"},
                      "content": [{"type": "text", "text": marker}], "cost": 0,
                      "time": {"created": MILLIS}, "tokens": {"input": 19, "output": 9, "reasoning": 4,
                                                           "cache": {"read": 23, "write": 29}}}
            db.execute("INSERT INTO session_message VALUES (?, ?, 'assistant', 1, ?, ?, ?)",
                       (opencode_id + "-answer", opencode_id, MILLIS, MILLIS, json.dumps(answer)))
        db.commit()
    finally:
        db.close()


def memex_pin(binary):
    extensions = Path(__file__).resolve().parents[1] / "extensions.json"
    pin = next(item for item in json.loads(extensions.read_text()) if item["id"] == "memex")
    with binary.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest != pin["linux_x86_64_binary_sha256"]:
        raise ValueError("Memex binary differs from the pinned Linux x86_64 release")
    return pin


def sandbox(binary, corpus, repos, scratch):
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError("The Memex fixture requires bubblewrap network and filesystem isolation")
    index = scratch / "index"
    scratch.mkdir(parents=True)
    index.mkdir()
    (index / "config.toml").write_text('embeddings = false\nindex_freshness = "none"\ntoken_usage = true\n')
    prefix = [bwrap, "--unshare-net", "--unshare-pid", "--die-with-parent", "--clearenv",
              "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
              "--symlink", "usr/bin", "/bin", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
              "--ro-bind", str(corpus), str(corpus), "--ro-bind", str(repos), str(repos),
              "--bind", str(scratch), str(scratch), "--ro-bind", str(binary), "/memex", "--chdir", str(scratch),
              "--setenv", "PATH", "/usr/bin:/bin",
              "--setenv", "CLAUDE_CONFIG_DIR", str(corpus / "claude"), "--setenv", "CODEX_HOME", str(corpus / "codex"),
              "--setenv", "OPENCODE_DATA_DIR", str(corpus / "opencode"), "/memex"]

    def run(*args):
        tail = ["--root", str(index), "--non-interactive", "--no-update-check"] if args[0] != "--version" else []
        result = subprocess.run([*prefix, *args, *tail], text=True, capture_output=True, timeout=25)
        if result.returncode:
            raise RuntimeError(f"Memex {args[0]} failed: {result.stderr.strip()[:500]}")
        return result.stdout.strip()

    return run


def verify_tokens(report, corpus):
    events = report.get("details", [])
    expected_total = sum(sum(buckets) for buckets in EXPECTED.values())
    if (report.get("events") != len(EXPECTED) or report.get("total_tokens") != expected_total or
            len(events) != len(EXPECTED) or {event.get("source") for event in events} != set(EXPECTED)):
        raise ValueError("Memex did not emit exactly one usage event per fixture source")
    result = {}
    for event in events:
        source = event["source"]
        path = Path(event["source_path"])
        if not path.resolve().is_relative_to(corpus) or event.get("session_id") != f"fixture-{source}-alpha":
            raise ValueError("Memex usage returned an event outside the selected fixture")
        buckets = event["tokens"]
        keys = ("uncached_input", "cache_read", "cache_write", "output")
        if (event.get("token_usage_available") is not True or any(type(buckets[k]) is not int for k in keys) or
                tuple(buckets[k] for k in keys) != EXPECTED[source]):
            raise ValueError(f"Memex disagreed with native token buckets for {source}")
        result[source] = {key: buckets[key] for key in keys}
    return result


def verify(binary, root):
    pin = memex_pin(binary)
    repos = root / "projects"
    fixture_builder = Path(__file__).with_name("create_fixture.py")
    fixture_env = {"PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run([sys.executable, str(fixture_builder), str(repos)], check=True, stdout=sys.stderr,
                   env=fixture_env, timeout=15)
    alpha, beta = repos / "alpha/linked-worktree", repos / "beta/shared-name"
    search_corpus = root / "search-input"
    seed_sources(search_corpus, {"alpha": alpha, "beta": beta})
    query = sandbox(binary, search_corpus, repos, root / "search-scratch")
    if query("--version") != "memex " + pin["release"].removeprefix("v"):
        raise ValueError("Memex did not identify itself as the pinned release")
    query("index", "--only-source", "claude", "--only-source", "codex", "--only-source", "opencode", "--no-embeddings")
    fields = "source,source_path,session_id,record_id,text"

    def search(checkout):
        rows = query("search", "HOS boundary fixture", "--cwd", str(checkout), "--machine", "local",
                     "--mode", "lexical", "--fields", fields, "--format", "jsonl")
        return [json.loads(row) for row in rows.splitlines()]

    for project, checkout, marker in (("alpha", alpha, ALPHA), ("beta", beta, BETA)):
        hits = search(checkout)
        if len(hits) != len(EXPECTED) or {hit["source"] for hit in hits} != set(EXPECTED):
            raise ValueError(f"Memex returned unexpected search sources for {project}")
        for hit in hits:
            expected_id = f"fixture-{hit['source']}-{project}"
            if (hit["session_id"] != expected_id or hit["text"] != marker or not hit.get("record_id") or
                    not Path(hit["source_path"]).is_relative_to(search_corpus)):
                raise ValueError(f"Memex search returned the wrong record or source for {project}")
            page = query("session", expected_id, "--source-path", hit["source_path"], "--limit", "4", "--format", "jsonl")
            records = [json.loads(row) for row in page.splitlines()]
            if not any(row.get("record_id") == hit["record_id"] and row.get("record", {}).get("text") == marker
                       and row["record"].get("source_path") == hit["source_path"] for row in records):
                raise ValueError(f"Memex could not read the exact source record for {project}")

    # The native usage command has no cwd scope. Expose only one project's sources to it.
    usage_flags = ("usage", "--machine", "local", "--cost", "source", "--events", "--format", "json")
    combined_usage = json.loads(query(*usage_flags))
    fixture_sessions = {f"fixture-{source}-{project}" for source in EXPECTED for project in ("alpha", "beta")}
    if {event.get("session_id") for event in combined_usage.get("details", [])} != fixture_sessions:
        raise ValueError("Memex did not demonstrate corpus-wide usage before project isolation")
    usage_corpus = root / "usage-input"
    seed_sources(usage_corpus, {"alpha": alpha})
    usage = sandbox(binary, usage_corpus, repos, root / "usage-scratch")
    tokens = verify_tokens(json.loads(usage(*usage_flags)), usage_corpus)
    return {"release": pin["release"], "commit": pin["commit"], "search_sources": sorted(EXPECTED),
            "native_record_matches": 2 * len(EXPECTED), "separated_same_basename_projects": True,
            "fixture_usage_tokens": tokens}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="hos-memex-fixture-") as temp:
            result = verify(args.binary.resolve(strict=True), Path(temp))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Memex fixture failed: {exc}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
