# Acceptance plan

Status 2026-12-09 on the target host: A passed (23 unit tests); B passed for the GPU worker (MTP, 32K and 128K) and the NPU explorer on all four profiles (read-only held); C BUSY/lease test passed; E: `hos validate` tooling added, not yet run on the host (earlier manual GPU+NPU serving test: TUNING.md); B2, D, F not yet run. DFlash2 not tested.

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

With the accelerators free: `hos assign explorer --worktree WT --task T --name smoke` returns immediately; `hos agents` shows it running with the lease held, `hc ls` shows the terminal, `hos experiment -- true` blocks until it finishes. Close the terminal (`hc kill smoke`) mid-run: lease free, `hos agents` shows cancelled, model unit and port closed. `kill -9` the `_lease-hold` process: state lost, lease free, `hos cancel smoke` stops a leftover model. `hos steer smoke "..."` while running resumes the same OpenCode session (check the session id in `hos logs smoke --raw`) and `hos logs smoke --follow` shows both turns. Confirm the real `hc run --bg ... -- CMD` argument form and that `hc kill` delivers SIGHUP to the process (not tested here: only mocked hc).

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

## F. Token economy and quality

Create 20+ bounded tasks (navigation, mechanical edits, test creation, simple bugfixes, log triage), fixed acceptance tests. For each supervisor separately, compare cloud-only vs cloud+local GPU vs cloud+small NPU for eligible tasks, using identical starting trees and no contamination between arms. Log accepted/failed/retried tasks, elapsed time including cold load and review, local tokens if available, supervisor cloud tokens, scope violations, test failures and cost per accepted task. Require no degradation on critical acceptance criteria. Tune reasoning/quantization and role routing only after evidence.

## Validation log (append every result when obtained; newest last)

- 2026-12-10 P0 activation: runtime installed at 33f449c via `hos-install`; `hos pr-read` on a pinned 255-file PR returned exact base/head SHAs, `STATUS: OK files=255`, `NO_CHECKS` exit 9. GPU xhigh reviewer: 12 tool calls, 0 permission denials, request telemetry xhigh/32768, leases free afterwards.
- 2026-12-10 GPU context: see `docs/CONTEXT_BENCH.md`. 128K baseline and 512K (to 354K tokens) pass needle retrieval; ~2.6–2.9K t/s prefill; ≥99% warm prefix reuse; disk cache recovers 264K/354K tokens after restart (58 s vs 136 s cold). Agent-loop, compaction, 1M still open.
- 2026-12-10 Failover research (7 candidates, code-level read, none executed): no project provides fenced supervisor ownership, handback, or quota-triggered takeover. herdr-mail (MIT, Go, ULID SQLite mailbox) is the only vendoring candidate for the inbox store; borrow konvoy's Claude rate-limit parsing (MIT), quartermaster's fencing-token *design* only (no license file), hivemill's `hc` usage and `reconcile`. Triggers: Claude Code `StopFailure` hook (matcher `rate_limit|billing_error`; unverified whether it fires during the usage-limit wait state, so also use `quota_auto_resume_*` notifications and statusline `rate_limits`); Codex only via app-server `account/rateLimits/*` (no hook). Decision: small own controller with logical supervisor id + generation fencing + journal.
- 2026-12-10 512K agent assignment (host.env now HOS_GPU_CONTEXT=524288, RAM cache 12, disk 64; pre-change copy in repair-backups/host.env.pre-512k): GPU xhigh reviewer on `hos-install`, 12 steps, 29,983 reasoning / 3,175 output tokens, tools shell/read/grep/glob, no permission denials, accepted findings: 2 HIGH (rollback word-splitting on paths with spaces; activate non-atomic, CONFIG_DIR never created), 2 MEDIUM (idle check failed open; latest_backup fragile incl. silent set -e exit), 2 LOW. All fixed in follow-up commit with 5 new regression tests incl. injected-failure auto-rollback. Supervisor interventions: 0 during the run.
- 2026-12-10 NPU `balanced` explorer on a separate worktree: completed in 2 steps, correct file/test counts and header purpose, but self-contradictory text on the file count (11 vs 14) — quality caveat for NPU balanced on listing tasks. Coexisted with the GPU reviewer (GPU lease held, NPU separate slot); both leases free afterwards. A second worker on an already-leased worktree is refused (BUSY, `wt-<hash>`): one worker per worktree is by design.
- 2026-12-10 NPU profile regression (fixture task with mechanically checkable answers, separate worktree, run while a GPU 512K implementer held the GPU): `fast` explorer 184 s (includes cold model load), `light` light-editor 30 s, `quality` explorer 66 s; all three returned correct values (120 lines / 12 `die ` / 22 test files), 0 edits. NPU workers do not receive the GPU git permission overlay (a `git rev-parse` call was denied for `fast`; the worker recovered) — by design (docs/GPU_PROFILES.md). GPU+NPU coexisted; leases independent. `balanced` was run earlier (see above).
- 2026-12-10 Native Herdr delegation (supervisor = Claude Code via HOS MCP, NPU explorer through the native `explorer` template): `hos_spawn` with `expected_head` + cwd accepted; worker appeared under the supervisor terminal (parent=t11s) in `hos_agents` and was readable via `hos_read`; it verified the required HEAD, answered correctly (4 tests), and its `hos report` arrived at the supervisor terminal as an `<hc from=...>` message; `hos_send` steering worked (second turn, correct answer 65 lines); `hos_cancel` killed the terminal (exit 130) and the per-accelerator agent slot became free immediately. Findings: (a) the interactive NPU worker had shell denied for `grep -c` and fell back to read tools (NPU policy is deliberately narrow); (b) a killed agent saves no result file (`hos result` only exists for auto-closed agents) — durable report store (F1) closes this gap; (c) the NPU model server stayed loaded after cancel until its warm TTL (recheck pending).
- 2026-12-10 Local GPU implementer `failover-f1f2` (512K profile, medium effort, 200-step budget): delivered F1+F2 (scripts/hos-supervisor 338 lines, hos-mcp fencing, durable `hos report`, 20 new tests) in 54 steps (27 shell, 20 edit, 13 read, 9 grep, 2 write), 21,108 output + 38,805 reasoning tokens. First-attempt acceptance: full suite 237 tests OK on supervisor re-run; 0 supervisor interventions; the only existing tests it changed (test_agent report tests, test_mcp tool list) follow the specified behaviour change without weakening assertions. Independent GPU review in progress (see next entry).
