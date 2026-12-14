# Supervisor failover (controller: `scripts/hos-supervisor`)

State: SQLite at `~/.local/state/hos/supervisor/supervisor.db` (0700 dir, 0600 file). One **logical** supervisor per
project (`HOS_SUPERVISOR_PROJECT`, default `default`) with `holder` (claude, codex, local-qwen4 ...), a monotonically
increasing `generation`. Ownership can be active, pending handback or pending activation. Reports are durable rows keyed by
`(project, id)`; every mutation is `BEGIN IMMEDIATE` + a journal row.

| Command | Effect |
|---|---|
| `init --holder H` | create owner (generation 1) |
| `report --worker W --text T [--id ID | --producer P]` | durable report, available without an owner row |
| `inbox [--unacked]`, `ack ID --holder H --generation G` | acks are fenced and idempotent |
| `transfer --to H [--from H0] [--abort-handback]` | generation += 1; refused while a handback is pending unless `--abort-handback` (journals the cancelled target) |
| `handback --to H` / `claim --holder H` | old holder is fenced immediately; only the target may claim (generation += 1) |
| `check --holder H --generation G` | exit 0 only for the active holder at that generation, else exit 3 `FENCED:` |
| `signal --source S --kind K [--dedupe KEY] [--detail JSON]` | record a quota/API signal of kind `quota_exhausted`, `quota_recovered`, or `api_error` |
| `signals [--source S] [--tail N]` | list the project's signals, newest last |
| `quota-status --source S [--max-age SECONDS]` | deterministic quota state from the signal log (default max age 21600 s) |
| `activation-plan` / `activation-reserve` | choose a qualified lane for a current quota exhaustion and reserve a new generation once |
| `activation-status` / `activation-finalize` | inspect the latest or a named reservation and apply a trusted launch observation |

## Fencing in the HOS MCP server
Set `HOS_SUPERVISOR_ID` and an explicitly named non-default
`HOS_SUPERVISOR_PROJECT` to select the project-scoped MCP tools. Scoped
`hos_spawn`, `hos_send` and `hos_cancel` require the current holder and one
committed reservation for the approved native action. `hos_ack` checks the
current holder and generation before recording an acknowledgment. A missing
owner row or unreadable store fences consequential calls. The holder adopts
the current generation at startup and calls `hos_claim` after handback.

## What cannot be fenced (explicit)

- Raw `hc run/send/kill/attach` from a terminal or shell tool and operator
  commands such as `hos steer` and `hos cancel` operate outside the managed
  action ledger. A local fallback supervisor's permissions deny raw `hc`
  mutation outside HOS tools.
- Legacy default-project MCP checks the generation before dispatch but does
  not reserve the action. A call that already passed the check can reach
  Herdr after transfer. Subsequent checks fence the retired generation.
  Without `HOS_SUPERVISOR_ID`, the legacy MCP tools are unmanaged.

### Interactive OpenCode operator actions

On Linux, an interactive OpenCode assignment started inside Herdr records its original
local core, terminal birth and process identity. `hos steer` verifies that the worker
still belongs to that terminal and counts the steer after Herdr returns a submission
turn. `hos cancel` verifies the terminal's final record and original process exit
before marking the assignment cancelled. Run these commands against the same
local core. Use the original pane for assignments that lack a verified terminal pin.

A private Herdr 0.1.23 replay used an inert foreground worker. A second core reused
its terminal ID. Steer and cancel against that core both refused the operation and
preserved the unrelated terminal and assignment. Against the original core, one
steer reached the worker and cancel verified its exit. No model requests ran.
These operator commands have terminal identity checks. Supervisor generations
and durable delivery reconciliation apply through the managed action ledger.

## Durable report retries

Trusted native publishers can pass `--native-provenance` to `scripts/hos-supervisor
report` along with the approved `--spawn`, `--reference`, `--holder`,
`--generation`, and explicit `--id`. The report and its applied native spawn
binding commit together. An approved retry must match that binding and the
original report. Read the bound action, terminal, owner generation and report
digest with `scripts/hos-supervisor --project team-hos native-report-source REPORT_ID`.
That command returns metadata without the report body. Older report IDs keep
their existing behavior and cannot be republished as native provenance.

`hos report` requires a confirmed durable receipt before sending to the
parent terminal for a named project. The default project uses best-effort
storage. The default durable ID uses the project, the Herdr terminal ID
when available, and the message text. A retry resolves to the same ID even
when the first attempt could only use the terminal ID as the worker name.
Direct `hos-supervisor report` calls use the worker name by default and accept a stable producer
identity through `--producer`.

Use `hos report --id ID "message"` to record distinct events with identical text. Reuse that ID
and text to retry one event. Reusing the ID with different text returns a conflict. Durable
retries preserve the original worker name, generation, and acknowledgement. Earlier reports
keep their existing IDs. A retry can resend the parent-terminal notification because `hc send`
has no idempotency key.

A private native Herdr 0.1.23 replay forced the report transaction to roll
back at the journal write. The ordinary worker command reported failure
with zero attempted parent notifications. After removing the private
fault, retrying the same ID wrote one durable row and journal event and
sent one notification. The separate lost-notification-reply replay kept
one durable record and one acknowledgment across generation transfer.
Both replays used zero model requests. Write-failure receipt SHA-256
`f5fcb758ccc986af720846240c25745689692ccfb1d4ee137d414c8c9ff28a58`.

A private Herdr 0.1.23 replay verified this boundary with the normal
`hos report` command. The generation-1 report was already in SQLite when
the parent received the first Send. The test discarded the successful
reply and transferred ownership. The same worker retried the report ID
and the parent received one repeat notification. The retired holder's
acknowledgment was refused. The successor's acknowledgment and retry
left one report event and one acknowledgment event.

```bash
python3 -B tests/fixtures/private_hos_report_notification_loss.py --hc /absolute/path/to/hc
```

## Quota detection (F3)

Native quota-exhaustion detection via a durable **signal log** in the controller and thin **hook
adapters** — no terminal-screen parsing. A signal is a row `(project, ts, source, kind, dedupe_key,
detail)` where `source` names the producer (`claude`, `codex`, …) and `kind` is one of
`quota_exhausted`, `quota_recovered`, `api_error`. Every insert runs in `BEGIN IMMEDIATE` and journals
a row. Recovery and API error repeats dedupe by project, source, kind, and key.

Exhaustion repeats dedupe by project, source, latest recovery ID, and the producer's original key.
The first recovery opens a new epoch, which allows the same natural key to record another exhaustion.
The signal history preserves legacy rows and the historical `KEY#eN` display format. New exhaustion
rows expose `natural_key` and `recovery_id` so clients can distinguish a producer's literal suffix
from an epoch suffix. Recovery CAS still checks the current unexpired exhaustion ID.

`quota-status` is a **pure deterministic function** of the signals for one source: consider only
`quota_exhausted`/`quota_recovered` newer than `now - max_age` (default 21600 s), take the newest
(ties on `ts` broken by `id`), and report `exhausted` if it is a `quota_exhausted`, `ok` if a
`quota_recovered`, else `unknown`. `api_error` never changes the quota status. Output is
`{"source", "status", "signal_id", "since"}`.

### Claude Code hooks

Start a supervisor session with the bundled opt-in settings overlay. Use the
project's active Claude holder and generation at launch. Select the corresponding
Claude account before starting the session and expose `hos-quota-hook` on PATH.

```sh
HOS_SUPERVISOR_PROJECT=project-name HOS_SUPERVISOR_ID=claude:owner HOS_SUPERVISOR_GEN=1 \
  claude --settings /absolute/path/to/claude/quota-hooks.json
```

The overlay passes `--pinned` for both hooks. A missing, incomplete or invalid
pin produces a short diagnostic and no quota write. The session keeps its
original holder and generation through takeover. The ledger refuses new
exhaustion from a retired holder outside the verified handback flow. During
that flow, a new failure from the native session selected for the exact local
activation replaces its currently matched recovery. The same pinned session
can then recover the new episode. If an approved abort advanced the local
generation, recovery requires the audited rebind of the original local
launch. Account authentication remains the Claude client's responsibility.

The bundled overlay passed this private interactive fixture with Claude Code
2.1.345 and a scripted loopback provider.

```bash
python3 -B tests/fixtures/private_claude_handover.py \
  --claude /absolute/path/to/claude --quota-transition
```

A scripted HTTP 429 emitted the native `StopFailure` rate-limit event. The
next successful turn emitted `Stop` in the same pinned session and cleared
the exact recorded exhaustion. A separate headless `-p` check with the same
class of scripted error exited without emitting `StopFailure`. This receipt
qualifies the interactive launch path.

The overlay observes the native [Claude Code hook events](https://code.claude.com/docs/en/hooks).
`StopFailure` records quota exhaustion for the documented rate-limit and billing errors, and
records other recognized failure types as API errors. HOS discards provider error bodies and
assistant text. Claude's `quota_auto_resume_fired`, `quota_auto_resume_stale` and
`quota_auto_resume_disabled` notifications describe the end of an auto-continue wait.
They leave the quota state unchanged while HOS awaits evidence from a turn.

A successful main-agent `Stop` can recover the current Claude exhaustion only when it has a
nonempty final response, has `stop_hook_active: false`, and comes from the same session.
Session start, interruption, a different session and incomplete events provide no recovery proof.
The hooks use a short synchronous timeout to preserve event ordering.

### Codex app-server feed

Run the listener under the same logical project key as the Codex supervisor. It uses
`codex app-server proxy` to upgrade the existing trusted local [Codex app-server](https://learn.chatgpt.com/docs/app-server)
control socket to WebSocket. It reads an initial account snapshot and consumes any
`account/rateLimits/updated` notifications delivered to that connection. It
creates no daemon, account login, thread or agent turn. It exits with a diagnostic when the
socket disconnects, so the owner can reconcile the feed.

```sh
HOS_SUPERVISOR_PROJECT=project-name hos-quota-hook codex --watch
```

The watcher pins the project's active Codex holder and generation at startup.
Start a new watcher on the intended account when cloud ownership changes. An
existing watcher can still reconcile its original exhaustion during takeover.
A watcher started before project initialization records diagnostic quota state
only and loses write access when an owner appears. Automation can also pass
the exact `HOS_SUPERVISOR_ID` and `HOS_SUPERVISOR_GEN` to pin the watcher
explicitly. HOS checks ownership when committing signals. The caller must
select the control socket for the intended account and workspace.

In Codex 0.177.3, the updates emitted during a turn reach connections attached to that thread.
The standalone watcher does not attach to threads. An account read also needs an authenticated
Codex account to return account quota windows. Custom provider usage endpoints return monthly
spend in a separate bucket. See the [private Codex replay](bench/CODEX_QUOTA_TRANSITION.md).

A client that already owns the app-server transport can route its native quota notifications
and correlated `account/rateLimits/read` responses into `hos-quota-hook codex --stream` as JSONL.
For a one-shot check, `hos-quota-hook codex < snapshot.json` still accepts the result, its
JSON-RPC response, or a bare snapshot. Match response IDs to the read request before forwarding
methodless results. Use one ordered feed for the intended account and project.

HOS only uses the canonical `codex` bucket. A recognized native reached classification or an
observed window at 100% establishes exhaustion. The signature in its dedupe key captures window
evidence and lets changed exhaustion evidence reach the journal even when reset times match.
Recovery needs an explicit clear classification, both window fields (each a valid observation
or explicit null), and at least one observed healthy window. Previously observed windows must remain present with
consistent duration and a reset time that does not move backwards. Malformed, sparse or
unrelated snapshots leave the quota state alone.

On the watcher, rolling notifications can report exhaustion or suggest a recovery check for an
active episode. A recovery check sends one correlated `account/rateLimits/read` at a time, with
a five-second deadline and up to two reads per exhaustion signal on the connection. A newer
notification can supersede an outstanding read. A failed recovery write emits a redacted
diagnostic. If another notification repeats that window, the watcher can use its remaining
read to verify recovery again. Recovery requires a complete
response that covers the episode's windows, honors the reset times reported by the notifications,
and explicitly sets `ordinaryUsageAllowed: true`. The store compares the exhaustion ID again
when writing recovery. [Codex 0.177.3 account protocol](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/account.rs)

### Codex account attribution check

For a qualification run, provide the existing trusted local socket and an
independently verified owner-only JSON file containing `userId` and
`workspaceAccountId`. The probe uses the native Codex 0.177.3 WebSocket
upgrade over a same-user Unix socket. It requests cached session metadata
and prints only its match status. [Pinned account session schema](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/account.rs)

Pass the resolved direct socket path from the trusted app-server. The
default socket entry can be a symlink. The probe checks the direct socket
owner and the connected peer's UID before upgrading.

```sh
python3 -B tests/fixtures/codex_account_binding.py \
  --socket /absolute/trusted.sock --expected-scope-file /private/expected-scope.json
```

Add `--check-quota` to request one authenticated quota snapshot. The probe
requires a matching quota workspace and the same active login immediately
before and after the read. It leaves HOS state untouched. This verifies
account attribution at the time of the check. Natural quota transitions and
ownership changes still require their own evidence. A private native Codex
0.177.3 check reached the account lookup without credentials and returned
only `account_unavailable`.

### Scoped native Codex watcher

Start the opt-in watcher on the existing trusted Codex 0.177.3 app-server
socket. Use the same independently verified owner-only scope file as the
account attribution probe. Pass the resolved direct socket path and the
explicit project. Pin the original Codex holder and generation if starting
during its still-active, account-scoped local takeover.

```sh
HOS_SUPERVISOR_PROJECT=project-name hos-quota-hook codex --watch-account \
  --socket /absolute/trusted.sock --expected-scope-file /private/expected-scope.json
```

The watcher brackets the account quota read with cached session metadata
checks. It requires the expected account and workspace, the same active
login, fresh canonical Codex windows, and explicit backend permission to
confirm recovery. It stops on account change and permits recovery for a
retired pin only during its exact still-active local takeover. The ledger
stores a digest of the scope and verifies authority again before committing
recovery. The process waits 60 seconds between reads, with a five-second
cycle deadline. Codex 0.177.3 can send `workspaceRoutingReady` when initial
routing discovery completes. If it arrives during the account/quota/account
bracket, the watcher discards that observation and repeats the whole
bracket on the same socket within the original deadline. A third
readiness notice on one connection stops the watcher. Login or workspace
changes still reject the observation. [Pinned Codex account protocol](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-protocol/src/protocol/v2/account.rs#L3343-L3366)

Run one feed for the intended project and account. This mode uses no
daemon startup, thread attachment, or agent turns. Use reviewed approval
for handback.

A private authenticated Codex 0.177.3 socket produced the readiness
notice during a synthetic generation-2 local takeover. The reviewed
watcher recorded one authenticated recovery linked to that exact
private exhaustion. The local holder remained active until an explicit
handback stage and claim advanced the original Codex holder to
generation 3. The login file stayed unchanged. The run made zero model
turns and wrote no production ledger rows. The watcher SHA-256 was
`1e39767d8362c8589918509662587e732e935dfd4d768727264d2afd1d65fa61`.
The receipt SHA-256 was
`38c8cbc4baf554462f10f1483f7963b421055bca3b511f52aa77dae68e56e375`.
The [linked authenticated continuation](#linked-authenticated-codex-handback)
also verified recovery and explicit native resume in one private ledger.
Natural provider transitions remain open.

### Watch for verified exhaustion

The explicit watch command requires the effective auto-failover policy, the
current cloud holder and generation, and the approved full HEAD of a linked
worktree on the current native core. Start it alongside the relevant native
quota hook or scoped Codex account watcher.

```bash
HOS_SUPERVISOR_POLICY=auto-failover hos-activate --project project-name watch \
  --source codex --cloud-holder codex:main --generation 7 \
  --local-holder local-supervisor --worktree /absolute/approved-linked-checkout \
  --revision "$approved_git_head" --watch-timeout 300
```

The watch requires matching pinned native Claude hook evidence or scoped
Codex account evidence. It leaves the cloud owner active while the lane is
busy or the evidence is unavailable. Reservation binds the verified episode
and newest observation, and readiness rechecks that evidence. The command
uses the same one-attempt ledger as explicit launch. It stops on ownership
change or a terminal attempt outcome. A pending attempt with uncertain
native effects requires reconciliation. Watched supervisors start with
read-only authority and no inherited worker delegation. Handback and cloud
resume use their separate approved operations. The private native fixture
verified this path using a simulated scoped Codex observation. Authenticated
provider activation still requires a live qualification.

### Signal writes and recovery guard

`hos-supervisor signal --expect-exhausted ID` records a recovery only if that exhaustion remains the
latest current quota signal for the same project and source. It performs the check in the signal
transaction. A stale attempt returns `{"stale":true}` and leaves the journal untouched. Operator
signals and the default `quota-status` output remain available. Use `quota-status --include-signal`
when the current record's evidence is needed. A pinned feed can use
`quota-status --include-signal --for-recovery` to look up an older exhaustion
covered by its still-active local takeover. The original source and cloud
owner, the active local owner and generation, and the latest observation
must match. The signal transaction repeats that check before accepting
fresh recovery. The six-hour exhaustion limit still applies to new
activations, and stale recovery still cannot authorize handback.

For an activation started from pinned evidence, managed handback also checks
that the exhausted signal linked to the recovery carries the original
activation's holder and generation pin.

One-shot and stream adapters produce no stdout and exit zero. A failed store operation emits a
short stderr diagnostic with the operation and exit status or timeout. Each store call has a
one-second timeout. HOS omits provider payloads, paths and child error output from diagnostics.
Malformed inputs are ignored. Adapter evidence does not transfer ownership on its own.

The installed Codex schema and Claude flag have been checked. The fixtures cover native message
shapes, proxy sequencing and stale recovery. Authenticated account quota transitions and
behavior during an interactive Claude quota wait still require live qualification.

## Staged local activation (F4)

Use the same explicit logical project for the cloud supervisor, hook adapters and activator.
The cloud holder is named for its quota source (`codex` or `claude`, optionally with a `:label`).
Reservation and ready finalization require an effective supervisor policy that permits quota activation.
The legacy `HOS_SUPERVISOR_AUTO_FAILOVER=1` opt-in still selects `auto-failover` when an explicit mode is unset.
See [supervision policies](SUPERVISION.md). The current owner generation
must match the generation passed to the planner. Reports from the same source that arrive less
than six hours apart and have no intervening recovery count as one exhaustion episode.

The following controller commands describe legacy attempts reserved directly
through the controller. The installed native launcher uses the managed path
described below.

1. Call `activation-plan` with `--source`, `--cloud-holder`, `--generation`, `--local-holder` and
   `--lanes`. The lanes parameter is a JSON object keyed by `gpu` and/or `npu`. Each includes
   `state` (`ready`, `busy`, `blocked` or `unavailable`), a named `profile` and a boolean
   `qualified`. HOS prefers qualified GPU Q8, then a qualified NPU profile. If neither is ready
   it returns `queued`, with ownership intact.
2. Send the same arguments and the returned `--signal-id` to `activation-reserve`. Only the caller
   receiving `reserved` may launch the candidate. A reservation atomically fences both holders and
   returns the new generation and a stable `launch_name`. A process that finds an existing
   reservation must inspect its status and reconcile the launch before taking further action.
3. The trusted launcher must recheck the selected profile and lane through ordinary HOS admission.
   The candidate needs the reserved name and pinned `HOS_SUPERVISOR_PROJECT`, `HOS_SUPERVISOR_ID`
   and `HOS_SUPERVISOR_GEN`. The launcher verifies the native terminal, its initial readiness and
   the reservation identity before reporting an outcome.
4. Pass `activation-finalize --receipt` a JSON object with the reserved `id`, `project`,
   `generation`, `local_holder`, `backend`, `profile`, plus `outcome` and `terminal`. A `ready`
   receipt includes the verified terminal ID and grants ownership if the original episode
   persists. An `absent` receipt has a null terminal and restores the cloud holder at a newer
   generation. Its MCP session must call `hos_claim` to adopt that generation. Use `absent`
   only after confirming that the named candidate and its resources are absent. An `unknown`
   outcome, or changed quota evidence at readiness, leaves both holders fenced. Reconcile
   under the same reservation after checking the candidate's actual state.

`activation-status` returns the latest attempt, or the specified `--attempt`, within the project.
`owner` reports current ownership. The controller persists observations from trusted local
callers. Use the installed `hos-activate` command for native launch and reconciliation.

### Launch and reconcile a native supervisor

Set `HOS_FAILOVER_GPU_QUALIFIED=1` in the HOS host configuration after qualifying the active Q8
profile. Set `HOS_FAILOVER_NPU_PROFILE` to a qualified NPU profile to enable that fallback. Both
lanes start unqualified. The launcher checks the candidate's HOS worktree, memory budget,
accelerator lease, experiment reservation and agent slot before reservation and again at launch.
Busy lanes stay queued. The launcher waits for a cold lane to avoid adopting an unverified
warm model.

```bash
HOS_SUPERVISOR_AUTO_FAILOVER=1 hos-activate --project my-project launch \
  --source codex --cloud-holder codex:main --generation 7 \
  --local-holder local-supervisor --worktree /path/to/linked-worktree
```

The controller fences both holders while a launch is pending. The launcher requires a local
Herdr terminal with the reserved name, full attempt label, command, and worktree. It checks the
assignment identity and live child PID and confirms that the terminal process holds the HOS agent
slot. Herdr must report native OpenCode readiness. A returned terminal address or a HOS idle
status alone leaves ownership pending.

The managed launcher records the exact intent before reservation. The
controller permits one dispatch from that reservation. The launcher verifies
the native core, current inventory, and any parent on the authenticated
connection used to submit the launch. Finalization uses independent native
readback and the same intent and grant. Before a grant, a verified empty
inventory allows rollback. After a grant, an empty inventory leaves the
attempt pending for reconciliation.

SQLite keeps the pending owner fenced across a code rollback. A controller
from before the grant protocol can record an unknown observation. Moving
ownership still requires reconciliation through the managed launcher and
controller.

Private native verification used Herdr 0.1.23 and OpenCode 2.5.1. The
prepared-launch fixture recorded one durable grant before the terminal
existed and then verified ready readback. A project-scoped child retained
its native PID after its exact parent exited. The core-loss replay
preserved one candidate and both reports, then rolled back to generation 3
on the candidate's verified exit. A separate cancellation replay settled
both its launch and cancellation records with one native kill and zero
model requests. The prepared-launch continuation used scripted inference.

If launch returns `needs_reconciliation`, use the same project and attempt ID to inspect it again.
The launcher checks the recorded Herdr server instance and candidate identity. It never issues a
second launch for that attempt. Add `--cancel` to stop only the verified candidate terminal and
roll back after Herdr reports it finished and its slot and worktree are free. The cloud holder
then uses the new generation.

Cancellation verifies the recorded core, terminal, process and launch intent
on the authenticated local Herdr connection used for delivery. The
controller transaction reserves the exact pending attempt and owner before
delivery. The fresh grant authorizes one terminal cancellation on that
connection after rechecking the native process. Direct ready and absent
finalization are fenced while the cancellation is reserved.

On a lost grant or cancellation reply, reconcile the same attempt. An
existing reservation allows observation. The launcher waits for the exact
native exit and free resources, then settles the reservation and rolls back
ownership in the same transaction. A submitted cancellation with an empty
inventory stays pending. Settling a terminal holder loss requires independent
exit proof for the exact enrolled Linux scope.

A private Herdr 0.1.23 and OpenCode 2.5.1 replay held the original
activation pending at its ready observation. The ordinary cancellation
command committed one grant. Direct ready and absent finalizers were
refused before the native kill. The exact terminal finished, its PID
and leases cleared, and generation 3 restored the original scripted
holder. Replay sent zero Herdr requests. This project-scoped test used
zero model requests. The receipt SHA-256 is
`b1f301d3042a7908d24fbede52bd0ac69622f0b7f1eea609825b7931aa0e686e`.

```bash
HOS_SUPERVISOR_AUTO_FAILOVER=1 hos-activate --project my-project reconcile \
  --attempt "$attempt_id"
```

For a finished terminal launched with `--linux-scope`, use `reconcile --attempt
"$attempt_id" --cancel-scope` to explicitly force-stop any descendants in that
attempt's verified Linux scope. The launcher opens the original cgroup before
sending SIGKILL and records recursive population zero before rolling back. When
systemd immediately unloads the scope after the kernel accepts the kill, the
launcher instead requires proof that the pinned kernel directory was unlinked
and its original path is absent. It holds the worktree and lane leases through
rollback. Before writing to the anchored scope, the launcher uses the same
exact cancellation reservation. An explicit `--cancel-scope` can reassert
cleanup on that same verified cgroup. A missing, replaced or unverified
scope stays pending unless the exact exit was already recorded. Plain `--cancel` retains
terminal-only cancellation.

A lost launch response followed by an empty inventory leaves both holders fenced because Herdr
may still fulfill the request. Inspect the same Herdr server and preserve its terminal history
until reconciliation finishes. CPU fixtures cover launch, retry, and rollback. Validate the
live Herdr connection and installed HOS runtime before enabling failover.

The managed launcher saves the planned attempt and native launch identity before asking the
controller to reserve it. If the reservation commits and its reply is lost, a repeated launch
leaves the existing attempt in place. Use `activation-status` to find the attempt and
`reconcile` to verify its original Herdr core and candidate. A matching prepared intent and
confirmed absence allow rollback to a fresh generation without a native launch. An unavailable
intent cannot establish absence and requires independent verification before manual reconciliation.

### Isolated OpenCode startup check

The probe runs the installed binaries inside Bubblewrap with private loopback, scratch
HOME/XDG paths, a new Herdr socket and a minimal device filesystem. The loopback provider
returns static SSE. Use the actual OpenCode binary path in place of any HOS wrapper.

```bash
python3 tests/fixtures/native_opencode_readiness.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

In the tested `hc 0.1.23` and `OpenCode v2.5.1` installation, the live terminal first
showed `reported: false` and a null status. It then reported `app: opencode` and
`state: idle` with zero provider POSTs. A single `hc send --if idle` returned a receipt
with `started: true`, `status: idle` and `turn: 0`. The provider received the exact
synthetic input once on the primary model and one auxiliary small-model request.
The primary reply appeared in the terminal.

This qualifies the installed binaries' native startup marker and interactive dispatch in
the fixture. HOS checks that marker alongside assignment identity and lane ownership
before granting activation. A missing marker leaves the reservation fenced.

### Private managed activation check

The composition fixture runs `hos-activate`, the SQLite controller and the actual
`hos agent` role in the same kind of disposable Herdr/OpenCode namespace. A static
gateway occupies the private loopback endpoint. The fixture supplies simulated available
memory and a qualified profile in scratch state. It uses real HOS admission flocks.

```bash
python3 tests/fixtures/private_hos_activation.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

In the recorded run, a synthetic cloud exhaustion activated the local supervisor at
generation 2. Herdr reported native OpenCode idle with the reserved activation label,
and HOS verified the terminal process held the agent slot. The controller accepted the
local holder's check and fenced the original cloud generation. The private gateway received
zero POST requests. This checks the managed ownership transition with a synthetic lane.
The installed production service and hardware qualification remain separate.

Run the private recovery fixture to exercise a scoped cancellation across an adapter crash.

```bash
python3 tests/fixtures/private_hos_recovery.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

The fixture starts a disposable terminal and records its native identity in the spawn ledger.
It uses the actual Herdr cancellation call, then kills the MCP adapter before it can record
the result. The restart reads the existing reservation, ownership transfer stays blocked, and
the operator resolves the action using the verified terminal exit. A fresh adapter returns
the durable receipt, and the next generation fences the retired supervisor. The fixture
checks that Herdr received one kill request, that the supervisor survived, and that the
private gateway received zero inference requests.

Add `--crash-before-delivery` to kill the adapter before forwarding the
native cancellation. The original core keeps the exact worker live through
adapter restart. Reserved and uncertain receipts block transfer. After
explicit absent reconciliation, replay of the old approval forwards zero
cancels. Fresh exact approval then cancels that worker once, and both
receipts replay without another cancellation. Both fixture modes use
Herdr 0.1.23 and OpenCode 2.5.1 with zero inference requests.

## Approved cloud handback (F6)

Release the operator-approved handback path. The native Codex launcher resumed
the original authenticated thread and acknowledged its pending report. A
second run acknowledged a real worker report after that worker finished. Both
used synthetic quota and takeover events in a private ledger. Keep automatic
resume disabled for daily operation. Natural provider transitions and
authenticated continuation with a still-running worker on the installed shared
gateway remain unqualified.
See [the linked authenticated runs](#linked-authenticated-codex-handback).

Use the approved checkpoint to carry active assignments, native session IDs and pending decisions
back to the cloud. The local holder saves it at its current generation with `handover-save`.
Set `HOS_HANDOVER_ARTIFACT_ROOT` to the approved plan and evidence root for checkpoint verification.
Use the same root in the resumed supervisor's MCP environment. Review the saved sequence through
`handover-context` before staging. Inspect the original cloud
source with `quota-status --include-signal`. Its latest quota signal must be a fresh recovery
recorded through `--expect-exhausted` after the local activation. This binds recovery to the
original project's cloud quota feed and a specific exhausted observation.

For verified Claude quota, submit recovery from the same native session as
the linked exhaustion. Staging and claiming recheck the session against the
verified observation selected at activation, including when an earlier
Claude session recorded the first exhaustion in that episode. A CPU
regression refused wrong-session and malformed recovery at the ledger and
refused a stored wrong-session recovery at stage and claim.

When the cloud generation already has a verified Claude session
enrollment, its native quota evidence must come from that enrolled
session. The controller checks this binding before accepting pinned
signals, authorizing verified activation and applying handback. An
unrelated thread under the same holder cannot supply either half of the
quota transition. Existing flows without enrollment retain the prior
session policy.

In a private Claude 2.1.345 replay, native SessionStart enrolled one
thread. A same-holder event from a different thread left the signal
ledger unchanged. The enrolled thread supplied the scripted quota
failure and recovery. The approved handback reached generation 3 and
preserved the pending report. The replay used six loopback requests.

The private Claude quota handback replay uses interactive Claude Code 2.1.345,
a scripted loopback provider, and a stand-in local terminal receipt. A native
`StopFailure` hook records the scripted 429 and supplies the verified feed for
generation-2 takeover. A successful turn in the same live Claude session
records a linked `Stop` recovery. The controller refuses staging with the
exhaustion signal, keeps the local owner active until staging, and refuses a
local dispatch while handback is pending. The explicit generation-3 claim
preserves the branch-qualified checkpoint and exact pending report. The run
used five loopback requests.

```bash
python3 -B tests/fixtures/private_claude_handover.py --quota-handback \
  --claude /absolute/path/to/claude
```

A second 429 from that exact native Claude session invalidates the previously
staged recovery. The pending handback still needs an approved abort before a
fresh stage. The repeat-exhaustion replay aborts, verifies rebind against the
original stand-in local launch, and ages the private quota episode by three
days. A successful turn in the same Claude session then records a fresh
recovery linked to the second failure. The controller refuses the first
recovery at restage, claims generation 4 using the fresh observation, and
preserves the checkpoint and pending report. The replay used seven scripted
loopback requests. It uses no authenticated provider or local model.

```bash
python3 -B tests/fixtures/private_claude_handover.py --quota-repeat-exhaustion \
  --claude /absolute/path/to/claude
```

For verified Codex quota, the watcher continues to check the original
account during the exact local takeover and staged handback. A newer
matching exhaustion invalidates the selected recovery and leaves ownership
where it is. Use an approved abort before restaging with a fresh linked
recovery. Stage and claim also recheck the earliest verified provider reset
from the recovery observation. The older signal age rule still applies
when a recovery has no verified reset deadline.

A scripted Codex App Server replay rejected an older quota window, recorded
renewed exhaustion, and refused the stale claim. The same account supplied
fresh recovery. An approved abort and restage then claimed generation 4
and preserved the original pending report. Clock controls crossed the
verified reset before the operation and before commit. Both boundaries
refused stage and claim without changing ownership or the journal.

If HOS has already published the original enrollment's transcript, both
resume preflight and the native SessionStart hook verify the exact published
byte prefix. Complete native records can be appended after that prefix.
In a private Codex 0.177.3 replay, rewriting one earlier assistant record
under the same native thread, header, path and inode caused both checks
to refuse access to the saved handback. Restoring the original bytes let
the same thread append and acknowledge the retained report at generation 3.
The provider was a scripted loopback service.

When continuation requires a named Git branch, include its full ref in the checkpoint
as `"branch": "refs/heads/topic"` and pass `--checkout /absolute/worktree` to
`handover-save`. The checkout must match the saved branch and full commit. The
managed local and resumed cloud handover tools check that binding again when
reading the checkpoint. Omit the branch and checkout option for a revision-only
checkpoint, including a detached checkout. Existing checkpoint JSON remains valid.

For a revision-only checkpoint, the resumed cloud tool verifies the native
launch receipt and HEAD again after evidence verification. A Git regression
changed HEAD during that read and confirmed the tool withheld the checkpoint.
A branch alias at the approved HEAD remained valid. Private Codex 0.177.3 and
Claude Code 2.1.345 resumes still consumed their approved checkpoints and
acknowledged their reports with scripted providers.

The private H1 branch replay starts with an unfinished task from Codex 0.177.1 or
Claude Code 2.1.345. The receiver uses Herdr 0.1.23 and OpenCode 2.5.1 to read
the exact session, branch, revision, remaining check, and evidence digest through
`hos_handover`. Both runs refuse a branch alias at the same HEAD and preserve
the checkpoint sequence and prior report acknowledgements. The Claude run
also verifies the metadata-only native transcript capture and refuses it
when the artifact changes. Both providers are scripted in private namespaces.

```bash
python3 -B tests/fixtures/private_hos_h1_branch.py \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode \
  --codex /absolute/path/to/codex
python3 -B tests/fixtures/private_hos_h1_branch.py \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode \
  --claude /absolute/path/to/claude
```

```bash
HOS_SUPERVISOR_AUTO_FAILOVER=1 hos-supervisor --project my-project handback-stage \
  --attempt "$activation_id" --holder local-supervisor --generation 2 \
  --checkpoint-sequence 4 --recovery-signal 12 --pending preserve --approve
```

Staging and the managed action ledger share one transaction. Reconcile any reserved or uncertain
external action before staging. An approval that has no delivery grant stays recorded and
cannot reserve after staging. Both supervisors are fenced while the handback is pending.
The checkpoint preserves session references, and the shared inbox retains durable reports.

```bash
HOS_SUPERVISOR_AUTO_FAILOVER=1 hos-supervisor --project my-project handback-claim \
  --attempt "$activation_id" --holder codex:main --generation 2 \
  --checkpoint-sequence 4 --approve
```

Only the original cloud holder can claim. Claim rechecks the approved checkpoint and recovery
before granting the next generation. The cloud MCP session then uses `hos_claim` to adopt it.
If quota evidence changes or expires, use `handback-abort` with the same attempt, local
generation and checkpoint sequence, the local holder ID, and explicit approval. Abort restores
local ownership at a newer generation. In the original supervisor's project-scoped MCP
session, call `hos_rebind` with the returned `generation`. The deployment must permit this tool
for the local session. The adapter checks the live native terminal
against the stored launch core, address, checkout and command. The controller checks the current
owner and every intervening approved abort in one transaction, then writes a rebind audit entry.
Earlier action approvals remain tied to their old generations. Save an updated checkpoint
before staging again.

After the audited rebind, the scoped Codex quota watcher can refresh an expired recovery
receipt for the original account and exhaustion event. The watcher reads the verified
account again and binds the new receipt to the exact expired receipt it observed. Restaging
uses the new recovery receipt and updated checkpoint. Staging and claim each still require
explicit approval.

The existing manual commands still support legacy handbacks. Once managed handback is staged,
the approved claim or abort closes it. This workflow requires explicit operator approval and
does not start or resume a cloud agent.

### Private handback check

```bash
python3 tests/fixtures/private_hos_handback.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

The fixture starts the installed binaries in a private namespace, activates a supervisor
on a synthetic lane, verifies a checkpoint against its Git revision and saved artifacts,
and records synthetic recovery linked to the original exhaustion. Staging fences both
holders. Only the original cloud identity can claim the next generation with approval.
Its MCP adapter adopts that generation, reads the verified checkpoint and preserves the
local holder's report acknowledgment while acknowledging the remaining report.

The original OpenCode terminal stays live, and its generation and prior action approval
stay fenced. The gateway records zero inference requests. This verifies the controller
and native terminal behavior with a synthetic cloud identity. Live cloud authentication,
automatic session resume and a second exhaustion episode remain separate checks.

```bash
python3 -B tests/fixtures/private_claude_handover.py \
  --claude /absolute/path/to/claude --handback-resume
```

The private Claude check uses the native 2.1.345 CLI and a scripted loopback provider.
It resumes the original session explicitly after an approved claim. The resumed turn
reads the verified checkpoint and exact pending report through HOS MCP, acknowledges the
report at generation 3, and appends the visible reply to the original transcript.
The fixture rejects a preclaim acknowledgment, an unapproved claim and an unknown native
session. The approved checkpoint remains intact. Authenticated provider recovery and
automatic launch still need separate qualification.

For a claimed quota handback, the operator can verify the original enrolled
native session and approved checkout before considering a resume.

```bash
HOS_SUPERVISOR_AUTO_FAILOVER=1 ./scripts/hos-supervisor --project my-project \
  cloud-session-resume-check --approve --attempt "$activation_id" \
  --holder claude:main --source claude --generation 3 --expect-sequence 4
```

Use the generation returned by the claim and the checkpoint sequence approved
at staging. The check derives the native ID from the original cloud enrollment,
matches it against the current checkpoint's active assignment, and verifies the
canonical Git checkout, plan digest and existing transcript path. It returns
session and checkout metadata from a read-only controller check.

Run the installed operator launcher after the claim.

```bash
HOS_SUPERVISOR_AUTO_FAILOVER=1 hos-cloud-resume --project my-project \
  --approve --attempt "$activation_id" --holder claude:main \
  --generation 3 --expect-sequence 4 --artifact-root "$HOS_HANDOVER_ARTIFACT_ROOT"
```

The launcher verifies the approved checkpoint and takes a session lock. It opens
the exact native session in its enrolled checkout using the qualified Claude
Code 2.1.345 CLI and a fresh private launch directory. It supplies inline hook
settings and a strict MCP configuration scoped to that launch. The native hook
matches the session, exact checkout and transcript path before publishing the
nonce-bound attestation. The launcher checks the attestation again when Claude
exits successfully and removes the private launch directory. The default opens
an interactive session. `--prompt` runs one turn and returns native Claude JSON.

Tool discovery can happen before the hook. Every managed call rereads the
private attestation and checks the Git revision. The controller checks the
current owner, generation and approved checkpoint in the same read or write
transaction used by the tool. This scoped mode offers verified handover, inbox
and acknowledgment. Provider authentication and automatic launch remain open.

```bash
python3 -B tests/fixtures/private_claude_handover.py \
  --claude /absolute/path/to/claude --attested-handback-resume
```

The private native test resumes a different existing Claude session in the same
checkout under an independent nonce. The scripted provider turn completes and
all three managed calls return a fence error. An approved resume under a new
nonce writes the matching attestation, reads the verified checkpoint and exact
pending report, and durably acknowledges it under the claimed generation.

Run the same test with `--operator-handback-resume` to exercise the normal
launcher. It also checks that preclaim, stale-attempt and noncanonical-root
requests stop before the provider, and that the approved launch cleans up its
private directory.

For an explicitly approved Codex resume, use a fresh private launch directory
and create a mode-0600 manifest from the Codex preflight metadata. Drop
`original_generation` and add the absolute `state_dir` and a fresh 32-character
hexadecimal `nonce`. `./scripts/hos-cloud-session-hook --resume-manifest PATH
--codex-resume-settings` emits the fixed native resume hook override. Review
that fixed command in Codex and pass the launch manifest through
`HOS_CODEX_RESUME_MANIFEST`. Give the scoped MCP server the same launch path
and nonce plus the approved project, holder, generation and state directory.
The checkpoint and inbox tools advertise read-only behavior. Review and approve
acknowledgment separately as a write.

After the fixed hook is installed and reviewed in the enrolled Codex profile,
the operator can launch the exact claimed thread directly.

```bash
HOS_SUPERVISOR_AUTO_FAILOVER=1 hos-cloud-resume --codex "$(command -v codex)" \
  --project my-project --approve --attempt "$activation_id" --holder codex:main \
  --generation 3 --expect-sequence 4 --artifact-root "$HOS_HANDOVER_ARTIFACT_ROOT"
```

The launcher checks the fixed hook through Codex's native `hooks/list` in the
approved checkout. It requires one trusted on-disk hook and one scoped HOS MCP
server. Use the same `CODEX_HOME` that owns the enrolled thread. Interactive
launch opens `codex resume` on that exact thread. `--prompt` runs one turn via
`codex exec resume --json`. The launcher preserves the profile's approval
policy and per-tool approval. Headless acknowledgment requires the operator's
existing approval configuration to allow that write.

For a separately approved Pi worker, add `--pi-action ID`,
`--pi-worktree PATH`, and `--pi-package PATH` to either native resume command.

Approve the exact Pi payload and target with the managed action ledger first.
The [Pi delegation contract](bench/PI_OPENCODE.md#supervisor-approved-pi-delegation)
defines the payload for a new worker or an exact continuation. The worker
checkout must be a distinct registered linked worktree of the enrolled
repository. The launcher records its full Git HEAD and directory identity
in a private, nonce-bound scope for the selected action.

The opted-in client adds `hos_spawn` to its resume tools. It submits
`harness: "pi"`, the selected action ID, and the worker's full HEAD.
The adapter verifies the native resume attestation, the approved checkpoint,
and the Pi launch scope before requesting the only delivery grant. The
worker uses the configured shared Q4 gateway through its usual registered
Pi path. Client approvals still apply.

The private native Codex replay exercises this path with
`tests/fixtures/private_codex_attested_resume.py --operator-pi` and the
pinned `--codex`, `--hc`, and `--pi-prefix` paths. The resumed client
receives the original spawn receipt on retry, reads the exact durable Pi
report through MCP, and acknowledges it under the claimed generation.
Replaying the acknowledgment preserves one journal entry and the unrelated
pending report. The default launcher omits the
spawn tool, and the wrong thread and wrong action are fenced. The Claude
replay with `--operator-pi-refusal` and `--claude` verifies that the opted-in
client rejects a mismatched action without using the intended approval.
Both replays use scripted providers and a private runtime.

```bash
python3 -B tests/fixtures/private_codex_attested_resume.py \
  --codex /absolute/path/to/codex
```

The private native Claude delegation replay used the original Claude session
and a claimed checkpoint to launch one approved Pi worker. Claude read the
new report through `hos_inbox` and acknowledged it through `hos_ack` under
the claimed generation. The fixture verifies the native terminal, Pi session
and transcript digest, and release of the private gateway and leases.

```bash
python3 -B tests/fixtures/private_claude_handover.py --operator-pi-dispatch \
  --claude /absolute/path/to/claude --hc /absolute/path/to/hc \
  --pi-prefix /absolute/path/to/pinned/pi/package
```

The physical Pi replay kept Claude Code 2.1.345 on a scripted loopback
provider. The original attested Claude session dispatched one registered
Pi 1.10.0 explorer through a private HOS gateway. Gufo Q4/MTP ran at 128K
with one slot and vision disabled. It returned the exact reply in one request,
and Claude read and acknowledged the matching durable report under generation 3.
The checkpoint stayed unchanged. Gufo kept the same invocation, the slot and
queue drained, and both accelerator services were inactive afterward. Available
memory reached a low of 76.909 GiB. The admission floor was 16 GiB. The private stdout receipt has SHA-256
`dc06b2aa0e1eb57f643450981295d382ec08af798bc49ec138702122bf6098be`.
Authenticated Claude provider transitions retain a separate qualification gate.

```bash
hos experiment --exclusive -- python3 -B tests/fixtures/private_claude_handover.py \
  --operator-pi-dispatch --live-q4 --claude /absolute/path/to/claude \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package
```

The ordinary installed-gateway replay passed on HOS `6ee59f4`. The
original attested Claude Code 2.1.345 session used its private scripted
provider, dispatched one approved Pi 1.10.0 worker and acknowledged its
exact report under generation 3. The checkpoint stayed unchanged. The
ordinary Gufo Q4/MTP 128K single-slot lane recognized the exact worker
registration and served one request. The journal retained request `r187`
through idle unload. Available memory stayed at or above 69.874 GiB
against the 16 GiB admission floor. The private core and checkout lease
cleared. Both GPU locks released after the experiment wrapper exited, and
the host configuration and gateway invocation matched their original pins.
Receipt SHA-256 `d3aeb12ab002711891fec1482a46243875b9708de32e679e7c23992b2b1cce37`.

```bash
hos experiment --managed-gateway -- python3 -B docs/bench/gufo-managed-q4-sharing.py \
  --approved-managed-window --pi-claude-dispatch /absolute/path/to/claude \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package
```

The ordinary installed Codex-to-Pi replay passed on HOS `b1a3060`.
Codex 0.177.4 reopened its original thread with a scripted loopback
provider. The approved action launched one native Pi 1.10.0 worker.
Replaying the spawn kept the same Herdr terminal. One registered request
reached the physical Gufo Q4/MTP 128K single-slot lane. Codex acknowledged
the worker's report under generation 3. The checkpoint stayed at
sequence 2 and available memory stayed at or above 71.416 GiB.

The journal retained request `r100` through normal idle unload.
The GPU owner and invocation stayed exact through the turn. The private
core, checkout and GPU lease released, and the experiment wrapper then
released the agent slot. Receipt SHA-256 `38460ecac0e647289c1e2bde1767474e21b3e3c63727dcd030eaf411dda7d79c`.

```bash
hos experiment --managed-gateway -- python3 -B docs/bench/gufo-managed-q4-sharing.py \
  --approved-managed-window --pi-codex-dispatch /absolute/path/to/codex \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package
```

For one separately approved native NPU explorer, add `--npu-action ID`,
`--npu-worktree PATH`, and `--npu-opencode PATH` to the native resume command.
The resume offers one worker route. Choose the NPU flags or the Pi flags.
Use a registered linked checkout and the canonical native OpenCode binary
outside both checkouts. The launcher binds its file identity and the
worker checkout to the private attested launch.

Approve the [native NPU payload](bench/NATIVE_NPU_DELEGATION.md) for the exact
core and worktree before dispatch. The resumed client uses `role: "explorer"`
and `native_report: true` along with the approved action ID and full HEAD.
The worker acquires its own NPU and worktree leases and records its report
through the native scoped client. The resumed supervisor can then read and
acknowledge that report.

Run the private replay with pinned Codex 0.177.3 and OpenCode 2.5.1 to check
worker completion after the supervisor exits. Both providers use scripted
loopback. The first launcher exits with the request held, and the same Herdr
terminal and its leases survive attestation cleanup. The worker commits one
provenance-bound report before the second launch. A new attestation for the
original Codex thread recovers the exact spawn receipt and acknowledges that
report at generation 3 with zero additional worker provider requests. The
checkpoint and a separate pending report are preserved. The worker leases
are released and the private core stops.

```bash
/usr/bin/python3 -B tests/fixtures/private_codex_attested_resume.py --operator-npu-restart \
  --codex "$HOME/.codex/packages/standalone/releases/0.177.3-x86_64-unknown-linux-musl/bin/codex" \
  --hc "$HOME/.local/bin/hc" --opencode "$HOME/.npm-global/bin/opencode"
```

The private Codex 0.177.3 and Claude Code 2.1.345 resumes each used a scripted
loopback supervisor provider under `hos experiment --exclusive`. Each original
session dispatched one approved native OpenCode 2.5.1 explorer from checkpoint 2
and acknowledged its provenance-bound report under generation 3. Each trial
forwarded one physical FastFlowLM light request and executed the returned shell
tool call unchanged. The worker's final response was scripted.

| Resumed client | FastFlowLM request | Attributed XDNA completions | In-request samples | Minimum available RAM |
| --- | ---: | ---: | ---: | ---: |
| Codex 0.177.3 | 3.695 s | 517 | 86 | 102.492 GiB |
| Claude Code 2.1.345 | 3.736 s | 515 | 88 | 102.232 GiB |

Both trials restored the NPU selector and released the managed service and
leases. The Claude verification receipt has SHA-256
`6d40da7ff51ef88dd8b5e0913bf2938847d1b54b56b54f36ba69042281ba9636`.
The ordinary installed Claude-to-NPU replay passed on HOS `9505483`.
Claude Code 2.1.345 reopened its original attested session with a scripted
loopback provider. One approved OpenCode 2.5.1 explorer used FastFlowLM
`qwen3.5:4b` through the installed gateway. It published one
provenance-bound report from its native shell tool and completed its follow-up.
The same Claude session read and acknowledged the report under generation 3
with the checkpoint unchanged.

The gateway recorded four generation requests. Two were the successful
worker steps. The other two were auxiliary requests, including one HTTP 400
followed by a successful retry without reasoning effort. Their exact purpose
was unavailable in gateway metrics. The owned FastFlowLM invocation accounted
for 1,053 XDNA completions in 102 positive in-request intervals. Available
memory stayed at or above 98.692 GiB. Normal idle unload restored the original
NPU selector bytes and mode and released the worker, checkout and accelerator
leases. The installed gateway invocation and checked configuration matched
the original pins.

```bash
hos experiment -- python3 -B tests/fixtures/private_claude_ordinary_npu.py \
  --approved-ordinary-npu-window --claude /absolute/path/to/claude \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode \
  --output /absolute/path/to/fresh-receipt.json
```

The fixture expects its reviewed runtime files to match the installed
release. Receipt SHA-256 `99c048c2047b934db8cdf9e77ccfb6b54495b8b12e59d968d8925f464df8e693`.

The ordinary installed Codex-to-NPU replay passed on HOS `b1a3060`.
Codex 0.177.4 reopened its original thread with a scripted loopback
provider and dispatched one approved OpenCode 2.5.1 explorer through
the stock FastFlowLM Light route. The worker's native tool call and
follow-up succeeded, and Codex acknowledged its provenance-bound report
exactly once under generation 3. The original pending report was
preserved. Four requests reached the NPU gateway, including two
unclassified auxiliary attempts that recovered after one rejection.

The owned FastFlowLM invocation accounted for 956 XDNA completions in
77 positive in-request intervals. Available memory stayed at or above
102.041 GiB. Normal idle unload released the leases and restored the
selector bytes and mode. The receipt SHA-256 is `3d756910ec5b178f9a2762e58cb9dc8e470cdfb8e8c1b8c1d4a01f22ef7d763f`.
Routine local-supervisor NPU routing and authenticated cloud-provider
delegation remain separate qualification gates.

```bash
hos experiment -- python3 -B tests/fixtures/private_claude_ordinary_npu.py \
  --approved-ordinary-npu-window --codex /absolute/path/to/codex \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode \
  --output /absolute/path/to/fresh-receipt.json
```

On 2026-12-14, the reserved worker-survival replay made one physical
FastFlowLM light call. It took 3.752 seconds and recorded 515 attributed XDNA
completions in 88 samples. The private gateway held the validated response
after inference while the first Codex launcher exited. The same OpenCode
worker PID, process start time and checkout lease stayed live across that
boundary. The second launch used a fresh attestation on the original Codex
thread, recovered the exact previously applied spawn, and acknowledged the
worker report once under generation 3. The second launch sent zero additional
worker provider requests. The selector and leases were restored. Minimum
available memory was 98.91 GiB. The supervisor provider was scripted.

```bash
hos experiment --exclusive -- /usr/bin/python3 -B tests/fixtures/private_codex_resume_physical_npu.py \
  --live --worker-survives-supervisor-exit \
  --codex /absolute/path/to/pinned/codex --hc /absolute/path/to/hc \
  --opencode /absolute/path/to/pinned/opencode --output /private/new-receipt.json
```

The private native fixture runs Codex 0.177.1, 0.177.3 or 0.177.4 with a trusted fixture hook and a
scripted provider. A different existing thread reaches the provider and all
three HOS tools refuse it. The approved thread keeps its original rollout,
receives a nonce-bound attestation, verifies the checkpoint and pending report,
and acknowledges that exact report after the separately scoped tool approval.
Run with `--operator` to test the normal headless launch against the private
scripted provider. It verifies early refusals for a stale attempt, preclaim,
duplicate hook and unrelated MCP server, then checks the exact turn, unchanged
approval and hook configuration, and cleanup.

Run with `--operator-interactive` to exercise the same launch in a private
terminal. The qualified Codex versions reopened the original rollout,
displayed the approved report's acknowledgment, exited successfully using
native Ctrl-C and removed the private receipt directory. Codex recorded its
first-run `tui.screen_reader_detection_done` preference. The rest of the
profile's parsed settings and managed hook bytes matched the original.

An accepted native resume attestation records a continuation for the claimed
generation. The controller checks that record against the exact approved
claim and activation before resolving the original enrollment and published
transcript prefix for a later handback. Read-only preflight creates no link.
Verified Claude quota evidence follows the same enrolled session across
recorded continuations. A current legacy claim can record its continuation by
attesting again while its checkpoint and native evidence are still valid.

With `--operator --published-prefix --repeat-handback`, Codex 0.177.3
and 0.177.4 each completed two explicitly approved handbacks. Generation 5
reopened the generation-1 thread and rollout after generation 3 acknowledged
its own report. The replay refused the stale generation-3 preflight, an
altered published prefix, and a different existing thread. Both report
acknowledgments survived, and both successful launches removed their
private receipt directories. Each replay used 26 scripted loopback requests.
The verified delivery scope is explicitly approved handback to the original
session. Use the existing controller and scoped acknowledgment, with automatic
resume and distributed takeover disabled. Natural provider quota transitions
remain open.

An operator or separately approved controller can use `hos-cloud-resume
--once` after an explicit claim. Supply the exact resume scope, an
absolute qualified Codex or Claude CLI, a nonempty headless prompt and
`--approve`. One-shot mode exposes only the scoped handover, inbox and
acknowledgment tools. It commits a single reservation per project and
claimed generation after verifying the native launch. The reservation
records the approved scope and launch digests. It remains if the launcher
exits before completion or loses confirmation. A subsequent one-shot
attempt refuses to start a native turn. Inspect the ledger and native
session before deciding whether to approve an explicit manual recovery.

Codex 0.177.4 completed one shot in each of two approved claims, at
generations 3 and 5, with the original session, exact rollout prefix and
both report acknowledgments. After each native process exited, the same
prompt and a changed prompt were both refused without provider traffic.
Claude Code 2.1.345 passed one-shot handback at generation 3 and refused
the second launch. The private replays used 26 and 10 scripted loopback
requests respectively.

For a bounded post-claim trigger, run the approved headless resume command
with `--watch-claim` while the exact handback is staged. Set `--generation`
to the expected successor cloud generation. The launcher binds the staged
attempt, checkpoint, original native session and verified launch policy.
It records a `cloud_resume_intent_armed` journal event and waits for the
operator to claim the exact handback. It reserves one turn only after the
claim commits and the selected cloud owner is active. The default watch
window is five minutes.

An operator can withdraw the armed intent with
`cloud-session-resume-withdraw`, the same explicit project, holder,
provider, generation, attempt and checkpoint sequence, the recorded
`--intent` and `--approve`. Withdrawal and the launch reservation use
the same transaction boundary. If the reservation wins, the allowance
remains consumed. The watched launch is also fenced when the current
generation already recorded a valid manual native resume.

The private Codex 0.177.4 fixture used `--operator --published-prefix
--watch-claim` and waited for the exact journal event before issuing each
explicit claim. Generations 3 and 5 resumed the original thread and kept
both report acknowledgments in ten scripted loopback calls. With
`--withdraw-watch`, the claim still committed, the pending report survived
and the launcher sent zero resume requests. Natural quota transitions and
authenticated triggering through the ordinary installed runtime remain open.

The authenticated preflight passed with codex-cli 0.177.3 and `gpt-6.2-sol`
on 2026-12-12. The normal launcher resumed the original thread and rollout
through the OpenAI provider. The scoped handover and inbox tools succeeded,
the exact pending report was acknowledged durably at generation 3, and the
private launch directory was cleaned. The controller's quota and local
takeover events were synthetic. Genuine provider exhaustion and recovery
remain open.

To verify the authenticated Codex continuation, pass an explicitly selected
Codex credential file and approve the acknowledgment of the synthetic report.

```bash
python3 -B tests/fixtures/private_codex_authenticated_handback.py \
  --codex /absolute/path/to/codex --auth-file /absolute/path/to/selected/auth.json \
  --model gpt-6.2-sol --approve-ack
```

The fixture mounts that file read-only into a fresh profile and excludes
existing profiles and native transcripts. It checks the shell's restricted
filesystem and network before it makes the two native cloud turns. A
successful run verifies the original thread, the scoped handover and inbox
calls, and the durable generation-3 acknowledgment. Quota signals, local
takeover and report contents are synthetic. Use `--check-only` without the
credential and acknowledgment options for a provider-free preflight.

#### Linked authenticated Codex handback

On 2026-12-12, Codex 0.177.3 and `gpt-6.2-sol` passed two approved native
OpenAI turns in one private fixture. The first turn enrolled its native
thread. Under synthetic generation-2 local ownership, an authenticated
quota watcher recorded one recovery linked to the exact synthetic
exhaustion for the same selected account. The local holder stayed active
until an explicit stage and claim returned authority to Codex at
generation 3. The second turn resumed the enrolled thread and original
rollout, verified the checkpoint and inbox, and durably acknowledged
exactly one pending report. The chosen login file matched its original
bytes and the private launch directory was removed. The run made no
production ledger changes. The redacted receipt SHA-256 was
`8d45bc03603e50d4dc36908d8ab2d4b99f5b436b5a512c5535ac7f368902b017`.

The provider-free preflight checks the restricted shell, the native
account socket's refusal without credentials, and the same ledger and
generation-3 claim with a scripted account response.

```bash
python3 -B tests/fixtures/private_codex_authenticated_handback.py \
  --codex /absolute/path/to/codex --check-only --with-account-watcher
```

For the live run, provide the selected login and a separate JSON file
containing the expected `userId` and `workspaceAccountId`. Both files
require canonical paths and owner-only permissions. They are mounted
read-only into a disposable profile. Neither is accessible to the agent
shell.

```bash
python3 -B tests/fixtures/private_codex_authenticated_handback.py \
  --codex /absolute/path/to/codex --with-account-watcher --approve-ack \
  --auth-file /absolute/path/to/selected/auth.json \
  --expected-scope-file /absolute/path/to/expected-scope.json \
  --model gpt-6.2-sol
```

Exhaustion, local takeover and the first fixture's report were synthetic.

A second private run combined the same authenticated handback with a real
worker report. The approved `hos_spawn` created one native Herdr/OpenCode
2.5.1 worker. Its exact transcript matched one Gufo Q4/MTP request at 128K
and one slot. The report committed under generation 2 in the same private
ledger used for the authenticated watcher and generation-3 claim. The
resumed Codex thread acknowledged that report, and its body was preserved.
The worker's sandbox used a private loopback gateway that relayed the approved
request. The selected
login bytes were preserved, available memory stayed above 75.47 GiB, and the
GPU slot, queue and experiment leases released. The redacted receipt
SHA-256 was `51e6fa067b745b05d9c734f7f7c5d997e8b6a510dabd676d68813a2f8ea781d5`.

```bash
hos experiment --exclusive -- python3 -B tests/fixtures/private_codex_authenticated_handback.py \
  --codex /absolute/path/to/codex --with-account-watcher --with-local-worker --approve-ack \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode \
  --auth-file /absolute/path/to/selected/auth.json \
  --expected-scope-file /absolute/path/to/expected-scope.json \
  --model gpt-6.2-sol
```

The worker finished before the claim. This run used synthetic exhaustion
and local activation plus a private gateway. Natural provider transitions,
automatic resume and authenticated continuation with a still-running
worker through the installed shared gateway remain open.

Run the matching test with a worker still active in a separate linked worktree.

```bash
python3 -B tests/fixtures/private_hos_running_worker_handback.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

The scripted interactive worker starts using the real scoped `hos_spawn` path.
Staging refuses while the native dispatch receipt is reserved. Once the receipt
is applied, the same native worker survives staging, the approved generation-3
claim and the old supervisor's terminal exit. Generation 3 submits one approved
message and durably acknowledges both the generation-2 and generation-3 worker
reports. The checkout stays at the approved revision. This test exercises
interactive native workers with a synthetic cloud identity and no inference.

The composed recovery variant starts with the same running worker and a
pending report. The private gateway watchdog closes one scripted stalled
request, and the fixture rejects the subsequent harness retry. A fresh
gateway process on the same endpoint accepts the same supervisor's next
native turn. That turn preserves the exact worker and pending report.
Approved generation 3 continues the worker once, acknowledges both reports
and fences the retired holder.

```bash
python3 -B tests/fixtures/private_hos_gateway_recovery_chain.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

The fixture uses real Herdr, OpenCode, and the private gateway handler with
scripted inference and a synthetic cloud holder. Installed Gufo device-loss
and authenticated provider recovery require their own qualification.

Run the same command with `--repeat` for two successive watchdog failures.
The private native replay passed one first-output stall and one idle-output
stall after visible partial output. Each watchdog closed its upstream. The
fixture rejected one automatic harness retry per failure. Each replacement
gateway accepted one fresh native turn. The same supervisor, worker,
applied action and exact pending report survived both recoveries.
Generation 3 continued that worker once, then acknowledged both reports.
The checkout stayed at the approved revision. The repeat receipt SHA-256 is
`d9b0367e15cd9eac22924908a29691dd255c0f8bb7891b596023f48a231dbb49`.

For live worker-session continuity, use the installed Q4/MTP 128K single-slot
Gufo profile from an exclusive HOS experiment.

```bash
hos experiment --exclusive -- python3 -B tests/fixtures/private_hos_live_worker_handback.py \
  --live --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

On 2026-12-12, two runs kept the same Herdr worker terminal and OpenCode
2.5.1 session across staged handback, generation-3 claim and the old
supervisor's exit. In each run the new owner delivered exactly one approved
follow-up. Gufo returned the original code from session history and HOS
acknowledged both verified reply receipts. Gufo received two primary
requests per run. A private relay answered the background title locally.
The worker used a benchmark-specific tool-free role and greedy decoding.
The minimum available memory was at least 69.06 GiB in both runs, and the
server drained before releasing both leases. The normal host service states
and external NPU holders matched the pre-run checks. The cloud identity and
quota signal were synthetic. The same fixture runs a scripted provider
when invoked without `--live`.

### Escalation after a proactive local-first bootstrap

For a verified proactive bootstrap, stage with `--cloud-holder` instead of `--recovery-signal`.
Only `local-first` permits this route. Review and approve the current local generation and
checkpoint, and select the exact Claude or Codex holder that should receive ownership.

```bash
HOS_SUPERVISOR_POLICY=local-first scripts/hos-supervisor --project my-project handback-stage \
  --attempt "$activation_id" --holder local-supervisor --generation 1 \
  --checkpoint-sequence 4 --cloud-holder claude:review --pending preserve --approve

HOS_SUPERVISOR_POLICY=local-first scripts/hos-supervisor --project my-project handback-claim \
  --attempt "$activation_id" --holder claude:review --generation 1 \
  --checkpoint-sequence 4 --approve
```

Staging persists the selected target and fences both holders while pending. Reconcile any
reserved or uncertain managed action before staging. Claim requires a separate approval from
the exact staged holder and rechecks the approved checkpoint before granting the next
generation. This route does not use or create quota signals. `local-only` refuses both
staging and cloud claim, and the original local holder may still explicitly abort an already
staged transition. An abort restores local ownership at a new generation. `hos_rebind`
requires the original native activation, its pinned checkout and revision, and an unbroken
sequence of approved aborts for that same bootstrap. Earlier action approvals remain fenced.

## Managed action reservations (F7)

The action ledger provides a transaction boundary for native Spawn, Send and
Stop in explicitly named managed projects. The scoped MCP adapter and the
operator's `hos dispatch-remote-spawn` command use the same ledger.

1. A trusted operator uses `action-approve ID --holder H --generation G --kind KIND --target T
   --payload-sha256 HASH` with an explicit logical project. Approval binds the stable action
   ID, holder generation, operation, target identity and digest of the exact authorized
   request. Keep the payload outside the ledger. A different payload requires another approval.
2. The managed adapter calls `action-reserve` with the same arguments. A single committed
   reservation returns `granted: true`. Every retry returns `granted: false` for an already
   reserved or resolved action, including a retry after a lost response. An approved action
   from an older generation cannot reserve.
3. Before any new dispatch after a restart, inspect `action-status` without an ID for the
   outstanding reservation. Inspect the external target and verify that the original
   dispatcher has finished or can no longer issue the effect. Record a trusted observation
   with `action-resolve ID --holder H --generation G --outcome applied|absent|unknown`.
   An applied effect can carry an observed stable identifier via `--reference`. Record
   `absent` only with evidence the effect did not happen and cannot still happen. An unknown
   outcome stays pending, blocks new grants and ownership changes, and is never retried
   automatically. A new attempt after verified absence requires a new action ID and approval.

Approval, reservation, resolution and their journal entries use SQLite transactions. While
an effect is pending, manual transfer, handback and staged local activation cannot advance
ownership. Other projects have independent reservations. A process can die
before it returns a committed grant. The reservation still requires
reconciliation before another action can receive a delivery grant.

A resumed Pi spawn reserves with `--expect-sequence` to pin the approved
checkpoint in the same transaction. The controller holds that checkpoint
while the action is reserved or uncertain. Reconciliation to applied or
absent allows checkpoint updates again.

For a pending action with an exact native terminal target, a structured
Send receipt must name that terminal and its native turn. An operator can
also reconcile an applied Send with a stable witness ID containing no
colon. The MCP replay then reports the applied outcome without native
delivery details. An applied Stop receipt must name the approved terminal.
The native recovery fixtures refused a receipt for another terminal on
the same core and kept the action pending until the original receipt was
verified. Reconciliation preserved the transfer fence and added one
applied journal entry.

### Native proactive rebind with a running worker

Run the private bootstrap and handback fixture with native Herdr and OpenCode.

```sh
python3 -B tests/fixtures/private_hos_proactive.py --running-worker \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode
```

The generation-1 scoped supervisor staged handback, aborted it with approval,
and rebound the original terminal at generation 2. A separate read-only MCP
adapter kept its launch pin. Before the audited rebind it refused the read.
After rebind it verified the exact checkpoint, then refused again on retirement.
The read uses the checked generation for native identity, checkout and final
checkpoint sequence verification. The dispatch adapter retains its separate pin.

After the approved generation-3 claim, the original running worker consumed
one explicit Send and wrote a durable result with `hos report`. Both reports
were acknowledged at generation 3. The quota-triggered control reached
generation 4. The worker and provider were scripted in both private fixtures.

### Offline recovery acceptance

Run the process-death and contention fixtures with the standard library.

```bash
python3 -m unittest discover -s tests -p test_recovery_inject.py -v
```

The fixture runs the production MCP adapter and controller against a temporary store. It
kills the dispatcher after a committed action reservation, then repeats the experiment
after a simulated native delivery but before resolution. It checks that retries never
deliver again, ownership stays interlocked, and an operator can resolve the action after
the old dispatcher has exited and the expected effect has been inspected. The fake native
call is synchronous in the killed process. A real Herdr timeout can leave queued work on the
server, so real reconciliation must also verify that no later delivery can occur.

The same fixtures inject a lost resolution reply, a lost report reply, death on both sides
of an acknowledgement commit, and contention against a real SQLite writer. A report
acknowledgement records receipt even when the action prompted by that report has no native
effect yet. Duplicate report and acknowledgement retries preserve their original records.

If the checkpoint writer exits before returning a save receipt, read the
checkpoint using the current holder, generation and expected sequence. Check
the exact checkpoint fields and artifact digests before treating the save as
applied. A private SQLite fixture kills the writer after journal insertion
and before commit, then after commit and before the reply. The first case
keeps the previous sequence. The second keeps the new sequence and one
save entry. Retrying the old sequence returns a conflict. After ownership
transfers, the successor can read the same checkpoint and pending report.

The scoped Q8 OpenCode worker waits for the applied native dispatch receipt
before warming Gufo or registering with the shared gateway. A CPU check
places the receipt in an uncertain state and confirms zero gateway
requests, no shared registration and a free GPU lease. A delayed applied
receipt allows one cold readiness request and one worker launch.
The worker exits if the receipt is still pending after the dispatch wait.
A later applied receipt records the native spawn. If the terminal already
exited without running inference, review it and issue a new approved
action to start another worker.

```bash
python3 -B -m unittest discover -s tests -p test_managed_shared_worker.py
```

Run the private OpenCode 2.5.1 worker replay with a scripted loopback provider
to test native report reply loss.

```bash
python3 -B tests/fixtures/private_hos_native_worker_reports.py --lose-report-reply \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/native/opencode
```

The fixture kills the private controller after SQLite commits the report and
provenance and before it emits success. OpenCode receives the exact receipt via
native readback. A retry preserves one report, one provenance record and one
journal entry, all bound to the approved action and terminal. The fixture also
refuses foreign and retired workers and observes zero stale upstream requests.

Run the private Claude 2.1.345 resume replay with OpenCode 2.5.1 to test the
consumer's acknowledgment receipt. Both providers use scripted loopback.

```bash
/usr/bin/python3 -B tests/fixtures/private_claude_handover.py \
  --claude "$HOME/.local/bin/claude" --operator-npu-dispatch \
  --hc "$HOME/.local/bin/hc" --opencode "$HOME/.npm-global/bin/opencode" --lose-ack-reply
```

The fixture kills the real private controller after SQLite commits the exact
worker report acknowledgment and before it emits success. The resumed MCP
tool reports an unknown outcome. Claude retries `hos_ack` with the same report
ID and receives `already_acked`. The original row and single journal entry
stay unchanged. Definite ownership and checkpoint rejections remain fenced.

For native spawn recovery, run the disposable Herdr fixture with the installed
`hc` executable. It kills the MCP adapter after a verified native spawn but before
receipt commit. Ownership remains interlocked until the exact terminal receipt is
reconciled. A restarted adapter returns the same receipt and leaves the original
worker running.

```bash
python3 -B tests/fixtures/private_hos_spawn_recovery.py --hc "$(command -v hc)"
```

Run the pre-delivery arm to kill the adapter just after it reserves the action
and before it sends the spawn to Herdr.

```bash
python3 -B tests/fixtures/private_hos_spawn_recovery.py --hc "$(command -v hc)" --crash-before-delivery
```

In the private Herdr 0.1.23 fixture, the restarted adapter returned the
reservation, and transfer stayed blocked. The same core had zero workers for
the action and no worker start marker. Reconciliation recorded the action as
absent. Replaying the original approval returned that record, and a separately
approved action started exactly one scripted worker in the same core.
Authenticated-provider and production recovery qualification remain open.

The send recovery fixture uses the same private Herdr setup with an
interactive scripted worker. It kills the MCP adapter after `hc send`
confirms submission but before the receipt commits. A restarted adapter reads
the reservation, and the worker records one exact input from the expected
native terminal. The test verifies explicit reconciliation, generation-3
claim and fencing of the old adapter.

The operator headless recovery fixture uses a private native Herdr core and
installed OpenCode with a scripted provider. The active request survives loss
of its parent terminal. `hos cancel` disconnects the request and preserves its
session ID. One `hos steer` resumes that exact ID in a new native terminal.
The fixture records two native user turns, two primary provider calls, one
exact follow-up reply and release of the private worktree lease and shared
registration. Managed `hos_send` requires a live interactive worker. Operator
`hos steer` runs outside managed generation fencing and retry guarantees.

```bash
python3 -B tests/fixtures/private_hos_headless_resume.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

```bash
python3 -B tests/fixtures/private_hos_send_recovery.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

Run the pre-delivery arm to kill the private adapter after reservation and
before forwarding the exact send to Herdr.

```bash
python3 -B tests/fixtures/private_hos_send_recovery.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode \
  --crash-before-delivery
```

With Herdr 0.1.23, a restarted adapter returned the exact reservation and
managed handback refused it with the pending action's diagnostic. The same
worker on the same core received zero inputs before reconciliation and new
approval. The old approval replayed the recorded `absent` result. A fresh
approval sent one exact input to that worker, and replay preserved both
receipts. The fixture uses a scripted worker on a private core.
