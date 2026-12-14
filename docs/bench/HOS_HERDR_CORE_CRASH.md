# Herdr core crash during a pending HOS activation

Run this CPU-only replay from the HOS checkout with Bubblewrap and the
installed Herdr-core CLI. It starts a private Herdr session inside fresh PID,
IPC and network namespaces.

```sh
python3 -B tests/fixtures/private_hos_core_crash_recovery.py --hc "$HOME/.local/bin/hc"
```

The replay seals a Git revision, plan, reviewed evidence and pending decision
in the real HOS ledger, with one acknowledged report and one pending report.
A scripted input to the pinned Claude hook supplies quota exhaustion. The
real `hos-activate watch` reserves the verified episode and submits one native
terminal. The candidate runs a small Python program that records its PID and
holds the actual HOS worker-slot and worktree locks. The launcher substitutes
that program and bypasses model-availability and memory checks. The namespace
has no model endpoint or accelerator devices.

With Herdr-core 0.1.23, the fixture observed the following sequence.

- After the native candidate started, the launcher persisted its submitted
  intent and was killed before replying. The test then sent SIGKILL to the
  private Herdr core process.
- Restarting the same private session changed the core process PID. The core
  identity and terminal-holder instance persisted. The restored terminal
  retained its exact address, command, labels and candidate PID, including
  both real locks.
- Explicit reconciliation kept the attempt pending while the original
  candidate was alive and had supplied no supervisor-readiness evidence.
  Both holders remained fenced, transfer was refused, and restarting the
  watcher created no second terminal.
- When the original candidate exited, Herdr recorded its native exit reason.
  Reconciliation rolled back once to cloud generation 3. That generation
  read the same verified checkpoint and pending report. The acknowledged
  report and original intent were also unchanged.

## Loss of the exact native terminal holder

```sh
python3 -B tests/fixtures/private_hos_core_crash_recovery.py --hc "$HOME/.local/bin/hc" --holder-loss
```

This arm keeps the original private Herdr 0.1.23 core alive. After the same
pending launch, it identifies the sole native terminal holder by its PID,
process start time and holder instance. It sends SIGKILL to that holder. The
core marks the recorded terminal `finished` with reason `holder_lost`. The
terminal retains its original address, PID, command, name and activation
label, with no exit code or signal. The fixture candidate ignores SIGHUP and
keeps running at the original PID with both worker and worktree locks held.

A fresh holder in the same core starts an unrelated control terminal with a
new address. The recoverer leaves the original attempt at
`needs_reconciliation`. After the fixture releases the orphaned candidate,
its process exits and both locks become free. The historical terminal still
has reason `holder_lost` and supplies no native exit status. Two explicit
reconciliations return the same pending result and restarting the watcher
submits no replacement. Both supervisor identities and transfer stay fenced.
The launch intent, verified checkpoint, acknowledgement and pending report
remain unchanged. The ledger contains one activation reservation and one
matching managed terminal.

`holder_lost` records loss of the terminal holder and cannot establish the
candidate's exit. The current launcher therefore keeps the generation pending.
Independent exit proof for this native outcome and authenticated provider
recovery remain open.

## Linux scope proof of concept

```sh
python3 -B tests/fixtures/private_hos_holder_cgroup.py
```

In the workstation's systemd user manager, a detached child with an empty
environment stayed in its original cgroup v2 scope after its exact parent
exited. The fixture pinned the scope's invocation, boot ID and cgroup
identity. It refused release while the scope was populated. A controlled
stop delivered SIGTERM to the exact child, its pidfd confirmed exit, and
the manager unloaded the anchored scope. The successful receipt records
the exact manager stop and scope removal.

The host run used fixture `b744bf4`. Its private
`native-holder-cgroup-witness.qT5oMK/verification.json` receipt has SHA-256
`7fd5ee71c9d32c9585dd7aae844aa225e3fd8c367c7e7697d73a78e651bf9ade`.
The scope-enabled launcher records the boundary before it executes the
agent. Attributable exit during reconciliation has a separate gate.

## Scoped native activation

```sh
python3 -B tests/fixtures/private_hos_scoped_activation.py \
  --hc "$HOME/.local/bin/hc" --opencode /absolute/path/to/opencode
```

In the private loopback fixture, Herdr 0.1.23 launched OpenCode v2.5.1
with `hos-activate launch --linux-scope` under the actual user systemd
manager. The simulated quota episode reserved one activation. The launcher
wrote a durable scope witness before agent exec. Herdr reported the original
terminal PID and OpenCode idle, the terminal retained the exact agent-slot
lock, and both the terminal and OpenCode child matched the anchored cgroup.
Generation 2 went active and fenced the old cloud owner. The scripted
gateway received zero inference requests. Stopping the private core released
the scope.

The private `native-scoped-activation.R2RUEb/verification.json` receipt
has SHA-256 `f8e3062f774c5f5a8140a37637c0eb9fa4f601f45659eabcfbebca45c2679cd8`.
A finished scoped terminal stays in reconciliation pending independent
exit evidence.

## Installed scoped holder-loss recovery

```sh
python3 -B tests/fixtures/private_hos_core_crash_recovery.py \
  --hc "$HOME/.local/bin/hc" --scoped-holder-loss \
  --installed-launcher "$HOME/.local/lib/herdr-opencode-supervised/hos-activate"
```

In the private fixture, Herdr recorded a real `holder_lost` tombstone and
the installed cancellation command stayed fenced while the original
candidate held its activation locks. After the candidate released those
locks, its detached fixture child remained alone in the enrolled Linux
scope. A separate Bubblewrap invocation exposed only that scope's verified
`cgroup.kill` file for writes. The installed command recorded
`anchored_cgroup_removed_after_kill` and restored the cloud holder in
generation 3. Replay retained the same activation, one launch, and the two
original reports. An unrelated fixture process survived. The candidate was a
local marker process and made zero model requests.

### Crash after the scope exit receipt

```sh
python3 -B tests/fixtures/private_hos_core_crash_recovery.py \
  --hc "$HOME/.local/bin/hc" --scoped-holder-loss --exit-receipt-crash \
  --installed-launcher "$HOME/.local/lib/herdr-opencode-supervised/hos-activate"
```

Fixture `b9bb187` ran against installed release `14e6b24`. Herdr recorded
the original `holder_lost` tombstone. The launcher verified the pinned
cgroup's removal after killing its isolated descendant, then persisted
`anchored_cgroup_removed_after_kill`. The fixture killed only the
reconciliation process before its first ownership controller call.
The scope had unloaded. The activation was still pending and both old
generations and transfer were fenced.

A fresh plain installed reconciliation with read-only cgroup access reused
the byte-identical receipt and rolled back once to cloud generation 3.
There was one native launch and zero model requests. The same Herdr core,
original terminal tombstone, unrelated control process, verified checkpoint,
and both reports survived. The disposable scope and fixture scratch were
removed.

The private `scoped-exit-receipt-crash.2CONmm/verification.json` receipt
has SHA-256 `5f11db1bf7932a3ebb949b42882a5fcc43d48db9604631e9f8d676109ce42cbc`.
The observed scope exit receipt hash is
`4418f60afe6a09fca9106a091f795729aa48a3e38ed735744971525bd455a473`.

If a reconciler dies before publishing exact exit proof, a missing cgroup
path alone still leaves the activation pending.

The scoped launcher now saves the receipt with the exact cgroup observation
still pinned. A CPU regression removed the cgroup path after the post-observation
manager check and before reopening its events. The same receipt survived, and
read-only replay rolled back once without a second kill. A separate control
with only a missing cgroup stayed fenced.

The private native crash fixture passed again with the candidate launcher
staged in an isolated runtime directory. The original process reported
`holder_lost`. Replay preserved the one native launch, both durable reports
and the unrelated process, then restored generation 3 without write access to
the scope. There were zero model requests. The private verification receipt
has SHA-256 `ba9503b875e87e62c9bf23c7cca8585cbf7c6c1a8f80fe1f682f9b2a7fb6f8e0`.

### Installed stock OpenCode candidate

The same replay also passed with installed HOS and stock OpenCode 2.5.1
using `--stock-opencode /absolute/path/to/opencode`. A private launcher
interrupted the controller after real native readiness and before
committing activation. The original OpenCode session completed its
bounded turn against scripted loopback inference while activation was
pending. The provider observed one primary request and one auxiliary
request.

After the exact Herdr holder disappeared, the early reconcile stayed
fenced. The fixture released the exact candidate processes and a
detached control kept the originally enrolled cgroup observable. The
installed reconciler verified its scope exit and committed
`anchored_cgroup_removed_after_kill`. It died before updating ownership.
A fresh read-only reconcile reused the byte-identical receipt and rolled
back once to generation 3. It retained one native launch, both original
reports and the unrelated control, with no new model requests.

The native receipt SHA-256 is
`bcc44045c294ed06e1486e062a9d0f02a7995a52c899721f7a9ea6b2eeaa44f7`.
The physical installed provider and already-active separately delegated
worker recovery cases remain open.
