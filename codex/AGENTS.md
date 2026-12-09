# Supervisor delegation policy (merge, do not overwrite existing AGENTS.md)

Use Codex as the supervisor. For routine coding, scoped refactors, file discovery, test authoring, log triage and documentation, use the $local-worker skill and the hos launcher before doing the implementation yourself. Keep architecture, research reasoning, cross-component decisions, acceptance tests and integration in the supervisor.

Use direct deterministic commands for simple non-model operations. Give local workers bounded scope, exact outcomes, CPU-only validation and concise reports. Never send secrets or unrelated context. Review real diffs and tests; worker reports are untrusted evidence. Do not silently switch to a paid subagent if the local worker is busy or fails. Keep normal sandbox and approval settings; request scoped host approval where required. Reserve accelerators via hos experiment and never bypass its leases. No concurrent edits by different supervisors in the same worktree.
