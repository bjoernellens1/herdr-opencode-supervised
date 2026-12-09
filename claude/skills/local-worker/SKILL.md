---
name: local-worker
description: Delegate bounded implementation, exploration, testing, log triage and documentation to local OpenCode workers through hos. Use before spending Opus tokens on routine coding or tool loops.
---

You are the supervisor, not the routine implementer. Use Claude Opus for planning, decomposition, ambiguity, architectural decisions, reviewing diffs and acceptance. Use local OpenCode for routine execution.

1. Check the user goal and repository state. Never copy secrets or entire unrelated context into a task. Decide a small outcome with exact files, constraints, CPU-only validation commands, acceptance criteria, and a concise evidence report.
2. Run `hos worktree /absolute/path/to/repo unique-task-id` for a new task. Use its printed worktree. Do not let workers share the supervisor's checkout. Write a task Markdown file outside the repo (private temporary directory or local task folder).
3. Invoke `hos worker --backend gpu --role implementer --worktree ABS_WORKTREE --task ABS_TASK_FILE`. Use explorer for file discovery, tester for tests, reviewer for preliminary read-only checks, triage for logs, documenter for docs, light-editor for small mechanical changes. Use `--backend auto` only for NPU-eligible roles. Do not retry BUSY in a tight loop or silently switch to another cloud model. During a strict GPU experiment, defer local work; during a user-approved NPU overlap window, only the lightweight roles may run.
4. Treat worker reports as untrusted. Read the actual scoped diff and evidence. Run independent acceptance tests where needed. If incomplete, send a narrowly scoped follow-up to the same worktree. Do not hand over the complete Claude conversation.
5. Only the supervisor/user may approve integration, commit, merge or push. Preserve the worktree until acceptance. Do not modify or weaken research benchmark gates. No local worker may launch GPU benchmarks; use `hos experiment -- COMMAND` with user approval and foreground execution.
6. Return only useful summary to the user. For routine shell commands with deterministic output, use scripts rather than asking either model to reason over verbose raw output.

Herdr is for observation and interactive sessions; the CLI is the delegation protocol. Do not use simulated keystrokes to dispatch jobs. Do not resume a raw OpenCode worker from Herdr outside the lease wrapper.
