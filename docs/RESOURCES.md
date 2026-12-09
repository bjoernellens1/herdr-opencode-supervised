# Hardware arbitration and model lifecycle

## Default profiles

| Mode | GPU inference | NPU inference | Experiment |
| --- | --- | --- | --- |
| Idle | unloaded | unloaded | none |
| GPU worker | Gufo loaded | stopped | prohibited |
| NPU worker | stopped | small FLM | none or explicitly approved overlap |
| Strict experiment | stopped | stopped | exclusive managed lease |
| NPU overlap experiment | stopped | small FLM only | opt-in, after validation |

Strix Halo GPU and NPU share memory bandwidth, power and thermal budgets. Concurrent heavy ROCm and XDNA workloads have also triggered firmware timeouts on some systems: https://github.com/amd/xdna-driver/issues/1605 . This is why strict mode is default; even NPU-only inference is not assumed to be harmless.

## Reserve GPU for research

```bash
hos experiment -- ./run-benchmark.sh --your-flags
```

The wrapper obtains the admission lock, waits for current managed jobs to finish (Ctrl-C cancels waiting), acquires both accelerator locks, stops both services, checks unit state and service ports plus absence of the named Gufo container, then starts the foreground command. Exit code is propagated. No auto-restart. While the experiment is running, GPU jobs return BUSY (exit 75), and NPU jobs also return BUSY in strict mode. When finished, later workers may start models again on demand.

This is cooperative per-user coordination, not a machine-wide device scheduler. The wrapper cannot detect all unrelated GPU processes, another user's jobs or detached workloads. Use `sudo fuser -v /dev/kfd /dev/dri/renderD*` and GPU telemetry to check external workloads; inspect rather than kill indiscriminately. KDE/compositor activity is expected. Do not launch research outside the wrapper. Keep the experiment in the foreground for its full GPU lifetime. On hard kill, power loss or detached child processes, recheck processes, service state and memory before any experiment. The model service RuntimeMaxSec is a last-resort bound, not an idle timer.

## Optional NPU during non-critical GPU jobs

After validating contention on this exact driver/firmware and recording the result (VALIDATION.md), create ~/.config/hos/npu-overlap-validated. Then explicitly choose:
```bash
hos experiment --allow-npu -- ./noncritical-experiment.sh
```
Only small NPU inference is allowed through the worker CLI; roles are restricted to explorer, triage, documenter, light-editor, with 8K context and no build/test permissions. GPU inference remains forbidden. Revoke validation marker after kernel, XRT, firmware, model, or workload changes. Do not use overlap for reported timing, tight VRAM budgets, sensor latency or critical experiments. Watch kernel logs, GPU latency, resident memory and thermal throttling; abort at first error.

## Does Gufo unload when idle?

Gufo's documented server serves one model per process. Its connection idle timeout is not a model-unload timeout. Gufo explicitly supports llama-swap for on-demand loading, and llama-swap supports globalTTL/per-model ttl (seconds) and manual unload. See https://gufo.blog/docs/0.41.0/server#llama-swap and https://github.com/mostlygeek/llama-swap/blob/main/docs/config.example.yaml . I did not establish a native Gufo model-idle TTL.

HOS uses a stricter lifecycle: start on demand and stop the process/container after every job, including error/timeout paths. This releases model allocation rather than suspending execution. It costs a cold load per job; group related work into one bounded job, and benchmark load overhead. Disk files remain cached by the OS, which may retain reclaimable pages. Do not clear kernel caches indiscriminately. Unit state/closed port/container absence prove managed process termination, not a particular VRAM quantity; measure before accepting resource release.

A later warm development profile could use llama-swap TTL (e.g. 120 s) with a stop command that stops the actual container. The proxy itself must be stopped/inhibited for the entire experiment lease so a request cannot reload the model. Never run a separate unmanaged llama-swap proxy alongside HOS's strict workflow. That integration is intentionally not enabled in v0.

## Recovery

If a job is taking too long, interrupt its hos invocation normally; it attempts to terminate the child process group and stop its service. The next lease refuses to proceed if cleanup checks fail. Do not SIGSTOP inference to free memory. For emergency manual cleanup, after stopping all wrappers and checking that no experiment depends on them, use systemctl --user stop hos-gpu.service hos-npu.service and verify podman ps, ss -ltn, fuser and GPU/NPU telemetry. Do not force-kill unrelated processes.
