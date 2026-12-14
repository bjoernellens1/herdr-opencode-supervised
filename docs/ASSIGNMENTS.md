# Asynchronous assignments (hos assign)

`hos worker` blocks until the worker is done. `hos assign` starts the same worker in a named terminal of [herdr-core](https://github.com/herdrdev/herdr) (`hc`) and returns at once, so a supervisor can dispatch, keep working, check progress, redirect or cancel. No new terminal orchestrator: `hc` provides the terminal, `hc attach` lets a human watch, and HOS keeps ownership of leases and models.

```bash
hos assign implementer --worktree ABS_WT --task ABS_TASK [--name fix-parser] [--backend gpu|npu|auto]
hos agents [--json]                 # name, role, state, lease holder, age; plus gpu/npu lease status
hos logs NAME [--follow] [--raw]    # rendered worker events (text and tool names); --raw prints the JSON log
hos steer NAME "also handle empty input"
hos cancel NAME                     # stop worker, release lease, unload model
hc attach NAME                      # watch the terminal (ctrl+\ detaches); optional
```

Open a Pi assignment's Herdr terminal to use Pi's native coding interface.
Pi's editor accepts steering and queued follow-ups while the assignment is
active. HOS keeps the same writable-file scope and releases the accelerator
when the assignment and queued work settle. Use `hos logs NAME --follow`
for the separate event log, and `hos steer NAME "message"` to resume the
assignment's pinned session after it exits. `hos cancel NAME` stops a running
assignment from the supervisor terminal.

## How the lease stays correct

`hos assign` validates the worktree and task, copies the task to `~/.local/state/hos/assignments/NAME.task.md`, writes `NAME.json` (state, log path, pid) and runs `hc run --bg --name NAME --cwd WT --no-notify -- python hos _lease-hold --name NAME` (with `--parent $HC_TERMINAL_ID --outlive-parent` when started from an hc terminal, else `--no-parent`). The assigning process takes no lease. `hos _lease-hold` is `worker()` plus progress records: it acquires the flock leases, stops/starts the model unit, runs OpenCode as its child, and on exit stops the model and drops the leases. Everything lives and dies with that one process:

- terminal closed or `hc kill`: SIGHUP/SIGTERM become `KeyboardInterrupt`, the OpenCode process group is killed, the model unit is stopped, the leases are released;
- process crashed or SIGKILLed: the kernel drops the flocks; `hos agents` shows state `lost`, and `hos cancel NAME` stops a model unit that was left running (only if it can take the leases, i.e. nobody else owns them);
- `hos experiment` keeps waiting on the leases exactly as for `hos worker`, so a running assignment drains before an experiment starts and new assignments are BUSY while one runs.

BUSY or an early failure shows up as state `busy`/`failed` in `hos agents` (the exit code of `_lease-hold` is 75 for BUSY), not as a result of `hos assign`, which only reports that the terminal was started. States: `starting`, `running`, `done`, `failed`, `busy`, `cancelled`, `lost`.

## Steering and persistent sessions

For a live interactive assignment, `hos steer` sends input to the existing
native Herdr terminal. For a headless assignment, it stops a live worker and
starts a new turn with `opencode run --session SESSION_ID` and the new task
text. A finished headless assignment starts the follow-up directly. Both
headless paths need the persisted session ID for the assigned harness. If the worker has not
reported one, `hos steer` refuses the follow-up. The new headless turn uses the
same role permissions and the assignment's timeout. `hos logs NAME` shows the
appended history.

Before resuming an interrupted assignment, preserve the current diff and
inspect the worker log, the durable report and any action receipt. An interrupted
call may already have changed files or submitted an external action. A missing
reply leaves the outcome uncertain. Reconcile the observed effect before
approving another attempt. The managed cancellation and send paths use the
[controller's receipt and generation checks](FAILOVER.md).

An experiment reserves its lane before waiting for admitted requests to drain.
The foreground command inherits that reservation and the accelerator lease.
Wait for the experiment to release the lane and verify fresh admission before
starting a follow-up. For `--share`, also verify a compatible ready owner and
valid gateway status. A worker exit or vanished legacy preempt flag alone does
not establish that an experiment is finished. [Reservations](RESOURCES.md)

## Not covered

Injecting a message into a running turn without restarting it (would need `opencode serve` with an addressable session API), an interactive OpenCode TUI that keeps the lease while open, a queue of waiting assignments, automatic Herdr pane creation (use `hc attach NAME` or `herdr pane split` with `hc attach NAME`), and pruning of old records (`~/.local/state/hos/assignments`, `~/.local/state/hos/jobs`; delete by hand).
