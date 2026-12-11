# GPU context benchmark (measured on host, Qwen4-35B-A3B Q4_K_XL, MTP, Gufo 0.41.0)

Harness: `hos experiment scripts/hos-bench-context --context N --fills ... [--disk-gib G --restart-recheck] --out F`.
Raw results: `docs/bench/`. Prompts are real HOS repository text with one needle at 50% depth.

| Context | Prompt tokens | Cold TTFT | Cold prefill | Warm TTFT (cached) | Needle |
|---|---:|---:|---:|---:|:--:|
| 131072 | 8K / 28K / 56K / 103K | 3.5 / 10.8 / 19.8 / 34.1 s | 2.3–3.0K t/s | 1.3 / 1.2 / 0.31 / 0.32 s | ok |
| 524288 | 28K / 110K / 227K / 354K | 12 / 37 / 82 / 136 s | 2.35–2.95K t/s | 0.6–1.2 s (≥99% cached) | ok |

524288, disk cache 64 GiB: load 22 s, peak GTT +41.8 GiB, MemAvailable drop 60 GiB (includes RAM cache),
GTT back to 0 after stop, 24 GiB on NVMe after the run. Decode at depth 108–170 t/s (300-token count task;
variable because MTP acceptance depends on output). After a full server restart the 354K prompt was
re-served with 264K tokens cached from disk: TTFT 58 s vs 136 s cold, answer correct.

Not yet measured: 1M, agent-loop quality at 512K, compaction behaviour, NPU overlap.

## Agent-loop comparison and default
Identical implementation task (see `docs/VALIDATION.md`): 128K finished in 337 s, 512K in 514 s, both accepted on the first
attempt with the working context under ~35K tokens. A first 512K attempt stalled (`docs/bench/stall-f3a-gufo.log`). Default
stays **131072**; 512K (`HOS_GPU_CONTEXT=524288`, RAM cache 12, optional disk cache) is for tasks that need >100K working
context. Do not run 512K unattended without the worker timeout; stall root cause is open.

## OpenCode V2 compaction retention

The fixture runs the installed OpenCode V2 CLI in a temporary project with temporary XDG
configuration, data, cache and state directories and a loopback OpenAI-compatible provider.
It uses the CLI's fixture home override without changing the environment's HOME. Pass the real
OpenCode executable to keep the isolation settings. The offline provider emits
synthetic usage to trigger native automatic compaction, with no inference backend or accelerator.

```sh
scripts/hos-bench-compaction --opencode /absolute/path/to/real/opencode --out /tmp/hos-compaction.json
HOS_TEST_OPENCODE=/absolute/path/to/real/opencode python -m unittest discover -s tests -p test_compaction_fixture.py -v
```

In the pinned v2.5.1 offline run, OpenCode recorded one completed auto-compaction. Its session
export retained the task ID, full Git revision and three exact constraints. The next provider
request carried those facts in the checkpoint, with the original user message absent, and the
answer matched the expected JSON. The regression fixtures also exercise a valid summary that
omits the revision and a malformed summary rejected by OpenCode. Offline token counts and
latencies describe the fixture. They carry no model-performance evidence.

### Reserved 512K GPU run

After other benchmarks release the GPU, use a private 512K Q8 candidate host configuration
with one session and vision disabled. DFlash2 is the default probe mode. For a matched MTP run,
set `GUFO_SPECULATIVE=mtp` in the candidate profile and pass `--speculative mtp` to the probe.
Keep the tested role-specific reasoning and set the candidate's cache policy explicitly.
In the reserved HOS experiment shell, pre-start the
candidate with the managed `hos-gpu.service` and the same absolute `HOS_HOST_ENV` available to the
service and fixture. Wait until it is ready, then record its current invocation and run the test.

```sh
env HOS_HOST_ENV=/absolute/path/to/private-q8-512k-host.env \
  scripts/hos experiment -- bash
# Inside the reserved shell, after the managed candidate starts and is ready:
candidate_invocation=$(systemctl --user show --value --property=InvocationID hos-gpu.service)
scripts/hos-bench-compaction --live --candidate-invocation "$candidate_invocation" \
  --opencode /absolute/path/to/real/opencode --out /tmp/hos-q8-512k-compaction.json
```

The fixture verifies the inherited GPU and experiment leases, the live invocation ID, the
candidate's service environment, actual speculation argument, reported Gufo properties and the HOS memory floor. It
repeats candidate and floor checks at the end. Service setup and teardown are owned by the
surrounding experiment. Keep the reservation until candidate cleanup completes.

The live path reads the configured model limits and compaction settings from
`hos gpu-profile --role implementer`. It forwards only the fixture's loopback inference
requests to the reserved Gufo server. The first turn establishes the facts, successive
bounded turns add synthetic history, and the final turn requires exact recall. The default
445,000 filler words are input units. Check the provider's actual prompt
tokens in the report. If the context stays below compaction or exceeds the supported
limit, record that attempt and adjust `--fill-words` on a separate reserved run.

A passing live result needs actual prompt usage over 100K, a completed native automatic
compaction, retention of all five facts in the stored summary and continuation, omission of
the original task message, and the exact answer. The report includes provider prompt, output
and cache tokens when available, first visible-token latency and request duration. This gate
measures how the selected model summarizes and resumes a session. The earlier direct API
retrieval fixtures measure access to facts still present in the raw prompt. Sustained agent-loop
quality, tool-output-heavy compaction and concurrent 512K admission require separate evidence.
