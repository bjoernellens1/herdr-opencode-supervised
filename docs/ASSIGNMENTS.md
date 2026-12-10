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

## How the lease stays correct

`hos assign` validates the worktree and task, copies the task to `~/.local/state/hos/assignments/NAME.task.md`, writes `NAME.json` (state, log path, pid) and runs `hc run --bg --name NAME --cwd WT --no-notify -- python hos _lease-hold --name NAME` (with `--parent $HC_TERMINAL_ID --outlive-parent` when started from an hc terminal, else `--no-parent`). The assigning process takes no lease. `hos _lease-hold` is `worker()` plus progress records: it acquires the flock leases, stops/starts the model unit, runs OpenCode as its child, and on exit stops the model and drops the leases. Everything lives and dies with that one process:

- terminal closed or `hc kill`: SIGHUP/SIGTERM become `KeyboardInterrupt`, the OpenCode process group is killed, the model unit is stopped, the leases are released;
- process crashed or SIGKILLed: the kernel drops the flocks; `hos agents` shows state `lost`, and `hos cancel NAME` stops a model unit that was left running (only if it can take the leases, i.e. nobody else owns them);
- `hos experiment` keeps waiting on the leases exactly as for `hos worker`, so a running assignment drains before an experiment starts and new assignments are BUSY while one runs.

BUSY or an early failure shows up as state `busy`/`failed` in `hos agents` (the exit code of `_lease-hold` is 75 for BUSY), not as a result of `hos assign`, which only reports that the terminal was started. States: `starting`, `running`, `done`, `failed`, `busy`, `cancelled`, `lost`.

## Steering and persistent sessions

OpenCode 2.x `run` has no way to inject a message into a running turn (`opencode run --help`: only `--session`, `--continue`, `--fork`; the `--standalone` server HOS uses is private and has no known port), so `hos steer` is **cancel + resume**: stop the worker (lease released, model unloaded), then start a new `_lease-hold` turn with `opencode run --session SESSION_ID` and the new text prefixed by "continue your previous session; this supersedes earlier instructions". The session id is read from the worker's JSON event log; if the worker has not produced output yet, steer reports that. The interrupted tool call of the old turn is lost, files already written stay. The log is appended, so `hos logs NAME` shows the whole history.

On a finished assignment `hos steer` is a follow-up turn in the same OpenCode session (a persistent worker session: context is kept, the lease and model are re-acquired for each turn, never held while idle). Each turn has the usual 1800 s timeout and the same role permissions.

## Not covered

Injecting a message into a running turn without restarting it (would need `opencode serve` with an addressable session API), an interactive OpenCode TUI that keeps the lease while open, a queue of waiting assignments, automatic Herdr pane creation (use `hc attach NAME` or `herdr pane split` with `hc attach NAME`), and pruning of old records (`~/.local/state/hos/assignments`, `~/.local/state/hos/jobs`; delete by hand).
