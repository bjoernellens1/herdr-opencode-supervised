# Native optional memory in a scoped HOS handover

```bash
python3 -B tests/fixtures/private_hos_optional_memory.py \
  --hc "$(command -v hc)" \
  --opencode /absolute/path/to/real/opencode \
  --memex /absolute/path/to/pinned/memex
```

The fixture checks the Memex v0.37.0 binary pin and builds a private lexical
index from disposable Codex-format transcript records. A deterministic executor
proposes one statement that contradicts the checkpoint's active task. Native
`memex dream run` creates the memory and resolves its citation. The fixture
exports it with `memex dream show` and reads the cited record by ID to compare
its session, original source path and exact text.

The fixture wraps the native JSON export in the existing HOS optional-memory
format. It supplies the HOS project, repository, task and observed Git revision.
The activated handover reader sees no reference until the current holder uses
`handover-memory-attach --approve` with the exact digest and expected checkpoint
sequence. The former holder and an incorrect sequence both fail to attach it.
Retrying at the current sequence returns the existing attachment without creating
another checkpoint. The reader reports `verified` at the original
revision, `missing` when the exact attachment is removed, and `conflicting`
when replacement bytes disagree with the recorded digest. Restoring the original
bytes returns `verified` at the same checkpoint sequence. An explicit checkpoint
save at the next Git revision makes the same attachment `stale`.

Each read preserves the current owner and generation, active task, pending
decision, required plan and artifact, and the states of one acknowledged
report and one pending report. The MCP responses omit the native memory text,
citation ID, and replacement payload.

Verified with Herdr 0.1.23, OpenCode 2.5.1 and Memex 0.37.0 in a private loopback
namespace. Herdr launches the real OpenCode terminal and the fixture calls the
real scoped stdio MCP. The gateway receives zero model requests. This covers
one operator-attached Memex export. Automatic export attachment, live provider
wiring and other optional memory sources remain outside this run.

## Native reviewed export

```bash
python3 -B tests/fixtures/private_memex_export.py --memex /absolute/path/to/pinned/memex
python3 -B tests/fixtures/private_memex_export.py --source claude --memex /absolute/path/to/pinned/memex
```

The pinned Memex v0.37.0 binary resolves one named dream and independently
reads its one cited assistant record from a disposable local index. The test
binds and captures a synthetic native-format Codex or Claude transcript, approves its exact capture, exports
the cited provenance, and then attaches the export using a separate approval.
The export preserves the index and supervisor database byte for byte. It
refuses a stale sequence, a different holder or record, a changed transcript,
an unapproved branch at the same revision, and a nonprivate index. For Claude,
the exact native assistant event supplies visible text even when the message
also contains other block types. The artifact contains only provenance metadata
and digests. Both runs use zero model requests.

For a branch-bound checkpoint, Claude's selected assistant row must record
the approved branch. Codex checks the rollout header as session-level
evidence. Per-turn Codex branch attribution remains unverified. The private
replay rejects a mismatched native branch with the correct checkout and
revision before writing any export. The export records the full approved branch.
Attachment and readback treat the artifact as stale if the current checkpoint
names a different branch at the same commit, even if it still approves the
original capture. Branchless exports remain compatible with revision-only
checkpoints.

```bash
for source in claude codex; do
  python3 -B tests/fixtures/private_memex_export.py --source "$source" \
    --memex /absolute/path/to/pinned/memex --different-native-branch
  python3 -B tests/fixtures/private_memex_export.py --source "$source" \
    --memex /absolute/path/to/pinned/memex --revision-only
done
python3 -B -m unittest discover -s tests -p test_handover_capture.py -k test_generated_memory
```

## Reviewed Claude-Mem observation export

`hos-context claude-mem-export` prepares one digest-only artifact from a
reviewed native Claude-Mem 17.3.5 observation of a Codex 0.177.3 shell call
or a Claude Code 2.1.345 Bash call.
Use a standalone SQLite snapshot in an owner-only directory and approve its
SHA-256. Select the exact Claude-Mem project label and native observation ID.
The branch-bound HOS checkpoint must already reference the metadata capture
for the exact native session and active task.

```bash
hos-context claude-mem-export --approve \
  --project "$project" --holder "$holder" --generation "$generation" \
  --expect-sequence "$sequence" --task "$task" --checkout "$checkout" \
  --artifact-root "$artifacts" --transcript-evidence "$evidence_id" \
  --native-transcript "$transcript" --observer-project "$observer_project" \
  --observation-id "$observation_id" --snapshot "$snapshot" \
  --snapshot-sha256 "$snapshot_sha256"
```

The exporter checks the current holder and checkpoint sequence, the approved
Git branch and revision, the attached capture's digest, and the original
transcript hash recorded in that capture. It reads the selected SQLite snapshot
in memory with writes disabled. The observation must match the captured
session, provider, checkout, tool-use ID, and command. Supported output is
the untruncated Codex shell result or a successful Claude Bash result with
matching stdout and no stderr. Claude's paired assistant call and user
result must belong to the approved branch. The artifact records the logical
HOS scope, the approved capture ID and transcript hash, and digests of the
snapshot and exact observation binding. The tool-use ID, command, stdout,
observer prose, and raw transcript stay in the private source files. Review
the returned digest and use `handover-memory-attach --approve` to attach it.

Attachment and handover reads verify that generated Memex and Claude-Mem
exports still cite the exact approved native capture. Replacing that capture
at the same Git revision makes an older export stale. New Claude-Mem artifacts
also record the approved branch. A same-HEAD alias makes those exports stale
until the approved branch is restored. Earlier Codex exports without a branch
continue to use their existing capture checks. Manual memory artifacts
without generated transcript provenance use the checkpoint's metadata and
digest checks.

The private native replay uses the reviewed v17.3.5 archive, Bun, Node and the
pinned Codex executable.

```bash
python3 -B tests/fixtures/private_codex_claude_mem_observer.py \
  --verify-export-attachment --archive "$archive" --bun "$bun" --node "$node" --codex "$codex"
```

In the replay the exporter refused changes to the approval scope, snapshot
digest, observation selection, session, and tool-use evidence. The successful
export preserved the snapshot, observer database, and HOS ledger byte for
byte. Explicit attachment advanced the checkpoint once under the same owner.

The private Claude replay ran one native Bash call and the stock Claude-Mem
hook against scripted loopback providers. Changing stdout or the tool-use ID
in the approved snapshot prevented export. The successful digest-only export
preserved the ledger and observer files, and explicit attachment verified.

```bash
python3 -B tests/fixtures/private_claude_mem_observer.py \
  --check-claude-export --archive "$archive" --bun "$bun" --node "$node" --claude "$claude"
```

## Replay after a native session appends

The approved capture's SHA-256 identifies a complete JSONL prefix of the native
transcript. A same-scope capture retry returns the original receipt, and
reviewed exports verify that prefix even after the file grows past 2 MiB. An
initial capture still requires a transcript of at most 2 MiB. With an approved
digest, HOS checks at most the first 2 MiB. It refuses a changed or truncated
prefix, a pathname replacement during the read, or a concurrent write. Later
records cannot supply a tool observation or citation for the existing capture.

```bash
python3 -B -m unittest discover -s tests -p test_cloud_session_enrollment.py -k publication_is_exact
python3 -B -m unittest discover -s tests -p test_handover_capture.py -k exact_capture_prefix
python3 -B -m unittest discover -s tests -p test_handover_capture.py -k bounded_prefix_requires_exact_digest
```

The Memex commands above cover oversized tails for both native transcript
formats with a disposable index and no model requests. The Claude-Mem commands
cover smaller appends using Codex 0.177.3 and Claude Code 2.1.345 with the
pinned v17.3.5 observer. Those private CPU fixtures use scripted loopback
providers. Physical accelerators and live authenticated providers remain
outside this evidence.
