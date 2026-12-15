# HOS development rules

**Land working functionality first.** HOS only; no SceneWeave changes, reviews or benchmarks. Follow the operator's current authorization and project/harness policy. This is the repository's development workflow, not a replacement for runtime enforcement or approvals.

## One outcome, one implementation
- Read the relevant part of PLAN.md, current source and existing evidence. Do not read every historical report or rerun its entire test plan. Verify the actual checkout/HEAD once at task start.
- Prefer the shortest native Herdr/Pi/HOS path; reuse existing gateway, leases, action ledger, memory and fixture helpers. No parallel scheduler, tracker, adapter or duplicate policy. Add dependencies, modes and abstractions only for a current need.
- Deliver a narrow vertical slice that a user can actually use. Bundle related fixes, tests and documentation into one coherent milestone PR; do not make a separate PR for each small proof or progress update. Keep commits reviewable. Fix unrelated issues separately only when they block the outcome.
- Cloud agents currently own HOS development and verification. Use local models for benchmarks and qualification under the current policy. If the operator authorizes local development again, route scoped work through `hos` and the local-worker skill, with Codex retaining architecture, acceptance and integration. Run trivial deterministic operations directly and parallelize independent worktrees.
- Start with a working implementation, then simplify or optimize measured bottlenecks. Do not turn a speculative edge case into a feature or a large test campaign.

## Proportionate verification
| Change | Local check before review |
| --- | --- |
| Docs/plan | Read the diff, links/format or affected parser if needed. No model runs. |
| Routine fix or feature | Run the relevant existing tests and one direct acceptance example. Add a focused regression only for a new behavior or discovered defect not already covered. |
| Shared contract or cross-component change | Run affected integration tests and reuse one representative existing fixture. Independently review consequential diffs. |
| Ownership, resource admission, permissions, persistence or installer | Preserve invariants; run affected negative/recovery tests and the specific integration proof changed by this patch. |
| New model/backend/profile or deployment claim | One useful representative native smoke at the actual configuration; expand only if a measured result changes the decision. |

Do not run full pytest plus full unittest plus repeated independent suites for every subtask. The existing complete offline suite and syntax checks remain the merge CI gate. Use CI for the complete check; re-run locally when CI is unavailable or needed to diagnose a failure. New/changed tests must fail for the intended regression and pass after the fix. Never delete or weaken a meaningful assertion to turn a failure green. Remove redundant/dead tests only in a focused change with evidence that the contract remains covered. Reuse fixture infrastructure; do not build a new harness for a permutation of an existing test.

For a scoped change, run one named regression while editing and the affected test modules before pushing. For example, an installer change can start with one idle-state test and then cover the entire installer module.

```bash
PYTHONPATH=tests python3 -B -m unittest test_install.InstallRoundTrip.test_final_idle_failure_has_own_stage_and_no_host_output
python3 -B -m unittest discover -s tests -p test_install.py
```

Use one existing smoke test when operator behavior changes. For an interactive Pi launch change, use the private launcher fixture with `--operator-default --cancel-recovery`. Let the full CI check run while independent work proceeds in separate worktrees.

Reuse evidence when its relevant code, interface, runtime, configuration and acceptance conditions still apply. A changed input or actual regression triggers a targeted recheck, not a full historical campaign. Distinguish reported, offline and live evidence. Do not claim measured savings, hardware placement or production readiness from a mock. If publishing a quantitative claim, use its documented comparison protocol; it need not block an unrelated working feature.

## Release and progress
- Default workflow: implement → focused checks → one review → green PR CI → authorized merge. No routine approval roundtrip after each edit. Use existing authorization for commits/PRs/merges; never bypass managed action approvals.
- Deploy coherent releases at an idle maintenance boundary with the existing installer, its validation and rollback. Reuse successful main-push CI for the exact release when it is already available. Do not reinstall after each doc change or micro-PR; do not interrupt unrelated workloads. Record the deployed revision once. Full runtime safety checks remain.
- Ship a verified subset with explicit limitations. Keep unqualified optional features disabled/opt-in, rather than holding all useful paths behind a full cross-product of host, model, quota and failure modes.
- PLAN.md is the only live roadmap. Update status, actual assignee and a short result/evidence reference; detailed evidence belongs in its existing report, not repeated in plan, PR body, validation log and handover. Historical protocols are reference recipes, not mandatory checklists for every change. Stop only for a real blocker, missing authority or consequential decision; state what is missing and a concrete next step.

## Non-negotiable runtime boundaries
Keep current project/worktree and generation ownership, scoped tools and approved effects, durable reports and reconciliation, resource admission and experiment reservations, local-only provider settings, privacy, existing permission rules and rollback. A missing/uncertain authority or resource state is not permission. Do not grant broad shell, direct remote execution or unmanaged access to work around an approval or a failed test. Use native interfaces with the actual installed harness. Preserve user configuration and existing workloads. These boundaries apply to actual actions; they do not require re-proving all historical tests for unrelated work.

Runtime references: [SETUP](docs/SETUP.md) (current Pi policy), [SUPERVISION](docs/SUPERVISION.md), [SCOPED_DELEGATION](docs/SCOPED_DELEGATION.md), [RESOURCES](docs/RESOURCES.md), [PERMISSIONS](docs/PERMISSIONS.md), [FAILOVER](docs/FAILOVER.md), [VALIDATION](docs/VALIDATION.md).
