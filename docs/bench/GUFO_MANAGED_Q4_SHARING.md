# Managed Q4 sharing qualification

Use a dedicated GPU benchmark window with the installed HOS gateway running,
no other GPU clients, no GPU reservations, and Gufo fully unloaded. Use the
known Q4 profile with Qwen4 UD-Q4_K_XL, 128K context, one session, MTP and text
only. The standard installation uses the gateway's optional
`%h/.config/hos/host.env` environment file and the GPU launcher's default
`$HOME/.config/hos/host.env`. The probe derives that path from the running
gateway's home, checks the installed unit settings and user manager environment,
and verifies the same home in the GPU process after startup. Record the approved
weights and Gufo release with the host profile. [Pinned Q4 GGUF files](https://huggingface.co/api/models/unsloth/Qwen4-35B-A3B-GGUF/tree/3260a77d6f04ad2a5b227b1915b6a1d148140fad/UD-Q4_K_XL), [systemd service environment](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#Environment%20Variables%20in%20Spawned%20Processes)

```bash
python3 -B docs/bench/gufo-managed-q4-sharing.py --approved-managed-window \
  > /private/path/q4-sharing.json
```

For an existing explicit profile, both managed services must already select
the same `HOS_HOST_ENV`. Supply `--profile /absolute/path/to/approved-q4-host.env`
to verify an expected profile path.

The probe takes HOS's existing GPU agent slot to keep ordinary HOS jobs out of
the test and verifies the gateway uses the same runtime lease directory. The
installed gateway acquires the GPU lease and starts the managed service on the
first readiness request. The script confirms the running model, context, slot
count, service invocation and launch arguments. It adds one
synthetic client to HOS's normal shared-worker registry and submits two different
marker prompts through separate connections to the gateway. Passing requires two
in-flight gateway requests with one Gufo request processing and another queued,
the exact distinct final markers, a drained queue and available memory above the
HOS floor. The report records both invocations and the profile digest. [Gufo 0.41.0 ready, slots and queue telemetry](https://gufo.blog/docs/0.41.0/server#metrics)

The probe unregisters its worker before waiting for normal gateway idle unload.
Passing also requires the same gateway instance, an inactive GPU unit, closed
native port, absent Gufo container and free GPU lease. Use ordinary HOS status
tools if cleanup is unverified. An active `hos experiment` reservation causes
the gateway to refuse new requests, so run this test in the managed window
after the experiment reservation releases.

## Native pending cancellation

Run this arm with a gateway build that propagates client resets. It uses the
same one-slot profile, lease and cleanup checks as the sharing probe.

```bash
python3 -B docs/bench/gufo-managed-q4-sharing.py --approved-managed-window --cancel-pending \
  > /private/path/q4-pending-cancel.json
```

The probe starts one marked request with 2,400 short synthetic records and
waits for its native task ID. A separate short request must appear in Gufo's
pending count before the probe resets that client's TCP connection. Passing
requires the pending count to fall from one to zero, the gateway's active
count to fall from two to one, and the original task ID to stay in the
processing slot at that point. The original request and a short replacement
must then return their exact markers. The probe issues no retries, uses the
configured native queue limit and never has more than two clients in flight.
If the original finishes before cancellation is observed, the trial is
inconclusive. [Gufo 0.41.0 slot and queue telemetry](https://gufo.blog/docs/0.41.0/server#metrics)

For overflow qualification, select a private managed profile with
`HOS_GPU_MAX_PENDING=1` in both units. Pass its exact absolute path to the
benchmark. It verifies the native launch flag before requiring HTTP 429 on
a third request while the original task and existing waiter stay in place.

```bash
python3 -B docs/bench/gufo-managed-q4-sharing.py --approved-managed-window \
  --profile /absolute/path/to/private-profile.env --cancel-pending --verify-overflow
```

## Installed Q4 evidence

On 2026-12-11, the installed default Q4/MTP 128K one-slot profile passed.
Two distinct connections returned exact markers from 18,138 and 19,339 prompt
tokens in 5.758 and 11.943 s. The sampler observed one Gufo request processing
and one queued while the gateway had two in flight. Minimum available RAM was
70.43 GiB against a 16 GiB floor. The original gateway instance released the
GPU lease and unloaded Gufo after its normal idle timeout.

After the gateway update to `17f575c`, the installed `--cancel-pending` trial
observed Gufo's queue go from one pending request to zero in 4.485 s after a
client reset. The same 37,339-token task was still processing on the original
native task ID. It returned its exact marker, and a 111-token replacement
also completed. Minimum available RAM was 65.65 GiB. The GPU unloaded after
the idle window.

On the same managed invocation, an exact 8,388,608-byte synthetic Chat
request returned HTTP 200 and Gufo's exact requested reply. A declaration
one byte larger returned HTTP 413 before the client sent any body. The
default-queue saturation step subsequently lost sampler telemetry during
the burst, so overflow status remains unqualified. A separate diagnostic
received HTTP 503 from Gufo's `/metrics` and `/slots` under the same burst,
with the gateway still holding the GPU and 65.61 GiB available.

Installed `e956da6` passed the bounded overflow arm with one native waiter.
The third client received HTTP 429 with Gufo's `queue_full` error while the
same 37,339-token task kept processing. Resetting the waiter released its
queue entry in 4.36 s. The original task and 111-token replacement returned
their exact markers, with at least 64.92 GiB available against the 16 GiB
floor. The GPU unloaded, and the private queue limit was removed by the
profile restore.

A GPU-only reservation also drained a live 48,441-token request through the
installed gateway. A later request received HTTP 503 with `Retry-After: 30`.
The first request returned its exact marker before the reservation child
started. The child verified the GPU lease and preempt marker were held, the
NPU lane was unreserved, and the GPU backend was unloaded. Everything released
under the original gateway invocation.

## Native supervisor and worker baseline

For the additional OpenCode baseline, use two disposable linked HOS worktrees
and the same approved Q4 profile. In one terminal run a supervised marker turn in
the GPU owner. While the owner stays warm, run the shared worker with a private
task file asking for a different exact marker and no tools or edits.

```bash
hos chat --backend gpu --role reviewer --effort off "$owner_worktree"
hos worker --backend gpu --role tester --effort off --share \
  --worktree "$worker_worktree" --task "$worker_marker_file" --timeout 120
```

These commands run in separate terminals. Record the native OpenCode sessions,
both exact markers, gateway `passthrough_active` during the worker, and the same
GPU invocation before and after the shared worker exits. Exit the owner TUI
normally and verify lease and unit release. The synthetic two-connection probe
covers gateway ownership and serialization. This native baseline covers
passthrough under a separate owner. The CPU lifecycle test covers a cancelled
client, admission fencing and simulated owner loss without a second lease or
replay.

On 2026-12-11, installed HOS and OpenCode 2.5.1 completed the native baseline
in two private linked worktrees and isolated OpenCode data directories. The
reviewer and tester returned their distinct exact markers in separate native
sessions. The gateway showed passthrough under the reviewer's original Gufo
invocation. The sessions contained only their visible text replies and the
worktrees stayed clean. The tester unregistered. The reviewer exited normally,
both HOS locks released, and the GPU unit and temporary chat drop-in cleared.

A follow-up sent SIGTERM to the exact disposable HOS tester while its process
was registered and its request was in gateway passthrough. The tester exited
130 and released the registration. The reviewer then returned the remembered
marker in the same native OpenCode session under the original Gufo invocation
and GPU lease. All test-owned resources released after the reviewer exited.

A separate test stopped the owned Gufo invocation with a registered tester in
passthrough. The tester produced no accepted reply and needed explicit
cancellation. HOS cleared its request and registration before the benchmark
started the replacement model. The same reviewer and locks survived. The
reviewer recalled the exact marker in its original native session on the new
Gufo invocation. The test cleaned up the replacement when the owner exited.

A final trial killed the disposable reviewer's exact OpenCode process while
the tester had a request in passthrough. The benchmark cancelled the tester,
then checked that the HOS wrapper exited nonzero and both locks, the GPU
service and the chat drop-in cleared. The installed control recorded `done`.
The candidate replay recorded `failed` with `rc=-9`. An explicit HOS relaunch
reattached to the original OpenCode session, recalled its exact marker on a
new Gufo invocation, and exited normally.

## Healthy installed sharing with a native Pi worker

Use the approved ordinary managed window above with the installed Q4/MTP
128K one-slot text profile already selected. The offline preflight checks
the six runtime and policy assets against the reviewed checkout. A private
native Herdr terminal checks the linked checkout lock, resolves the shared Pi
worker options, verifies Pi 1.10.0, and allocates a native Pi UUID. It runs
without contacting a gateway or model.

```bash
/usr/bin/python3 -B docs/bench/gufo-managed-worker-preflight.py \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pi-installation
```

When the ordinary window is approved, run the healthy arm on a cold,
unreserved installed gateway with no unrelated HIP holders.

```bash
/usr/bin/python3 -B docs/bench/gufo-managed-q4-sharing.py \
  --approved-managed-window --shared-pi \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pi-installation \
  > /private/path/installed-shared-pi.json
```

The probe holds the ordinary GPU agent-slot lock. The installed gateway
takes the GPU lease on demand. A disposable Herdr core and linked checkout
run explicit `hos assign --share --harness pi` and one `hos steer`.
Passing requires both turns to occupy the original native slot under the
exact registration and checkout lock. The worker must return the seed key
and recall it on the next turn in the same Pi UUID and transcript. The
original gateway lease, Gufo invocation, and container must remain the
same. The probe checks for exactly two journal request IDs, a drained queue,
released worker registration and checkout lock, and the normal gateway
idle unload. It samples for competing work and reservations during cleanup,
then checks that the original request IDs still account for the entire
Gufo invocation after unload. It performs no Gufo process interruption or
configuration change.

Private installed-layout scripted and private physical Gufo runs already
covered the shared worker route in disposable runtimes. The run below used the
ordinary installed gateway and its normal leases.

### Installed healthy Pi result

On 2026-12-13, the approved run passed on installed HOS `b323c79` with
Pi 1.10.0, Herdr 0.1.23 and Gufo 0.41.0. The profile was Q4/MTP with a
128K context and one text slot. The setup turn and explicit steer used
the same Pi UUID, committed transcript, gateway lease and Gufo
invocation. Both turns occupied the native slot and returned the exact
marker. After idle unload, the invocation journal still contained
exactly two POSTs. The checkout lock and both accelerator leases were
free, and the gateway invocation was unchanged. Minimum sampled
available memory was 67.957 GiB.

| Gufo request | Duration | First token | Prompt tokens | Cached tokens | Generated tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Seed | 2.934 s | 2.824 s | 6,606 | 0 | 14 |
| Recall | 1.880 s | 1.779 s | 11,837 | 6,620 | 14 |

These are request timings for two short marker replies. The process-loss
arm has a separate acceptance result.

### Implicit shared selection

The private gateway selected Pi for an eligible assignment with no harness
flag. Gufo served one physical Q4/MTP request at 128K on a single slot under
exclusive HOS experiment leases. The answer matched, unregistered requests
were refused, and the registration, queue and managed backend cleared.
Available memory stayed above 74.2 GiB.

```bash
hos experiment --exclusive -- /usr/bin/python3 -B tests/fixtures/private_hos_pi_launcher.py \
  --live-shared --operator-default \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pi-installation
```

The earlier two-turn installed hardware result selected Pi explicitly. With
`HOS_GPU_WORKER_HARNESS=pi`, run the installed healthy probe with
`--operator-default` to exercise implicit selection on the already-owned
Q4 lane. The fixture supplies `--share` and verifies that HOS records Pi,
then checks the same two turns, session continuity and cleanup.

```bash
hos experiment --managed-gateway -- /usr/bin/python3 -B docs/bench/gufo-managed-q4-sharing.py \
  --approved-managed-window --shared-pi --operator-default \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pi-installation
```

The wrapper holds the normal GPU agent-slot lease until the driver exits.
The installed gateway owns the GPU lease and unloads through its normal idle
timeout. Use a dedicated managed window. The driver validates the inherited
descriptor and verifies that only the two expected inference requests reached
the managed invocation. It records `managed_gateway_experiment_agent_slot`
when the wrapper supplied the lease.

On 2026-12-14, the implicit two-turn run passed with installed HOS
`27df3e5`, Pi 1.10.0 and Gufo Q4/MTP at 128K with one text slot.
The installed launcher selected Pi for the approved shared worker and
recalled its marker on the same Pi UUID and transcript. Both turns occupied
the native slot and used the original gateway lease and Gufo invocation.
The Gufo journal contained exactly two request IDs after idle unload.
The queue, worker registration, checkout lock and experiment slot all
released. Minimum sampled available memory was 70.290 GiB with a
16 GiB admission floor. The private receipt SHA-256 is
`c9e6e5bb733f0ad8213f7ea51835a3f991d6e1b44ec1e15782698fa75bbe5b55`.

CPU coverage also verifies the OpenCode fallback when the owner check fails.

## Scoped Pi handback through the ordinary installed gateway

Use a dedicated managed benchmark window with one Q4/MTP 128K text slot
and the ordinary installed HOS gateway. The probe creates a private
Herdr core and controller ledger and uses the installed MCP, supervisor
and worker entry points. It uses scripted controller authority and no
cloud provider requests.

```bash
hos experiment --managed-gateway -- /usr/bin/python3 -B docs/bench/gufo-managed-q4-sharing.py \
  --approved-managed-window --pi-inflight-handback \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pi-installation
```

On 2026-12-14, HOS `480c1da` with Pi 1.10.0 and Gufo 0.41.0
served the seed, retiring turn and successor through the same gateway
lease and Gufo invocation. Gufo task 2 and its scoped worker registration
were still active when the approved generation-3 claim committed and
when the gateway refused a second request from that retired registration.
The retired turn left a private archive and published no report.
The successor recalled the exact seed in the original Pi UUID and
transcript inode. The generation-3 report had one durable acknowledgment.
The three journal request IDs `r19`, `r69` and `r91` were unchanged
after idle unload, and both GPU locks released. Minimum sampled available
memory was 71.451 GiB against a 16 GiB floor. The receipt SHA-256 is
`e818cb147045892f8a221e6a3742a023fd79ad07bee3ec5651880de0f720f7c2`.

The first attempt returned a seed with extra text and failed the exact
transcript check after one request. The passing attempt reused the
qualified seed and recall prompts from the healthy-sharing probe.

### Acknowledge the physical report from the original Codex session

```bash
hos experiment --managed-gateway -- /usr/bin/python3 -B docs/bench/gufo-managed-q4-sharing.py \
  --approved-managed-window --pi-codex-ack /absolute/path/to/codex \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pi-installation
```

On 2026-12-14, the composed 128K single-slot Q4/MTP run passed on
installed HOS `4e515a1`, Gufo 0.41.0, Pi 1.10.0 and native Codex
0.177.4. The retiring worker and Gufo task 2 were active across the
approved generation-3 claim. The checkpoint preserved a pending operator
decision and both assignments. The retired registration and report were
fenced. The physical successor recalled the seed in the same Pi UUID
and transcript inode.

The installed one-shot launcher resumed the original Codex thread and
appended to the same rollout inode, attested the exact checkpoint, and
acknowledged one successor report in the same SQLite ledger. The original
seed report stayed pending. Codex used five scripted responses confined
to private loopback. Native Gufo journal IDs `r19`, `r45` and `r67`
matched after ordinary idle unload. Both GPU locks released, with
73.680 GiB minimum sampled available memory. The receipt SHA-256 is
`6f7cf8bc4eb8a6535df12a7f55725534b15fc944c745c32e0b595fc774a0cff7`.

The same native proof passed on installed HOS `00c7a7f` after the
managed Spawn transport update. The three physical requests used the
ordinary gateway and one Gufo lease across the approved generation-3
transfer. The successor kept the Pi UUID and transcript inode. The
original Codex rollout acknowledged the exact successor report with
five scripted loopback responses. Gufo request IDs `r24`, `r76` and
`r98` were confirmed after idle unload. Both GPU locks released and
minimum sampled available memory was 71.656 GiB. The receipt SHA-256
is `fb85bf38dc05a83586f4ecaa7e49ded8879a152741db55a31a0879fa0af9e6de`.

## Gateway-owned process loss with a native Pi worker

Use a separately approved ordinary managed benchmark window for the fault
arm with the installed Q4/MTP 128K single-slot text profile selected. The
installed gateway must be running and cold, with no accelerator
reservation, active GPU request, shared worker, or other HIP holder.
Use Linux system Python with pidfd support, an absolute Herdr CLI path, and
the verified Pi 1.10.0 npm prefix. The checked-out HOS runtime files must
match the installed files.

```bash
/usr/bin/python3 -B docs/bench/gufo-managed-q4-sharing.py \
  --approved-managed-window --process-loss \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pi-installation
```

The fixture takes the ordinary GPU agent-slot lock. The installed gateway
retains ownership of its own GPU lane. An isolated Herdr core, private
linked worktree and explicit shared Pi assignment seed a native session
with a synthetic key. The probe waits for the next turn to hold the
attested registration and occupy the original Gufo slot before sending
SIGKILL through a pidfd for that exact container process. With the
descriptor open it rereads the original request IDs and HIP holders,
then verifies the worker and invocation again before signaling.

The failed turn must settle and leave the original transcript intact.
After the request, registration and original unit drain, one ordinary
readiness request triggers the gateway's replacement on the same lease.
An explicit operator steer must recall the exact key in the original Pi
session with no checkout edits. The invocation journals must show two
worker requests on the original instance and one newly requested turn
on the replacement. The probe then verifies idle unload. If the
in-flight turn or process cannot be attributed, the probe fails before
signaling it.

The measurement covers one process interruption and ordinary worker
continuation. A physical GPU reset, native HIP loss status, supervisor
handback and durable supervisor reports are separate gates. The fixture
does not edit the installed gateway, GPU unit or profile.

### Installed process-loss result

The separately approved run passed on 2026-12-13 using installed HOS
`b323c79`, Gufo 0.41.0 Q4/MTP at 128K with one slot, and Pi 1.10.0.
The pinned Gufo process exited with status 137 during the second
request. Pi recorded the interrupted turn as failed and preserved
the committed transcript. One explicit steer recalled the original
key on the same Pi UUID using a new Gufo invocation and the original
gateway lease.

The journals still contained exactly two requests on the original
invocation and one on the replacement after idle unload. The gateway
invocation stayed the same, the GPU server unloaded, and both
accelerator leases were free. The physical GPU reset and native HIP
loss gates remain open.

## Gateway-owned process loss with a native OpenCode worker

Use the approved ordinary managed window with the installed Q4/MTP 128K
single-slot text profile already selected. Start with a cold gateway lane
and no competing accelerator work. The probe holds the ordinary GPU
agent-slot lock and lets the installed gateway acquire its own GPU lease.
An active experiment reservation would refuse shared-worker admission.

```bash
/usr/bin/python3 -B docs/bench/gufo-managed-q4-sharing.py \
  --approved-managed-window --process-loss-opencode \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/native/opencode
```

Pass the pinned Linux OpenCode 2.5.1 executable from the
[scoped tool qualification](OPENCODE_SCOPED_TOOLS.md). The fixture installs
the packaged role permissions in a private home and points both the primary
model and title model at the ordinary gateway. The probe seeds a synthetic
key in an isolated native session and cuts the exact Gufo process while the same worker's next
turn holds the registered native slot. The interrupted turn must settle
as failed and preserve the committed seed. Only after the old invocation
drains does the probe request the replacement and steer the same native
session. The journal check accounts for all inference requests on both
invocations and the probe waits for ordinary idle unload and lease release.

### Installed OpenCode process-loss result

On 2026-12-13, the run passed on installed HOS `b3b9fbc` with OpenCode
2.5.1, Herdr 0.1.23 and Gufo 0.41.0 Q4/MTP at 128K with one text slot.
The original Gufo process exited 137 during the registered turn. OpenCode
recorded the gateway's HTTP 503 `opencode_attempt_failed` reply. The gateway
refused the retry before Gufo admission. The interrupted turn failed and
the committed seed stayed intact.

One explicit steer recalled the exact key in the same native OpenCode
session and checkout on a new Gufo invocation under the original gateway
lease. The journal after idle unload contained three old invocation requests
for the seed, title and interrupted turn, plus one request on the replacement.
Both GPU locks and the checkout lock released. The installed gateway process
and profile were preserved. Physical GPU reset and native HIP loss through
the installed gateway remain separate acceptance checks.

### Gateway process replacement during OpenCode work

The shared OpenCode registration binds to its gateway invocation before
the gateway forwards an upstream request. A replacement gateway rejects
an attempt already bound to another invocation before lane admission
and responds with HTTP 503 and `X-Should-Retry: false`. A fresh attempt
created by an explicit `hos steer` can attach to the replacement.

The private installed-layout Linux replay restarted the gateway while the
original OpenCode worker still held its registration. After an explicit
cancel and steer, OpenCode 2.5.1 continued the same session and checkout.
The replacement forwarded one fresh primary request and the two
registrations recorded different gateway invocations. The trial used
scripted loopback inference. Focused HTTP tests checked refusal before
admission and suppression of upload when the registration write fails.

```bash
python3 -B tests/fixtures/private_hos_headless_resume.py \
  --gateway-restart-before-cancel --installed-lib /absolute/path/to/hos-library \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode
```

```bash
python3 -B -m unittest discover -s tests -p test_managed_q4_sharing_probe.py -v
python3 -B -m unittest discover -s tests -p test_gufo_managed_worker_restart.py -v
python3 -B -m unittest discover -s tests -p test_shared_gateway_lifecycle.py -v
```
