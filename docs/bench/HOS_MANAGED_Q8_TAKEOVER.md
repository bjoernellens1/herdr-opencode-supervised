# Managed Q8 gateway takeover qualification

Use a dedicated window with the qualified Q8/MTP text profile already selected
in the installed GPU and gateway user units. The fixture expects Gufo 0.41.0,
Qwen4 UD-Q8_K_XL, 256K context, one session, no persistent checkpoints, and
`HOS_FAILOVER_GPU_QUALIFIED=1`. Record the candidate file digest before the
window. Keep the GPU lane cold and release all experiment reservations before
activation. The gateway rejects inference during a reservation.

```bash
python3 -B tests/fixtures/private_hos_managed_q8_gateway.py --approved-managed-window \
  --profile "$profile" --profile-sha256 "$recorded_sha256" \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode \
  > /private/path/managed-q8-takeover.json
```

The fixture uses the real runtime lease directory, an isolated Herdr socket,
private HOME and OpenCode state, and a synthetic linked worktree. It verifies
that the selected HOS profile applies to both installed services and that the
GPU stays cold through `hos-activate`. The real installed gateway on
`127.0.0.1:18090` acquires the GPU lease at turn 0 and starts the managed Gufo
unit on native port `18080`. It must hold the actual GPU lock. The test verifies
its systemd invocation, confirmed model and runtime memory floor, and observes
the newly appended body-free gateway request receipts.

The same native OpenCode session must contain one completed handover tool call
with `verify=true`, the exact independently verified checkpoint and one plain
visible reply with the approved task ID. The old cloud generation must be
fenced. The fixture retains no wire transcript in its report and forwards the
native request unchanged. The reserved relay's `--terminal-tool-choice-none`
intervention is outside this trial. Extra tool calls, a marker appearing only
in reasoning, or an incomplete stream leave the trial unqualified.

Add `--handback` to continue after the exact reply has been verified. This
seals a second checkpoint with the native receipt hash, leaves a pending local
report, and exercises the explicit approved claim by the original cloud
holder. The private cloud MCP adapter must adopt generation 3 and acknowledge
the exact report. The live local terminal and its stale approval must be
fenced, and the same installed gateway must still own the same managed GPU
invocation before and after the handback. Use a candidate warm TTL long enough
to cover the handback, such as the normal 120 seconds. Recovery and the cloud
adapter are synthetic. The trial uses no cloud account or inference request
for handback.

Use `--scoped-worker` for the worker and handback trial. It pins a second
disposable linked worktree before native activation, checks the same exact
supervisor turn, approves one `shared-gpu-q8` spawn through the ledger and
submits it using the scoped adapter bound to the active native terminal.
The tester must use the existing GPU invocation, run one foreground
`git rev-parse HEAD`, return the exact `DONE` report with the marker and
approved revision, leave the checkout clean, and release its shared registration.
The fixture verifies the native worker and the exact durable action receipt,
including an idempotent retry, then records an explicitly verifier-authored
report. The cloud handback must acknowledge that same report. The verifier
writes only to the durable inbox, so its report cannot submit a second native
supervisor turn. The fixture checks the original transcript again before
handback.

After exit the fixture checks normal gateway unload and agent and GPU lease
release. Profile selection and restoration belong to the operator's benchmark
window. Keep the original Q4 profile and drop-ins, and remove only the temporary
overrides created for the managed Q8 trial after the lanes drain.

On 2026-12-11, installed HOS `3391c82` passed the live benchmark with an
idle, temporarily selected Q8/MTP 256K one-slot profile. Private Herdr and
OpenCode activated generation 2 under a simulated quota event, fenced the old
holder, and completed native turn 0. The gateway recorded three GPU HTTP 200
requests. The native session contained the exact verified checkpoint call and
approved visible task receipt. The GPU and agent leases released. The original
Q4/MTP profile returned byte-identical and both backends were unloaded.

The follow-up on installed HOS `54478de` passed `--handback` using real Q8
and the same managed gateway. The local supervisor sealed checkpoint 2 and
the original cloud fixture adopted generation 3 and acknowledged the exact
pending report. Both holders were fenced during staging and the retired
local approval was rejected. The same gateway and GPU invocations survived
the transfer. Local terminal exit released both leases, and the original Q4
profile was restored byte-for-byte. The cloud quota and handback adapter were
scripted.

The first installed `--scoped-worker` attempt reached one successful native
tester turn in the approved checkout and released its shared registration.
It failed the exact tool-free reply assertion. The original task asked for a
bare marker and zero tools, while the stock tester role requires a checkout
check and a structured report. The live attempt ended before report handback,
and the original Q4/MTP profile was restored byte-for-byte.

A second installed attempt passed the revised native checkout, report and
shared registration checks. Its driver still capped the worker at two HTTP
receipts, so handback was skipped. The scripted native check verified that
OpenCode can send three GPU requests for this task, two tester steps and one
title request. The fixture accepts two or three worker receipts while retaining
the exact native tool and report assertions.

The next installed run passed the complete `--scoped-worker` path. The Q8/MTP
tester completed the exact read-only Git check and visible report in its pinned
checkout. Three successful worker HTTP requests went through the same gateway
and GPU invocation as the supervisor. Retrying the spawn kept one native
terminal. The worker released its shared registration, and the original cloud
fixture took generation 3 and acknowledged the exact verifier-authored report.
The local terminal stayed live until teardown, stale local actions remained
fenced, both leases released, and the original Q4/MTP profile was restored
byte-for-byte.

```bash
python3 -B -m unittest discover -s tests -p test_managed_q8_gateway_takeover.py -v
```
