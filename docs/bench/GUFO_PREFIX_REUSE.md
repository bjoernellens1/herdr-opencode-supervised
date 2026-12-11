# Gufo prefix reuse qualification

The fixture compares terminal native `timings.cache_n` and `timings.prompt_n` on
Gufo v0.41.0. These are reused input tokens and newly processed prompt tokens. The
report preserves the counts, the full usage prompt count, and any accounting difference
between them. Missing counters appear as JSON null. It checks matching terminal
telemetry and waits for the SSE end marker. [Gufo cache checks](https://gufo.blog/docs/0.41.0/cache#checking-reuse)

The fixed `hos-prefix-v1` conversation uses a synthetic catalog and the supplied
run ID. Only the request body digest, synthetic client label, counters and case outcome
are recorded. The twelve requests run in this order.

| Cases | Evidence |
|---|---|
| Cold bypass | Client A sets `cache_prompt: false`. Gufo can still capture the result. |
| Same-session prime and replay | Client A sends identical request bytes twice with reuse enabled. |
| Shared prefix | Client B sends the same history with a different final user message. A successful prefix hit shows reused tokens and new prefill work. |
| Four paired variants | Client A refreshes the exact warm control before changing one tool description, response schema value, system prefix or reasoning effort. The report gives the measured count differences for each pair. |

Each request sets `cache_persist: false` and caps generation at 16 tokens. The
fixture measures prompt reuse. Output task quality is a separate gate. A changed
setting can leave earlier checkpoints reusable, so the report retains the actual
count deltas. A pass requires complete counters, zero reused tokens on the bypass,
reuse on the exact replay, and shared-prefix reuse with new prefill in client B.

Client A and B use distinct source sockets bound to `127.0.0.2` and `127.0.0.3`.
The probe connects to a single explicit loopback port and never forwards an identity
header. The test server confirms the two source peers. Before interpreting the live
cross-client result as backend identity evidence, verify that Gufo sees both peers.
A container proxy may map them to the same address. [Gufo client address rules](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/server.md#lifecycle-and-limits)

```sh
python3 -m unittest discover -s tests -p 'test_gufo*.py' -v
```

The CPU fixtures use disposable localhost servers. They check exact request order,
identical replay bodies, distinct source peers, one changed setting per pair, and
missing, zero, conflicting or truncated terminal telemetry.

## Later native replay

Run within a reserved qualification window for a pre-started Gufo v0.41.0 backend
with a qualified RAM-cache budget and disk caching disabled. Choose a new run ID for each replay on the same
loaded server. The prefix contains that ID so earlier runs cannot supply the entire
fixture. The probe stops at the first missing or unusable measurement. It performs
no service or accelerator lifecycle operations.

```sh
python3 docs/bench/gufo-prefix-reuse.py --port 18080 --run-id q8-prefix-001 \
  > /tmp/hos-q8-prefix-001.json
```

Native Q8/MTP at 256K with an 8 GiB RAM budget completed all 12 counted cases.
Exact replay reused 2,981 tokens. The separate client reused 2,048 tokens. In
this fixture, changing the tool description or system text reused zero,
changing the schema reused 2,048, and changing medium to high effort reused
2,981. Production proxy identity and cache behavior under contention remain open.

## Interleaved native OpenCode sessions

On 2026-12-11, a reserved Q8/MTP service with one 256K slot, an 8 GiB RAM
budget and SSD caching off served two isolated OpenCode V2.5.1 sessions. The
fixture alternated four turns per session. Every reply matched the expected
acknowledgment or that session's own synthetic marker. The two cold requests
reported zero reuse. The six warm requests reported 10,089–10,470 cached
tokens, equal to 99.62–99.64% of their prompts. The lowest available memory
was 54.84 GiB against a 16 GiB floor. Mean cold time to first visible text was
7.697 s and median warm time was 0.979 s. The warm prompts had different
conversation histories and this timing comparison is observational.

The first scorer used a 16-token limit from the raw prefix fixture and
rejected these agent responses. The private evidence includes an independent
rescore of the Gufo completion usage against both sessions' stored cache
totals. The reserved service unloaded. Two follow-up runs stopped on exact
reply failures, one on the first acknowledgment and one on turn five after
three verified warm cache hits. Longer OpenCode task repeatability remains open.

A four-request follow-up used the installed HOS gateway on Q8/MTP 256K with
fixed 8 GiB RAM caching and disk caching off. Each request had 2,996 prompt
tokens. The bypass reported zero cached tokens, the prime and exact replay
reported 2,996 each, and a second loopback client sharing the prefix reported
2,048. All four body-free gateway receipts matched native Gufo exactly. The
same gateway and GPU invocations served the batch, both managed backends
unloaded and the original Q4/MTP profile was restored. The client addresses
identify the requests at the gateway. Gufo receives the gateway connection.
Per-client isolation and attribution upstream remain separate checks.

### Gateway session attribution

Private loopback capture on OpenCode 2.5.1 found four headers that held the
exact native session ID on every turn, including resumed turns in two sessions
using the same checkout and profile. The GPU Chat Completions gateway records
`reported_opencode_session_sha256` when `x-opencode-session`,
`x-opencode-session-id`, `x-session-affinity`, and `x-session-id` each occur
once and agree on a bounded native ID. The digest is SHA-256 of the session
ID's ASCII bytes. It can be joined to the known session ID locally without
writing the raw ID to gateway metrics.

The field is caller-reported diagnostic data. A loopback client can supply
these headers. HOS leaves the field absent when any header is missing,
duplicate, malformed, or conflicting. Cache measurements remain independent
of attribution. A reported zero remains zero, and an absent cache counter
remains absent. The digest serves only to join diagnostic records.

An isolated CPU fixture verifies per-turn attribution and measured-zero,
missing-counter, and conflicting-header cases with installed OpenCode and a
scripted provider.

```bash
python3 -B tests/fixtures/private_opencode_session_wire.py --opencode /absolute/path/to/real/opencode
```

### Installed Q4 gateway smoke

On 2026-12-11, installed HOS `3ebdee4` and OpenCode 2.5.1 passed four
interleaved turns across two standalone sessions in the same disposable
checkout. The managed one-slot Q4/MTP text candidate used a 128K context and
4 GiB fixed RAM cache with SSD cache disabled. All replies matched their
exact benchmark markers. The gateway attributed each receipt to the native
session digest. Both first turns reported zero cached tokens. Both resumed
turns reused 3,538 of 3,562 prompt tokens (99.33%), matching OpenCode's
recorded cache reads. Sampled available RAM stayed at or above 66.37 GiB
with a 16 GiB configured floor. The smoke and cleanup took 39.16 seconds.
The GPU unloaded and the original profile and gateway configuration were
restored. Longer concurrent workloads remain a separate check.

For a repeat, use the existing managed-candidate procedure to select and later
restore the temporary Q4 profile. The gateway needs ownership for demand startup.
Run from an idle window outside an exclusive experiment while the candidate is
selected. Use a fixed 1–8 GiB RAM budget with dynamic and SSD caching off.

```bash
profile=/absolute/path/to/selected/profile.env
checksum=$(sha256sum -- "$profile" | cut -d' ' -f1)
python3 -B tests/fixtures/private_opencode_managed_cache.py \
  --opencode /absolute/path/to/real/opencode --profile "$profile" --profile-sha256 "$checksum"
```

The fixture checks the selected profile, owned Gufo invocation, native session
receipts, memory floor and GPU release. `--scripted` uses a private loopback
provider for the missing-versus-zero receipt control.

### Sustained installed Q8 gateway trial

Use the installed demand-start window with a temporarily selected private
Q8/MTP profile at 256K, one text slot, fixed 8 GiB RAM cache and SSD cache off.
Both services must select the same explicit `HOS_HOST_ENV`. The fixture takes
the HOS agent lease and samples the same gateway and GPU invocations, their
active and queued counts and the memory floor throughout the turns. It waits
for managed unload and verifies GPU lease release. The benchmark window owns
temporary profile selection and restoration. Verify the original profile
after removing the temporary service overrides.
[Managed gateway ownership](GUFO_MANAGED_Q4_SHARING.md)

```bash
profile=/absolute/private/selected-q8-mtp.env
checksum=$(sha256sum -- "$profile" | cut -d' ' -f1)
python3 -B tests/fixtures/private_opencode_managed_cache.py \
  --opencode /absolute/path/to/real/opencode --q8-sustained \
  --profile "$profile" --profile-sha256 "$checksum"
```

The two private OpenCode sessions alternate eight turns each. The actual
terminal prompt count must reach 32,000–65,000 tokens on every turn. Both
cold turns must record zero cached tokens and two advancing native prefill
frames before visible output. Every resumed turn must recover its own exact
marker and reuse at least 95% of its prompt, with matching Gufo timing,
gateway receipt and OpenCode cache counts. The fixture relay forwards the
native stream and session aliases through the installed gateway and stores
only numeric evidence and session digests. Missing native progress or timing
data remains visible as missing. This controlled trial uses reasoning off
and no tools. The generation window is capped at 180 seconds. Demand-start
and idle unload keep their separate managed bounds.

```bash
python3 -B tests/fixtures/private_opencode_managed_cache.py \
  --opencode /absolute/path/to/real/opencode --scripted --q8-sustained
```

On 2026-12-11, installed HOS `3ebdee4`, managed Gufo 0.41.0 and OpenCode
2.5.1 passed all 16 live turns with the selected 256K Q8/MTP profile. Each
cold prompt contained 50,419 uncached tokens and reported four advancing
native prefill frames. Both eight-turn sessions returned their own exact
markers throughout. All 14 resumed prompts reused at least 99.95% of their
tokens. Gufo, the installed gateway and OpenCode agreed on every warm count.
Minimum available RAM was 41.40 GiB. The run and cleanup took 115.31 seconds.
The model unloaded, GPU ownership released and the original Q4/MTP profile
and gateway configuration were restored.

## Fixed RAM cap versus dynamic reserve

Start with one pair at 256K, one text-only Q8 slot, SSD caching disabled, and
identical request bytes. The fixed arm caps RAM checkpoints at 8 GiB. The dynamic
arm uses Gufo's available-memory reserve with a starting target of 16 GiB. The
reserve permits the capacity to vary with available host RAM. The floor applies to
both arms. Use `--floor-gib` to raise it to match a higher configured floor.
MTP is the default frozen candidate. Use `--speculative dflash2` for a separate pair
with DFlash2 held constant. [Gufo 0.41 RAM cache modes](https://gufo.blog/docs/0.41.0/cache#ram)

Dry preparation only reads the frozen profile files and writes a new private
pair directory. It records the request hashes and the exact start-memory
requirements derived from HOS admission. The current model, context and cache
estimates require 90 GiB fixed and 82 GiB dynamic under MTP, or 92 GiB and 84 GiB
under DFlash2, when the common floor is 16 GiB.

```bash
umask 077
campaign="$HOME/.local/state/hos/benchmarks/q4-q8-agent-6c963df"
pair="$HOME/.local/state/hos/benchmarks/q8-mtp-prefix-budget-001"
python3 docs/bench/gufo-prefix-budget.py prepare --campaign "$campaign" \
  --root "$pair" --run-id q8-mtp-prefix-budget-001 --speculative mtp
```

Once other accelerator work has finished, start each arm in a separate exclusive
HOS reservation with a fresh foreground server. On hosts where Gufo needs a
qualified `CONTAINERS_CONF_OVERRIDE`, export the same established value for both
arms. The launcher checks the inherited reservations and startup admission. It
samples host `MemAvailable` every 250 ms and stops its owned foreground process if
sampling fails or observes a value below the floor. It verifies cleanup before
publishing a usable arm report. Run the second arm after the first command exits.

```bash
hos experiment --exclusive -- python3 docs/bench/gufo-prefix-budget.py run-arm \
  --root "$pair" --arm fixed
hos experiment --exclusive -- python3 docs/bench/gufo-prefix-budget.py run-arm \
  --root "$pair" --arm dynamic
python3 docs/bench/gufo-prefix-budget.py compare --root "$pair" > "$pair/comparison.json"
```

Each arm runs four requests from the existing fixture: cold bypass, prime,
byte-identical replay, and the same prefix with a changed final user message.
Before generating from each unique request body, the native `/input_tokens`
endpoint measures the rendered prompt. The terminal stream must agree with that
count. The two arms must agree on each request hash and count. The native cache
and prefill counters supply the observed reuse. The comparator refuses an arm
with cached tokens in its cold bypass or an unverified floor. It retains a warm
or shared prefix miss as a measured result. It reports per-case wall time and
native TTFT differences when Gufo provides TTFT. Native peer attribution and
capacity or eviction under controlled memory pressure still need separate
qualification. Keep SSD off in this pair and size persistent SSD separately from
post-restart reuse and footprint evidence. [Gufo rendered-token API](https://gufo.blog/docs/0.41.0/server#endpoints)

### Resident cache capacity comparison

Use `--pressure` during pair preparation to select 29 counted requests per
arm. The fixture primes the target catalog, displaces the active slot with an
unrelated short request and confirms an actual RAM restore. It then admits 24
roughly 3,000-token catalogs that differ near the start of the system prefix.
After another unrelated request displaces the active slot, it replays the
identical target bytes. SSD caching remains off. The paired manifest freezes
all request hashes for both arms.

```bash
umask 077
campaign="$HOME/.local/state/hos/benchmarks/q4-q8-agent-6c963df"
pair="$HOME/.local/state/hos/benchmarks/q8-mtp-prefix-pressure-001"
python3 docs/bench/gufo-prefix-budget.py prepare --campaign "$campaign" \
  --root "$pair" --run-id q8-mtp-prefix-pressure-001 --speculative mtp --pressure
hos experiment --exclusive -- python3 docs/bench/gufo-prefix-budget.py run-arm \
  --root "$pair" --arm fixed
hos experiment --exclusive -- python3 docs/bench/gufo-prefix-budget.py run-arm \
  --root "$pair" --arm dynamic
python3 docs/bench/gufo-prefix-budget.py compare --root "$pair" > "$pair/comparison.json"
```

A capacity difference requires cold fills and warm RAM controls in both arms,
verified native RAM budgets, fixed-arm byte evictions that freed memory during
the fill window, and near-cold target reprocessing only in the fixed arm.
Warm controls and the dynamic replay must restore at least 95% of the target
prompt from RAM. A record-limit event or missing differentiating evidence makes
the result inconclusive. The runner retains measured reuse, timings and
capacity events in either case. It adds no external CPU memory load and stops
starting requests if available memory falls within 8 GiB of the hard floor.
This comparison measures resident cache capacity. Gufo's response to external
memory pressure near the reserve boundary is a separate measurement.

On 2026-12-11 both Q8/MTP arms completed all 29 requests. The fixed arm
reported 34 byte-limit evictions, freeing 1,458,370 unique bytes in the fill
window. The final target retained 2,984 of 2,991 prompt tokens on fixed and
2,991 on dynamic, so the capacity comparison was inconclusive. Minimum
available RAM was 53.58 GiB on fixed and 50.11 GiB on dynamic. This load
showed no meaningful target reuse loss on the 8 GiB fixed profile.
The 8 GiB fixed candidate also passed the 16-turn installed OpenCode trial
above. Keep that fixed candidate. An independent Q8/MTP SSD trial at the
64 GiB cap restored 2,820 of 2,828 prompt tokens after a managed restart.
It recorded a native disk hit and no budget eviction. Keep the 64 GiB SSD
candidate and revisit 128 GiB if representative workloads show eviction that
reduces reuse. This decision leaves the installed Q4/MTP profile intact.
