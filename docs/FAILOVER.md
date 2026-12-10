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
