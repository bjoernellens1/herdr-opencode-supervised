# Task: short unique ID

## Outcome
One concrete change or question.

## Checkout preflight
- Exact worktree path and full expected HEAD SHA (supervisor prepares the correct ref).
- For PR review: exact base SHA, head SHA, and PR number; diff or local refs supplied.
- First run `pwd`, `git rev-parse HEAD`, `git status --short`, then inspect the relevant diff. If the expected revision is absent, report BLOCKED immediately; do not repeatedly grep an unrelated checkout.

## Allowed scope
- Exact files or directories
- Read-only references

## Constraints
- No GPU jobs, installs, commits or pushes. Only explicitly configured read-only PR access or approved offload commands may use network.
- Preserve existing APIs and assertions unless explicitly requested.
- No changes outside scope. Stop on ambiguity.

## Acceptance
- Exact behavior and expected regression coverage
- Authorized CPU-only commands (supervisor independently verifies)

## Report (at most 300 words)
- DONE / PARTIAL / BLOCKED
- Changed files or file:line findings
- Commands actually executed and observed results
- Remaining risks and unresolved questions
