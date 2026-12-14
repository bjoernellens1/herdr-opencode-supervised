# Historical Q4 512K stall replay

## What the archive establishes

The startup records identify Q4, MTP, one 524,288-token session, 12 GiB RAM cache and a
64 GiB disk cap. The checked-in server log records eight completed Chat requests, r3
through r10. r2 was model discovery. r3 and r4 arrived in the same logged second.
The r10 completion reports 25,276 prompt tokens, 19,823 reused, 5,453 prefilled,
224 generated, 2,655.8 ms to first token and 4,684.2 ms overall.

| Last visible event | Recorded value |
|---|---|
| r11 received | 91,414 request-body bytes at 16:29:31 in the server log |
| Adjacent cache acquire | 25,500 tokens selected from live state and zero restored bytes |
| Adjacent cost estimate | Target 25,874 tokens and 227.760154 ms estimated prefill |
| Adjacent persistence refusal | `min_step` at 25,868 tokens for checkpoint 95958 |
| Last adjacent publication | 671,490,832 payload bytes at 25,500 tokens for checkpoint 95934 |
| r11 completion | Absent from the capture |

The cache lines lack a request ID. Their order shows what was logged around r11,
with no causal attribution to a specific scheduler or disk operation. The
[incident entry](../VALIDATION.md) separately reports over 12 minutes of keepalives
without tokens, GPU utilization near 100% at roughly 37 W, container CPU near 104% and
no observed kernel GPU message. Its timestamp is written as 17:29:31. The archived
server log does not specify a timezone. Disk completion, RAM exhaustion and MTP
involvement remain unproven.
The later successful synthetic retrieval and the successful second agent attempt
establish that the incident was intermittent. [Checked-in server log](stall-f3a-gufo.log)

## Prepare matched inputs offline

```sh
python3 docs/bench/gufo-stall-pack.py --run-id q4-stall-001 --out /private/q4-stall-pack
python3 -m unittest discover -s tests -p test_gufo_stall_pack.py -v
```

The pack uses ASCII synthetic evidence, simulated tool-history messages and an
append-only transcript. The baseline byte sizes match the nine historical Chat
requests in arrival order, and the manifest includes per-file SHA-256, sizes and
allowlisted historical metrics. Tokenization and generated frontiers must be measured
on the candidate. The original messages, tool arguments and model outputs are absent.
The baseline replay sends requests sequentially. Once it is measured, repeat initial
r3/r4 overlap as a separate concurrency control if needed.

Keep the pinned Gufo v0.41.0 image digest, exact Q4 shard digests, one session, text-only
mode, server thinking off, explicit request effort medium, and cache RAM 12 GiB fixed
across arms. Keep the rendered inputs and their ordering fixed. Start in private,
known cache state and record any retained state. HOS derives the SSD namespace from
the image, model-file identity and several profile settings. Use a reserved candidate
namespace isolated from production, and keep production cache contents intact.

| Arm | Single difference from the baseline |
|---|---|
| `baseline` | 512K, MTP, SSD 64 GiB, native watchdog off |
| `disk-off` | `HOS_GPU_CACHE_DISK_GIB=0` |
| `mtp-off` | `GUFO_SPECULATIVE=off` |
| `128k` | `HOS_GPU_CONTEXT=131072`, with explicit RAM 12 GiB |
| No-persist request control | Keep the baseline service and generate a second pack with `--request-control no-persist` |
| No-reuse request control | Keep the baseline service and use `--request-control no-reuse` |
| `watchdog` | `HOS_GPU_STALL_TIMEOUT_MS=300000` |
| `progress-control` | `HOS_GPU_STALL_TIMEOUT_MS=60000`, for the separate cold prefill |

A no-reuse request can still leave a checkpoint. No-persist keeps new checkpoints
out of the disk tier. Alternate baseline and disk-off trials with distinct initial
cache state. Record non-reproduction and aborts as well as recurrent stalls.
[Gufo per-request cache controls](https://gufo.blog/docs/0.41.0/cache#per-request-controls)

## Reserved managed replay

Stage the managed campaign without opening the GPU service or taking a lease.

```bash
python3 docs/bench/gufo-stall-replay.py prepare --out /private/q4-stall-replay \
  --models /absolute/path/to/local/hos/models \
  --image 'ghcr.io/gufo-org/toolboxes/gufo-runtime:0.41.0@sha256:<approved-digest>'
# After the benchmark window is available:
scripts/hos experiment --exclusive -- python3 docs/bench/gufo-stall-replay.py \
  run --out /private/q4-stall-replay
```

Use the approved, locally present image and original Q4 shards. The launcher checks
normal memory admission, the exclusive lease, the private runtime drop-in and the
running managed invocation. It verifies the native profile before each request.
The first arm uses the historical 512K MTP, RAM12 and SSD64 settings with a 300-second
native watchdog. Each arm gets its own fresh cache directory and container identity.
The 64 GiB cache cap is Gufo's budget. Use a private filesystem path with at least
65 GiB available. The managed service uses the original launcher with two staged
substitutions for the cache root and container name.

The launcher records request size and digest, HTTP status, native request ID,
progress counts and native loss/exit evidence. The two comparisons keep the
watchdog enabled and run only if the baseline's r11 request matches the native
scheduler timeout and exit 75, with all eight earlier requests completed. Completed
replay without a recurrence and inconclusive failure leave the comparisons off.
Each arm has a 20-minute request budget and a 520-second per-request limit.
The launcher removes only its verified drop-in and scratch tree after the managed
invocation is released. If ownership cannot be verified or the launcher is forcibly
terminated, it retains scratch state for inspection. The drop-in requires an open
file descriptor owned by the launcher, so an abandoned drop-in refuses to start
the candidate.

### Synthetic historical token and queue shape

The first guarded byte-size replay completed all nine requests. Its final
request measured 21,714 prompt tokens, including 21,108 reused tokens. The
historical adjacent cache lines show a 25,874-token target and 25,500 tokens
selected for reuse. The archived r4 also queued behind r3 for 1,602.6 ms.

Use a new private run directory to stage a token-count approximation with the
same managed profile and leases. Preparation uses the archived counters and
local model file identities. It sends no requests.

```bash
python3 docs/bench/gufo-stall-replay.py prepare --historical-shape \
  --out /private/q4-stall-shape --models /absolute/path/to/local/hos/models \
  --image 'ghcr.io/gufo-org/toolboxes/gufo-runtime:0.41.0@sha256:<approved-digest>' \
  --run-id q4-stall-shape
# During a separately reserved run:
scripts/hos experiment --exclusive -- python3 docs/bench/gufo-stall-replay.py \
  run --out /private/q4-stall-shape
```

In the reserved run, Gufo counts synthetic rendered input before generation.
Eight count requests per turn bound the calibration. The target tolerance is
the greater of 24 tokens and 0.5%. Synthetic body sizes can differ from the
archive. The two initial requests use separate prefixes and 20-second
request ceilings. The second follows observed processing of the first.
Measure one processing and one pending native request, then a drained queue
before the remaining turns. Missing overlap leaves the trial inconclusive.

Each terminal `cache_n + prompt_n` is compared with the native pre-count.
Cache reuse must be within 64 tokens of the cold targets, and within 512
tokens of the warm targets, to qualify the synthetic shape. The final target
is derived from adjacent logs with no request ID. If r11 stalls, the first
eight completed turns establish the observed prefix history. The report
preserves missing final cache measurements. The original request bytes,
generated history and persisted cache state are unavailable.

The disk-off and MTP-off controls still require the correlated native
`device_lost`, watchdog timeout and exit 75 on the staged baseline with a
qualified overlap and prior prefix history. The controls then use the exact
calibrated request bytes with separate private cache directories. The report
keeps expected and observed counters, request digests and service evidence.

On 2026-12-11, the managed synthetic replay completed all nine requests and
qualified the one-processing, one-pending overlap and its subsequent drain.
All nine counted prompt sizes and reuse frontiers met their tolerances. The
final request counted 25,915 prompt tokens, reused 25,236 against the 25,500
target, started output after 0.308 s and completed after 5.872 s. Gufo showed
no correlated device loss. Neither conditional comparison ran. The whole
reservation lasted 56.638 s. Both managed units were inactive afterward,
the private container and drop-in were removed, the four checked leases were
free, and the original profile digest was unchanged.

The preceding attempt stopped before sending requests because systemd exposed
the main PID before its staged environment was readable. The verified private
invocation was cleaned up. The retry pinned the first fresh invocation and
waited for the exact staged environment before admitting requests.

The following manual procedure supports separate controls outside the managed campaign.

After other benchmarks release the accelerators, use `hos experiment --exclusive`
with the approved absolute `HOS_HOST_ENV` of the selected arm. Start the candidate
through the existing managed `hos-gpu.service` in that reservation and complete
normal memory admission before loading. Verify the actual runtime and hold the
reservation through teardown. The replay guard checks both inherited experiment
and lane leases, the active systemd invocation, its profile and launch arguments,
native readiness and properties, and the available-memory floor. It has no service
lifecycle operations.

Enter the reserved shell and run the fixed-profile memory preflight before loading
the managed candidate.

```bash
env HOS_HOST_ENV=/absolute/path/to/approved-arm.env scripts/hos experiment --exclusive -- bash
# Inside the reserved shell:
python3 - <<'PY'
import runpy

hos = runpy.run_path("scripts/hos")
hos["require_exclusive_experiment_fds"]()
hos["check_memory"]("gpu", hos["host_env"]())
PY
```

Run this in the existing reserved foreground shell after that candidate is ready.
Use a private report directory and the synthetic pack produced above.

```bash
set -o pipefail
stall_arm=baseline
stall_cases=(r3 r4 r5 r6 r7 r8 r9 r10 r11)
stall_pack=/private/q4-stall-pack
stall_report=/private/q4-stall-results
stall_invocation=$(systemctl --user show --value --property=InvocationID hos-gpu.service)
if mkdir -m 700 "$stall_report"; then
  for stall_case in "${stall_cases[@]}"; do
    python3 docs/bench/gufo-stall-pack.py --verify-arm "$stall_arm" --invocation "$stall_invocation" || break
    curl --noproxy '*' --silent --show-error --no-buffer --fail-with-body --max-time 600 \
      --dump-header "$stall_report/$stall_case.headers" -H 'Content-Type: application/json' \
      --data-binary "@$stall_pack/$stall_case.json" http://127.0.0.1:18080/v1/chat/completions \
      | python3 docs/bench/gufo-stall-pack.py --summarize-stream > "$stall_report/$stall_case.json" || break
  done
fi
```

Record `X-Request-ID`, terminal status, the last increasing prefill count or model
delta, memory and device utilization, and the native service invocation before each
request. When a request fails, save the bounded summary and check the matching native
log before any further action. Keep the HTTP headers and host diagnostics private.
Use an allowlisted timeline for an upstream report. Content tracing is unnecessary.

## Distinguish cold prefill from a reproduced native stall

Prepare a separate, private run directory for the positive control. Reuse the
same reviewed Q4 model root and pinned image digest as the stall replay.

```bash
python3 docs/bench/gufo-stall-replay.py prepare --cold-prefill --out /private/q4-cold-prefill \
  --models /absolute/path/to/local/hos/models \
  --image 'ghcr.io/gufo-org/toolboxes/gufo-runtime:0.41.0@sha256:<approved-digest>'
# After the existing accelerator owner releases both accelerators:
scripts/hos experiment --exclusive -- python3 docs/bench/gufo-stall-replay.py \
  run --out /private/q4-cold-prefill
```

The `progress-control` arm starts the managed Q4/MTP 512K candidate with one
slot, RAM12, a private SSD64 cache cap and a 60-second native watchdog. It uses
at most eight native token-count requests to find a synthetic input of
210,000–222,000 rendered tokens. That band targets roughly 71–95 seconds of
prefill using the observed Q4 rates. It sends the exact counted body once,
with both cache reuse and persistence disabled and generation capped at 16
tokens. The generation request has a 180-second ceiling.

The result requires positive uncached token progress before and after 60 seconds,
complete native prompt accounting with zero cached tokens, a first generated
output after 60 seconds and a terminal stream without error. The same managed
invocation and memory floor are checked after completion. A clean completion
before the threshold leaves the control inconclusive. The calibration and
summary keep counts, timings and request digests. Plan about two to three
minutes including load and cleanup. The 300-second stall-reproduction arm
and gateway request deadlines remain separate.
[Q4 context timings](../CONTEXT_BENCH.md) · [Gufo 0.41 native prompt progress](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/server.md#prompt-progress)

For a reproducible stall, require an admitted request with no advancing prefill
or model output, and correlate its request ID with Gufo's native loss log and
the unit's exit evidence. Heartbeats and successful health polls alone do not
establish progress. Native Gufo v0.41.0 reports `event=device_lost`, HTTP 503 or
a terminal SSE error according to when headers committed, and exit 75. A 300-second
timeout can take up to about 450 seconds to detect, with teardown bounded separately.
A client timeout or an operator stop without that native evidence is a different
recorded outcome. The HOS gateway request watchdog and managed recovery with shared
clients are separate tests. [Gufo native loss and progress semantics](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/server.md#lifecycle-and-limits)

The CPU recovery check in `test_gateway_watchdog.py` runs the HOS gateway
with a private HOS lease and a scripted upstream process. One request gets
a terminal `device_lost` SSE event and the upstream exits with status 75.
An already-streaming peer receives an incomplete stream. The gateway drains
both requests and refuses new traffic while the shared owner still holds
the lease. An explicit replacement process on the same port receives only
the fresh request. The fixture verifies the transport and lease behavior.
A second private process test exercises a lane owned by the gateway. Gufo's
scripted exit leaves the gateway holding its original lease. An unfinished peer
stream drains, and fresh requests receive 503 during unverified container cleanup
or an experiment reservation. Once both clear, the next request rechecks memory,
starts one replacement under the same gateway lease and reaches only that new
process. Both old requests remain failed. Physical Gufo device-loss detection and
replacement still require host evidence.

Report repeated stalls by arm, actual cache, prompt and generated counts, memory
floor, the last progress point and native error or exit evidence. An apparent
difference across a single pair is a lead. The baseline and controls still require
reserved host replay before assigning a root cause or selecting a production timeout.

### Managed process-local device-loss and restart

Build the upstream `device_loss_faults` CMake target from Gufo revision
`06aea4c2a05a199eb053e10a14ec6ee4b858673f`, the engine revision of the pinned
0.41.0 runtime image. Record the helper SHA-256. The helper loads only in the
faulted Gufo process inside the disposable managed container. HOS holds the
exclusive experiment leases and checks normal admission before each managed
start. [Pinned Gufo process tests](https://github.com/gufo-org/gufo/blob/06aea4c2a05a199eb053e10a14ec6ee4b858673f/tests/functional/README.md#device-loss-process-tests)

```bash
hos experiment --exclusive -- python3 -B docs/bench/gufo-managed-device-loss.py \
  --library /absolute/private/libdevice_loss_faults.so \
  --sha256 <reviewed-helper-sha256> --output /absolute/private/new-receipt
```

On 2026-12-12, two runs used the installed Q4/MTP 128K single-slot profile.
Each warmed the model with a 64-token completion and 67 speculative draft
tokens. The guarded process-local fault then returned HTTP 503
`device_lost` without `Retry-After`. The correlated service invocation
recorded the native loss and shutdown and exited normally with status 75.
The helper recorded injection and confirmation without dead-context cleanup.
A separate managed invocation with the ordinary launcher completed a new
64-token request. Both invocations released, and the normal service states
and external NPU holders matched the pre-run checks. The injected request
was sent once. Physical reset and automatic gateway replacement after a real
GPU failure remain separate acceptance checks.

### Blocked-writer probe on the pinned image

A 2026-12-12 host run tried the pinned upstream blocked-writer case with the
same managed Q4/MTP profile. The warm request and the streaming request
completed, including all 128 requested streaming tokens. The writer-block
marker was absent, so the wrapper left the fault disarmed.
The service and all four leases returned to their pre-run state.

The pinned server uses the asynchronous Rust HTTP transport. Qualification
of its blocked-writer shutdown path remains open. This outcome leaves the
verified buffered device loss and the configurable scheduler timer as
separate tests. [Pinned upstream case](https://github.com/gufo-org/gufo/blob/06aea4c2a05a199eb053e10a14ec6ee4b858673f/tests/functional/device_loss.py)

### Managed scheduler timer expiry

```bash
hos experiment --exclusive -- python3 -B docs/bench/gufo-managed-scheduler-stall.py \
  --output /absolute/private/new-receipt
```

The runner checks the exact pinned image and executable, then builds a private
helper for one Qwen4 scheduler call. The helper pauses its own process just
before the HIP upload. The Gufo scheduler monitor continues running. The
managed Q4/MTP 128K single-slot profile uses `--stall-timeout-ms 60000` and
disables both checkpoint caches. HOS holds all four experiment leases.

On 2026-12-12 the release control resumed after 1.043 seconds and completed
32 tokens in the original invocation. The sustained hold ran on the same
scheduler thread. Gufo recorded its native scheduler-loss reason 70.934
seconds after the held upload and exited normally with status 75. The request
opened a native SSE stream and emitted zero model output. A separately
started clean invocation generated 64 tokens. Both managed invocations,
the four leases, the original configuration and the unrelated NPU holders
were verified after cleanup. The gateway-owned replacement replay is below.

The initial held run also recorded native expiry at 72.129 seconds and exit
75. Duplicate journal lines with different line endings caused its receipt
to fail before replacement. The completed rerun used the corrected parser.
Its private `native-gufo-scheduler-stall.VO5lD1/run/verification.json` receipt
has SHA-256 `ab6934d09de11a7b9852b6e46172c2658ea883217efd677ae8ad5e1ebae04e2d`.

### Gateway-owned replacement after native scheduler loss

```bash
hos experiment --exclusive -- python3 -B docs/bench/gufo-gateway-scheduler-recovery.py \
  --output /absolute/private/new-receipt
```

The private gateway uses the installed HOS lane and request handler logic with
isolated lease state and metrics. The outer HOS experiment holds and verifies
the four workstation leases. Only the private gateway starts the fault and
replacement invocations. The fixture pins the normal user service, container
identity, Gufo image and profile, and stops only the managed invocation it
can identify. It uses Q4/MTP at 128K with one slot.

On 2026-12-12, a native 32-token warm request exercised MTP. The next request
held the same process-local scheduler call and opened an SSE stream. Gufo
logged the exact 60,000 ms scheduler-loss reason at 74.181 seconds and exited
75. That request drained with zero model output. A private reservation
returned HTTP 503 with zero upstream POSTs and zero replacement starts.
The first fresh request after release alone reached a distinct managed
invocation and returned 32 tokens. The gateway retained its original private
lease across the fault and replacement, and the journals contained exactly
two POSTs on the old invocation and one on the replacement.

Both invocations and all four workstation leases released. The original host
configuration, service states and unrelated NPU holders were verified after
cleanup. The receipt is
`native-gufo-gateway-recovery.LhDOyI/run/verification.json` in the HOS
benchmark state directory with SHA-256
`9e0abbdc2a27eed27690d382ae9a9ac4b5f49634c2ce602ee275108439ff7f0a`.
The installed production gateway under a physical GPU reset remains a
separate qualification.

The December 13 workstation preflight found that PCI device `0000:c4:00.0`
backs both the display node and the KFD inference node at `renderD128`.
Two connectors on its display node reported `connected`, and KWin Wayland
and Xwayland were active. The HOS GPU service was inactive and its leases
were free. A physical reset on this host remains pending an approved
display-disruption window.

### Gateway-owned replacement after confirmed HIP loss

```bash
hos experiment --exclusive -- python3 -B docs/bench/gufo-gateway-hip-recovery.py \
  --library /absolute/private/libdevice_loss_faults.so \
  --sha256 <reviewed-helper-sha256> --output /absolute/private/new-receipt
```

The private lane loads the installed HOS gateway and verifies that the
gateway, runtime and GPU launcher match the reviewed checkout. The four
HOS experiment leases cover the real Q4/MTP 128K Gufo invocations. The
pinned upstream HIP helper runs only inside the first container.

The host run on 2026-12-12 completed a 32-token warm request with native
MTP speculation. The next request returned HTTP 503 with native
`device_lost`. Gufo confirmed the fault and exited normally with status
75. The gateway retained the same private lease, drained the request and
refused a new request during a fixture reservation. The native journal
showed exactly the warm and fault requests on the original invocation.
The first request after reservation release started a distinct invocation
and completed 32 tokens. The replacement journal showed only that fresh
request. Both invocations and all leases released.

The private receipt is `native-gufo-hip-gateway.AXyvku/run/verification.json`
under the HOS benchmark state directory, with SHA-256
`2f447f41ae4fcd9025a622b268759b5486256080187d5a382141bb8f9625832b`.
This validates a process-local HIP failure through the installed gateway
code in a private lane. Production gateway recovery after a physical
device reset remains open.

### Registered Pi continuation after a scheduler failure

```bash
python3 -B docs/bench/gufo-gateway-pi-recovery.py --replay \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package
```

The private scripted run used Pi 1.10.0, native Herdr, a linked checkout,
and the real HOS gateway. The interrupted shared turn failed and preserved
the original Pi UUID and committed transcript. A reservation blocked backend
replacement. Once released, the gateway retained its lease and prepared a
fresh backend. One explicit steer recalled the original key on the same
session. The original invocation received two requests and the replacement
received one. The private assignments and leases released.

The private close-delimited replay sends a stop reason, then closes the
upstream response before the terminal SSE event. A normal HTTP EOF alone
used to let the partial turn succeed. The gateway now withholds Pi finish
frames until it receives the complete `[DONE]` event. Pi reports the
interrupted turn as failed, preserves the committed transcript and recalls
the seed on one explicit continuation of the same UUID. The replacement
receives only the new request.

```bash
python3 -B docs/bench/gufo-gateway-pi-recovery.py --replay --close-delimited-loss \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package
```

The candidate gateway also completed one registered Pi request on an owned
physical Q4/MTP 128K single-slot Gufo invocation with 75.341 GiB minimum
available memory. The native slot, queue and accelerator leases released.
The installed shared-gateway fault and physical GPU reset remain separate
open gates.

```bash
hos experiment --exclusive -- python3 -B docs/bench/gufo-gateway-pi-recovery.py \
  --live --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package \
  --output /absolute/private/new-receipt
```

The physical Q4/MTP run used 128K and one slot. The process-local scheduler
hold expired after 68.271 s with the native 60,000 ms watchdog reason and
ordinary exit 75. The failed Pi turn preserved the committed transcript.
One explicit steer recalled the exact key on the same UUID after the
reservation cleared and the private gateway started its replacement.
The native journals contained two requests on the original invocation
and one on the replacement. Both invocations released their resources,
the workstation accelerator leases were free, and the host configuration
and unit drop-ins matched their preflight values.

The receipt is `native-pi-scheduler.uWqmhm/run/verification.json` in the
private HOS release-verification directory. Its SHA-256 is
`1a253e1c72bf104a365e0c9cd15b1c81c87a61942520f5c15464f5d125d7d2b9`.
The installed production gateway and physical GPU reset are tracked separately.

### Registered OpenCode continuation after a scheduler failure

Run the private CPU rehearsal first. The live arm uses the same Q4/MTP
128K single-slot profile and outer exclusive reservation as the Pi arm.

```sh
python3 -B docs/bench/gufo-gateway-pi-recovery.py --replay \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode

hos experiment --exclusive -- python3 -B docs/bench/gufo-gateway-pi-recovery.py \
  --live --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode \
  --output /absolute/path/to/new-opencode-recovery-receipt
```

On 2026-12-13, OpenCode 2.5.1 and Herdr 0.1.23 passed the CPU rehearsal
and the physical Gufo 0.41.0 run. The real scheduler watchdog reported
60,000 ms without progress, with exit status 75. The native expiry was
observed after 68.861 s. The private bridge held the fault response
until the exact operator cancellation and observed the disconnect.
The held response isolates the explicit recovery path from OpenCode's
normal retry behavior.

A reservation blocked the replacement until released. One explicit
steer then returned the key from the committed seed on the same native
OpenCode session, assignment and checkout. The native journals contained
two old invocation requests and one fresh invocation request. The
private registration and checkout lock cleared, both Gufo invocations
unloaded, and all experiment leases released. The installed gateway
was idle at both maintenance boundaries. This exercised the reviewed HOS source in an isolated
lane. The [ordinary installed OpenCode process-loss run](GUFO_MANAGED_Q4_SHARING.md#installed-opencode-process-loss-result)
subsequently verified failure delivery and continuation through the installed gateway.

### Native failure delivery and registered OpenCode retry

The delivered-fault arm uses the same canonical worker and staged physical
profile. It observes generation POSTs before HOS model admission. The
private bridge preserves whether the physical response finished its HTTP
framing and delivers the response before the worker exits.

```sh
hos experiment --exclusive -- python3 -B docs/bench/gufo-gateway-pi-recovery.py \
  --live --deliver-opencode-fault --hc /absolute/path/to/hc \
  --opencode /absolute/path/to/opencode --output /absolute/path/to/new-receipt
```

OpenCode 2.5.1 retried a delivered scripted 503 in the baseline. The retry
started a replacement backend before the fixture refused the repeated
prompt. A separately typed HTTP 503 `device_lost` probe also retried before
the fix. The gateway now retains the native error status and body for a
complete bounded JSON `device_lost` response and supplies
`X-Should-Retry: false`. Transient overload responses preserve their
existing retry headers. [OpenCode 2.5.1 retry implementation](https://github.com/anomalyco/opencode/blob/v2.5.1/packages/core/src/model-retry.ts)

A registered shared GPU OpenCode worker obtains a fresh attempt token for
each HOS invocation. The gateway records terminal loss or an interrupted
stream against that live registration. If the native client retries the
same attempt, the gateway refuses it before warming or forwarding to a
backend. An explicit steer opens a new attempt on the recorded session.
Legacy clients continue to use their existing admission path. The running
gateway also keeps an exact attempt fenced if it cannot persist the marker.
The framing regression delivers `[DONE]` while the upstream socket remains
open and checks that a missing finish reason fences a retry before admission.
The downstream-disconnect control verifies that a client closing a healthy
response does not retire the attempt.

On 2026-12-13, the physical Gufo 0.41.0 Q4/MTP 128K single-slot run
delivered a truncated HTTP 200 event stream. Native logs recorded the
60,000 ms scheduler watchdog reason and exit status 75. OpenCode sent
one repeated request that the gateway refused. The native session
recorded the scoped refusal as a failed turn. One explicit steer recalled
the seed on the same OpenCode session and checkout. The gateway observed
four generation POSTs. Gufo's journals contained two requests on the
original invocation and one on the replacement. Both services unloaded
and all leases released. This benchmark used a private gateway. See the
[installed process-loss result](GUFO_MANAGED_Q4_SHARING.md#installed-opencode-process-loss-result)
for the ordinary gateway qualification.

### Registered OpenCode continuation after process-local HIP loss

```bash
hos experiment --exclusive -- /usr/bin/python3 -B docs/bench/gufo-gateway-pi-recovery.py \
  --live --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode \
  --hip-loss-library /absolute/private/libdevice_loss_faults.so \
  --hip-loss-sha256 <reviewed-helper-sha256> --output /absolute/private/new-receipt
```

On 2026-12-14, the reserved Gufo 0.41.0 Q4/MTP 128K single-slot trial
confirmed process-local HIP loss during a native OpenCode 2.5.1 turn.
The original Gufo invocation reported `stream_error` and exited 75. It
returned HTTP 200 with a complete chunked SSE response containing the
`device_lost` event and `[DONE]`. The private bridge preserved the observed
HTTP framing and error body. The replay matched the three request body
digests at gateway ingress and native Gufo forwarding.

OpenCode attempted one retry. The gateway refused it before Gufo could
receive it and kept the original lease. A reservation blocked replacement
until release. One explicit steer recalled the committed seed in the same
native OpenCode session on a fresh invocation. Native logs contained two
requests in the original invocation and one in the replacement. Both
services and all leases released.

The private receipt SHA-256 is
`a7a785eba79f2c90472bfca4c26dd6cc9cd37d654e8bbe438efa695576f9e80a`.
The physical PCI reset and ordinary installed gateway gate remain open.

### Registered Pi continuation after process-local HIP loss

```bash
hos experiment --exclusive -- /usr/bin/python3 -B docs/bench/gufo-gateway-pi-recovery.py \
  --live --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pi-installation \
  --hip-loss-library /absolute/private/libdevice_loss_faults.so \
  --hip-loss-sha256 <reviewed-helper-sha256> --output /absolute/private/new-receipt
```

On 2026-12-14, the registered native Pi 1.10.0 worker used real Gufo
0.41.0 Q4/MTP at 128K with one slot. The reviewed fault helper was armed
inside the first invocation only. That invocation returned HTTP 200
with a complete chunked SSE response containing `device_lost` and
`[DONE]`, then exited 75. The private gateway matched its recorded Pi
ingress bytes to each request forwarded to Gufo. Pi marked the affected
turn failed and retained the committed seed transcript.

A reservation refused model replacement. One approved explicit steer
later recalled the seed on the same Pi session through a distinct Gufo
invocation. The two invocations saw two and one requests respectively.
The faulted request was never replayed. The private lane used the
installed gateway byte-for-byte, kept its original lease across
replacement, and released all experiment resources afterward. The
receipt SHA-256 is `c9f9bdd9dff78e710a6452be9f78fea599381617dc7b8b35e4e6ddd1194d0a86`.

The repeat on installed HOS `31a71d8` used the same private-lane
procedure. Gufo request `r27` returned a complete `device_lost` stream
and the process exited 75. Pi kept the native session and committed seed.
A reservation refused replacement until release. One explicit steer
recalled the seed on request `r11` through a distinct Gufo invocation.
The original gateway lease held through recovery, and both invocations
and all four experiment locks released. The private receipt SHA-256 is
`c9bb2177a89d758fd0b39e9abd2ab455d17570163267c2400ee11f85492a8c1f`.

### Installed native watchdog configuration

On 2026-12-14, the Linux workstation enabled `HOS_GPU_STALL_TIMEOUT_MS=300000`
in the existing Q4/MTP 128K profile. A short physical request through the
ordinary installed gateway verified that the actual Gufo process had
exactly one `--stall-timeout-ms 300000` argument. The 933-token prompt
returned the exact marker in 0.442 seconds on native request `r5` and the
owner unloaded after the normal idle interval. The receipt SHA-256 is
`6104590e33509c96c14c5984b7cb25183f07a4ba0fbcc3dfc4aab6c74ec15028`.

To repeat the startup attestation and marker check with the configured
timeout, reserve a managed GPU experiment window.

```bash
hos experiment --managed-gateway -- python3 -B docs/bench/gufo-managed-q4-sharing.py \
  --approved-managed-window --native-watchdog-ms 300000
```

The checked-in command also passed on the installed profile. Its receipt
SHA-256 is `d23b6072ada31650015552393bb6239525c6f21afb624ce2588ea4b301ff29b3`.
The healthy request checks the live setting and cleanup. The earlier expiry
and process-local HIP replays provide the private-lane fault evidence.

### Native HIP loss through the ordinary installed gateway

The Linux workstation passed a real Gufo Q4/MTP 128K fault and recovery on
the ordinary installed HOS gateway from `31a71d8`. The test used the
examined process-local helper in a one-shot managed GPU launcher. The
faulted invocation had reasoning and both retention caches disabled. It
returned HTTP 503 with `device_lost` on request `r5` and exited 75. After
the temporary runtime override was removed, the next request started a
stock managed Gufo invocation and generated 32 tokens on the original
gateway GPU lease. The native journals accounted for two original requests
and one replacement request. Normal idle unload freed both GPU locks. The
verified receipt SHA-256 is
`e0e32203ad0377131b1a2737103190bca527c2cc3fba3d9acfb89048ee0e99b3`.

An earlier test using the ordinary retention settings wedged after the
injected fault and required stopping its exact Gufo unit. Cache-enabled
fault behavior and a physical PCI reset remain open. The fault run uses
raw synthetic completions. The registered Pi continuity evidence is in the
private replay above.

```bash
hos experiment --managed-gateway -- python3 -B docs/bench/gufo-ordinary-hip-recovery.py \
  --approved-managed-window --library /absolute/private/libdevice_loss_faults.so \
  --sha256 <reviewed-helper-sha256> --output /absolute/private/new-receipt
```

Add `--one-gib-ram-cache` to isolate the RAM retention variable. Thinking and
SSD caching remain disabled in the faulted invocation. Before it arms the
fault, the probe records the exact native capacity for that invocation in
`cache-before-fault.json`. Both values must match (1 GiB RAM and zero SSD).
The result applies only to this bounded cache setting.

On December 14 the installed `4d13b6f` gateway reproduced the wedge with
thinking disabled and Gufo reporting 1,073,741,824 RAM cache bytes and zero
SSD cache bytes. Its journal recorded one completed 32-token warm request
and one fault request. The HIP helper recorded injection and an attempted
cleanup. The client timed out before a typed `device_lost` response, and the
original container remained active past the idle-cleanup deadline.

The operator verified the exact invocation, process start time, probe mount
and two request IDs before stopping that Gufo unit. The original container
exited 137 and was removed. The same gateway drained and released its
lease. One explicitly requested stock invocation generated 32 tokens
and unloaded normally. Both configuration digests stayed unchanged.
The diagnostic receipt SHA-256 is
`fe0acaff5fba291cfdff377d7af0f02df447f4c0131c3a858ba9b8ba3d5e3d31`.
The stock recovery receipt SHA-256 is
`360425302005fbcbbb892c67d825c7133e1878cf38c5cba65fd2199dffde07ee`.
