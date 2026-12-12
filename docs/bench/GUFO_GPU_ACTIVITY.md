# Gufo GPU activity control

The December 12, 2026 workstation check ran Gufo 0.41.0 with Q4/MTP, a 128K context, one slot and text input. Each diagnostic held the GPU-only HOS experiment reservation. The managed NPU service stayed inactive. External NPU workloads retained their device access.

| GPU-only control | Completed requests | Device evidence | Cleanup |
| --- | --- | --- | --- |
| Managed production service | Two 256-token requests in 1.509 s and 1.524 s, or 169.6 and 168.0 tokens/s end to end | Zero eligible per-client DRM engine keys before and after each request. Device-wide busy samples ranged from 19% to 95%. | GPU service stopped and its port closed |
| Isolated ROCprofiler companion | Two 256-token requests in 1.573 s and 1.578 s | 80,022 kernel records with positive duration. 37,363 and 37,267 fell numerically inside the respective host monotonic request windows without an offset. | The profiler wrote the trace on SIGTERM. The container required forced shutdown, exited 137 and was removed. |

Minimum sampled available host memory was 63.71 GiB for the managed service and 64.81 GiB for the profiled control. The managed service used the same systemd invocation, container and cgroup throughout both requests.

The profiled control used the official Gufo 0.41.0 developer image, pinned to `ghcr.io/gufo-org/toolboxes/gufo-dev@sha256:1e28365e3d4ad9b763670f7fb7206aeb8fc05d0efe47f53355b1ba7c13a3e777`. Its Gufo engine revision and executable path matched the production image. Run a profiler repeat under `hos experiment` with a network-isolated container, only the GPU devices, read-only model weights, a private trace directory and a writable private mount at `/home/gufo`. Use `rocprofv3 --kernel-trace --output-format csv` and send HTTP requests through container loopback. A read-only native home caused earlier trace flush attempts to fail when ROCprofiler tried to create `/home/gufo/.rocprofv3`. [Gufo companion image](https://github.com/gufo-org/toolboxes/pkgs/container/toolboxes%2Fgufo-dev/1724341494?tag=0.41.0) · [ROCprofiler kernel traces](https://rocm.docs.amd.com/projects/rocprofiler-sdk/en/docs-10.1.0/how-to/using-rocprofv3.html#kernel-trace)

The existing physical validator uses DRM counters and would refuse this Gufo workload at the GPU-only control. The perf trace establishes GPU dispatch for the isolated process. It shared the host time namespace, but the trace clock offset still needs independent validation. A qualified two-device run still requires a verified GPU timing source, a dedicated NPU window, and attributed progress from both devices in the same bounded interval.
