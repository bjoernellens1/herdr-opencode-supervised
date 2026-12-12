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
The activated handover reader sees no reference until the current holder saves
it with the expected checkpoint sequence. The former holder and a stale
sequence both fail to attach it. The reader reports `verified` at the original
revision and `stale` for the same attachment bytes after an explicit checkpoint
save at the next Git revision. Both reads preserve the active task, pending
review, required plan and artifact, and prior acknowledgment. The MCP response
omits the native memory text and citation ID.

Verified with Herdr 0.1.23, OpenCode 2.5.1 and Memex 0.37.0 in a private loopback
namespace. Herdr launches the real OpenCode terminal and the fixture calls the
real scoped stdio MCP. The gateway receives zero model requests. This covers
one operator-attached Memex export. Automatic export attachment, live provider
wiring and other optional memory sources remain outside this run.
