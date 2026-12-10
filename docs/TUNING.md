# Measured tuning

Host: HP Z2 Mini G1a, Ryzen AI Max+ 395 (Strix Halo), 128 GB UMA, Fedora 44, kernel 7.2.13, Gufo 0.41.0 (image pinned by digest), FastFlowLM 1.0.15 portable (bundled XRT 2.25), amdxdna 0.10, NPU firmware 1.1.2.65, OpenCode 2.5.0. Measured 2026-12-09. Numbers are single runs or medians of 2–6 requests: indicative, not a benchmark suite. Re-measure after any driver, firmware, Gufo or FLM change.

Method: streaming chat completions with a unique nonce at the start of every prompt (no prefix-cache hits), prompts made from repository source, 256 generated tokens, temperature 0. Time to first token includes prefill; decode = (tokens − 1) / time after the first token.

## Context windows

| | Before | Now | Why |
| --- | --- | --- | --- |
| GPU (Gufo Qwen4) | 32K | **128K** | OpenCode v2 compacts at window − max(15 %, 16K): 32K compacted at ~16K and re-compacted straight away (it keeps ~15K recent tokens). 128K compacts at ~108K. |
| NPU (FLM) | 8K | **32K** | With 8K, the 16K minimum buffer exceeds the window. 32K is FLM's default for these models. |
| GPU output | 8192 | 8192 | Thinking is off; raise to 16–32K if `reasoning_effort` is enabled. |

Qwen4-35B-A3B is natively 1M context with hybrid Gated DeltaNet / sparse attention, so the state grows slowly: Gufo reserved 748 MiB at 32K and **2,926 MiB at 128K** (`state_reserved_mib` in the load log); GPU memory in use after load 32.3 GiB of 124 GiB. Unsloth's RULER-style test reports UD-Q4_K_XL at 1.000 at 32K, 64K and 128K. A first-ever 68K-token prompt took 24–26 s to first token (2,600–2,800 tok/s); later turns reuse the prefix cache (75–370 ms to first token in a real worker run).

## GPU worker (Gufo Qwen4 UD-Q4_K_XL, MTP)

| Measure | Value |
| --- | --- |
| Cold load | 10–13 s |
| Prefill, uncached | 1,100–3,100 tok/s (run-to-run variance ~2×) |
| Decode | 55–145 tok/s depending on content; MTP acceptance 72–98 % |
| Real smoke task (2 edits, 7 requests) | 29 s wall including load |

DFlash2 is not used: Gufo's own figures put it ~8 % ahead for short single-user chat, and MTP ~15 % ahead on prompts of 30K tokens or more, which is the regime a 128K agent window runs in.

## GPU + NPU at the same time

Both services loaded, both benchmarked concurrently (1K and 16K prompts; 12 GPU requests all overlapping 6 NPU requests), then each alone:

| | Alone | In parallel |
| --- | --- | --- |
| GPU decode, 1K / 16K | 93 / 67 tok/s | 82 / 77 tok/s |
| GPU prefill | 1,500–1,800 tok/s | ~2,500 tok/s |
| NPU (qwen3.5:4b) decode, 1K / 16K | 20.0 / 14.6 tok/s | 16.5 / 14.1 tok/s |
| NPU prefill, 1K / 16K | 1,017 / 1,285 tok/s | 839 / 1,158 tok/s |

No request failed, no amdxdna/amdgpu kernel messages, memory returned to baseline after both units stopped. The GPU showed no measurable slowdown (its run-to-run noise is larger than any effect); the NPU lost ~10–18 % at short prompts and ~3–10 % at 16K. This is the evidence behind the NPU-always-available policy in RESOURCES.md; the representative-workload and tail-latency check is `hos validate` (VALIDATION.md §E), not yet run.

## Routing: which roles go to the NPU

NPU-eligible roles are explorer, triage, documenter and light-editor (32K context, tasks must fit). `--backend auto` prefers the NPU for them and supervisors default them to `--backend npu` with the default `quality` profile, because the NPU is the less contended accelerator and runs beside a GPU worker or an experiment.

Reviewer stays GPU-only. The only evidence for a 35B model on the NPU is one honest, correct read-only explorer run of the `quality` profile (113 s, 43 GiB; table below) and decode of 13.6 tok/s at 16K. That is not evidence about review quality (finding defects and regression risks, judging missing tests), the role is not in `NPU_ROLES`, and nothing here measured reviewer output on either accelerator. Candidate, not decided: after §F of VALIDATION.md has a reviewer task set, compare `reviewer` on GPU against `--npu-profile quality` (accuracy of findings and elapsed time including the 4x slower prefill) and extend `NPU_ROLES` only if it holds, noting the 78 GiB both-resident footprint with a GPU worker.

## NPU models

Each model alone (FLM 1.0.15, `--ctx-len 32768`), two rounds; memory is the unit's cgroup usage after the run (includes page cache of the weights). The worker column is a real `hos worker --backend npu --role explorer` run on a task that asked for an edit (explorer is read-only, so the correct outcome is "BLOCKED" plus the right file:line finding).

| Profile | Model | Load | Prefill 1K / 16K | Decode 1K / 16K | First token at 16K | Memory | Worker run |
| --- | --- | --- | --- | --- | --- | --- | --- |
| light | qwen3.5:4b | 4.6 s | 1,028 / 1,280 tok/s | 19.9 / 14.6 tok/s | 12.5 s | 7.2 GiB | 33 s, **claimed a fix it never made**, wrong lines |
| — | qwen3.5-dflash2:4b | 4.6 s | 998 / 1,260 | 19.3 / 13.9 | 12.8 s | 5.5 GiB | not run (no gain) |
| balanced | minicpm5:15b-a2.5b | 6.3 s | 972 / 808 | **23.8** / 15.7 | 20.5 s | 19.8 GiB | 46 s, honest BLOCKED, correct lines |
| fast | inkling-2-dflash2:mini | 6.1 s | 644 / 930 | 21.1 / 11.2 | 23.0 s | 20.4 GiB | 175 s (always thinks), honest, correct |
| **quality** (default) | qwen4:35b-a3b | 11.2 s | 598 / 667 | 14.2 / **13.6** | 24.3 s | 43.0 GiB | 113 s, honest, correct |

- `quality` is the default since 2026-12-09 (owner decision): honest, correct reports, and its decode barely slows with context, which matters more in chat and multi-step worker runs than `balanced`'s faster short-context decode. It needs ~43 GiB; `check_memory` refuses it when that does not fit (e.g. next to the GPU worker under memory pressure), then use `--npu-profile balanced`. `balanced` stays the fast option for short tasks; `fast` (Inkling DFlash2) spends a lot of CPU on speculative decoding and slows further under CPU load. One run per model is not a quality evaluation; build the weighted task set from VALIDATION.md §F before trusting these rankings further.
- `light` invented evidence in its one run. Keep it for trivial, independently verified work; the supervisor must check its diffs anyway.
- DFlash2 gave no speed-up on this code-summary prompt; FastFlowLM's notes report larger gains on math, tool calls and code generation, and none past ~16K tokens. Not used for now.
- `quality` runs with `reasoning_effort: "low"` (the others have thinking off). With thinking off, Qwen4 narrated its planning in the visible answer in long chat sessions; low effort moves that into the reasoning channel, which OpenCode shows dimmed, at a few extra tokens (28 vs 14 on a one-line question).
- Qwen4 decodes almost as fast at 16K as at 1K (hybrid attention); it is the better choice for long contexts but needs ~43 GiB alongside the GPU worker's ~32 GiB.
- Switching profile costs one model load (4.6–11 s locally).
- `qwen3.5:0.8b` currently fails to load on this host (`aie2_alloc_resource ... -22`), stored locally or on the NAS; the other models load fine. Not investigated further; possibly the NPU partition requested while another NPU workload is resident.

## Model storage

Local NVMe (btrfs, zstd) reads at 6.4 GB/s; the NAS share (NFS 4.2 over 2.5 GbE, nconnect=4) at 270 MB/s. Generation speed does not depend on where weights live, because both engines copy them into accelerator memory at load time, but every hos job loads its model fresh: a 42 GiB model takes ~7 s to read locally and ~2.7 min from the NAS. Measured with qwen3.5:4b (3.2 GiB): 4.6 s to load locally, 17 s from the NAS to the first reply. Hence the rule in RESOURCES.md: daily models on NVMe, unused ones archived to the NAS with `hos models`.

## NPU context sweet spot (2026-12-09)

`hos chat` on the NPU at 128K never finished a repository overview: OpenCode timed out waiting for response headers at ~62K tokens. Measured MiniCPM5 (balanced) time to first token with repository source prompts, cold (nonce at the start), FLM 1.0.15:

| Prompt tokens | 3.5K | 7.2K | 14.1K | 28.5K | 41.9K | 56.0K |
| --- | --- | --- | --- | --- | --- | --- |
| First token | 3.1 s | 7.2 s | 17.2 s | 51.2 s | 94.5 s | 154.0 s |

Prefill is superlinear (~1,000 tok/s short, ~360 tok/s at 56K). **Correction (same day): FLM's prefix cache works.** The first cache test appended text inside the same user message, which never matches a snapshot (snapshots end at the assistant-turn boundary). With a real second turn (turn 1 + the model reply + a new user message), MiniCPM5 went from 37.6 s to 0.8 s first token at 25K tokens (`cached_tokens` 24,983 of 25,009), qwen3.5:4b from 22.2 s to 1.0 s. The FLM log of the timed-out `hos chat` shows hits on most steps; the slow steps were (a) large tool results added in one step (7.2K cached of 24K: 30 s; 5.1K cached of 27.9K after a side request diverged: 42 s), and (b) the request that overflowed the 32K server window (engine context cleared, 40.9K tokens prefilled from scratch). So the cost of a step is the new tokens since the last matching snapshot, not the whole conversation. Decision unchanged for now, reason corrected: 32K per profile with compaction near 20K keeps the server from overflowing and keeps the re-prefill after compaction short; small reads matter most. A larger window (48–64K) is plausible with the cache and should be measured on real `hos chat` sessions (FLM log: `journalctl --user -u hos-npu | grep "Request done"`).

## GPU long-task evaluation (proposed, not measured here)

A reported 174.1 tok/s at ~57K context does not establish a memory or quality limit. See [GPU_PROFILES.md](GPU_PROFILES.md) for tested-offline implementation of larger selectable windows, higher GPU step caps, improved shell permissions and the host acceptance protocol. The 128K baseline remains the default; no 512K or 1M throughput/quality claim until measured on this machine.
