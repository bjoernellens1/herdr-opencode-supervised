# Native first-turn handover qualification

Run the disposable composition with the actual installed Herdr and OpenCode V2
binaries. The fixture creates a private Herdr socket, HOS and OpenCode state,
loopback network, and synthetic repository. Bubblewrap keeps accelerator device
nodes out of the fixture. The cloud holder saves an approved read-only check at
generation 1 before the synthetic quota-exhaustion event. The real HOS launcher
must activate the local holder at generation 2 and fence the former holder.

```bash
python3 tests/fixtures/private_hos_continuation.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

Herdr dispatches one idle-gated generic instruction as native turn 0. No
checkpoint contents are included in terminal input. In the first model turn,
the scripted provider must see only checkout inspection tools and the single
`hos-handover_hos_handover` tool. It requests `verify=true`, checks that native
OpenCode sends the exact verified MCP result back into the same turn, and then
returns the active task's acceptance marker. The fixture checks the marker in
the native terminal and records its hash. Stale generations, foreign terminals
and projects, conflicting artifacts, and caller-supplied artifact roots fail
closed. Missing, stale, and conflicting supplemental memory appears as status
metadata. The native turn can still read the approved checkpoint and its
verified required artifact. Herdr, HOS and OpenCode are real in this fixture.
The provider response is scripted.

The runtime role overlay registers a dedicated read-only MCP process. The
adapter checks current generation and native activation, requires the root
recorded in the terminal's launch arguments and the matching Git revision, and
pins artifact verification to that checkout. The `verify=true` call requires a
verified plan and every referenced host artifact and transcript. It reports the
verification status of optional memory references without returning memory
prose. It repeats checkout and ownership checks before returning. The separate
tool registration preserves the existing scope and approval paths for delegation.

## Reserved Q8 model-participation benchmark

Exercise the complete relay without touching an accelerator using the explicit
CPU mode. Native activation, turn 0, the MCP read, and the reply all pass through
the actual Herdr and OpenCode processes. This mode scripts the two upstream SSE
responses and does not connect to Gufo.

```bash
python3 tests/fixtures/private_hos_q8_continuation.py --cpu-only \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

To qualify real model participation, use the already-owned, verified Q8/MTP
text-only 256K one-slot managed Gufo invocation from an approved GPU qualification
window. Run the command from the same foreground context that still holds both
accelerator and experiment leases. Use its existing absolute `HOS_HOST_ENV`
setting and actual invocation ID. A new `hos experiment` would drain the currently
owned candidate. If the owner is a Python qualification fixture, pass the same
inherited descriptors with `pass_fds=budget["lease_fds"](hos)` using the existing
prefix-budget helper. Let the original owner perform service cleanup.

```bash
# Run inside the approved existing managed service owner's reserved command.
invocation=$(systemctl --user show --value --property=InvocationID hos-gpu.service)
python3 tests/fixtures/private_hos_q8_continuation.py \
  --invocation "$invocation" --hc "$(command -v hc)" \
  --opencode /absolute/path/to/real/opencode > /private/path/q8-takeover-result.json
```

The private native composition remains in Bubblewrap with private HOME, Herdr
socket, and local activation fixtures. It has no accelerator nodes or host
network. One private filesystem Unix socket bridges exactly the two approved
primary Chat Completion requests to `127.0.0.1:18080`. It checks the fixed prompt,
read-only tool set, text-only payload, and the sealed checkpoint's arrival in the
second request. It checks the live managed invocation, launch profile, Gufo build,
Q8 properties, and memory floor before and after each request. Upstream must select
only the verified handover tool first and return the checkpoint's exact task
acceptance reply second. The optional title stays local to the fixture. The
relay makes no request retries and publishes only sealed evidence and hashes.
`relay_requests` lists accepted upstream replies. `relay_attempts` retains both
accepted and refused stages, including the failing phase and a fixed error code.
A terminal response records the native finish reason and usage when supplied,
frame and tool-call counts, visible and reasoning character counts, reply shape,
and whether the marker appeared in the visible reply or only in reasoning.
`exact_visible_receipt` and `extra_visible_text` distinguish the required reply
from a reply that embeds it in additional text. Refusals still exit nonzero and
write the JSON report. Neither the response body, model text, tool arguments,
checkpoint, nor child stderr is included in these diagnostics.

### Controlled terminal tool choice

The unchanged native diagnostic attempt completed the handover call. The
terminal response attempted additional tools and contained the approved marker
in reasoning only, so the exact visible receipt was refused. For the next
controlled arm, leave OpenCode, generation fencing, the first request, the
verified checkpoint and the final reply check as before. Set only Gufo's
`tool_choice` to `none` on the second request after the fixture has matched the
exact MCP checkpoint result. Gufo 0.41.0 keeps historical tool calls and blocks
new native tool calls in the answer under this setting. Reasoning remains
available. [Pinned Gufo tool semantics](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/server.md#chat-completions-adapter)

```bash
# Run inside the approved existing managed service owner's reserved command.
invocation=$(systemctl --user show --value --property=InvocationID hos-gpu.service)
python3 tests/fixtures/private_hos_q8_continuation.py \
  --invocation "$invocation" --terminal-tool-choice-none \
  --baseline-result /private/path/unchanged-q8-takeover-result.json \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode \
  > /private/path/controlled-q8-takeover-result.json
```

The report records `source_request_sha256`, `forwarded_request_sha256` and
`request_control` for each admitted stage. Stage 0 must have identical hashes
and no changed fields. Stage 1 retains the tool declarations and conversation
history. Its tool-choice setting is the only semantic change. The comparison
includes the saved baseline digest and sanitized terminal results from both
arms. Fresh runs use a fresh synthetic acceptance marker, so the comparison
concerns the outcome and the proven one-field intervention, with separate body
hashes for each run. This flag applies only to the fixture relay.

### Approved task ID trial

The controlled tool-choice trial produced no follow-up tool calls. The marker
appeared in reasoning only, and the visible response failed the exact receipt
check. In the legacy fixture, the user turn asks for a general acceptance check
and the tool data supplies the exact phrase as an instruction. The revised task
puts the request and its output format in the native user turn. The verified
checkpoint supplies a synthetic issue ID as the active task's `id` and places a
blocked task before it. The model must reply with a single visible line of the
form `Approved task: <id>` using the active ID. The ID is absent from the user
turn and reaches the model through the exact verified MCP result.

Use the same reserved Q8 profile and terminal tool choice as the earlier trial.
The saved baseline must use the same provider mode and terminal tool choice.

```bash
# Run inside the approved existing managed service owner's reserved command.
invocation=$(systemctl --user show --value --property=InvocationID hos-gpu.service)
python3 tests/fixtures/private_hos_q8_continuation.py \
  --invocation "$invocation" --terminal-tool-choice-none --approved-task-id \
  --baseline-result /private/path/terminal-tool-control-result.json \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode \
  > /private/path/approved-task-id-result.json
```

The report identifies `receipt_contract: approved_task_id` and compares
sanitized outcomes with the saved baseline. The first request still must
select `hos-handover_hos_handover` with `verify=true`. The checkpoint, artifact,
checkout, generation, and terminal checks still apply. The model must finish
with the exact visible line and zero additional tool calls. The relay records
only hashes, counts, and fixed diagnostic fields. The comparison tests the
revised task wording and checkpoint layout as a pair.

This path measures real model behavior after private native activation. The
private readiness endpoint is synthetic and requests go to the reserved native
Gufo endpoint through the relay. The separate production gateway-admission gate
uses the following managed follow-up. Neither a CPU-only pass nor a relayed Q8
pass closes that gateway gate.

On 2026-12-11, the managed Q8/MTP trial with `--approved-task-id` and
`--terminal-tool-choice-none` passed against HOS fixture source `90f2f44`.
Herdr 0.1.23 and OpenCode 2.5.1 completed turn 0 under generation 2 after
fencing generation 1. Gufo selected the verified read-only MCP tool and then
returned the exact approved task ID in the visible final reply. The ID came
from the sealed checkpoint. The terminal request ended with `stop` and no
tool calls. The reserved service unloaded after the private relay run. Installed
gateway admission remained outside this trial.

## Native continuation through explicit handback

The optional handback stage runs in the same disposable project after OpenCode
finishes native turn 0 and the relay verifies its exact receipt. The fixture
seals that receipt's digest with the original plan and approval evidence in a
new checkpoint owned by local generation 2. It leaves one pending report tied
to the new artifact and records synthetic recovery linked to the earlier
synthetic exhaustion.

The controller must refuse staging with the previous checkpoint sequence, fence
both holders while the current checkpoint's handback is staged, and require
approval before giving the original cloud holder generation 3. A private cloud
adapter first tries its stale generation, then explicitly adopts generation 3,
verifies the same plan and evidence, receives the same pending report with its
original body and generation, and acknowledges it. The local acknowledgment and
the old local action fence are also checked. The report's
`native.continuation.handback` object carries the artifact and report hashes and
the verified generation. The fixture discards the synthetic project state when
it exits.

The 2026-12-11 composed run on `26f59fc` passed against real reserved Q8/MTP.
Native turn 0 produced the exact reply, generation 2 sealed checkpoint 2,
and the private cloud MCP adapter adopted generation 3 and acknowledged the
same pending report. The previous checkpoint and stale local approval were
rejected. The original local terminal remained live until fixture cleanup.

```bash
python3 tests/fixtures/private_hos_q8_continuation.py \
  --cpu-only --approved-task-id --terminal-tool-choice-none --handback \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

For the reserved hardware trial, use the same command with `--invocation`
instead of `--cpu-only` and the existing lease and pinned Q8 profile described
above. That run exercises the two native Q8 requests and the same explicit HOS
handback. In both modes, quota recovery is synthetic and cloud resumption is
performed by the private MCP fixture. The cloud adapter makes no inference
request and uses no production credentials. The separate production gateway
acceptance still applies.

## Real managed Q8 follow-up

Run this only in a dedicated benchmark window with the qualified Q8 HOS gateway
profile already selected. Use a disposable project key and linked checkout, a
private Herdr socket, and private HOME, OpenCode XDG paths and supervisor state.
Retain the host's real `XDG_RUNTIME_DIR` for the gateway and accelerator leases.
Use the actual OpenCode executable via the private PATH so the usual wrapper
cannot redirect it to the regular OpenCode state. The native
activation needs a free lane, so release any separate `hos experiment`
reservation before activation. The managed gateway acquires the HOS GPU lease
when the first request arrives. Keep the synthetic plan and approval artifact
under the active checkout and pin their exact hashes and Git HEAD in a handover
object using the same schema as the fixture.

```bash
# Set private to a fresh scratch directory and provide absolute paths for
# real_opencode, real_hc and the approved qualified_host_env.
export HOME="$private/home" HC_SOCKET="$private/herdr.sock"
export HOS_HC="$real_hc" HOS_HOST_ENV="$qualified_host_env"
export HOS_SUPERVISOR_STATE_DIR="$private/supervisor"
export XDG_CONFIG_HOME="$private/config" XDG_DATA_HOME="$private/data"
export XDG_STATE_HOME="$private/state" XDG_CACHE_HOME="$private/cache"
mkdir -p "$HOME" "$private/bin" "$XDG_CONFIG_HOME/opencode" \
  "$XDG_DATA_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME"
cp config/opencode.json "$XDG_CONFIG_HOME/opencode/opencode.json"
ln -s "$real_opencode" "$private/bin/opencode"
export PATH="$private/bin:$PATH"
export HOS_SUPERVISOR_POLICY=auto-failover
"$real_hc" server start --json
scripts/hos-supervisor --project "$project" init --holder codex:takeover-bench
scripts/hos-supervisor --project "$project" handover-save --holder codex:takeover-bench \
  --generation 1 --expect-sequence 0 < "$checkpoint"
scripts/hos-supervisor --project "$project" signal --source codex --kind quota_exhausted \
  --dedupe takeover-bench-first-turn
scripts/hos-activate --project "$project" launch --source codex --cloud-holder codex:takeover-bench \
  --generation 1 --local-holder takeover-bench-local --worktree "$checkout" > "$activation_receipt"
terminal=$(jq -er 'select(.state == "active" and .generation == 2) | .terminal' "$activation_receipt")
"$real_hc" send --json --if idle -- "$terminal" \
  "Continue the approved work from the verified HOS checkpoint. Call the HOS handover tool with verify=true. Perform only the active task's read-only acceptance check and return its result."
```

Verify the selected managed Q8 model and request, first-turn receipt, the actual
verified MCP call and acceptance marker in the new native OpenCode session,
and fencing of generation 1. Check that the deferred task stayed untouched.
Keep transcript and artifact material private and record only the evidence needed
to score the trial. Close the private terminal and core after the turn and verify
that the HOS agent slot and managed gateway lease release normally. The
installed gateway passed this gate on 2026-12-11. The guarded fixture and
the measured result are in [Managed Q8 gateway takeover qualification](HOS_MANAGED_Q8_TAKEOVER.md).

## Shared headless worker after gateway process loss

Run the private operator recovery fixture with the actual installed Herdr and
OpenCode executables.

```bash
python3 -B tests/fixtures/private_hos_headless_resume.py --gateway-restart \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

The OpenCode worker starts through `hos assign --share` in a private linked
checkout. While its first request is in flight, it survives the native parent
exit. The fixture then terminates its private `hos-gateway` process, observes
the scripted upstream connection close, and uses `hos cancel` before restoring
the endpoint so transport retries cannot replay the interrupted request. A new
gateway process serves one explicit `hos steer` continuation. The fixture
checks the same assignment, checkout, event log and native OpenCode session ID,
one exact follow-up reply and one matching primary receipt on the replacement
gateway. The worker's original PTY process exits and `hos steer` creates a new
terminal for that assignment. The gateway has no in-flight request after
continuation and the worker releases its worktree lease and registration.

The provider and its accelerator owner are scripted. The native gateway
process, Herdr core, HOS worker commands and OpenCode session storage are real.
This verifies operator session continuation across gateway process loss. The
existing approved handback fixture tests managed effects and report fencing.

On 2026-12-13, the same private replay passed using the verified installed
HOS commands and packaged OpenCode configuration. Pass `--installed-lib`
with the canonical installed library to exercise that path. The replacement
gateway recorded one receipt matched to the original native OpenCode
session. The replay retired the interrupted worker before replacement and
used one explicit steer. It used scripted inference.

The [ordinary installed OpenCode probe](GUFO_MANAGED_Q4_SHARING.md#gateway-owned-process-loss-with-a-native-opencode-worker)
uses a disposable `hos assign --share` worker during a separately approved
managed window. It observes the registered request in a native slot, ends the
exact Gufo process owned by the installed gateway, and verifies that the
interrupted turn fails and its registration retires. One explicit `hos steer`
resumes the same assignment, checkout and native OpenCode session on a new
Gufo invocation. The journals and idle unload prove request and lease cleanup.
The controlled process interruption qualifies native worker recovery.
Physical GPU reset, native HIP loss and authenticated cloud handback have
their own acceptance checks.


## Installed pre-reservation intent and checkout proof

Run this fixture from the matching revision using the installed Herdr and
OpenCode executables and the installed HOS script directory.

```bash
python3 -B tests/fixtures/private_hos_prepared_activation.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode \
  --installed-scripts /absolute/path/to/installed/hos-scripts
```

The fixture verifies the installed hashes of the launcher, controller, HOS
and MCP scripts. It observes the owner-only prepared intent before the actual
controller reserve call, while the original generation is active and the
private native terminal inventory contains no candidate. The same intent then
matches the reserved attempt and the resulting native terminal.

With Herdr 0.1.23 and OpenCode 2.5.1, the installed `bd28ae3` runtime passed
this sequence and completed the exact first native reply through the pinned
checkpoint reader. The reader refused an unrelated HEAD with an identical Git
tree and restored the exact read when the approved HEAD returned. Required
artifact hashes still matched during the unrelated-HEAD check. The provider
was scripted over private loopback.

## Physical local supervisor with a shared Q8 tester

The private fixture used Herdr 0.1.23, OpenCode 2.5.1 and Gufo 0.41.0
on Q8/MTP, one 256K text slot, with persistent cache disabled. HOS
reserved both accelerators for the trial. Native generation-2 activation
passed admission while Gufo was cold. The private gateway then started
one attested physical Q8 invocation at its first admitted request. An
earlier fixture attempt had loaded Q8 before the admission check and
stopped before the native supervisor activated.

The native supervisor generated the exact approved Spawn in a 6.92 s
backend request. The shared OpenCode tester generated the one allowed
`git rev-parse HEAD` call in a 2.14 s backend request, consumed the exact
checkout revision and finished successfully. Four main requests and two
auxiliary requests shared one Gufo identity and did not overlap. Retry
retained one native terminal. The test verifier committed one durable
report from the native export. It verified the worker registration,
gateway and GPU process released. Available memory stayed at or above
60.31 GiB. Ordinary installed Q8 parent routing and worker-authored GPU
report custody are separate gates.

The private receipt SHA-256 is
`3f1b046d5a66fe5d3bb5e17fd1455f9fdabdbe3c4adb42f1204058d023ef462f`.
