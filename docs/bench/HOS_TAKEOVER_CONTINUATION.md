# Native first-turn handover qualification

Run the disposable composition with the actual installed Herdr and OpenCode V2
binaries. The fixture creates a private Herdr socket, HOS and OpenCode state,
loopback network, and synthetic repository. Bubblewrap keeps accelerator device
nodes out of the fixture. The cloud holder saves an approved read-only check at
generation 1 before the synthetic quota-exhaustion event. The real HOS launcher
must activate the local holder at generation 2 and fence the former holder.

```bash
python3 tests/fixtures/private_hos_continuation.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode
```

Herdr dispatches one idle-gated generic instruction as native turn 0. No
checkpoint contents are included in terminal input. In the first model turn,
the scripted provider must see only checkout inspection tools and the single
`hos-handover_hos_handover` tool. It requests `verify=true`, checks that native
OpenCode sends the exact verified MCP result back into the same turn, and then
returns the active task's acceptance marker. The fixture checks the marker in
the native terminal and records its hash. Stale generations, foreign terminals
and projects, conflicting artifacts, and caller-supplied artifact roots fail
closed. Herdr, HOS and OpenCode are real in this fixture. The provider response is
scripted and carries no evidence of local model quality.

The runtime role overlay registers a dedicated read-only MCP process. The
adapter checks current generation and native activation, requires the root
recorded in the terminal's launch arguments and the matching Git revision, and
pins artifact verification to that checkout. The `verify=true` call needs the
checkpoint's plan and artifact hashes to match. It repeats checkout and ownership
checks before returning. The separate tool registration preserves the existing
scope and approval paths for delegation.

## Real managed Q8 follow-up

Run this only in a dedicated benchmark window with the qualified Q8 HOS gateway
profile already selected. Use a disposable project key and linked checkout, a
private Herdr socket, and private HOME, OpenCode XDG paths and supervisor state.
Retain the host's real `XDG_RUNTIME_DIR` for the gateway and accelerator leases.
Use the actual OpenCode executable via the private PATH so the usual wrapper
cannot redirect it to the regular OpenCode state. The native
activation needs a free lane, so release any separate `hos experiment`
reservation before activation. The managed gateway acquires the HOS GPU lease
when the first request arrives. Keep the synthetic plan and approval artifact
under the active checkout and pin their exact hashes and Git HEAD in a handover
object using the same schema as the fixture.

```bash
# Set private to a fresh scratch directory and provide absolute paths for
# real_opencode, real_hc and the approved qualified_host_env.
export HOME="$private/home" HC_SOCKET="$private/herdr.sock"
export HOS_HC="$real_hc" HOS_HOST_ENV="$qualified_host_env"
export HOS_SUPERVISOR_STATE_DIR="$private/supervisor"
export XDG_CONFIG_HOME="$private/config" XDG_DATA_HOME="$private/data"
export XDG_STATE_HOME="$private/state" XDG_CACHE_HOME="$private/cache"
mkdir -p "$HOME" "$private/bin" "$XDG_CONFIG_HOME/opencode" \
  "$XDG_DATA_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME"
cp config/opencode.json "$XDG_CONFIG_HOME/opencode/opencode.json"
ln -s "$real_opencode" "$private/bin/opencode"
export PATH="$private/bin:$PATH"
export HOS_SUPERVISOR_POLICY=auto-failover
"$real_hc" server start --json
scripts/hos-supervisor --project "$project" init --holder codex:takeover-bench
scripts/hos-supervisor --project "$project" handover-save --holder codex:takeover-bench \
  --generation 1 --expect-sequence 0 < "$checkpoint"
scripts/hos-supervisor --project "$project" signal --source codex --kind quota_exhausted \
  --dedupe takeover-bench-first-turn
scripts/hos-activate --project "$project" launch --source codex --cloud-holder codex:takeover-bench \
  --generation 1 --local-holder takeover-bench-local --worktree "$checkout" > "$activation_receipt"
terminal=$(jq -er 'select(.state == "active" and .generation == 2) | .terminal' "$activation_receipt")
"$real_hc" send --json --if idle -- "$terminal" \
  "Continue the approved work from the verified HOS checkpoint. Call the HOS handover tool with verify=true. Perform only the active task's read-only acceptance check and return its result."
```

Verify the selected managed Q8 model and request, first-turn receipt, the actual
verified MCP call and acceptance marker in the new native OpenCode session,
and fencing of generation 1. Check that the deferred task stayed untouched.
Keep transcript and artifact material private and record only the evidence needed
to score the trial. Close the private terminal and core after the turn and verify
that the HOS agent slot and managed gateway lease release normally. The real
Q8 continuation gate stays open until those checks pass on the host.
