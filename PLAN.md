# HOS — Production roadmap

HOS only. Do not modify, review or benchmark SceneWeave. Native Herdr-core remains the orchestration foundation; reuse the current HOS gateway, leases, supervisor store, native sessions and context tools. This is the single active planning register; docs/VALIDATION.md and benchmark artifacts hold evidence, not a second roadmap.

Snapshot, 2026-12-11. The installed default is Q4/MTP at 128K and one slot. See [runtime and rollback evidence](docs/VALIDATION.md) for verified revisions. All 42 matched agent trials are scored. Installed Q4 sharing, active-request drain and pending cancellation passed. Q8/MTP passed the 512K two-slot text queue and the 512K one-slot OpenCode vision fixture. Q8/DFlash2 passed the bounded 256K two-slot OpenCode vision check. The installed Q8 gateway passed checkpoint continuation through explicit handback with simulated cloud recovery. Model promotion, sustained workloads, and authenticated supervisor transitions remain open. Check the current revisions and host workloads before acting. Status [x] means the stated scoped outcome is evidenced. [~] means active work, [!] a known blocker, and [ ] outstanding. Keep stable Agenttrail IDs and record the actual assignee, evidence and decisions as work proceeds.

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
  tech: Verified a clean checkout at 3391c82, an idle maintenance boundary and a source tree identical to the tested PR #29 head. The staged isolated OpenCode config retained all seven existing roles and added the native 300-step local supervisor role. Installed OpenCode accepted it in a private namespace.
- [x] Deploy approved revision at idle maintenance boundary with verified backups and rollback {#deploy-activate}
  by: codex
  tech: hos-install activated 3391c82 after verifying 38 saved files, three saved symlinks and two absent paths in the sealed rollback inventory. The implementation restores leaf files and symlinks by type and rejects ambiguous idle state. The live host profile stayed byte-identical with Q4/MTP at 128K and one slot.
- [x] Verify runtime files, provider routing, templates, skills and host-specific permissions {#deploy-verify}
  by: codex
  tech: Verified all 14 installed runtime scripts, six systemd unit or timer files, the wrapper, V2 config and hos link against the 3391c82 rollout. The later 54478de rollout installed the reviewed chat, supervisor and quota changes with another sealed 43-entry snapshot. All 14 scripts matched the merged source, both configuration files stayed byte-identical and hos doctor passed. The restarted idle gateway served both routes with its managed model units unloaded. The newer 3ebdee4 rollout passed the corrected host test, matched all 14 scripts and preserved the original Q4/MTP profile. The installed overview read an empty native peer inventory. The c540210 rollout verified a sealed 44-entry snapshot, all 14 installed runtime scripts, both unchanged configurations, hos doctor and both idle gateway routes. The bd28ae3 rollout installed the pre-reservation intent fix with a separate sealed 44-entry rollback snapshot. All 14 installed scripts matched, both configuration digests verified, hos doctor passed and both managed routes were idle.

Use existing installers. Preserve ~/.config/hos/host.env, ~/.config/hos/opencode-v2/opencode/opencode.json customizations, cluster offload, approved repos and MCP integrations. Backup private data with permissions; do not overwrite active runtime. Reconcile additive template/skill installation with intentional updates to existing files. Host deployment has been reported for A workstream; independently verify the exact live revision and whether PR #27 is installed. No forced interruption.

## Live plan overview (P0) {#plan-ui}
needs: [foundation]
files: [PLAN.md, docs/AGENTS.md, docs/AGENTTRAIL_ATTRIBUTION.md, docs/AGENTTRAIL_NATIVE_ATTRIBUTION.md, scripts/hos-plan-attribution, templates/**]
- [x] Define canonical Agenttrail-compatible plan with stable IDs and dependencies {#plan-ui-file}
  tech: this PLAN.md.
- [x] Audit the installed Agenttrail mod and verify its existing layout integration {#plan-ui-install}
  by: codex
  tech: Shipped mod files match upstream 3785d4e; pinned Agenttrail 0.4.1. The existing main-blueprint layout references the mod and herdr-app check passed.
- [x] Demonstrate live plan updates, explicit worker assignments and repository selection {#plan-ui-live}
  by: codex
  tech: Loopback port 5331 serves the dedicated Production roadmap checkout. Its hos/production-roadmap branch tracks origin/main and fast-forwards to the merged plan. The live feed verified the merged request-boundary and Claude handover updates. Agenttrail reports q8-config and plan-ui-local with their actual HOS worker names. The installed mod selects this checkout through its focus resolver. The loopback daemon reloads PLAN.md through its local polling fallback.
- [x] Verify OpenCode session attribution; reuse a minimal native event adapter only if existing log/file evidence is insufficient {#plan-ui-local}
  by: cloud-failover-signals
  tech: The pinned Agenttrail 0.4.1 HOS board now reads verified task and session bindings from assignment metadata. Loopback port 5331 serves q8-config through q8-profile-config to the recorded OpenCode session. The installed Map feed and renderer produced the matching detail row. Usage modules passed their loader checks.

Agenttrail is read-only. Source: https://herdr.dev/mods/sodiumsun/agenttrail--herdr--agenttrail/ and https://github.com/sodiumsun/agenttrail. Inspect upstream recipe; do not blindly run init or add duplicate task tracking. Native Claude/Codex log adapters do not imply native OpenCode task attribution. Update this plan at assignment start, completion and blockers; only supervisor closes gates after independent evidence. Keep local event and transcript data private.

## Qwen4 Q8 migration (P0) {#q8}
needs: [deploy]
files: [scripts/gpu-server, scripts/hos, scripts/hos-gateway, config/host.env.example, config/opencode.json, tests/test_gpu_profiles.py, docs/GPU_PROFILES.md, docs/CONTEXT_BENCH.md, docs/bench/**]
- [x] Pin exact UD-Q8_K_XL shards and matching DFlash2 drafter; preserve Q4 fallback and check disk budget {#q8-weights}
  by: codex
  tech: Both shards and the drafter downloaded and matched upstream SHA-256. Weights 3260a77 and drafter 66d7eb4. Q4 shards remain local.
- [x] Configure managed model identity, slot count, reasoning defaults and cache namespaces {#q8-config}
  by: q8-profile-config
  tech: 84e18ca adds profile and slot validation, role reasoning defaults, admission estimates, and checkpoint isolation. Gufo /props confirmed the native thinking sampling defaults. Matched sampling and role-effort qualification remain in the workload and structured reasoning gates.
- [x] Establish Q8 256K one-session admission and smoke; measure cold/warm memory and complete unload {#q8-smoke}
  by: codex
  tech: Managed Gufo 0.41.0 served two reasoning and tool-call fixtures. Ready 14.2 s, minimum available memory approximately 58.8 GiB, and 104.5 GiB after unload. Initial smoke used 182-token prompts.
- [x] Compare Q4/Q8 and MTP/DFlash2 on matched HOS coding and review tasks {#q8-quality}
  by: codex
  tech: All 42 trials are scored with 36 accepts. Q4/MTP, Q8/MTP and Q8/DFlash2 each passed 10/12, at 136.26, 205.73 and 234.51 s per accept respectively. All four diagnostic configurations accepted 6/6. A two-task phase replay confirmed higher reasoning-task decode and lower wall time for Q8/MTP. DFlash2 averaged 2.9% higher decode throughput in two identical-input 8,224-token greedy pairs with byte-identical output. See docs/bench/Q8_TASKS.md.
- [x] Pin the matching BF16 vision projector and expose a managed vision toggle {#q8-vision-projector}
  by: cloud-vision
  tech: Verified mmproj-BF16.gguf at source revision 3260a77. The opt-in profile validates the path, includes projector memory and cache identity, and loaded in both MTP and DFlash2 host trials.
  from: roadmap
- [x] Declare image input for the HOS OpenCode provider and verify image forwarding {#q8-vision-harness}
  by: cloud-vision
  tech: The OpenCode provider advertised image input after live Gufo readiness confirmed the loaded projector. A real OpenCode file attachment returned the exact OCR marker.
  from: roadmap
- [~] Qualify Q8 visual tasks and enable vision by default after acceptance {#q8-vision-accept}
  by: cloud-vision
  tech: Both one-slot 256K native and OpenCode arms passed the six-turn fixture. At 256K with two slots, both DFlash2 OpenCode sessions passed 14/14 and one of two MTP sessions passed. At 512K with one slot, MTP passed ten native requests and both fresh six-turn OpenCode sessions, scoring 14/14 in each session at 38.34 s and 33.02 s, with at least 55.28 GiB available. The 512K two-slot MTP vision preview failed admission at 107.0 GiB available against 114 GiB required. A 256K one-slot MTP OpenCode session also passed image recall and a buried text marker at 101,658 counted and measured prompt tokens. Minimum available RAM was 42.36 GiB and all leases released. The 512K one-slot MTP working-context test passed at 321,676 counted and measured tokens, recovering two earlier image facts and two buried text markers without new images. Minimum available RAM was 38.53 GiB and cleanup restored the original profile. The paired 256K working-context fixture passed in private native OpenCode with scripted inference. Host admission refused the two-slot probe at 93.8 GiB available against 98.0 GiB required. Live two-slot high occupancy, repeatability and production selection remain open.
  from: roadmap
- [~] Promote Q8 as preferred GPU model after acceptance, retaining Q4 rollback {#q8-promote}
  by: codex
  tech: Q8/MTP at 256K with one slot is the leading Q8 candidate. The completed comparison tied Q4/MTP on acceptance and took 51.0% longer per accepted task. Keep Q4/MTP installed under the current quality and time gate. A private installer preflight verified all 41 snapshot entries, Q4/MTP rollback and the staged Q8/MTP profile with a 66 GiB footprint estimate and a 16 GiB safety floor. Installed OpenCode accepted the generated configuration, including the local-supervisor role. The 512K and two-slot profiles have separate acceptance gates.

Vision is the preferred Q8 default after host qualification, not a prerequisite for text-only deployment or failover. Qwen4 on Gufo 0.41.0 accepts images and produces text. Test text-only vs mixed image requests with DFlash2 and MTP; prefer locally provided data URLs/authorized local images, not arbitrary remote URL retrieval. Projector identity belongs in cache compatibility and measured admission. Verify actual provider image capability before advertising it. Keep role-specific reasoning in production. For the visual comparison use high effort and test Gufo's supported temperature 1.0, top_p 0.95 and top_k 20 settings. Image size, count and request limits, local image forwarding, and safe memory headroom need explicit coverage. Use HOS fixtures and leave reconstruction workloads outside this plan.

User direction: prioritize quality with Q8, 256K initial capacity, 512K production target, 1M optional. Gufo v0.41.0 remains the pinned starting runtime. Official install: gufo model install qwen4-35b-a3b-q8; use actual first shard and printed drafter path, verify all files and revisions. Configure GUFO_MODEL_REL and GUFO_SPECULATIVE=mtp on the managed Podman GPU service for the first production candidate. Use the verified GUFO_DRAFT_REL with DFlash2 for its qualification arms. Inspect actual image help and GGUF metadata first. Keep the existing provider identity, role permissions and NPU profiles during GPU qualification.

PR #29 adds validated HOS_GPU_SESSIONS (1..8), HOS_GPU_THINK (auto/on/off), quantization-aware admission and checkpoint isolation. Keep one slot until measured capacity allows more, and qualify the native auto default and explicit thinking-off requests. Do not reimplement the candidate profile. Preserve implementer/explorer/documenter medium, tester high, reviewer/triage xhigh, light-editor off (wire value none). Compare actual request fields, not TUI labels. Thinking sampling candidate: temperature 1, top_p .95, top_k 20, min_p 0, presence_penalty 0, repetition penalty 1. Non-thinking candidate: temperature .7, top_p .8, top_k 20, min_p 0, presence_penalty 1.5, repetition penalty 1. Map only supported Gufo/OpenCode fields; confirm outbound requests. Keep existing role output limits initially (8–32K), test larger budgets as independent changes rather than automatically allocating Qwen's maximum suggested outputs.

Gufo docs estimate Q8 disk ~63 GB, Q4 ~37 GB, not runtime residency. FP16 main-attention K/V calculation ~20 KiB/token (10 layers, 2 KV heads, head dim 256); excludes sparse indexer, recurrent states, draft, allocator and cache overhead. Never use Q4 footprint estimates as Q8 proof. Measure actual unified memory, GTT/VRAM, process RSS/PSS, MemAvailable, allocated sessions, RAM cache and NPU coexistence. Maintain >=16 GiB configured free-memory floor and conservative measured safety margin. Profile-specific admission must account for model, context, session count, drafter, RAM cache and pending reservations; refuse invalid/unknown settings. Namespace checkpoints by verified weight/drafter identity, runtime, context and incompatible settings; no reuse across Q4/Q8 or incompatible model changes.

Compare Q4/MTP and Q8/DFlash2 at matched 256K settings on all 12 representative HOS tasks spanning implementation, review, investigation and supervision. Include Q4/DFlash2 and Q8/MTP on the same six-task subset to compare quantization and speculation with other settings held constant. Preserve counterbalanced arm order, reasoning, sampling, starting revision and seed where supported. Repeat stochastic or timing-sensitive cases when the decision depends on them. Score independent acceptance, planted defects, false positives, hallucinations, denials, retries and supervisor interventions. Prefer Q8 if verified correctness and time per accepted task meet the production gate. Report diagnostic comparisons separately on the matched subset.

Sources: https://gufo.blog/docs/0.41.0/models/qwen4-35b-a3b ; https://gufo.blog/docs/0.41.0/cli ; https://github.com/gufo-org/gufo/blob/main/docs/internal/models/qwen4-35b-a3b/BENCHMARKS.md ; https://huggingface.co/Qwen/Qwen4-35B-A3B .

## Stall watchdog and recovery (P0) {#watchdog}
needs: [foundation]
links: [q8, sharing]
files: [scripts/gpu-server, scripts/hos-gateway, scripts/hos, scripts/hos-dash, tests/**, docs/bench/**, docs/VALIDATION.md]
- [~] Qualify Gufo's native --stall-timeout-ms and device_lost recovery through the existing managed GPU service {#watchdog-native}
  by: cloud-failover-signals
  tech: The managed replay stages private cache and container identity under HOS exclusive leases and checks native device_lost evidence against exit 75. The native Q4 progress control completed an uncached 213,686-token request with first output at 78.04 s under a 60 s stall watchdog, using the same invocation throughout. A private scripted backend sent a terminal device_lost event and exited 75 while another client was streaming. Both requests drained, the gateway preserved the shared owner and only a fresh request reached the explicit replacement. Actual Gufo device-loss detection and managed restart remain open.
- [x] Implement GPU gateway request deadlines and meaningful-progress detection {#watchdog-impl}
  by: gateway-watchdog
  tech: The local worker produced the gateway patch. The supervisor integrated an independently tested version after the assignment timed out. Loopback fixtures cover initial-output, stream-idle and total deadlines, plus continued service through a shared owner. Qualify native queue/prefill telemetry and managed recovery under the related host gates.
- [x] Test long prefill, reasoning/tool streaming, stalls, bounded cancel, shared-user protection and reservation interactions {#watchdog-tests}
  by: cloud-sharing
  tech: CPU fixtures cover two-client readiness, reasoning and tool progress, deadlines, disconnect, owner loss and reservation refusal. Installed OpenCode 2.5.1 accepted three opt-in prefill frames and the exact terminal reply through the gateway with a scripted Gufo provider and clock. Installed Gufo on Q4/MTP separately passed native prefill at 48,435 uncached tokens. The 9-second control timed out at 9.02 s. The opted-in request reported four advancing frames and returned the exact reply with first visible output at 15.18 s on the same invocation. Both profiles were restored. The installed Q8/MTP native OpenCode follow-up also reported four prefill advances per 50,419-token cold session and kept one owned invocation through all 16 turns. Strict-tool receipts, supervised queue cancellation and reservation drain passed under their respective host gates. Native device-loss recovery is tracked separately.
- [x] Replay the historical Q4 512K stall shape; run cache and speculation controls if it recurs {#watchdog-root}
  by: cloud-failover-signals
  tech: The archived log shows eight completed Chat requests before r11 arrived with a 91,414-byte body. In the reserved managed Q4 512K MTP replay with RAM12, SSD64 and the native 300 s watchdog, all nine synthetic requests completed, including r11 in 6.86 s with first output at 0.29 s. The subsequent token-calibrated replay observed the initial queue overlap, matched all nine cache-frontier tolerances and completed all nine requests. Its r11 measured 25,915 prompt tokens, reused 25,236 and completed in 5.87 s. Neither replay reproduced device loss, so the conditional cache and speculation controls did not run. The historical cause remains unknown.
- [x] Validate recoverable native session/assignment failures on host {#watchdog-live}
  by: cloud-failover-signals
  tech: CPU fixtures verified inherited locks after wrapper loss. In a live Q4 test, the owned Gufo invocation stopped with a tester in passthrough. The tester needed explicit cancellation. The reviewer held both locks and recalled the marker on the replacement invocation. A separate live SIGKILL of the disposable reviewer OpenCode process released both locks and the temporary drop-in. The candidate records `failed` and `rc=-9`. An explicit HOS relaunch recovered the original OpenCode session and exact marker. Automatic assignment recovery remains a separate gate.
- [x] Report the cache hits Gufo actually emits in chat completion timings {#watchdog-cache-telemetry}
  by: codex
  tech: Gateway parser tested with separate SSE usage and timings frames, real zero hits, and invalid or missing values. The NPU assignment was cancelled to release the lane for the smoke.
- [x] Surface allowlisted native Gufo readiness, slot and performance metrics through existing HOS status/dashboard interfaces {#watchdog-metrics}
  by: cloud-vision
  tech: Read /health, /ready, /props, /slots and /metrics only through trusted local monitoring. Report model identity, context/slot occupancy, queue/TTFT, prompt and cached tokens, decode speed, speculative acceptance, memory and recovery counters where actually available. Reconcile counters with existing gateway metrics; keep request attribution separate from aggregate counters. The hos telemetry command and dashboard report sanitized aggregates. A real benchmark sample verified readiness, occupancy, cache reuse, queue count, TTFT and available memory. Unit tests cover an inactive backend, restart during sampling and exclusion of private slot fields.

Do offline work in parallel with deployment/model download. Existing 512K Q4 MTP + RAM12/disk64 incident: no tokens >12 minutes with keepalives after checkpoint publication. Do not automatically replay tool side effects or restart a shared server with live users. Use configurable bounds calibrated against genuine cold-prefill latency. Recovery must preserve partial edits and report uncertainty; no endless retries. Prior 128K vs 512K task comparison 337 vs 514 s at ~25–35K actual working context; not proof that allocated context alone caused slowdown.

## Shared accelerators and resource arbitration (P0) {#sharing}
needs: [deploy]
links: [q8, watchdog]
files: [scripts/hos, scripts/hos-gateway, tests/**, docs/RESOURCES.md]
- [x] Validate Q4 supervisor + worker baseline on hardened shared path {#sharing-baseline}
  by: codex
  tech: The installed Q4/MTP 128K one-slot gateway served both distinct exact markers while one native request processed and one queued. The same gateway unloaded Gufo and released its lease. A live `hos chat` reviewer and `hos worker --share` tester both returned exact markers in separate OpenCode 2.5.1 sessions. Gateway passthrough was observed, the worker unregistered, and the original reviewer invocation survived until orderly exit. Both locks released and the transient chat drop-in was removed.
- [x] Close aggregate admission/registration races and validate malformed/missing status as unknown {#sharing-races}
  by: cloud-sharing
  tech: The integrated CPU tests cover serialized reservations, shared-registration cleanup, strict gateway counters and reservation ownership. Live shared-lane lifecycle remains a separate gate.
- [x] Test serialized requests, independent sessions, cancel, owner exit/crash and recovery {#sharing-lifecycle}
  by: cloud-sharing
  tech: Installed Q4 serialized requests and separate native sessions passed. Cancelling an admitted shared tester preserved the reviewer session and Gufo invocation. Stopping the owned model and killing the disposable reviewer process separately interrupted tester passthrough. In both tests the failed tester was explicitly cancelled before recovery and the original reviewer OpenCode session recovered its marker. Final cleanup released the model and both locks. CPU loopback covers admission fencing without replay.
- [x] Verify GPU-only and exclusive GPU/NPU reservations, drain, unknown-state refusal and stale registry recovery {#sharing-reserve}
  by: cloud-failover-signals
  tech: The installed Q4 gateway drained an in-flight 48,441-token request to its exact reply while a GPU-only reservation rejected new admission with 503 and Retry-After 30. The reservation child started after unload, held GPU only, and released all locks without a gateway restart. The earlier exclusive probe refused both lanes. CPU fixtures verified stale PID pruning, unknown-state refusal and preservation of an existing NPU owner. Physical GPU/NPU overlap is a separate gate.
- [x] Validate Q8 two-session capacity and memory floor; queue excess clients {#sharing-q8}
  by: codex
  tech: Managed Q8/DFlash2 and Q8/MTP at 256K, and Q8/MTP text at 512K per slot, each processed two 79,934-token prompts while a third client visibly queued. All three returned exact distinct markers and each queue drained. Minimum available RAM was 51.94 and 53.19 GiB at 256K, and 52.11 GiB at 512K. Sustained near-limit use, the HOS shared gateway and NPU coexistence remain open.

Keep --share/HOS_SHARE. Do not confuse multiple conversational clients with simultaneous decoding slots. Use existing gateway and leases, not a second scheduler. Serialize admission check + reservation/registration; account for reserved yet not materialized KV memory without double charging resident memory. Test compatible model/context identity, owner lifecycle, preemption races, session isolation and bounded 503/retry. Shared workers cannot take a reserved accelerator. Harmless HOS fixtures only.

Use Gufo's native waiting queue while HOS does not yet have a proven bounded request queue. Evaluate small --max-pending values and retry semantics. Do not set --max-pending 0 unless a verified HOS admission/queue path handles 429, fairness, cancellation, deadlines and preemption without replaying partially streamed actions. Benchmark aggregate accepted tasks/hour and per-agent latency (one versus two slots), not just aggregate decode speed. Additional slots remain experimental. Distinguish logical agent sessions from physical inference slots.

## Prefix caching and long-context profiles {#context}
needs: [q8, watchdog, sharing]
files: [scripts/hos, scripts/gpu-server, scripts/hos-gateway, docs/CONTEXT_BENCH.md, docs/bench/**]
- [x] Preserve previous Q4 128K/512K retrieval, cache and agent-loop evidence {#context-q4}
  tech: docs/CONTEXT_BENCH.md, docs/VALIDATION.md, docs/bench/.
- [x] Validate Q8 256K at useful occupancy with one and two slots {#context-256}
  by: codex
  tech: A single 151,293-token retrieval request passed in 57.0 s. Two simultaneous requests passed in 111.6 and 115.2 s, with a 52.9 GiB available-memory minimum. Sustained agent-loop tests remain open.
- [x] Validate Q8 512K with real >100K working contexts, retrieval near usable limit and compaction retention {#context-512}
  by: codex
  tech: Q8/DFlash2 recovered three markers at 454,477 tokens, compacted at 443,275 and recalled all five facts with 50.78 GiB minimum available RAM. A Q8/MTP diagnostic run found all five facts in a fenced reply. With the bare JSON requirement explicit, Q8/MTP compacted at 441,878 and passed the same exact recall gate with 50.80 GiB minimum available. Two-slot MTP text passed the separate native queue check. Sustained agent loops, output repeatability and simultaneous near-limit contexts remain open.
- [x] Verify fixed RAM prefix reuse and post-restart SSD recovery on a controlled fixture (P0) {#context-cache}
  by: codex
  tech: Q8/DFlash2 with 8 GiB RAM budget and 64 GiB SSD cap reused 9,849 of 9,849 tokens warm and 9,844 after restart. Gufo reported the disk hit. Pressure and cross-agent behavior remain in the related gates.
- [x] Qualify stable session prefixes and cache-aware context management (P0) {#context-prefix}
  by: cloud-vision
  tech: Managed Q8/MTP at 256K with a fixed 8 GiB cap passed all 12 counted prefix requests. A tool-description or system-text change reused zero, a schema change reused 2,048, and a reasoning-effort change reused 2,981. A separate two-session OpenCode run returned eight exact replies with 99.62–99.64% prompt reuse. An installed-gateway replay matched all four Gufo cache receipts, including zero on the bypass, 2,996 on the identical replay and 2,048 for a different client with a shared prefix. A private OpenCode 2.5.1 replay matched four provider cache receipts across two same-checkout sessions and preserved a fifth unreported counter. The gateway records a caller-reported session digest only when all four native headers agree. Installed 3ebdee4 matched all four native OpenCode cache receipts on managed Q4/MTP. Each resumed session reused 3,538 of 3,562 prompt tokens. The candidate unloaded and the original profile was restored. The live 256K Q8/MTP fixed 8 GiB trial returned all 16 exact replies through two eight-turn OpenCode sessions. Each cold prompt used 50,419 uncached tokens with four advancing native frames. All resumed turns reused at least 99.95% with matching Gufo, gateway and OpenCode counters. The GPU released and the original profile was restored.
- [x] Compare fixed RAM caching with Gufo dynamic reserve and assess a larger SSD budget (P1) {#context-cache-budget}
  by: cloud-vision
  tech: Q8/MTP 256K passed the fixed 8 GiB versus dynamic 16 GiB reserve smoke and the matched 29-request pressure trial completed on both profiles. The fixed arm evicted cache bytes, but the final 2,991-token target recovered 2,984 tokens on fixed and 2,991 on dynamic. This load showed no material loss of target reuse and does not justify choosing the dynamic reserve. Minimum RAM availability was 53.58 and 50.11 GiB. Keep the fixed 8 GiB candidate for the cache-enabled Q8 profile. A separate 64 GiB SSD run restored 2,820 of 2,828 tokens after restart with no budget eviction observed. Retain the 64 GiB SSD candidate and reconsider a larger cap when representative work shows relevant eviction.
- [x] Verify native token counting for context admission (P1) {#context-token-count}
  by: cloud-failover-signals
  tech: Managed Q8/DFlash2 matched count and terminal usage for messages, tools, tool history and JSON Schema. Managed Q8/MTP matched 110,034 long text, 619 single-image and 1,196 two-image prompt tokens. Counting alone rejected the 240,034-token control for a 32,768-token reserve at 256K. Use the native count in qualification and explicit admission previews. Automatic gateway admission is a separate policy change.
- [~] Promote 512K default only after stable agent-loop, watchdog and memory gates; otherwise retain highest safe profile {#context-default}
  by: cloud-vision
  tech: The native two-slot cold text pilot requires 390,000–435,000 counted and observed prompt tokens per request, two simultaneous processing slots and exact independent recall. Fifteen focused CPU tests passed. Managed admission refused at 96.0 GiB available against 106 GiB required. The two-slot high-occupancy run remains pending sufficient headroom. The one-slot Q8/MTP follow-up completed two compactions at 443,046 and 448,116 tokens. Both checkpoints retained the required facts, and the final recall mismatched the decisions field. Minimum available RAM was 37.58 GiB. A diagnostic repeat compacted at 444,492 and 458,248 tokens and preserved all checkpoint facts again. Both final replies mismatched the constraints field. Minimum available RAM was 35.38 GiB and cleanup restored the original profile. With explicit order labels, both checkpoints and final replies passed exact recall. The first cycle met all gates at 442,685 tokens. The second compacted at 333,134 tokens and did not contain the exact approval update, so the sustained gate remains open. Minimum available RAM was 36.45 GiB and cleanup passed. The split-fill run met both high-occupancy and source gates at 447,801 and 450,761 tokens. Both recalls were exact and both ordered checkpoints retained the required facts. Neither verified every literal order-label pair. Minimum available RAM was 37.43 GiB and cleanup passed. A changed verbatim-ledger diagnostic with a 128K declared window passed at 71,661 measured tokens. The checkpoint and recall retained all four literal label-value pairs and the final reply matched all six facts. The full one-slot Q8/MTP 512K verbatim-ledger run then passed both compactions at 444,406 and 451,257 prompt tokens. All literal labels, source checks and exact checkpoint-only recalls passed. Minimum available RAM was 41.92 GiB and cleanup released the leases. The two-slot admission and production selection gates remain open.
- [ ] Evaluate 1M optional profile after core acceptance, only with adequate memory {#context-1m}

256K initial, 512K target, Q4/128K rollback. Proposed soft working target 128–256K, review at 256K, compaction near 384K, hard ceiling near 448K for 512K with 64K reserved generation. Derive actual thresholds from supported OpenCode V2 limits and measured role output budgets; do not invent schema fields. Test retained task/revision/constraints and avoided repeated searches. Compare prefill, TTFT, decode, total wall time, cache hit tokens, memory, compaction loss and large tool output. 64 GiB private disk-cache candidate only after disabled-cache baseline and recovery tests. Evaluate 128 GiB only if measured eviction/restore benefits justify NVMe consumption.

## Structured reasoning and tool reliability (P1) {#structured}
needs: [foundation, q8]
links: [activation, handover, watchdog]
files: [scripts/hos, scripts/hos-gateway, scripts/hos-mcp, scripts/gen-opencode-config.py, tests/**, docs/GPU_PROFILES.md]
- [x] Evaluate optional per-request reasoning budgets without lowering established role effort {#structured-budget}
  by: cloud-failover-signals
  tech: Two counterbalanced Q8/MTP pairs per role at 256K with one slot exercised the finite caps. The 384-token implementer passed both repairs and used fewer reasoning tokens, with opposite wall-time results across the pairs. The 3,072-token reviewer missed required evidence in the first pair and timed out in the second. Both default reviews passed. Keep the existing effort and uncapped defaults. See docs/bench/Q8_SPECULATION_PROBE.md.
- [x] Qualify native constrained function arguments and JSON Schema outputs in actual HOS workflows {#structured-tools}
  by: cloud-failover-signals
  tech: Managed Q8/DFlash2 produced strictly validated function arguments and JSON Schema output for HOS spawn proposals. The default-off strict plugin is installed. On installed e956da6 with Q8/MTP 256K, both native OpenCode primary requests reached Gufo with the exact four strict, closed HOS schemas. Gufo selected the approved disposable cancellation and the MCP adapter committed one receipt with zero other native or durable effects. The ordinary title request stayed tool-free. The private profile restored, both leases released, and the default settings were preserved.
- [x] Validate request/response sizes, progress and unsupported-field behavior {#structured-limits}
  by: cloud-failover-signals
  tech: Private HTTP tests verified a bounded 400 for incomplete uploads, incomplete upstream framing and unchanged forwarding of an exact 8 MiB image-bearing body. Installed Gufo answered the exact 8 MiB Chat request and the gateway rejected one excess byte with 413 before upload. Native progress and unsupported fields have separate fixture evidence. With an explicitly configured one-waiter native queue on installed e956da6, a third client received HTTP 429. Resetting the waiter cleared the queue in 4.36 s while the original task kept processing, and both surviving requests completed. The default-queue burst returned 503 on Gufo telemetry. The positive-limit test preserved the installed default and original profile.

## Heterogeneous inference and native Herdr lifecycle (P1) {#native}
needs: [deploy, sharing]
files: [scripts/hos, scripts/hos-mcp, scripts/hos-acp, scripts/hos-mirror, herdr/**, docs/AGENTS.md]
- [x] Preserve earlier four-profile NPU smoke and partial native delegation evidence {#native-earlier}
  tech: docs/VALIDATION.md and docs/AGENTS.md.
- [~] Complete representative NPU light/balanced/fast/quality tasks, cache and continuation checks {#native-npu}
  by: cloud-vision
  tech: All four FastFlowLM models, the Inkling base dependency and matching OpenCode entries passed read-only preflight. Four private two-turn fixtures are staged. Ten CPU tests cover identity, admission, scoring and exact restoration of the runtime model selector. The staged runner checks visible holders of the physical NPU node before trial setup and again before startup. The read-only host check reported three visible holders. The reserved native run remains open.
- [ ] Validate GPU+NPU concurrent operation, memory admission and exclusive reservation {#native-hybrid}
- [~] Demonstrate Claude, Codex and local supervisors delegating native GPU/NPU workers {#native-delegation}
  by: cloud-sharing
  tech: The shared GPU worker path verifies the approved native action, terminal, checkout and Q8 lane before joining the HOS registry. CPU fixtures preserve the supervisor slot and assign durable reports to the same project. Live deployment and both accelerator paths still require qualification.
- [~] Demonstrate attach, steer, cancel, durable report, session recovery and parent disappearance {#native-recovery}
  by: cloud-sharing
  tech: The real Herdr server canceled the exact scoped disposable worker. A private run killed the MCP adapter before it could record the receipt. Restart and reconciliation preserved the cancellation and the supervisor terminal. A private native lifecycle fixture used real attach and detach, rebound the original supervisor after an aborted handback, then killed the scoped parent during a second handback. The same worker reattached, accepted one approved steering turn and durably reported under the new generation. A private headless OpenCode worker survived native parent loss while a request was in flight. Operator cancellation and one steer resumed the exact persisted session in a new terminal with one continuation request. The private control used scripted inference. A second private fixture replaced the real HOS gateway process while the headless request was in flight. One operator steer resumed the same assignment, checkout and persisted OpenCode session in a new terminal, and the replacement saw one successful continuation. The live worker differential needs a separate managed-sharing window because experiment reservations block shared admission.

Use exact pinned worktrees/HEAD and scoped assignments. Do not use hc send for TUI slash commands. Preserve one interactive native session per logical agent. No cloud model fallback.

## Persistent shared context (P1) {#memory}
kind: knowledge
needs: [deploy]
links: [handover, native]
files: [context/**, scripts/hos-context, scripts/hos-context-eval, docs/CONTEXT.md, docs/CONTEXT_EVAL.md, docs/CONTEXT_HANDOVER.md]
- [x] Pin reviewed Memex; prove exact transcript search and usage accounting {#memory-memex}
  by: cloud-vision
  tech: The pinned Memex v0.37.0 binary recovered six exact Claude, Codex and OpenCode records while separating two same-name fixture repositories. An isolated project corpus reconciled 257 tokens across native usage buckets. Live indexing and permission gates remain under memory-gates.
- [~] Validate Claude-Mem local-only observer, NPU routing, isolation, pause and resource preemption before enabling {#memory-distill}
  by: cloud-failover-signals
  tech: The pinned Claude-Mem v17.3.5 native worker and hook ran in a private loopback-only sandbox through the real HOS observer gateway. Pause survived worker restart and refused the next observation before a scripted provider call. Prior observations remained intact. The native MCP test demonstrated cross-project reads on a shared store and separated results with one worker and store per project. Keep shared Claude-Mem tools outside managed HOS role allowlists. Real NPU routing and resource preemption remain open.
- [x] Validate scoped Graft MCP, source freshness and project isolation on a synthetic fixture {#memory-graft}
  by: codex
  tech: The G1 fixture recovered run to admit with exact file and line evidence, detected a stale index, refreshed the changed line, and kept a beta-only symbol out of alpha.
- [x] Evaluate RTK and optional context tools incrementally; adopt only measured useful additions {#memory-reduce}
  by: codex
  tech: Isolated RTK OSS v1.3.0 preserved exit status in four CPU comparisons. Search kept 25 of 60 required evidence rows, and generic test filtering omitted both expected failure markers. Git status and patch shortened by only 1 and 6 bytes. Keep broad hooks disabled. Screen another extension when a named costly command or retrieval failure justifies its use. The real paired token-savings campaign remains tracked under memory-eval. See docs/CONTEXT_EVAL.md for the measured fixture scope.
- [~] Complete M1–M5, H1/H2, G1/O1, P1/R1, U1 fixture gates in docs/CONTEXT_EVAL.md {#memory-gates}
  by: cloud-failover-signals
  tech: Private fixtures exercise the real supervisor CLI, stdio MCP server and gateway. Checkpoints and acknowledgements survive MCP process death. The pinned Claude-Mem native O1 fixture retrieved the exact evidence and original source path. Same-name checkouts received distinct default session context, and pause survived native worker restart. Separate worker stores passed the explicit cross-project query control. The managed role continues to use the project-pinned HOS handover reader. The private OpenCode P1 fixture exercised the stock Explorer policy and observed native denials for write, redirection, network and GPU launch before side effects. An explicit outside-provider selection was denied with no call to that route and no primary fallback. An exact allow rule made the disposable canary complete once. Agent Chat passed an isolated loader and helper review. Its native send and interrupt lack the HOS owner check, and its local transcript reader uses a different database. The pinned OpenCode V2.5.1 interrupt targets the active execution by session only. Its exact ACP prompt cancellation stays within the ACP-owned process. U1 requires an interruption bound to the exact managed worker execution. The native terminal remains available to the operator. A private M1 fixture captured real Claude decisions, resolved the exact alpha native record in pinned Memex, and published a bounded HOS report. A separate linked-worktree Codex session recalled it through one native inbox call and excluded the same-name beta project. Direct Memex lookup from the linked checkout returned zero hits. Private M2 recovered a native Codex decision through pinned Memex and one OpenCode inbox call. Private M3 recovered an OpenCode observation through the verified native HOS assignment log and one Claude inbox call. Direct Memex OpenCode V2 lookup found the right session and missed the exact assistant observation. Other harness hooks and accelerator checks remain open.
- [~] Run >=20 paired real HOS tasks; report accepted-task token savings, recall quality, time and manual handover {#memory-eval}
  by: cloud-sharing
  tech: Twenty pinned HOS source tasks cover navigation, triage, review and transfer with separate deterministic checks. Installed Codex 0.177.1 completed the private scripted campaign with 40 matched condition pairs, 80 native records and 80 independent grades. The 40 warm runs each restarted app-server, resumed the exact thread, and excluded seed usage. Baseline and memory arms used the same scripted provider and inputs. The 80 real cloud trials and measured savings remain open.

No private transcript uploads, cloud sync, unrelated project indexing or unrestricted worker MCP. Actual separate sessions and exact provenance; current source wins over stale memory. Target ~20% fewer cloud tokens per accepted task without loss of correctness; not a claimed result. Keep observer disabled until local-only and preemption tests pass.

## F4 automatic local supervisor activation (P1) {#activation}
needs: [foundation, sharing]
files: [scripts/hos-supervisor, scripts/hos-activate, scripts/hos-quota-hook, scripts/hos-mcp, scripts/hos, config/**, herdr/**, docs/FAILOVER.md]
- [~] Integrate actual Claude quota hooks and Codex rate-limit feed; reject malformed recovery and expose failed hook writes {#activation-signals}
  by: cloud-failover-signals
  tech: Claude quota-wait completion notices leave quota state alone. An actual rate-limit failure records exhaustion, and a completed turn from the same session can clear the matched episode. The default Codex watcher pins its HOS holder and generation and uses correlated reads for recovery. The ledger rejects stale and unmanaged activation evidence. The opt-in Claude overlay pins the named holder and generation at launch. CPU tests refused exhaustion from a retired holder and accepted recovery only for the matching session and original episode while the local supervisor was active. PR #100 verified that private interactive Claude 2.1.345 emitted the native rate-limit failure hook against a scripted loopback provider and cleared that exact episode on the next successful turn in the same pinned session. In the separate headless check, the scripted 429 exited without a failure hook. After deploying PR #101, invoking the installed quota hook by name verified pinned exhaustion and linked recovery in a private ledger. A standalone account attribution probe passed seven scripted tests. Live account attribution and authenticated provider transitions remain open.
- [x] Add canonical local supervisor role, scoped delegation, XHigh GPU, initial 300 steps subject to task tests {#activation-role}
  by: cloud-sharing
  tech: The default read-only role uses 300 steps and XHigh GPU reasoning. An explicit, verified linked worktree opts a pinned managed launch into four scoped actions. Installed Q8/MTP completed the generation-2 supervisor turn and one approved shared-Q8 tester spawn. The tester checked the assigned full Git revision and produced the exact DONE report without changing the checkout. The spawn retry kept one native terminal and the worker released its registration. Installed Q8/MTP then sent one exact approved marker to the disposable interactive worker and displayed its durable receipt through OpenCode. Installed Q8/MTP also completed one exact scoped cancellation and rebound the original supervisor after an approved abort. Rebind advanced generation 2 to 3 on the same terminal, verified the checkpoint, fenced the old generation and showed the durable result. The managed fixtures restored the profile and released the leases.
- [x] Implement deterministic opt-in controller for logical project identity, generation-safe activation, compatible backend selection and launch rollback {#activation-controller}
  by: cloud-failover-signals
  tech: The opt-in controller persists one reservation per current quota episode and fences both holders while a launch is unsettled. CPU tests cover duplicate reservation, lane changes, readiness and rollback. Live Q8 activation used the installed gateway, cold admission and native Herdr terminal identity under real HOS locks. Authenticated provider signals are tracked separately.
- [x] Simulate quota exhaustion, busy/blocked lanes, duplicate signals and native supervisor visibility {#activation-test}
  by: cloud-sharing
  tech: CPU fixtures cover the duplicate and blocked-lane cases. With simulated quota exhaustion, installed Herdr and OpenCode activated a private generation-2 local holder and fenced generation 1. Its first native turn completed through the installed gateway on managed Q8/MTP, with three successful GPU gateway receipts and exact checkpoint acceptance. The disposable terminal exited and both leases released.

Use current F1–F3 store and Herdr lifecycle. No repeated upstream search for complete alternative; prior research found none adequate. Select validated GPU Q8 or suitable NPU, queue if unavailable; preserve shared execution. Offline design may proceed before hardware gates. No unsafe permission expansion or automatic unapproved actions.

## F5 durable handover (P1) {#handover}
needs: [activation]
links: [memory]
files: [scripts/hos-supervisor, scripts/hos-mcp, scripts/hos-handover-capture, scripts/hos-cloud-session-hook, docs/FAILOVER.md, docs/CONTEXT_HANDOVER.md]
- [~] Persist approved plan, repo/revision, assignments, sessions, pending decisions, acceptance criteria and exact evidence {#handover-state}
  by: cloud-failover-signals
  tech: The supervisor store supports a fenced checkpoint with sequence checks, plan and evidence digests, task and assignment state, and bounded report acknowledgements. A live takeover consumed the approved checkpoint through the installed GPU gateway. Controller enrollment pins one pending cloud assignment to the active owner, checkpoint, project, Git revision, and provider directory. Installed Codex and Claude Code bound their exact native session and path through private scripted lifecycle hooks. CPU tests also verify the late path, stale owner and checkpoint refusal, and concurrent replay. The Claude adapter now emits inline settings for one explicitly enrolled launch. A private native run bound the session before its scripted provider request and published the metadata receipt at close without writing settings files. The private Codex CLI discovered inline hooks and skipped them until native review. After reviewing the fixed definitions in an isolated profile, two enrolled launches selected different private manifests and bound their exact native sessions with the same reviewed commands. Both published metadata, and the wrong-worktree launch was refused. Authenticated launches and outstanding cloud report continuation remain open.
- [~] Retrieve bounded verified context through native transcripts and optional memory; test absent/stale/conflicting memory {#handover-context}
  by: cloud-failover-signals
  tech: The capture helper verifies plan task, assignment, Git project and session before publishing metadata. Installed Codex 0.177.1 and Claude Code 2.1.345 passed private native enrollment and publication with scripted providers. An explicit per-launch hook manifest binds the root session and can publish its private receipt on verified close. Both native clients passed that adapter with empty hook output and unchanged checkpoint. A read-only proposal adds the verified evidence for review. The verifier reports earlier-revision evidence stale. Private fixtures preserve context and acknowledgements with missing, stale or conflicting memory, and installed Q8 verified takeover. The activated reader now returns missing, stale and conflicting memory statuses without memory contents. A private native turn exercised the real controller and MCP, and changed required evidence still blocked dispatch. A second native check moved the linked checkout to an unrelated commit with identical files. Artifact hashes still verified, but the pinned reader withheld the checkpoint until the approved HEAD was restored. Production provider wiring and native optional memory exports remain open.
- [x] Demonstrate local takeover continuing approved work without manually pasted transcript {#handover-test}
  by: cloud-vision
  tech: Installed Herdr 0.1.23 and OpenCode 2.5.1 activated generation 2 and fenced generation 1. Through the actual installed HOS gateway, Q8/MTP used the verified read-only MCP tool, read the approved active task from the sealed checkpoint and returned its exact visible ID on native turn 0. The installed gateway owned the GPU lease and released it after terminal exit. Authenticated cloud handback remains a separate gate.

Authoritative deterministic state must work without optional memory. Do not invent completion or repeat acknowledged work.

## F6 controlled cloud handback (P1) {#handback}
needs: [handover]
files: [scripts/hos-supervisor, scripts/hos-mcp, scripts/hos-quota-hook, docs/FAILOVER.md]
- [~] Validate credible recovery and stop new local delegation during handback {#handback-recovery}
  by: cloud-sharing
  tech: The managed transition requires fresh quota recovery from the original cloud source, linked to exhaustion by compare-and-check. A pinned activation also requires the recovery's linked exhaustion to carry the original holder and generation. Staging and pending action checks share one transaction. Live provider recovery remains open.
- [~] Checkpoint decisions and pending workers; claim new generation only after approved transfer {#handback-transfer}
  by: cloud-sharing
  tech: CPU fixtures cover checkpoint approval, a single claim and abort to a fresh local generation. Installed Q8 trials carried the local decision and the completed tester's pending report through the approved synthetic handback. A private native scripted worker trial then refused handback while the dispatch receipt was reserved. The same applied interactive worker survived stage, generation-3 claim and retired supervisor exit, accepted one newly approved send and finished with both worker reports acknowledged. Live model-worker and authenticated provider continuation remain open.
- [~] Test cloud auto-resume, stale actions, repeat exhaustion and explicit handback; automate only after acceptance {#handback-test}
  by: cloud-sharing
  tech: Real Q8/MTP completed turn 0 through the installed gateway. Local generation 2 sealed the native receipt and pending report in checkpoint 2. Simulated cloud recovery let the original cloud fixture holder claim generation 3 and acknowledge that report. Both holders were fenced while staged, stale local approval was rejected, and the same gateway and GPU invocations stayed owned through handback. Local terminal and leases exited normally. A CPU regression completes two handbacks through generation 5. The second quota episode grants one activation under concurrent reservation, rejects old signals and stale holders, and preserves both report acknowledgements and the latest checkpoint. A private native Claude CLI explicitly resumed the original session after an approved claim, read the verified checkpoint and acknowledged the exact local report under generation 3. Preclaim acknowledgment, unapproved claim and an unknown Claude session were refused. The read-only resume check resolves the original enrollment and verifies the claimed checkpoint, canonical checkout and native transcript path. A private native Claude resume verified the launch hook attestation and fenced all three managed calls from a different existing session under a separate launch nonce. The approved session read the verified checkpoint and acknowledged the original pending report under generation 3. The explicit Claude operator launcher verified the approved session and checkout, held a one-launch session lock and passed the private native resume with temporary attestation cleanup. Preclaim, stale-attempt and noncanonical-root controls stopped before the provider. Authenticated cloud continuation and automatic resume remain open.

## F7 fencing and restart recovery (P1) {#recovery}
needs: [handback]
files: [scripts/hos-supervisor, scripts/hos-mcp, scripts/hos-quota-hook, tests/**, docs/FAILOVER.md]
- [~] Address check-then-act race with transactional reservation/idempotency and reconcile external effects {#recovery-fence}
  by: cloud-vision
  tech: The action ledger binds approvals to an owner generation, target and payload digest. A committed reservation grants delivery once. Uncertain actions interlock transfer and activation until reconciled. CPU tests cover scoped spawn, same-lane shared GPU dispatch, cancellation and send by exact native identity. Isolated command-only rehearsals verified the native finish and submission receipts. An installed Q8/MTP strict send matched the approved target and payload digest with one native delivery on turn 0. Private native evidence verifies the separate operator continuation path for headless workers. The managed send requires a live interactive terminal and retains its generation fence.
- [x] Fix dedupe key collision and stable report identity; preserve schema migration and old history {#recovery-dedupe}
  by: cloud-sharing
  tech: The additive SQLite index distinguishes exhaustion by natural key and recovery epoch while retaining legacy signal rows. Terminal-linked report retries reuse the stored identity and acknowledgment. CPU tests cover history migration, simultaneous retries and stale recovery checks. External notifications can still repeat.
- [~] Test crashes at each transition, duplicate/lost notification, ack-before-action, DB failure/contention, restart and malformed signal {#recovery-inject}
  by: cloud-sharing
  tech: The fault-injection fixtures check reservation, delivery and commit-reply boundaries, retry deduplication, report/acknowledgement durability and SQLite contention. Private native Herdr tests killed the MCP adapter after issuing spawn, cancellation or send. Each restarted adapter kept the reservation and blocked transfer until explicit reconciliation. The scoped send reached the exact worker once and the generation-3 claim fenced the old adapter. A separate fault test killed the claim process after commit and before its reply. Concurrent retries returned the same receipt and preserved the checkpoint and both report acknowledgements. Killing activation finalize after commit and before its reply kept the generation-2 local holder active. One activation event persisted, the exact retry returned the existing receipt and a changed terminal was refused. Killing the managed handback stage and abort processes after commit preserved both transition receipts, the approved checkpoint and the pending report. Exact retries made no duplicate journal entry. The old local and proposed cloud holders stayed fenced after abort. A reserve reply-loss test killed the real controller after commit. The prepared intent already bound the attempt, checkout and native core. The original core verified no submission and rolled back without a duplicate launch. Conflicting replies, a different core and repeated attempt IDs were refused. Killing rebind after commit left the original adapter fenced until an exact retry recovered the one durable binding. The checkpoint and stale approval fence survived.
- [~] Verify no lost durable reports or duplicate committed dispatch; document direct native/CLI actions outside managed fencing {#recovery-accept}
  by: cloud-sharing
  tech: A native spawn and a native cancellation each dispatched once despite adapter death before receipt commit. Operator reconciliation persisted the exact native receipt, retries reused it, and the next generation fenced the old supervisor. The installed Q8 trial carried the completed shared tester's exact pending report into the synthetic cloud holder's acknowledgement and verified the spawn receipt replayed without duplication. Authenticated end-to-end and repeated live failure recovery remain open.

At-least-once messaging with idempotent effects; do not promise exactly-once external actions without proof. Review F3 Stop/SessionStart recovery evidence and Codex manually-fed parser limitations before automatic transfer.

## F8 local-first supervision (P2) {#local-first}
needs: [recovery, memory]
files: [scripts/hos-supervisor, scripts/hos-activate, scripts/hos-mcp, config/**, docs/SUPERVISION.md]
- [x] Add explicit cloud-only, auto-failover, local-first and local-only policies with enforced authority boundaries {#local-first-policy}
  by: cloud-vision
  tech: CPU tests cover all policy modes, pending actions and audited abort rebind. Private native Herdr/OpenCode tests bootstrapped generation 1 in both local policies with zero quota or inference requests. Local-first transferred the sealed checkpoint and pending report to the explicitly selected cloud fixture at generation 2. Local-only refused cloud stage and claim and preserved the original local owner and report. Model productivity and authenticated cloud continuation remain under separate gates.
- [~] Compare matched cloud-first/local-first HOS work and preserve continuity through approved escalation {#local-first-eval}
  by: cloud-vision
  tech: The reproducible four-arm pilot freezes E1 and S3 from revision 6c963df. Private fixtures rehearsed proactive handback, worker continuation and scoped cloud metadata publication. The pilot has one approved escalation in local-first S3. Matched real model, account and usage measurements remain open.

## MacBook heterogeneous execution node (P1, independent qualification) {#mac-node}
needs: [foundation]
links: [native, sharing, memory, remote-herdr]
files: [PLAN.md, docs/SETUP.md, docs/RESOURCES.md, docs/VALIDATION.md, docs/bench/**, scripts/**, config/**]
- [~] Inventory MacBook hardware, macOS, Herdr/OpenCode and pinned runtime/model compatibility {#mac-inventory}
  by: cloud-sharing
  tech: docs/bench/MAC_INVENTORY.md pins public source and model references and documents a read-only, allowlisted macOS inventory probe. Three offline tests passed. Verify the proposed M5 Pro and 24 GB on the actual Mac and collect the installed runtime versions before benchmarking.
- [ ] Qualify Qwen3.8-35B-A3B Distill MLX 2-bit through oMLX as the preferred Mac GPU candidate {#mac-gpu}
  tech: Use the reviewed MLX/oMLX pins in docs/bench/MAC_INVENTORY.md and verify exact tokenizer, template, tools and usable context on the Mac. The published Q2_K llama.cpp reference used one 32K slot and reported 28.6 s median at 6/6 repairs with reasoning off, and 64.0 s at 5/6 with reasoning on. The selected MLX tensor index does not identify an MTP head, so start with speculation off. Start one slot at 64K, qualify 128K for daily use and test 256K only if useful and safe. Exercise 8K/32K/64K/128K occupancy, append-turn reuse, compaction, native tool calls, checkpoint restore and idle eviction. Keep thinking enabled for substantive tasks and compare explicit fast mode separately.
- [ ] Qualify GPU alternatives only where needed to improve accepted-task quality, speed or headroom {#mac-gpu-alternatives}
  tech: First challenger MiniCPM5-15B-A2.5B Q5/Q6 or verified native MLX conversion; Qwen4-35B-A3B IQ3_XXS with llama.cpp/MTP, GPT-OSS-20B MXFP4 and Inkling 2 Mini mixed 3-bit as secondary candidates. Compare resident memory and actual agent completion, not just weight sizes or upstream decode rates. Do not download/load every model at once or make this exhaustive comparison a production prerequisite.
- [ ] Qualify public Core ML ANE-oriented runtime and a persistent secondary model {#mac-ane-runtime}
  tech: Prefer https://github.com/anubis770/coreml-llm with the public Core ML CPUAndNeuralEngine compute-unit setting (excludes GPU, but permits CPU fallback). Evaluate https://github.com/catoncat/ane-lm-server and https://github.com/johnmai-dev/ANE-LM only as API conveniences after reviewing private API dependence, compatibility and maintenance risk. Apple's https://github.com/apple/coreai-models is a conversion reference, not automatic ANE placement proof. Pin reviewed commits/model revisions, checksums and licenses; native tool calling and streaming must be demonstrated. Reuse an existing local HTTP API if reliable; add only a minimal adapter if necessary. Verify placement with Instruments/Core ML profiling and supported powermetrics samplers under ANE-only and concurrent workloads. Never label CPUAndNeuralEngine execution exclusively ANE without evidence.
- [ ] Compare ANE model quality versus speed and resource cost {#mac-ane-compare}
  tech: Primary candidate Qwen3.5-2B (https://huggingface.co/mlboydaisuke/qwen3.5-2B-CoreML), challenger Gemma 4 E2B (https://huggingface.co/mlboydaisuke/gemma-4-E2B-coreml), lightweight LFM2.5-350M (https://huggingface.co/mlboydaisuke/lfm2.5-350m-coreml). Qwen3.5-0.8B is the low-memory fallback; Gemma 4 E4B is optional on-demand quality tier, not permanently resident by default. Published bundle sizes are approximately 2.8 GB, 4.4 GB text-only, 810 MB, 1.2 GB and 5.5 GB respectively; verify exact artifacts and measure whole-system residency. Published short-context ANE decode results (not M5 Pro measurements) suggest ~27–35 t/s for Qwen3.5-2B, ~32–34 for Gemma E2B and ~52–59 for LFM350M. Original model benchmarks are indicative, not measured quality of these conversions. Run the exact conversions on the target Mac.
  tech: Use at least 12 paired, independently scored short HOS fixtures: extract durable observations with provenance, classify failures and notifications, detect unsupported causal claims, preserve uncertainty, summarize conflicting reports, choose authorized tools/structured routing proposals and recognize when escalation is required. Match source text, compiled context (2K initial), decoding constraints and acceptance criteria; counterbalance order and repeat timing-sensitive or stochastic cases. Compare thinking versus explicit fast modes where actually supported. Measure accepted tasks/hour, correctness, schema validity, false claims, missing evidence, escalation precision/recall, reasoning/generated tokens, TTFT, decode, sustained latency and energy per accepted task. No unapproved effects: deterministic authorization remains authoritative. Select Qwen3.5-2B if useful quality and concurrent headroom pass; select the smallest model meeting the task-specific gates, not the fastest regardless of errors.
- [ ] Qualify compiled ANE context and persistent coexistence with oMLX {#mac-ane-coexist}
  tech: Published ANE fixtures primarily use 2048 tokens; verify actual compiled limit, 4K/8K and optionally 16K only with supported conversion and memory qualification. Use bounded chunks for long reports, with exact source references and independent correctness checks. Compare GPU-only, ANE/CPU-only and simultaneous GPU+ANE with ordinary CPU tests/indexing. Track system memory pressure, compression, wired memory, RSS/accelerator allocations without double counting, swap growth, thermal/power behavior and GPU task slowdown. Begin with a conservative ~6 GiB OS/application allowance as a planning hypothesis, not a measured floor; use actual system telemetry and retain interactive usability. If memory pressure or sustained swap grows, evict caches, lower context or pause the observer; choose 0.8B/LFM fallback when needed. One GPU inference slot initially, one persistent secondary model, no redundant weights. Persistent means service availability, not continuous generation or guaranteed permanent residency.
- [ ] Integrate validated Mac profiles and lifecycle with HOS and native Herdr {#mac-integrate}
  tech: Add a small platform-specific adapter only after native qualification. Use existing HOS role/provider and resource-admission concepts, not a duplicate scheduler; distinguish Metal GPU from ANE and shared system memory. Native macOS service management (launchd), loopback health, on-demand GPU loading/idle eviction, bounded observer queue, interruption/recovery, safe sleep/power behavior and private cache state. Keep model switching and unsupported capabilities explicit. Verify local-only inference and no cloud credentials/fallback. CPU compilation/indexing coexistence; do not make privileged monitoring or permanent sleep prevention a runtime requirement. Test host-specific install/rollback; leave Linux behavior unchanged.
- [ ] Demonstrate the Mac as an independent local coding and persistent observation node {#mac-accept}
  tech: Matched HOS implementation/review tasks using the selected GPU model; report quality and time per accepted task, memory, cache reuse, energy and supervisor interventions. Persistent ANE service handles bounded extraction/classification and advisory routing; escalate ambiguous or difficult decisions to the validated GPU/cloud supervisor. Connect through native Herdr remote workstream below. No automatic ownership or permission expansion from a small model's output.

This is an independent hardware qualification, not a gate for existing Strix Halo Q8 promotion or F4–F8. Respect current cloud-agent development policy; local models are benchmark/qualification subjects until authorized for productive delegation. Benchmark evidence and pinned versions belong in docs/VALIDATION.md and docs/bench/, not a competing plan.

## Distributed native Herdr communication (P1, independent qualification) {#remote-herdr}
needs: [foundation]
links: [native, mac-node, activation, recovery, plan-ui]
files: [PLAN.md, docs/AGENTS.md, docs/FAILOVER.md, scripts/hos, scripts/hos-mcp, scripts/hos-supervisor, herdr/**, tests/**]
- [~] Verify native cross-machine communication between authorized Herdr cores {#remote-messaging}
  by: cloud-sharing
  tech: Two private Herdr 0.1.23 cores allocated the same t1 address and terminal name. Qualified send and read addressed only the destination. A child launched using implicit parent identity returned a tagged result to the original source terminal without sending to the same-address destination peer. Reverse lookup was denied before launch. The fixture uses a local native byte pipe. Actual Mac-to-Strix transport, attach and managed cross-machine authority remain open.
- [~] Validate revision-pinned remote worker spawn, scoped lifecycle and durable reports {#remote-delegation}
  by: cloud-sharing
  tech: The private Herdr 0.1.23 byte-pipe fixture verified destination clone identity, linked checkout and full approved HEAD before one native scripted worker executed. Its exact tagged report reached the source store, deduplicated and durably acknowledged. The unrelated same-address terminal stayed untouched, reverse lookup was denied, and a moved destination HEAD refused execution. On actual hosts verify model/template availability, resource admission, production remote authority, send/read/steer/cancel, takeover and reconnect. Preserve remote partial edits, independent sessions, and private transcript and credential scope.
- [~] Qualify cross-machine authority and failure handling before distributed automatic supervision {#remote-authority}
  by: cloud-sharing
  tech: In a private native byte-pipe partition, one approved destination worker finished while offline and the callback returned unavailable. Reconnection preserved the same cores, worker and parent grant. The source store acknowledged one report under generation 2 and refused duplicate, stale and reapproval grants. Real transport, host restart and destination resource isolation remain open. Use one authoritative source store with local SQLite and the scoped HOS action ledger. Keep direct remote exec, file and admin operations outside managed authority.
- [~] Surface verified remote host, worker and resource state in existing HOS/Agenttrail overview {#remote-overview}
  by: cloud-sharing
  tech: The native read-only peer overview uses the existing Herdr socket and displays qualified workers in hos status and hos-dash. A private two-core partition verified the same admitted worker and applied source receipt before and after reconnect, with unavailable inventory while disconnected. Destination accelerator and memory telemetry, actual transport, and installed overview validation remain open.
  tech: Keep one canonical PLAN.md. Show actual qualified remote identities and observed availability; distinguish disconnected from idle. No competing UI or task tracker.

Keep distributed inference out of scope initially: distribute independent agents across machines, not one model across memory pools. Remote hardware and automation are optional extensions to the already active local production track.

## Optional protocol and semantic retrieval experiments (P2) {#optional-runtime}
needs: [native, memory]
files: [scripts/hos-gateway, scripts/hos-context, context/**, docs/CONTEXT_EVAL.md]
- [x] Evaluate local native API compatibility only for a concrete missing workflow {#optional-api}
  by: cloud-sharing
  tech: Current HOS workflows use OpenCode for native tool calls, live vision and verified session recovery. Agent Chat has the native terminal fallback. A documented missing operation is the trigger for another harness comparison. Gufo supports Chat Completions, Responses and Messages, but hosted tools and server-managed continuation differ. For Pi/Qwen Code or local Claude/Codex API experiments, use isolated profiles, no cloud credentials/fallback, loopback gateway only, managed leases, tool/session/streaming/vision and permission tests. Do not replace the proven runtime or install multiple harnesses as a release gate. Never impersonate a hosted provider or route cloud accounts into the local server.
- [x] Evaluate local embeddings/reranking only if exact retrieval and graph/lexical search leave a measured gap {#optional-retrieval}
  by: cloud-sharing
  tech: Memex recovered all six pinned transcript records. Graft found the exact call path, detected stale evidence and refreshed it. Keep the existing retrieval baseline. If a reproducible miss appears, compare retrieval accuracy, freshness, latency, context reduction and memory against that baseline. Prefer CPU/NPU or on-demand admitted services when supported; Gufo serves one model per process, so extra services must respect existing leases. Do not add a second GPU scheduler/llama-swap or duplicate memory DB. Defer media generation, ASR/TTS and unrelated alternative model services.

These are optional experiments and do not gate production acceptance.

## Production acceptance (P2) {#acceptance}
needs: [context, native, memory, recovery, local-first, plan-ui, structured]
files: [docs/VALIDATION.md, docs/bench/**, PLAN.md]
- [~] Demonstrate end-to-end delegation, durable reports, simulated quota exhaustion, local takeover, reservation, stall recovery, cloud handback and restart {#acceptance-e2e}
  by: codex
  tech: Installed Q8/MTP passed simulated exhaustion, native takeover, scoped tester, durable report, synthetic cloud handback and neutral lease cleanup. Installed Q4 passed reservation drain and native prefill watchdog. In a composed private CPU run, a real gateway watchdog closed one scripted stalled request. The same native supervisor recovered after gateway restart with its worker, action and report intact. A synthetic generation-3 handback continued the worker once and acknowledged both reports. The deployed launcher and controller also passed a private native first turn. The prepared intent existed before the reservation and matched the resulting Herdr terminal. Installed runtime/device-loss recovery with live workers, authenticated cloud continuation and physical NPU coexistence remain open.
- [~] Publish verified settings, rollback, CI, measured productivity and remaining limitations {#acceptance-report}
  by: codex
  tech: docs/VALIDATION.md records the scored agent comparison, installed Q4/MTP cache telemetry and host rollout at 023636d. The offline suite and main CI passed. The sealed rollback inventory covers the new quota-hook link, all 14 installed runtime scripts matched, and four configuration digests verified. The installed hook passed a private pinned exhaustion and linked recovery test. Remaining live acceptance and paired cloud productivity measurements need separate evidence.

1M is optional and not a production blocker. Use focused PRs and independent reviews. No scientific workloads. Protect unrelated live jobs. Measure first-attempt acceptance, review precision, wall time, generated/reasoning tokens, cache reuse, tool calls, denials, interventions and cloud usage where observable. Missing metric is unknown, not zero.

## decisions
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
