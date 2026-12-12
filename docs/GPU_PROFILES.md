# GPU worker autonomy / long-context profiles

## Why

A PR #114 review ran out of steps after many unsuccessful searches. The expected changes were not in the assigned checkout and shell permission was denied. Higher limits alone cannot fix missing evidence. The latest OpenCode V2 documentation specifies ordered permissions (last match wins) and a per-turn model step ceiling; see https://opencode.ai/docs/agents/ and https://opencode.ai/docs/permissions/ . This patch addresses both workflow and budget without turning on --auto or a blanket shell allow.

## Install after review

Use a separate checkout of the evaluation branch. Do not install during active agents or experiments. Back up the existing HOS installation, host.env and live OpenCode config. The ordinary install script copies HOS files and preserves an existing OpenCode config; to apply generated expanded permissions to that config, run:

```bash
python3 -m unittest discover -s tests -v
bash scripts/install.sh
# Confirm actual live V2 config path before running:
cp -p ~/.config/opencode/opencode.json ~/.config/opencode/opencode.json.pre-gpu-autonomy
python3 scripts/gen-opencode-config.py --install ~/.config/opencode/opencode.json
hos gpu-profile
```

The generator replaces the agents section and reads existing configured offload commands. Review the diff/backup and reapply any reviewed custom role or Graft/shared-context MCP permissions after regenerating. Preserve unrelated custom agent definitions if needed. Do not overwrite or convert JSONC with this JSON-only script. Restart/reopen local agents; existing OpenCode sessions may retain their original agent selection. If your local `opencode --backend gpu` is a custom wrapper, ensure it calls the updated HOS agent/chat/worker path; a direct OpenCode executable bypasses resource and runtime-profile settings.

## Default runtime settings

GPU roles (model steps per user turn): implementer 200, tester 160, reviewer 160, explorer 100, triage/documenter 80, light-editor 60. Base roles/NPU limits remain 40/32/20. HOS adds GPU-only scalar step overrides at runtime via OPENCODE_CONFIG_CONTENT, preserving existing tool and provider policies. A new user prompt resets OpenCode's per-turn limit. The limit is a ceiling, not a requirement; a worker should end as soon as acceptance is satisfied. Tool calls can outnumber steps.

The GPU role budget may be configured in host.env with e.g.:

```bash
HOS_GPU_STEPS="implementer=300 tester=200 reviewer=200"
```

Default 128K context remains until host tests pass. Optional host-wide contexts and conservative admission estimates (GiB), not new measured footprints:

| Context | Output cap | Recent tokens | Header timeout | Base planning floor | Explicit RAM cache default | Total admission floor |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 131072 | 8192 | 16000 | 10 min | 34 | existing auto | 34 |
| 262144 | 16384 | 24000 | 10 min | 40 | 8 | 48 |
| 524288 | 16384 | 32000 | 15 min | 48 | 12 | 60 |
| 1048576 | 32768 | 48000 | 20 min | 64 | 24 | 88 |

Keep native compaction enabled, reserve 15% of the usable input window, disable asynchronous background compaction to avoid lane cache interference, and retain up to 500 lines / 32 KB per tool result. OpenCode input limit is context minus output; server uses the same context. The default profile uses Q4 with MTP and one session. The server defaults to automatic reasoning, and HOS sets the effort for each role. Header timeout allows long cold prefill, not indefinite execution; headless worker timeout remains 1800 s and service runtime bounds still apply. Use interactive HOS agent for longer supervised work. More context is not automatically more effective reasoning. Gufo docs: https://gufo.blog/docs/0.41.0/cache and https://gufo.blog/docs/0.41.0/cli .

### Preview a reasoning-token budget for qualification

```sh
scripts/hos gpu-profile --role implementer --reasoning-budget-tokens 4096 \
  --completion-reserve-tokens 4096
```

Both flags belong to the profile preview. The selected role retains its effort, context and
generation limits. The preview places `reasoning_budget_tokens` in the Gufo Chat model body
and reports the nominal room left in the role's completion cap. Choose the reserve to cover
the expected visible answer, tool arguments and reasoning-end framing. A preview is rejected
if it cannot leave that reserve within the cap. A thinking-off role keeps its ordinary
`reasoning_effort: "none"` and rejects finite budget previews.

Gufo v0.41.0 uses a nonnegative integer in the signed 32-bit range for a finite budget. Zero ends
reasoning immediately. Omit the preview flags to use the normal profile and server defaults.
Gufo can use extra tokens to finish a UTF-8 character and write the reasoning-end marker.
Measure actual completion and reasoning usage, valid completed tool calls and answers,
latency, and task acceptance before selecting a budget. Keep one effort and budget across
all turns of each disposable qualification session. HOS worker launches and resumes use
their existing settings. [Pinned Gufo reasoning controls](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/server.md#reasoning-controls)

After all local jobs/chats and experiments are stopped, stop the gateway and check both models are unloaded, then edit existing ~/.config/hos/host.env (replace, do not duplicate values):
```bash
HOS_GPU_CONTEXT=524288
HOS_GPU_SESSIONS=1
HOS_GPU_CACHE_RAM_GIB=12
# Optional, private checkpoints on NVMe:
HOS_GPU_CACHE_DISK_GIB=128
```
These are host-wide settings. Change them only when sessions and models are idle. HOS refuses starts when estimated footprint + system floor exceed MemAvailable; larger context profile's floor wins over stale 34 GiB override. HOS_GPU_FOOTPRINT_GIB can raise the estimate if host measurements require it. Do not lower estimates just to admit an unsafe combination. Cache default at 128K retains existing automatic behavior; for controlled memory tests use an explicit RAM cap. Check real peak memory and reclaim after stop.

Disk cache opt-in (default off) uses a private, persistent ~/.cache/hos/gufo/<model-config-namespace> mounted into the container. A cache entry may contain source/conversation-derived data; do not sync, commit or publish. Ensure sufficient local space; The namespace includes the resolved image identity, every model shard and active drafter file identity, quantization, context, session count, reasoning mode, and speculation. Replacing weights or changing these settings creates a new namespace. Measure actual post-restart cache hits; do not assume guaranteed persistence of every turn. Restart the gateway only after verifying no other HOS jobs are active. `hos gpu-profile` prints effective overlay and estimates without loading a model.

## Q8 candidate

The production profile is Q4/MTP at 128K with one inference slot.
All four finalists accepted the same 10 of 12 tasks at 256K with one slot.
Q4/MTP had the lowest wall time per accept at 136.26 s, followed by Q4/DFlash2
at 154.05 s, Q8/MTP at 205.73 s and Q8/DFlash2 at 234.51 s.

Use the 256K one-slot Q8/MTP profile below as an explicit opt-in when a job
calls for it. Vision has a separate opt-in setting.
[Matched HOS tasks](bench/Q8_TASKS.md)

```bash
HOS_GPU_QUANTIZATION=q8
GUFO_MODEL_REL=UD-Q8_K_XL/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf
GUFO_SPECULATIVE=mtp
HOS_GPU_CONTEXT=262144
HOS_GPU_SESSIONS=1
HOS_GPU_THINK=auto
HOS_GPU_CACHE_RAM_GIB=0
HOS_GPU_CACHE_DISK_GIB=0
```

Use the Gufo 0.41.0 image and verify both language-model shards before
testing. Model paths are relative to the mounted directory. Set
`GUFO_MODEL_REL` to the first shard. [Pinned Qwen4 GGUF revision 3260a77](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/tree/3260a77d6f04ad2a5b227b1915b6a1d148140fad/UD-Q8_K_XL)

For the DFlash2 comparison arm, set `GUFO_SPECULATIVE=dflash2` and
`GUFO_DRAFT_REL=qwen4-dflash2/Qwen4-35B-A3B-DFlash2-Q4_K_M.gguf`.
[Pinned DFlash2 drafter revision 66d7eb4](https://huggingface.co/gufo-org/Qwen4-35B-A3B-DFlash2-GGUF/tree/66d7eb473e4a26ce6331e7cf78a2551b439e341a)

At 256K, the initial admission estimate is 66 GiB for one Q8 slot, plus 2 GiB for DFlash2 and 8 GiB for each additional slot. Explicit RAM checkpoints add their configured budget. These are starting estimates. Host measurements determine the qualified operating profile. Keep the 16 GiB system floor and check the effect of NPU coexistence separately. Use the existing `hos experiment` reservation to measure candidate settings.

### Dynamic RAM cache qualification

Gufo 0.41's `--cache-ram-reserve-bytes` sets an available-memory target and allows cache growth past the default 32 GiB ceiling. Its checkpoint eviction can return cache memory under pressure. Cached checkpoints are separate from model weights, projector, drafter and active inference state. [Gufo 0.41 cache documentation](https://gufo.blog/docs/0.41.0/cache)

Use a private candidate profile with `HOS_GPU_CACHE_RAM_RESERVE_GIB=16` and omit `HOS_GPU_CACHE_RAM_GIB`. The reserve must meet the configured HOS memory floor. HOS keeps managed workers and the GPU service on the usual cache profiles. The native reserve is available only through the foreground qualification launcher, which verifies that it inherited both accelerator leases and both experiment reservations. It also checks both managed backends are off, shared agents have exited and current `MemAvailable` covers the model and slots plus the reserve.

```bash
hos experiment --exclusive -- env HOS_HOST_ENV=/absolute/path/to/private-candidate.env \
  /absolute/path/to/hos-checkout/scripts/gpu-server --dynamic-cache-experiment
```

Run the foreground qualification with the same container environment as the managed GPU unit. On a host where the unit supplies `CONTAINERS_CONF_OVERRIDE` for device access, export that same qualified path for the experiment command.

For a single 256K Q8 DFlash2 text session, the current 68 GiB model estimate and a 16 GiB reserve require at least 84 GiB available before the launch. `hos gpu-profile` shows the reserve separately and reports only the model and active state estimate in `gpu_footprint_gib` for this profile. Use the existing fixed 8 GiB cap at 256K for the matched comparison, and hold the model, context, sessions, prompt sequence and disk cache setting constant. Start with disk cache off for both runs.

Capture Gufo's reported cache budget and hits, time to first token, `/proc/meminfo` `MemAvailable` and server residency before launch, at readiness, after warm turns, during controlled CPU memory pressure and after unloading. Compare the minimum available memory with the HOS floor, verify recovery after pressure drops and confirm model/lease cleanup. Qualify pressure behavior and any future NPU coexistence separately before considering managed dynamic reserve mode.

### Q8 vision qualification profile

For a controlled vision experiment, add these settings to the private Q8 profile:

```bash
HOS_GPU_VISION=1
GUFO_MMPROJ_REL=qwen4-vision/mmproj-BF16.gguf
```

Use the [BF16 projector from the pinned Qwen4 GGUF revision](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/blob/3260a77d6f04ad2a5b227b1915b6a1d148140fad/mmproj-BF16.gguf). Verify its SHA-256 `db3ccef727493272bd338ca87a3e186caaf5fe442118de1c561f7e07ac15a70e` before use. Store the file in a separate directory within `GUFO_MODEL_DIR` so [Gufo's automatic discovery](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/server.md) cannot load it on the text-only profile. Keep that folder local while using vision, for example by adding `gufo/qwen4-vision` to `HOS_DAILY_MODELS`.

Q8 vision admission adds at least 8 GiB for projector and image processing headroom, or 4 GiB per slot when that is greater. Paired 256K one-slot starts with and without the projector showed 4.44 and 7.45 GiB of additional system-wide memory pressure. Use the 8 GiB minimum as a planning margin. The observations include host memory variation, and larger media workloads still need qualification. At 512K with one Q8/MTP slot, RAM cache disabled, and the 16 GiB system reserve, admission requires 98 GiB available before shared-worker reservations. [Measured projector overhead](bench/GUFO_VISION.md#measured-256k-one-slot-projector-overhead)

Persistent cache namespaces include the enabled projector's file identity. OpenCode advertises image input when the running Gufo backend reports the configured model and loaded vision support. A GPU `hos worker` or `hos chat` checks this after the backend starts. An on-demand `hos agent` started while Gufo is cold offers text input. Use `hos chat` when you need image input from the first turn.

The GPU agent gateway accepts request bodies up to 8 MiB, including JSON and any
base64-encoded images. Larger requests receive HTTP 413 before the gateway reads
the body or requests model admission. This matches the managed Gufo 0.41.0
body limit. [Gufo 0.41 CLI reference](https://gufo.blog/docs/0.41.0/cli#serving)

A private qualification profile can set `HOS_GPU_MAX_PENDING` from `1` to
`16` to pass an explicit positive `--max-pending` limit to Gufo. Leaving the
setting unset uses the native default and reports `max_pending: null` in
`hos gpu-profile`.

### Native GPU stall detection

`HOS_GPU_STALL_TIMEOUT_MS` defaults to `0` (off). Set `300000` in a private qualification profile to pass `--stall-timeout-ms 300000` to Gufo. HOS accepts enabled values from `60000` through `2147483647` milliseconds. Verify the configured value with `hos gpu-profile`. [Gufo 0.41 CLI reference](https://gufo.blog/docs/0.41.0/cli)

Gufo reports a device loss as HTTP 503 with `device_lost` before streaming starts, or as a stream error once output has begun. The process exits with status 75. This affects every client of the managed GPU service. The gateway's separate request deadline closes the individual request. Qualify long prefills and two shared clients before using the native timeout on a shared service. [Gufo 0.41 server reference](https://gufo.blog/docs/0.41.0/server)

The managed GPU unit uses `Restart=no`. When the gateway owns the GPU lease, a fresh request can start a replacement after previous requests drain, the old container is gone and memory admission passes. An experiment reservation blocks that startup. Earlier HTTP requests are left in their reported terminal state. An external lease owner coordinates its own replacement with the supervisor and normal HOS admission. Physical device-loss and assignment recovery qualification are tracked in `PLAN.md`.

#### Shared-client lifecycle qualification

Run the production gateway handler and lease logic against a scripted loopback model with
the standard library.

```bash
python3 -m unittest discover -s tests -p test_shared_gateway_lifecycle.py -v
```

The fixture uses separate sockets and prompts, temporary HOS locks and a controlled clock.
It checks cold readiness before the request watchdog starts, long prefill with keepalives,
reasoning and tool progress, a request deadline, and a client disconnect. The surviving
request must finish with its own output, the fake upstream must receive each admitted
prompt once, and the original model lease must remain held. A reservation must return
HTTP 503 with `Retry-After` for newly arriving work while an admitted stream finishes.
The lost-owner case checks HTTP 503 and no takeover while the old lease is held, followed
by successful admission of a new request after release.

The post-benchmark hardware window still needs evidence from the pinned managed Gufo
invocation. Run native inference probes only in a foreground command that has inherited
the HOS GPU experiment and accelerator locks. Verify the service invocation before and
after the probes, then record readiness, separate prompt IDs, first meaningful output,
completion or cancel of each request, available memory, and service/lease state. Qualify
the one-slot queue and two-slot capacity separately. The offline fixture injects owner loss
and stalled output. A normal hardware run can measure positive readiness, prefill and
client cancellation without inducing a device failure.

The installed gateway rejects new requests during an HOS experiment reservation. Native
probes during that window therefore measure the reserved model directly. A positive
two-client run through the installed gateway requires a separately authorized managed
sharing window. Record gateway passthrough counts and service identity through both
requests in that window before counting it as live sharing evidence.

For native queue qualification, load a 256K Q8 text profile with two slots using the same
absolute `HOS_HOST_ENV` for the managed unit and probe in the existing exclusive experiment.
The default probe mode is DFlash2. For MTP, set `GUFO_SPECULATIVE=mtp` in the private profile
and add `--speculative mtp` to the invocation below. The probe checks the actual managed
launch argument. It submits two synthetic marker requests. Once both
slots are processing, it submits a third request and checks the native pending gauge.
It requires three exact responses, a drained queue, and the configured memory floor.
Initial memory and slot checks precede any request. Use the actual candidate invocation.

```bash
invocation=$(systemctl --user show hos-gpu.service --property=InvocationID --value)
python3 docs/bench/gufo-native-queue.py --invocation "$invocation"
```

## Autonomy policy

See PERMISSIONS.md. All roles get more routine read-only shell and Git inspection. Implementer/tester additionally get normal CPU tooling: CMake/CTest/Ninja, Meson compile/test, Cargo nextest, offline uv, Make check/build, etc. Cached dependency builds are preferred (CARGO_NET_OFFLINE, PIP_NO_INDEX, UV_OFFLINE, npm offline). A needed dependency install is still a supervisor decision. CPU/build commands can execute arbitrary code; permissions and accelerator environment variables are not a security sandbox. Use trusted worktrees; no unreviewed code or production secrets. Do not use global shell allow, --auto, unrestricted GitHub API or sudo. Commit/push/merge, fetch, destructive operations, package installs, local accelerator launch and arbitrary network tools remain denied. Existing approved cluster offload remains available. Do not broaden policy merely to hide a genuinely unsafe request.

### Read GitHub PRs without requiring the supervisor for every query

Optional: install/authenticate official GitHub CLI in the supervisor environment; review existing credential scope. In host.env explicitly allow only intended projects:
```bash
HOS_GH_READ_REPOS="bjoernellens1/sceneweave"
```
The owner authorizes these network reads. GPU workers then get exact native CLI wrapper patterns:
```bash
hos pr-read bjoernellens1/sceneweave 114 metadata
hos pr-read bjoernellens1/sceneweave 114 files
hos pr-read bjoernellens1/sceneweave 114 diff
hos pr-read bjoernellens1/sceneweave 114 checks
```
HOS validates repo and positive PR number and runs fixed gh pr view/diff/checks argv on github.com; no arbitrary gh options/URLs or mutations. Checks can exit nonzero for failed/pending checks; report actual status. The worker must not print credentials. This uses the user's authorized GitHub CLI access and is not network isolation of arbitrary Python/project code. Leave HOS_GH_READ_REPOS empty if no remote reads are intended. NPU profiles do not get these permission overlays. Clear allowlist and reopen sessions to revoke.

### Prepare exact source once

On supervisor's shell, after identifying PR #114 and checking authorization:
```bash
cd ~/git/sceneweave
git fetch origin refs/pull/114/head
WT=$(hos worktree "$PWD" pr114-review --ref FETCH_HEAD)
git -C "$WT" rev-parse HEAD
git -C "$WT" status --short
```
Use a fresh task ID if the worktree already exists. Fetch the exact PR base as needed, and confirm the PR metadata head matches this HEAD (PR may change after fetch). Use the read-only reviewer role. A PR's GitHub diff uses the merge base; inspect `git diff BASE_SHA...HEAD -- PATH` once both refs are locally available. Pass full expected HEAD, base, file list, exact acceptance questions and no manual context dump. Native MCP hos_spawn supports expected_head and cwd, with a pre-launch mismatch check; the prompt verifies again at worktree start. A human or supervisor controls fetch, branch creation, integration and pushes. The worker can use native allowed shell in its current directory; no need to run arbitrary git -C external path. If basic git status still reports Permission denied, inspect the actual effective V2 role/config and exact scanner command; no reason to spend 160 steps searching the wrong branch.

## Host acceptance

1. Confirm baseline suite/CI, correct live V2 config and provider endpoint. Verify `hos gpu-profile` after installing.
2. On disposable linked worktree, launch a GPU reviewer and an implementer via native hc templates. Ask to run pwd, git rev-parse HEAD, git --no-pager diff, git -C . status, git merge-base HEAD BASE, git worktree list, and CPU-only test/build commands for runner roles. Check real tool events and shell results (not model claims). Verify read-only reviewer cannot use edit/build, that git push/fetch/merge, arbitrary gh, sudo, install and GPU jobs remain denied; no raw provider escape.
3. Enable optional PR allowlist on a trusted repo. Verify exact authorized metadata, file list, diff and checks, unauthorized repo rejection and mutation rejection. Keep Git credentials local. Verify actual PR HEAD and mismatch rejection. Replay the PR #114 task on its true revision, first with baseline step cap then new budget. Measure accepted findings, step count, repetitive searches, time and evidence quality, not just tokens/s.
4. Context ablation (same model/weights, prompt, source revision, role, steps, and MTP; idle NPU initially): 128K baseline vs 256K and one-slot 512K. At each context use actual filled prompts near several depths; measure cold prefill, cached continuation, decode, TTFT, peak GTT/host memory, retrieval/needle accuracy, tool-call correctness and wall time. Compare high-step role performance and actual accepted work. Increase only after previous profile passes; test MTP acceptance. Track compaction count and preserve original assignment/checklist.
5. Disk-cache test: warm exact conversation, let HOS unload or reserve GPU, resume same native session; confirm Gufo logs cache hit, reduced prefill, no stale/incorrect result. Measure NVMe footprint and release of model allocation. Strict experiment must still unload inference. Test representative overlap with NPU only after solo validation; use exclusive mode for latency-critical benchmarks.
6. If new profile fails, revert host.env to 131072, remove explicit larger cache settings and restart gateway after all jobs stopped. Restore prior config backup if permission integration fails. Report negative results and test status; no benchmark claims without actual host measurements.

Hardware isolation and end-to-end permissions require live host evidence.

### pr-read output and exit codes

`metadata` returns the exact head and base SHA and the total `changedFiles` count (no embedded file list).
`files` lists every changed filename through the paginated pull-request files endpoint (never the diff API)
and ends with a `STATUS:` line; it compares the count with `changedFiles` and checks that the head SHA did not
move during retrieval. `checks` ends with a `STATUS:` line.

| exit | status | meaning |
| ---- | ------ | ------- |
| 0 | OK / PASS | retrieval complete; checks all passed |
| 1 | FAIL | a check failed or was cancelled |
| 4 | REQUEST_ERROR | authentication, network or HTTP error, or unparsable reply |
| 5 | INCOMPLETE | fewer files than `changedFiles`, or more than GitHub's 3000-file limit |
| 6 | REVISION_CHANGED | the PR head moved during the file listing |
| 8 | PENDING | no failures, at least one check pending |
| 9 | NO_CHECKS | retrieval succeeded; the PR has no checks (not a passing CI run) |
