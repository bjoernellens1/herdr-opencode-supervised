# Agent Chat loader review and U1 boundary

The review used Agent Chat 0.1.20 at `708d89e5d71b5e1c3f7eaaeddd50145946c86a08` with installed Herdr app 0.1.21 and `hc` 0.1.23. The public source archive had SHA-256 `d7fd542040edc7801944afbe8b66004141f7037606a1b62739c18dc1909a9cee`. The [pinned recipe](https://raw.githubusercontent.com/werlang/herdr-agent-chat/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/RECIPE.md) describes the native terminal attachment and interaction checks.

`herdr-app check /scratch/herdr-app-home/mods/agent-chat` passed in Bubblewrap with a read-only mod, private `HERDR_APP_HOME` and `USERPROFILE`, an empty process environment except fixture settings, loopback only, and no display or live core socket. The loader requires an absolute Git dependency cache home even for this mod. It warned about a stranded asynchronous host-module task during teardown. The version-matched loader covers the initial description and eager elements. Layout, later states and clicks still need a window test. Thirty-six upstream pure Node tests passed for pane visibility, pending message, session command, steer and OpenCode attach helpers. [Herdr app loader coverage](https://github.com/herdrdev/herdr-app/blob/v0.1.21/defaults/AGENTS.md)

| Managed HOS boundary | Pinned Agent Chat behavior |
| --- | --- |
| Target and owner | An explicit terminal prop selects its address. Otherwise the mod follows focus and can fall back to another live terminal. Send calls `hc send` for the address and Stop calls `hc interrupt`. The mod does not verify the HOS holder or generation. [Target selection](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/main.js#L287-L321) · [Send](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/main.js#L1829-L1886) · [Interrupt](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/main.js#L2410-L2427) |
| Transcript and session | The local OpenCode reader invokes `sqlite3 -readonly` on `~/.local/share/opencode/opencode.db`. HOS V2 uses `~/.local/share/hos/opencode-v2/opencode/opencode.db`, and the local `sqlite3` executable was absent. The reader prefers a recorded session ID and can fall back to title and working-directory matching. [Native transcript lookup](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/opencode-transcript.js#L70-L116) · [HOS data layout](../CONTEXT.md#31-memex-raw-evidence-and-accounting) |
| Model, launch and approval | OpenCode model switching invokes the native model endpoint. A fresh switch can create a session, terminate the TUI and reopen it on that session. Quick approval sends terminal keys, and blocked-reply paths can use `hc send --force`. These paths have no HOS approval or lease check of their own. [Model switch](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/main.js#L4551-L4645) · [Approval keys](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/main.js#L2865-L2961) |

Keep the managed session in the [native `hc` terminal](../CONTEXT.md#5-native-herdr-app-mods). The available HOS activation fixture already supplies a private core socket, owner and generation, and scripted provider. A U1 window test needs a disposable app home and display, an explicit fixture terminal and owner pin, and a reviewed path that keeps model switching, launch and quick approval out of the acceptance flow. The installed host has Xwayland but no Weston for the upstream headless sandbox. Then verify one UI Send and one UI Stop on the same live native session, one provider submission, and unchanged owner and provider routing. [Version-matched headless sandbox](https://github.com/herdrdev/herdr-app/blob/v0.1.21/scripts/sandbox) · [HOS private activation fixture](../../tests/fixtures/private_hos_activation.py)

The installed OpenCode 2.5.1 interrupt endpoint takes a session ID and an
optional resume flag. Its coordinator interrupts the execution active for
that session at delivery time. An earlier status read leaves room for the
turn to change. Native ACP cancellation is tied to a prompt owned by its own
ACP instance. HOS Herdr workers run separate standalone instances, so that
cancellation cannot address their in-flight turns. A managed Chat Stop
needs an interruption operation that checks the expected execution as part
of delivery to the verified worker instance.
[Pinned interrupt contract](https://github.com/anomalyco/opencode/blob/d98c6c183c72d0f9aa66108721b2a27c04936df2/packages/protocol/src/groups/session.ts#L802-L824) ·
[Pinned ACP prompt cancellation](https://github.com/anomalyco/opencode/blob/d98c6c183c72d0f9aa66108721b2a27c04936df2/packages/cli/src/acp/turn.ts#L427-L445) ·
[Pinned standalone instance ownership](https://github.com/anomalyco/opencode/blob/d98c6c183c72d0f9aa66108721b2a27c04936df2/packages/cli/src/services/standalone.ts#L17-L55)

## Exact Stop in an owned ACP session

```bash
python3 -B tests/fixtures/private_managed_acp.py \
  --opencode /absolute/path/to/opencode
```

In the private OpenCode 2.5.1 fixture, `hos-managed-acp` owns the native session
and serializes prompts over a private pipe. A Stop is bound to the broker
invocation, worker, native session and execution. The broker sends
`$/cancel_request` with that execution's JSON-RPC prompt ID. The fixture
observes the exact cancelled reply and a disconnected provider request.
The broker waits for the private child and its process group to retire before
admitting another prompt. A new child resumes the same native session. An old
or duplicate Stop leaves the next prompt running. An uncertain reply or
forced retirement seals the broker against new prompts.

The HOS parent owns authorization and configuration. It must pin the live
Herdr core and terminal, checkout and revision, selected role, and verified
provider route. Before delivery it reserves one approved action through the
supervisor ledger. Bind the operation kind, broker invocation, worker, native
session and execution ID into the approved payload. Also bind the prompt hash
for Send. Replay uses the original ledger receipt. An uncertain delivery
requires reconciliation. The app can call an adapter under that boundary
while the parent retains the broker pipe.

The broker fixture uses an explicit synthetic worker address and a loopback
provider. The separate parent fixture binds that broker to a real private
Herdr core and live terminal, and reserves Send and Stop through the real
supervisor ledger.

```bash
python3 -B tests/fixtures/private_managed_acp_parent.py \
  --opencode /absolute/path/to/opencode --hc /absolute/path/to/hc
```

The parent fixture verifies that a stale owner, altered text and replayed
actions reach no broker delivery. The approved Stop resolves after the exact
native reply and retirement. A deliberately lost Stop receipt leaves the
action uncertain and fences retry and owner transfer. Both turns use the
same native OpenCode session and verified terminal address. The terminal is a
passive anchor in this fixture.

## Private Agent Chat window acceptance

```bash
python3 -B tests/fixtures/private_agent_chat_managed_acp.py \
  --herdr-app /absolute/path/to/herdr-app --hc /absolute/path/to/hc \
  --opencode /absolute/path/to/opencode --mod /absolute/path/to/mods/agent-chat \
  --display-tools /absolute/path/to/display/usr --output-dir /new/absolute/receipt
```

The display tool directory contains `bin/Xvfb` and `bin/xdotool`. The
fixture checks the pinned Agent Chat source hash and the exact installed
Herdr and OpenCode versions. It launches a private app window with software
rendering and uses a test-only adapter to deliver actions through the real
supervisor ledger and managed broker.

Real pointer clicks sent and stopped turn A, sent turn B, and replayed the
old Stop. The provider disconnected A. B stayed active after the replay and
returned the expected reply. The original Herdr core, terminal, process and
OpenCode session stayed live. The run recorded three broker dispatches and
two scripted provider requests. The receipt and screenshots show the exact
tested sequence.

### Verify the installed view

The private managed panel fixture also accepts `--installed-lib` and
`--installed-mod` with the canonical HOS library and Agent Chat paths.
Supply the reviewed upstream mod with `--mod`. This mode verifies the
installed command targets and runtime bytes, compares the adapted mod
with the reviewed builder, and copies the installed mod into a disposable
app home. It uses a private display and scripted loopback inference.

On 2026-12-13, the installed OpenCode 2.5.1 view passed approved Send and
Stop. The installed Pi 1.10.0 view also passed a separately approved
continuation on the same native UUID and terminal. Both private windows
verified exact execution identity, request drain and runtime cleanup.
The focused user window remains a separate qualification step.

The installed `6ee59f4` Pi replay also passed in a private Herdr 0.1.21
window. It verified 11 installed runtime assets and the adapted mod bytes.
Approved Send and Stop reached the exact native execution, the stream
disconnected and drained, and one separately approved continuation kept
the same native Pi UUID and terminal. The private runtime cleared after
terminal exit. The provider was scripted. Receipt SHA-256
`f7da5fb35430c5defd9650938cfcb7dc275c36197ef6bca464fe7b3266d862b3`.

## Opt in to a managed terminal

The Linux managed mode uses Herdr core 0.1.23, OpenCode 2.5.1, Bubblewrap
and socat. Start it from the named project owner's local Herdr core.
Pass the absolute path to the native OpenCode binary.

```bash
hc run --bg --name managed-chat --no-parent --cwd "$checkout" \
  --label "hos-project=$project" --label hos-managed-acp=1 -- \
  env HOS_SUPERVISOR_PROJECT="$project" HOS_SUPERVISOR_ID="$holder" \
  HOS_SUPERVISOR_GEN="$generation" \
  hos agent --managed-chat --role light-editor --backend gpu \
    --name managed-chat --opencode "$opencode_binary" "$checkout"
```

The worker holds the usual worktree and agent slot. The existing gateway
admits inference requests and owns backend resources. The worker sandbox
has a writable checkout and private OpenCode session data. Its network
access is restricted to the selected HOS models and chat completion routes.
Git metadata, host credentials, deployment caches and controller authority
are outside the sandbox. The launcher refuses a workspace that contains
trusted executables or the operator ledger. Use an installed runtime when
working on the HOS source checkout. The writable mounts refuse files with
multiple hard links to keep writes within the approved workspace.

Build the managed view from the pinned upstream Agent Chat source into a
private app home's new `mods/agent-chat` directory. The builder verifies the
source tree and embeds the absolute installed client. Open its tab with the
exact `core:terminal` address, using `hc server status --json` for the core
ID and the address reported by `hc run`.

```bash
python3 -B context/mods/agent-chat/build.py --source "$upstream_mod" \
  --client "$(command -v hos-managed-chat)" --output "$HERDR_APP_HOME/mods/agent-chat"
herdr-app do tab.new --name "Managed Agent Chat" --mod agent-chat \
  --props "$(jq -cn --arg worker "$worker" '{hosManagedWorker:$worker}')"
```

Send and Stop prepare an immutable action. Copy its handle from the panel.
The operator can inspect the exact draft or selected execution with the
client's `approval` request, then approves the matching payload using the
existing supervisor ledger. The Deliver button submits the approved handle.

```bash
status=$(hos-managed-chat request --worker "$worker" --json '{"op":"status"}')
invocation=$(jq -er '.result.invocation' <<< "$status")
approval=$(hos-managed-chat request --worker "$worker" --json "$(
  jq -cn --arg invocation "$invocation" --arg handle "$handle" \
    '{op:"approval",invocation:$invocation,handle:$handle}'
)" | jq -e '.result')
printf '%s\n' "$approval"
```

After reviewing the payload, run the exact approval from the trusted
operator shell. The initialized owner and generation must still match.

```bash
python3 "$HOME/.local/lib/herdr-opencode-supervised/hos-supervisor" \
  --project "$(jq -r '.project' <<< "$approval")" \
  action-approve "$(jq -r '.id' <<< "$approval")" \
  --holder "$(jq -r '.holder' <<< "$approval")" \
  --generation "$(jq -r '.generation' <<< "$approval")" \
  --kind "$(jq -r '.kind' <<< "$approval")" \
  --target "$(jq -r '.target' <<< "$approval")" \
  --payload-sha256 "$(jq -r '.payload_sha256' <<< "$approval")"
```

The private production-route fixture runs both managed lanes against the
actual HOS gateway and a scripted upstream. It verifies refusal before
approval and drains the exact gateway stream after Stop.

```bash
for backend in gpu npu; do
  python3 -B tests/fixtures/private_hos_managed_chat.py \
    --backend "$backend" --hc /absolute/path/to/hc --opencode "$opencode_binary"
done
```

The managed-view fixture uses the same standard launch, sandbox, ledger and
gateway with actual Send and Stop clicks in a separate Herdr window. In the
fixture, preparation and approval are separate from delivery. One approved
Send reaches the scripted upstream, and the approved Stop drains it on the
same native terminal and session.

```bash
python3 -B tests/fixtures/private_hos_managed_chat_panel.py \
  --herdr-app /absolute/path/to/herdr-app --hc /absolute/path/to/hc \
  --opencode "$opencode_binary" --mod "$upstream_mod" \
  --display-tools /absolute/path/to/display/usr --output-dir /new/absolute/receipt
```

### Private Pi panel replay

Run the same private Herdr window with the pinned Pi 1.10.0 package and a
scripted Q4/MTP provider through the real HOS gateway. `--mod` points to
`mods/agent-chat` in the pinned upstream tree.

```bash
python3 -B tests/fixtures/private_hos_managed_chat_panel.py \
  --herdr-app /absolute/path/to/herdr-app --hc /absolute/path/to/hc \
  --pi-package /absolute/path/to/pi-package --mod "$upstream_mod" \
  --display-tools /absolute/path/to/display/usr --output-dir /new/absolute/receipt
```

On 2026-12-12, the private Herdr app 0.1.21 and core 0.1.23 passed Send,
Stop, and a fresh Send as a continuation. Each action required a separate
operator approval and delivery click. Stop disconnected the selected stream
and drained the gateway. The continuation used a new execution with the same
native Pi UUID and terminal PID, and returned the expected scripted reply.
The OpenCode 2.5.1 panel control also passed Send and Stop. The fixture saves
`panel-receipts.json`, `verification.json`, and private screenshots. This was
a CPU replay with software rendering, a private display, loopback-only
networking, and no accelerator nodes.

### Managed Gufo hardware test

The private panel can use the installed Q4/MTP 128K single-slot Gufo
service under an exclusive HOS experiment lease. Only the exact approved
benchmark prompt reaches Gufo. The private fixture answers OpenCode's
ancillary title request locally. It supplies a documentation prompt to the
private launch role to keep the workload focused on streaming, with the
shipped tool permissions and network sandbox intact.

```bash
hos experiment --exclusive -- python3 -B tests/fixtures/private_hos_managed_chat_panel.py \
  --live-q4 --herdr-app /absolute/path/to/herdr-app --hc /absolute/path/to/hc \
  --opencode "$opencode_binary" --mod "$upstream_mod" \
  --display-tools /absolute/path/to/display/usr --output-dir /new/absolute/receipt
```

The test correlates partial output and the native panel's approved Stop
with the live Gufo slot. It requires the same terminal, OpenCode session,
execution, and Gufo service instance, followed by an empty slot and queue.
The host monitor enforces the memory floor and releases the service after
the test. A successful run saves `hardware-receipt.json` in the output
directory.

On 2026-12-12, the private Herdr app 0.1.21, Herdr core 0.1.23 and
OpenCode 2.5.1 completed the approved Send and Stop sequence twice through
Gufo 0.41.0. Gufo recorded 162 and 211 generated tokens before disconnect
and cancellation. Minimum host available memory was 74.24 and 75.36 GiB
against the 16 GiB floor. The host service states and external NPU holders
matched before and after each benchmark. This covers the private Q4 GPU route.
Live user panel deployment remains open.

### Managed Pi and Gufo hardware test

Use the private Pi panel command above with `--live-q4` and run it under
`hos experiment --exclusive`. The relay allows one exact primary prompt and
one explicit continuation on the same Pi UUID after the original stream
disconnects. The OpenCode and FastFlowLM fixture commands retain their existing
routes.

On 2026-12-12, Pi 1.10.0 in the private Herdr app 0.1.21 and core 0.1.23
passed approved Send, exact Stop, and a separately approved continuation on
physical Gufo 0.41.0 Q4/MTP at 128K with one slot. Both replies matched their
expected markers. The primary stream disconnected 2.524 seconds after first
visible output. The continuation reached the relay 5.599 seconds after
disconnect, following a native idle slot sample. It used the original Pi UUID,
terminal PID, and Gufo invocation with a separate execution. Minimum available
memory was 76.077 GiB against the 16 GiB floor. The slot and queue drained,
the private runtime was removed, and the fixture unloaded its owned Gufo
invocation. The operator's Herdr layout was outside the private trial.


### Exact installed Pi panel with physical Q4

Use `--live-installed-pi-q4` with `--installed-lib` and
`--installed-mod` to combine the installed-file and physical Pi checks
under `hos experiment --exclusive`. The fixture validates the installed
mod against the pinned source builder and compares 11 runtime files.
On December 14 the native window approved Send, Stop and continuation on
one Pi 1.10.0 UUID and one Gufo Q4/MTP 128K slot. Both markers matched.
The native slot was processing before Stop and idle before continuation.
The owned GPU and private runtime released. Minimum available RAM was
75.65 GiB against a 16 GiB floor. This exercised a private focused window.
The hardware receipt SHA-256 is
`87d59538b0d33bab8c15d9934b3dcdbc17d416b225130fb42cc3dec34f6168b4`.

### Managed FastFlowLM hardware test

Run the same private panel against the installed physical NPU under an
exclusive HOS experiment reservation. The fixture pins the light profile,
`qwen3.5:4b`, and forwards only the approved primary draft request to
FastFlowLM. The auxiliary OpenCode title is generated locally by the fixture.

```bash
hos experiment --exclusive -- python3 -B tests/fixtures/private_hos_managed_chat_panel.py \
  --live-npu --herdr-app /absolute/path/to/herdr-app --hc /absolute/path/to/hc \
  --opencode "$opencode_binary" --mod "$upstream_mod" \
  --display-tools /absolute/path/to/display/usr --output-dir /new/absolute/receipt
```

On 2026-12-12, the approved native Stop closed the selected stream in the
same Herdr terminal, OpenCode session and execution. Stream disconnect
followed Stop delivery by 0.378 seconds. The owned FastFlowLM invocation
recorded 129 attributed XDNA command completions during the partial stream.
Its counters stayed stable from one to five seconds after disconnect. The
minimum available host memory was 93.93 GiB against a 16 GiB floor. The
owned backend unloaded, its selector was restored, and the experiment
released its leases. The hardware receipt and time-stamped activity samples
are saved in the selected output directory.
