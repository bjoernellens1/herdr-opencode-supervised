# Gufo GPU activity control

The December 12, 2026 workstation check ran Gufo 0.41.0 with Q4/MTP, a 128K context, one slot and text input. Each diagnostic held the GPU-only HOS experiment reservation. The managed NPU service stayed inactive. External NPU workloads retained their device access.

| GPU-only control | Completed requests | Device evidence | Cleanup |
| --- | --- | --- | --- |
| Managed production service | Two 256-token requests in 1.509 s and 1.524 s, or 169.6 and 168.0 tokens/s end to end | Zero eligible per-client DRM engine keys before and after each request. Device-wide busy samples ranged from 19% to 95%. | GPU service stopped and its port closed |
| Isolated ROCprofiler companion | Two 256-token requests in 1.573 s and 1.578 s | 80,022 kernel records with positive duration. 37,363 and 37,267 fell numerically inside the respective host monotonic request windows without an offset. | The profiler wrote the trace on SIGTERM. The container required forced shutdown, exited 137 and was removed. |
| Isolated ROCprofiler with Podman init | Two 128-token requests in 0.899 s and 0.880 s | 46,065 kernel records with positive duration. 20,775 and 19,907 fell inside the respective host monotonic request windows without an offset. | The profiler flushed on SIGTERM, exited 143 and was removed without a forced stop. |

Minimum sampled available host memory was 63.71 GiB for the managed service, 64.81 GiB for the first profiled control and 64.73 GiB for the repeat. The managed service used the same systemd invocation, container and cgroup throughout both requests.

The profiled control used the official Gufo 0.41.0 developer image, pinned to `ghcr.io/gufo-org/toolboxes/gufo-dev@sha256:1e28365e3d4ad9b763670f7fb7206aeb8fc05d0efe47f53355b1ba7c13a3e777`. Its Gufo engine revision and executable path matched the production image. Run a profiler repeat under `hos experiment` with Podman `--init`, a network-isolated container, only the GPU devices, read-only model weights, a private trace directory and a writable private mount at `/home/gufo`. Use `rocprofv3 --kernel-trace --output-format csv` and send HTTP requests through container loopback. A read-only native home caused earlier trace flush attempts to fail when ROCprofiler tried to create `/home/gufo/.rocprofv3`. [Gufo companion image](https://github.com/gufo-org/toolboxes/pkgs/container/toolboxes%2Fgufo-dev/1724341494?tag=0.41.0) · [ROCprofiler kernel traces](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/docs-10.1.0/how-to/using-rocprofv3.html#kernel-trace)

The existing physical validator uses DRM counters and would refuse this Gufo workload at the GPU-only control. In a separate device-free container using the same image, 32 SDK timestamp calls fell within their surrounding monotonic reads, with a maximum bracket of 17.4 µs.

## Calibrated GPU-only replay

A follow-up campaign held one GPU-only HOS reservation across a HIP clock witness, two isolated Gufo inference requests and a second clock witness. Each calibration launched one warmup and 12 timed HIP kernels, synchronized each launch, and read back its expected result. The application and all three profiling invocations shared the host time namespace.

| Measurement | Result |
| --- | --- |
| Before Gufo | CSV-to-host clock offset bounded to −8,966 through 3,036 ns |
| After Gufo | CSV-to-host clock offset bounded to −8,825 through 3,127 ns |
| Gufo trace | 46,087 positive-duration GPU dispatches for AMD `0000:c4:00.0`, `renderD128` |
| Dispatches contained after expanding by clock uncertainty | 20,770 and 19,935 across the two successful 128-token requests |
| Cleanup | Gufo flushed on SIGTERM, exited 143 and was removed. The managed NPU stayed inactive. |

Use `gufo-profiler-clock.py capture` inside the pinned, device-isolated ROCprofiler container for each clock witness. Keep the two witness receipts under `before/` and `after/`, with `capture.json` and the private `trace/` output in each. Record the host time namespace at `host-time-namespace` and preserve the Gufo run directory with `trace-result.json` and its own private trace. Use `ROCPROF_AGENT_INDEX=relative` on all profiler invocations. The `replay` subcommand takes the expected trace directory component, namespace PID, PCI address, render minor and pre-launch realtime bound from the launcher. It verifies the requested GPU in the CSV and expands the dispatch intervals by the combined calibration bounds.

Offline replay can also score previously recorded XDNA samples. The optional JSON input contains `request_spans_s` and `samples`. Each sample has monotonic `started` and `ended` times in seconds and a `contexts` list of `[pid, context_id, completions, errors]` entries.

## Managed GPU-only control

The managed profiler launcher completed two 128-token Gufo requests under both HOS reservations. It verified the temporary systemd override, the running Gufo process and namespace PID, the exact Podman CID, and the AMD PCI device. The profiler left 98,282 dispatches, including 45,473 and 45,780 wholly inside the two request windows after applying the combined CSV-to-host clock bound of −8,986 through 3,257 ns. Gufo exited on SIGTERM, its container was removed, and the original unit definition was restored. The managed NPU stayed inactive. The full paired trial needs a dedicated NPU window. [Managed overlap command](../VALIDATION.md#e2-gpu-llm-server-and-npu-llm-server-at-the-same-time)
