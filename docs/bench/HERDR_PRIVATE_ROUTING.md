# Private Herdr routing check

This CPU-only fixture supports `#remote-messaging` in the [HOS plan](../../PLAN.md#remote-herdr).
It starts two installed Herdr cores in a disposable Linux namespace with separate state,
config homes, and Unix sockets. Each core independently launches a harmless terminal with
the same name. The source reaches the destination through Herdr's native `--via` transport
over a local byte pipe. [Herdr machine and transport docs](https://github.com/herdrdev/herdr-core/blob/master/docs/machines.md#use-another-way-in)

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)"
```

Bubblewrap provides private PID, network and IPC namespaces, scratch `/tmp` and `/run`,
and a read-only host filesystem. The harness requires an existing absolute `hc` path.
It exposes that binary under both `hc` and `herdr-core` in the destination's scratch `PATH`.
Installed hc 0.1.23 uses `herdr-core` when bootstrapping the destination byte protocol.
The probe makes zero SSH connections and requests no installation.

The recorded hc 0.1.23 run returned `t1` from each core. A bare `t1` lookup on the source
returned its own terminal. The qualified `peer/t1` returned the destination terminal with
matching labels, name, PID and working directory. Running a read-only status query over the
same route returned the exact destination core ID. The JSON reports these results with the
disposable core IDs. [Herdr qualified addressing](https://github.com/herdrdev/herdr-core/blob/master/docs/machines.md#what-runs-where)

A send to `peer/t1` was read back exactly once from the destination and never appeared
in the source's `t1`. Before a remote child was launched, the destination's reverse
lookup of the source's qualified `t1` was denied. The source terminal then ran
`hc run --bg --on peer` from inside its native terminal. The launched child was
`peer/t2` and saw its parent as `<source-core-id>/t1`. The child resolved that route
to the source terminal and sent a single test result to it over the original pipe.
The source read the result with Herdr's `peer/t2` sender tag. The destination's local
`t1` kept the same identity and received no callback.

The reverse path in hc 0.1.23 uses the parent inferred from the native caller's terminal
and socket. When supplied, `--parent t1` resolves on the destination. The source grants
the connected destination core access to the originating terminal for native callback
operations as part of the forwarded launch. The callback travels over that connection
and needs a reachable source core. [Implicit parent resolution](https://github.com/herdrdev/herdr-core/blob/v0.1.23/crates/herdr-core/src/api/run.rs#L116-L124), [Native callback grant](https://github.com/herdrdev/herdr-core/blob/v0.1.23/crates/herdr-core/src/remote/run.rs#L15-L36), [Callback authorization](https://github.com/herdrdev/herdr-core/blob/v0.1.23/crates/herdr-core/src/remote.rs#L628-L667)

## Private native Mac-to-Strix acceptance

Run the reverse-direction fixture on the arm64 Mac with an already approved
Strix SSH alias and trusted host key. Supply the absolute native Herdr 0.1.23
executable path on each host. The fixture uses the existing binaries with
disposable state and sockets.

```bash
python3 -B tests/fixtures/private_hc_mac_to_strix.py \
  --source-hc /absolute/mac/hc --destination-hc /absolute/strix/hc \
  --ssh-host approved-strix-alias
```

Append `--check-only` for the read-only SSH, architecture and binary version
checks. For a staged run, keep `private_hc_routing.py` and
`private_hc_delegation.py` beside the entry point.

The run requires the same bare terminal address on both cores and proves
that native qualified Send and Read reach only the Strix terminal. Direct
reverse lookup is denied before a Mac terminal launches the child. After a
private SSH relay cut, the original cores, Strix process and parent must
match before the child can return a single tagged callback to the Mac.
The fixture reports success after stopping both cores and removing scratch.
Managed HOS authority and destination accelerator admission require their
own qualification. [Herdr remote trust](https://github.com/herdrdev/herdr-core/blob/master/docs/security.md#remote-trust)

## Revision-pinned fixture

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" --delegation
```

Herdr 0.1.23 launched one disposable destination worker over the local byte
pipe. The worker checked the destination clone identity, Git lineage, linked
checkout and exact approved HEAD before its scripted result. The same-address
source terminal stayed untouched. The originating parent ingested the result
in its authoritative HOS store, deduplicated it and durably acknowledged it.
Moving the destination fixture's HEAD made the next request fail before any
second execution. The worker's reverse lookup of the unrelated same-address
terminal was denied. Real cross-machine transport, production remote action
authority and destination model admission require separate verification.

## Authenticated revision-pinned Linux-to-Mac delegation

On December 12, 2026, two disposable Herdr 0.1.23 cores used the verified
SSH route over Tailscale. The source transferred a synthetic Git bundle
into Mac scratch. A private HOS ledger approved one native worker for the
exact destination core, linked checkout, and full Git revision. The
worker checked the Git common directory, origin, lineage and HEAD before
executing one read-only task on a committed file.

The worker's implicit reverse grant delivered one tagged callback to the
exact originating Linux parent. Reverse lookup of the unrelated
same-address source terminal was denied. The source retained one applied
spawn and one acknowledged, deduplicated worker report. Replay renewed no
spawn grant. The checkout stayed clean, both private cores and their
fixture processes stopped, and the Mac scratch and SSH control socket
were removed. The run took 15.89 seconds with a scripted CPU worker.

The private runner reused `TERMINAL_PROBE` from
`tests/fixtures/private_hc_routing.py` and `WORKER` from
`tests/fixtures/private_hc_delegation.py`. The shipped local replay
exercises the same task and parent grant on a private byte pipe.

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" --delegation
```

For the connected replay, keep the SSH identity and control path under
the operator's private state. Start a strict, pinned SSH control socket,
then place its path in `$PRIVATE_PROOF_DIR/control-path.txt`. Run the saved
private fixture with the reviewed HOS checkout and a fresh proof
directory. It uses bounded subprocess and observation deadlines.

```bash
python3 -B "$PRIVATE_PROOF_RUNNER" "$HOS_CHECKOUT" "$PRIVATE_PROOF_DIR"
```

The private fixture SHA-256 is
`9226d86600a155fc74d9f40c6ca7ab61f127899bf720b7677dca6f0f28c302bd`.
The receipt SHA-256 is
`8dd95219b529ede663f95e5be96510596ba4553a67a22e3a7bd78b292e94a072`.
This verifies operator-led scripted delegation and report delivery over an
authenticated link. Model-backed work, resource admission, live
takeover or reconnect, and production dispatch authority remain open.

## Peer loss and reconnect fixture

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" --partition
```

After one approved worker started, the fixture severed the disposable byte
pipe. The worker completed once and the offline native callback returned
`unavailable`. Reconnecting the same cores preserved the worker, address and
parent route. The retry reached the source once and the authoritative store
acknowledged it under generation 2. Duplicate launches, stale approvals and
reapproval of the already applied action were all refused. The fixture
exercises a local native transport partition with a scripted worker. SSH,
cross-machine host restart and production authority remain separate gates.

### Report replay under the original authority

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --hc "$(command -v hc)" --local
```

The private CPU control finishes one approved worker read during the cut.
Its native callback returns `unavailable`. After the same worker reconnects,
one explicit replay reaches the original parent. The source acknowledges one
durable report under its original holder and generation, deduplicates replay,
and refuses a second spawn grant. The unrelated same-address terminal and
the pinned checkout stay intact. The fixture verifies both cores and their
disposable terminal processes exit.

To exercise the authenticated route, supply the operator's pinned SSH host
and host-key alias, and the exact installed remote Herdr 0.1.23 executable.
The fixture starts and closes its own SSH control socket and removes its
private destination checkout.

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --hc "$(command -v hc)" --ssh-host "$HOS_TEST_SSH_HOST" \
  --ssh-host-key-alias "$HOS_TEST_SSH_HOST_KEY_ALIAS" --remote-hc "$HOS_TEST_REMOTE_HC"
```

The pinned Mac SSH route timed out during this replay's preflight.

#### Private Mac model-backed report replay

The explicit Darwin arm accepts `--dispatch-remote-spawn --mac-omlx-listener PID PORT`.
Start the disposable listener under the Mac accelerator lease before running the
fixture. Use only a private IPv4 loopback oMLX listener serving the pinned
`Qwen4-35B-A3B-UD-IQ2_XXS` model with an 8192-token context. An optional
`--ssh-timeout` from 12 to 60 seconds accommodates a slower relay. The fixture
uses the one authenticated OpenSSH control connection for session channels.

The approved worker runs one fixed marker request while its Herdr route is
disconnected. It checks the listener PID and model, then binds the native
completion ID, marker digest and token usage into the same report. After
reconnection the source verifies one replay of the failed callback. It publishes
and acknowledges one durable report under the original holder.
Verify that the listener wrapper observed one chat request, stopped the
listener and released its lease. The fixture exercises native report custody
with a model turn. Destination resource admission requires separate evidence.

On 2026-12-14, the Linux source and M5 Pro Mac passed this arm with Herdr
0.1.23 and the private oMLX 0.8.6rc1 and Splash listener. The Mac completed
one Qwen4 marker turn during the transport cut with 45 prompt and 3
completion tokens. The callback was unavailable during the cut. One replay
from the original worker reached the original parent after reconnect.
The source published and acknowledged one provenance-bound report under
generation 1, and the checkout and unrelated terminal stayed intact.
The listener logged one completion and closed. macOS memory pressure rose to
warning and returned to normal, with 0.31 MiB of sampled swap growth.

#### Authenticated report replay between Linux hosts

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --hc /absolute/path/to/hc --ssh-host approved-linux-alias
```

On 2026-12-13, two physical Linux hosts ran the same pinned Herdr 0.1.23
binary over strict OpenSSH. One revision-pinned scripted worker completed
while the private route was disconnected. Its first native callback returned
`unavailable`. Reconnect preserved the original worker, parent, and cores.
One explicit callback replay delivered the exact receipt to the source
verifier. The verifier committed one report with the applied spawn reference
and acknowledged it under the original holder. Both writes deduplicated on
retry. The separate same-address source terminal stayed live, the destination
checkout stayed clean, and both cores and remote scratch were removed.

This verifies the same-authority scripted worker path. Model admission,
physical host restart, and authenticated cross-host authority transfer
retain separate acceptance checks.

## Destination core replacement fixture

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" --peer-restart
```

The fixture stops the destination Herdr 0.1.23 process and brings up a fresh
core behind the same alias, session and byte pipe. Native reconnect reports a
different core and refuses the old route. The source ledger retains the applied
spawn, the acknowledged report and the send reservation. Exact retries receive
no second delivery grant.

The fixture operator registers the replacement under the old alias and verifies its core ID.
A terminal on the new core with the old address, checkout and labels remains
unmanaged. The source reconciles the old send against its native turn and
recorded effect, then grants a separately approved spawn for the replacement
core. The old action and the fresh action each produce one effect. This covers
private process replacement with fresh native state. Host reboot, authenticated
cross-machine transport and production remote mutation require live qualification.

## Settle a stopped worker after reconnect

Retain the original approved remote spawn pin and capture the exact
worker PID and `created_ms` from the native terminal before dispatching
the approved Stop. Prepare the version-2 approval scope using those
values and the current holder.

```bash
hos remote-stop-approval PROJECT STOP_ACTION --spawn-action-id SPAWN_ACTION \
  --holder HOLDER --generation GENERATION --spawn-pin FILE \
  --worker-pid PID --worker-created-ms CREATED_MS
```

Approve the Stop using the returned target and payload digest with the
existing action ledger. The digest binds the exact spawn pin, terminal,
PID and creation time. If the reply is lost, keep the Stop pending until
the original source core can observe the worker on its approved route.

```bash
hos reconcile-remote-stop PROJECT STOP_ACTION --spawn-action-id SPAWN_ACTION \
  --holder HOLDER --generation GENERATION --spawn-pin FILE \
  --worker-pid PID --worker-created-ms CREATED_MS
```

The command records the observed stopped state under the pending Stop
approval. Its only native operations are source status and inventory reads.
It requires the original source core, exact route and unique worker with
the pinned parent, PID and creation time, recorded by Herdr as
`finished/killed`. A successful repeat verifies the same evidence and
returns the existing receipt. Replacement source cores require separate
parent evidence.

Applied legacy approvals remain readable with their original digests
and matching native evidence. Legacy unresolved Stops stay fenced under
their existing ledger rows. An unused legacy approval can be replaced
with a fresh version-2 action ID. Resolve any prior reserved or
uncertain delivery independently before issuing another approval.

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --remote-stop-reconcile --hc /absolute/path/to/hc \
  --ssh-host approved-linux-alias
```

Two private Linux cores on different physical hosts exercised one approved
Stop. The source discarded the native CLI reply and cut the relay while
its reservation remained pending. The controller fenced transfer and
redelivery until reconnect. The operator command refused a live worker,
the disconnected route, a stale holder generation and altered process
identity. After reconnect it settled the exact stopped record once,
preserving the applied launch, acknowledged report and unrelated terminal.

## Linux OpenSSH host-key replacement

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" --private-linux-ssh
```

The fixture runs two private Herdr 0.1.23 cores and a disposable OpenSSH
listener over loopback on a single Linux host. It uses fresh host and
client keys and a scratch `known_hosts` file. An approved worker on the
pinned destination completed one task and returned one acknowledged
report through its native parent.

The fixture disconnected the transport and replaced the server key on
the same listening address. Strict SSH and the native terminal lookup
both refused the replacement. Its server log contained zero authenticated
sessions. Restoring the original key returned the same destination core,
worker PID, checkout, and ledger receipts. The pinned host-key file stayed
byte-identical. Cross-host Linux qualification remains pending.

## Remote spawn without its native reply

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" --spawn-receipt-loss
```

Two disposable Herdr 0.1.23 cores ran on one Linux host. The fixture
launched the approved worker through Herdr and discarded the native
client's reply while the source ledger still held a reservation. The
reservation denied a second delivery and blocked ownership transfer.
The fixture found the existing worker in the live inventory by its
exact destination core, parent, checkout, labels, and command, then
verified the PID on both cores before recording the applied receipt.
The original worker produced one report. Repeating reconciliation kept
one applied spawn, and the same-address source terminal stayed isolated.

### Operator dispatch and reconciliation of an approved spawn

Save the exact launch pin before approving delivery. Use the same source
project, action ID, holder and generation throughout the operation. The
pin file contains exactly these fields. Replace the illustrative values
with the approved native launch details.

```json
{
  "source_core": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "peer": "peer",
  "core": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "route": ["approved-transport-target", true, "approved-session"],
  "parent": "t1",
  "cwd": "/approved/linked-worktree",
  "name": "approved-worker",
  "argv": ["/usr/bin/python3", "/approved/worker.py", "approved-task"]
}
```

The route array contains the native registration's target, `via`
boolean and session name or `null`. Both cores use full native IDs.
The parent is the local source terminal. The worker uses the specified
destination checkout, name and argument list. Its native labels must
match `hos-project=<project>`, `hos-action=<action>` and
`hos-worktree=<checkout digest>`.

Use the full canonical pin digest for the spawn approval's
`--payload-sha256` and the computed worktree identity for its `--target`.
This prints both values from the saved pin.

```bash
python3 - "$pin_file" <<'PY'
import hashlib
import json
import os
import sys

with open(sys.argv[1], encoding="utf-8") as file:
    pin = json.load(file)
canonical = json.dumps(pin, sort_keys=True, separators=(",", ":")).encode()
checkout = hashlib.sha256(os.fsencode(pin["cwd"])).hexdigest()
print(f"worktree:{pin['core']}:{checkout}")
print(hashlib.sha256(canonical).hexdigest())
PY
```

After recording the exact spawn approval, submit it from the original source
with its supervisor ledger and configured Herdr socket.

```bash
hos dispatch-remote-spawn "$project" "$action" \
  --holder "$holder" --generation "$generation" --pin-file "$pin_file"
```

The command checks the live source parent and the pinned destination route
before and after reserving the approved action. It submits one native run to
the destination core ID and records the receipt after verifying that the
native reply and inventory identify the same terminal. Repeating an applied
request returns the recorded receipt. If the route changes before delivery
after reservation, the command settles the action as absent. After a
missing or ambiguous native reply, retain the original approval and use
reconciliation to determine its outcome. The destination launcher provides
checkout revision checks and model resource admission.

For a peer that has no checkout, include `"checkout": {"head": "<full Git SHA>",
"require_pytest": true}` in the spawn pin before approving it, and add
`--source-worktree /absolute/path/to/clean/linked/worktree` to the dispatch.
The source must be clean at the approved HEAD. HOS transfers the commit and
its tracked tree through the approved Herdr route, then creates a shallow
linked worktree at the pinned remote path. This includes local commits that
haven't been pushed. The peer must have Git and Python, and the optional
pytest check uses its `python3` interpreter before it accepts the checkout.

The destination may reuse a clean linked worktree at that same revision.
HOS refuses a different revision or pending changes at the destination.
Stage task inputs separately through the approved workflow. The snapshot
has an 8 MiB packed transfer limit and carries one revision. Projects with
submodules need those checkouts provisioned separately.

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --dispatch-remote-spawn --linux-worker-overview --partial-edits \
  --hc /absolute/path/to/hc --ssh-host approved-linux-alias
```

The private two-host replay refused a changed pin before reservation,
launched one scoped worker, and returned the same receipt on repeat and
through reconciliation. The worker's exact checkout edit and native parent
survived a transport cut. Generation 2 acknowledged the preserved report
once. The existing dashboard and Agenttrail attribution matched the worker.

For a `reserved` or `uncertain` spawn whose delivery reply was lost, run
the following command from the source with its supervisor ledger and
configured Herdr socket.

```bash
hos reconcile-remote-spawn "$project" "$action" \
  --holder "$holder" --generation "$generation" --pin-file "$pin_file"
```

The command records an applied receipt only when one live native
terminal or one record of a natural exit matches the original
authority, observed route and launch pin. The exit record must retain
the process ID and a valid exit code. A nonzero natural exit still
proves that the worker was started. Task success requires separate
result evidence. An unavailable peer, different route, ambiguous
match or malformed exit leaves the reservation pending. Repeating the
operation returns the recorded receipt, without starting another worker.
The destination launcher still verifies revision and runtime admission.

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" \
  --spawn-receipt-loss --operator-reconcile
```

This replay used two private Herdr 0.1.23 cores on one Linux host.
It refused a changed pin and stale holder generation, then recovered
one applied spawn receipt and one acknowledged report from the
original worker.

To finish the approved worker before running reconciliation, use

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" \
  --spawn-receipt-loss --operator-reconcile --finish-before-reconcile
```

In this private same-host Linux run, the worker returned its native
report and exited naturally before the operator reconciled the
discarded reply. The source verified the original process ID and
launch pin, then recorded one applied receipt and one acknowledged
report. It refused a second delivery grant. Cross-host Linux
qualification remains open.

### Spawn receipt after source core replacement

Keep the HOS ledger and original launch pin. Recover the original Herdr core
with its state intact before settling a pending action. A replacement observer
cannot settle a pending spawn until Herdr exposes authoritative launch-time
parent identity. An already-applied spawn receipt remains readable from the
original ledger without a fresh native observation.

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" \
  --spawn-receipt-loss --operator-reconcile --finish-before-reconcile \
  --replace-before-reconcile
```

The private Herdr 0.1.23 replay on one Linux host replaced the source
after the worker exited. The exact destination process record and the
qualified-looking parent remained visible. Reconciliation refused settlement
and retained one destination effect and one original callback. The reservation
still blocked another delivery and transfer of ownership.

## A worker completes after its spawn reply is lost

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --dispatch-remote-spawn --drop-spawn-reply --linux-worker-scope-memory \
  --hc /absolute/path/to/hc --ssh-host approved-linux-alias
```

On 2026-12-14, a private relay on the source dropped the successful reply to
one native worker launch over authenticated SSH between two Linux hosts.
The HOS dispatcher recorded an uncertain action. The worker saved its result
while disconnected. Reconciliation, report publication and ownership transfer
stayed fenced until the original worker was reachable again. The source then
reconciled the exact native receipt and published one provenance-bound report.
Generation 2 acknowledged it once. Stale and rebound dispatch requests were
refused. The destination cgroup identity survived the cut and the private
scope unloaded on exit. This exercised a scripted worker behind the normal HOS CLI.

## Remote Stop across a transport cut

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" --stop-reconnect
```

The private Herdr 0.1.23 fixture reserves a Stop in the source ledger and
cuts the byte pipe. The native request returns `unavailable`. Reconnecting
proves that the same core, terminal, and process remain live. The source
records the absent outcome and rejects replay of that approval.

A fresh approval stops the exact remote terminal. A second cut occurs
before the source records the dispatch result. The pending action blocks
another delivery and transfer of ownership. After reconnect, the original
terminal is still attributable to the same core, PID, checkout, command,
and labels, and its native receipt records `finished` with reason `killed`.
The source reconciles one applied event and retains the acknowledged report
and same-address source terminal. This exercises the operator-led ledger
and native Stop over a private byte pipe.

### Stop receipt after the original source core crashes and restarts

```bash
HOS_TEST_HC="$(command -v hc)" /usr/bin/python3 -B -m unittest discover \
  -s tests -p test_remote_stop_reconcile.py -v
```

The opt-in test uses Linux pidfds, Bubblewrap, and two disposable Herdr 0.1.23
cores on one host. The fixture discards the reply to its one approved native
Stop. The pending reservation blocks redelivery and transfer. A pidfd confirms
the exact private source process exited, and reconciliation refuses while it
is down. Restarting restores the same core identity, terminal holder, live
parent and approved route with a new core process PID.

The real `hos reconcile-remote-stop` command verifies the original destination
process ID and creation time, records one applied receipt, and returns it again
on retry. The original spawn, report, acknowledgment, clean pinned checkout and
unrelated source terminal survive. Both private cores and scratch are removed.
This verifies restart of the original core on one physical host. Authenticated
cross-host replacement with a different source core remains a separate gate.

### Stop receipt after source core replacement

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc /absolute/path/to/hc --source-restart
```

Two disposable Herdr 0.1.23 cores ran on one Linux host. The fixture
delivered the approved Stop, then stopped the source core while the
receipt stayed reserved. A different source core explicitly registered
the original destination and verified the same terminal tombstone.
Reconciliation used the original SQLite ledger, preserved the prior
spawn and acknowledged report, and recorded one applied Stop. Repeating
the operation kept one native delivery and one journaled resolution.

The operator command `hos reconcile-remote-stop` requires the original source
core, exact destination route, original worker PID and creation time, and
the existing process-bound approval. It refuses replacement observations
because a parent display address cannot establish the launching core.

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --hc "$(command -v hc)" --local --dispatch-remote-spawn --source-restart-after-stop
```

The stock Herdr 0.1.23 local control withheld the original Stop receipt and
replaced the source with a different private core. The replacement saw the
unchanged destination tombstone and a parent that looked core-qualified.
The operator CLI refused to settle the Stop. The existing report and
acknowledgment, clean pinned checkout, and reservation survived. In a separate
four-core private control, an unrelated core used another core's ID as its
hostname. The resulting child's parent looked like it belonged to that other
core in the destination and observer views. Herdr needs a launch-time parent
identity separate from this presentation field before HOS can settle an action
from a replacement observer.

#### Spawn evidence after source-core replacement over Linux SSH

The private authenticated two-host test delivered one approved managed
spawn and withheld its reply. The worker finished under its original
destination scope and sent one callback to the original parent. After
explicitly retiring the source core, the replacement connected to the
same destination and observed only a bare parent terminal ID. HOS
retained the uncertain action, refused redelivery and transfer, and
withheld the durable report and acknowledgment. The fixture preserved
evidence of the one original completion and then removed both cores
and the private destination scope. The isolated control now also refuses an
unattested display parent that appears core-qualified.

```bash
TMPDIR=/dev/shm python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --dispatch-remote-spawn --drop-spawn-reply --linux-worker-scope-memory \
  --replace-source-before-spawn-reconcile --hc /absolute/path/to/hc --ssh-host approved-linux-alias
```

The private physical test receipt SHA-256 is `8523926b657d236d3058b389720388f708df442653f032dc7c2323d560883bf8`.

#### Stop evidence after source-core replacement over Linux SSH

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --source-restart-after-stop --hc /absolute/path/to/hc \
  --ssh-host approved-linux-alias
```

The December 13 run delivered one approved Stop on the Linux destination,
retired the original source core, then registered the same destination from
a new source core. The destination retained the exact stopped terminal and
the replacement reached it by its qualified address. Both `get` and terminal
inventory on the replacement reported the parent as bare `t1`, which was
also the replacement's local terminal ID. The destination displayed a host
alias for the original parent. Neither view supplied the original parent
core ID required for this recovery.

The fixture returns `verified: false` and exit 2 for that case. The ledger kept
the Stop reserved with one native delivery, refused redelivery and transfer,
and preserved the original spawn, report provenance and acknowledgment. Wrong
or missing Stop receipts and a stale generation were refused. Both private
cores and remote scratch retired. The local byte-pipe control retained the
original core-qualified parent and reconciled exactly one Stop.

Authenticated source-core replacement remains open until the native receipt
proves the original parent core on the pinned route.

## Authenticated Linux-to-Mac Stop

On December 12, 2026, two disposable Herdr 0.1.23 cores used the verified
SSH route over Tailscale. Linux reserved a spawn in a private HOS ledger
and launched a scripted CPU worker in a revision-pinned Mac worktree.
Both cores assigned the same unqualified terminal address. The source
recorded and acknowledged one readiness report before Stop.

A separate approval and reservation authorized one native `hc kill` on
the exact destination core and terminal. The destination-local and routed
native receipts agreed on its `finished` state and `killed` reason, and
matched the original PID, checkout, command, name and labels. The
source recorded one applied Stop and rejected a second delivery grant.
The same-address Linux terminal was still live, the report remained
acknowledged, and the destination checkout stayed clean at the approved
revision. Both private cores stopped. The Mac scratch directory and
SSH control socket were removed.

The connected run used an operator-led ledger. The private byte-pipe
fixture above exercised both cuts. The authenticated run below exercised
the cut before Stop.

The successful receipt has SHA-256
`e2ec69b0ebaaf85106073ad226ec6d7f0f0e0ba1032ddcb66254c238b392f36c`.

## Authenticated Stop after a transport cut

On December 12, 2026, two disposable Herdr 0.1.23 cores used the verified
Linux-to-Mac SSH route. A private relay closed its own SSH transport
subprocess and inhibited reconnects. The separate private SSH control
socket remained available to confirm that the original Mac worker was
still live. Both routed lookup and the reserved Stop returned
`unavailable`. The source refused replay and blocked ownership transfer
while the Stop was unresolved.

Removing the relay inhibit reconnected the original Mac core, terminal,
and PID. The source reconciled the first reservation as absent and kept
its approval spent. A new approved Stop produced one matching
`finished/killed` receipt and one applied source event. The same-address
Linux terminal stayed live, the original acknowledged report persisted,
and the Mac checkout stayed clean. The run took 6.42 seconds. Both
private cores stopped and the Mac scratch and SSH control socket were
removed.

The private runner used the authenticated Stop fixture and the same
relay inhibit pattern as the shipped `--stop-reconnect` CPU fixture. Its
SHA-256 is
`55854f4b4dae97aebf6afee5aedc098176c935b093e93bc6e76b298f08e69b07`.
The receipt SHA-256 is
`0bd75582cccc329c083628d0d47ae47df2fbc50ccdb65f8a3c33fe11fcaa5543`.

## Authenticated cut after Stop and before its receipt

On December 12, 2026, two disposable Herdr 0.1.23 cores used the verified
Linux-to-Mac SSH route and a private source SQLite ledger. A one-shot
proxy delivered the approved Stop to the exact destination core and
terminal. It obtained the successful native reply, withheld it from
the caller, and closed only the private Herdr relay before the source
recorded the receipt.

While the route was unavailable, an independent destination-local
observation verified the original Mac terminal's `finished/killed`
receipt and exact PID, checkout, command and labels. The source kept
the action reserved, refused a second delivery grant and fenced
transfer. Reconnection preserved both native cores and the same
terminal receipt. Exact reconciliation recorded one applied Stop and
an identical retry reused that result. The original acknowledged
report, clean checkout and same-address Linux terminal stayed intact.
Both private cores stopped. The Mac scratch and SSH control socket
were removed. The run took 6.00 seconds.

The private runner reused the authenticated Stop fixture and the
relay inhibit pattern in `--stop-reconnect`. Its SHA-256 is
`a36b21be79dce1b8b9f2200096422aae8067977880368c3305c9af84b13c6d12`.
The receipt SHA-256 is
`2259c263d605fb0494ae5a8d7339f6c7379446ab2653d904df710ba741fec8ff`.
The fault ran on the disposable transport and a scripted CPU worker.
Physical host restart, destination resource isolation, model-backed
delegation and automated production remote dispatch remain open.

## HOS peer overview

`hos status` and `hos-dash` show the native connection state and up to 12
observed live, machine-qualified terminals per peer. For a structured snapshot,
run `hos status --remote-json`. The snapshot reads the existing core's Unix
socket. `HC_SOCKET` selects an explicit socket when needed.

A disconnected peer, or a peer without a confirmed live terminal observation,
shows worker inventory as unavailable. Accelerator and memory telemetry also
appear as unavailable. A worker shows a HOS project only when its native core,
terminal, project and action labels, and checkout digest match an applied spawn
in the local source store. [Herdr native inventory](https://github.com/herdrdev/herdr-core/blob/v0.1.23/crates/herdr-core/src/api.rs#L277-L315)

The overview withholds a qualified terminal address that occurs more than once
in the current authenticated inventory snapshot. This also covers a live row
and a conflicting finished row. Other qualified addresses stay visible, even
when they use the same bare terminal ID on a different peer.

```bash
python3 -B -m unittest discover -s tests -p test_remote_overview.py
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" --partition
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" --private-linux-ssh
```

The unit regression injects the conflicting records in both orders. The native
Herdr 0.1.23 controls passed with two private Linux cores on one host. Cross-host
Linux remains open.

The private `--partition` run checks the overview before, during, and after the
transport interruption. It connects the same verified worker to its applied
receipt before and after the disconnect.

The private run also verifies a versioned destination resource document
through the same native transport. A dedicated reporter on the pinned
worker publishes two typed synthetic samples and advances the document
version. The source checks the exact applied action, core, terminal,
checkout, sample time and operator challenge. The old sample stays visible
to the destination while disconnected. After reconnection, the source
withholds that sample until the reporter answers a fresh challenge.
Production reporting still requires a trusted configured peer and current
measurements from its actual hardware.

### Installed overview check

Pass `--installed-hos` with the directory containing the active HOS scripts.
The private fixture verifies the installed `hos`, `hos-dash` and
`hos-supervisor` bytes against the reviewed checkout before exercising them.

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" \
  --partition --installed-hos "$HOME/.local/lib/herdr-opencode-supervised"
```

The installed JSON, human status and dashboard agreed while connected,
partitioned, reconnected and after a fresh private resource challenge.
The same receipt-bound worker returned after reconnect. During the
partition the overview displayed unavailable worker inventory and omitted
worker rows. Production resources were unavailable in all four phases.
The separate native document probe verified the private challenge, while
physical resource collection and authenticated cross-machine transport
remain open.

### Resource document writer attribution

Herdr core 0.1.23 returns a document's `value` and `version` without
the writer's identity. A private three-core test confirmed that another
core with an authorized forward route could update the challenge document
and claim the intended source's identity in its value. Version checks
order document updates. The identity fields in the value come from the writer.

Before displaying physical measurements, the destination reporter must
authenticate the source of the challenge. The source must authenticate the
destination reporter and bind the response to the exact applied spawn
receipt, including the destination core, terminal, checkout and approved
payload. The sample must carry its observation time and answer a fresh
challenge after reconnect. The installed read-only overview displays
`resources unavailable` until it can verify these conditions.

### One-shot resource response over a pinned route

The private CPU fixture exercises a fixed, read-only reporter through native
`machine.exec`. The source checks the recorded transport, session, and core ID
in `machine.list`, sends the request to that exact core ID, and checks the
connection again before accepting the typed reply. The reporter measures one
memory counter and reads its own native core identity. A fresh nonce and a
bounded request window link the reply to its originating request. No native
document or previous sample participates.

```bash
python3 -B tests/fixtures/private_hc_resource_exec.py --hc "$(command -v hc)"
```

The Herdr 0.1.23 fixture accepted two fresh memory samples. While disconnected,
the lookup returned unavailable and did not dispatch an exec. It rejected
the previous response against the fresh challenge after reconnect. A third
core behind the same alias failed native identity verification. A route that
disagreed with the approval also failed before dispatch.

On 2026-12-12, a fixed reporter ran through two disposable Herdr 0.1.23
cores on the authenticated Linux-to-Mac SSH route. It read
`/usr/sbin/sysctl -n hw.memsize` and `/usr/bin/memory_pressure -Q` and
reported 25,769,803,776 bytes of unified memory and a 51% system-wide memory free
reading both times. The request took 0.214 s before the private
transport cut and 0.225 s after reconnect. The source matched both replies
to distinct nonces and the same Mac core and PID. While partitioned, the
source withheld the report and issued zero reporter commands. It rejected
the previous observation under the new challenge after reconnect. The run
created no terminals and made no inference requests. Both owned cores and
the private SSH control socket closed, and Mac scratch was removed.

This verifies an operator-approved, single-use host memory report. Herdr
0.1.23 exposes no connected line generation in `machine.list`, so a cached
display could miss a fast reconnect. Worker-specific telemetry still needs
the exact applied worker receipt. The installed overview continues to
display resources as unavailable.

### Explicit operator memory read

To sample an already connected Linux or Mac peer, name the approved alias and its full
native core ID. The operator verifies the registered transport and pins the SSH
host key for an SSH route before approving the peer.

```bash
hos status --remote-resources macbook "$approved_core_id"
```

The command uses the existing local Herdr socket and checks the connected
registration before and after one bounded native request. A fixed reporter
matches a fresh nonce and returns the sample timestamp and total memory in bytes.
Linux reports available memory in bytes from `MemAvailable`. macOS reports its
system-wide memory free percentage. An absent,
disconnected or changed peer returns `resources: null` and exit status 1.
Ordinary `hos status`, `hos status --remote-json` and `hos-dash` keep using the
native inventory. The one-shot result is never cached.

The exact command passed on the private authenticated Mac route. It returned
24 GiB and 51% system-wide memory free before a transport cut, then 24 GiB
and 52% afterward with a new sample timestamp and the same Mac core and PID.
The request during the cut returned unavailable. Operator wall times were
0.286 s, 0.071 s and 0.281 s, respectively. Both private cores and the SSH
control socket closed, and Mac scratch was removed. Herdr 0.1.23 exposes
connection state without a line generation. A fresh result covers the
bounded request and the surrounding checks. Continuous dashboard freshness
and worker-specific measurements remain separate gates.

On Linux, two disposable Herdr 0.1.23 cores on one physical host exercised
the exact `hos status --remote-resources` command. It returned two fresh
samples from the pinned destination across a private transport cut and
refused the disconnected and replacement cores. The transport fixture
also rejected a stale nonce and a mismatched registered transport.

For a human overview with one fresh sample from the approved peer, use

```bash
hos status --remote-memory peer "$approved_core_id"
hos-dash --remote-memory peer "$approved_core_id"
```

Both commands show the memory sample alongside the inventory for that exact
connected core. A failed sample shows host memory as unavailable and leaves
the native worker inventory visible. Each explicit invocation runs one bounded
request and displays host memory for that refresh.

The private Linux fixture checked both displays before disconnect, during
the cut, after reconnect, and when the registered peer returned a different
core. It also checked that a wrong memory pin leaves the connected native
worker visible.

For an explicit transport approval that remains fixed across invocations,
save the trusted source core and peer registration as a local JSON file.
Use the full core IDs and exact registered transport values in place of
these illustrative values.

```json
{
  "source_core": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "peer": "peer",
  "core": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "route": ["approved-transport-target", true, "approved-session"]
}
```

The route array contains the native target, the `via` boolean, and the
session name or `null`. The registered SSH route still uses the
operator-approved host key. Pass the file to either explicit view.

```bash
hos status --remote-resources peer "$approved_core_id" --remote-route-pin "$pin_file"
hos status --remote-memory peer "$approved_core_id" --remote-route-pin "$pin_file"
hos-dash --remote-memory peer "$approved_core_id" --remote-route-pin "$pin_file"
```

The source checks the approved route before and after the memory
request. Herdr's `machine.exec` addresses a core and exposes no route
generation. A route change to the same core that is restored entirely
between those two checks cannot be detected. The pinned human overview
uses the post-sample inventory from the same authenticated source
connection. The resource JSON keeps its existing fields.

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)" --private-linux-ssh
```

Two private Linux cores on one host verified new readings in both
views before and after pinned OpenSSH reattachment. A mismatched route
pin and a replacement SSH host key left memory unavailable. This
exercises explicit polling in the test.

To sample the same approved host on ordinary dashboard refreshes, make the
route pin above a private user-owned file with mode `0600`. Set
`HOS_DASH_REMOTE_HOST` in the source host's HOS `host.env` to the pin's
absolute path. The existing background dashboard uses the same refresh.
Removing the setting disables host probes. Plain `hos status` and
`hos status --remote-json` continue to read inventory without probing memory.

The host setting can be used alongside `HOS_DASH_REMOTE_WORKER`. The
dashboard rechecks both readings against one authenticated inventory and
withholds the affected reading when a route, scope, or selection changes.
Agenttrail continues to attribute only the approved worker scope to its task.

On a Mac source, the scoped JSON resource command verifies the effective
peer UID of the owned Herdr socket with Darwin `getpeereid`, then rechecks
the original inode and owner. Linux uses `SO_PEERCRED`. The real M5 Pro
socket round trip passed. Its private authenticated route to Strix matched
an independent destination memory read, withheld the sample on a wrong
transport and during a private SSH cut, and reported a newer sample after
reconnect to the same core and worker. Both cores and scratch were removed.
The private receipt SHA-256 is `e8111220dc30496778d1264134383c97e740c1687b7364054b15226e1b9edaec`.

### Memory across two physical Linux hosts

On 2026-12-13, Herdr 0.1.23 used the already pinned OpenSSH key of the
Linux offload host. The fixture staged the same native binary in remote
scratch and checked a distinct host identity. It ran the installed
`hos status` and `hos-dash` against two private cores. Each view withheld
memory for the wrong route pin and during the private transport cut.
Reconnecting to the original destination core and terminal obtained a
fresh sample. An independent destination read matched the reported
125.56 GiB total, and the terminal with the same address on the source
stayed live. Both test cores stopped and the remote scratch was removed.

```bash
python3 -B tests/fixtures/private_hc_cross_host_memory.py \
  --hc /absolute/path/to/hc --ssh-host approved-linux-alias \
  --installed-lib /absolute/path/to/installed-hos
```

The probe uses a known host key and stages only the native binary and a
synthetic terminal probe. The candidate dashboard also passed an ordinary
refresh on the same two Linux hosts. Its host total matched the independent
destination read. It withheld the sample with a mismatched pin and during
a private transport cut, then resumed after reconnect to the same core
and terminal. Removing the configuration restored inventory-only refreshes.

### Memory for a scoped remote worker

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --linux-worker-scope-memory \
  --hc /absolute/path/to/hc --ssh-host approved-linux-alias
```

On 2026-12-13, the authenticated two-host Linux fixture launched one
revision-pinned CPU worker in a transient systemd user scope. The destination
bound the approved spawn and exact Herdr terminal to the host boot ID, PID
start time, scope invocation and cgroup inode. The worker completed during
the transport cut and replayed its report after reconnect to the original
parent. The destination refused a changed memory binding and returned
7,557,120 bytes of aggregate `memory.current` for the pinned cgroup.

The source retained one report and one acknowledgment. The destination
checkout stayed clean, the worker scope unloaded, and the private cores and
scratch were removed.

### Display memory for an approved remote worker

On a Linux destination with the HOS runtime installed, use the canonical
absolute path to `~/.local/lib/herdr-opencode-supervised/hos-remote-scope`
as the approved worker launcher. Its arguments are
`launch --token TOKEN -- /absolute/path/to/worker ARGS...`. Use a fresh
32-digit lowercase hexadecimal token per launch. Record the full argv,
checkout, route and native parent in the approved spawn pin. Reconcile
the spawn as usual so the source ledger retains an applied receipt.

From the source host, capture the `scope_fingerprint` returned by the first
command and retain it with the original spawn pin. Use it for later samples.

```bash
hos status --remote-worker-fingerprint PROJECT ACTION_ID --remote-spawn-pin FILE
hos status --remote-worker-memory PROJECT ACTION_ID --remote-spawn-pin FILE --scope-fingerprint HEX
hos-dash --remote-worker-memory PROJECT ACTION_ID --remote-spawn-pin FILE --scope-fingerprint HEX
```

The commands query the approved destination and show aggregate Linux
`memory.current` for the worker's cgroup. HOS withholds the sample if the
live route, applied spawn, native worker identity or scope fingerprint
cannot be verified.

To include the same worker on each dashboard refresh, set
`HOS_DASH_REMOTE_WORKER` in the source host's HOS `host.env` to an absolute
path to a private JSON file. Use mode `0600`, the original spawn pin and
the recorded fingerprint.

```json
{
  "version": 1,
  "project": "PROJECT",
  "action_id": "ACTION_ID",
  "spawn_pin": "/absolute/path/to/approved-spawn.json",
  "scope_fingerprint": "HEX_FROM_ENROLLMENT"
}
```

`hos-dash` reads this configuration on each refresh and obtains one fresh
worker sample. The existing background dashboard uses the same command.
Removing the setting disables worker probes. To observe a different
worker, update the config with its own approved spawn pin and enrolled
fingerprint.

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --linux-worker-overview \
  --hc /absolute/path/to/hc --ssh-host approved-linux-alias
```

The installed-layout test on two physical Linux hosts exercised native scoped
launch, HOS spawn reconciliation and both views over host-key-checked
OpenSSH. Both views withheld the reading during the cut and with a changed
fingerprint. Reconnect brought back the same worker and parent and produced
a verified sample. The report and acknowledgment survived, and the scope and
private cores were removed. The same test also exercised ordinary dashboard
refreshes with a private host configuration. These displayed memory before
the cut and after reconnect, withheld the reading during the cut and on a
changed fingerprint, and returned to inventory-only after removing the
setting. Production peer enrollment and task-level Agenttrail attribution
remain open.

The combined arm verifies both measurements in the same ordinary dashboard
refresh across two physical Linux hosts. The host total matched an independent
destination read of 125.56 GiB. A wrong host route pin withheld only host
memory. A wrong worker fingerprint withheld only worker memory. A private
SSH cut withheld both, and reconnect to the same core and worker restored
both. Each configured refresh published exactly one atomic worker receipt.
Removing the configuration produced inventory-only output and no new receipt.
The approved worker's single report and acknowledgment survived the cut.

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --dispatch-remote-spawn --linux-worker-overview --combined-remote-dashboard \
  --hc /absolute/path/to/hc --ssh-host approved-linux-alias
```

The ordinary passive status and dashboard inventory authenticate the
local Herdr socket owner, inode and peer UID before sending one
`terminal.list` request. The fixture exclusively queries an existing core.
On the physical Linux pair, the verified host total was 134,820,212,736
bytes. One configured refresh published one scoped worker receipt. Each
invalid pin withheld its own reading. The temporary SSH cut withheld
both readings, and reconnect restored both for the same core and worker.
After removing the private configuration, refreshes showed inventory
only. The worker's original report and acknowledgment remained durable,
and the private worker scope, cores and transport were removed. The
private native receipt SHA-256 is
`dc51ecd1976238b2a78b2dbdd09f63f728fa5300f1e8dbe028a01ab9e6e1ef82`.

### Preserve a partial edit through a transport cut

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc /absolute/path/to/hc --partial-edits
```

Two disposable Herdr 0.1.23 cores on one Linux host ran a revision-pinned
worker with approval for one existing file. Before the cut, the worker
verified the original bytes and wrote the approved partial change.
The exact file bytes, sole modified path, and Git HEAD survived the
partition and reconnect to the same native worker. A stale Stop stayed
fenced, and the receiving generation acknowledged one durable report.

The authenticated two-host Linux variant used the packaged worker scope
and verified the sole unstaged edit and exact linked-worktree index bytes
independently at the destination before, during and after the cut. The
same terminal completed once. After the source verifier committed one
provenance-bound report, ownership advanced to generation 2. The former
holder could neither publish again, reserve its old Stop, nor acknowledge
the report. A successor attempt to bind the old spawn to a new report
generation was also fenced. The successor acknowledged the existing
report exactly once, with its generation-1 provenance intact. The approved
edit, index and pinned HEAD remained exact through acknowledgment.

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --linux-worker-overview --partial-edits \
  --hc /absolute/path/to/hc --ssh-host approved-linux-alias
```

The same run can include the patched loopback board with
`--agenttrail-cli /absolute/path/to/agenttrail.mjs`.

### Distributed authority release scope

Keep one authoritative HOS ledger for remote workers. The physical Linux
pair verified stale-holder rejection, one successor acknowledgment, and
preserved original report provenance after a transport cut. The generation
change was recorded by the original source ledger. Automatic transfer
between independently running controllers remains disabled. Its acceptance
requires proving that a replacement source can recover the same authority
after a partition without permitting either side to dispatch twice.

## Authenticated physical route

On 2026-12-12, a private Linux Herdr core connected to a private MacBook
Pro Herdr core over ordinary OpenSSH on Tailscale. The workstation
verified the existing Mac SSH host key before it registered the route
in the disposable Linux core. Both independent cores used 0.1.23.

The two private terminals had the same native address and name. The
qualified lookup returned the Mac terminal PID and labels. Send delivered
one unique marker there, and native Read returned it. The Linux terminal
retained only its own marker. A real PTY Attach rendered the Mac marker
and detached normally. A subsequent native lookup confirmed that the
exact Mac terminal was still live. The run stopped both owned cores, and
the private SSH control socket closed. The user's existing Herdr sessions
and persistent peer inventory were preserved.

This verifies the authenticated terminal route on the two physical hosts.
Managed worker spawn, Stop reconciliation after transport loss, and
resource authority across the physical hosts remain separate gates.

On 2026-12-14, the M5 Pro source and Strix Halo destination passed this
fixture with Herdr 0.1.23 on both hosts. The qualified send reached the
Strix terminal exactly once, while the Mac terminal with the same bare
ID stayed separate. Strix could not read the Mac parent before the
approved launch. The child retained its PID and parent across a private
SSH cut and returned one callback after reconnect. The fixture removed
both private cores and scratch directories. The private evidence receipt
has SHA-256 `fa4a7c4bbf87578e81d99ab6056cf09c0893cdd82b69e75fe0923ab3ee4e672f`.

#### Managed Mac-to-Strix dispatch

The optional managed arm stages the reviewed `scripts/hos` and
`scripts/hos-supervisor` alongside the native Mac fixture. The destination
creates a disposable linked checkout of the exact approved revision. The
private clone borrows objects from the reviewed local Git repository and
does not copy its history packs. The fixture accepts an explicitly
validated destination scratch root when the ordinary temporary volume
cannot hold a checkout.

```bash
python3 -B tests/fixtures/private_hc_mac_to_strix.py \
  --source-hc /absolute/mac/hc --destination-hc /absolute/strix/hc \
  --ssh-host approved-strix-alias --managed-repository /absolute/strix/repo \
  --managed-revision FULL_REVIEWED_COMMIT --destination-scratch-root /dev/shm
```

On 2026-12-14, the physical Mac source and Strix worker passed against
reviewed main `da2c6d3cd34dd98af140a2e68279f6dafad8db2f`.
The original approval produced one native child on the exact clean
revision. A changed pin was refused. Dispatch retry and reconciliation
returned the original receipt. One native callback reached the Mac
parent, and there was one provenance-bound report and one durable
acknowledgment. Both private cores and scratch were removed. The worker
was scripted. The private evidence receipt SHA-256 is `62814d36ead102f8445da9a763731b17cc31c1ffed2c9350dfa761884b87df6b`.
