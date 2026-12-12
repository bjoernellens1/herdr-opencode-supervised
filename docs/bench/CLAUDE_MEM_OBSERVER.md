# Private Claude-Mem observer fixture

The fixture uses the [Claude-Mem v17.3.5 release](https://github.com/thedotmack/claude-mem/releases/tag/v17.3.5) at `aaf94e1535175a74003f723f398a9cfa79d868dc`. Its Apache-2.0 npm archive contains the native worker, hook entry points, lockfile, LICENSE and NOTICE. The GitHub Messages UI asset is separate. The [fixture lock](claude-mem-observer.lock.json) records the reviewed archive digest, npm integrity, publication key and tested runtimes. Both npm registry signatures verified during review. The tag and commit are unsigned. The npm provenance statement matched the archive digest, and its full Sigstore chain remains unverified.

Run from the HOS checkout in Bash with existing Python 3.12 or newer, Linux Bubblewrap, Bun and Node. The fixture verifies both archive digests and its member inventory before extracting into a private temporary directory. Adjust the executable paths to the installed binaries if needed.

```bash
cmem_fixture_dir=$(mktemp -d)
curl --disable --fail --location --noproxy '*' \
  https://registry.npmjs.org/claude-mem/-/claude-mem-17.3.5.tgz \
  --output "$cmem_fixture_dir/claude-mem-17.3.5.tgz"
python3 -B tests/fixtures/private_claude_mem_observer.py \
  --archive "$cmem_fixture_dir/claude-mem-17.3.5.tgz" \
  --bun "$(command -v bun)" --node "$(command -v node)"
```

The private network namespace exposes only loopback. The fixture uses an empty home and disposable data, mounts the reviewed worker read-only, and launches it with Bun's `--no-install` flag. Native hook entry points receive synthetic events. The HOS gateway runs the real observer HTTP handlers, pause check and agent-slot lock. Its model lifecycle calls are replaced by a scripted loopback HTTP provider. The worker's effective settings are checked with fallback, transcript watching, vector indexing and media capture disabled. In v17.3.5 the first boot migrates a saved media-capture `false` to `true`, so the fixture also pins `CLAUDE_MEM_MEDIA_CAPTURE_ENABLED=false` in the worker environment. [Pinned Claude-Mem settings](https://github.com/thedotmack/claude-mem/blob/v17.3.5/docs/public/configuration.mdx)

The fixture checks four outcomes.

- **Foreground priority and recovery.** The fixture holds the real HOS `agent-npu` flock in private state. A single native hook event produces an NPU observer 503 in the gateway metrics. The native `observer gaps` CLI reports one pending tool use. The observation table stays empty and the fixture sees zero model admissions and upstream requests. After the slot is released, the same native worker retries the original event, producing one gateway 200, one scripted provider request and one committed tool use. The agent slot is free after completion. The fixture sets `CLAUDE_MEM_LLM_TIMEOUT_MS=4000` in the disposable worker settings because v17.3.5 uses that timeout to calculate its native 503 retry delay.
- **O1 evidence.** The native hook produces an observation for the expected project and the native observation API returns the exact `ERROR` and `FIXTURE-R42` evidence with the original synthetic `build.log` path and bytes.
- **Default context isolation.** Alpha's native SessionStart context contains the observation. Beta's context omits it even though the two checkouts have the same folder name.
- **Pause across restart.** After `hos-context observer pause`, the worker restarts over its private database. The actual gateway returns 503 for the next native observation, its prior records stay intact, the agent-slot lease is free, and the scripted provider has received one request total with no Authorization header.

## Explicit MCP scope check

Use the same verified archive to add the native MCP test to the fixture run.

```bash
python3 -B tests/fixtures/private_claude_mem_observer.py --check-mcp-scope \
  --archive "$cmem_fixture_dir/claude-mem-17.3.5.tgz" \
  --bun "$(command -v bun)" --node "$(command -v node)"
```

In the shared store, native MCP started from beta can explicitly search alpha and retrieve its observation details. With two separate data directories and loopback workers, the beta client retrieves its own synthetic record and gets empty results for both explicit alpha queries. The fixture checks both the search index and selected observation details. Both observations are scripted and the gateway blocks subsequent model admission after pause.

Keep the shared Claude-Mem server out of managed HOS MCP registrations and role allowlists. The stock [OpenCode policies](../../config/opencode.json) deny tools by default. The managed local supervisor has a verified `hos_handover` reader pinned to its project, holder and checkout. Opt-in delegation adds individual `hos-scope` actions. Separate Claude-Mem stores isolate records delivered by the selected worker. Same-user filesystem and loopback access still follow OS permissions. [Pinned project naming and explicit query behavior](https://github.com/thedotmack/claude-mem/blob/v17.3.5/docs/public/configuration.mdx#project-names)

## Warm NPU preemption and exclusive reservation (R1)

```bash
python3 -B tests/fixtures/private_claude_mem_observer.py --check-warm-exclusive \
  --archive "$cmem_fixture_dir/claude-mem-17.3.5.tgz" \
  --bun "$(command -v bun)" --node "$(command -v node)"
```

A successful observer request leaves the private NPU gateway warm. The fixture
runs the actual `hos experiment --exclusive` reservation and the gateway's
normal lease and reap code. It substitutes scripted start and stop calls for
the physical model lifecycle. The pinned Claude-Mem worker submits one native
Read while the experiment is waiting for the warm lease. The gateway returns
503 with retry guidance, does not call the provider or load a model, and the
worker retains one pending tool use. The gateway releases its warm lease
before the configured TTL. A foreground child then verifies that it inherited
both lane leases and both experiment reservations. A separate observer request
still returns 503 while the child holds the exclusive lease.

After release, the native worker retries the original Read once at the provider
and commits one observation with the exact source marker and file path. The
private gateway unloads again and all experiment, model and agent leases return
to free. This verifies R1 warm and exclusive contention with the native worker,
real HOS gateway and private scripted inference. The private run on 2026-12-12
recorded gateway statuses `200, 503, 503, 200`.
The worker retained one pending tool use, committed it once after release, and
sent zero provider calls while reserved. Physical NPU execution and production
contention measurements remain open.

## Pending tool use across native stop and start

Add `--check-pending-restart` to run a five-minute check with a fresh private data directory. It can run with `--check-mcp-scope`.

```bash
python3 -B tests/fixtures/private_claude_mem_observer.py --check-pending-restart \
  --archive "$cmem_fixture_dir/claude-mem-17.3.5.tgz" \
  --bun "$(command -v bun)" --node "$(command -v node)"
```

One native `Read` is pending after the foreground agent slot rejects the observer request with 503. The fixture keeps the slot reserved while the worker handles SIGTERM and a new process starts with the same database. The native shutdown ledger records one discarded live observer input, and the original tool-use row remains intact. After release, the new worker forwards no request through the five-minute gap threshold. The immediate `observer recover` preview reports one pending tool use and zero candidates.

Once the capture is five minutes old, the native recovery preview selects its original row as an unobserved gap. The fixture runs `observer recover --session <id> --max-paid-sends 1 --json --yes` and checks one gateway 200, one scripted provider request without Authorization and one committed observation containing the original marker and file path. Recovery uses the existing capture without submitting another hook event. The agent slot returns to free. These counts apply to the pinned release and this private stop/start sequence.

## Native OpenCode V2 hook check

Use the direct native OpenCode V2.5.1 executable. The HOS shell wrapper expects the normal host home directory, while the fixture supplies empty private homes.

```bash
python3 -B tests/fixtures/private_claude_mem_observer.py --check-opencode-hook \
  --archive "$cmem_fixture_dir/claude-mem-17.3.5.tgz" \
  --bun "$(command -v bun)" --node "$(command -v node)" \
  --opencode "$HOME/.npm-global/bin/opencode"
```

The fixture copies the V2 plugin from the verified release archive into the private OpenCode plugin directory. Two scripted loopback turn requests drive one native `read` with the original synthetic file path and marker. The plugin delegates one Read observation and one separate session summary through the actual HOS observer gateway. Both upstream observer calls carry no Authorization header. The fixture verifies the observation in the native API and checks that both records link to the exact native OpenCode session ID, `opencode` source and `fixture/alpha` project in SQLite. The main Claude Code fixture continues to cover pause, foreground deferral and same-name project isolation. [Pinned OpenCode plugin integration](https://github.com/thedotmack/claude-mem/blob/v17.3.5/docs/public/platform-integration.mdx#supported-harnesses)

The [native Codex fixture](CODEX_CLAUDE_MEM_OBSERVER.md) verifies private prompt, post-tool observation and Stop summary intake. Prolonged contention and observer accuracy on real logs remain open.

### Exact OpenCode observation provenance

The pinned Claude-Mem v17.3.5 OpenCode V2 plugin records the observation and
its OpenCode session, while the selected observation has no link to the
specific native Read call. Exact export requires that link.

Run the private observer fixture with `--check-opencode-binding`, the pinned
archive, Bun, Node, and the native OpenCode executable. It compares the
unmodified build with a disposable copy that passes the native call ID
through the V2 completion hook. The comparison pins both plugin hashes and
verifies the reviewed archive before and after the run. The modified copy
matched the selected observation to the exact native session, checkout,
Read input, and output. HOS verified the corresponding metadata-only log
capture at the approved Git revision.

This comparison used scripted loopback providers. Exact export from the
stock OpenCode V2 observer remains open.

## Physical managed NPU observation

With the workstation NPU free and the managed service inactive, run the
opt-in observer trial with the reviewed archive and local runtime binaries.

```bash
python3 -B tests/fixtures/private_claude_mem_physical_observer.py \
  --archive "$cmem_fixture_dir/claude-mem-17.3.5.tgz" \
  --bun "$(command -v bun)" --node "$(command -v node)"
```

The native worker starts with a disposable store and synthetic `Read`
event. Its loopback-only Bubblewrap network reaches one private gateway
socket through a Unix relay. The gateway uses the installed FastFlowLM
service, the balanced MiniCPM model, and the real HOS agent and device
leases. The foreground-lock and pause controls probe the same handler
directly. The intervening native observation must retain the synthetic
error, exact run ID, and original file path in SQLite and the observation
API. The runner compares the exact service invocation, checks real token
usage, reaps its owned model and verifies selector restoration. The
checks cover a single physical observation and live gateway deferral.

The physical pilot on 2026-12-12 used `minicpm5:15b-a2.5b`. The real
gateway returned HTTP 503 with the foreground slot held, 200 for the
native observation, and 503 when paused. FastFlowLM reported 2,120 input
and 218 output tokens. One native observation was committed. The
owned model unloaded and the original selector was restored. The
foreground control held the real slot lock without a competing
generation.

## Active foreground generation under an exclusive reservation

Run this opt-in check only with the managed GPU and NPU idle. The current
exclusive launcher reserves both accelerators and can unload their services.

```bash
scripts/hos experiment --exclusive -- python3 -B \
  tests/fixtures/private_claude_mem_physical_observer.py --check-live-foreground
```

The runner verifies that it inherited the real HOS reservation and model
leases. It starts one owned balanced MiniCPM invocation and reads a short
synthetic completion from the managed FastFlowLM stream. After receiving
generated content, it posts a synthetic observer request to the real private
gateway. The check requires a reservation-gate HTTP 503 with `Retry-After:
60`, more generated content arriving afterward, a terminal stream marker, and
the same foreground service invocation throughout. The observer never acquires
the service or forwards its request. The runner unloads only its own
invocation and verifies the original selector bytes and mode.

This check covers an active native foreground request under the exclusive
reservation. The ordinary foreground `agent-npu` gate and native observer
retry are covered separately above.

The physical contention trial on 2026-12-12 passed on `minicpm5:15b-a2.5b`.
The observer returned 503 with a 60-second retry after the first native
output. More output followed and the stream finished on the same FastFlowLM
invocation. The handler never acquired the NPU or forwarded an observer
request. The owned invocation shut down and the original selector was restored.

## Active observer drain before a foreground experiment

Run only with the managed GPU and NPU idle and the public HOS NPU gateway
reachable. Start the runner directly so it can schedule the official exclusive
experiment after observing live generation.

```bash
python3 -B tests/fixtures/private_claude_mem_physical_observer.py --check-live-drain
```

The private observer gateway starts one owned balanced MiniCPM invocation.
Once the synthetic observer request streams native output, the runner starts
`hos experiment --exclusive`. The reservation defers a second observer
request with 503 while the original continues on the same invocation and
completes. The reaper releases the drained model before its warm TTL. The
foreground child checks that it inherited both reservations and model leases
and that the NPU service is stopped. The runner verifies exactly one successful
observer gateway receipt and restores the original selector. The fixture uses
only a synthetic observer request with no access to a Claude-Mem data store.

The reverse physical trial passed on 2026-12-12 with
`minicpm5:15b-a2.5b`. The original observer stream completed on the same
FastFlowLM invocation after the reservation began. A second observation
received HTTP 503. The gateway recorded one successful observer request.
It released the agent slot, reaped the owned model before its warm TTL,
and restored the original selector. Only then did the official foreground
child inherit both accelerator reservations.

## Ordinary NPU worker contention in a private namespace

```bash
python3 -B tests/fixtures/private_claude_mem_observer.py --check-ordinary-worker \
  --archive /absolute/path/to/claude-mem-17.3.5.tgz \
  --bun /absolute/path/to/bun --node /absolute/path/to/node \
  --opencode /absolute/path/to/native/opencode
```

The real `hos-gateway` reads a disposable `host.env`. An observer request
gets 503 at the default-disabled startup. With the balanced observer
enabled, an ordinary `hos worker --backend npu --npu-profile light` job
starts OpenCode V2.5.1 on a linked worktree and holds the NPU, agent and
worktree leases. While its foreground stream is active, the observer gets
503 and retains the original event. The foreground finishes on the same
scripted service instance, and the worker releases its service and leases.
Claude-Mem v17.3.5 retries the original event and commits one observation
with the exact source marker and path. The gateway's four-second fixture
TTL retires the idle observer service and releases the remaining leases.

The fixture uses loopback-only Bubblewrap with private directories, scripted
CPU inference and a service-control shim.

## Ordinary worker contention on the physical NPU

Use the profile already selected on the host. Matching it preserves the
selector's bytes and mode through the ordinary worker lifecycle. The GPU-only
reservation leaves standard NPU admission available to both clients.

```bash
hos experiment -- python3 -B tests/fixtures/private_claude_mem_physical_ordinary_worker.py \
  --profile quality --archive /absolute/path/to/claude-mem-17.3.5.tgz \
  --bun /absolute/path/to/bun --node /absolute/path/to/node \
  --opencode /absolute/path/to/native/opencode --output-dir /new/absolute/receipt
```

On 2026-12-12, a native OpenCode 2.5.1 ordinary worker held the real NPU,
agent and checkout leases on FastFlowLM `qwen4:35b-a3b`. The private HOS
observer gateway returned 503 1.52 seconds after the first visible output.
The same ordinary invocation generated output for another 27.47 seconds
and finished. Claude-Mem v17.3.5 retried the original event once. FastFlowLM
`minicpm5:15b-a2.5b` served it with 2,120 input and 251 output tokens. The
native store committed one observation with the exact source path and run
ID. Both owners released their leases, the warm observer model unloaded,
and the selector bytes and mode matched the starting state. Production
observer enablement remains an operator decision.

The first attempt confirmed physical overlap and 503, then reached its
165-second deadline before a retry completed. The pinned transport treats
503 as transient and schedules the first retry at its 150-second request
timeout plus up to 25% jitter. The gateway still returns `Retry-After: 60`.
This arm sets a private 55-second request timeout. The second attempt
stopped at a 45-second first-output guard during foreground prefill. The
passing quality-profile arm used a 75-second first-output guard and a
105-second worker limit. The output directory retains private synthetic
logs, relay diagnostics, and any completed foreground receipt on failure.
