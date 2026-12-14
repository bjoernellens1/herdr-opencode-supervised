# Private native NPU delegation

The earlier native Claude-to-NPU explorer trial delivered a report to the parent terminal. This fixture checks the current approval and durable-report ledger using a private supervisor terminal, disposable linked Git checkout, native Herdr, and OpenCode 2.5.1. The default run uses a scripted loopback provider without cloud credentials, accelerator access, or the user's Herdr server.

```bash
scratch=$(mktemp -d)
/usr/bin/python3 -B tests/fixtures/private_hos_native_npu_delegation.py \
  --hc "$HOME/.local/bin/hc" --opencode "$HOME/.npm-global/bin/opencode" \
  --output "$scratch/verification.json"
```

The action approval covers the exact task, Git common directory, full HEAD and linked checkout. The adapter rejects stale authority before making a provider request, and replay reuses the same applied native terminal reference. The worker's exported transcript must correlate with one approved provider request and contain the exact synthetic marker. The private verifier publishes under the applied spawn, native reference and current owner generation. The ledger refuses foreign terminal and stale-generation publications, and replay leaves one durable report in the private inbox. The checkout must remain clean.

The physical run requires both HOS experiment reservations.

```bash
scratch=$(mktemp -d)
hos experiment --exclusive -- /usr/bin/python3 -B tests/fixtures/private_hos_native_npu_delegation.py \
  --hc "$HOME/.local/bin/hc" --opencode "$HOME/.npm-global/bin/opencode" \
  --output "$scratch/verification.json" --live
```

The physical arm uses the same pinned `light` FastFlowLM model and ownership checks as the private NPU Agent Chat panel. Only the exact validated primary request crosses the private Unix relay. Real XDNA completion counters must advance for a process in the reserved service invocation during that request, with no foreign contexts observed and available memory above the configured floor. The fixture checks service teardown and verifies that the exact original NPU selector was restored before writing its receipt.

The supervisor terminal in this fixture is a private benchmark stand-in. The worker uses a tool-free benchmark profile in an isolated `explorer` template, and the verifier authors the report. Installed interactive worker routing, worker-authored scoped reporting and a model-backed supervisor remain separate qualification gates.

## Physical result, 2026-12-12

Native Herdr 0.1.23 and OpenCode 2.5.1 completed one approved synthetic
worker turn on FastFlowLM `light`. The relay measured 1.110 seconds for the
request. The sampler attributed 235 XDNA completions to the owned service
across 25 samples contained in that interval. Available memory stayed above
102.46 GiB against the 16 GiB floor. The verifier rejected the stale
generation and foreign terminal, then accepted and replayed the exact report
with one durable entry. Teardown restored the original NPU selector and
released the service and experiment leases.

The verification receipt SHA-256 is
`9cf34284a11729a2500fe1b444a630443314a2d849b6150a25f96a63bdfb6824`.

## Worker-authored scoped reporting

Set `HOS_MCP_NATIVE_NPU_OPENCODE` to the canonical native OpenCode 2.5.1 binary on an explicitly scoped supervisor adapter. An explorer request with `native_report: true` selects the opt-in headless NPU `light` route. The operator's approval must include the usual spawn fields and `mode: "native-npu-report"`, `profile: "light"`, and `opencode` set to the canonical binary path in the sorted JSON payload. The approval target remains the exact core and linked worktree. The task receives a read-only checkout.

The OpenCode shell invokes `hos report` in the worker sandbox. A dedicated socket accepts only report text and an optional retry ID. The launcher checks the sending process descends from its exact sandbox child, verifies the applied spawn, and returns success after the report and its provenance are in the private ledger. Identical retries return the same report ID. The supervisor reads the report from its project inbox and can read its origin from the checkout with `scripts/hos-supervisor --project PROJECT native-report-source REPORT_ID`. For an installed runtime, use `$HOME/.local/lib/herdr-opencode-supervised/hos-supervisor` with the same arguments.

```bash
/usr/bin/python3 -B tests/fixtures/private_hos_native_worker_reports.py \
  --hc "$HOME/.local/bin/hc" --opencode "$HOME/.npm-global/bin/opencode"
```

The CPU test uses a credential-free scripted loopback gateway. It exercises the real OpenCode shell twice, checks the same durable receipt both times, and refuses a same-user process from outside the worker. A generation change during an admitted request leaves the response in flight, but the retired worker's next report is refused and its next generation request never reaches the provider. The default inbox and checkout stay clean, and the private runtime is removed.

### One-request physical trial

The trial forwards only the approved synthetic prompt and the single native shell schema to FastFlowLM `light`. It accepts a single streamed tool call whose command matches the approved `hos report` invocation. OpenCode executes that response unchanged and returns the committed report ID through the native tool result. The acknowledgement and any title generation are scripted locally.

Replay the same tool-stream and report checks with a scripted Unix endpoint first.

```bash
scratch=$(mktemp -d)
/usr/bin/python3 -B tests/fixtures/private_hos_physical_native_worker_report.py --replay \
  --hc "$HOME/.local/bin/hc" --opencode "$HOME/.npm-global/bin/opencode" \
  --output "$scratch/verification.json"
```

The physical trial requires both inherited HOS experiment reservations. The same receipt additionally records positive XDNA completions during the real request and verification that the service stopped and the original NPU selector was restored.

```bash
scratch=$(mktemp -d)
hos experiment --exclusive -- /usr/bin/python3 -B tests/fixtures/private_hos_physical_native_worker_report.py --live \
  --hc "$HOME/.local/bin/hc" --opencode "$HOME/.npm-global/bin/opencode" \
  --output "$scratch/verification.json"
```

A failed tool trial writes a private diagnostic receipt after managed teardown. It distinguishes a provider HTTP refusal that names tool fields, transport or SSE failure, a streamed tool response that fails command matching, and an OpenCode receipt failure after a matched response. XDNA completions are recorded only where sampled counters can be matched within the request interval. An interval too short for matching yields an unavailable count.

On 2026-12-12, the physical run used release `e220060` and one FastFlowLM
`light` request. The model streamed the exact approved shell tool call, and
native OpenCode executed that response unchanged. The sandboxed `hos report`
returned one durable receipt tied to the applied spawn. The request took
3.716 s, with 517 XDNA completions attributed across 88 samples contained
in the request interval. Available memory stayed above 102.20 GiB. Teardown
restored the NPU selector and released the managed service and leases.
The final acknowledgement was scripted. The native supervisor was a private
stand-in and the test used a private gateway and ledger.

The verification receipt SHA-256 is
`9332b12be7d3ecc7220d975bbf743f302933fc37cc2f380ffb50c44d3c29dfec`.

## Delegation from a local GPU supervisor

Set `HOS_MCP_LOCAL_GPU_NATIVE_NPU_OPENCODE` in the HOS host profile to the
canonical native OpenCode 2.5.1 executable outside both worktrees. This opt-in
requires an active qualified Q8 GPU supervisor, an approved linked worker
worktree, and the regular scoped tool schema. The strict GPU schema and this
option are mutually exclusive.

Approve the same explorer payload as above with one additional `local_parent`
object. Its `activation_id`, `terminal`, `pid`, and `start` identify the active
Herdr supervisor and the exact Linux process. Use a numeric PID and the
process's start ticks from field 22 of `/proc/PID/stat` as a decimal string.
The adapter recomputes this pin before dispatch. The child checks the applied
spawn, current generation, checkout, core, ancestry, and live parent before
inference and reporting.

```bash
/usr/bin/python3 -B tests/fixtures/private_hos_local_gpu_npu_native_replay.py \
  --hc "$HOME/.local/bin/hc" --opencode /absolute/path/to/native/opencode
```

In the private CPU replay, the original OpenCode supervisor retained its GPU
agent lease while the approved native child owned the separate NPU agent
lease. Two native shell calls returned the same durable generation-2 report.
After transfer, the retired worker's next report was refused and zero stale
requests reached the scripted NPU backend. The NPU agent lease was released.
This replay used scripted NPU responses and no GPU requests. The physical
trial below verifies the model-backed chain.

### Single-turn physical supervisor chain

The private chain starts one Herdr supervisor turn and accepts one Q8-generated
tool call matching an operator-approved native NPU spawn. The approved child
then consumes one FastFlowLM `light` response and executes the shell report
unchanged. Both final acknowledgements are scripted. The fixture checks the
applied action, both agent leases, native ancestry, and one durable report under
the current generation.

```bash
scratch=$(mktemp -d)
python3 -B tests/fixtures/private_hos_physical_native_chain.py --replay \
  --hc "$HOME/.local/bin/hc" --opencode /absolute/path/to/native/opencode \
  --output "$scratch/replay.json"
hos experiment --exclusive -- python3 -B tests/fixtures/private_hos_physical_native_chain.py --live \
  --hc "$HOME/.local/bin/hc" --opencode /absolute/path/to/native/opencode \
  --gpu-profile /absolute/path/to/approved/private/q8-mtp.env \
  --output "$scratch/physical.json"
```

The profile pins the reviewed Gufo image, Q8/MTP, 256K context, and one slot.
Both backends use private loopback relays. Gufo is released after its response
is fully received. The NPU starts when its approved request reaches the second
relay. The receipt binds native request intervals and unchanged stream digests
to the owned processes. A live run requires positive XDNA progress inside
the NPU interval and verified cleanup of both services.

On 2026-12-12, the scripted replay completed the exact native spawn and
worker-authored report with one request per lane. The leased physical attempt
stopped at Q8 cold load before either model received a request. The host audit
recorded three enforced denials of `map` on `/dev/kfd` for the pinned Gufo
container, and Gufo exited after reporting a HIP memory fault. The conflict
matches [the Gufo Podman SELinux report](https://github.com/gufo-org/gufo/issues/264).
The container was removed, both accelerator leases were released, and the
installed gateway process and configuration digests verified against baseline.

The private diagnostic receipt SHA-256 is
`1a8bfba13fb486dc8f3c8d5525ea0b7fb3ac7b24cd1526bbc58994b61bec0eda`.

The runner adopted the installed Gufo service's existing dedicated Podman
configuration for the retry. It also pinned the portable FastFlowLM launcher
and verified the bundled executable that the launcher starts. The final
physical trial used source `eb3ec24` with Herdr 0.1.23 and OpenCode 2.5.1.
Gufo completed the approved spawn response in 6.829 s. FastFlowLM completed
the approved report response in 3.731 s with 518 attributed XDNA completions
across 114 in-request samples. Both streams reached their native tools
unchanged. The generation-2 worker report committed once, the lowest measured
available memory was 62.71 GiB against a 16 GiB floor, and both backends and
leases released. The installed gateway invocation and configuration digests
verified against baseline.

The private accepted receipt SHA-256 is
`c2c43e6f2a2ac660f61e43b99c693872e8ed4c627077aac721ef1e47795b2433`.
This verifies serial GPU-to-NPU delegation under private experiment
reservations. Ordinary installed gateway routing remains a separate gate.

## Attested cloud resume

```bash
python3 -B tests/fixtures/private_claude_handover.py --operator-npu-dispatch \
  --claude /absolute/path/to/claude --hc /absolute/path/to/hc \
  --opencode /absolute/path/to/native/opencode
```

In the private scripted replay, Claude Code 2.1.345 reopened its original
session and dispatched one approved OpenCode 2.5.1 explorer through Herdr
0.1.23. The worker held the independent NPU agent and checkout leases,
executed the exact shell report call, and produced one provenance-bound
report. Claude read and acknowledged that report via MCP under generation
3 with checkpoint sequence 2. The replay used 13 Claude loopback requests
and two OpenCode tool-loop requests. Both worker leases released.

```bash
python3 -B tests/fixtures/private_codex_attested_resume.py --operator-npu \
  --codex /absolute/path/to/codex --hc /absolute/path/to/hc \
  --opencode /absolute/path/to/native/opencode
```

Codex 0.177.3 independently resumed its original attested thread and
dispatched the approved worker. The worker made two scripted OpenCode
requests and published one exact durable report. Codex acknowledged that
report under generation 3 while the unrelated report remained pending.
The checkpoint sequence stayed at 2 and the private worker leases released.

### Leased FastFlowLM worker after Codex resume

```bash
hos experiment --exclusive -- /usr/bin/python3 -B tests/fixtures/private_codex_resume_physical_npu.py --live \
  --codex /absolute/path/to/codex --hc /absolute/path/to/hc \
  --opencode /absolute/path/to/native/opencode --output /private/new-verification.json
```

The physical replay kept Codex on a private scripted provider and sent one
OpenCode tool request to the reserved FastFlowLM light model. The real
request returned HTTP 200 in 3.695 s. Across 86 samples wholly inside the
request interval, the pinned FastFlowLM process recorded 517 XDNA
completions. OpenCode executed the exact tool call from the native stream.
The resumed Codex thread read and acknowledged the provenance-bound
report under generation 3 and left the preexisting report pending.

The lowest available memory was 102.492 GiB against a 16 GiB admission
floor. The fixture released both worker leases and restored the NPU
selector. Its private receipt is
`physical-codex-resume-npu.yocrRU/verification.json` with SHA-256
`5cb729ae775a0edc3e5c6120ea316a6be8ef1ad484666c6e41038a230fc39a05`.
The authenticated cloud provider and ordinary installed route remain
separate gates.

### Native Q8 supervisor to the installed NPU worker

The physical run on installed HOS `b1a3060` used a private Q8/MTP 256K
one-slot parent under the GPU experiment reservation. Native OpenCode
generated the exact approved Spawn action. The private Gufo invocation
released before the installed FastFlowLM Light route admitted the worker.
The worker generated one provenance-bound report under generation 2 and
completed its tool follow-up. Neither model provider was scripted.

The worker sent two task requests. The ordinary gateway also recorded
two unclassified auxiliary attempts, including one successful retry
after rejection. The owned FastFlowLM invocation accounted for 1,042
XDNA completions in 151 positive samples. Available memory stayed at or
above 62.729 GiB. Normal unload restored the NPU selector and released
both accelerator leases. The installed Q4 profile and gateway invocation
matched their original checks. This covers the installed NPU leg with a
private Q8 parent. The receipt SHA-256 is `a8e8caa063f9c829762ecb5168b68798a3bd7ea9c73c8bd40e1e27a1b79dc838`.

```bash
hos experiment -- python3 -B tests/fixtures/private_hos_local_ordinary_npu.py \
  --approved-ordinary-npu-window --hc /absolute/path/to/hc \
  --opencode /absolute/path/to/opencode --gpu-profile /absolute/path/to/private/q8.env \
  --output /absolute/path/to/fresh-receipt.json
```
