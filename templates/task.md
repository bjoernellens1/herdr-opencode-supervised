# Task: short unique ID

Goal and acceptance: one useful outcome; exact expected behavior and relevant existing check.

Checkout: exact worktree + expected full HEAD (for PR: exact base/head SHA and slug/number). Verify once before editing. If wrong, stop and report.

Scope: writable files, read-only references, approved tools/backend and any real constraints. Keep existing project, ownership, permissions and resource rules; no unauthorized actions. Avoid redundant search/test loops.

Execution: implement the simplest working change; run relevant CPU checks and add a focused regression only for an uncovered new behavior/defect. Reuse existing evidence. Full CI remains the integration gate.

Report: DONE / PARTIAL / BLOCKED; changed files, actual checks/results, remaining blocker or limitation. No duplicate logs or lengthy handover.
