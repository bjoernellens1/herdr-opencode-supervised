# Q8/MTP SSD64 checkpoint restart

This smoke test qualifies one persisted checkpoint on the managed Q8/MTP
candidate. It uses Gufo 0.41.0, text-only 256K context, one slot, an 8 GiB fixed
RAM-cache cap and a 64 GiB SSD-cache cap. Two services process the same short
synthetic prefix with greedy generation and an exact JSON answer. A fresh SSD
namespace isolates the test from prior benchmark and production checkpoints.

## Dry preparation

Run in the HOS checkout. Choose a new private directory on the local SSD for the
later native run. Preparation checks the existing frozen profile, original GPU
launcher, and local Q8 shard metadata. It writes one plan file and starts no
processes that load a model.

```bash
umask 077
campaign="$HOME/.local/state/hos/benchmarks/q4-q8-agent-6c963df"
ssd_run="$HOME/.local/state/hos/benchmarks/q8-mtp-ssd64-001"
python3 docs/bench/gufo-ssd-restart.py prepare --campaign "$campaign" \
  --root "$ssd_run" --run-id q8-mtp-ssd64-001
```

The 64 GiB setting is a cap. The smoke writes only the small synthetic fixture's
checkpoint data. The report records allocated and logical bytes and filesystem
free space after each shutdown. Use `--floor-gib` during preparation if the host
configures a floor above 16 GiB. With the current Q8/MTP estimates the model,
fixed RAM cache, and minimum 16 GiB floor require 90 GiB available before start.

## Reserved native run

Once the GPU and NPU are available for this benchmark, run the two phases under
the same exclusive HOS reservation.

```bash
hos experiment --exclusive -- python3 docs/bench/gufo-ssd-restart.py run --root "$ssd_run"
```

The runner reuses the [private managed service harness](GUFO_STALL_REPLAY.md#reserved-managed-replay).
The first invocation primes the empty namespace, stops cleanly, and leaves its
checkpoint on disk. The second invocation mounts the same namespace and uses the
exact same request bytes and native rendered token count. The launcher checks the
live Gufo build, model, context, slot count, speculation mode, RAM and SSD flags,
and the actual private cache mount. It samples available memory through both
phases and verifies owned service cleanup. If the cold request or publication
fails, it records the result and skips the restart.

A pass requires distinct managed invocations, a cold request that reused zero
cached tokens, matching rendered input counts, the correct JSON answer in both
phases, verified cleanup and the memory floor, and a positive restored prefix with
Gufo's native `usage.gufo.cache_disk_hit` set to true. The report keeps request
and output hashes, cached and new prompt token counts, native TTFT when available,
and the invocation-scoped cache event counts. [Gufo 0.41 cache evidence](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/cache.md#observing-it)

Read `report.json`, `prime.json`, and `restore.json` in the private run directory.
The cache directory stays there for inspection. This run measures restart reuse
for one small checkpoint. Keep the 64 GiB candidate unless a representative
workload demonstrates a budget-driven eviction of a checkpoint that later needs
to be restored. Only then compare 64 and 128 GiB using matching requests,
retention policy, and SSD headroom, and report restore gains and the additional
allocated footprint. Metadata eviction, write-queue refusal, and missing journal
telemetry are separate outcomes.
