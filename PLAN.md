# HOS — Delivery roadmap

HOS only. No SceneWeave work. Follow [AGENTS.md](AGENTS.md): deliver the smallest useful working path, then improve demonstrated bottlenecks. Herdr-core remains the orchestration foundation; reuse existing HOS, native sessions and context tools.

**2026-12-14 delivery reset.** This is the live task register for Agenttrail, not a test log. All existing task IDs, states and assignments are retained. The [complete prior plan and evidence snapshot](https://github.com/bjoernellens1/herdr-opencode-supervised/blob/de968506682989c6b07ee49a27dd767cfb2677fc/PLAN.md) preserves historical acceptance criteria, trials and decisions; [VALIDATION.md](docs/VALIDATION.md), the specialist docs and benchmark reports retain evidence. Do not rerun an already accepted qualification unless a relevant dependency, behavior, defect or deployment claim requires it. A completed checkbox is scoped evidence, not a guarantee of every variant.

**Current defaults:** installed baseline is Pi-only with Q4/MTP, 128K, one GPU slot, as recorded in VALIDATION.md; verify actual host state before deployment. Q8/MTP 256K is opt-in. The 48-trial finalist campaign does not justify replacing the standard Q4 model. 512K is a one-slot experimental profile, not a daily-use target; two-slot 512K and 1M are retired. Cloud agents own current HOS development and verification; local model runs remain benchmark/qualification subjects until the operator changes that policy.

**Finish in this order, without opening new qualification programs:**

1. **Daily Strix workflow:** one real bounded native Pi job, scoped acceptance, report, continuation and cleanup on the installed runtime. Batch the remaining related defects into one milestone PR. Ship verified paths; keep unqualified automatic transitions opt-in.
2. **Useful context and explicit handback:** reuse existing captures; finish only missing user-visible behaviors and honest reporting. Do not force natural quota exhaustion or repeat full model/fixture campaigns.
3. **Mac + remote workers:** finish the active native Qwen4 oQ2.5h/DFlash2 trial, keep the verified 8K Qwen4 GGUF fallback, and complete one real remote HOS job. Qualify the on-demand secondary observer and verify persistent ANE coexistence separately.
4. **Remaining qualification:** track the open hardware, quota and authority gates against their existing acceptance criteria. Release independently verified workflows as they become ready.

Status: [x] evidenced, [~] in progress, [!] blocked, [ ] outstanding. Update an actual `by:` assignment and one short `tech:` evidence/next-step note; link the detailed report rather than copying it. No duplicate progress logs.

## Integrated foundation {#foundation}
files: [scripts/hos, scripts/hos-mcp, scripts/hos-supervisor, scripts/hos-quota-hook, scripts/hos-gateway, config/**]
Reference: [evidence and runtime notes](docs/VALIDATION.md).
- [x] Merge native context infrastructure, GPU autonomy and F1–F3 ownership/quota foundations {#foundation-merge}
- [x] Validate scoped PR retrieval, role reasoning requests and Q4 implementer/reviewer basics {#foundation-workers}
- [x] Retain shared accelerator execution and harden unknown-state experiment draining offline {#foundation-sharing}

## Deployment and installer closure (P0) {#deploy}
needs: [foundation]
files: [scripts/install.sh, scripts/hos-install, scripts/opencode-wrapper.sh, herdr/templates/**, claude/**, codex/**, docs/SETUP.md]
Reference: [evidence and runtime notes](docs/SETUP.md).
- [x] Review and consolidate PR #27 installer inventory improvements {#deploy-pr27}
  by: codex
- [x] Verify installed revision, clean checkout, leases and services; reconcile staged isolated config with canonical generator {#deploy-preflight}
  by: codex
- [x] Deploy approved revision at idle maintenance boundary with verified backups and rollback {#deploy-activate}
  by: codex
- [x] Verify runtime files, provider routing, templates, skills and host-specific permissions {#deploy-verify}
  by: codex
  tech: The installed 4d13b6f runtime matched all 36 scripts and both Pi extensions, preserved both configuration digests and passed gateway restart, idle lease and doctor checks. See docs/VALIDATION.md.
- [x] Parallelize the offline CI gate and reuse matching CI for activation {#deploy-fast-validation}
  by: codex
  tech: Four shards match all 1,589 serially discovered tests. The installer verifies exact main-push evidence or runs the local suite. See SETUP.md.

## Live plan overview (P0) {#plan-ui}
needs: [foundation]
files: [PLAN.md, docs/AGENTS.md, docs/AGENTTRAIL_ATTRIBUTION.md, docs/AGENTTRAIL_NATIVE_ATTRIBUTION.md, scripts/hos-plan-attribution, templates/**]
Reference: [evidence and runtime notes](docs/AGENTTRAIL_ATTRIBUTION.md).
- [x] Define canonical Agenttrail-compatible plan with stable IDs and dependencies {#plan-ui-file}
- [x] Audit the installed Agenttrail mod and verify its existing layout integration {#plan-ui-install}
  by: codex
- [x] Demonstrate live plan updates, explicit worker assignments and repository selection {#plan-ui-live}
  by: codex
- [x] Verify OpenCode session attribution; reuse a minimal native event adapter only if existing log/file evidence is insufficient {#plan-ui-local}
  by: cloud-failover-signals

## Qwen4 Q8 migration (P0) {#q8}
needs: [deploy]
files: [scripts/gpu-server, scripts/hos, scripts/hos-gateway, config/host.env.example, config/opencode.json, tests/test_gpu_profiles.py, docs/GPU_PROFILES.md, docs/CONTEXT_BENCH.md, docs/bench/**]
Reference: [evidence and runtime notes](docs/bench/Q8_TASKS.md).
- [x] Pin exact UD-Q8_K_XL shards and matching DFlash2 drafter; preserve Q4 fallback and check disk budget {#q8-weights}
  by: codex
- [x] Configure managed model identity, slot count, reasoning defaults and cache namespaces {#q8-config}
  by: q8-profile-config
- [x] Establish Q8 256K one-session admission and smoke; measure cold/warm memory and complete unload {#q8-smoke}
  by: codex
- [x] Compare Q4/Q8 and MTP/DFlash2 on matched HOS coding and review tasks {#q8-quality}
  by: codex
- [x] Pin the matching BF16 vision projector and expose a managed vision toggle {#q8-vision-projector}
  by: cloud-vision
  from: roadmap
- [x] Declare image input for the HOS OpenCode provider and verify image forwarding {#q8-vision-harness}
  by: cloud-vision
  from: roadmap
- [x] Qualify Q8 visual tasks and enable vision by default after acceptance {#q8-vision-accept}
  by: cloud-vision
  from: roadmap
- [x] Decide the standard GPU model from matched HOS results and retain the Q8 option {#q8-promote}
  by: codex

## Stall watchdog and recovery (P0) {#watchdog}
needs: [foundation]
links: [q8, sharing]
files: [scripts/gpu-server, scripts/hos-gateway, scripts/hos, scripts/hos-dash, tests/**, docs/bench/**, docs/VALIDATION.md]
Reference: [evidence and runtime notes](docs/bench/GUFO_STALL_REPLAY.md).
- [~] Qualify native GPU watchdog and device-loss recovery {#watchdog-native}
  by: codex
  tech: The native 300 s watchdog and cache-free typed recovery passed. HOS now holds the lane and fences requests while cleanup is unverified. Deferred: cached typed recovery needs a candidate with a relevant runtime fix. A PCI reset needs a separate desktop maintenance window. See docs/bench/GUFO_STALL_REPLAY.md.
- [x] Implement GPU gateway request deadlines and meaningful-progress detection {#watchdog-impl}
  by: gateway-watchdog
- [x] Test long prefill, reasoning/tool streaming, stalls, bounded cancel, shared-user protection and reservation interactions {#watchdog-tests}
  by: cloud-sharing
- [x] Replay the historical Q4 512K stall shape; run cache and speculation controls if it recurs {#watchdog-root}
  by: cloud-failover-signals
- [x] Validate recoverable native session/assignment failures on host {#watchdog-live}
  by: cloud-failover-signals
- [x] Report the cache hits Gufo actually emits in chat completion timings {#watchdog-cache-telemetry}
  by: codex
- [x] Surface allowlisted native Gufo readiness, slot and performance metrics through existing HOS status/dashboard interfaces {#watchdog-metrics}
  by: cloud-vision

## Shared accelerators and resource arbitration (P0) {#sharing}
needs: [deploy]
links: [q8, watchdog]
files: [scripts/hos, scripts/hos-gateway, tests/**, docs/RESOURCES.md]
Reference: [evidence and runtime notes](docs/RESOURCES.md).
- [x] Validate Q4 supervisor + worker baseline on hardened shared path {#sharing-baseline}
  by: codex
- [x] Close aggregate admission/registration races and validate malformed/missing status as unknown {#sharing-races}
  by: cloud-sharing
- [x] Test serialized requests, independent sessions, cancel, owner exit/crash and recovery {#sharing-lifecycle}
  by: cloud-sharing
- [x] Verify GPU-only and exclusive GPU/NPU reservations, drain, unknown-state refusal and stale registry recovery {#sharing-reserve}
  by: cloud-failover-signals
- [x] Validate Q8 two-session capacity and memory floor; queue excess clients {#sharing-q8}
  by: codex

## Prefix caching and long-context profiles {#context}
needs: [q8, watchdog, sharing]
files: [scripts/hos, scripts/gpu-server, scripts/hos-gateway, docs/CONTEXT_BENCH.md, docs/bench/**]
Reference: [evidence and runtime notes](docs/CONTEXT_BENCH.md).
- [x] Preserve previous Q4 128K/512K retrieval, cache and agent-loop evidence {#context-q4}
- [x] Validate Q8 256K at useful occupancy with one and two slots {#context-256}
  by: codex
- [x] Validate Q8 512K with real >100K working contexts, retrieval near usable limit and compaction retention {#context-512}
  by: codex
- [x] Verify fixed RAM prefix reuse and post-restart SSD recovery on a controlled fixture (P0) {#context-cache}
  by: codex
- [x] Qualify stable session prefixes and cache-aware context management (P0) {#context-prefix}
  by: cloud-vision
- [x] Compare fixed RAM caching with Gufo dynamic reserve and assess a larger SSD budget (P1) {#context-cache-budget}
  by: cloud-vision
- [x] Verify native token counting for context admission (P1) {#context-token-count}
  by: cloud-failover-signals
- [x] Retain the proven production context profile and keep one-slot 512K experimental {#context-default}
  by: cloud-vision

## Structured reasoning and tool reliability (P1) {#structured}
needs: [foundation, q8]
links: [activation, handover, watchdog]
files: [scripts/hos, scripts/hos-gateway, scripts/hos-mcp, scripts/gen-opencode-config.py, tests/**, docs/GPU_PROFILES.md]
Reference: [evidence and runtime notes](docs/bench/GUFO_STRUCTURED_PROPOSALS.md).
- [x] Evaluate optional per-request reasoning budgets without lowering established role effort {#structured-budget}
  by: cloud-failover-signals
- [x] Qualify native constrained function arguments and JSON Schema outputs in actual HOS workflows {#structured-tools}
  by: cloud-failover-signals
- [x] Validate request/response sizes, progress and unsupported-field behavior {#structured-limits}
  by: cloud-failover-signals

## Heterogeneous inference and native Herdr lifecycle (P1) {#native}
needs: [deploy, sharing]
files: [scripts/hos, scripts/hos-mcp, scripts/hos-acp, scripts/hos-mirror, herdr/**, docs/AGENTS.md]
Reference: [evidence and runtime notes](docs/bench/PI_OPENCODE.md).
- [x] Preserve earlier four-profile NPU smoke and partial native delegation evidence {#native-earlier}
- [x] Complete representative NPU light/balanced/fast/quality tasks, cache and continuation checks {#native-npu}
  by: codex
- [x] Validate GPU+NPU concurrent operation, memory admission and exclusive reservation {#native-hybrid}
  by: codex
- [x] Verify managed Pi work and worker-originated reporting on installed Strix {#native-delegation}
  by: codex
  tech: The installed Q4/MTP worker completed a source review. The resumed native Codex session acknowledged the exact worker report once, and the original gateway unloaded and released its lease. See docs/VALIDATION.md.
- [x] Demonstrate attach, steer, cancel, durable report, session recovery and parent disappearance {#native-recovery}
  by: cloud-sharing
- [x] Qualify Pi as the main managed HOS harness {#native-pi}
  by: codex
- [x] Qualify and activate Pi for eligible standalone Q4/MTP workers {#pi-standalone-default}
  by: codex

## Persistent shared context (P1) {#memory}
kind: knowledge
needs: [deploy]
links: [handover, native]
files: [context/**, scripts/hos-context, scripts/hos-context-eval, docs/CONTEXT.md, docs/CONTEXT_EVAL.md, docs/CONTEXT_HANDOVER.md]
Reference: [evidence and runtime notes](docs/CONTEXT_EVAL.md).
- [x] Pin reviewed Memex; prove exact transcript search and usage accounting {#memory-memex}
  by: cloud-vision
- [x] Validate Claude-Mem local-only observer, NPU routing, isolation, pause and resource preemption before enabling {#memory-distill}
  by: cloud-failover-signals
- [x] Validate scoped Graft MCP, source freshness and project isolation on a synthetic fixture {#memory-graft}
  by: codex
- [x] Evaluate RTK and optional context tools incrementally; adopt only measured useful additions {#memory-reduce}
  by: codex
- [x] Complete M1–M5, H1/H2, G1/O1, P1/R1, U1 fixture gates in docs/CONTEXT_EVAL.md {#memory-gates}
  by: cloud-failover-signals
- [x] Record paired HOS results and decide whether to enable shared retrieval by default {#memory-eval}
  by: codex
  tech: The native 20-pair Pi comparison accepted 14 baseline and 12 retrieval tasks. Keep retrieval opt-in. The authenticated campaign stopped after importing 34 of 40 slots, with no aggregate claim. See docs/CONTEXT_EVAL.md.

## F4 automatic local supervisor activation (P1) {#activation}
needs: [foundation, sharing]
files: [scripts/hos-supervisor, scripts/hos-activate, scripts/hos-quota-hook, scripts/hos-mcp, scripts/hos, config/**, herdr/**, docs/FAILOVER.md]
Reference: [evidence and runtime notes](docs/FAILOVER.md).
- [x] Integrate actual Claude quota hooks and Codex rate-limit feed; reject malformed recovery and expose failed hook writes {#activation-signals}
  by: cloud-failover-signals
- [x] Add canonical local supervisor role, scoped delegation, XHigh GPU, initial 300 steps subject to task tests {#activation-role}
  by: cloud-sharing
- [x] Implement deterministic opt-in controller for logical project identity, generation-safe activation, compatible backend selection and launch rollback {#activation-controller}
  by: cloud-failover-signals
- [x] Simulate quota exhaustion, busy/blocked lanes, duplicate signals and native supervisor visibility {#activation-test}
  by: cloud-sharing

## F5 durable handover (P1) {#handover}
needs: [activation]
links: [memory]
files: [scripts/hos-supervisor, scripts/hos-mcp, scripts/hos-handover-capture, scripts/hos-cloud-session-hook, docs/FAILOVER.md, docs/CONTEXT_HANDOVER.md]
Reference: [evidence and runtime notes](docs/CONTEXT_HANDOVER.md).
- [x] Persist approved plan, repo/revision, assignments, sessions, pending decisions, acceptance criteria and exact evidence {#handover-state}
  by: cloud-failover-signals
- [x] Retrieve bounded verified context through native transcripts and optional memory; test absent/stale/conflicting memory {#handover-context}
  by: cloud-failover-signals
- [x] Demonstrate local takeover continuing approved work without manually pasted transcript {#handover-test}
  by: cloud-vision

## F6 controlled cloud handback (P1) {#handback}
needs: [handover]
files: [scripts/hos-supervisor, scripts/hos-mcp, scripts/hos-quota-hook, scripts/hos-cloud-resume, docs/FAILOVER.md]
Reference: [evidence and runtime notes](docs/FAILOVER.md).
- [x] Validate credible recovery and stop new local delegation during handback {#handback-recovery}
  by: cloud-sharing
- [x] Checkpoint decisions and pending workers; claim new generation only after approved transfer {#handback-transfer}
  by: cloud-sharing
- [x] Qualify operator-approved handback to the original cloud session {#handback-test}
  by: codex
  tech: Authenticated native Codex resumed the original thread and acknowledged a real worker report in a private ledger. Natural quota transitions and automatic resume remain deferred. See docs/FAILOVER.md.

## F7 fencing and restart recovery (P1) {#recovery}
needs: [handback]
files: [scripts/hos-supervisor, scripts/hos-mcp, scripts/hos-quota-hook, tests/**, docs/FAILOVER.md]
Reference: [evidence and runtime notes](docs/FAILOVER.md).
- [x] Address check-then-act race with transactional reservation/idempotency and reconcile external effects {#recovery-fence}
  by: cloud-vision
- [x] Fix dedupe key collision and stable report identity; preserve schema migration and old history {#recovery-dedupe}
  by: cloud-sharing
- [x] Test crashes at each transition, duplicate/lost notification, ack-before-action, DB failure/contention, restart and malformed signal {#recovery-inject}
  by: cloud-sharing
- [x] Verify recovery of a representative interrupted managed Pi action {#recovery-accept}
  by: codex
  tech: Native Pi, Herdr and SQLite preserved the exact transcript after a committed reply was lost. Replay acknowledged one report and released its registration and worktree lock. Direct unmanaged actions are outside the controller fence. See docs/VALIDATION.md.

## F8 local-first supervision (P2) {#local-first}
needs: [recovery, memory]
files: [scripts/hos-supervisor, scripts/hos-activate, scripts/hos-mcp, config/**, docs/SUPERVISION.md]
Reference: [evidence and runtime notes](docs/bench/HOS_LOCAL_FIRST_PILOT.md).
- [x] Add explicit cloud-only, auto-failover, local-first and local-only policies with enforced authority boundaries {#local-first-policy}
  by: cloud-vision
- [x] Compare cloud-first and local-first supervision on the frozen HOS pilot {#local-first-eval}
  by: codex
  tech: S3 preserved native local-first custody through authenticated Codex acknowledgment. Blind grading passed cloud-first and found incomplete local-first admission reasoning. Strict Pi E1 also failed its tool rule. Keep cloud-first as the default. See docs/bench/HOS_LOCAL_FIRST_PILOT.md.

## MacBook heterogeneous execution node (P1, independent qualification) {#mac-node}
needs: [foundation]
links: [native, sharing, memory, remote-herdr]
files: [PLAN.md, docs/SETUP.md, docs/RESOURCES.md, docs/VALIDATION.md, docs/bench/**, scripts/**, config/**]
Reference: [evidence and runtime notes](docs/bench/MAC_INVENTORY.md).
- [x] Inventory MacBook hardware, macOS, Herdr/OpenCode and pinned runtime/model compatibility {#mac-inventory}
  by: codex
- [x] Qualify the Mac GPU profile for bounded Pi coding {#mac-gpu}
  by: codex
  tech: The 8K Qwen4 GGUF/DFlash2 profile passed stock Pi tasks and a real regression edit. Preserve the Qwen3.8 Distill baseline. Native oQ2.5h stays experimental after both stock Pi tasks hit the output limit. See docs/bench/MAC_INVENTORY.md.
- [x] Test Qwen4-35B-A3B first as the next Mac GPU candidate {#mac-gpu-alternatives}
- [x] Qualify guarded, on-demand Core ML execution with verified ANE participation {#mac-ane-runtime}
  by: codex
  tech: The pinned Gemma runner captured native ANE calls during decode. Existing Qwen3.5 0.8B evidence supports bounded diagnostics under the native guard. Persistent residency and autonomous decisions remain out of the verified scope. See docs/bench/MAC_INVENTORY.md.
- [x] Compare ANE model quality and decide whether to promote an observer {#mac-ane-compare}
  by: codex
  tech: The blinded Qwen3.5 comparison accepted 3/12 at 0.8B and 1/12 at 2B. Both missed warning-pressure escalation. Keep autonomous observation disabled. See docs/bench/MAC_INVENTORY.md.
- [~] Qualify compiled ANE context and concurrent oMLX residency {#mac-ane-coexist}
  by: codex
  tech: The pressure guard refused coexistence on the 24 GiB Mac. Keep Core ML sequential with oMLX. Deferred: full compiled occupancy and persistent concurrency remain unqualified. See docs/bench/MAC_INVENTORY.md.
- [x] Verify the bounded Mac profile and native Herdr lifecycle {#mac-integrate}
  by: codex
  tech: The private native route started the pinned 8K listener, completed a Pi task, stopped its child and verified both leases and image mount were released. See docs/bench/MAC_INVENTORY.md.
- [x] Complete a bounded Mac Pi coding task with a durable report {#mac-accept}
  by: codex
  tech: A managed Pi edit passed five parser assertions. After reconnect, one original worker callback produced one acknowledged report. The optional continuous observer remains disabled. See docs/bench/MAC_INVENTORY.md.

## Distributed native Herdr communication (P1, independent qualification) {#remote-herdr}
needs: [foundation]
links: [native, mac-node, activation, recovery, plan-ui]
files: [PLAN.md, docs/AGENTS.md, docs/FAILOVER.md, scripts/hos, scripts/hos-mcp, scripts/hos-supervisor, herdr/**, tests/**]
Reference: [evidence and runtime notes](docs/bench/HERDR_PRIVATE_ROUTING.md).
- [x] Verify native cross-machine communication between authorized Herdr cores {#remote-messaging}
  by: codex
- [x] Verify revision-pinned Mac worker dispatch and acknowledgment {#remote-delegation}
  by: codex
  tech: An approved private Strix-to-Mac Herdr route dispatched one stock Pi worker at a pinned revision and committed its original report after reconnect. The persistent Strix app still needs an enrolled peer for that use. See docs/bench/MAC_INVENTORY.md.
- [~] Transfer the approved Git snapshot before a remote worker starts {#remote-source-transfer}
  by: codex
  tech: The remote dispatcher can stage a clean committed snapshot, verify the linked checkout and check for pytest. Verified with Git and a controlled Herdr dispatch. OpenMBot's managed MacBook launch remains to be verified.
- [~] Qualify cross-machine authority and failure handling before distributed automatic supervision {#remote-authority}
  by: cloud-sharing
  tech: The native two-host partition run fenced the old holder and acknowledged one report through a single authoritative ledger. Deferred: distributed automatic takeover needs successor-controller ownership and reconnection evidence. See docs/bench/HERDR_PRIVATE_ROUTING.md.
- [x] Surface verified remote host, worker and resource state in existing HOS/Agenttrail overview {#remote-overview}
  by: cloud-sharing

## Optional protocol and semantic retrieval experiments (P2) {#optional-runtime}
needs: [native, memory]
files: [scripts/hos-gateway, scripts/hos-context, context/**, docs/CONTEXT_EVAL.md]
Reference: [evidence and runtime notes](docs/CONTEXT_EVAL.md).
- [x] Evaluate local native API compatibility only for a concrete missing workflow {#optional-api}
  by: cloud-sharing
- [x] Evaluate local embeddings/reranking only if exact retrieval and graph/lexical search leave a measured gap {#optional-retrieval}
  by: cloud-sharing

## Production acceptance (P2) {#acceptance}
needs: [context, native, memory, recovery, local-first, plan-ui, structured]
files: [docs/VALIDATION.md, docs/bench/**, PLAN.md]
Reference: [evidence and runtime notes](docs/VALIDATION.md).
- [x] Verify the installed HOS workflow with a worker-originated report {#acceptance-e2e}
  by: codex
  tech: Released managed Strix Pi reporting, bounded Mac Pi, interrupted-action recovery, and explicit handback. The physical Strix run verified one request, one report acknowledgment, and normal unload. Optional automatic paths retain their own gates. See docs/VALIDATION.md.
- [x] Publish verified settings, rollback, CI, measured productivity and remaining limitations {#acceptance-report}
  by: codex

## decisions
- 2026-12-14: Resume private Mac hardware tests with oMLX as the GPU runtime under qualification. Keep Qwen3.8 as the measured baseline and Qwen4 as the candidate. The short matched Qwen4 oMLX test measured faster MTP decode on both prompts. Mac deployment and persistent observation still require their acceptance evidence.
- 2026-12-12: Keep 512K qualification to one inference slot and run concurrency qualification at 256K. Retire future two-slot 512K and 1M qualification. Retain the completed pilot results as historical evidence.
- 2026-12-11: Consolidated PRs #27 and #28 in the isolated production checkout. This checkout carries the canonical plan. The existing main checkout has a locally drafted plan and validation notes.
- 2026-12-11: User prefers Qwen4 UD-Q8_K_XL; target DFlash2, 256K initial, 512K after quality/memory/stability gates. Preserve Q4 fallback; do not carry over Q4 estimates as Q8 measurements.
- 2026-12-11: Shared GPU execution is mandatory; one loaded server with capacity-based admission, including serialized service when needed.
- 2026-12-11: Agenttrail reads this plan; no competing task tracker. Update task states with evidence, actual agent names and revision references.
- 2026-12-11: HOS only. Offline development can run in parallel with host tests, but deployment and GPU profile changes require idle maintenance boundaries.
- 2026-12-11: User removed Blueprint from the workstation layout. Agenttrail Map remains the graphical roadmap view, and Usage remains available.
- 2026-12-11: The installed Usage panel renders Codex's reported account plan field directly. `Prolite` is the account-plan label for Pro Lite. [Codex plan field](https://github.com/openai/codex/blob/main/codex-rs/protocol/src/auth.rs)
- 2026-12-11: Gufo feature review: prioritize native cache reuse, bounded admission/queue, stall detection and lightweight metrics. Qualify reasoning budgets and constrained outputs selectively. Keep additional model services/harnesses optional. Upstream reference: https://gufo.blog/docs/0.41.0/cli ; https://gufo.blog/docs/0.41.0/cache ; https://gufo.blog/docs/0.41.0/server ; https://gufo.blog/docs/0.41.0/models/qwen4-35b-a3b .
- 2026-12-11: Cloud agents own development and verification. Local models run only for HOS benchmarking and qualification.
- 2026-12-11: User prefers Qwen3.8-35B-A3B Distill 2-bit MLX/oMLX for the Mac GPU candidate; qualify 128K, with 256K conditional. Persistent secondary ANE-oriented model comparison: Qwen3.5-2B primary, Gemma 4 E2B challenger, LFM2.5-350M lightweight, Qwen3.5-0.8B fallback. Use measured task acceptance, memory pressure and concurrent GPU impact; do not equate public Core ML compatibility with exclusive ANE execution. Native remote Herdr communication is a separate extension, not a blocker for Linux deployment.
- 2026-12-14: Delivery reset — reuse verified evidence, consolidate milestones, use targeted checks locally and one complete CI gate per current PR revision. Keep host protections and acceptance truthfulness; stop treating historical/optional qualification as a universal release gate. See AGENTS.md.
