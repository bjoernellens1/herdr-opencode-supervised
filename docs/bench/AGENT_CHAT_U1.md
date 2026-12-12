# Agent Chat loader review and U1 boundary

The review used Agent Chat 0.1.20 at `708d89e5d71b5e1c3f7eaaeddd50145946c86a08` with installed Herdr app 0.1.21 and `hc` 0.1.23. The public source archive had SHA-256 `d7fd542040edc7801944afbe8b66004141f7037606a1b62739c18dc1909a9cee`. The [pinned recipe](https://raw.githubusercontent.com/werlang/herdr-agent-chat/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/RECIPE.md) describes the native terminal attachment and interaction checks.

`herdr-app check /scratch/herdr-app-home/mods/agent-chat` passed in Bubblewrap with a read-only mod, private `HERDR_APP_HOME` and `USERPROFILE`, an empty process environment except fixture settings, loopback only, and no display or live core socket. The loader requires an absolute Git dependency cache home even for this mod. It warned about a stranded asynchronous host-module task during teardown. The version-matched loader covers the initial description and eager elements. Layout, later states and clicks still need a window test. Thirty-six upstream pure Node tests passed for pane visibility, pending message, session command, steer and OpenCode attach helpers. [Herdr app loader coverage](https://github.com/herdrdev/herdr-app/blob/v0.1.21/defaults/AGENTS.md)

| Managed HOS boundary | Pinned Agent Chat behavior |
| --- | --- |
| Target and owner | An explicit terminal prop selects its address. Otherwise the mod follows focus and can fall back to another live terminal. Send calls `hc send` for the address and Stop calls `hc interrupt`. The mod does not verify the HOS holder or generation. [Target selection](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/main.js#L287-L321) · [Send](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/main.js#L1829-L1886) · [Interrupt](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/main.js#L2410-L2427) |
| Transcript and session | The local OpenCode reader invokes `sqlite3 -readonly` on `~/.local/share/opencode/opencode.db`. HOS V2 uses `~/.local/share/hos/opencode-v2/opencode/opencode.db`, and the local `sqlite3` executable was absent. The reader prefers a recorded session ID and can fall back to title and working-directory matching. [Native transcript lookup](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/opencode-transcript.js#L70-L116) · [HOS data layout](../CONTEXT.md#31-memex-raw-evidence-and-accounting) |
| Model, launch and approval | OpenCode model switching invokes the native model endpoint. A fresh switch can create a session, terminate the TUI and reopen it on that session. Quick approval sends terminal keys, and blocked-reply paths can use `hc send --force`. These paths have no HOS approval or lease check of their own. [Model switch](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/main.js#L4551-L4645) · [Approval keys](https://github.com/werlang/herdr-agent-chat/blob/708d89e5d71b5e1c3f7eaaeddd50145946c86a08/mods/agent-chat/main.js#L2865-L2961) |

Keep the managed session in the [native `hc` terminal](../CONTEXT.md#5-native-herdr-app-mods). The available HOS activation fixture already supplies a private core socket, owner and generation, and scripted provider. A U1 window test needs a disposable app home and display, an explicit fixture terminal and owner pin, and a reviewed path that keeps model switching, launch and quick approval out of the acceptance flow. The installed host has Xwayland but no Weston for the upstream headless sandbox. Then verify one UI Send and one UI Stop on the same live native session, one provider submission, and unchanged owner and provider routing. [Version-matched headless sandbox](https://github.com/herdrdev/herdr-app/blob/v0.1.21/scripts/sandbox) · [HOS private activation fixture](../../tests/fixtures/private_hos_activation.py)

The installed OpenCode 2.5.1 interrupt endpoint takes a session ID and an
optional resume flag. Its coordinator interrupts the execution active for
that session at delivery time. An earlier status read leaves room for the
turn to change. Native ACP cancellation is tied to a prompt owned by its own
ACP instance. HOS Herdr workers run separate standalone instances, so that
cancellation cannot address their in-flight turns. A managed Chat Stop
needs an interruption operation that checks the expected execution as part
of delivery to the verified worker instance.
[Pinned interrupt contract](https://github.com/anomalyco/opencode/blob/d98c6c183c72d0f9aa66108721b2a27c04936df2/packages/protocol/src/groups/session.ts#L802-L824) ·
[Pinned ACP prompt cancellation](https://github.com/anomalyco/opencode/blob/d98c6c183c72d0f9aa66108721b2a27c04936df2/packages/cli/src/acp/turn.ts#L427-L445) ·
[Pinned standalone instance ownership](https://github.com/anomalyco/opencode/blob/d98c6c183c72d0f9aa66108721b2a27c04936df2/packages/cli/src/services/standalone.ts#L17-L55)

## Exact Stop in an owned ACP session

```bash
python3 -B tests/fixtures/private_managed_acp.py \
  --opencode /absolute/path/to/opencode
```

In the private OpenCode 2.5.1 fixture, `hos-managed-acp` owns the native session
and serializes prompts over a private pipe. A Stop is bound to the broker
invocation, worker, native session and execution. The broker sends
`$/cancel_request` with that execution's JSON-RPC prompt ID. The fixture
observes the exact cancelled reply and a disconnected provider request.
The broker waits for the private child and its process group to retire before
admitting another prompt. A new child resumes the same native session. An old
or duplicate Stop leaves the next prompt running. An uncertain reply or
forced retirement seals the broker against new prompts.

The HOS parent owns authorization and configuration. It must pin the live
Herdr core and terminal, checkout and revision, selected role, and verified
provider route. Before delivery it reserves one approved action through the
supervisor ledger. Bind the operation kind, broker invocation, worker, native
session and execution ID into the approved payload. Also bind the prompt hash
for Send. Replay uses the original ledger receipt. An uncertain delivery
requires reconciliation. The app can call an adapter under that boundary
while the parent retains the broker pipe.

The broker fixture uses an explicit synthetic worker address and a loopback
provider. The separate parent fixture binds that broker to a real private
Herdr core and live terminal, and reserves Send and Stop through the real
supervisor ledger.

```bash
python3 -B tests/fixtures/private_managed_acp_parent.py \
  --opencode /absolute/path/to/opencode --hc /absolute/path/to/hc
```

The parent fixture verifies that a stale owner, altered text and replayed
actions reach no broker delivery. The approved Stop resolves after the exact
native reply and retirement. A deliberately lost Stop receipt leaves the
action uncertain and fences retry and owner transfer. Both turns use the
same native OpenCode session and verified terminal address. The terminal is a
passive anchor in this fixture.

## Private Agent Chat window acceptance

```bash
python3 -B tests/fixtures/private_agent_chat_managed_acp.py \
  --herdr-app /absolute/path/to/herdr-app --hc /absolute/path/to/hc \
  --opencode /absolute/path/to/opencode --mod /absolute/path/to/mods/agent-chat \
  --display-tools /absolute/path/to/display/usr --output-dir /new/absolute/receipt
```

The display tool directory contains `bin/Xvfb` and `bin/xdotool`. The
fixture checks the pinned Agent Chat source hash and the exact installed
Herdr and OpenCode versions. It launches a private app window with software
rendering and uses a test-only adapter to deliver actions through the real
supervisor ledger and managed broker.

Real pointer clicks sent and stopped turn A, sent turn B, and replayed the
old Stop. The provider disconnected A. B stayed active after the replay and
returned the expected reply. The original Herdr core, terminal, process and
OpenCode session stayed live. The run recorded three broker dispatches and
two scripted provider requests. The receipt and screenshots show the exact
tested sequence. The production panel still needs the operator approval,
status and provider wiring exercised here by the private adapter.
