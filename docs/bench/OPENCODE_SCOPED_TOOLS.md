# OpenCode V2 scoped delegation permissions

This fixture runs the installed OpenCode V2 CLI with the repository's local-supervisor
role, the real HOS stdio MCP adapter and ownership controller, a fake local provider,
and disposable native terminal receipts. The explicit test overlay is confined to the
fixture process. The installed role continues to use its existing read-only permissions.

The V2 `mcp.servers.hos-scope` registration uses `codemode: false`. Its role overlay
allows exactly four MCP actions with resource `*`:

- `hos-scope_hos_spawn`
- `hos-scope_hos_send`
- `hos-scope_hos_cancel`
- `hos-scope_hos_rebind`

OpenCode confines what the role can call. HOS independently enforces the project, native
terminal, owning generation, exact operator-approved action and action ledger when a
request crosses the MCP boundary. The fake provider attempts the following six cases.

| Request | Required result |
| --- | --- |
| Approved scoped send to a previously recorded HOS worker | One simulated native send and a stored turn receipt |
| Scoped send without an approval | HOS rejects the action |
| Scoped send at a stale generation | HOS rejects the generation |
| Unrelated MCP server's tool | OpenCode reports the tool unavailable and the canary remains absent |
| Global HOS claim | OpenCode reports the tool unavailable |
| Shell command | OpenCode reports the tool unavailable and the canary remains absent |

All requests must offer the same four scoped tools. Only the approved send runs a
simulated native effect. Spawn, cancel and rebind are checked for exposure in this
fixture. Their action-specific behavior is covered by the HOS controller and MCP tests.

## Run with an isolated Linux network namespace

Set `opencode_binary` to the actual installed V2 executable. This command uses
Bubblewrap and a private loopback network, HOME and temporary state. It requires no
credentials, model, accelerator or running Herdr instance.

```bash
opencode_binary=/absolute/path/to/opencode-v2-executable
bwrap --unshare-net --unshare-pid --die-with-parent --clearenv \
  --setenv PATH /usr/bin:/bin --setenv HOME /tmp \
  --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
  --symlink usr/bin /bin --proc /proc --dev /dev --tmpfs /tmp \
  --ro-bind "$PWD" /fixture --ro-bind "$opencode_binary" /opencode \
  /usr/bin/python3 /fixture/docs/bench/opencode-scoped-tools.py --opencode /opencode
```

Observed on OpenCode v2.5.1 with executable SHA-256
`68a16c6e3c1ee6d1872bfdc8d5f42aeedfed863cfff3fc4a69e895678d9e025b`.
The six cases each reached the fake provider, and only the approved send produced
a native receipt in the disposable HOS database.

Run the same command with `--strict-wire-fixture` to enable the private
OpenCode HTTP hook. The hook matches the primary `hos-gpu` request from the
local supervisor to the exact loopback Chat URL. It verifies all four tool
parameter schemas against the private MCP adapter and enables closed, strict
arguments for those declarations. [OpenCode native HTTP hook](https://opencode.ai/docs/build/plugins/server#native-http)

The paired runs each produced 12 requests over six cases. The default wire
sent `strict: false` for each managed tool. The hook sent `strict: true` and
`additionalProperties: false` with the original properties and required
fields. Each arm applied one approved fixture action and upheld five denial
cases. Live Gufo constrained decoding and trusted plugin installation remain
separate production qualification steps.

The managed launcher supports `HOS_OPENCODE_STRICT_SCOPED_GPU=1` for an
explicitly opted-in Q8 local supervisor with an approved worker checkout.
It audits the native launch reservation, effective OpenCode role and plugin
sources, and snapshots the exact four scoped MCP schemas. The separately
installed local plugin checks these pins before closing the arguments.
The HOS controller continues to approve and record every action. The flag
defaults to `0`. The live grammar fixture uses a private opt-in profile.

Run the private native activation fixture to verify launch, wire and receipt
behavior together. It uses real Herdr and OpenCode with a scripted loopback
provider and a private approved cancellation target.

```bash
python3 -B tests/fixtures/private_hos_strict_activation.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/opencode-v2-executable
```

Herdr 0.1.23 and OpenCode 2.5.1 activated generation 2 and carried the exact
four schemas on both requests in the first turn. The native MCP adapter
cancelled the disposable target, committed the approved receipt and fenced
generation 1. The fixture simulates inference and memory admission.

## Installed Gufo strict-tool acceptance

The installed `e956da6` runtime passed the strict Q8/MTP 256K one-slot trial.
An owner-only wire witness checked the actual OpenCode requests in an isolated
network namespace and preserved the original body bytes up to the installed
gateway. Both primary requests contained the four exact closed, strict MCP
schemas. One additional tool-free request generated a title. The real model
selected the exact approved cancellation, the MCP adapter committed one applied
receipt, and the native OpenCode turn displayed the receipt. The disposable
worker was the only target and no other action or report was written.

The live runner requires the already selected private profile and its SHA-256.
Use the trusted plugin directory beside the exact HOS launcher being tested.
The fixture never selects a profile. Its caller owns profile restoration.

```bash
python3 -B tests/fixtures/private_hos_strict_q8.py --approved-managed-window \
  --profile /absolute/path/to/selected-q8-profile.env --profile-sha256 "$profile_sha256" \
  --hc "$(command -v hc)" --opencode /absolute/path/to/opencode-v2-executable
```

The installed run released the GPU and agent leases and restored the original
Q4/MTP profile byte-for-byte. The default strict setting remained off.

## Approved native send

`--action send` uses the same strict wire and managed gateway checks with a
private scripted interactive worker. It seeds the worker's observed spawn
receipt. The supervisor makes one approved `hos_send` call with a harmless
marker. The worker must receive the exact marker once from the native supervisor,
and the durable receipt must identify that target and delivery turn. The final
OpenCode response must display the verified result.

```bash
python3 -B tests/fixtures/private_hos_strict_q8.py --cpu --action send \
  --turn-seconds 30 --hc "$(command -v hc)" --opencode /absolute/path/to/opencode-v2-executable
```

For the managed Q8 trial, use the existing reserved candidate-selection wrapper.
Run the installed-gateway command above with `--action send --turn-seconds 120`
and its selected profile digest. Require the fixture's GPU and agent lease-release
receipt, then restore and verify the original profile through the wrapper's
cleanup. The worker uses a scripted process during both versions of this test.

On 2026-12-11, installed HOS `3ebdee4` passed the managed send trial on
Q8/MTP at 256K with one slot. Both primary OpenCode requests carried all four
strict scoped tool schemas. The model selected `hos_send`, the approved worker
received one marker on native turn 0, and the ledger kept one applied action with
the correct target and exact payload digest. OpenCode displayed the verified
receipt. The probe observed zero other native or durable effects. The wrapper
completed in 53.53 seconds, released the GPU and agent leases, and restored the
Q4/MTP profile byte-for-byte. The disposable worker's prior spawn receipt was
seeded for this test.

## Native rebind after an approved abort

`--action rebind` starts the private native supervisor at generation 2. The
fixture seals a checkpoint, stages a handback and explicitly approves its
abort. The original OpenCode terminal then receives one turn asking it to
invoke `hos_rebind` with the generation returned by the abort. The scoped
adapter must bind generation 3 to the original activation, terminal and core.
The probe checks one durable binding and audit event, the unchanged checkpoint,
the former generation's fence and the exact visible reply derived from the
receipt. The private controller uses synthetic quota signals for this sequence.

```bash
python3 -B tests/fixtures/private_hos_strict_q8.py --cpu --action rebind \
  --turn-seconds 30 --hc "$(command -v hc)" --opencode /absolute/path/to/opencode-v2-executable
```

The CPU version uses the installed Herdr and OpenCode with scripted model
responses. For a real model selection and receipt-handling check, use the
managed command above with `--action rebind --turn-seconds 120` inside the same
reserved, already selected 256K one-slot Q8/MTP window used for send. The caller
verifies restoration of the original profile and the fixture verifies release
of its GPU and agent leases.

On 2026-12-11, installed HOS `3ebdee4` passed the managed rebind trial on
Q8/MTP at 256K with one slot. The model selected `hos_rebind` and OpenCode
displayed the exact committed result. The fixture recorded one rebind on the
same terminal, native core and process. The checkpoint verified, generation 2
was fenced and no other scoped action was observed. The wrapper completed in
43.25 seconds, released the GPU and agent leases, and restored the original
Q4/MTP profile byte-for-byte.

The [OpenCode MCP permission documentation](https://opencode.ai/docs/mcp-servers/#permissions)
describes direct tool action names and Code Mode configuration.
