# Herdr-core agents and the inference gateway

> Current development workflow: [AGENTS.md](../AGENTS.md). For installed Pi-only or mixed routing, use [SETUP.md](SETUP.md); older OpenCode examples below describe the legacy path. Managed projects use [SCOPED_DELEGATION.md](SCOPED_DELEGATION.md), not raw terminal actions to bypass approvals. Run only the relevant feature-specific validation.

Herdr-core (`hc`) owns agent orchestration: starting agents, the parent/child tree, messaging, attach/takeover. HOS adds what `hc` does not have: accelerator leases, model load/unload, OpenCode role permissions.

## Templates

`scripts/install.sh` copies `herdr/templates/*.md` into `~/.config/herdr-core/templates/` (existing files are kept). Roles: `implementer tester reviewer` (GPU), `explorer triage documenter` (NPU), `local-chat` (NPU), plus `supervisor-claude` / `supervisor-codex`.

The following legacy worker-template example uses the mixed OpenCode policy. On
a Pi-only host, submit a linked-worktree task with `hos assign --harness pi`, or
use the exact approved managed Pi spawn. Grant any writes by listing existing
files with `--pi-writable-file`. `local-chat` remains available for conversation.

```sh
hc run --bg --name impl --cwd /path/to/worktree implementer "Add the regression test. Report with hos report when done."
hc send impl "Preserve the existing API."   # steer
hc attach impl                              # human takeover (ctrl+\ detaches)
hc ls --all                                 # tree of every agent
```

Each template runs `hos agent --role R --backend B`: an interactive OpenCode terminal. Agents started from a supervisor terminal appear beneath it. `hos assign` (headless, lease held per turn) still works, and now registers as a child of the calling terminal (`--parent $HC_TERMINAL_ID --outlive-parent`) when started from one.

## No accelerator while idle

`hos agent` does not take a lease. Its OpenCode provider points at **hos-gateway** (`systemctl --user enable --now hos-gateway`), which listens on 127.0.0.1:18090 (GPU) and :18091 (NPU) and forwards to the model servers on 18080/18081:

- the first request takes the lease, checks memory, loads the model (serialized by the `model-start` lock);
- the model is unloaded `HOS_WARM_TTL` seconds (default 120, host.env) after the last request;
- `hos experiment` announces preemption by taking a per-accelerator reservation lock in `$XDG_RUNTIME_DIR/hos`. The gateway drains current requests and unloads idle warm models. New requests are refused on reserved lanes until the experiment exits.
- a reserved accelerator answers `503` + `Retry-After`; ten idle chats hold nothing;
- NPU requests select the profile from the request's model id; a switch is refused (503) while another profile is serving.

Closing a terminal, unloading a model and cancelling work are separate operations: `hc kill` closes the terminal, the TTL unloads the model, `hc interrupt` stops a turn.

A second writer in the same directory is refused (`hos` takes a per-worktree lock for `worker`, `chat` and `agent`).

## One local agent per accelerator, and how agents end

**Limit:** at most one local agent or worker per accelerator (the `agent-gpu` / `agent-npu` slot, a flock held for the life of the terminal, so an idle open agent still counts). `hos agent`, `hos chat`, `hos assign`/`worker` all take it; a second one fails with `BUSY ... one per accelerator` (exit 75). `hos agents` shows `agent slots: gpu=… npu=…`, and the MCP `hos_spawn` tool refuses up front when the slot is taken. GPU and NPU are independent, so one of each can run side by side.

**Sharing (opt-in):** use the documented HOS shared-worker route with compatible existing inference. Sharing preserves the managed server owner, admission and registration, reservation/preemption checks, and request drain; it is not an unlimited second accelerator. Unknown active request state is not idle. For current semantics and exact profile constraints see [RESOURCES.md](RESOURCES.md) and [SCOPED_DELEGATION.md](SCOPED_DELEGATION.md).

**Auto-close:** the delegation templates run `hos agent ... --exit-after-idle 300`. Once the agent has done real work (its lane was seen working) and has then been idle for 300 s, `hos agent` stops OpenCode, saves the agent's last answer to `~/.local/state/hos/results/<name>.md`, prints the answer and a resume hint (`opencode -s <session>`), exits 0 (so the parent gets Herdr's exit notice and the slot and worktree lock are freed), and removes its own terminal 60 s later (`HOS_AGENT_REMOVE_DELAY`). Read the answer with `hos result <name>` (MCP: `hos_result`). Any new request resets the timer; an agent that never did any work is not auto-closed. `local-chat` has no auto-close (you close it), and so does anything started without `--exit-after-idle` (env default `HOS_AGENT_IDLE_EXIT`). Idle is lane-level, which is exact because only one agent can be on a lane.

**Reporting back:** workers run `hos report "<message>"` to message only the agent that started them (it looks up its own terminal's parent in Herdr; no arbitrary `hc send`). It is the only `hos` command the base worker permission policy allows (GPU runtime profiles may additionally allow the fixed, repo-scoped `hos pr-read` operation; see GPU_PROFILES.md), shell metacharacters (`; & | > < $( \``) are denied after it. Re-run `python3 scripts/gen-opencode-config.py --install <live opencode.json>` to apply the policy to an installed config (it replaces only the `agents` section and keeps a `.bak`).

## Status

While `hos agent` runs in a terminal it reports OSC 7501 `working`/`idle` (app=hos) from the gateway's `/hos/status`, and `clear` on exit. This is **lane-level**: two agents sharing a lane see each other's activity. Permission prompts (`blocked`) are not reported yet.

## MCP tools for supervisors

`hos mcp` is a stdio MCP server (thin layer over `hc`): `hos_agents`, `hos_spawn` (template role + task, reports back to the calling terminal), `hos_send`, `hos_wait`, `hos_read`, `hos_cancel`, `hos_resources`.

```sh
claude mcp add --scope user hos -- hos mcp
codex mcp add hos -- hos mcp
```

## GPU role tuning and review dispatch

`hos gpu-profile` displays the host-wide GPU context and per-role step ceilings. The runtime injects a V2 overlay in agent/chat/worker modes; NPU step and compaction settings are not changed. See [GPU_PROFILES.md](GPU_PROFILES.md). Use `hos worktree REPO TASK --ref COMMIT` for the expected source revision. The MCP spawn tool accepts optional `expected_head` (full SHA + cwd) and rejects a mismatched checkout before starting an agent. The prompt also instructs the agent to verify the revision before searching.

## Measuring savings

The gateway appends one line per request (backend, seconds, prompt/completion/cached tokens when the model server reports usage) to `~/.local/state/hos/metrics.jsonl`; `hos stats [--json]` summarises it. Cloud-token savings are the local tokens a supervisor did not have to produce; compare with the supervisor's own usage report.

`hos telemetry` shows native Gufo readiness, slot occupancy, queue and first-token latency, decode rate, prompt and generated token counters, speculative acceptance, and available host memory in the HOS dashboard. `hos telemetry --json` exposes the same snapshot with separate Gufo and recent GPU gateway sections. The collector probes fixed loopback routes only when the managed GPU service is running. It excludes prompts, tool data and request identifiers and leaves unavailable values as JSON `null`.

Gufo counters and averages belong to the sampled server process and reset on restart. The recent gateway section counts its own recorded requests from the last hour, with a bounded log tail and a count of the records that included reasoning usage. Device losses reported by Gufo and request timeouts observed by the gateway have different scopes. Add neither to the other. The sampler discards native results if the managed service changes during collection. [Gufo 0.41.0 server metrics](https://gufo.blog/docs/0.41.0/server#metrics)

## ACP for external clients

`hos acp` is an ACP (v1) agent over stdio, backed by Herdr-core terminals: `session/new` records a session (`_meta.role` picks the template, default `HOS_ACP_ROLE` or implementer), the first `session/prompt` runs `hc run --bg <role> "<prompt>"`, later prompts are `hc send`, the turn ends when the worker stops working, new screen output is streamed as `agent_message_chunk`, `session/cancel` is `hc interrupt`, `session/load` reattaches to an existing session. The session id is the terminal name (`acp-xxxxxxxx`), so `hc attach <id>` takes over the same conversation. Output is terminal text, not structured tool events, and it does not use OpenCode's own ACP (`opencode acp` starts a private server, so it cannot be shared). Not run against a real ACP client or the ACP conformance kit yet.

## Verified live (2026-12-10, Strix Halo host, OpenCode 2.5.1, hc 0.1.23)

- `hos-gateway` started as a user unit; an idle gateway holds no lease; `/v1/models` is served without loading.
- A request through the NPU lane loaded the model on demand, recorded usage in `metrics.jsonl` (`hos stats`), and the model unloaded after the warm TTL (lease back to free).
- `preempt-npu` unloaded an idle warm model within seconds and made new requests answer 503 `Retry-After` until removed. (`hos experiment` writes the same flag; it was not run live because another owner held the GPU lease.)
- OpenCode with `OPENCODE_CONFIG_CONTENT` `providers.hos-npu.settings.baseURL` pointing at the gateway really goes through it: the override is deep-merged.
- `hc run --bg explorer "<task>"` starts `hos agent` in an hc terminal; instructions and task arrive as the first message, OpenCode answers via the gateway (35B NPU profile loaded on demand), and hc shows the agent `working`/`idle` from our OSC 7501 reports.
- `hos acp` drove that agent through two consecutive prompts of one session (the second turn reused the session).

Gotcha found live: hc's `status` is an object (`{"app":"hos","state":"idle"}`) for OSC-reporting programs, and an agent is `idle` while booting and before its first turn. Turn-end detection therefore waits until the agent has been seen `working` (or `HOS_ACP_START_GRACE`, default 60 s).

## Native subagent discovery

`hos-mirror` shows read-only follower terminals (`bg-...`, children of `HOS_MIRROR_PARENT`) for: Claude Code subagents and shells, **Codex subagents**, agy ACP workers and selected units. Codex subagents are recognised from their rollout files (`~/.codex/sessions/*/*/*/rollout-*.jsonl`, override `HOS_MIRROR_CODEX_SESSIONS`): the first record's payload has `thread_source: "subagent"` plus `parent_thread_id`, `agent_nickname` and `agent_role`; a file counts as active while it was written to within 5 minutes. Checked against 18 real subagent rollouts on this host (format of Codex CLI 0.173). These followers are **read-only views**: Codex and Claude subagents are internal threads, not terminals you can attach to and type into. Mirrors are only created and closed by hos-mirror itself.

## Not done / unverified

- `hos chat` still holds its lease for its whole lifetime; use `hos agent` for idle-friendly sessions.
- The Codex rollout format is undocumented and may change; the mirror ignores files it cannot parse.
- `hos acp` has not been run against a real ACP client or the ACP conformance kit; `hos experiment` was not run live against a warm gateway model on the GPU lane (its preempt flag was exercised by hand on the NPU lane).
- OpenCode's native `steer`/`queue` delivery was not exercised. Interactive agents are steered with `hc send` (typed into the live TUI, held back while a human is typing); `hos steer` on a headless `assign` worker still uses cancel-and-resume.
- OSC status is lane-level (agents sharing a lane see each other's activity) and `blocked` is not reported.
