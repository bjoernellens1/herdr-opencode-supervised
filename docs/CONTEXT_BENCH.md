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

At this point, 512K agent-loop quality, compaction behaviour and NPU overlap still needed measurement.

## Production context decision, 2026-12-12

| Profile | Decision | Evidence |
| --- | --- | --- |
| Q4/MTP, 128K, one slot | Standard for everyday GPU work | An accepted Q4 implementation run took 337 s at 128K and 514 s at 512K. Both used less than about 35K working tokens. An earlier 512K attempt stalled. [Validation](VALIDATION.md) |
| Q8/MTP, 256K, one slot | Opt-in for Q8 work and larger contexts | The matched 256K single-slot finalist comparison recorded 10/12 accepts for each quantization. Q8/MTP took 205.73 s per accept and Q4/MTP took 136.26 s. The separate Q8 256K concurrency fixture passed all six turns. [Matched tasks](bench/Q8_TASKS.md) · [Sustained text](bench/GUFO_SUSTAINED_TEXT.md) |
| Q8/MTP, 512K, one slot | Reserved experiment for work that needs the extra context | The two-cycle verbatim-ledger control passed at 444,406 and 451,257 native prompt tokens, with 41.92 GiB available at the lowest sample. Earlier variants missed recall, source, or exact checkpoint formatting gates. [Verbatim ledger control](#verbatim-ledger-control) |

The passing 512K run completed with the 300-second native watchdog enabled
and retained RAM and SSD checkpoints disabled. Watchdog activation and
managed recovery have separate evidence. [Watchdog and recovery evidence](bench/GUFO_STALL_REPLAY.md)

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

### Two compactions in one 512K session

Add `--sustained --speculative mtp` to the reserved runner invocation. Use the same
512K one-slot Q8/MTP text candidate with its RAM and SSD checkpoint budgets disabled
and `HOS_GPU_STALL_TIMEOUT_MS=300000` in the private profile. The runner checks the
native watchdog argument against the selected service invocation.

The first phase records an approved decision and verifies it after native automatic
compaction. The second phase adds a new decision in the same OpenCode session,
fills it again, and verifies both decisions in order from the updated checkpoint.
Each live phase must send exactly one compaction request with 400,000–480,000
reported prompt tokens. Each recall must carry its required facts in the checkpoint
without the original approval or the raw decision update, and return exact JSON.
Both automatic compactions must complete in the exported session. The offline
fixture checks these transitions with synthetic provider usage.

Use the existing exclusive managed qualification wrapper, including its memory-floor
sampler and invocation-owned cleanup. Require memory to stay above the HOS floor,
the same invocation to serve both phases, and the managed GPU service, container
and port to release before the reservation ends. Record both phase results and
the sampler log with the cleanup result. The prior 512K MTP one-phase run spent
about four minutes in upstream requests. Allow about 8–10 minutes for the two phases
plus cold startup and release. The runner has a 15-minute turn budget.

On 2026-12-11, installed OpenCode 2.5.1 ran the managed Q8/MTP 512K
one-slot follow-up with RAM and SSD checkpoints disabled and the active
300,000 ms native stall watchdog. The same native session emitted both
automatic compactions at 443,046 and 448,116 input tokens. Both checkpoints
retained the expected facts, and both recall requests carried the approved
facts only through the checkpoint. The first recall matched all six facts.
The final JSON mismatched the `decisions` field. The recorded field-level
verdict does not identify which decision differed or whether its order changed.

The full run and cleanup took 9 minutes 46 seconds. Available RAM reached a
minimum of 37.58 GiB above the 16 GiB floor. The original host profile hash
matched, both managed backends unloaded, and the accelerator and agent leases
released.

A repeat on the same candidate completed both native automatic compactions at
444,492 and 458,248 input tokens. Both checkpoints passed the retention and
recall-input gates. Each final JSON contained all expected literal fact strings,
but both failed exact equality on `constraints` alone. Minimum sampled available
RAM was 35.38 GiB. Cleanup verified the unchanged host profile, unloaded backends
and released leases. The sustained acceptance gate remains open. The earlier
one-cycle pass remains valid for its measured scope.

On future `constraints` or `decisions` mismatches the receipt records the field
shape. For arrays it includes the entry count and up to eight one-based indices
of known values, using zero for unknown entries. This leaves answer text out of
the receipt. Exact parsed equality remains the acceptance gate.

### Explicit checkpoint ordering control

The two-cycle diagnostic can also run with `--ordered-checkpoint`. The user turns
give each constraint and decision an ordinal label and ask OpenCode to preserve
the label alongside the original value. The recall prompt asks for the values
in that order without supplying them. The fixture checks the label-value pairs
in both the exported checkpoint and the provider's recall request. It still
requires two native compactions, the measured occupancy, checkpoint-only
recall and exact JSON equality. The default fixture keeps its original prompts.

Use the same reserved 512K one-slot MTP profile and add `--ordered-checkpoint` to
the sustained run. A label failure identifies a checkpoint representation loss.
If labels survive but the answer differs, the field diagnostics show which
values the model rendered. A pass qualifies this explicit-order variant.
The offline native fixture proves the gates with scripted responses.

On 2026-12-11, installed OpenCode 2.5.1 completed the reserved
`--ordered-checkpoint` run on one Q8/MTP 512K slot. Both automatic
compactions finished without provider or CLI errors. Both stored checkpoints
and recall inputs retained the exact labels and facts, and both final answers
matched.

The first cycle met all its gates at 442,685 input tokens. The second
compaction received 333,134 input tokens and did not contain the exact
approval-update message. It missed both the occupancy and source gates. The
first cycle also emitted one post-compaction continuation that reached the
16,384-token output limit and took 134.33 seconds. This measured time gives
a specific target for shortening the next diagnostic while preserving the
compaction and recall budgets.

The reservation and cleanup took 12 minutes 59.61 seconds. Minimum sampled
RAM availability was 36.45 GiB against a 16 GiB floor. The original host
profile digest matched, the private drop-in and container were removed, both
managed units unloaded and all six checked leases were free. The exact recall
improvement applies to this labeled fixture. This run missed the full sustained
one-slot 512K qualification gate.

### Split one fill before the second compaction

Use `--split-second-cycle-fill` with `--sustained --ordered-checkpoint` on
the same reserved one-slot profile. The control replaces the fourth
110,000-word fill in cycle 2 with two 55,000-word fills. It preserves the
total filler, both approval messages, the original cycle-1 schedule, the
model and the exact gates.

The private native OpenCode 2.5.1 regression ran with a scripted provider and
a long first-cycle continuation. The original schedule compacted at 444,377
and 335,516 scripted prompt tokens and lacked the standalone approval
message in cycle 2. The split schedule compacted at 444,377 and 465,758
scripted tokens and preserved the standalone approval. Both exact recalls
passed. The scripted contrast establishes harness behavior for those inputs.

The reserved live split-fill run used OpenCode 2.5.1 and one Q8/MTP 512K
slot with RAM and SSD checkpoints disabled. The two native compactions
received 447,801 and 450,761 prompt tokens and passed the source checks,
including the standalone approval update in cycle 2. Both checkpoints
retained every required fact, both recalls used checkpoint facts only,
and both responses matched the exact JSON. There were no CLI or provider
errors.

The ordered representation check could not verify every literal label-value
pair in either stored checkpoint or recall request. This is a separate
finding from exact recall. The receipt contains the label checks and fact
verdicts. The full ordered qualification remains open.

The reservation took 11 minutes 31.48 seconds. Minimum sampled available
RAM was 37.43 GiB with a 16 GiB floor. Cleanup verified the original host
profile digest, unloaded both managed units and released all six checked
leases. The production selection remains Q4/MTP at 128K.

### Verbatim ledger control

Add `--verbatim-ledger` to the same reserved `--sustained
--ordered-checkpoint --split-second-cycle-fill` run. The two approval turns
ask for one verbatim plain-text ledger entry per line and forbid Markdown
on those lines. The facts, recall prompt, fill schedule and acceptance
gates stay the same.

Ordered receipts now give one verdict per expected label for the stored
summary and the forwarded recall checkpoint. `literal` meets the existing
substring check. `formatting_only` identifies the same pair on one line
after removing bullets, asterisks and backticks and normalizing
horizontal whitespace. `unpaired` means the label is visible without a
matched value. `absent` means the label was undetected. These verdicts
record no checkpoint text. The strict literal gates still determine pass
or fail. Older boolean-only receipts cannot distinguish these causes.

For a shorter diagnostic, use the same managed one-slot Q8/MTP 512K
service and reserve it through the same HOS experiment wrapper. Inside the
reservation, pass the wrapper's attested invocation ID and keep its memory
sampler running.

```bash
scripts/hos-bench-compaction --live --ledger-format-probe --speculative mtp \
  --candidate-invocation "$invocation" --opencode /absolute/path/to/real/opencode \
  --out /tmp/hos-q8-ledger-format.json
```

The probe declares 128K to OpenCode, leaves the model service at 512K and
runs one cycle with six 17,500-word fills and a four-minute budget. Its
receipt identifies the diagnostic and requires one native compaction at
65,000–115,000 measured prompt tokens, exact label retention and exact
checkpoint-only recall. If OpenCode compacts preemptively, the probe can
verify the exact approval turn at the start of the compacted user
transcript. The two-cycle 512K acceptance uses its own
400,000–480,000 token bounds and requires a separate run.

Add `--cap-ledger-probe-fill-reasoning` to isolate the time spent reasoning
about synthetic `Reply ACK` fill turns. The loopback relay adds Gufo's
`reasoning_budget_tokens: 128` only when the latest user message is the
exact synthetic fill and the request is in the fill phase. The receipt
records the requested cap overall and marks each modified fill request.
Approval, compaction, recall and full-window requests retain their original
bodies. This variant keeps the same short-probe acceptance gates.

On December 11, the first short host run reached its four-minute time budget.
Native telemetry showed a synthetic fill was still processing after the server
had generated over 13,000 tokens in total. The changed run capped five exact
synthetic fills, with 131 completion tokens reported on each. It completed one
native compaction at 71,661 prompt tokens. The stored checkpoint and forwarded
recall both contained all four literal label-value pairs. The checkpoint-only
recall matched all six facts. Available memory stayed above 41.90 GiB against
the 16 GiB floor. Cleanup verified the profile digests, unloaded both managed
backends and released the reservation. This qualifies the 128K-declared
format diagnostic on the one-slot 512K service.

On December 12, the full two-cycle verbatim-ledger run passed with managed
Q8/MTP at 512K and one slot. OpenCode 2.5.1 sent native compaction requests at
444,406 and 451,257 prompt tokens. Both source checks passed, including the
standalone approval update in cycle 2. The stored checkpoints and forwarded
recalls retained every literal label-value pair. The two checkpoint-only
recalls reproduced all six and all seven facts exactly, respectively.

RAM and SSD checkpoints were disabled. The native stall watchdog remained at
300 seconds. The reservation sampled at least 41.92 GiB available with a 16 GiB
floor over about 13 minutes. The original host and candidate profile digests
matched, the private drop-in was removed, both managed backends unloaded, and
all leases released. This qualifies the one-slot 512K verbatim-ledger workload.
Current concurrency qualification uses 256K.
[Historical 512K two-slot cold text results](bench/GUFO_TOKEN_COUNT.md#measured-two-slot-text-result)
