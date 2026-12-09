# Supervisor protocol

Choose Claude Code with Opus or Codex CLI in a Herdr pane, not a second paid OpenCode supervisor. Both use the same hos CLI via their shell tool; no MCP server, terminal scraping or custom agent framework required. The installer places the Claude skill in its skills directory and the Codex skill in ~/.agents/skills/local-worker. Invoke /local-worker in Claude Code or $local-worker in Codex. To encourage automatic delegation, merge claude/CLAUDE.md or codex/AGENTS.md into the chosen supervisor's instructions (see CODEX.md). Keep normal approval and sandbox settings. Approve only the required scoped host operations; do not bypass the sandbox globally.

## Typical workflow

```bash
hos worktree "$PWD" fix-parser
# Save a bounded assignment from templates/task.md in a private local path.
hos worker --backend gpu --role implementer --worktree ../project-hos-fix-parser --task /absolute/private/task.md
# Replace project above with your actual repository basename.
git -C ../project-hos-fix-parser diff HEAD
```

Use the printed absolute worktree path rather than guessing it. The CLI starts Gufo, verifies the advertised model, runs OpenCode V2 with an explicit role/model, records events locally, stops the model and returns exit status, git status, diff stat and a bounded text report. Full tool logs stay on disk. A successful process exit does not prove the task is correct. If the event shape changes and text extraction finds nothing, inspect the log selectively. Worktree changes remain uncommitted. The selected supervisor checks diff, acceptance tests and independently decides whether to integrate. Follow-up tasks can reuse the same worktree but start a fresh OpenCode session in this first version.

## Roles

- implementer: bounded code, routine refactoring; GPU only.
- tester: CPU test authoring and approved CPU test execution; GPU model only.
- reviewer: read-only preliminary review; GPU only.
- explorer: file/symbol/call-path evidence; GPU or NPU.
- triage: failure/log classification; GPU or NPU.
- documenter: named documentation only; GPU or NPU.
- light-editor: small mechanical edits, no compilation; GPU or NPU.

On the NPU, pick the model per job with `--npu-profile light|balanced|fast|quality` (default balanced, see RESOURCES.md and TUNING.md). The GPU worker has a 128K window; the NPU profiles have 32K.

Role prompts and OpenCode permission rules are in config/opencode.json. CPU test allowlist is intentionally narrow. A test command can still run arbitrary project code or a GPU test; the supervisor must ensure it is CPU-only before delegation. Edit permission is not a file-level sandbox. Use trusted repos, review inherited configs and plugins, and use OS sandboxing or a separate unprivileged user for untrusted code. Do not delegate secrets, credentials or sensitive logs.

## Token economy

Prefer deterministic shell scripts for simple queries. Use local exploration to return paths/lines, not raw dumps. Give precise acceptance tests and scope. The supervisor reads small diffs and independently checks the results. Track cloud token usage from the selected supervisor's supported reporting separately from local model usage; measure accepted tasks, retry rate, total elapsed time, and cloud tokens per accepted task. No claim of savings without measurement.

## Herdr

Open Herdr, use one pane for Claude Code or Codex and others for experiment shells, logs and manual observation. Install the chosen supervisor integration and the OpenCode integration. Scripted OpenCode runs are headless; they are not guaranteed to appear as separate resumable agent panes. Herdr session restore of a raw OpenCode command would bypass the resource lease; don't use it to restart workers. To observe a worker use its log path or run hos worker in a dedicated pane. No key injection is needed. Native Herdr worktree conveniences can supplement, not replace, the hos lease.

For parallel independent tasks create separate worktrees. This v0 serializes accelerator workers for safe initial deployment. Parallel GPU sessions, persistent worker resume, asynchronous job queue and separate per-agent panes are future enhancements, gated on contention and quality measurements.

For Codex sandbox/approval guidance and a steering prompt, see [CODEX.md](CODEX.md).

References: https://code.claude.com/docs/en/skills , https://opencode.ai/docs/cli/commands/ , https://opencode.ai/docs/agents/ , https://opencode.ai/docs/config/ , https://github.com/herdrdev/herdr .
