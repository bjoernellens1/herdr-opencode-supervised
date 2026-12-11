# GPU context benchmark (measured on host, Qwen4-35B-A3B Q4_K_XL, MTP, Gufo 0.41.0)

Harness: `hos experiment scripts/hos-bench-context --context N --fills ... [--disk-gib G --restart-recheck] --out F`.
Raw results: `docs/bench/`. Prompts are real HOS repository text with one needle at 50% depth.

| Context | Prompt tokens | Cold TTFT | Cold prefill | Warm TTFT (cached) | Needle |
|---|---:|---:|---:|---:|:--:|
| 131072 | 8K / 28K / 56K / 103K | 3.5 / 10.8 / 19.8 / 34.1 s | 2.3–3.0K t/s | 1.3 / 1.2 / 0.31 / 0.32 s | ok |
| 524288 | 28K / 110K / 227K / 354K | 12 / 37 / 82 / 136 s | 2.35–2.95K t/s | 0.6–1.2 s (≥99% cached) | ok |

524288, disk cache 64 GiB: load 22 s, peak GTT +41.8 GiB, MemAvailable drop 60 GiB (includes RAM cache),
GTT back to 0 after stop, 24 GiB on NVMe after the run. Decode at depth 108–170 t/s (300-token count task;
variable because MTP acceptance depends on output). After a full server restart the 354K prompt was
re-served with 264K tokens cached from disk: TTFT 58 s vs 136 s cold, answer correct.

Not yet measured: 1M, agent-loop quality at 512K, compaction behaviour, NPU overlap.

## Agent-loop comparison and default
Identical implementation task (see `docs/VALIDATION.md`): 128K finished in 337 s, 512K in 514 s, both accepted on the first
attempt with the working context under ~35K tokens. A first 512K attempt stalled (`docs/bench/stall-f3a-gufo.log`). Default
stays **131072**; 512K (`HOS_GPU_CONTEXT=524288`, RAM cache 12, optional disk cache) is for tasks that need >100K working
context. Do not run 512K unattended without the worker timeout; stall root cause is open.
