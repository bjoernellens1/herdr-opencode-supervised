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

The replay covers loss of the core process while its terminal holder
survives. It leaves terminal-holder loss and authenticated provider recovery
unverified.
