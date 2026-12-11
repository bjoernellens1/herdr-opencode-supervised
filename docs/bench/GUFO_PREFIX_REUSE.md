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

Native Q8 measurements, production proxy identity checks, sustained agent-turn reuse
and cache behavior under contention remain pending.
