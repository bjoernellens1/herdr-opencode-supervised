# HOS — Production roadmap

HOS only. Do not modify, review or benchmark SceneWeave. Native Herdr-core remains the orchestration foundation; reuse the current HOS gateway, leases, supervisor store, native sessions and context tools. This is the single active planning register; docs/VALIDATION.md and benchmark artifacts hold evidence, not a second roadmap.

Snapshot: 2026-12-11, main 237e5ef, CI #123 green. PRs #24–26 merged. PR #27 (7097f3d, CI #125 green) is open. It reports 338 passing tests and 1156 subtests. Check actual remote/local revisions and host workloads before acting. Status [x] means the stated scoped outcome is evidenced, not that an entire feature is production-ready; [~] means active work, [!] a known blocker, [ ] outstanding. Stable IDs are for Agenttrail. Supervisors update status, by: (actual agent name), evidence and decisions as work proceeds. Do not fabricate assignments or mark tasks done on code presence alone.

## Integrated foundation {#foundation}
files: [scripts/hos, scripts/hos-mcp, scripts/hos-supervisor, scripts/hos-quota-hook, scripts/hos-gateway, config/**]
- [x] Merge native context infrastructure, GPU autonomy and F1–F3 ownership/quota foundations {#foundation-merge}
  tech: PRs #24–26, main 237e5ef; CI #123.
- [x] Validate scoped PR retrieval, role reasoning requests and Q4 implementer/reviewer basics {#foundation-workers}
  tech: docs/VALIDATION.md; prior host records; scripts/hos and tests/test_pr_read.py.
- [x] Retain shared accelerator execution and harden unknown-state experiment draining offline {#foundation-sharing}
  tech: 5da0a5b, 957096d; live behavior of hardened path remains open.

## Deployment and installer closure (P0) {#deploy}
needs: [foundation]
files: [scripts/install.sh, scripts/hos-install, scripts/opencode-wrapper.sh, herdr/templates/**, claude/**, codex/**, docs/SETUP.md]
- [x] Review and consolidate PR #27 installer inventory improvements {#deploy-pr27}
  by: codex
  tech: Reviewed 7097f3d and consolidated with PR #28 at 4399c59. Independently verified 338 tests and 1,156 subtests on the consolidated tree. PR #27 merged as 4fbbd64 and PR #28 as c25bd11.
- [x] Verify installed revision, clean checkout, leases and services; reconcile staged isolated config with canonical generator {#deploy-preflight}
  by: codex
  tech: The isolated configuration matches generator output with host offload settings. Verified an idle maintenance boundary and a clean checkout at c25bd11.
- [x] Deploy approved revision at idle maintenance boundary with verified backups and rollback {#deploy-activate}
  by: codex
  tech: hos-install activated c25bd11 with a completed 38-entry rollback snapshot. Both host configuration files retained their checksums.
- [x] Verify runtime files, provider routing, templates, skills and host-specific permissions {#deploy-verify}
  by: codex
  tech: Compared runtime scripts and wrapper, confirmed template and skill inventory, ran hos doctor, and checked the idle gateway model route.

Use existing installers. Preserve ~/.config/hos/host.env, ~/.config/hos/opencode-v2/opencode/opencode.json customizations, cluster offload, approved repos and MCP integrations. Backup private data with permissions; do not overwrite active runtime. Reconcile additive template/skill installation with intentional updates to existing files. Host deployment has been reported for A workstream; independently verify the exact live revision and whether PR #27 is installed. No forced interruption.

## Live plan overview (P0) {#plan-ui}
needs: [foundation]
files: [PLAN.md, docs/AGENTS.md, templates/**]
- [x] Define canonical Agenttrail-compatible plan with stable IDs and dependencies {#plan-ui-file}
  tech: this PLAN.md.
- [x] Audit the installed Agenttrail mod and verify its existing layout integration {#plan-ui-install}
  by: codex
  tech: Shipped mod files match upstream 3785d4e; pinned Agenttrail 0.4.1. The existing main-blueprint layout references the mod and herdr-app check passed.
- [x] Demonstrate live plan updates, explicit worker assignments and repository selection {#plan-ui-live}
  by: codex
  tech: Loopback port 5331 serves this checkout. Agenttrail reports q8-config and plan-ui-local with their actual HOS worker names. The installed mod selected this repo over the original checkout in its focus resolver. Vision and telemetry updates appeared in the live plan feed.
- [ ] Verify OpenCode session attribution; reuse a minimal native event adapter only if existing log/file evidence is insufficient {#plan-ui-local}
  by: agenttrail-audit
  tech: The first read-only HOS assignment timed out. The Map resolves explicit by fields. Native OpenCode activity attribution remains open.

Agenttrail is read-only. Source: https://herdr.dev/mods/sodiumsun/agenttrail--herdr--agenttrail/ and https://github.com/sodiumsun/agenttrail. Inspect upstream recipe; do not blindly run init or add duplicate task tracking. Native Claude/Codex log adapters do not imply native OpenCode task attribution. Update this plan at assignment start, completion and blockers; only supervisor closes gates after independent evidence. Keep local event and transcript data private.

## Qwen4 Q8 migration (P0) {#q8}
needs: [deploy]
files: [scripts/gpu-server, scripts/hos, scripts/hos-gateway, config/host.env.example, config/opencode.json, tests/test_gpu_profiles.py, docs/GPU_PROFILES.md, docs/CONTEXT_BENCH.md, docs/bench/**]
- [x] Pin exact UD-Q8_K_XL shards and matching DFlash2 drafter; preserve Q4 fallback and check disk budget {#q8-weights}
  by: codex
  tech: Both shards and the drafter downloaded and matched upstream SHA-256. Weights 3260a77 and drafter 66d7eb4. Q4 shards remain local.
- [~] Make model identity, quantization, session count, reasoning default, sampling and cache namespace explicit in managed configuration {#q8-config}
  by: q8-profile-config
  tech: 84e18ca adds profile and slot validation, role reasoning defaults, admission estimates, and checkpoint isolation. Explicit sampling validation remains open.
- [x] Establish Q8 256K one-session admission and smoke; measure cold/warm memory and complete unload {#q8-smoke}
  by: codex
  tech: Managed Gufo 0.41.0 served two reasoning and tool-call fixtures. Ready 14.2 s, minimum available memory approximately 58.8 GiB, and 104.5 GiB after unload. Initial smoke used 182-token prompts.
- [ ] Compare Q4/Q8 and MTP/DFlash2 on matched HOS coding and review tasks; validate real thinking/tool calls {#q8-quality}
- [ ] Pin the matching BF16 vision projector and expose a managed vision toggle {#q8-vision-projector}
  tech: Verify mmproj-BF16.gguf against the pinned model revision and pass its validated path with --mmproj. Keep a text-only comparison arm and include projector memory in admission.
  from: roadmap
- [ ] Declare image input for the HOS OpenCode provider and verify image forwarding {#q8-vision-harness}
  tech: Verify the installed OpenCode schema and end-to-end Gufo request. Expose text and image input only when the backend has loaded the projector. Use the equivalent text/image model declaration for any Pi integration.
  from: roadmap
- [ ] Qualify Q8 visual tasks and enable vision by default after acceptance {#q8-vision-accept}
  tech: Use HOS-owned screenshots, known OCR text, diagrams, plots and multi-image fixtures. Measure correctness, image-processing latency, cold/warm memory and stability under mixed text/image load. Compare the 256K one-slot candidate and the 512K two-slot target against the text baseline.
  from: roadmap
- [ ] Promote Q8 as preferred GPU model after acceptance, retaining Q4 rollback {#q8-promote}

Vision is the preferred Q8 default after host qualification. Qwen4 on Gufo 0.41.0 accepts images and produces text. Keep role-specific reasoning in production. For the visual comparison use high effort and test Gufo's supported temperature 1.0, top_p 0.95 and top_k 20 settings. Image size, count and request limits, local image forwarding, and safe memory headroom need explicit coverage. Use HOS fixtures and leave reconstruction workloads outside this plan.

User direction: prioritize quality with Q8, 256K initial capacity, 512K production target, 1M optional. Gufo v0.41.0 remains the pinned starting runtime. Official install: gufo model install qwen4-35b-a3b-q8; use actual first shard and printed drafter path, verify all files and revisions. Use managed Podman GPU service (not a second unmanaged server), GUFO_MODEL_REL, GUFO_DRAFT_REL and GUFO_SPECULATIVE=dflash2. Inspect actual image help and GGUF metadata first. Add validated session-count setting (proposed HOS_GPU_SESSIONS, default 1 until admission tested); do not change provider identity/role permissions or NPU profiles accidentally.

Current server hardcodes --sessions 1 and --think off; align fallback/default with native --think auto or supported on/medium configuration after request-level tests. Preserve implementer/explorer/documenter medium, tester high, reviewer/triage xhigh, light-editor off (wire value none). Compare actual request fields, not TUI labels. Thinking sampling candidate: temperature 1, top_p .95, top_k 20, min_p 0, presence_penalty 0, repetition penalty 1. Non-thinking candidate: temperature .7, top_p .8, top_k 20, min_p 0, presence_penalty 1.5, repetition penalty 1. Map only supported Gufo/OpenCode fields; confirm outbound requests. Keep existing role output limits initially (8–32K), test larger budgets as independent changes rather than automatically allocating Qwen's maximum suggested outputs.

Gufo docs estimate Q8 disk ~63 GB, Q4 ~37 GB, not runtime residency. FP16 main-attention K/V calculation ~20 KiB/token (10 layers, 2 KV heads, head dim 256); excludes sparse indexer, recurrent states, draft, allocator and cache overhead. Never use Q4 footprint estimates as Q8 proof. Measure actual unified memory, GTT/VRAM, process RSS/PSS, MemAvailable, allocated sessions, RAM cache and NPU coexistence. Maintain >=16 GiB configured free-memory floor and conservative measured safety margin. Profile-specific admission must account for model, context, session count, drafter, RAM cache and pending reservations; refuse invalid/unknown settings. Namespace checkpoints by verified weight/drafter identity, runtime, context and incompatible settings; no reuse across Q4/Q8 or incompatible model changes.

Compare Q4 vs Q8 at same context, reasoning, sampling, task/starting revision, seed and speculation where possible; use Q4-MTP baseline, Q4-DFlash2, Q8-MTP and Q8-DFlash2 at matched 128K/256K settings. Use a minimum 12 representative paired HOS tasks spanning implementation, review, investigation and supervision; counterbalance and repeat stochastic/timing-sensitive cases. Independent acceptance tests, planted defects, false positives, hallucinations, unnecessary denials, retries and supervisor interventions. Quality gain is a hypothesis; prefer Q8 if equal or better verified correctness and acceptable time per accepted task. Document tradeoffs; do not trade safety or correctness for speed. Upstream code benchmarks use greedy decoding without thinking and do not establish agent-loop quality.

Sources: https://gufo.blog/docs/0.41.0/models/qwen4-35b-a3b ; https://gufo.blog/docs/0.41.0/cli ; https://github.com/gufo-org/gufo/blob/main/docs/internal/models/qwen4-35b-a3b/BENCHMARKS.md ; https://huggingface.co/Qwen/Qwen4-35B-A3B .

## Stall watchdog and recovery (P0) {#watchdog}
needs: [foundation]
links: [q8, sharing]
files: [scripts/hos-gateway, scripts/hos, tests/**, docs/bench/**, docs/VALIDATION.md]
- [~] Implement meaningful-progress watchdog (first token, no-generation-progress, total deadline), excluding keepalives {#watchdog-impl}
  by: gateway-watchdog
- [ ] Test long prefill, reasoning/tool streaming, stalls, bounded cancel, shared-user protection and reservation interactions {#watchdog-tests}
- [ ] Investigate historical Q4 512K stall; isolate cache and speculation; prepare upstream report if reproducible {#watchdog-root}
- [ ] Validate recoverable native session/assignment failures on host {#watchdog-live}
- [x] Report the cache hits Gufo actually emits in chat completion timings {#watchdog-cache-telemetry}
  by: codex
  tech: Gateway parser tested with separate SSE usage and timings frames, real zero hits, and invalid or missing values. The NPU assignment was cancelled to release the lane for the smoke.

Do offline work in parallel with deployment/model download. Existing 512K Q4 MTP + RAM12/disk64 incident: no tokens >12 minutes with keepalives after checkpoint publication. Do not automatically replay tool side effects or restart a shared server with live users. Use configurable bounds calibrated against genuine cold-prefill latency. Recovery must preserve partial edits and report uncertainty; no endless retries. Prior 128K vs 512K task comparison 337 vs 514 s at ~25–35K actual working context; not proof that allocated context alone caused slowdown.

## Shared accelerators and resource arbitration (P0) {#sharing}
needs: [deploy]
links: [q8, watchdog]
files: [scripts/hos, scripts/hos-gateway, tests/**, docs/RESOURCES.md]
- [ ] Validate Q4 supervisor + worker baseline on hardened shared path {#sharing-baseline}
- [ ] Close aggregate admission/registration races and validate malformed/missing status as unknown {#sharing-races}
- [ ] Test serialized requests, independent sessions, cancel, owner exit/crash and recovery {#sharing-lifecycle}
- [ ] Verify GPU-only and exclusive GPU/NPU reservations, drain, unknown-state refusal and stale registry recovery {#sharing-reserve}
- [ ] Validate Q8 two-session capacity and memory floor; queue excess clients {#sharing-q8}

Keep --share/HOS_SHARE. Do not confuse multiple conversational clients with simultaneous decoding slots. Use existing gateway and leases, not a second scheduler. Serialize admission check + reservation/registration; account for reserved yet not materialized KV memory without double charging resident memory. Test compatible model/context identity, owner lifecycle, preemption races, session isolation and bounded 503/retry. Shared workers cannot take a reserved accelerator. Harmless HOS fixtures only.

## Long-context production profile (P1) {#context}
needs: [q8, watchdog, sharing]
files: [scripts/hos, scripts/gpu-server, scripts/hos-gateway, docs/CONTEXT_BENCH.md, docs/bench/**]
- [x] Preserve previous Q4 128K/512K retrieval, cache and agent-loop evidence {#context-q4}
  tech: docs/CONTEXT_BENCH.md, docs/VALIDATION.md, docs/bench/.
- [ ] Validate Q8 256K at useful occupancy with one and then two slots {#context-256}
- [ ] Validate Q8 512K with real >100K working contexts, retrieval near usable limit and compaction retention {#context-512}
- [ ] Validate warm and post-restart prefix caching; capture timings.cache_n where actually available {#context-cache}
- [ ] Promote 512K default only after stable agent-loop, watchdog and memory gates; otherwise retain highest safe profile {#context-default}
- [ ] Evaluate 1M optional profile after core acceptance, only with adequate memory {#context-1m}

256K initial, 512K target, Q4/128K rollback. Proposed soft working target 128–256K, review at 256K, compaction near 384K, hard ceiling near 448K for 512K with 64K reserved generation. Derive actual thresholds from supported OpenCode V2 limits and measured role output budgets; do not invent schema fields. Test retained task/revision/constraints and avoided repeated searches. Compare prefill, TTFT, decode, total wall time, cache hit tokens, memory, compaction loss and large tool output. 64 GiB private disk-cache candidate only after disabled-cache baseline and recovery tests.

## Heterogeneous inference and native Herdr lifecycle (P1) {#native}
needs: [deploy, sharing]
files: [scripts/hos, scripts/hos-mcp, scripts/hos-acp, scripts/hos-mirror, herdr/**, docs/AGENTS.md]
- [x] Preserve earlier four-profile NPU smoke and partial native delegation evidence {#native-earlier}
  tech: docs/VALIDATION.md and docs/AGENTS.md.
- [ ] Complete representative NPU light/balanced/fast/quality tasks, cache and continuation checks {#native-npu}
- [ ] Validate GPU+NPU concurrent operation, memory admission and exclusive reservation {#native-hybrid}
- [ ] Demonstrate Claude, Codex and local supervisors delegating native GPU/NPU workers {#native-delegation}
- [ ] Demonstrate attach, steer, cancel, durable report, session recovery and parent disappearance {#native-recovery}

Use exact pinned worktrees/HEAD and scoped assignments. Do not use hc send for TUI slash commands. Preserve one interactive native session per logical agent. No cloud model fallback.

## Persistent shared context (P1) {#memory}
kind: knowledge
needs: [deploy]
links: [handover, native]
files: [context/**, scripts/hos-context, scripts/hos-context-eval, docs/CONTEXT.md, docs/CONTEXT_EVAL.md, docs/CONTEXT_HANDOVER.md]
- [ ] Pin reviewed Memex; prove exact transcript search and usage accounting {#memory-memex}
- [ ] Validate Claude-Mem local-only observer, NPU routing, isolation, pause and resource preemption before enabling {#memory-distill}
- [ ] Validate Graft scoped read-only MCP, current-revision retrieval and project isolation {#memory-graft}
- [ ] Evaluate RTK and optional context tools incrementally; adopt only measured useful additions {#memory-reduce}
- [ ] Complete M1–M5, H1/H2, G1/O1, P1/R1, U1 fixture gates in docs/CONTEXT_EVAL.md {#memory-gates}
- [ ] Run >=20 paired real HOS tasks; report accepted-task token savings, recall quality, time and manual handover {#memory-eval}

No private transcript uploads, cloud sync, unrelated project indexing or unrestricted worker MCP. Actual separate sessions and exact provenance; current source wins over stale memory. Target ~20% fewer cloud tokens per accepted task without loss of correctness; not a claimed result. Keep observer disabled until local-only and preemption tests pass.

## F4 automatic local supervisor activation (P1) {#activation}
needs: [foundation, sharing]
files: [scripts/hos-supervisor, scripts/hos-quota-hook, scripts/hos-mcp, scripts/hos, config/**, herdr/**, docs/FAILOVER.md]
- [ ] Integrate actual Claude quota hooks and Codex rate-limit feed; reject malformed recovery and expose failed hook writes {#activation-signals}
- [ ] Add canonical local supervisor role, scoped delegation, XHigh GPU, initial 300 steps subject to task tests {#activation-role}
- [ ] Implement deterministic opt-in controller for logical project identity, generation-safe activation, compatible backend selection and launch rollback {#activation-controller}
- [ ] Simulate quota exhaustion, busy/blocked lanes, duplicate signals and native supervisor visibility {#activation-test}

Use current F1–F3 store and Herdr lifecycle. No repeated upstream search for complete alternative; prior research found none adequate. Select validated GPU Q8 or suitable NPU, queue if unavailable; preserve shared execution. Offline design may proceed before hardware gates. No unsafe permission expansion or automatic unapproved actions.

## F5 durable handover (P1) {#handover}
needs: [activation]
links: [memory]
files: [scripts/hos-supervisor, scripts/hos-mcp, docs/FAILOVER.md, docs/CONTEXT_HANDOVER.md]
- [ ] Persist approved plan, repo/revision, assignments, sessions, pending decisions, acceptance criteria and exact evidence {#handover-state}
- [ ] Retrieve bounded verified context through native transcripts and optional memory; test absent/stale/conflicting memory {#handover-context}
- [ ] Demonstrate local takeover continuing approved work without manually pasted transcript {#handover-test}

Authoritative deterministic state must work without optional memory. Do not invent completion or repeat acknowledged work.

## F6 controlled cloud handback (P1) {#handback}
needs: [handover]
files: [scripts/hos-supervisor, scripts/hos-mcp, scripts/hos-quota-hook, docs/FAILOVER.md]
- [ ] Validate credible recovery and stop new local delegation during handback {#handback-recovery}
- [ ] Checkpoint decisions and pending workers; claim new generation only after approved transfer {#handback-transfer}
- [ ] Test cloud auto-resume, stale actions, repeat exhaustion and explicit handback; automate only after acceptance {#handback-test}

## F7 fencing and restart recovery (P1) {#recovery}
needs: [handback]
files: [scripts/hos-supervisor, scripts/hos-mcp, scripts/hos-quota-hook, tests/**, docs/FAILOVER.md]
- [ ] Address check-then-act race with transactional reservation/idempotency and reconcile external effects {#recovery-fence}
- [ ] Fix dedupe key collision and stable report identity; preserve schema migration and old history {#recovery-dedupe}
- [ ] Test crashes at each transition, duplicate/lost notification, ack-before-action, DB failure/contention, restart and malformed signal {#recovery-inject}
- [ ] Verify no lost durable reports or duplicate committed dispatch; document direct native/CLI actions outside managed fencing {#recovery-accept}

At-least-once messaging with idempotent effects; do not promise exactly-once external actions without proof. Review F3 Stop/SessionStart recovery evidence and Codex manually-fed parser limitations before automatic transfer.

## F8 local-first supervision (P2) {#local-first}
needs: [recovery, memory]
files: [scripts/hos-supervisor, scripts/hos-mcp, config/**, docs/SUPERVISION.md]
- [ ] Add explicit cloud-only, auto-failover, local-first and local-only policies with enforced authority boundaries {#local-first-policy}
- [ ] Compare matched cloud-first/local-first HOS work; escalate difficult decisions without abandoning local continuity {#local-first-eval}

## Production acceptance (P2) {#acceptance}
needs: [context, native, memory, recovery, local-first, plan-ui]
files: [docs/VALIDATION.md, docs/bench/**, PLAN.md]
- [ ] Demonstrate end-to-end delegation, durable reports, simulated quota exhaustion, local takeover, reservation, stall recovery, cloud handback and restart {#acceptance-e2e}
- [ ] Publish verified settings, rollback, CI, measured productivity and remaining limitations {#acceptance-report}

1M is optional and not a production blocker. Use focused PRs and independent reviews. No scientific workloads. Protect unrelated live jobs. Measure first-attempt acceptance, review precision, wall time, generated/reasoning tokens, cache reuse, tool calls, denials, interventions and cloud usage where observable. Missing metric is unknown, not zero.

## decisions
- 2026-12-11: Consolidated PRs #27 and #28 in the isolated production checkout. This checkout carries the canonical plan. The existing main checkout has a locally drafted plan and validation notes.
- 2026-12-11: User prefers Qwen4 UD-Q8_K_XL; target DFlash2, 256K initial, 512K after quality/memory/stability gates. Preserve Q4 fallback; do not carry over Q4 estimates as Q8 measurements.
- 2026-12-11: Shared GPU execution is mandatory; one loaded server with capacity-based admission, including serialized service when needed.
- 2026-12-11: Agenttrail reads this plan; no competing task tracker. Update task states with evidence, actual agent names and revision references.
- 2026-12-11: HOS only. Offline development can run in parallel with host tests, but deployment and GPU profile changes require idle maintenance boundaries.
- 2026-12-11: User removed Blueprint from the workstation layout. Agenttrail Map remains the graphical roadmap view, and Usage remains available.
