# Supervisor failover (controller: `scripts/hos-supervisor`)

State: SQLite at `~/.local/state/hos/supervisor/supervisor.db` (0700 dir, 0600 file). One **logical** supervisor per
project (`HOS_SUPERVISOR_PROJECT`, default `default`) with `holder` (claude, codex, local-qwen4 ...), a monotonically
increasing `generation`, and a state machine `active -> handback_pending -> active`. Reports are durable rows keyed by
`(project, id)`; every mutation is `BEGIN IMMEDIATE` + a journal row.

| Command | Effect |
|---|---|
| `init --holder H` | create owner (generation 1) |
| `report --worker W --text T [--id ID]` | durable report; same id = no-op (duplicate prevention); works with no owner row |
| `inbox [--unacked]`, `ack ID --holder H --generation G` | acks are fenced and idempotent |
| `transfer --to H [--from H0] [--abort-handback]` | generation += 1; refused while a handback is pending unless `--abort-handback` (journals the cancelled target) |
| `handback --to H` / `claim --holder H` | old holder is fenced immediately; only the target may claim (generation += 1) |
| `check --holder H --generation G` | exit 0 only for the active holder at that generation, else exit 3 `FENCED:` |
| `signal --source S --kind K [--dedupe KEY] [--detail JSON]` | record a quota/API signal; kinds `quota_exhausted`, `quota_recovered`, `api_error`; repeating `(source, kind, dedupe)` is a no-op `{"duplicate": true}` |
| `signals [--source S] [--tail N]` | list the project's signals, newest last |
| `quota-status --source S [--max-age SECONDS]` | deterministic quota state from the signal log (default max age 21600 s) |

## Fencing in the HOS MCP server
`HOS_SUPERVISOR_ID` makes a `hos-mcp` server *managed*: `hos_spawn`, `hos_send`, `hos_cancel`, `hos_ack` run `check` first
and never reach `hc` when fenced; an unreadable store or a missing owner row also fences (fail closed). Read-only tools
are never fenced. A server adopts the current generation at startup if it is the holder; after a handback it calls
`hos_claim`. Without `HOS_SUPERVISOR_ID` the server is unmanaged (legacy behaviour).

## What cannot be fenced (explicit)
- Native terminal actions: `hc run/send/kill/attach` typed by a human or issued by an agent's own shell, Claude/Codex built-in
  shell tools, and any `hos` CLI call outside the MCP server. The controller fences only the managed HOS interfaces.
  Mitigation: a local fallback supervisor's permissions deny `hc` mutation outside HOS tools.
- Check-then-act window: the fence check and the `hc` call are separate processes, so one in-flight dispatch authorised just
  before a transfer can still execute (bounded to one action; every later call is fenced). Closing it would need `hc` to
  revalidate the generation at action time.
- `hos report` ids are random per call: a retried report can be stored twice (consumers dedupe by content/worker).

## Quota detection (F3)

Native quota-exhaustion detection via a durable **signal log** in the controller and thin **hook
adapters** — no terminal-screen parsing. A signal is a row `(project, ts, source, kind, dedupe_key,
detail)` where `source` names the producer (`claude`, `codex`, …) and `kind` is one of
`quota_exhausted`, `quota_recovered`, `api_error`. Every insert runs in `BEGIN IMMEDIATE` and journals
a row; a repeated `(project, source, kind, dedupe_key)` is a no-op returning `{"duplicate": true}`.
**Re-exhaustion:** because limits recur, `quota_exhausted` inserts fold a per-`(project, source)`
recovery epoch (the count of `quota_recovered` rows for that source at insert time) into the stored
key — plain key for epoch 0, `KEY#eN` for `N >= 1` — so repeats within one epoch still dedupe to one
row, while the same natural key after a recovery inserts a new row and `quota-status` reports the
re-exhaustion. `quota_recovered`/`api_error` keys are never folded.

`quota-status` is a **pure deterministic function** of the signals for one source: consider only
`quota_exhausted`/`quota_recovered` newer than `now - max_age` (default 21600 s), take the newest
(ties on `ts` broken by `id`), and report `exhausted` if it is a `quota_exhausted`, `ok` if a
`quota_recovered`, else `unknown`. `api_error` never changes the quota status. Output is
`{"source", "status", "signal_id", "since"}`.

### Claude Code hooks

`hos-quota-hook claude` reads one Claude Code hook payload (JSON) on stdin. It maps:

| `hook_event_name` | condition | signal |
|---|---|---|
| `StopFailure` | `error` in `{rate_limit, billing_error}` | `quota_exhausted` (dedupe `{session_id}\|{error}`) |
| `StopFailure` | any other `error` | `api_error` |
| `Stop`, `SessionStart` | claude `quota-status` is `exhausted` | `quota_recovered` (dedupe `{session_id}\|{event}\|{minute}`) |
| `Notification` | `notification_type` starts with `quota_auto_resume` | `quota_exhausted` (dedupe `{session_id}\|{notification_type}`) |
| (unknown) | — | ignored |

Add to `~/.claude/settings.json` (merge with existing `hooks`; do not overwrite other settings):

```json
{
  "hooks": {
    "StopFailure": [
      { "matcher": "rate_limit|billing_error",
        "hooks": [ { "type": "command", "command": "hos-quota-hook claude" } ] }
    ],
    "Stop": [
      { "hooks": [ { "type": "command", "command": "hos-quota-hook claude" } ] }
    ],
    "Notification": [
      { "hooks": [ { "type": "command", "command": "hos-quota-hook claude" } ] }
    ]
  }
}
```

### Codex snapshots

Codex has **no hook system** (app-server only), so snapshots are fed manually. Take an
`account/rateLimits/read` result from a codex app-server session and pipe it in:

```sh
hos-quota-hook codex < snapshot.json
```

`{"rateLimits": {"primary": {"usedPercent": 100, "resetsAt": 1796999999}, "secondary": {...},
"rateLimitReachedType": null}}` (or the same object without the `rateLimits` wrapper) is `exhausted`
if any window has `usedPercent >= 100` **or** `rateLimitReachedType` is non-null/non-empty; the dedupe
key is the string of the earliest `resetsAt` among exhausted windows (or `reached`). Otherwise, if
codex is currently `exhausted`, a `quota_recovered` is signalled. Missing/odd fields (numbers as
strings, nulls) are tolerated.

### The hook always stays out of the way

`hos-quota-hook` reads exactly one JSON document on stdin and **always exits 0, printing nothing** —
even on garbage input, an unknown mode, or a store error — because a hook must never block the agent.
It locates the sibling `hos-supervisor` next to itself and invokes it with `sys.executable`, so
`HOS_SUPERVISOR_STATE_DIR` is honoured through the inherited environment.

### Caveat (explicit, unverified)

It is **unverified whether `StopFailure` fires during Claude Code's interactive usage-limit wait
state.** The `Notification` `quota_auto_resume_*` event and statusline `rate_limits` are therefore
additional triggers, not replacements. Codex has no hook at all (app-server only), so its detection
depends on manually feeding `account/rateLimits/read` snapshots.
