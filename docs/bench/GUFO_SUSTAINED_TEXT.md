# Sustained two-slot Q8/MTP OpenCode text qualification

Run two independent OpenCode 2.5.1 text sessions with three paired turns each.
The first pair saves a marker buried in each session's archive. The second
pair records new revision codes and recalls the original markers. The third
pair recalls both values without either value appearing in the final prompt.
Each turn starts a fresh OpenCode process and resumes the same private session
from disk after the first turn. OpenCode uses a private configuration, with
reasoning and tools disabled for this controlled recall workload.

The first 256K live attempt used label-specific repeated archive records at
140,433–140,436 tokens. Both slots processed and the host retained 42.85 GiB
available, but one first-turn completion hit the 64-token cap while the other
stopped after two tokens. That attempt failed the pinned checkpoint gate. The
current fixture uses the same delimited archive padding in both sessions and
distinct buried markers, with a working depth just over 100K. It retains the
same exact-stop, no-cache and independent-history checks.

## Managed live run

Reuse the [Q8 two-slot cold-pair profile](GUFO_TOKEN_COUNT.md#two-slot-high-occupancy-pilot)
and its guarded managed launch. Select the same absolute private `HOS_HOST_ENV`
in the service and probe. The candidate uses the pinned Gufo 0.41.0 image and
verified Qwen4 Q8 shards from [GPU profiles](../GPU_PROFILES.md#q8-candidate).

```bash
HOS_GPU_QUANTIZATION=q8
GUFO_MODEL_REL=UD-Q8_K_XL/Qwen4-35B-A3B-UD-Q8_K_XL-00001-of-00002.gguf
GUFO_SPECULATIVE=mtp
HOS_GPU_CONTEXT=524288
HOS_GPU_SESSIONS=2
HOS_GPU_THINK=auto
HOS_GPU_VISION=0
HOS_GPU_CACHE_RAM_GIB=0
HOS_GPU_CACHE_DISK_GIB=0
HOS_MEM_FLOOR_GIB=16
```

Omit the dynamic RAM reserve. The temporary launch wrapper must run inside
`hos experiment --exclusive --`, verify the inherited accelerator and
experiment leases, require both managed backends off, and call the existing
HOS memory admission guard before starting `hos-gpu.service`. This profile's
90 GiB model and slot estimate plus the 16 GiB floor requires 106 GiB
available before launch. The wrapper owns the private service override and
should verify its owned invocation, unload and profile restoration during
cleanup. Use the same external memory monitor as the cold-pair run.

For the same working-context workload at 256K, set `HOS_GPU_CONTEXT=262144`
and pass `--context 262144` to the probe. The model and slot estimate is
74 GiB at 256K, so the 16 GiB floor requires at least 90 GiB available before
launch. HOS can require more based on site settings and reservations.

Once the owned candidate is ready, run inside that wrapper and keep the JSON
with the source revision, memory log, admission and service cleanup receipts.
The command inherits the wrapper's absolute `HOS_HOST_ENV`.

```bash
invocation=$(systemctl --user show hos-gpu.service --property=InvocationID --value)
timeout --signal=TERM --kill-after=10s 900s python3 -B docs/bench/gufo-sustained-text.py \
  --invocation "$invocation" --opencode /absolute/path/to/real/opencode > sustained-text.json
```

Each OpenCode turn must send the exact persisted user and assistant history in
one native request. Each native input count must be 100,000–160,000 tokens and
match terminal usage. Both completions must stop normally, report zero cache
reuse and return the exact reply for their own session. The three pairs each
need a native sample with both slots processing. The report includes observed
peak overlap occupancy, pending work, queue drain after each pair, the minimum
available memory against the configured floor, and private OpenCode state size
and temporary filesystem free space. RAM and SSD checkpoint settings are
verified from the managed process and its selected profile. Session identities
are recorded as digests.

This qualification measures sustained working-context recall with native
OpenCode and the reserved Gufo model. The [cold capacity](GUFO_TOKEN_COUNT.md#measured-two-slot-text-result),
production gateway sharing, compaction, reasoning-enabled task acceptance and
SSD prefix-reuse gates have their own workloads and receipts.

### Measured 256K result

On 2026-12-12 the balanced fixture passed all six turns on managed Q8/MTP
with 262,144 tokens per slot. Native token counts and terminal usage matched
on all turns at 104,443–104,550 input tokens. Both sessions returned all
expected replies with normal stops and zero cache reuse. Every pair overlapped,
then drained to zero processing slots and queued requests. The final pair
reached 209,099 active prompt tokens across both slots.

The fixture took 249.272 seconds and observed 43.50 GiB minimum available RAM.
An independent 247-sample host monitor observed 43.60 GiB minimum against the
16 GiB floor. The original host profile, GPU/NPU service states and all four
leases were verified after cleanup. The sustained 512K test remains open.

The private run receipt is `sustained-text.json` in
`q8-mtp-256k-sustained-text.cfiqmqlz/native-queue.KVv4Hk/` under the HOS
benchmark state directory. Its SHA-256 is
`f80019280d491df51d442303a2acd30a8015fc0e8c8651263e7cbdfe72489173`.

## Private scripted control

Supply the real OpenCode executable inside the isolated network namespace.
The provider runs on private loopback and generates deterministic test
streams. Its synthetic counts exercise the receipt gates.

```bash
bwrap --die-with-parent --new-session --unshare-pid --unshare-net --unshare-ipc \
  --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp --tmpfs /run/user \
  --setenv HOS_PRIVATE_NATIVE_OPENCODE /absolute/path/to/real/opencode \
  -- python3 -B -m unittest discover -s tests -p test_sustained_text_fixture.py -v
```
