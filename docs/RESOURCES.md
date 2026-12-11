# Hardware arbitration and model lifecycle

## Default profiles

| Mode | GPU inference | NPU inference | Experiment |
| --- | --- | --- | --- |
| Idle | unloaded | unloaded | none |
| GPU worker | Gufo loaded | unchanged (an NPU worker may run) | prohibited |
| NPU worker | unchanged (a GPU worker may run) | FLM, model chosen per job (`--npu-profile`) | allowed |
| Experiment (default) | stopped, GPU lease held | NPU workers stay available | GPU only |
| Experiment `--exclusive` | stopped | stopped, NPU lease held | both |

Strix Halo GPU and NPU share memory bandwidth, power and thermal budgets. Concurrent heavy ROCm and XDNA workloads have also triggered firmware timeouts on some systems: https://github.com/amd/xdna-driver/issues/1605 . Re-check contention after driver, firmware or model changes with `hos validate` (VALIDATION.md section E).

## Reserve GPU for research

```bash
hos experiment -- ./run-benchmark.sh --your-flags
```

The wrapper first reserves the GPU lane (and the NPU lane with `--exclusive`) to prevent new inference requests. It then obtains the admission lock, waits for current lease holders, and checks for in-flight passthrough requests. It stops managed services only after draining them and verifies unit state, service ports and Gufo container removal. If the gateway status is missing or malformed, the wrapper proceeds only when no live shared workers are registered and the affected backend is already fully stopped. The foreground command inherits both the reservation and accelerator locks. GPU jobs return BUSY (exit 75), and NPU jobs also return BUSY under `--exclusive`. Ctrl-C cancels a waiting reservation. The wrapper propagates the command's exit code. Later workers may start models on demand.

Explicit shared workers reuse a running model owned by a different HOS lease holder. HOS serializes registration with startup and checks total shared memory headroom across both accelerators. `HOS_SHARE_SESSION_GIB` sets the extra uncommitted headroom reserved per worker (default 2 GiB). This is separate from the resident model footprint already reflected in `MemAvailable`. A measured, fully preallocated profile can explicitly set zero additional headroom. Each reservation persists until the worker detaches or its process exits. HOS does not credit per-worker memory materialization because the backend telemetry cannot attribute allocations reliably. A later model start on the other lane must keep this reserved headroom available.

This is cooperative per-user coordination, not a machine-wide device scheduler. The wrapper cannot detect all unrelated GPU processes, another user's jobs or detached workloads. Use `sudo fuser -v /dev/kfd /dev/dri/renderD*` and GPU telemetry to check external workloads; inspect rather than kill indiscriminately. KDE/compositor activity is expected. Do not launch research outside the wrapper. Keep the experiment in the foreground for its full GPU lifetime. On hard kill, power loss or detached child processes, recheck processes, service state and memory before any experiment. The model service RuntimeMaxSec is a last-resort bound, not an idle timer.

## NPU always available (default since 2026-12-09)

Owner decision: the NPU is the "free" accelerator and stays available. `hos experiment` reserves only the GPU and stops only the GPU model; NPU workers (explorer, triage, documenter, light-editor; 32K context) keep running and can start during experiments. GPU and NPU workers also run side by side, each holding only its own lease, and `--backend auto` tries the NPU first for eligible roles. Evidence: docs/TUNING.md (paired GPU+NPU load: no kernel errors, no measurable GPU slowdown beyond run-to-run noise). For latency-sensitive experiments reserve both with:
```bash
hos experiment --exclusive -- ./latency-sensitive-experiment.sh
```
`--allow-npu` is accepted as a deprecated no-op. Keep watching kernel logs (amdgpu/amdxdna), resident memory and thermals; if contention or errors appear, use `--exclusive` and record it.

## Unified-memory admission

Both models can be resident at once and share the 125 GiB, so every worker checks before starting its model: it is refused, with a message naming the knobs, if `MemAvailable - footprint < floor`. Floor `HOS_MEM_FLOOR_GIB` (default 16), footprints `HOS_GPU_FOOTPRINT_GIB` (default 34: Qwen4 UD-Q4_K_XL at 128K measured 32.3 GiB) and `HOS_NPU_FOOTPRINT_GIB="light=7.5 balanced=20 fast=21 quality=44"` (TUNING.md cgroup measurements, rounded up), all in host.env. The experiment itself is not checked. `hos status` shows the floor and the current MemAvailable. With a GPU worker up, the `quality` NPU profile needs about 78 GiB for both models.

## Offloading project jobs

While a local model is up (`hos status` says "local model active"), the supervisor sends all non-timed compute of the project (training, oracle builds, scoring, caches, sweeps, renders, long test shards, GPU or heavy CPU) to other hardware, so this machine keeps serving local agents. HOS and its workers always stay here; only the project's jobs move. Only timed local-accelerator experiments stay on this machine, under `hos experiment`. List the submit commands in `HOS_JOB_OFFLOAD_COMMANDS` (host.env, comma-separated prefixes such as `sw-cluster-run,ssh rtx4090`). `hos status` prints them, and `gen-opencode-config.py --install` lets implementer and tester workers run exactly those prefixes (PERMISSIONS.md). Nothing else enforces this.

## Context windows

GPU worker: 128K (`gufo serve --context 131072`, OpenCode `limit.context` 131072, output 8192). NPU worker: 32K for every profile (`flm serve --ctx-len 32768`, hos `NPU_CONTEXT`, OpenCode `limit.context`) with an explicit `compaction.buffer` of 12K, so compaction starts near 20K tokens. FLM keeps a prefix cache (a step costs only the tokens since the last matching snapshot), but uncached prefill is superlinear (MiniCPM5: 17 s at 14K, 51 s at 28K, 154 s at 56K; TUNING.md), so large tool results, compaction and window overflow are expensive. Larger windows (tried 128K on 2026-12-09) made `hos chat` time out. In-chat switching between NPU profiles stays valid because all share the same window; memory admission covers only the starting profile.

## NPU profiles

`hos worker --backend npu --npu-profile <name>` loads the model for that job only; the unit is stopped afterwards as before. hos writes the choice to `$XDG_RUNTIME_DIR/hos/npu.env`, `npu-server` reads it, and OpenCode runs `hos-npu/<name>`. Profiles (same names in `scripts/hos` and `config/opencode.json`, checked by a test): `light` (qwen3.5:4b), `balanced` (minicpm5:15b-a2.5b), `fast` (inkling-2-dflash2:mini), `quality` (qwen4:35b-a3b, default). NPU role restrictions are unchanged. Switching costs a model load (see TUNING.md for load times).

## Model storage tiers

Daily models stay on local NVMe; unused ones live on the NAS with a symlink left in place, so FastFlowLM still finds them (slower load, same generation speed: weights are copied into accelerator memory at load time). Configure `HOS_MODEL_ARCHIVE` and `HOS_DAILY_MODELS` in host.env, then:

```bash
hos models status                      # tier, size, last read of every Gufo/FLM model
hos models archive flm/Qwen3.5-2B-NPU2 # copy to NAS, verify, replace with symlink
hos models restore flm/Qwen3.5-2B-NPU2 # copy back to NVMe (NAS copy kept)
hos models tier --unused-days 14 --dry-run   # archive non-daily models not read for 14 days
```

The configured GPU model (`GUFO_MODEL_REL`) is always daily, and the Gufo container cannot follow a NAS symlink: `gpu-server` and `hos worker` refuse to start an archived GPU model until it is restored. Archive and restore hold all three leases, so no managed model loads while files move. "Last read" uses file access times (`relatime`, about daily resolution). Copies go through a `.hos-partial` folder and are verified by file count and size before the local copy is removed.

## Does Gufo unload when idle?

Gufo's documented server serves one model per process. Its connection idle timeout is not a model-unload timeout. Gufo explicitly supports llama-swap for on-demand loading, and llama-swap supports globalTTL/per-model ttl (seconds) and manual unload. See https://gufo.blog/docs/0.41.0/server#llama-swap and https://github.com/mostlygeek/llama-swap/blob/main/docs/config.example.yaml . I did not establish a native Gufo model-idle TTL.

HOS uses a stricter lifecycle: start on demand and stop the process/container after every job, including error/timeout paths. This releases model allocation rather than suspending execution. It costs a cold load per job; group related work into one bounded job, and benchmark load overhead. Disk files remain cached by the OS, which may retain reclaimable pages. Do not clear kernel caches indiscriminately. Unit state/closed port/container absence prove managed process termination, not a particular VRAM quantity; measure before accepting resource release.

A later warm development profile could use llama-swap TTL (e.g. 120 s) with a stop command that stops the actual container. The proxy itself must be stopped/inhibited for the entire experiment lease so a request cannot reload the model. Never run a separate unmanaged llama-swap proxy alongside HOS's strict workflow. That integration is intentionally not enabled in v0.

## Recovery

If a job is taking too long, interrupt its hos invocation normally; it attempts to terminate the child process group and stop its service. The next lease refuses to proceed if cleanup checks fail. Do not SIGSTOP inference to free memory. For emergency manual cleanup, after stopping all wrappers and checking that no experiment depends on them, use systemctl --user stop hos-gpu.service hos-npu.service and verify podman ps, ss -ltn, fuser and GPU/NPU telemetry. Do not force-kill unrelated processes.
