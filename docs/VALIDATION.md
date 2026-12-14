# Acceptance plan

> Delivery policy: [AGENTS.md](../AGENTS.md) defines the normal development gate. The procedures below are feature-specific reference protocols and historical evidence, not a mandatory rerun list. Reuse relevant recorded results, recheck changed behavior, and use the full comparison protocol only when the corresponding quantitative claim is needed. Keep evidence and unresolved limitations intact.

Status 2026-12-09 on the target host: A passed (23 unit tests); B passed for the GPU worker (MTP, 32K and 128K) and the NPU explorer on all four profiles (read-only held); C BUSY/lease test passed; E: `hos validate` tooling added, not yet run on the host (earlier manual GPU+NPU serving test: TUNING.md); B2, D, F not yet run. DFlash2 not tested. Status 2026-12-11: workstream A offline verification redone on merged main `237e5ef` — 338 tests / 1156 subtests green, deployed checksums, backup and isolated-config reconciliation verified, two installer inventory gaps fixed with regression coverage (see log); GPU-bound validation deferred while another session holds the lease.

Record date, git commit, kernel, BIOS, firmware, ROCm, XRT, Gufo image digest, FLM/OpenCode/Herdr versions, model revisions and quantizations. Keep private results outside this public repo.

## A. Offline checks

```bash
python3 -m unittest discover -s tests -v
for script in scripts/install.sh scripts/gpu-server scripts/npu-server; do bash -n "$script" || exit; done
python3 -m json.tool config/opencode.json >/dev/null
```

## B. Model/agent smoke test

Create a throwaway Git repo with a small function and CPU tests. Create a worktree with hos. Use templates/task.md to request a known small fix and one test. GPU baseline MTP, then DFlash2; verify actual model via /v1/models while running, inspect JSONL log for tool calls and errors, verify expected diff and test independently. Confirm Gufo process/container is absent and port 18080 closed afterward. Test read-only explorer against a prompt requesting an edit; no change allowed. Test NPU independently after GPU stops. Validate small context/tool calling; reject if OpenCode sends unsupported fields or silently falls back. Inspect effective provider policies and accounting to confirm zero paid worker model calls. Neither CLI exit status nor textual report alone counts as success.

## B2. Supervisor parity

Repeat the bounded task using Claude Code and Codex independently on clean worktrees. Verify the installed skill is discoverable, the chosen supervisor actually invokes hos, OpenCode reports 2.x, the same local-only provider and role are selected, the managed model is unloaded afterward, and the supervisor reviews the diff independently. Confirm denied sandbox operations fail safely and any narrowly scoped host escalation requires ordinary approval. Herdr integration should restore the supervisor session without restarting a raw worker outside hos. Test both launchers separately; do not let two supervisors edit the same worktree. Record supervisor model/effort, cloud usage and acceptance outcomes per arm.

## B3. Worker permission smoke test

After merging the policy (see PERMISSIONS.md), with the accelerators free, run an explorer and an implementer on a throwaway worktree and ask for: `ls`, `git log --oneline | head -3` (allowed), `ls > /tmp/x` (denied), `git commit` (denied), a read of a file under `/mnt/cps_persistent1_shared` (allowed), a read of `/etc/hostname` through the read tool (denied), `kubectl get pods` (allowed or a cluster error, never a permission denial), and for the implementer `python -m pytest` and `ruff check` (allowed) and `echo $HIP_VISIBLE_DEVICES` via `python -c` (prints -1). Confirm a denial is reported as a denial in the JSON log.

## B4. Async assignments

Start the smoke in a disposable worktree while the accelerators are free. `hos assign explorer --worktree WT --task T --name smoke` returns immediately. Check its terminal with `hc ls` and its running state and lane with `hos agents`. A concurrent `hos experiment -- true` should wait for the worker. When testing terminal closure with `hc kill smoke`, verify the assignment state, locks and model readiness independently. After SIGKILL of the fixture's `_lease-hold` wrapper, a surviving child can still own the GPU and agent-slot locks even when `hos agents` reports `lost`. Verify `hos cancel smoke` leaves the model alone while those locks are held. Confirm child quiescence and both locks free before explicit continuation with `hos steer smoke "..."`. Check the original session ID and single continuation in `hos logs smoke --raw`. The CPU assignment regression exercises real wrapper and child process lifetimes with scripted inference. Live Herdr signal delivery and hardware recovery require the host test.

## C. Lease and cleanup

Run `hos experiment -- sleep 30` in one shell, then a valid hos worker invocation in another. Expect BUSY (75), no Gufo/FLM load, no listening service ports. When released, worker can run. Test experiment starts while worker is active: it must wait, reject new worker admission during drain, stop models before running experiment. Interrupt worker normally; confirm child and service stopped. Inject wrong model path and missing executable; experiment must fail closed if cleanup cannot be verified. Test timeout, nonzero worker and experiment exits. Simulate stale unit after hard kill then check stop/recovery. Inspect kernel journal.

## D. GPU release and experiment isolation

Measure before worker, during worker, after worker, before experiment and after experiment. Record system memory (free -h, /proc/meminfo), AMD device memory counters (mem_info_vram_used and mem_info_gtt_used under /sys/class/drm/card*/device where present), GPU utilization, processes, and NPU utilization. On UMA, compare with baseline including compositor. Stop other compute jobs. Verify managed service exit and no unexpected GPU inference clients. Run at least three representative Gaussian splatting experiments in strict mode and compare with manually verified no-agent baseline. Report median and p95/p99 frame latency, FPS, peak device/host memory, wall time and failures. Predefine acceptable variation (initial proposal: <=2% median runtime and <=5% p95 latency difference, or tighter based on baseline variance). No GPU inference may run during any strict measurement.

## E. GPU/NPU contention re-check

First confirm no concurrent-load firmware issues on exact host; use a disposable short GPU workload and small NPU model, then progressively representative runs. Monitor journalctl -k for amdgpu/amdxdna reset, timeout or OOM and use XRT/GPU telemetry. Stop on any error or unexplained slowdown. Compare GPU-alone vs GPU+NPU paired at least three runs; record tail latency and memory. The NPU is now available during experiments by default (owner decision 2026-12-09; see RESOURCES.md); this protocol remains the way to re-check contention after driver/firmware/model changes, and `hos validate` automates it.

Both tools are run on demand by the supervisor on an idle machine. They take the admission, gpu and npu leases like `hos experiment`, stop both servers first, and stop everything they started on every exit path including SIGINT, SIGTERM and SIGHUP. They report against reference thresholds and never gate anything and never create a file that changes hos behaviour. Each run writes `<name>.json` and `<name>.md` (default `~/.local/state/hos/validation/<run>/`) with per-run numbers, peak/min MemAvailable, the kernel-log scan (`journalctl -k --since <start>`: amdgpu/amdxdna/kfd/drm reset, timeout, OOM, ring errors; an unreadable journal counts as exceeded) and the result (within reference / EXCEEDED). Keep the reports with the host record; if a threshold is exceeded, record it and use `hos experiment --exclusive` where it matters.

### E1. GPU workload with a concurrent NPU load

```bash
hos validate overlap --gpu-cmd "<the timed GPU workload, e.g. ./run-benchmark.sh --your-flags>" --pairs 3 --npu-profile balanced
```

Procedure: start the NPU server with the profile and measure its tokens/s alone (`--npu-seconds`, default 30); run the workload once alone as a discarded warmup; then `--pairs` pairs of (alone, with sustained NPU load) in alternating order (alone-first, with-first, ...), the NPU load being a loop of fixed prompts against :18081. Wall time of each run is recorded, plus the workload's own seconds when its output matches `--time-regex` (group 1; default matches `elapsed|total time|duration|wall ... N s`); a non-zero exit aborts the run. Reference thresholds, all configurable: median slowdown <= 2 % (`--max-median-slowdown`), worst pair <= 5 % (`--max-worst-slowdown`), zero kernel errors, MemAvailable never below the floor (`--mem-floor-gib`, else `HOS_MEM_FLOOR_GIB`, 16), no NPU request errors. NPU tokens/s alone versus concurrent is reported for information. Expected runtime: model load ~10 s + 30 s + (1 + 2 x pairs) workload runs. Use a workload of at least a minute, else 2 % is noise.

### E2. GPU LLM server and NPU LLM server at the same time

```bash
hos validate worker-overlap --pairs 3 --npu-profile balanced --load-seconds 60
```

Procedure, per round: start the GPU model (Qwen4, `hos-qwen4`) and drive it alone for `--load-seconds`; start the NPU model and drive both at once; stop the GPU model and drive the NPU alone; stop it. Fixed prompts with a counter nonce, one stream per model, tokens/s from the API's `usage`. Reference thresholds: median tokens/s drop of each side (alone to together) <= 15 % (`--max-tps-drop`), no request or kernel errors, MemAvailable floor held. It refuses to start if both footprints plus the floor do not fit. Expected runtime about 10 to 11 minutes for 3 rounds. Rerun with `--npu-profile quality` to check the largest combination (about 78 GiB for both models). Use `hos experiment --exclusive` for latency-sensitive or low-memory experiments.

Each round requires positive throughput for both models in their solo and concurrent phases. The report records `request_overlap_s`, the longest interval when successful GPU and NPU requests were both in flight as measured by the client. A round needs positive request overlap to pass.

For direct device evidence, use a dedicated hardware window on Linux x86-64 with cgroup v2.

```bash
hos validate worker-overlap --device-progress --pairs 3 --npu-profile balanced --load-seconds 60
```

This mode uses the validation runner's exclusive HOS accelerator reservations. A visible NPU holder blocks entry before any HOS service drain. After acquisition, the read-only XDNA query checks for remaining hardware contexts. The default GPU progress source is DRM. The runner attests both service invocations and the Gufo container, checks for advancing per-client AMDGPU busy time in the GPU-only control, and verifies its process identities across sampling. A valid DRM round shows an increase in both attributed GPU busy time and XDNA command completions within a sample bracket of at most one second, inside successful requests on both lanes. The JSON report records each qualifying window and its per-client or per-context deltas. [Linux DRM usage statistics](https://docs.kernel.org/gpu/drm-usage-stats.html) · [XDNA context query in Linux 7.2.13](https://github.com/gregkh/linux/blob/v7.2.13/drivers/accel/amdxdna/aie2_pci.c#L1059-L1091)

The XDNA query can resume the device and request firmware health. Its per-context error field is unavailable on the checked kernel, so the existing kernel journal check remains required. These samples establish progress within the same interval. Keep the hardware window free of other work because `fuser` and sampled contexts have limited visibility. A Gufo HIP workload or kernel may expose unavailable or static DRM engine counters. The GPU-only DRM control then refuses the run before loading the NPU. The workstation GPU-only diagnostic found that condition under the managed Q4/MTP profile. A separate GPU trace and its limits are recorded in [the Gufo activity control](bench/GUFO_GPU_ACTIVITY.md).

Use the optional ROCprofiler GPU source when Gufo's DRM counters cannot establish progress.

```bash
hos validate worker-overlap --device-progress --gpu-progress-source rocprofiler --pairs 3 --npu-profile balanced --load-seconds 60
```

Use the verified Gufo 0.41.0 runtime configuration with these two images already present in local Podman storage. Model weights must also be present locally. Set `HOS_GPU_CACHE_DISK_GIB=0` for this qualification profile and leave dynamic RAM cache reserve unset.

- Runtime `ghcr.io/gufo-org/toolboxes/gufo-runtime@sha256:d7dd91fb093320dd655deaf8bf8a6c58ae38e383aaf5272c774ccf6a6a0a15c3`
- Companion `ghcr.io/gufo-org/toolboxes/gufo-dev@sha256:1e28365e3d4ad9b763670f7fb7206aeb8fc05d0efe47f53355b1ba7c13a3e777`

The profiler source calibrates GPU trace timestamps against the host monotonic clock using independent synchronized HIP witnesses. It checks for attributed GPU dispatches in the GPU-only control, then requires a complete uncertainty-expanded GPU dispatch and advancing XDNA command completions in the same bracket of at most one second, inside successful requests on both lanes. The validator uses a private trace directory and checks the exact owned Gufo container's exit and cleanup. The report retains the clock bounds and qualifying overlap evidence. Keep the raw traces with the private validation report. The physical workstation check on 2026-12-12 used one 20-second round per
phase with Q4/MTP at 128K and one GPU slot, plus the balanced NPU profile.
The calibrated ROCprofiler trace and XDNA results met the same-window gate
in 44 sample brackets. Successful requests overlapped for 1.78 seconds.
GPU tokens/s dropped 1.01% and NPU tokens/s dropped 13.33%, both within the
15% reference. Minimum available memory was 58.29 GiB against the 16 GiB
floor. No request or kernel errors were reported. Both managed backends
stopped and reserved resources were released. This qualifies the measured
profile pair. [Managed NPU role trials](bench/NPU_QUALIFICATION.md)

The report also requires verified final shutdown of both managed services. After verifying the NPU is stopped, the runner restores the previous selector's contents and file mode, or removes the temporary selector if the file was absent. It holds both accelerator reservations during rollback and leaves an externally changed selector in place. The report records cleanup errors by backend and preserves the original error if the run was already interrupted or failed. The physical mode exits nonzero if any reference check fails.

## F. Token economy and quality

Create 20+ bounded tasks (navigation, mechanical edits, test creation, simple bugfixes, log triage), fixed acceptance tests. For each supervisor separately, compare cloud-only vs cloud+local GPU vs cloud+small NPU for eligible tasks, using identical starting trees and no contamination between arms. Log accepted/failed/retried tasks, elapsed time including cold load and review, local tokens if available, supervisor cloud tokens, scope violations, test failures and cost per accepted task. Require no degradation on critical acceptance criteria. Tune reasoning/quantization and role routing only after evidence.

## Validation log (append every result when obtained; newest last)

- 2026-12-10 P0 activation: runtime installed at 33f449c via `hos-install`; `hos pr-read` on a pinned 255-file PR returned exact base/head SHAs, `STATUS: OK files=255`, `NO_CHECKS` exit 9. GPU xhigh reviewer: 12 tool calls, 0 permission denials, request telemetry xhigh/32768, leases free afterwards.
- 2026-12-10 GPU context: see `docs/CONTEXT_BENCH.md`. 128K baseline and 512K (to 354K tokens) pass needle retrieval; ~2.6–2.9K t/s prefill; ≥99% warm prefix reuse; disk cache recovers 264K/354K tokens after restart (58 s vs 136 s cold). Agent-loop and compaction checks were still open.
- 2026-12-10 Failover research (7 candidates, code-level read, none executed): no project provides fenced supervisor ownership, handback, or quota-triggered takeover. herdr-mail (MIT, Go, ULID SQLite mailbox) is the only vendoring candidate for the inbox store; borrow konvoy's Claude rate-limit parsing (MIT), quartermaster's fencing-token *design* only (no license file), hivemill's `hc` usage and `reconcile`. Triggers: Claude Code `StopFailure` hook (matcher `rate_limit|billing_error`; unverified whether it fires during the usage-limit wait state, so also use `quota_auto_resume_*` notifications and statusline `rate_limits`); Codex only via app-server `account/rateLimits/*` (no hook). Decision: small own controller with logical supervisor id + generation fencing + journal.
- 2026-12-10 512K agent assignment (host.env now HOS_GPU_CONTEXT=524288, RAM cache 12, disk 64; pre-change copy in repair-backups/host.env.pre-512k): GPU xhigh reviewer on `hos-install`, 12 steps, 29,983 reasoning / 3,175 output tokens, tools shell/read/grep/glob, no permission denials, accepted findings: 2 HIGH (rollback word-splitting on paths with spaces; activate non-atomic, CONFIG_DIR never created), 2 MEDIUM (idle check failed open; latest_backup fragile incl. silent set -e exit), 2 LOW. All fixed in follow-up commit with 5 new regression tests incl. injected-failure auto-rollback. Supervisor interventions: 0 during the run.
- 2026-12-10 NPU `balanced` explorer on a separate worktree: completed in 2 steps, correct file/test counts and header purpose, but self-contradictory text on the file count (11 vs 14) — quality caveat for NPU balanced on listing tasks. Coexisted with the GPU reviewer (GPU lease held, NPU separate slot); both leases free afterwards. A second worker on an already-leased worktree is refused (BUSY, `wt-<hash>`): one worker per worktree is by design.
- 2026-12-10 NPU profile regression (fixture task with mechanically checkable answers, separate worktree, run while a GPU 512K implementer held the GPU): `fast` explorer 184 s (includes cold model load), `light` light-editor 30 s, `quality` explorer 66 s; all three returned correct values (120 lines / 12 `die ` / 22 test files), 0 edits. NPU workers do not receive the GPU git permission overlay (a `git rev-parse` call was denied for `fast`; the worker recovered) — by design (docs/GPU_PROFILES.md). GPU+NPU coexisted; leases independent. `balanced` was run earlier (see above).
- 2026-12-10 Native Herdr delegation (supervisor = Claude Code via HOS MCP, NPU explorer through the native `explorer` template): `hos_spawn` with `expected_head` + cwd accepted; worker appeared under the supervisor terminal (parent=t11s) in `hos_agents` and was readable via `hos_read`; it verified the required HEAD, answered correctly (4 tests), and its `hos report` arrived at the supervisor terminal as an `<hc from=...>` message; `hos_send` steering worked (second turn, correct answer 65 lines); `hos_cancel` killed the terminal (exit 130) and the per-accelerator agent slot became free immediately. Findings: (a) the interactive NPU worker had shell denied for `grep -c` and fell back to read tools (NPU policy is deliberately narrow); (b) a killed agent saves no result file (`hos result` only exists for auto-closed agents) — durable report store (F1) closes this gap; (c) the NPU model server stayed loaded after cancel until its warm TTL (recheck pending).
- 2026-12-10 Local GPU implementer `failover-f1f2` (512K profile, medium effort, 200-step budget): delivered F1+F2 (scripts/hos-supervisor 338 lines, hos-mcp fencing, durable `hos report`, 20 new tests) in 54 steps (27 shell, 20 edit, 13 read, 9 grep, 2 write), 21,108 output + 38,805 reasoning tokens. First-attempt acceptance: full suite 237 tests OK on supervisor re-run; 0 supervisor interventions; the only existing tests it changed (test_agent report tests, test_mcp tool list) follow the specified behaviour change without weakening assertions. Independent GPU review in progress (see next entry).
- 2026-12-10 Independent GPU review `failover-review1` of F1/F2 (17 steps, 27,778 reasoning tokens, verdict REQUEST CHANGES, 7 findings: 1 MEDIUM, 5 LOW, 1 design note). The reviewer's shell denied `python3 -m unittest` (reviewer role is read-only by design) so the supervisor re-ran the suite. All accepted except two documented residuals (inherent check-then-act window; random per-call report ids): fixed transfer-during-handback hole (now requires `--abort-handback`, journals the cancelled target), per-project report ids, fail-closed managed MCP when the owner row is missing, `hos report` no longer swallows `hc get` failure. 5 regression tests added; full suite 242 OK. Reviewer precision this run: 6/7 findings were real defects or gaps, 0 false positives.
- 2026-12-10 **INCIDENT: Gufo stall at 512K (RAM cache 12 GiB + disk cache 64 GiB)**, local implementer `f3-ctx512k` (identical F3 spec used for the 128K comparison): after 10 normal requests (r1–r10, 3–6 s each, prompt 20–25K tokens, ~95% cache reuse) request r11 (91 KB body, 25.5K tokens) was received at 17:29:31, a 671 MB cache checkpoint was published, and then nothing: no tokens for 12+ minutes, only 13-byte keepalives every 10 s, GPU 100% busy at ~37 W, container CPU ~104% (one spinning thread), no kernel/amdgpu messages. The assignment's 1800 s timeout would have been the only backstop. Cancelled by the supervisor (`hos cancel`: lease/model released). Log: `docs/bench/stall-f3a-gufo.log`. Not reproduced by the synthetic benchmark (4 fills to 354K tokens + restart) or by the earlier 54-step `failover-f1f2` run on the same config, so it is intermittent. Open: root cause (suspect checkpoint publish/persistence path or MTP interaction); mitigation: a per-request stall watchdog in the worker/gateway is needed before 512K is a safe unattended default. Retry planned on identical config, then with disk cache off to isolate.
- 2026-12-10 Experiment interaction observed live: a SceneWeave `hos experiment -- sw-gpu-run ...` from another Claude session took the GPU lease while `f3-ctx512k` was already stalled; `hos cancel` reported "lease taken by another owner; model left alone", the experiment drained the managed Gufo server (unit ended `failed` after the forced stop, container gone, no KFD processes left), and after the experiment finished (a few minutes) the lease was free. An NPU `light-editor` worker started during the experiment completed correctly (120/12/22), i.e. NPU stays available under a GPU experiment reservation. A GPU assignment launched right afterwards ran normally (experiment already finished), so strict preemption of a *running* GPU worker by an experiment is evidenced by the drain only, not by a controlled test yet.
- 2026-12-10 **128K vs 512K on an identical real assignment** (F3 quota-signal spec, same prompt, separate worktrees, medium effort, MTP): 128K `f3-ctx128k` 337 s, 32 steps, 46 tool calls, 15,260 output / 16,020 reasoning tokens, full suite 265 tests OK; 512K `f3-ctx512k-r2` 514 s, 30 steps, 37 tool calls, 14,166 output / 25,101 reasoning tokens, full suite 268 OK. Both accepted on first attempt, 0 supervisor interventions, 0 permission denials; the first 512K attempt (`f3-ctx512k`) stalled (see incident above). Working context stayed ≈25–35K tokens in both, so the larger window gave no quality benefit and cost ~50% more wall time (mostly extra reasoning) plus ~+10 GiB GTT and cache/disk footprint. **Decision: keep 131072 as the default; 512K is an opt-in profile for tasks that genuinely need >100K working context (large-repo exploration, long reviews), pending stall root-cause.** Host `host.env` is left at the 128K baseline (512K values kept commented with the `#512K-OFF` prefix; backup `repair-backups/host.env.512k-active`). 1M remains optional and unevaluated.
- 2026-12-10 F3 independent review (`f3-review`, static, pinned to c723a89, worktree clean): verdict **REQUEST CHANGES** — D1 HIGH: static exhaustion dedupe keys permanently swallow re-exhaustion after recovery (exhaust→recover→exhaust with the same natural key returns `{"duplicate": true}` and `quota-status` stays "ok" while the agent is rate-limited; the codex constant `"reached"` key is worse — every reached-type exhaustion after the first is swallowed project-wide). D2 LOW: a test claims "earliest resetsAt among exhausted windows" but cannot detect the bug it would catch. D3/D4 INFO: any non-exhausted-looking JSON dict clears codex exhaustion (contract-mandated, manual-feed only); worst-case hook latency ~60 s under pathological store locking. D2–D4 accepted as non-blocking; the one blocking finding was a real defect (no false positives).
- 2026-12-10 D1 fix (`f3-d1-fix`, `fcad6fb`): `cmd_signal` folds a per-(project, source) recovery epoch — the count of `quota_recovered` rows at insert time — into the effective dedupe key of `quota_exhausted` rows only: epoch 0 keeps the plain key (existing keys/journal unchanged), epoch N≥1 stores `KEY#eN`; repeats within one epoch still dedupe, each recovery re-arms exhaustion, `quota_recovered`/`api_error` keys are never folded. Hooks unchanged, so all three producers (claude StopFailure, claude Notification, codex "reached") are covered server-side; no schema change (migration test green). 5 new regression tests incl. end-to-end exhaust→recover→exhaust for all three producers; suite 273 on `feat/f3-quota-a`. Residual (flagged, accepted): an adversarial natural key literally ending `#eN` could collide with a folded key — impossible for production session/error/resetsAt values; one extra indexed COUNT(*) per exhausted insert inside the existing write-locked transaction (CLI/hook path, not a tick/ingest data path).
- 2026-12-10 Shared-accelerator override (`feat/share-accelerator`, `2f725a0`): `hos assign/worker --share` (or `HOS_SHARE=1|gpu|npu`) lets a worker run alongside the accelerator's current lease holder (e.g. `hos chat`) — no agent slot, no lease, reuses the running model server (never stops/starts it), skips memory admission, leaves the server running on exit; fails clearly when the server is not up. 7 tests. First production use: the D1 fix worker ran `--share` on the GPU for ~14 min while the supervisor's `chat-gpu` session held the lease — 0 supervisor interventions, log streamed normally. `hos experiment` still cannot drain a shared worker (it holds no lease).
- 2026-12-10 Integration: merged `feat/f3-quota-a` (F1/F2 `4a7ffc8` + review fixes `2fadd1e` + F3 `c723a89` + D1 `fcad6fb`) and `feat/share-accelerator` into `integration/pr24-on-pr25` (`f6d7ac6`, `bde7f7e`). Conflict: `scripts/install.sh` install list — both sides appended to the same line; resolved as the union (`hos-supervisor`/`hos-quota-hook` from F3 plus `hos-context`/`hos-context-eval` from the PR #24 line). Full suite on the consolidated branch: **293 passed** (1156 subtests). Pre-existing gap noted, not introduced here: `scripts/hos-install`'s SCRIPTS list never included `hos-context`/`hos-context-eval` although `install.sh` installs them.
- 2026-12-10 PR #26 final integration review (items 1–7, four bounded workers on dedicated worktrees off `91a038e`, every diff supervisor-reviewed, no squashing): **(1)** `hos-install` now installs, backs up and rolls back `hos-context`/`hos-context-eval`, their `bin/` symlinks and `context/extensions.json` + `context/claude-mem.json` (runtime data read via `HERE/context`), with `install.sh` preserve semantics on the data files and `bash -n scripts/hos-install` added to CI. **(2)** `lease_hold` built the worker namespace with `getattr(rec, "effort", None)` on a dict — always None — so an explicit `--effort` was dropped on every turn; fixed to `rec.get("effort")`, three regression tests pin startup and steer/continuation persistence. **(3)** `--share`/`HOS_SHARE` retained and hardened over the existing gateway + lease infrastructure (no second scheduler): gateway passthrough mode (owner-held lease + live server → proxy without lifecycle, counted in `passthrough_active`, preempt flag honored, clean 503 if the owner dies mid-request, status fields), shared-worker registry `STATE/shared-<identity>.json` with pid liveness + stale pruning, session-KV memory admission at attach (`HOS_SHARE_SESSION_GIB`), stop guards at every exclusive `stop(backend)` path, experiment drain of in-flight shared requests (`HOS_EXPERIMENT_DRAIN_SECS`, default 300, fail-closed on timeout), owner-exit failure messaging, `hos status` exposure, 21 tests; `tests/conftest.py` strips the ambient share knobs so the suite stays hermetic. **(4)** `HOS_SUPERVISOR_GEN` pin was documented but never read into `GEN` (pinned servers fenced themselves out); the pin is now applied at startup and an unparseable pin fails closed; six hermetic fence tests added (first coverage of the fence matrix). **(5)** no change: `gpu_context` default stays `131072`, 512K remains opt-in (`#512K-OFF`), per the stall root-cause decision logged above. **(6)** integrated tree: pytest **326 passed / 1156 subtests**, `unittest discover` **326 OK** (baseline 293 + 33 new), `py_compile` on all five scripts, `bash -n` on install.sh/gpu-server/npu-server/hos-install, `json.tool` on config — all green; GitHub CI to be re-confirmed on the new head after push. **(7)** pushed to `integration/pr24-on-pr25` as five commits (`0b8432d` fence, `78a5efb` install, `5da0a5b` share, `6eec103` effort, this validation entry); PR left OPEN, merge deferred to the user. Deviations/limitations: the experiment-drain path that cannot reach the gateway proceeds silently instead of warning (fail-open only in the unreachable-gateway case); no real-GPU shared smoke test was run in this pass (all 21 new share tests are hermetic; the D1-worker production `--share` run above remains the only live evidence); the three implementation workers initially died at the 1800 s assignment timeout mid-implementation and were resumed on their sessions with a raised budget — partial diffs were reviewed before resumption. Pre-existing residuals unchanged: D1 `#eN` adversarial-key collision, noted above.
- 2026-12-10 PR #26 follow-up: GitHub CI green on head `6990622` (checks pass); isolated boot smoke of the new `hos-gateway` (temp copy, scratch ports 28090/28091, nothing live touched) starts clean and serves `/hos/status` with the new `passthrough_active`/`passthrough` fields. The installed runtime (`~/.local/lib/herdr-opencode-supervised`) is still the pre-PR head — reinstall via `scripts/hos-install` is a post-merge deployment decision.

- 2026-12-11 Q8 text smoke (`84e18ca`): Ran the managed `hos-gpu.service` under `hos experiment --exclusive` with a temporary service override and private host profile. Gufo 0.41.0 build `06aea4c`, pinned Q8 and DFlash2, 262,144 tokens, one slot, auto thinking, and RAM/disk checkpoints disabled. The model became ready in 14.2 s. Two distinct 182-token HOS fixtures returned the expected tool call and 21 and 17 reasoning tokens. `MemAvailable` was 103.4 GiB before, 61.4 GiB at readiness, 58.8 GiB at the warm observation, and 104.5 GiB after unload. GPU GTT went from 1.37 GiB to 46.52 GiB warm and back to 1.36 GiB. The container init PSS observation was 0.56 GiB. CPU and GTT values account for different memory and should be read separately. The service and temporary override were removed at the end. This smoke covered short inputs, one slot, and exclusive inference. The 16 GiB system floor was maintained. See PLAN.md for the long-context, two-slot, vision and matched agent acceptance gates.

- 2026-12-11 Installer deployment: Activated merged main `c25bd11` at an idle boundary. The completed rollback snapshot contained 38 file or symlink entries. The host profile and isolated OpenCode configuration retained their checksums. Compared the installed scripts and routing wrapper, checked Herdr templates and four supervisor skills, and ran `hos doctor`. The idle GPU gateway advertised `hos-qwen4`. Its existing service process matched the deployed runtime script.

- 2026-12-11 Matched short API smoke: Q4/MTP, Q4/DFlash2, Q8/MTP and Q8/DFlash2 each used Gufo 0.41.0, 262,144 context, one slot and disabled retained checkpoints. All eight 182-token requests reported reasoning and returned the expected tool call. Minimum available RAM was 72.1, 73.2, 61.9 and 63.5 GiB respectively. Observed warm request latencies were 0.59, 0.86, 1.16 and 1.04 s. These two observations per configuration qualify the API smoke. The paired agent workload matrix is in [Q8_TASKS.md](bench/Q8_TASKS.md).

- 2026-12-11 Q8/DFlash2 two-slot 256K validation: two concurrent 151,293-token source-and-marker fixtures returned the exact distinct markers in 111.6 and 115.2 s. Native `/slots` showed both requests resident and making progress. Gufo reported physical width one for the long requests and width two for the preceding simultaneous 182-token tool calls. The lowest observed available RAM was 52.9 GiB and recovered to 107.5 GiB after unload. The run reserved both accelerators for isolation. The same 151,293-token fixture passed in 57.0 s with one slot and a 57.6 GiB minimum available RAM. Excess-client scheduling and NPU coexistence remain open.

- 2026-12-11 Q8/DFlash2 cache smoke: one 256K slot, fixed 8 GiB RAM budget and private 64 GiB SSD cap. The same 9,849-token HOS fixture returned the expected answer with zero cached tokens cold in 6.92 s, 9,849 RAM-cached tokens warm in 0.14 s, and 9,844 disk-cached tokens after a managed stop/start in 0.59 s. Gufo reported the disk hit explicitly. Request latencies exclude service startup. Lowest observed available RAM was 55.9 GiB, with 108.5 GiB shortly after final unload. Cache pressure, cross-agent reuse, invalidation and sustained task comparisons remain open.

- 2026-12-11 Q8/DFlash2 one-slot 512K retrieval smoke: three distinct markers were recovered from a 454,477-token HOS source fixture with retained RAM and SSD checkpoints disabled. Request wall time was 200.5 s and Gufo reported 199.8 s to first token. Available RAM reached a minimum of 53.1 GiB and recovered to 108.1 GiB after unload. The exclusive experiment exercised the managed service through the direct API. OpenCode compaction and repeatability were separate checks.

- 2026-12-11 Managed Q8 vision smoke: verified the 902,822,144-byte BF16 projector from model revision `3260a77` against SHA-256 `db3ccef727493272bd338ca87a3e186caaf5fe442118de1c561f7e07ac15a70e`. Q8 with one 256K slot returned exact single- and two-image OCR markers using both DFlash2 and MTP. The OpenCode V2 attachment path also returned the exact image marker under DFlash2. Minimum available RAM was 56.7 GiB for DFlash2 and 63.2 GiB for MTP under isolated runs. The 512K two-slot text-only attempt failed closed at admission with 107.2 GiB free, a 92 GiB footprint estimate and a 16 GiB floor. No 512K two-slot model was loaded.
- 2026-12-11 Matched agent campaign pilot: frozen source `6c963df`, Gufo 0.41.0, 256K one-slot GPU, retained checkpoints off. The Q4/MTP I1 repair passed independent CPU tests with only its target file changed. R2 caught the shared-owner lifecycle regression. E3 identified missing token progress and suggested a read-only diagnostic, but was rejected for asserting that a later request was a retry and that the fault domain was proved. All three native sessions exited normally. The remaining counterbalanced blocks are running under per-arm HOS reservations in the private benchmark workspace.

- 2026-12-11 Q8/DFlash2 one-slot 512K staged OpenCode V2.5.1 compaction (`8ff7778`): Managed Gufo served successful fills at 110,879, 221,422 and 331,714 prompt tokens, then summarized the conversation at 443,275 tokens. The native checkpoint retained all five task facts, and the final reply recovered them exactly using the checkpoint. Minimum available RAM was 50.78 GiB. The earlier monolithic-input run peaked at 1,491 observed prompt tokens. MTP and sustained work remain separate gates.

- 2026-12-11 Q8/DFlash2 two-slot native queue (`8ff7778`): At 256K with the managed service reserved by HOS, two 79,934-token requests made the slots busy. Gufo queued the third client's 45-token request. All three returned distinct exact markers in 57.255, 60.492 and 58.556 seconds respectively. The final processing and pending counters were both zero. Available RAM reached a minimum of 51.94 GiB. The probe connected directly to the reserved backend.

- 2026-12-11 Q8/MTP two-slot 512K text queue. With 524,288 tokens configured per slot and caches disabled, two 79,934-token requests occupied both Gufo slots. The 45-token third request queued. All three returned distinct exact markers in 64.284, 68.582 and 66.263 seconds. Final processing and pending counters were zero. Minimum available RAM was 52.11 GiB against a 16 GiB floor. The reserved backend unloaded. A separate vision admission preview required 114 GiB available with the floor and refused to start at 107.0 GiB. This historical text run measured the stated queue load.

## Managed GPU and supervisor release preflight

In a private watchdog window, installed Q4/MTP received two matching
48,435-token requests with caches off on one owned Gufo invocation. A temporary
9-second first-output deadline interrupted the control at 9.02 s. The request
that opted in to Gufo progress produced four advancing native frames and an
exact reply, with the first visible output at 15.18 s. A 3-second diagnostic
had timed out before progress arrived. The test restored the original gateway
settings and released the managed GPU lease.

`tests/fixtures/private_opencode_prefill.py --opencode /path/to/opencode` checks
native client compatibility with an isolated scripted Gufo provider. Installed
OpenCode 2.5.1 displayed the exact final reply through the real gateway after
three advancing frames extended a logical 1.0-second deadline to the first
visible output at 2.2 seconds. The HTTP control without opt-in timed out. The
fixture runs with loopback-only networking and no accelerator access.

When `hos-install activate` stops at a repository, configuration, idle,
snapshot, or test check, it reports the failed stage. A failed test run keeps
a private diagnostic log in the selected rollback snapshot. The log retains
test identifiers, exception classes, and repository-relative trace locations
up to 64 KiB. Successful runs remove the temporary log.

Installed main `e956da6` from a sealed rollback snapshot. All 14 runtime
scripts matched the merged revision. The installed strict plugin matched its
source with owner-only permissions and stayed disabled by default. `hos doctor`
passed, the gateway restarted at an idle boundary, and the original Q4/MTP
128K one-slot profile stayed byte-identical. [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48858960779)

On 2026-12-11, installed main `3ebdee4` from a new sealed snapshot. The
first deployment attempt stopped before installation when a publication retry
read refreshed the artifact's access time. PR #62 corrected the test while
preserving checks for file identity, ownership, permissions, size,
modification time and exact bytes. The retry passed the installer preflight.
All 14 runtime scripts matched the merged source, `hos doctor` passed, and the
idle gateway restarted. Both managed backends were unloaded. The original host
and OpenCode configurations stayed byte-identical with Q4/MTP at 128K and one
slot. The installed read-only Herdr overview observed an empty peer inventory.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48866717100)

On 2026-12-11, `hos-install` activated `c540210` after exact-head CI and
the host offline suite passed. The sealed rollback snapshot recorded 44 saved
entries. All 14 installed runtime scripts matched the revision, including the
optional-memory handover fix. The host profile and isolated OpenCode config
matched their original digests. Both gateway routes were healthy and idle,
both managed backends were unloaded, and `hos doctor` passed. The installed
selection remained Q4/MTP at 128K with one slot. The subsequent one-slot
vision evidence changed only the benchmark, its tests and documentation.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48879038258)

The `bd28ae3` rollout installed the activation reservation recovery fix.
The host installer completed its offline suite and sealed a 44-entry rollback
inventory. All 14 runtime scripts, including the launcher and controller,
matched the reviewed revision. Both original configuration checksums matched,
`hos doctor` passed, the gateway answered on both idle routes, and both
managed units were unloaded. The selected profile was Q4/MTP at 128K with
one slot. [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48886674525)

On 2026-12-11, `hos-install` deployed `023636d` after its offline suite passed.
The sealed rollback inventory saved 40 regular files and four symlinks and
recorded the new `bin/hos-quota-hook` entry as absent before installation.
All 14 runtime scripts matched the merged revision. The host profile, isolated
OpenCode configuration, Claude settings and Codex configuration matched their
original checksums. `hos doctor` passed, both gateway routes were healthy and
idle, and both managed backends were unloaded. [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48890618456)

PR #100 verified native Claude Code 2.1.345 `StopFailure` and `Stop` against a
private scripted loopback provider. A scripted HTTP 429 exhausted the pinned
session, and the next successful turn cleared that exact episode. After the
PR #101 rollout, an invocation of `hos-quota-hook claude --pinned` by name
confirmed that the installed command could record pinned exhaustion and clear
its linked episode in a fresh private supervisor ledger. Authenticated provider
transitions remain open. [PR #100](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/100) · [PR #101](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/101)

A systemd preflight under `en_US.UTF-8` exposed a mismatch in queue limit
validation. Bash accepted a non-ASCII digit in the locale-dependent regex
range, then failed to parse it in arithmetic. The GPU launcher now checks
explicit ASCII digits before arithmetic. The existing invalid-input and
valid-limit tests pass under both `en_US.UTF-8` and `C.UTF-8`.

After PR #38, `hos-install` deployed merged `54478de` at an idle boundary
using a sealed snapshot of 39 files and four symlinks. All 14 installed
runtime scripts matched that commit. The host profile and isolated OpenCode
configuration matched the snapshot byte-for-byte, with Q4/MTP, 128K and one
slot still selected. `hos doctor` succeeded. The restarted gateway answered
on both routes with the managed GPU and NPU units unloaded. [Merged main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48842256920)

Installed main `893a425` from a new sealed snapshot and verified all 14 runtime
scripts, the restarted gateway, and the original Q4/MTP 128K one-slot profile.
The installed gateway returned 413 immediately for a Content-Length of
8,388,609 bytes without receiving the body. A deliberately truncated request
declaring exactly 8,388,608 bytes reached the reader and returned 400. Neither
request loaded a backend. [Merged main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48846962829)

Installed main `17f575c` from a new sealed snapshot. The gateway restarted
after all 14 installed runtime scripts matched the merged source, `hos doctor`
passed, and the original Q4/MTP 128K one-slot profile stayed byte-identical.
The live gateway observed a cancelled waiter leave Gufo's queue before the
original holder completed. Gufo also returned the exact reply for one request
at the full 8 MiB boundary. [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48852286052)

PR #29 merged at `3391c82`, with the same source tree as tested head `b08532f`.
Both exact-head GitHub checks and merged main CI passed. The local suite ran 638
tests with the installed OpenCode V2.5.1 enabled for native fixtures.
[Merged PR](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/29) · [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48830461151)

The scored workload had the same acceptance, 10/12, on Q4/MTP, Q8/MTP and
Q8/DFlash2. Respective times per accepted task were 136.26, 205.73 and 234.51 s.
Q8/MTP passed the controlled 256K two-slot queue, one-slot vision and SSD restart
checks. Both Q8 modes passed a managed 512K one-slot OpenCode compaction trial.
The MTP run with explicit bare JSON compacted at 441,878 tokens, retained all five
facts and passed the exact reply gate with 50.80 GiB minimum available RAM. Two
earlier MTP replies failed the exact format gate. The managed 512K two-slot text
queue passed on MTP. The roadmap uses one slot for remaining 512K qualification. [Matched workload results](bench/Q8_TASKS.md)

The installer sealed a private rollback inventory of 38 regular files, three
links and two absent paths. Each saved entry matched the installed runtime before
activation. It installed `3391c82` during an idle window and kept the host profile
byte-identical. The V2 config adds only the read-only local supervisor role to the
seven existing roles. `hos doctor` passed. Verified 14 installed runtime scripts,
six systemd unit or timer files, the wrapper and V2 config. The idle gateway was
restarted on the new runtime and both model routes responded with the GPU and NPU
services unloaded. Q4/MTP at 128K with one slot remains the installed baseline.
Cloud productivity, native GPU/NPU overlap, and complete failover and handback
remain open.

### Packaged handback and scoped memory rollout, 2026-12-12

`hos-install` activated reviewed main `fc755b3` after the offline suite passed.
Compared all 18 installed runtime scripts and the packaged extension catalog
against that revision. The sealed rollback inventory saved 40 regular files
and five symlinks, with six previously absent entries recorded for cleanup.
The host profile, isolated OpenCode config, Claude settings, Codex config and
operator extension catalog retained their original checksums. `hos doctor`
passed. Both gateway routes were healthy and both managed backends were unloaded.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48900752474)

The installed Claude launcher resumed the original native session and
acknowledged the exact pending report in generation 3. The native Codex fixture
resumed the original thread and rollout, checked the sealed checkpoint and inbox,
and acknowledged the report under separate tool approval. A different existing
session or thread was denied all three scoped tools. Both lifecycles used private
scripted providers. The installed `hos-context memex-find` recovered the expected
alpha record from the approved linked worktree with Memex 0.37.0. One managed inbox
call carried it into the native receiving session without the beta project marker.
[Claude launcher](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/110) · [Codex attestation](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/111) · [Scoped retrieval](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/112)

The installed profile remains Q4/MTP at 128K with one inference slot. Q8/MTP
accepted the same 10 of 12 tasks and took 205.73 s per accepted task against
136.26 s for Q4/MTP. The one-slot 512K Q8/MTP fixture completed both exact
compaction cycles. Text-only production promotion still requires the matched
quality and time gate. Two-slot operation and enabling vision by default
each have separate qualification checks.
[Matched trials](bench/Q8_TASKS.md) · [512K fixture](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/107)

Remaining release evidence includes authenticated cloud continuation and paired
productivity, real GPU device-loss recovery and physical NPU coexistence.
The subsequent Agent Chat rollout records the exact managed Stop test below.

The host activated `285e1f0` after main CI and its offline checks passed.
The installer sealed a 51-entry rollback snapshot. All 18 installed scripts
and packaged pins matched the reviewed source. The five configuration
checksums matched and both managed backends were unloaded. The installed
Claude and pinned Codex 0.177.1 launchers each resumed the claimed native
session with a private scripted provider and acknowledged the report under
generation 3. [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48903699192)

The default Codex binary advanced to 0.177.3 during this rollout. Both
0.177.1 and 0.177.3 passed the exact private headless launcher fixture,
including the wrong-thread, hook and MCP refusal checks and receipt cleanup.

### Managed Agent Chat rollout, 2026-12-12

PR #124 merged at `aea1f0564ea192b7aa0750b2635ff0f6c9b19b5a` with the
same source tree as the tested head `d86f246`. Main CI passed on the merge
commit. The host activated it with all 22 runtime scripts, the packaged
managed config, and installed agent and client help verified. Configuration
digests matched, `hos doctor` passed, both gateway routes were healthy, and
both managed backends were unloaded. The GPU default remains Q4/MTP at 128K
with one slot. [PR #124](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/124) · [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48911451435)

The production rollback snapshot was verified in place. Its sealed inventory
contains 45 regular files and six symlinks, with six prior absences recorded.
An isolated installer fixture verified restoration and removal of files
introduced by activation. The deployed opt-in Agent Chat asset passed its
pinned loader check. Layout and keybinding digests matched, and the live
window reported an empty error list.

The private native panel test started `hos agent`, bound approval and Stop to
the exact native terminal and execution, and dispatched one request after
approval. Stop disconnected the request, the actual HOS gateway drained, and
the private runtime was removed after terminal exit. Separate native terminal
runs verified the GPU and NPU routes and cleanup. All three used scripted
upstreams. Hardware-backed Agent Chat, authenticated cloud continuation and
productivity, GPU device-loss recovery, and physical NPU coexistence remain
open.

### Managed profiling and native observer qualification, 2026-12-12

The workstation activated `a49da4a` with Q4/MTP at 128K and one slot.
All 31 installed runtime files and five configuration checksums matched the
release verification. The sealed rollback snapshot saved 53 regular files and
seven symlinks and recorded six prior absences. Restore it with
`./scripts/hos-install rollback --backup <snapshot-directory>`. Both gateway status
routes reported idle, both managed services unloaded, and `hos doctor`
passed. [Managed profiler rollout](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/136) · [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48924275343)

The installed ROCprofiler path recorded 52,545 GPU dispatches. Of those,
45,468 fell wholly inside a successful 128-token Gufo request after accounting
for the measured clock uncertainty. The runner removed the exact owned
container, restored the effective systemd definition, and released both
leases. The installed paired command refused three external NPU holders before
draining any managed service. [GPU activity evidence](bench/GUFO_GPU_ACTIVITY.md)

The private native observer fixtures linked Codex's shell-read observation
and OpenCode's Read observation and summary to their exact native sessions
and project. The upstream observer received no Authorization header.
The Claude Code pause, foreground deferral and same-name isolation checks
also passed. [Observer fixture rollout](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/137)

The matched local model comparison accepted 10 of 12 tasks on each of
Q4/MTP, Q8/MTP and Q8/DFlash2. Times per accepted task were 136.26 s,
205.73 s and 234.51 s respectively. Authenticated cloud productivity and
handover, physical GPU/NPU overlap, real GPU device-loss recovery, and
hardware-backed Agent Chat still require qualification.
[Measured productivity results](bench/Q8_TASKS.md)

### Installed watcher and subsequent recovery checks, 2026-12-12

The prior workstation release was `c91f238cf6ba433891e1de33758e0741f99e28e4`.
All 31 installed runtime files and the configuration checksums matched the
release verification. Both gateway routes were idle, both managed backends
were unloaded, the leases released and `hos doctor` passed. The installed GPU
profile is Q4/MTP at 128K with one slot. The native watcher is opt-in. The
private activation replay used a scoped synthetic quota signal.
[Watcher release](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/154)
· [Release CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48934127903)

The installer's saved-inventory verification passed for the rollback at
`~/.local/state/hos/repair-backups/verified-watch.2J5Su9`. It contains
59 regular files and seven symlinks. Its manifest SHA-256 is
`9a71a1f7707f65231ea61622821dd9e46123a248ef24daa4db5abeeb8de172ab`.
The installer restores the saved state with `hos-install rollback --backup`
and the snapshot directory.

The benchmark-only Q8/MTP 256K profile passed six sustained native OpenCode
turns with two slots in 249.272 seconds and observed 43.50 GiB minimum
available RAM. A historical two-slot 512K sustained profile was refused at
99.6 GiB available against 106 GiB required. Remaining qualification uses
one slot at 512K and 256K for concurrency.
[Sustained OpenCode results](bench/GUFO_SUSTAINED_TEXT.md)

The real managed Gufo scheduler failure replay passed through the private
HOS gateway under the four workstation leases. One held request failed,
the reserved request received 503 without reaching upstream, and one fresh
request triggered the clean replacement. The native holder-loss replay
preserved durable custody and both owner fences. A separate Linux scope
fixture verified that a detached child stayed in the anchored cgroup and
could be retired by an exact-scope stop. Live validation of the deployed path,
physical GPU resets and NPU overlap, and authenticated handover and
productivity remain open.
[Managed gateway recovery](bench/GUFO_STALL_REPLAY.md#gateway-owned-replacement-after-native-scheduler-loss)
· [Native holder and Linux scope evidence](bench/HOS_HERDR_CORE_CRASH.md)

### Reviewed model-default and recovery rollout, 2026-12-12

The workstation activated `b75d5a842a9ee97ddf8e4ae3dcda7ab20b60301e` from a clean checkout after the
installer's offline suite. All 41 fixed package files matched the reviewed
tree, including the 30 runtime scripts. Before/after configuration digests
and the running gateway invocation matched. Both gateway routes returned
status 200. Both accelerator backends were unloaded, all HOS leases were
free, and `hos doctor` passed. The installed GPU profile is Q4/MTP at 128K
with one slot. [Model decision](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/168)
· [Cloud enrollment](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/169)
· [Release inventory](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/170)

The sealed rollback has 66 entries and manifest SHA-256
`c902789e400e58ce243d14bf3f8a64321fa1b4479ecf5cd62dde648b32ee2aef`. The private receipt and rollback
are under `~/.local/state/hos/release-verification/reviewed-rollout.70dhZe`.

The exact-scope cancellation helper verified its pinned kernel outcome on a
disposable systemd scope. It observed removal after terminating the sole
owned process and verified the original inode and manager state. Herdr
candidate lookup was substituted in that check. End-to-end recovery with a
live managed worker and authenticated cloud continuation remain open.
[Scoped recovery](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/171)

### Workstation runtime and panel validation, 2026-12-12

The workstation activated `2cf23e234abcd737aa21b2c037ffbbc83b84345b`
from a clean checkout after the installer's offline suite passed. All 41
fixed package files matched the reviewed revision, including 30 runtime
scripts. The host profile and isolated OpenCode configuration retained
their checksums. The installed default reports Q4/MTP at 128K with one
slot. Both gateway status routes reported idle and both accelerator
services were unloaded. `hos doctor` passed. [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48963667826)

The sealed rollback at
`~/.local/state/hos/repair-backups/20261212-113450-2233986` contains 59
regular files and seven symlinks. The saved files, modes and link targets
matched their manifest, whose SHA-256 is
`a98e7dd7fcf89fe57785a62ada88e231dc856277281ce876ee1625f22734e075`.
Use `scripts/hos-install rollback --backup <snapshot-directory>` to restore
the previous runtime.

The installed Q8 memory-admission code passed three simulated headroom
checks for MTP at 512K with one slot and caches disabled. Text passed at
94.00 GiB available. The BF16 projector profile refused 97.99 GiB and
passed at 98.00 GiB. This checks the installed admission rule against
controlled memory samples. [Projector reserve](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/178)

Agenttrail, Usage, its two widgets, and Agent Chat passed the installed
Herdr App 0.1.21 loader check. The checks reported warnings about async
work stranded during reload. The Agenttrail loopback feed independently
reported the current canonical plan with `stale: false`. The installed
mod directory and the layout containing Map and Usage had no Blueprint
entry. The Usage check covered loader and layout configuration.

### Scoped Pi delegation rollout, 2026-12-12

The workstation activated `8f901c4` after main CI and the installer’s
offline acceptance suite passed. The installed HOS CLI, gateway,
supervisor, MCP bridge, Pi worker, and both managed ACP entry points
matched the reviewed files byte for byte. The installer sealed a
69-entry rollback under `~/.local/state/hos/repair-backups/`. The host
configuration and isolated OpenCode configuration kept their previous
checksums. Pi 1.10.0 remains the default for eligible new standalone
Q4/MTP text jobs. The HOS gateway restarted while both lanes were idle,
then reported zero active and passthrough requests. Both accelerator
services stayed inactive, and `hos doctor` passed. [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48978914460)

The private installed-layout replay used native Herdr, HOS and Pi with a
scripted provider. It discarded one reply after the report and custody
record had committed, then retried and resumed the exact Pi session
under the next supervisor generation. The original authority was fenced.
The fixture recorded exactly two provider requests and two durable reports.
Live shared GPU admission and authenticated supervisor routing remain
open. [Scoped delegation and custody](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/202)

### Installed model and harness baseline, 2026-12-12

The workstation activated `59c648f34c6e16933af4e27ebce24a45c2a5a25a`
after main CI and the offline release suite passed. The HOS CLI, gateway,
supervisor, MCP bridge, Pi driver, two managed ACP entry points and GPU
launcher matched that revision. The host configuration and isolated
OpenCode configuration kept their previous bytes. The idle gateway was
restarted, both accelerator services were inactive, and `hos doctor`
passed. [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48986688348)

The sealed rollback at
`~/.local/state/hos/repair-backups/20261212-153948-3478880` contains 62
regular files and seven symlinks. The installer's read-only inventory
check reverified the saved bytes, modes and symlink targets. The manifest
SHA-256 is `b47a6cb3cbe2f43e6613e13e80a841c00b502657dd4fa5d3193f621698e5e05c`.
Use `scripts/hos-install rollback --backup <snapshot-directory>` to
restore the previous runtime in an idle maintenance window.

The production GPU profile is Q4/MTP at 128K with one slot and text input.
Eligible new standalone jobs select Pi 1.10.0. Shared GPU, NPU and
automatic routing use OpenCode. The optional Q8/MTP 256K one-slot profile
selects vision when the projector is provisioned. The explicit text
setting passed the installed preview. The live OpenCode vision run
returned all six facts from three fresh screenshots in 11.45 seconds.
[Model policy](bench/Q8_TASKS.md) · [Vision evidence](bench/GUFO_VISION.md)

The matched 256K Q4 benchmark measured 97.15 seconds per strict accept
for Pi and 151.40 for OpenCode, with 8/12 and 9/12 accepts respectively.
The installed default additionally passed the focused 128K native E1 and
I1 checks. The default-selection and rollback fixture preserved the exact
native Pi session. Ordinary shared GPU operation has a scripted
qualification and awaits a live managed gateway window. Authenticated
cloud handback remains a separate production acceptance item.
[Matched harness results and scope](bench/PI_OPENCODE.md)

### Installed quota watcher and readiness report, 2026-12-12

The workstation activated `1a5e5c3ad07fdf49b5ef21d8c3155e2a4d127495`.
The installer passed the offline suite and matched nine installed runtime
files to the reviewed commit, including the quota hook. The two
configuration checksums and the running gateway invocation matched
before and after activation. Both managed accelerators were idle and
`hos doctor` passed. [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/48996612324)

The verified rollback at
`~/.local/state/hos/repair-backups/20261212-171755-1329909` contains 62
regular files and seven symlinks. Its inventory SHA-256 is
`76a20674a6acf3aee6c2ea260c95297b13b0412da10342cb0eee662b1cf75faf`.
Use `scripts/hos-install rollback --backup <snapshot-directory>` during
an idle window.

The installed watcher matched the real Codex account and quota on its
protected Unix socket during a private simulated takeover. It linked
one recovery to the exact synthetic exhaustion. The local holder
retained authority until the explicit generation-3 handback. The run
made no model turns and kept the login and production ledger unchanged.
[Watcher scope and remaining handback gates](FAILOVER.md)

The normal worker baseline remains single-slot Q4/MTP at 128K, with Pi
for eligible standalone jobs and OpenCode for shared GPU, NPU and
automatic routing. Q8/MTP at 256K is opt-in. The 12-task matched model
comparison accepted 10/12 on both Q4/MTP and Q8/MTP, at 136.26 and
205.73 seconds per accept. The separate strict Q4 harness comparison
measured 97.15 seconds per accept on Pi and 151.40 on OpenCode, with 8/12
and 9/12 accepts respectively. The NPU observer passed live deferral and
same-event retry behind an ordinary worker. Its production enablement
is a separate step. [Model results](bench/Q8_TASKS.md) · [Harness results](bench/PI_OPENCODE.md) · [NPU observer results](bench/CLAUDE_MEM_OBSERVER.md)

The acceptance roadmap retains the open production gates. These include
the installed shared GPU path for Pi, authenticated end-to-end handback,
the measured cloud memory campaign, physical GPU reset recovery, and
Mac model and remote production qualification. The measured profile
comparisons apply to their named task sets. See [production acceptance](../PLAN.md#acceptance).

### Installed reviewed memory attachment, 2026-12-12

The workstation activated `5aaf478553d8268741fb590ce4f8f1b0a0fea856`.
The offline release checks passed. Nine runtime files matched the reviewed
source, including the controller. Both configuration files matched the sealed
pre-install snapshot. The gateway retained the same invocation, both
accelerators were idle, and `hos doctor` passed. The installed policy still
selects Pi for eligible standalone Q4/MTP text work at 128K with one slot.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49000984969)

The installer verified the sealed 69-entry snapshot at
`~/.local/state/hos/repair-backups/20261212-180051-2269186`.
Its inventory SHA-256 is
`ca1c49a40668d49df7cdf73c69aa95e5de619c2e3bd39a1bbc564451cbb7e744`.
Use `scripts/hos-install rollback --backup <snapshot-directory>` during
an idle window.

A provider-free native Herdr, OpenCode and Memex replay used the exact installed
controller bytes. The current holder attached the verified export once. A former
holder and a stale sequence were refused. Readback distinguished missing,
conflicting, restored and stale artifacts. The attached memory text stayed
private and both the pending report and the prior acknowledgement survived.
[Reviewed attachment evidence](bench/HOS_OPTIONAL_MEMORY_EXPORT.md)

In a separate private handback, one native OpenCode worker on leased Q4/MTP
produced the exact report that the resumed authenticated Codex thread
acknowledged under generation 3. Exhaustion and local activation were
synthetic. The installed shared run with a still-active worker and
the measured cloud memory campaign remain open. [Handback evidence](FAILOVER.md#linked-authenticated-codex-handback)

### Installed native cloud capture attachment, 2026-12-12

The workstation activated `14e6b24c85bb722e200b91bfdd97bc8a0c6bf4f7`. The
offline release checks passed and nine installed runtime files matched the
reviewed source. Both configuration files were preserved, the gateway kept
its invocation, and both accelerators were idle. Eligible standalone Q4/MTP
work still selects Pi. The installer verified a sealed rollback snapshot at
`~/.local/state/hos/repair-backups/20261212-181719-2648287` with inventory
SHA-256 `d0dabc4f6211c349ddd940e8724a537786c07939db6e79ca5a5330ac4c48b4e8`.

Private native Codex and Claude runs used the exact installed controller
bytes. Each close hook published one receipt. A separate approval attached
the exact transcript reference and advanced the checkpoint once. The stale
approval failed. The providers were scripted and no credentials were mounted.
[Native capture procedure](CONTEXT_HANDOVER.md#enroll-one-cloud-session-for-an-approved-assignment)

### Installed revision binding, quota retry and report provenance, 2026-12-12

The workstation activated `75be488c136936cddb64a22809da64b2fb3b77a9` from
reviewed main. Eleven installed runtime entry points matched that revision.
The installer verified both configuration files, the existing gateway
invocation, the Pi standalone default, and idle accelerators. It sealed a
69-entry rollback snapshot at
`~/.local/state/hos/repair-backups/20261212-185201-3410744`. Its inventory
SHA-256 is `6019f56ac31c33dbf4f8312d52829bac7092061b1f23a4823a404e736d96b153`.

The bound OpenCode revision survived a private native gateway restart and
same-session continuation with the exact installed bytes. The two quota
tests verified rollback after a failed journal write, recovery from one
later fresh hint, and the total read limit. Eleven action-ledger tests
verified native report provenance, retry behavior, and legacy compatibility.
These scoped checks used disposable processes and scripted inference.

### Installed opt-in native worker reports, 2026-12-12

The workstation activated `e22006034faad56e5fdd4696b61ecc6839fc338e`.
Thirteen runtime files matched the reviewed release. The Pi standalone
default, both configuration files, and the active gateway invocation
verified. The sealed rollback snapshot is
`~/.local/state/hos/repair-backups/20261212-190424-3712145`. Its inventory
SHA-256 is `cfaf32e5aa7f3a9dc351c0a3c3c9adb7f6f18d9f890c167d141e59b70df57537`.

The installed report route returned one durable receipt for two scripted
native shell calls and refused fresh model requests after retirement.
A separate leased physical NPU trial used the exact installed bytes and one
FastFlowLM request. Native OpenCode executed the model's approved tool call
and returned the durable report receipt for the applied spawn. The NPU
selector, service, and leases all verified after teardown. The supervisor
was a private stand-in. [Native NPU delegation evidence](bench/NATIVE_NPU_DELEGATION.md#one-request-physical-trial)

### Installed revision-only handover and remote memory display, 2026-12-12

The workstation runs `bbba4b90bb1f2f22a4bbea0fdfbfd41152004ac8`. Main CI
passed and all 33 installed runtime scripts matched the revision. The sealed
70-entry rollback verified with inventory SHA-256
`5aeb8f0f505d2e7fa94df75036b309f2c998726ef854ccbbc74694e700fc3214`.
Both host configuration files verified and eligible standalone Q4/MTP jobs
still select Pi. The gateway reloaded while idle, and both accelerator lanes
reported zero active requests and free leases afterward.

Private native replays using the verified installed scripts passed Claude
session resumption and checkpoint readback with a scripted provider, and
Linux remote-memory display across disconnect, reconnect and replacement.
The resource replay issued zero model requests and preserved worker
inventory when the requested memory sample was unavailable.
[Remote evidence](bench/HERDR_PRIVATE_ROUTING.md)

### Installed Pi continuation and supervisor recovery, 2026-12-13

The Linux workstation activated `7f095d54252b306663bd4d22722a3eba71ca60c7`
and then `b323c790d250f839994c600ba4e283fee252718c` from reviewed main.
The first combined suite passed 1,206 tests with 10 skips. The second
passed 1,211 with 10 skips. For both releases, all 33 installed scripts
matched the reviewed revision, both host configuration digests verified,
and the sealed rollback inventory contained 70 verified entries. The
gateway restarted while idle and both accelerator leases were free
afterward. The latest rollback inventory SHA-256 is
`da0508f17e70635bd1918ca23f574d80b99593306d1fa0fdf902fda66b24b762`.
[First main CI run](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49048561013) ·
[Second main CI run](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49103544281)

Private CPU replays using the installed scripts verified explicit standalone
Pi continuation after a truncated response, Codex recovery rollback at the
quota reset boundary, Claude evidence becoming stale on a different branch
at the same commit, and one durable remote spawn receipt recovered after
source core replacement. The remote replay used private native Herdr cores
on one Linux host. The Pi, Codex, and Claude replays used scripted providers.
[Pi continuation](bench/PI_OPENCODE.md#standalone-relay-stream-completion) ·
[Codex quota checks](bench/CODEX_QUOTA_TRANSITION.md) ·
[Claude evidence](CONTEXT_HANDOVER.md) ·
[Remote spawn recovery](bench/HERDR_PRIVATE_ROUTING.md#spawn-receipt-after-source-core-replacement)

Eligible standalone Q4/MTP workers use Pi 1.10.0 at 128K with one slot.
OpenCode serves normal shared GPU and NPU work. The exact installed-layout
shared-Pi preflight passed again at `b323c79` with Herdr 0.1.23. It verified
six installed assets, native terminal creation, Pi UUID allocation, and
checkout lock release.

The approved physical shared-Pi run passed through the ordinary installed
gateway on the same revision. Two marked requests completed in the same Pi
session and Gufo invocation. A post-unload journal read found exactly those
two requests, and both accelerator leases were free. This verifies ordinary
healthy installed sharing.
[Installed sharing results](bench/GUFO_MANAGED_Q4_SHARING.md#installed-healthy-pi-result)

The separately approved installed process-loss run also passed. Pi recorded
the interrupted turn as failed. After one explicit steer, a new Gufo
invocation on the original gateway lease recalled the original key on the
same Pi session. Post-unload journals showed two requests on the original
invocation and one on the replacement. Both leases were free. Physical GPU
reset and authenticated handback remain open.
[Installed process-loss result](bench/GUFO_MANAGED_Q4_SHARING.md#installed-process-loss-result)

### Installed Herdr panels, 2026-12-13

Herdr App 0.1.21 passed isolated loader checks for Agenttrail, Agent Usage,
its two widgets, and Agent Chat. The checks reported warnings about
asynchronous work stranded during reload. The configured Map and Usage
layout had no Blueprint reference, and the Blueprint mod was absent.
The Agenttrail loopback feed served the current E1 roadmap entry and
reported a fresh plan.

The verified installed Agent Chat adaptation passed in separate private
OpenCode and Pi windows with scripted inference. The focused user window
remains unverified. [Installed panel replay](bench/AGENT_CHAT_U1.md#opt-in-to-a-managed-terminal)

### Installed remote worker dashboard and Agenttrail attribution, 2026-12-13

The workstation activated `45c6770b043ce2f88d2a31cc9a1fbbf51e1e199b`.
All 34 runtime scripts matched reviewed main, the 71-entry rollback
inventory verified, and both configuration digests matched their
preflight values. Both gateway lanes were healthy with free accelerator
leases. The installed model profile was Q4/MTP at 128K with one slot.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49144731881)

The updated pinned Agenttrail daemon and Map files passed isolated
verification. The live loopback board showed the existing `q8-config`
OpenCode link and the current `remote-overview` task. The workstation
had no enrolled remote peer. A separate disposable two-host run showed
the scoped worker's memory on its approved task, withheld the observation
on disconnect, and cleared it after configuration removal. The test
released the private board, cores and worker scope. The isolated loader
retained the async-reload warning. Focused-window verification remains open.
[Verification procedure](AGENTTRAIL_NATIVE_ATTRIBUTION.md#remote-worker-observations)

### Installed branch-qualified cloud handover, 2026-12-13

The workstation activated `563a1199a7c740265365c3f4a2418d73f26462a2`
after the full offline suite passed in a private directory on the same
tmpfs as the HOS leases. The original staging attempt hit the `/tmp` user
quota, and a second attempt on Btrfs exposed different device IDs in
`stat` and the kernel's FLOCK records. The successful attempt verified a
71-entry rollback inventory, matched all 34 installed scripts, and
preserved the host profile, OpenCode configuration, and gateway invocation.
Both accelerator lanes were idle and released.

Installed Codex 0.177.1 then published a branch-qualified capture with a
scripted local provider. The exact receipt replayed and attached once,
and the fixture refused a stale approval. The approved ref matched the
native startup rollout. [Handover procedure](CONTEXT_HANDOVER.md)

### Installed shared Pi policy and remote attribution guard, 2026-12-14

The workstation activated `0263a889081c25fd13f887b34ed93f156cfbeb23`.
The offline suite and main CI passed. All 34 runtime scripts matched, and
all 71 rollback entries verified. The host profile, OpenCode configuration
and gateway invocation stayed unchanged. Both accelerator lanes were idle
and free at the activation boundary.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49177283714)

Eligible new shared workers use Pi when the gateway proves it already owns
a healthy Q4/MTP 128K single-slot text backend. A separate private native
assignment selected Pi implicitly and completed one physical Gufo request
under exclusive experiment leases. The installed-package private handback
also preserved its gateway owner and recorded one generation-3 successor
acknowledgment with scripted inference. The ordinary installed two-turn
implicit-selection comparison remains open.
[Shared Pi proof and replay instructions](bench/GUFO_MANAGED_Q4_SHARING.md#implicit-shared-selection)

The installed remote overview preserves native rows while withholding HOS
assignment attribution from aliases that share one core ID. The regression
covers a connected or unreachable duplicate alias and a separate unique peer.

### Dashboard and scoped recovery activation, 2026-12-14

The Linux workstation activated reviewed main
`7f4ee1ebd91ee4fe3c9748203a58746fd57de7d6`. The offline suite and main CI
passed. Installed bytes matched all 34 runtime scripts, and both host
configuration files matched their saved checksums. The gateway retained the
same invocation and both accelerator lanes were idle and unreserved. The
71-entry rollback inventory verified. Its SHA-256 is
`ece1e86a49d66ad9a84e49c2b7916dba0a1ba401c666a26da3b1710f5e2fd404`.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49184252999)

### Published transcript guard activation, 2026-12-14

The Linux workstation activated reviewed main
`eafcf2524b7ac19edb5fd69aa0904da79fa62b93`. The offline suite and
`hos doctor` passed. All 34 installed runtime scripts and both
configuration files matched. The gateway retained the same invocation
and both lanes remained idle. All 71 rollback entries verified. The
rollback inventory SHA-256 is
`65faa068779d5e272b13f258d584597d06128f3f6bf4dea0843fb2fca00b38bb`.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49187608211)

### Installed implicit shared Pi, 2026-12-14

The Linux workstation activated reviewed main
`27df3e522725676f413925bc89c8295dc1ec2d42`. The offline suite and
`hos doctor` passed. All 34 runtime files and the 71-entry rollback
inventory verified. The two host configuration files matched their
saved digests before and after the benchmark, and the installed gateway
retained the same invocation. The rollback inventory SHA-256 is
`d35d2478dba2d1b55df9fc82f9fc38ec603d2a11539c15f3c67efcc7e6f14736`.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49193364588)

The ordinary gateway implicitly selected Pi 1.10.0 for the shared
Q4/MTP 128K text worker. Both turns used the same Pi session and managed
Gufo invocation, and the second turn recalled the exact marker. The
Gufo journal contained only the two expected requests through idle unload.
The GPU and agent-slot reservations released. Minimum sampled available
memory was 70.290 GiB. [Benchmark procedure](bench/GUFO_MANAGED_Q4_SHARING.md)

### Installed attested Spawn and Pi handback, 2026-12-14

The Linux workstation activated reviewed main
`00c7a7fa6f86fbf5dd61812b61aa6dc9ec419a45`. The offline suite and
`hos doctor` passed. All 34 installed runtime scripts and both configuration
files matched. The gateway retained the same invocation, and both accelerator
lanes were idle and unreserved at activation. The 71-entry rollback inventory
verified with SHA-256
`6910624c4b968411f217be043ae543f6f600ce8d7f1f7b30fdb69132a45c6a4d`.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49203684200)

The installed managed gateway then passed the three-request physical
Q4/MTP 128K Pi handback. The exact native worker and Gufo lease survived
the approved generation-3 claim. The successor recalled the seed on the
same Pi transcript. The original attested Codex session acknowledged the
successor report using a scripted loopback provider. Idle unload released
both GPU locks while the installed gateway and configuration stayed stable.
[Benchmark and receipt](bench/GUFO_MANAGED_Q4_SHARING.md#acknowledge-the-physical-report-from-the-original-codex-session)

### Installed remote observation and Herdr connection guards, 2026-12-14

The Linux workstation activated reviewed main
`6ee59f41054610f7e7d97d28f7f4fa7d6deef89b` after exact CI and the offline
installer suite passed. All 34 runtime scripts matched. Both host
configuration digests and the gateway invocation matched their
pre-activation checks. Both lanes were idle and unreserved. The
71-entry rollback inventory SHA-256 is
`5722e25fdff3bcb2595551a5d36295c63a458c31bbd5c6b817925dd914f654bf`.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49207537007)

### Installed interactive operator identity release, 2026-12-14

The Linux workstation activated reviewed main `b1a3060` after exact main
CI and the local offline suite passed. All 34 runtime files matched and
the sealed rollback inventory verified 71 entries. The two configuration
digests and the gateway invocation matched the pre-activation snapshot.
Both backends were idle, `hos doctor` passed, and the private native
preflight verified Pi's allocated UUID and the worktree lease lifecycle.
A later private installed Codex replay sent one native Pi request on
physical Gufo and acknowledged its report. A separate Codex replay sent
the approved OpenCode explorer to physical FastFlowLM Light. Both used
scripted Codex providers. See [failover verification](FAILOVER.md).

### Pi-only workstation activation, 2026-12-14

The Linux workstation activated `31a71d8123a7edae242d8504eb1202f330b6ed04`
after both PR checks, CI on the exact merged commit and the offline
installer suite passed. All 36 installed runtime scripts and both Pi
extensions match the release. The sealed rollback inventory contains 74
entries and has inventory digest
`41bd902c65de624dbf9a393792cd57695b79ff761486389c0dbc64932b4c4480`.
`hos doctor` passed and both lanes were idle and unreserved after the
gateway restart. [Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49228311331)

The workstation now selects `HOS_WORKER_HARNESS_POLICY=pi-only` with stock
Pi 1.10.0. Q4/MTP at 128K with one text slot is the standard GPU profile.
The installed worker entry point refused an explicit OpenCode launch.
The cutover updated the four matching stock Herdr templates and kept
the original OpenCode configuration. The installer restores the saved
runtime and templates. Restore the separately saved `host.env` to revert
the harness selection. [Pi-only routing](SETUP.md#pi-only-hos-routing)

A private physical benchmark on reviewed PR head `9eb08ca`, whose tree
matches `31a71d8`, bootstrapped the local supervisor with stock Pi and
sent one request through its exact native Herdr terminal and isolated
relay. Gufo Q8/MTP at 256K completed the request in 3.43 seconds at 50.3
decode tokens/s. The expected marker was recorded on the original Pi
session, the slot and leases cleared, and available RAM stayed above
62.43 GiB. The receipt SHA-256 is
`99b190b9232767b396976b020f0d5b233353b69e38ae33b805e0b52559657e2c`.
[Reviewed cutover](https://github.com/bjoernellens1/herdr-opencode-supervised/pull/429)

After activation, the ordinary installed gateway passed the implicit Pi
sharing benchmark with the live strict policy. Both Q4/MTP 128K turns
used the same native Pi session and gateway lease. The continuation
recalled the exact marker. The two native request IDs accounted for the
invocation through idle unload, and both GPU locks released. Minimum
sampled available memory was 73.526 GiB. The receipt SHA-256 is
`df70f00da1e52618baf1382022a08a477241ce092789f43d4c9fcfbc16919fde`.
[Benchmark procedure](bench/GUFO_MANAGED_Q4_SHARING.md)

### Strict Pi supervision rollout, 2026-12-14

The Linux workstation activated `4d13b6fd8c887f3a92f41b91468f161ac3fdf6ad`
after CI on the exact commit and the installer’s offline suite passed. All
36 installed runtime scripts and both Pi extensions matched the reviewed
release. The host and isolated OpenCode configuration digests stayed the
same. The gateway restarted under a new systemd invocation, `hos doctor`
passed, and the managed lanes were idle and unreserved before the next
benchmark. Pi-only routing, Q4/MTP at 128K with one text slot, and the
300,000 ms Gufo watchdog remain the installed defaults.
[Main CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49246291054)

The installer verified the sealed 74-entry rollback inventory with SHA-256
`d740802fdfe717f5b9b645c3f7a5919fd30792d3a83c6bf2853f00ec939d3d6d`.
The release includes the Pi supervisor bridge and the original-source fence
for remote reconciliation. See [runtime rollback](SETUP.md#pi-only-hos-routing) and
[remote authority evidence](bench/HERDR_PRIVATE_ROUTING.md).

On the MacBook M5 Pro, the pinned Qwen4 GGUF and RadixArk DFlash2 profile
on oMLX 0.8.6rc1 and Splash 1.8.1 passed both native Pi 1.10.0 tasks at
8K. The stock file-scoped review took 23.119 seconds from a cold model
and the exact edit took 2.030 seconds warm. Both had zero tool errors.
The listener stopped and the Mac accelerator lease released. This
qualifies the bounded fallback. The selected native oQh run remains
separate. Receipt SHA-256
`bb63a4c1cf16e40c7446cafcfff81a2fedd5a93abebf7495fad5c67855ff91ed`.

## Daily Pi workflow, 2026-12-14

The installed Strix Q4/MTP worker repaired the Gemma observer collector
in a scoped checkout at `9ab4db1`. Its initial turn and `hos steer`
follow-up used the same native Pi session. The old collector rejected the
sealed Mac log. The repaired collector recovered exactly the 73 characters
reported by the runner, and its focused tests passed. The worker exited
and released its GPU lease. The supervisor stored and acknowledged the
acceptance receipt using the installed controller in a private ledger.
The standalone assignment retains its native transcript and log.
A worker-originated managed report was outside this assignment path.

### Managed Pi reporting after a resumed Codex session

A resumed Pi dispatch must retain its attested `Pi` launch mode while the
worker payload names `shared-gpu-q4-pi`. A focused regression reproduced
a refusal before native dispatch when those values shared one variable.
The fix retains the launch scope through the second attestation check.

The native CPU replay passed with Codex 0.177.4, Pi 1.10.0 and the real HOS
ledger. It used the collector excerpt as a bounded read task. Its scripted
provider returned the expected answer. One approved spawn produced one
Herdr terminal and one worker-originated report. The original Codex
thread acknowledged the report under generation 3. Receipt SHA-256
`a69ef324d2e000e9d63fe9dc5c136b16a9eb3134652e5f2f8fae572afec784b6`.
The patched installed-gateway replay still requires native inference.
[Installed physical baseline](bench/GUFO_MANAGED_Q4_SHARING.md#acknowledge-the-physical-report-from-the-original-codex-session)

The existing interrupted-dispatch replay also passed against the current
ledger. The native worker lost its reply after committing the report.
The older holder's retry was fenced. The successor retained the original
Pi transcript inode and acknowledged the committed report once. The
worker registration and worktree lock released. The scripted provider
served three requests across the replay. Receipt SHA-256
`8c28547bbd6dfe49240bca76c1f3a790dd2def13a6deb8d74a5a9f9844c59950`.

### Managed reporting release activation, 2026-12-14

The Strix workstation activated merged revision
`d0fdfa9acbbbe72203866ae060be6fd54ba02e73` after the milestone CI and
installer suite passed. The installer created and verified its 74-entry
rollback snapshot. The installed controller, MCP bridge, launcher, and
gateway matched the release. The host profile and isolated OpenCode
configuration digests matched their preflight values. The user gateway
restarted under a new systemd invocation and `hos doctor` passed.
[Milestone CI](https://github.com/bjoernellens1/herdr-opencode-supervised/actions/runs/49263273952)

The physical Strix check used the installed Q4/MTP 128K gateway and
stock Pi 1.10.0. The bounded worker reviewed the Gemma diagnostic
filter and exact response-length check. The original Codex 0.177.4
thread resumed against the private scripted provider, replayed the
approved dispatch without creating another worker, and acknowledged
the exact report once at generation 3. The native Pi session and report
digests matched the controller receipt. Gufo recorded one request.
The private core, checkout lock, and both GPU leases released through
normal idle unload. Minimum available RAM was
67.813 GiB.

The fixture-only correction at `b1eaeaa` accepts an exact
leading verdict followed by a brief explanation. Use the existing
`TMPDIR="$XDG_RUNTIME_DIR"` convention for this private Codex check to
keep its fixture home outside system `/tmp`. The physical receipt
SHA-256 is `4d1ba65e9bf4ee0ee208fffd0b18e952643cf181783dca6681176377827b32f6`.
