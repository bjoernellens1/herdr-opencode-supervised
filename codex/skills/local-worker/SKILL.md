---
name: local-worker
description: Delegate an authorized bounded task through the native HOS worker path when it saves time.
---

Use the supervisor's actual policy. For HOS development, read its root AGENTS.md and PLAN.md; local models currently run for qualification unless the operator changes this. Do not force delegation for trivial commands or when a local lane is unavailable. For other projects follow their rules.

1. Prepare an exact linked worktree/HEAD and a short private task (templates/task.md). Include expected outcome, files, relevant CPU check and known command syntax. Avoid copying conversations or secrets. Use read-only roles for discovery/review and writing roles only within approved scope.
2. Use the existing managed HOS interface for a named managed project (docs/SCOPED_DELEGATION.md); keep exact action approval and ownership. For an authorized standalone task use the installed supported `hos worker` or `hos assign` path. Inspect `hos status`, `hos gpu-profile` and relevant help only as needed. Pi-only routing is documented in docs/SETUP.md; Pi writers require explicit existing `--pi-writable-file` paths. Do not force OpenCode or a different provider against policy. Use the qualified backend/role and compatible shared model only through HOS resource admission.
3. For async work use native assignment/Herdr status, logs, steering and cancellation; resume the same approved session where appropriate. Use the existing project inbox/report mechanism. Supply exact PR slug/number and permitted `hos pr-read OWNER/REPO NUMBER metadata|files|checks` commands where authorized. No repeated discovery loops on missing input.
4. Review the scoped diff and relevant acceptance result once. Use targeted checks, existing evidence and one concise report. Full CI is the merge gate, not a mandatory loop after every worker turn. Follow repository release authorization.

Keep existing tool permissions (docs/PERMISSIONS.md), scoped approvals, worktree isolation, no unintended provider fallback, accelerator/experiment leases and host settings. Worker permissions are not a general sandbox. Do not allow arbitrary remote shell, installs, commits or workload changes outside approval. Use normal Codex sandbox/approval settings; ask for the exact trusted host operation if required. If a real prerequisite is missing, report BLOCKED with the exact cause and next step rather than bypass it.
