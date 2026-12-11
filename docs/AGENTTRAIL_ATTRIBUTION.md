# Attribute an OpenCode session to a plan task

Run the read-only export against the worktree that holds the canonical plan.

```sh
scripts/hos-plan-attribution --repo /path/to/hos-plan-worktree --task plan-ui-local
```

The task needs a unique `{#id}` and an indented `by: <HOS assignment name>`. The export reads
only that assignment's JSON metadata. The assignment worktree must share Git's common directory
with the plan worktree. A different repository, ambiguous assignment or missing session fails
without producing a binding. The JSON result has `task_id`, `assignment`, `session_id` and
`agent`. It can include a completed or cancelled assignment when HOS recorded its session.
Use distinct assignment names for distinct runs. The export only describes the current record
for a name.

HOS can record the OpenCode session when a worker ends or an interactive agent captures its
final result. A running assignment may have no session in its metadata. The exporter reads
neither the OpenCode transcript nor task text to fill that gap. It writes no files and makes
no network requests.

Agenttrail 0.4.1 ingests session events on `/hook`. The shipped endpoint uses `cwd`, `agent`
and `session_id` to identify a run. The plan's `by:` field supplies the task label, and
reported file activity can associate a run with a component. The endpoint has no field that
joins a run to an explicit plan task ID. With a plan loaded, its path filter also excludes
sibling worktrees. The source at `3785d4e` documents `TodoUpdate` for run-local todos, which
still provides no mapping to a stable plan task ID. [Agenttrail ingest contract](https://github.com/sodiumsun/agenttrail/blob/3785d4e/docs/INGEST.md)

The export supplies the missing data interface for a consumer that supports explicit task
binding. The installed Map panel will continue showing the PLAN.md assignment label.
Live session-to-task rendering requires upstream support for the binding and for the
assignment worktree's scope.
