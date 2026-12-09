# Local worker delegation policy (merge into your own CLAUDE.md)

When local-worker is available, use it for bounded code changes, mechanical refactors, file discovery, log triage, routine test authoring and documentation. Invoke /local-worker or follow its protocol. Keep architectural decisions, research reasoning, cross-component risk analysis, acceptance and final integration in this Claude Opus session.

Prefer direct deterministic shell commands for simple non-model work. For a local job, provide exact scope, a measurable expected outcome, CPU-only validation and a concise report. Do not copy entire histories or secrets into tasks. Delegate before doing routine implementation yourself, but do not delegate a trivial command that costs less to execute directly.

A BUSY or failed worker is not permission to silently use a different cloud model. Defer, narrow the task, request user approval for a different strategy, or handle essential supervisor work explicitly. Use hos experiment for foreground accelerator-heavy commands; use `--exclusive` for latency or memory measurements. Default light roles to the NPU, and offload the project's heavy or GPU jobs (`hos status` lists the commands) while a local model is active. Never take actions outside the user's approval.
