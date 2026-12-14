# HOS — Delivery roadmap

HOS only. No SceneWeave work. Follow [AGENTS.md](AGENTS.md): deliver the smallest useful working path, then improve demonstrated bottlenecks. Herdr-core remains the orchestration foundation; reuse existing HOS, native sessions and context tools.

**2026-12-14 delivery reset.** This is the live task register for Agenttrail, not a test log. All existing task IDs, states and assignments are retained. The [complete prior plan and evidence snapshot](https://github.com/bjoernellens1/herdr-opencode-supervised/blob/997157fc59f545ebccc5f417ea21b75eba8836f9/PLAN.md) preserves historical acceptance criteria, trials and decisions; [VALIDATION.md](docs/VALIDATION.md), the specialist docs and benchmark reports retain evidence. Do not rerun an already accepted qualification unless a relevant dependency, behavior, defect or deployment claim requires it. A completed checkbox is scoped evidence, not a guarantee of every variant.

**Current defaults:** installed baseline is Pi-only with Q4/MTP, 128K, one GPU slot, as recorded in VALIDATION.md; verify actual host state before deployment. Q8/MTP 256K is opt-in. The 48-trial finalist campaign does not justify replacing the standard Q4 model. 512K is a one-slot experimental profile, not a daily-use target; two-slot 512K and 1M are retired. Cloud agents own current HOS development and verification; local model runs remain benchmark/qualification subjects until the operator changes that policy.

**Finish in this order, without opening new qualification programs:**

1. **Daily Strix workflow:** one real bounded native Pi job, scoped acceptance, report, continuation and cleanup on the installed runtime. Batch the remaining related defects into one milestone PR. Ship verified paths; keep unqualified automatic transitions opt-in.
2. **Useful context and explicit handback:** reuse existing captures; finish only missing user-visible behaviors and honest reporting. Do not force natural quota exhaustion or repeat full model/fixture campaigns.
3. **Mac + remote workers:** qualify the bounded existing GPU profile, complete one real remote HOS job, add a small on-demand secondary observer if feasible. Persistent ANE coexistence and distributed automatic supervisor ownership are separate extensions.
4. **Follow-up only on demonstrated need:** physical stall/reset variations, broad context/quantization comparisons, native oQh, extra ANE models and exhaustive authenticated provider permutations. Keep their open tasks visible; they do not hold up the verified release.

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
- [~] Qualify Gufo's native --stall-timeout-ms and device_lost recovery through the existing managed GPU service {#watchdog-native}
  by: cloud-failover-signals
  tech: Follow-up, not a daily-use gate. Existing real gateway device_lost/exit-75 recovery passed with retention disabled; investigate cache-on fault only on a reproducible incident or before enabling an affected profile. Reuse the current watchdog and rollback. Physical PCI reset remains unqualified. See docs/bench/GUFO_STALL_REPLAY.md.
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
- [~] Demonstrate Claude, Codex and local supervisors delegating native GPU/NPU workers {#native-delegation}
  by: cloud-sharing
  tech: Ship: use the installed Pi route for one real bounded HOS task from a cloud supervisor, including native result, targeted acceptance and release. Reuse existing GPU/NPU and shared-owner evidence; test the other route only if it blocks actual use. Local supervisor needs its separately qualified Q8 lane. See docs/bench/HOS_TAKEOVER_CONTINUATION.md.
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
- [~] Run >=20 paired real HOS tasks; report accepted-task token savings, recall quality, time and manual handover {#memory-eval}
  by: cloud-sharing
  tech: Use the existing 20-pair Pi captures; original strict acceptance was zero due to the output contract, so per-accepted savings remain undefined. Report original scores, optionally re-score saved outputs under a separately declared deterministic fenced-JSON contract, and fix only real integration/semantic issues. Validate three representative current-source/recall tasks if needed; no rerun of an entire campaign for formatting. Full paired authenticated cloud savings remain a research follow-up, not a deployment gate. See docs/CONTEXT_EVAL.md.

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
- [~] Test cloud auto-resume, stale actions, repeat exhaustion and explicit handback; automate only after acceptance {#handback-test}
  by: cloud-sharing
  tech: Ship explicit managed handback using the existing native scripted receipts; verify one ordinary authenticated resumed turn if needed and available. Do not manufacture quota exhaustion, exhaust subscriptions or enable unverified automatic resume. Observe natural quota transitions later. See docs/FAILOVER.md.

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
- [~] Verify no lost durable reports or duplicate committed dispatch; document direct native/CLI actions outside managed fencing {#recovery-accept}
  by: cloud-sharing
  tech: Only remaining release-critical recovery gaps: reconcile one representative interrupted managed action when needed, retain exact native holder/report and confirm no duplicate effects. Reuse native cancellation, restart, fencing and report receipts; extend an existing fixture only for a new defect. Keep uncertain actions fenced. See docs/FAILOVER.md.

## F8 local-first supervision (P2) {#local-first}
needs: [recovery, memory]
files: [scripts/hos-supervisor, scripts/hos-activate, scripts/hos-mcp, config/**, docs/SUPERVISION.md]
Reference: [evidence and runtime notes](docs/bench/HOS_LOCAL_FIRST_PILOT.md).
- [x] Add explicit cloud-only, auto-failover, local-first and local-only policies with enforced authority boundaries {#local-first-policy}
  by: cloud-vision
- [~] Compare matched cloud-first/local-first HOS work and preserve continuity through approved escalation {#local-first-eval}
  by: cloud-vision
  tech: Use the existing E1 and S3 captures; finish the smallest representative real local-first task and approved escalation using the installed native route. Measure accepted-task quality, time and observed usage; no repeated model/harness matrix unless a decision depends on it. Keep local-first opt-in and cloud/manual fallback. See docs/bench/HOS_LOCAL_FIRST_PILOT.md.

## MacBook heterogeneous execution node (P1, independent qualification) {#mac-node}
needs: [foundation]
links: [native, sharing, memory, remote-herdr]
files: [PLAN.md, docs/SETUP.md, docs/RESOURCES.md, docs/VALIDATION.md, docs/bench/**, scripts/**, config/**]
Reference: [evidence and runtime notes](docs/bench/MAC_INVENTORY.md).
- [x] Inventory MacBook hardware, macOS, Herdr/OpenCode and pinned runtime/model compatibility {#mac-inventory}
  by: codex
- [~] Qualify the Mac GPU profile and retain Qwen3.8-35B-A3B Distill MLX 2-bit as the measured baseline {#mac-gpu}
  by: cloud-gpu-gate
  tech: Ship the already demonstrated bounded 8K Pi/oMLX profile first, retaining the Qwen3.8 Distill reference and qualified Qwen4 GGUF/DFlash2 fallback where evidence supports it. Native oQh, broader context and more model comparisons are follow-ups only when they solve an actual task bottleneck. See docs/bench/MAC_INVENTORY.md.
- [x] Test Qwen4-35B-A3B first as the next Mac GPU candidate {#mac-gpu-alternatives}
- [~] Qualify public Core ML ANE-oriented runtime and a persistent secondary model {#mac-ane-runtime}
  tech: Use a pinned existing public Core ML runtime and an already working small model; demonstrate one reusable bounded observation turn. Record actual ANE/CPU placement, not inferred exclusivity. Prefer a simple on-demand service if persistent residency is not feasible. See docs/bench/MAC_INVENTORY.md.
- [~] Compare ANE model quality versus speed and resource cost {#mac-ane-compare}
  tech: Choose the useful model from existing measurements; if the decision remains unresolved, run a small matched set (3–5 extraction/routing examples) of the leading candidates. Do not demand a new full model campaign. Do not claim general quality from a smoke test. See docs/bench/MAC_INVENTORY.md.
- [~] Qualify compiled ANE context and persistent coexistence with oMLX {#mac-ane-coexist}
  tech: A real pressure gate refused overlap while Qwen4 was resident. Keep that gate. Use on-demand/sequential secondary inference first; enable persistent concurrent residency only after one representative coexistence check with normal pressure and stable swap. Optional larger contexts are not a release blocker. See docs/bench/MAC_INVENTORY.md.
- [~] Integrate validated Mac profiles and lifecycle with HOS and native Herdr {#mac-integrate}
  tech: Deploy the smallest working native macOS adapter and verify one start, one useful turn and one cleanup/rollback. Reuse existing recovery fixtures; no new signed-image or crash matrix absent a concrete defect. Preserve host-specific resource controls. See docs/bench/MAC_INVENTORY.md.
- [~] Demonstrate the Mac as an independent local coding and persistent observation node {#mac-accept}
  tech: Complete one real bounded coding task at the qualified Mac profile; verify actual diff/test and native report. An on-demand observer is acceptable; record persistent overlap separately as unavailable until qualified. Do not block a working coding node on 16K+, native oQh or full model rankings. See docs/bench/MAC_INVENTORY.md.

## Distributed native Herdr communication (P1, independent qualification) {#remote-herdr}
needs: [foundation]
links: [native, mac-node, activation, recovery, plan-ui]
files: [PLAN.md, docs/AGENTS.md, docs/FAILOVER.md, scripts/hos, scripts/hos-mcp, scripts/hos-supervisor, herdr/**, tests/**]
Reference: [evidence and runtime notes](docs/bench/HERDR_PRIVATE_ROUTING.md).
- [x] Verify native cross-machine communication between authorized Herdr cores {#remote-messaging}
  by: codex
- [~] Validate revision-pinned remote worker spawn, scoped lifecycle and durable reports {#remote-delegation}
  by: cloud-sharing
  tech: One model-backed approved remote HOS assignment at a pinned HEAD, native report/acknowledgment and clean resource release. Reuse the already-passed two-core scripted communication and duplicate-dispatch evidence. See docs/bench/HERDR_PRIVATE_ROUTING.md.
- [~] Qualify cross-machine authority and failure handling before distributed automatic supervision {#remote-authority}
  by: cloud-sharing
  tech: Retain current scoped remote authority and generation checks; use one authoritative store. Ship remote workers within that scope; distributed supervisor takeover remains opt-in/deferred until its own authority/reconnection evidence exists. No extra partition permutations absent a specific defect. See docs/bench/HERDR_PRIVATE_ROUTING.md.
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
- [~] Demonstrate end-to-end delegation, durable reports, simulated quota exhaustion, local takeover, reservation, stall recovery, cloud handback and restart {#acceptance-e2e}
  by: codex
  tech: Release the verified subset, not an all-features stress matrix. One ordinary installed Pi/HOS development workflow must complete real work, acceptance, durable reporting, continuation and cleanup. For opt-in failover, reuse existing integrated replays, verify a real authorized transition when available, and state limits. Automatic cloud resume, distributed takeover, Mac coexistence and native cache-on fault recovery remain feature-specific gates. Do not mark untested paths complete. See docs/FAILOVER.md and docs/VALIDATION.md.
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
