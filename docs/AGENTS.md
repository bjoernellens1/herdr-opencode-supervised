# Herdr-core agents and the inference gateway

Herdr-core (`hc`) owns agent orchestration: starting agents, the parent/child tree, messaging, attach/takeover. HOS adds what `hc` does not have: accelerator leases, model load/unload, OpenCode role permissions.

## Templates

`scripts/install.sh` copies `herdr/templates/*.md` into `~/.config/herdr-core/templates/` (existing files are kept). Roles: `implementer tester reviewer` (GPU), `explorer triage documenter` (NPU), `local-chat` (NPU), plus `supervisor-claude` / `supervisor-codex`.

```sh
hc run --bg --name impl --cwd /path/to/worktree implementer "Add the regression test. Report with hc send $HC_TERMINAL_ID when done."
hc send impl "Preserve the existing API."   # steer
hc attach impl                              # human takeover (ctrl+\ detaches)
hc ls --all                                 # tree of every agent
```

Each template runs `hos agent --role R --backend B`: an interactive OpenCode terminal. Agents started from a supervisor terminal appear beneath it. `hos assign` (headless, lease held per turn) still works, and now registers as a child of the calling terminal (`--parent $HC_TERMINAL_ID --outlive-parent`) when started from one.

## No accelerator while idle

`hos agent` does not take a lease. Its OpenCode provider points at **hos-gateway** (`systemctl --user enable --now hos-gateway`), which listens on 127.0.0.1:18090 (GPU) and :18091 (NPU) and forwards to the model servers on 18080/18081:

- the first request takes the lease, checks memory, loads the model (serialized by the `model-start` lock);
- the model is unloaded `HOS_WARM_TTL` seconds (default 120, host.env) after the last request;
- `hos experiment` drops `preempt-gpu` (and `preempt-npu` with `--exclusive`) in `$XDG_RUNTIME_DIR/hos`; an idle warm model is unloaded at once and new loads are refused until the experiment ends;
- a reserved accelerator answers `503` + `Retry-After`; ten idle chats hold nothing;
- NPU requests select the profile from the request's model id; a switch is refused (503) while another profile is serving.

Closing a terminal, unloading a model and cancelling work are separate operations: `hc kill` closes the terminal, the TTL unloads the model, `hc interrupt` stops a turn.

A second writer in the same directory is refused (`hos` takes a per-worktree lock for `worker`, `chat` and `agent`).

## Status

While `hos agent` runs in a terminal it reports OSC 7501 `working`/`idle` (app=hos) from the gateway's `/hos/status`, and `clear` on exit. This is **lane-level**: two agents sharing a lane see each other's activity. Permission prompts (`blocked`) are not reported yet.

## Not done / unverified

- MCP adapter (`hos mcp`) and an ACP gateway are not implemented.
- Discovery of Claude/Codex native subagents beyond the existing `hos-mirror` is not implemented.
- `hos chat` still holds its lease for its whole lifetime; use `hos agent` for idle-friendly sessions.
- The provider override in `OPENCODE_CONFIG_CONTENT` (baseURL → gateway) assumes OpenCode deep-merges provider settings; verify on a machine with the models installed.
- OpenCode's `steer`/`queue` delivery was not exercised; `hos steer` still uses cancel-and-resume, and `hc send` types into the TUI.
