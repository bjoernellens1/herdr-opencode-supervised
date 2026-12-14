# Native Agenttrail task attribution

The [source patch](patches/agenttrail-0.4.1-hos-attribution.patch) targets Agenttrail
`3785d4e`, whose package identifies as version 0.4.1. Start from that Git commit.
The installed npm package may contain different source under the same version.
[Agenttrail source revision](https://github.com/sodiumsun/agenttrail/tree/3785d4e)

The patched board calls `hos-plan-attribution` with its own canonical Git worktree
and explicitly configured task IDs. The exporter checks PLAN.md and the HOS
assignment's Git project and session metadata. The board independently checks the
returned task ID, assignment and session shape before showing the OpenCode session
in the task's details. The binding is an observation about the recorded session.
The board does not infer a live run or a task's completion from it.

The option accepts up to eight task IDs. The board refreshes bindings every 15
seconds and when the plan changes. Importer time and output are bounded. Missing,
ambiguous or out-of-project evidence yields no binding. No extra HTTP ingestion
route, transcript access or change to Claude and Codex log ingestion is required.
Session bindings are available on the owning board's loopback model and are
stripped from peer boards' aggregate views.

The board also checks the identity of `PLAN.md` every two seconds alongside
the filesystem watchers. When Git atomically replaces the file and a watcher
misses the update, the next identity check reloads the plan and updates the
selected task bindings.

Agenttrail displays a task's final `tech:` field. Keep earlier evidence in
the plan and place the current result last so the card shows it.

## Remote worker observations

Select one approved Linux worker in the [HOS dashboard configuration](bench/HERDR_PRIVATE_ROUTING.md#display-memory-for-an-approved-remote-worker).
For Agenttrail attribution, set the JSON version to `2` and add these fields.

| Field | Value |
| --- | --- |
| `plan_repo` | Absolute canonical path to the Git worktree that owns PLAN.md |
| `plan_revision` | Full commit ID in the ancestry of that worktree's HEAD |
| `plan_task` | Unique task ID in PLAN.md |
| `plan_assignment` | Exact `by:` value of that task |

Pass the same task ID as one of the daemon's `--hos-task` arguments. Each
successful dashboard refresh stores one private observation in the source
supervisor state directory. Keep the dashboard and exporter on the same
source Herdr socket and HOS supervisor state directory. The exporter
checks the selected plan, applied spawn, live route and worker identity
against the receipt using local reads. Agenttrail displays the qualified
worker address, cgroup memory and observation age on the owning task.
Observations expire 20 seconds after the source starts the authenticated
worker-memory sample. Publishing the receipt preserves that timestamp.
The dashboard and exporter withhold expired or future readings.
Aggregate peer boards omit the
worker observation.

The private two-host verification drives the native dashboard, real HOS
exporter and patched board with the same worker scope.

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --linux-ssh --linux-worker-overview --hc /absolute/path/to/hc \
  --ssh-host approved-linux-alias --agenttrail-cli /path/to/agenttrail/bin/agenttrail.mjs
```

### Focused native Map across an authenticated partition

A private Herdr App 0.1.21 window used the reviewed installed Agenttrail
mod and an isolated X11 display. A real OpenSSH route connected two
Linux hosts. The fixture separately verified the board's task binding,
worker reference, memory counter and observation time. The native
screenshots were inspected at each stage. The selected task displayed
`peer/t2` at 7.3 MiB while connected. The worker row disappeared during
the cut and returned at 7.2 MiB with a fresh observation for the same
worker after reconnect. The other task had no worker attribution.

Add the following options to the two-host replay to capture the focused
native Map and its separate board receipts. The app and display state
are temporary. Production peer enrollment remains open.

```bash
  --dispatch-remote-spawn --herdr-app /path/to/herdr-app \
  --agenttrail-mod /path/to/installed/agenttrail --display-tools /path/to/private/xvfb/usr \
  --map-output-dir /path/to/new/private-receipt
```

## Reproduce in a separate source worktree

Apply the patch from an Agenttrail checkout at `3785d4e`.

```sh
git apply --check /path/to/hos/docs/patches/agenttrail-0.4.1-hos-attribution.patch
git apply /path/to/hos/docs/patches/agenttrail-0.4.1-hos-attribution.patch
HOS_TEST_REAL_EXPORTER=/path/to/hos/scripts/hos-plan-attribution \
  node --test test/hos-attribution.test.mjs test/herdr-map.test.mjs \
    test/request-boundary.test.mjs test/plan-replacement.test.mjs
```

The optional exporter test uses a disposable Git repository, linked worktree,
and HOS assignment metadata to verify the complete path. The default tests also
exercise forwarded hook spoofing, revoked plan assignments and sibling boards.
The replacement test disables watcher events and verifies that repeated
same-mtime replacements and an update during a read reach the loopback board.

For an isolated UI evaluation, start the patched daemon on a free loopback port
with a trusted absolute exporter path. Use the patched Map mod from the same
source checkout in the evaluation layout and point it at that daemon. The
stock Map launch command starts the stock npm package.

```sh
node bin/agenttrail.mjs /path/to/canonical/hos-plan-worktree --no-open --port 15443 \
  --hos-exporter /path/to/hos/scripts/hos-plan-attribution --hos-task plan-ui-local
```

The upstream fixture suite passed 235 tests. A separate live loopback board and
isolated Chrome browser verified the `q8-config` detail against recorded HOS
assignment metadata. The workstation's HOS board on port 5331 then moved to the
patched daemon with `--hos-task q8-config`. The installed Map feed and renderer
accepted the same binding, and the mod loader check passed.

The HOS user unit uses `20-hos-attribution.conf` to select the patched daemon.
The workstation backup at `~/.local/state/hos/herdr-backups/agenttrail-attribution.NlxjcW`
holds the original `feed.js` and `graph.js`. Restore those two files, remove the
attribution override and reload the HOS Agenttrail user unit for rollback.
