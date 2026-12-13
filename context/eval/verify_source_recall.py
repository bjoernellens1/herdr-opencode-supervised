#!/usr/bin/env python3
"""Screen exact citation recall without running a model or changing a campaign."""

import argparse
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import tempfile
import time
from typing import NamedTuple

from hos_tasks import REVISION, TASKS
from verify_task_retrieval import EXCERPTS, ROOT, git, task_query, verify as verify_memex


LABELS = Path(__file__).with_name("source_recall_labels.json")
LABELS_SHA256 = "298664b16814712bd0e11a27b63fdc4a1f09058a976452740af01c8182cc4a47"
BYTE_BUDGET = 4096
WINDOW_LINES = 24
STRIDE_LINES = 12


class Span(NamedTuple):
    path: str
    first: int
    last: int

    def covers(self, path, line):
        return path == self.path and self.first <= line <= self.last


def sources_at_revision(repository):
    git_at = ("-C", str(repository))
    paths = git(*git_at, "ls-tree", "-r", "--name-only", REVISION, "--", "scripts").splitlines()
    return {path: git(*git_at, "show", f"{REVISION}:{path}").splitlines() for path in paths}


def recovered(spans, claims):
    return [claim for claim, location in claims.items() if any(span.covers(*location) for span in spans)]


def read_labels(sources):
    raw = LABELS.read_bytes()
    if hashlib.sha256(raw).hexdigest() != LABELS_SHA256:
        raise ValueError("The frozen source recall labels changed")
    labels = json.loads(raw)
    if labels["revision"] != REVISION or labels["claims"].keys() != {task for task, *_ in TASKS}:
        raise ValueError("Label coverage differs from the frozen task set")
    controls = 0
    for task, _, _, rubric in TASKS:
        claims = labels["claims"][task]
        if claims.keys() != rubric.keys():
            raise ValueError(f"{task} does not have one source pin per claim")
        for claim, (_, path, anchor) in rubric.items():
            pinned_path, line = claims[claim]
            matching = {position for position, text in enumerate(sources[path], 1) if anchor in text}
            wrong = set(labels["wrong_branch_lines"].get(f"{task}/{claim}", []))
            if pinned_path != path or line not in matching or wrong != matching - {line}:
                raise ValueError(f"{task}/{claim} does not match the pinned source and wrong-branch alternatives")
            correct = [Span(path, line, line)]
            wrong_spans = [Span(path, alternative, alternative) for alternative in wrong]
            if recovered(correct, {claim: claims[claim]}) != [claim] or recovered(wrong_spans, {claim: claims[claim]}):
                raise ValueError(f"The evidence scorer lost the exact-line boundary for {task}/{claim}")
            controls += len(wrong)
    return labels["claims"], controls


def source_index(sources):
    windows = []
    document_frequencies = Counter()
    for path, lines in sources.items():
        for start in range(0, len(lines), STRIDE_LINES):
            passage = lines[start:start + WINDOW_LINES]
            span = Span(path, start + 1, start + len(passage))
            text = "\n".join(passage)
            tokens = Counter(re.findall(r"[a-z0-9]+", f"{path}\n{text}".lower()))
            document_frequencies.update(tokens.keys())
            body = f"{path}:{span.first}-{span.last}\n{text}\n".encode("utf-8")
            windows.append((span, tokens, tokens.total(), body))
    return windows, document_frequencies


def rank(query, windows, frequencies, average):
    # BM25 with k1=1.2 and b=0.75. Split code identifiers and query words alike.
    words = set(re.findall(r"[a-z0-9]+", query))
    weights = {word: math.log1p((len(windows) - frequencies[word] + 0.5) / (frequencies[word] + 0.5))
               for word in sorted(words) if frequencies[word]}
    scored = []
    for span, tokens, length, body in windows:
        normalization = 1.2 * (0.25 + 0.75 * length / average)
        score = sum(weight * tokens[word] * 2.2 / (tokens[word] + normalization)
                    for word, weight in weights.items() if word in tokens)
        if score > 0:
            scored.append((-score, span, body))
    return sorted(scored)


def bm25_rows(sources):
    windows, frequencies = source_index(sources)
    average = statistics.mean(length for _, _, length, _ in windows)
    for task, _, question, _ in TASKS:
        started = time.monotonic()
        spans, receipts, output_bytes = [], [], 0
        query = task_query(question)
        for _, span, body in rank(query, windows, frequencies, average):
            if output_bytes + len(body) > BYTE_BUDGET:
                continue
            spans.append(span)
            receipts.append({"span": list(span), "sha256": hashlib.sha256(body).hexdigest()})
            output_bytes += len(body)
        yield task, query, spans, receipts, output_bytes, time.monotonic() - started


def memex_rows(report):
    end = {path: last for path, last, _ in EXCERPTS}
    for row in report["rows"]:
        spans = [Span(hit["path"], 1, end[hit["path"]]) for hit in row["hits"]]
        output_bytes = row["retrieved_text_bytes"]
        if output_bytes > BYTE_BUDGET:
            raise ValueError(f"{row['task']} exceeded the evidence byte budget")
        yield row["task"], row["query"], spans, row["hits"], output_bytes, row["lookup_wall_s"]


def audit(rows, claims):
    scored = []
    for task, query, spans, receipts, byte_count, duration in rows:
        found = recovered(spans, claims[task])
        scored.append({"task": task, "query": query, "sources": receipts, "retrieved_bytes": byte_count,
                       "lookup_wall_s": round(duration, 6), "claims_recovered": found, "claims_total": len(claims[task])})
    return {"rows": scored, "summary": {
        "claims_recovered": sum(len(row["claims_recovered"]) for row in scored),
        "claims_total": sum(row["claims_total"] for row in scored),
        "tasks_all_claims": sum(len(row["claims_recovered"]) == row["claims_total"] for row in scored),
        "tasks": len(scored),
        "retrieved_bytes": sum(row["retrieved_bytes"] for row in scored),
        "median_lookup_wall_s": round(statistics.median(row["lookup_wall_s"] for row in scored), 6),
    }}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--memex", type=Path, required=True, help="Pinned Memex executable")
    parser.add_argument("--repository", type=Path, default=ROOT, help="Local clone containing the frozen revision")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        repository = args.repository.resolve(strict=True)
        sources = sources_at_revision(repository)
        claims, controls = read_labels(sources)
        bm25 = audit(bm25_rows(sources), claims)
        with tempfile.TemporaryDirectory(prefix="hos-recall-memex-") as scratch:
            report = verify_memex(args.memex.resolve(strict=True), repository, Path(scratch))
        memex = audit(memex_rows(report), claims)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Source recall screen failed: {error}\n")
    print(json.dumps({"revision": REVISION, "labels_sha256": LABELS_SHA256, "wrong_branch_controls": controls,
                      "provider_calls": 0, "source_files": len(sources), "byte_budget": BYTE_BUDGET,
                      "bm25_source": bm25, "memex_public_topics": memex,
                      "memex_release": report["memex_release"], "memex_screen": report["summary"]}, indent=2))


if __name__ == "__main__":
    main()
