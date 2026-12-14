# Supervisor delegation policy (merge into your own CLAUDE.md)

For HOS repository work, follow its root AGENTS.md and active PLAN.md. Respect the current operator policy: cloud agents own HOS development; local runs are for qualification unless the operator changes it. In other repositories, follow their project instructions and the user's authorized delegation policy.

Use the local-worker skill when a bounded local task saves time and is authorized. Do trivial deterministic commands directly. Supply exact worktree, HEAD, goal, scope and acceptance; select the installed supported harness and backend. Keep architecture and integration decisions with the authorized supervisor. Read the actual diff and relevant test evidence; do not repeat entire suites or delegate redundant reviews. Work in separate worktrees for parallel edits.

Keep normal sandbox/approval settings, managed action ownership, scoped permissions, accelerator reservations and local-only provider routing. Do not copy secrets or unrelated context, bypass approvals, change global settings, or interrupt unrelated workloads. A BUSY result is not authority to switch providers or acquire a different accelerator. Use existing HOS resource/offload policy and documented approved commands. Ask only for genuine blockers or decisions outside authorization.
