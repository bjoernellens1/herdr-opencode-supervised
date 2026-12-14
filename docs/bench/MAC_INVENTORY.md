# MacBook inventory and qualification preflight

This procedure records the inputs to `#mac-inventory` in the [HOS plan](../../PLAN.md#mac-node).
The target is a MacBook Pro with M5 Pro and 24 GB unified memory. Check the actual chip,
memory, and macOS build before choosing a runtime artifact. Apple sells multiple M5 Pro
memory configurations. [Apple specifications](https://support.apple.com/en-ph/126318)

## Record the authorized target

Run the inventory from the HOS checkout on the approved Mac using an existing native
arm64 Python. The helper calls stock macOS inventory commands and reads executable
availability and visible Python package versions. It issues no network requests and
starts no model, service, or third-party executable.

```bash
python3 -I -B docs/bench/mac-inventory.py --hos-revision "$(git rev-parse HEAD)" > mac-inventory.json
python3 -I -B -m json.tool mac-inventory.json
```

The JSON contains hardware family and memory bytes, macOS version/build, the public HOS
commit, executable availability as booleans, and version identifiers. It omits hostnames,
serial numbers, account names, machine IDs, local paths, and raw command output. Review the
JSON before attaching it to GitHub. Keep raw logs, if needed later, in the private run folder.

Use the existing installation's reported versions for `hc`, OpenCode, oMLX, and llama.cpp.
`hc -V`, `opencode --version`, and `llama-server --version` are version probes on those
installed tools. For an oMLX app build, read the version in the existing bundle's Info pane.
For a source Core ML runtime, use its reviewed public commit. Record the values with repeated
`--runtime-version RUNTIME VERSION` options. Use the version identifier or numeric build
number, such as `--runtime-version hc 0.1.23` or `--runtime-version llama-server 10210`.
A tool on `PATH` or a Python package visible to this interpreter
establishes availability only. Record the actual runtime's versions when its Python environment
differs. Metal and Core ML are part of the recorded macOS build. ANE placement is a separate
measurement. [oMLX install and runtime requirements](https://github.com/jundot/omlx/blob/9f86abb63f5c23066933cc9a96e0f35e4b3c40c7/README.md#install)

## Reviewed source pins

Use these public revisions as review inputs. The later benchmark receipt should record
the actual binary build, graph variant, selected files and verified SHA-256 values.

| Candidate | Reviewed source |
| --- | --- |
| Qwen3.8-35B-A3B Distill 2-bit MLX | `19a2cbf35254f146df4eb5e1d8917cb9bcdabd7f`. [Conversion files](https://huggingface.co/nvythong/Qwen3.8-35B-A3B-Distill-mlx-2Bit/tree/19a2cbf35254f146df4eb5e1d8917cb9bcdabd7f) |
| Qwen3.8-35B-A3B Distill Q2_K GGUF reference | `b1f9d1dcc3de8aa867669b0ab919384aeeb9b8d5`, `Qwen3.8-35B-A3B-Q2_K.gguf`, published SHA-256 `a738c481e78099626bc43a9d4e5e0478266ab7bab5a788225da61310a1dd24dc`. [File metadata](https://huggingface.co/empero-ai/Qwen3.8-35B-A3B-Distill-GGUF/blob/b1f9d1dcc3de8aa867669b0ab919384aeeb9b8d5/Qwen3.8-35B-A3B-Q2_K.gguf) |
| Primary Core ML Qwen3.5-2B | `a5c0fe1d22f1bb00a19ff8e05d60d3fd07b30d74`, four-chunk model, compiled 2048-token limit documented. [Conversion card](https://huggingface.co/mlboydaisuke/qwen3.5-2B-CoreML/blob/a5c0fe1d22f1bb00a19ff8e05d60d3fd07b30d74/README.md) |
| Gemma 4 E2B Core ML challenger | Main four-chunk graph `42673d74618367f8d90243a157b17db50ea29fdc`. Three-chunk `n1024` graph `b4a4eef77ce185d74b55f59be96bee840f53bb63`. [Conversion card](https://huggingface.co/mlboydaisuke/gemma-4-E2B-coreml/blob/42673d74618367f8d90243a157b17db50ea29fdc/README.md) |
| LFM2.5-350M Core ML lightweight comparison | `383cd7f00f06bbd962d03068f3413f675999f9cc`. [Conversion card](https://huggingface.co/mlboydaisuke/lfm2.5-350m-coreml/blob/383cd7f00f06bbd962d03068f3413f675999f9cc/README.md) |
| Runtime references | [oMLX release candidate](https://github.com/jundot/omlx/commit/9f86abb63f5c23066933cc9a96e0f35e4b3c40c7), [llama.cpp build 10210](https://github.com/ggml-org/llama.cpp/releases/tag/b10210), [Core ML runtime snapshot](https://github.com/anubis770/coreml-llm/commit/930f45aa63490a0bf49e59fd1558254ec1d07cb7) |

The published Q2_K repair benchmark used llama.cpp build 10210, 32K context, and one slot.
It reported 28.6 seconds median and 6/6 repairs with reasoning off, then 64.0 seconds
and 5/6 with reasoning on. In the separate vague-prompt case, the fast profile emitted a
tool call in 6/12 attempts. Keep these conditions attached to the reference result.
The published benchmark identifies the GGUF source and variant. Verify the chosen file
hash before claiming an exact artifact match. [Pinned benchmark measurements](https://github.com/DG1001/local-agentic-coding-24gb/blob/345edc29b9030784bb941cbedc38c1d706dd2926/results/measurements.json)

The pinned MLX config declares 2-bit groups of 64, 262144 nominal positions and one MTP
layer. No tensor name in its index identifies an MTP head. Start the qualified comparison
with speculation off until a compatible drafter is verified. Record oMLX's effective native
kernel path and keep distributed inference disabled for the single-Mac measurement.
[MLX config](https://huggingface.co/nvythong/Qwen3.8-35B-A3B-Distill-mlx-2Bit/blob/19a2cbf35254f146df4eb5e1d8917cb9bcdabd7f/config.json),
[MLX tensor index](https://huggingface.co/nvythong/Qwen3.8-35B-A3B-Distill-mlx-2Bit/blob/19a2cbf35254f146df4eb5e1d8917cb9bcdabd7f/model.safetensors.index.json),
[oMLX runtime and kernel notes](https://github.com/jundot/omlx/blob/9f86abb63f5c23066933cc9a96e0f35e4b3c40c7/README.md)

Gemma's card lists 1024 positions for `n1024` and 2048 for `main`. Both pinned configs
declare 2048. Verify the loaded graph's actual limit before choosing the common prompt
and generation budget. Use the vendor graph files needed for the selected mode. Published
ANE throughput includes measurements from other devices and graph variants. Core ML's
public `.cpuAndNeuralEngine` option admits CPU and ANE execution. Use platform profiling
to establish placement on the Mac. [Gemma `n1024` config](https://huggingface.co/mlboydaisuke/gemma-4-E2B-coreml/blob/b4a4eef77ce185d74b55f59be96bee840f53bb63/model_config.json),
[Gemma `main` config](https://huggingface.co/mlboydaisuke/gemma-4-E2B-coreml/blob/42673d74618367f8d90243a157b17db50ea29fdc/model_config.json),
[Apple compute units](https://developer.apple.com/documentation/coreml/mlcomputeunits/cpuandneuralengine.md)

## LFM Core ML load check

On 2026-12-12, a private trial on the 24 GiB Apple M5 Pro ran macOS
27.2.1 build `26B131` and Apple Swift 6.4.2. The trial verified all
12 files in the pinned LFM2.5-350M snapshot. The 844,243,968-byte weight
matched SHA-256 `7c8fdbdae27808c26bb067e2c267aa8aee85cf153bb903ece94175623ee3650e`.
Both Swift products built from the pinned runtime and resolved dependency
versions. [Model metadata](https://huggingface.co/api/models/mlboydaisuke/lfm2.5-350m-coreml/tree/383cd7f00f06bbd962d03068f3413f675999f9cc/model.mlmodelc/weights?expand=true) · [Swift dependency lock](https://github.com/anubis770/coreml-llm/blob/930f45aa63490a0bf49e59fd1558254ec1d07cb7/Package.resolved)

| Private trial | Outcome |
| --- | --- |
| `ane-residency-gate --chunks model` | Zero operations returned. The helper treats this as a failed audit. |
| `coreml-llm-smoke`, CPU and ANE allowed | Core ML failed while building the execution plan for `model.mil`. Framework code 0, underlying code `-14`. |
| Same prompt and 64-token cap, `LLM_LFM2_USE_CPU=1` | The CPU-only control reached the same execution-plan error before generating text. |

Process sampling observed Apple's ANE compiler validating the graph during
the failed CPU-and-ANE load. Neither mode reached prediction. The placement
audit yielded no device assignments. The host had Command Line Tools without
`xctrace`, and `powermetrics` required elevated access. Native pressure was
normal and swap usage was 1,055.44 MiB before and after the trial.
The model processes exited. Runtime streaming, tool calls, physical ANE
inference and concurrent GPU use remain open.
[Core ML compute-unit configurations](https://developer.apple.com/documentation/coreml/mlcomputeunits) · [Apple runtime profiling](https://developer.apple.com/videos/play/wwdc2022/10027/)

### Synthetic ANE platform control

On the same Mac, a 9.3 KB Core ML neural network applied a centered
3 × 3 convolution with gain two and ReLU to an all-ones tensor of shape
`[1, 16, 64, 64]`. Both the CPU-only and CPU-and-ANE controls produced
all 65,536 expected values. The model SHA-256 was
`23c3cfb052517347cd1096891e0440870aadcb7dd4990ed4e92f4ba2b826cce4`.

The public compute plan preferred the CPU for both layers in the CPU-only
control and the ANE for both layers in the CPU-and-ANE control. Sampling
the owned inference processes observed the ANE request submission
`ANE_ProgramSendRequest` and completion callback `syncFrameDone` in the
CPU-and-ANE run. The CPU-only sample showed neither. Native memory
pressure was normal and existing swap usage was unchanged after the
control. [Apple compute-plan interpretation](https://developer.apple.com/documentation/coreml/mlcomputeplan-1w21n/deviceusage/preferred)

This qualifies the Mac's Core ML CPU and ANE prediction paths on the
synthetic graph. The pinned LFM failure above remains unresolved.
The pinned Qwen3.5-2B conversion uses all four `.mlpackage` chunks, the FP16
embedding sidecar, and a separate tokenizer. Its dedicated
`Qwen35Generator` matches that layout. The general smoke loader expects
the different `model_config.json` and `hf_model` layout. [Pinned Qwen conversion](https://huggingface.co/mlboydaisuke/qwen3.5-2B-CoreML/blob/a5c0fe1d22f1bb00a19ff8e05d60d3fd07b30d74/README.md) · [Dedicated generator](https://github.com/anubis770/coreml-llm/blob/930f45aa63490a0bf49e59fd1558254ec1d07cb7/Sources/CoreMLLLM/Qwen35Generator.swift)

### Qwen3.5-2B load and memory guard

The private Swift adapter used the pinned `Qwen35Generator` and the
four-chunk Qwen3.5-2B INT8 conversion. It verified 13 model files, totaling
2,900,459,908 bytes, and three tokenizer/configuration files from
`Qwen/Qwen3.5-2B@15852e8c16360a2fea060d615a32b45270f8a8fc`. Each source
chunk's checked cache tensor shape includes a 2,048-position dimension.
[Pinned conversion files](https://huggingface.co/mlboydaisuke/qwen3.5-2B-CoreML/tree/a5c0fe1d22f1bb00a19ff8e05d60d3fd07b30d74/qwen3_5_2b_decode_chunks) · [Pinned tokenizer files](https://huggingface.co/Qwen/Qwen3.5-2B/tree/15852e8c16360a2fea060d615a32b45270f8a8fc)

With the GPU benchmark idle, native pressure was normal and the
system-reported free-memory percentage was 52%. Core ML converted each
`.mlpackage` to a local compiled bundle in under 0.1 s. The four-chunk
CPU-and-ANE load took 8.589 s. The smoke used a short text prompt and a
16-token output cap. The runtime streamed three native token IDs before
the safety controller terminated its own process at 10.0 s, when macOS
pressure rose to warning and the reported free-memory percentage fell to
40%. Existing swap usage stayed at 1,055.44 MiB. The three IDs were
`11751`, `13`, and `198`. The process exited at the warning guard with
no rerun. CPU-and-ANE was the requested mode. The run ended before a
per-device execution sample could be collected. The complete smoke,
ANE placement for this model and safe-tier admission remain open.

### Smaller Qwen3.5 Core ML candidate

Pin the Apache 2.0 Qwen3.5-0.8B MLKV conversion at `82700f499b705c64c594c42deff684ec0321bcce`.
The runtime-compatible `qwen3_5_0_8b_decode_chunks_mlkv` directory contains
four model packages and one embedding sidecar. The publisher lists 13 files
totaling 1,261,991,992 bytes, about 56% smaller on disk than the tested 2B
conversion. The three separately pinned tokenizer and configuration files
total 12,827,598 bytes. The earlier smaller LFM bundle failed during Core ML
execution-plan construction. These file sizes describe storage.
[Pinned 0.8B conversion tree](https://huggingface.co/mlboydaisuke/qwen3.5-0.8B-CoreML/tree/82700f499b705c64c594c42deff684ec0321bcce/qwen3_5_0_8b_decode_chunks_mlkv) · [Pinned 0.8B tokenizer files](https://huggingface.co/Qwen/Qwen3.5-0.8B/tree/2fc06364715b967f1860aea9cf38778875588b17)

Use the reviewed runtime at `930f45aa63490a0bf49e59fd1558254ec1d07cb7`
with `Qwen35MLKVGenerator.Config.default0_8B`. The code resolves the MLKV
directory explicitly and configures 2,048 positions with CPU and ANE allowed.
The publisher's separate monolithic 128-position package uses an older layout
that the pinned `Qwen35Generator` rejects. Verify the four selected chunks,
their embedding sidecar and the tokenizer against the immutable repository
metadata. Point `setModelFolder` at the private directory before loading.
[Pinned MLKV loader](https://github.com/anubis770/coreml-llm/blob/930f45aa63490a0bf49e59fd1558254ec1d07cb7/Sources/CoreMLLLM/Qwen35MLKVGenerator.swift) · [Retired monolithic layouts](https://github.com/anubis770/coreml-llm/blob/930f45aa63490a0bf49e59fd1558254ec1d07cb7/Sources/CoreMLLLM/Qwen35Generator.swift)

Once native pressure is normal, use the existing private Core ML guard for
one short source-based prompt and a 16-token generation cap. Score the exact
visible reply independently and sample the owned process for ANE prediction
while it generates. Record the loaded graph, compiled context metadata, timing,
memory pressure and swap. Stop the owned run at the existing warning guard.
The read-only review selected and pinned the candidate. Model loading,
placement and task acceptance remain pending.

#### Guarded fallback smoke

Run the pressure-only check on the Mac before preparing any transfer:

```sh
python3 docs/bench/mac-mlkv-smoke.py preflight
```

Exit 75 means the native guard denied admission. Prepare artifacts only
after a successful check and operator approval. [The file manifest](mac-mlkv-pins.json)
lists the exact repository revision and relative path for every model and
tokenizer file. Place the two trees in separate private directories. Each
Hugging Face path is obtained from the corresponding immutable revision's
`resolve/<revision>/<path>` endpoint. The fixture has no downloader.

Build [the Swift fixture](mac-mlkv-smoke.swift) as `hos-mlkv-smoke` in a
private copy of the exact CoreMLLLM source. Ensure its existing
`Package.resolved` and cached dependencies match the pinned source. The
reviewed checkout resolves Swift Transformers 1.3.0 at
`b38443e44d93eca770f2eb68e2a4d0fa100f9aa2`. Copy the Swift source into
`Sources/HOSMLKVSmoke/main.swift`. Add this product and target to the
respective `Package.swift` arrays:

```swift
.executable(name: "hos-mlkv-smoke", targets: ["HOSMLKVSmoke"]),
```

```swift
.executableTarget(
    name: "HOSMLKVSmoke",
    dependencies: ["CoreMLLLM", .product(name: "Tokenizers", package: "swift-transformers")],
    swiftSettings: [.swiftLanguageMode(.v5)]
),
```

Build that single product using the private offline cache. Set
`private_package` to the canonical path of the copy before running this
command. Stop if the pressure guard fails or dependencies cannot resolve
from the verified cache.

```sh
python3 docs/bench/mac-mlkv-smoke.py preflight &&
/usr/bin/sandbox-exec -p '(version 1) (allow default) (deny network*)' \
  /usr/bin/xcrun swift build --package-path "$private_package" \
  --disable-sandbox --only-use-versions-from-resolved-file --jobs 2 -c release --product hos-mlkv-smoke
```

The outer macOS sandbox denies networking for the build. SwiftPM's nested
manifest sandbox was rejected on the M5 Pro, so the build uses the outer
sandbox for isolation and resolves the pinned dependencies from its private
offline cache.

With other accelerator benchmarks idle, use the executable just built and
an unused evidence directory with an existing parent. Set `model_dir`,
`tokenizer_dir` and `evidence_dir` to the selected private directories.

```sh
python3 docs/bench/mac-mlkv-smoke.py run \
  --model-dir "$model_dir" --tokenizer-dir "$tokenizer_dir" \
  --runner "$private_package/.build/release/hos-mlkv-smoke" \
  --evidence-dir "$evidence_dir"
```

The guard checks pressure before reading the inputs and while copying
them into its private scratch directory. The isolated child checks the four
freshly compiled packages, loads the private tree, and runs an offline
prompt with a decoy value and a 16-token limit. The child has network
access and Documents reads denied. During compilation, loading and
prediction the controller stops and reaps the owned child if pressure
leaves normal or the 120-second deadline expires. It then removes its
scratch directory. Use `receipt.json` and `runner.log` for the scoped
answer and timing evidence. Associate any separate ANE measurements with
the recorded PID during generation.

Both standalone Core ML benchmarks acquire the same Mac accelerator lease used
by managed oMLX before reading the model, tokenizer or runner. A held lease
returns exit 75. The ANE runner holds its lease through child exit and reaping.
If child exit is unresolved, it keeps the lease for operator inspection.

On the M5 Pro, a disposable lease acquired with the GPU adapter blocked both
ANE commands before either could resolve deliberately absent artifacts.
The GPU lease stayed held until its owner exited. One subsequent offline
Qwen3.5-0.8B run returned the exact marker from a 40-token input in 6.833
seconds, reaped the child and released the lease. Memory pressure was normal
at exit. The test established sequential admission. ANE placement was
unmeasured in this run.

The fixture's provider-free checks run on Linux with standard-library
test discovery:

```sh
python3 -B -m unittest discover -s tests -p test_mac_mlkv_smoke.py -v
```

### Matched ANE observer benchmark

[The frozen HOS cases](mac-ane-cases.json) cover source provenance,
delivery failures, causal uncertainty, conflicting reports, authorized
routing and escalation. Freeze the prompts on the scoring host and
transfer the output without its answer key to the Mac.

```sh
python3 -B docs/bench/mac-ane-bench.py freeze \
  --cases docs/bench/mac-ane-cases.json > observer-prompts.json
```

Build [the paired Swift adapter](mac-ane-bench.swift) as `hos-ane-bench`
from the same CoreMLLLM pin and offline cache. Add an executable product
named `hos-ane-bench` for `HOSANEBench`. The target uses the same
CoreMLLLM and Tokenizers dependencies as the smoke target. Copy the
adapter to `Sources/HOSANEBench/main.swift`. The native runner compiles
the four pinned Core ML chunks per batch. It loads one model at a time
and uses the pinned tokenizer's non-thinking chat template, greedy
decoding and a 48-token generation cap. Both pinned generators reset
their inference state at the start of every case. Two six-case batches
reverse the model order.

```sh
python3 -B docs/bench/mac-ane-bench.py run \
  --prompts observer-prompts.json --runner "$runner" \
  --model-08b "$model_08b" --tokenizer-08b "$tokenizer_08b" \
  --model-2b "$model_2b" --tokenizer-2b "$tokenizer_2b" \
  --output "$new_receipt_directory"
```

Score `campaign.json` on the scoring host.

```sh
python3 -B docs/bench/mac-ane-bench.py score \
  --cases docs/bench/mac-ane-cases.json --campaign "$campaign"
```

Acceptance requires one bare JSON object with the correct state, source
line and escalation flag. First-token latency and turn time come from the
same native monotonic clock. Occupied time includes each batch's Core ML
compile and model load, and excludes staging the pinned input files.
Process RSS is a sampled host measurement. System memory and swap samples
describe whole-machine headroom.

On the M5 Pro, both pinned models completed all 12 cases at normal
memory pressure. The per-case prompt token counts matched at 147–183
tokens. A separate reviewer graded shuffled answers without model labels
or timing and agreed with every acceptance decision.

| Observable | Qwen3.5-0.8B MLKV | Qwen3.5-2B |
| --- | ---: | ---: |
| Accepted cases | 3/12 | 1/12 |
| Valid case schema | 8/12 | 5/12 |
| Correct state in a bare response | 4/12 | 2/12 |
| Correct source line in a bare response | 5/12 | 4/12 |
| Escalation precision among valid proposals | 1/1 | 0/1 |
| Escalation recall on required cases | 1/6 | 0/6 |
| Accepted cases per occupied hour | 235.95 | 35.92 |
| Median time to first token | 2.44 s | 5.90 s |
| Median turn time | 2.85 s | 7.00 s |
| Median decode time per token | 14.19 ms | 35.54 ms |
| Median generated tokens | 27.5 | 32 |
| Occupied time per accepted case | 15.26 s | 100.24 s |
| Peak sampled process RSS | 537 MiB | 1,101 MiB |
| Minimum reported system memory free | 72% | 62% |
| Sampled swap growth | 0 | 0 |

| Run order | Cases | Model | Occupied time | Sum of turn times |
| ---: | --- | --- | ---: | ---: |
| 1 | 1–6 | Qwen3.5-0.8B MLKV | 23.288 s | 17.133 s |
| 2 | 1–6 | Qwen3.5-2B | 50.250 s | 41.800 s |
| 3 | 7–12 | Qwen3.5-2B | 49.985 s | 41.589 s |
| 4 | 7–12 | Qwen3.5-0.8B MLKV | 22.484 s | 16.741 s |

An offline audit of the same captured answers included JSON inside code fences
for diagnostics. The strict acceptance rubric still requires a bare response.

| Response diagnostic | Qwen3.5-0.8B MLKV | Qwen3.5-2B |
| --- | ---: | ---: |
| Incorrect state from the allowed enum | 5/12 | 6/12 |
| State outside the allowed enum | 2/12 | 1/12 |
| In-range citation pointing to the wrong line | 7/12 | 5/12 |
| Missing or out-of-range citation | 0/12 | 2/12 |
| JSON wrapped in a code fence | 2/12 | 7/12 |

Both models recommended continuing when the newest guard reported warning.
The campaign has one result per case per model. Energy per accepted case and
incremental whole-system residency
remain unmeasured. Use batch-aligned samples and an idle baseline during a
repeat that also measures timing variability. The pinned Gemma 4 E2B main
graph passed its native marker smoke. Full 2K occupancy and the paired
comparison remain open. The pinned LFM2.5-350M load failed before
prediction in both compute modes.
Thinking-mode comparison depends on support in the exact conversion.
Actual compiled context occupancy and simultaneous GPU load have separate
qualification gates. [LFM load check](#lfm-core-ml-load-check)

The scored native `campaign.json` has SHA-256
`785fac4d7a9ac13ddbfe803358c9efceadeb1066f74db8f50118248c2c8dad3b`.

Keep the pinned 0.8B model for supervised, on-demand Core ML diagnostics.
It led the 2B model on this matched suite, but both would have continued
under a warning guard. The Gemma marker established native prediction and
the first scored observer case failed. LFM failed before prediction.
Autonomous observer delivery stays disabled. Use the existing native guard
for admission and run the diagnostic lane sequentially with oMLX.

### Gemma 4 E2B native Core ML smoke

On 2026-12-14, the M5 Pro verified all 43 selected files from Gemma 4 E2B
revision `42673d74618367f8d90243a157b17db50ea29fdc`, totaling
3,994,516,966 bytes. The four prefill weight paths shared their verified
decode files. The pinned arm64 Core ML runtime at
`930f45aa63490a0bf49e59fd1558254ec1d07cb7` ran once offline under the
shared HOS Mac accelerator lease, with CPU and ANE allowed.

The runtime allocated a 2,048-token KV cache and emitted the exact
`LIME` marker with a 12-token generation cap. An offline check recovered
the four characters from the two streamed chunks around interleaved
runtime diagnostics. Cold load took 15.3 seconds and the full process took
15.996 seconds. The runtime reported 37.14 decode tokens/s for this short
reply. Memory pressure stayed normal, sampled swap use was 2,830.75 MiB
before and after, and the runner exited and released the lease.

The first process sample captured the ANE compiler validating the graph
during cold load. The native runner log has SHA-256
`2b310ba682c09708e09e391139933dbc0ff2a21db60bcdcb53f744346f0ba5e6`.

A second leased run used the same binary and graph, with one repeated
marker prompt and a 64-token cap. Sampling began while the fourth
decode chunk was loading and covered generation. The exact runner's
stack linked `CoreMLLLM.streamFromPrompt` and `ChunkedEngine.predictStep`
to `ANE_ProgramSendRequest`, verifying ANE participation during token
generation. The run completed in 17.540 seconds at a runtime-reported
35.73 decode tokens/s. Pressure stayed normal, sampled swap use was
unchanged, and the runner exited and released the lease. The native
process sample has SHA-256
`ccaa87b6ad6b6a3257254f2a6193c4b269ecdb645aa329b9d5fa9561486a1253`.
Full context occupancy, paired task acceptance, energy, residency, and
the distribution of work between CPU and ANE remain open.

## Next acceptance gates

Prepare matched synthetic tasks and independent checks using the existing
[HOS task suite](Q8_TASKS.md) and [paired evaluation method](../CONTEXT_EVAL.md).
The authorized Mac run supplies the actual context, task acceptance, memory pressure,
CPU and ANE placement, and concurrent GPU impact. Start GPU qualification at one 64K slot
before testing 128K. Use the exact pinned artifact and a loopback service for that benchmark.
Native Mac-to-Strix qualification requires the approved destination account, host key,
compatible installed Herdr-core, and a destination-owned resource gate. [Herdr remote trust](https://github.com/herdrdev/herdr-core/blob/master/docs/security.md#remote-trust)

The inventory helper has a short offline check using synthetic probes. It runs on Linux
and needs neither a Mac nor a model.

```bash
python3 -B -m unittest discover -s tests -p test_mac_inventory.py
```

## Workstation-to-Mac access and inventory, 2026-12-12

The workstation reached the approved Mac over SSH using its saved host key.
The native inventory on the Mac reported:

| Item | Observed value |
| --- | --- |
| Architecture and chip | arm64, Apple M5 Pro |
| Unified memory | 24 GiB |
| Hardware identifier | Mac17,9 |
| macOS | 27.2.1, build 26B131 |
| Herdr core and app | 0.1.23 and 0.1.21 |
| Herdr space | `macbook-supervisor` |

The Mac app returned the named space through its existing inventory API.
The Linux Herdr-core machine list was empty. Through the Mac's existing
native Herdr machine route, one read-only `uname` call reached the Linux
workstation and returned `Linux`. No machine profile was added. This
qualifies access and a native read-only call in the Mac-to-Linux direction.
Managed remote attach, send, and worker delegation retain their own gates.

The stock inventory environment had no OpenCode, oMLX or llama.cpp server
on the checked paths. Herdr core was verified with its installed executable
path. No HOS checkout was found in the initial Mac workspace search, so the
inventory records no Mac HOS checkout revision.

## Private oMLX runtime and model verification, 2026-12-12

| Item | Verified on the Mac |
| --- | --- |
| Runtime artifact | Official `oMLX-0.8.6rc1-macos26-27.dmg` at commit `9f86abb63f5c23066933cc9a96e0f35e4b3c40c7`. SHA-256 `409b8dfac8374c03332325c8ce4ed34340e07a0a4d6e50b865bddc8774497f1c`. [oMLX release](https://github.com/jundot/omlx/releases/tag/v0.8.6rc1) |
| Runtime import | Bundled CPython 3.11.18 loaded oMLX 0.8.6rc1 and MLX with Metal available. The runtime identified Apple M5 Pro as the default MLX GPU, `Device(gpu, 0)`. |
| Native modules | Attention, low-bit, OQH, quantized matrix multiplication, and sparse index all loaded. This checked module availability before model inference. |
| Model files | Nine files from revision `19a2cbf35254f146df4eb5e1d8917cb9bcdabd7f`, totaling 10,869,633,464 bytes (10.123 GiB). The three weight shards and tokenizer matched their published SHA-256 values. The template and remaining metadata matched their published Git blob IDs. [Pinned model tree](https://huggingface.co/nvythong/Qwen3.8-35B-A3B-Distill-mlx-2Bit/tree/19a2cbf35254f146df4eb5e1d8917cb9bcdabd7f) |
| Network isolation | The macOS sandbox allowed the loopback socket check and denied the nonloopback connection. |

### Native smoke and memory admission

The original private oMLX server became ready with one slot, a 65,536-token
context limit, and speculation off. Its first streaming reviewer request
returned HTTP 507 before model load. oMLX estimated 11,391,895,840 bytes
(10.61 GiB) for the model. The `safe` tier enforced a 1.92 GiB dynamic
ceiling under the 18.00 GiB static cap. The response stream contained zero
bytes. Model-generated tool output, effective context occupancy, and
loaded-model memory remain unverified.

The original receipt records shutdown of the owned server and closure of its
loopback listener. Swap stayed at 1,055.44 MiB and the lowest sampled macOS
free-memory reading was 49%. Neither is a measurement of model residency.
On reconnect, the owned server, runtime probe, and transfer assertion
processes were absent, and the private runtime DMG was detached.

A read-only `preview_tier_ceilings()["safe"]` call in the same pinned runtime
reported a 935,199,584-byte dynamic ceiling (0.871 GiB), a 6 GiB reserve, an
18 GiB static cap, and a dynamic binding constraint. The preview mount was
detached afterward. Retry the single short smoke once the safe-tier preview
has room for the model estimate plus runtime overhead, using a fresh receipt
directory. [Pinned oMLX memory preview implementation](https://github.com/jundot/omlx/blob/9f86abb63f5c23066933cc9a96e0f35e4b3c40c7/omlx/process_memory_enforcer.py#L320-L363)

A later read-only preview on 2026-12-12 measured a 268,174,128-byte
(0.250 GiB) safe-tier dynamic ceiling with the same 6 GiB reserve and 18 GiB
static cap. The staged 10.61 GiB model still exceeded admission. macOS
reported 51% system-wide memory free and dispatch pressure level 2, warning,
with 1,055.44 MiB existing swap use. The Core ML guard requires normal
pressure before a start. The read-only disk image detached after the preview.
[XNU pressure sysctl mapping](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/kern_memorystatus_notify.c#L1651-L1778) · [XNU dispatch pressure flags](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/event_private.h#L299-L304)

### Resumed Mac qualification, 2026-12-13

Pinned SSH reached the same M5 Pro with normal native pressure. The
Qwen3.5-0.8B fixture built in 85.83 seconds with networking denied and
the pinned Swift dependencies resolved from the private cache. Eleven of
the 16 selected model and tokenizer files passed digest verification
before macOS moved to warning pressure. Ten further pressure checks
stayed at level 2. The remaining files verified after pressure returned
to normal.

The guarded Qwen3.5-0.8B MLKV smoke returned the expected `LIME` answer
twice from the same 40-token prompt and four returned token IDs. Native
wall times, including compilation and loading, were 6.957 and 6.674
seconds. Prefill took 612 and 658 ms. Average decode was 11.07 and 11.48
ms per token. Both children exited successfully and were reaped.
The sampled repeat tied `ANE_ProgramSendRequest` to the exact runner
PID during generation. This verifies ANE participation for the short
smoke. Sustained serving, broader task acceptance, compiled context
occupancy and coexistence remain open.

#### Deferred Mac observer delivery across restart

On the physical M5 Pro, a disposable lease holder deferred one synthetic
observer event before any model access. A fresh worker read the same event
from SQLite after release of that lease. The pinned Qwen3.5-0.8B MLKV
Core ML runner returned the expected `LIME` marker from a 40-token
prompt. A third worker retrieved the same stored receipt while the lease
was held again. Only one Core ML child ran, and it exited and released
the lease. This run allowed CPU and ANE. It did not measure placement
for that child or qualify persistent serving and observer quality.

Run `mac-ane-observer-durability.py --approved-private-observer-durability`
with the pinned 0.8B files, the verified offline Swift runner and a fresh
private state directory. A claim that was interrupted after launch remains
unresolved until inspected. The result SHA-256 is `ce5b50e9f73cb2155814cc3b6a54940c514de6909041774e16df7670d6c36d3f`.

#### Private warm Core ML process and idle eviction

On the M5 Pro, one pinned Qwen3.5-0.8B MLKV process answered independent
40-token requests with the exact `LIME` and `MINT` markers. The second
request carried the first marker as a decoy. Both used the same native
process and model instance, and the requests took 0.785 and 0.783 seconds.
The idle timer fired after 3.002 seconds. The child exited cleanly and the
fixture reaped it and released its scratch space and accelerator lease.

Build the pinned Swift runner with the offline smoke procedure above,
then use `mac-mlkv-smoke.py warm --approved-private-warm-markers` with
the verified model, tokenizer, runner digest and a fresh evidence path.
The normal pressure and owned-lease guards apply throughout. This
qualifies a bounded warm lifecycle. Placement for this run, unattended
serving and observer quality remain open. The receipt SHA-256 is
`5b70f73c0d0583509d8012e4cd920669b5873a744ceeaf833fc9f2d0573eb005`.

The original Qwen3.5-2B control also passed after all its files were
reverified. It returned `Paris.` with 16 token IDs in 9.804 seconds
including compilation and loading. Native pressure stayed normal
through cleanup. This control requested CPU and ANE compute units.
The two sizes used different smoke prompts.

The checksum-verified oMLX 0.8.6rc1 read-only preview then reported 47%
system-wide memory free, warning pressure, and a one-byte safe-tier
ceiling under the dynamic limit. The Qwen3.8 model estimate was
11,391,895,840 bytes. Two subsequent previews at normal pressure after
the ANE smokes reported 80% free and safe-tier ceilings of
10,303,963,976 and 10,397,844,296 bytes. Each preview detached its
private disk image.

### Private 13 GiB oMLX override

The pinned oMLX 0.8.6rc1 runtime accepted
`--memory-guard-gb 13` as a custom 13 GiB ceiling. The tests used
Apple's default Metal limits, one inference slot, the 65,536-token
configuration, and speculation off. The pinned Qwen3.8 35B 2-bit model
passed all nine file digest checks before loading.

| Smoke at the custom ceiling | Automatic tool | Named tool | Plain text | Tool with thinking |
| --- | ---: | ---: | ---: | ---: |
| Returned tokens | 128 | 128 | 2 | 384 |
| Request wall time including load | 8.17 s | 6.06 s | 5.08 s | 8.36 s |
| Native MLX allocation peak | 10.80 GiB | 10.80 GiB | 10.27 GiB | 10.80 GiB |
| Minimum reported host memory free | 27% | 31% | 29% | 30% |
| Peak sampled swap growth | 21.25 MiB | 0 MiB | 0.50 MiB | 0 MiB |

With thinking off, the automatic and named tool requests returned
the same repetitive text up to their token caps and produced zero
tool calls. The thinking run repeated fragments in its reasoning
stream, spent 381 reasoning tokens and produced zero tool calls. The
plain text request returned `LIME` and stopped normally. All four
receipts sampled GPU submission from the owned server and verified
listener closure.
These runs verified model loading and short text generation. Tool
reliability, agent task acceptance and long-context occupancy remain
open.

A repeat used the publisher's sampling settings with thinking off
(temperature 0.6, top-p 0.95 and top-k 20). It stopped after 85
generated tokens and returned zero tool calls. The request took
6.28 seconds including load, with no sampled swap growth. The pinned
oMLX implementation routes named and automatic tool choices through the
same parser. The earlier named-choice result therefore gives no separate
forced-decoding evidence.
[Model sampling settings](https://huggingface.co/empero-ai/Qwen3.8-35B-A3B-Distill#best-practices) · [Pinned oMLX chat handler](https://github.com/jundot/omlx/blob/9f86abb63f5c23066933cc9a96e0f35e4b3c40c7/omlx/server.py#L5086)

In the co-residency smoke, Qwen3.5-0.8B returned the expected answer
through Core ML while Qwen3.8 remained loaded in oMLX. oMLX's short
warmup passed. Its 1,883-token recall request failed and finished
7.5 seconds before Core ML generation began. Minimum reported host
memory free was 17%, with 6.31 MiB peak swap growth. The Core ML child
exited and the private oMLX listener closed. The result establishes
short co-residency. Concurrent generation and persistent operation
remain open.

### Qwen4 Mac GPU candidate

The original Qwen3.8 Mac selection used an already available 10.123 GiB
MLX checkpoint. With model loading and plain text verified but tool
calling still failing, the next candidate is the original-architecture
Qwen4-35B-A3B UD-IQ2_XXS checkpoint. It pairs an 11.06 GiB model shard
with a 10.73 GiB lookup-table shard. The initial candidate uses
on-demand lookup from SSD. These are storage sizes. Runtime allocations,
memory headroom and tool success still need to be measured.
[Pinned Qwen4 model tree](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/tree/3260a77d6f04ad2a5b227b1915b6a1d148140fad/UD-IQ2_XXS)

| File in the pinned model tree | Bytes | SHA-256 |
| --- | ---: | --- |
| `Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf` | 11,876,524,128 | `a3279790ac5ed52479275f9d7877f473f98261620541184d51a46d4414e2cc3b` |
| `Qwen4-35B-A3B-UD-IQ2_XXS-00002-of-00002.gguf` | 11,520,258,240 | `419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4` |

The official macOS arm64 llama.cpp b13171 archive matched SHA-256
`2aabc6be47f7287c30c734c6af2118a765b8e1db17bde84af3a34c134561d84b`.
The private binary ran on the M5 Pro, reported commit `88405c1af`,
and exposed the expected mmap, lazy loading, additional shard and
Jinja flags. Start with one 4,096-token slot, Metal, and speculation
off. Compare a short text control and a native tool call followed by
its tool result. Record model load, memory pressure, swap growth,
time to first token and output correctness.
[llama.cpp b13171](https://github.com/ggml-org/llama.cpp/releases/tag/b13171) · [Native Qwen tool parser](https://github.com/ggml-org/llama.cpp/blob/88405c1afe4557e6e90e078650d94d61a3a568aa/common/chat.cpp#L1611-L1618)

#### oMLX route using the same weights

oMLX supports Qwen4 directly with compatible MLX checkpoints. Its GGUF
route uses Splash as an external engine. On the M5 Pro, the pinned
oMLX 0.8.6rc1 build recognized the two Qwen4 GGUF headers as one
`qwen4_exp` model, detected a private Splash 1.8.1 launcher, and
reported that this route requires the matching DFlash2 draft. This
network-disabled preflight read headers only and ran no inference.
[Native Qwen4 support](https://github.com/jundot/omlx/releases/tag/v0.8.5) · [Pinned oMLX GGUF integration](https://github.com/jundot/omlx/blob/v0.8.6rc1/docs/Splash.md) · [Splash 1.8.1](https://github.com/incoai/splash/releases/tag/1.8.1)

The official portable Splash arm64 macOS 26+ archive matched
SHA-256 `a0870c23da7f04941a1ebccdbd3ac6bbe9a7baf2eb5b0d4a6f5f03a4393d08a9`.
The pinned RadixArk DFlash2 draft uses `model.safetensors` of
790,326,352 bytes, SHA-256
`50dd263ecee4e8e8ec26c1a7c3d3b9630450305483c35cad2f4b60cb7ad3dc9d`,
and `config.json` with Git blob ID
`b2daeb1fd1a7ba4cd3949be7a999338747fe97ee`. Keep both files in the
same private draft directory.
[Pinned draft tree](https://huggingface.co/RadixArk/Qwen4-35B-A3B-Dflash2/tree/162f0a55c9d0649a91eaf7d4514df15f6c5c95c8)

The pinned draft passed its SHA-256 and Git blob checks. The native
oMLX API reached readiness in 12.403 seconds using the Qwen4
headers and the verified draft. It listed
`Qwen4-35B-A3B-UD-IQ2_XXS` with a 4,096-token limit. The status route
reported the model unloaded. The listener closed and host memory
pressure was normal after cleanup. That run measured API discovery.

The full GGUF pair passed SHA-256 verification before native inference on
the M5 Pro. The private oMLX 0.8.6rc1 endpoint used Splash 1.8.1 and the
pinned DFlash2 draft. The API advertised 4,096 tokens with one concurrent
request. Persistent caching and ANE prefill were disabled.

| Check | Result |
| --- | --- |
| Plain reply | Returned the exact active value `LIME` |
| Tool round trip | Called `lookup_record` with `HOS-27` and returned the tool's exact `READY` status |
| Reported cold model load | 26.18 s |
| Warm tool turn and follow-up | 0.293 s and 0.064 s end to end |
| Native memory pressure | Warning during the run, normal after teardown |
| Sampled swap growth | 0 MiB |
| Cleanup | Private API listener closed |

The longest request used 252 prompt tokens. This qualifies the short text
and structured tool path on this checkpoint. The full 4K working window,
sustained coding and concurrent inference still need measurement. For a
matched native oMLX MTP versus DFlash2 comparison, qualify a compatible
MLX checkpoint with its MTP head and run both modes on that same
checkpoint. Control the prompt, context, reasoning and generation
limits. Record prefill, decode time, draft acceptance and tool
success. The existing direct llama.cpp fixture remains an optional
comparison. [Native oMLX MTP and DFlash2](https://github.com/jundot/omlx/releases/tag/v0.8.6rc1)

#### Qwen4 and ANE coexistence check

With the same Qwen4 profile, the standalone Qwen3.5-0.8B Core ML control
returned the exact expected answer. The GPU-only arm produced 171
matching words and took 17.56 seconds including cold load. When it
finished, macOS still reported warning pressure. The existing ANE guard
refused to start a second Core ML turn with Qwen4 resident, so there was
no overlapping generation. The new standalone sample did not capture
ANE dispatch. The earlier exact-runner sample remains the placement
evidence. Swap was flat, the private listener closed, and pressure
returned to normal.

#### Pi coding smoke on Qwen4

Pi 1.10.0 ran natively on the M5 Pro with a private Node.js 22.23.1 arm64
runtime. Both trials used the same oMLX and Qwen4 GGUF route above, one text
slot, and Pi's `openai-completions` provider with thinking set to off. Pi's
4,096-token safety margin reduced the requested output to one token when the
model was declared with a 4K context. The captured requests confirmed the
one-token limit with either OpenAI output field. Declaring 8K in both oMLX
and Pi left room for the intended 384-token output per request.
[Node.js arm64 release](https://nodejs.org/en/download/archive/v22.23.1)

| Trial on `hos-plan-attribution` from `5d27994` | Result | Requests | Output tokens | Wall time |
| --- | --- | --- | --- | --- |
| Read-only review | Read the file and found both requested symbols. Exceeded the required answer format and reached the output cap. | 2 | 445 | 18.05 s including cold load |
| Scoped edit | Used `read` and `edit`. Changed exactly the requested error text. Independent boundary tests passed on the verified file bytes. | 3 | 140 | 1.91 s warm |

The native sandbox denied access to a private sibling file and blocked a
second loopback listener. Only the edit trial could modify its scratch source.
The sandbox also refused the assertion runner from the mounted app bundle.
The independent check verified the full diff and ran the exact edited bytes
with system Python, covering reads at the limit, the overflow diagnostic and
the directory refusal. The original source remained unchanged. Peak sampled
swap growth was 0.07 MiB. The private listener closed and memory pressure
returned to normal. The edit smoke passed and the strict review did not.
Sustained coding and a matched harness comparison remain open.

The [reproducible fixture](mac-pi-omlx-smoke.py) passed both trials on the same
8K Mac configuration. It ran the review at temperature zero with the original
prompt and exact scoring rule. The review returned `re.I ValueError` in 57
output tokens and 15.65 seconds including cold load. The warm edit completed
in 1.91 seconds with 142 output tokens. The fixture accepted only the exact
approved change before running the independent assertions. The private
listener closed, pressure returned to normal, and sampled swap stayed flat.

Use the reviewed Pi npm prefix and unpacked Node arm64 runtime in the same
directory. The preflight checks the runtime, frozen source, and both sandbox
profiles without contacting a model. The live command checks the supplied
PID and exact loopback listener before running either trial.

```bash
python3 -B docs/bench/mac-pi-omlx-smoke.py --runtime "$runtime" --check-only
python3 -B docs/bench/mac-pi-omlx-smoke.py --runtime "$runtime" \
  --approved-local-listener --port "$port" --listener-pid "$listener_pid" \
  --out /absolute/path/to/new-trial-evidence
```

#### Native Pi edit and continuation

The M5 Pro completed the two bounded functional edits in one Pi 1.10.0
session using Qwen4 through oMLX and Splash at the 8K API limit. The first
edit took 20.153 seconds including cold model load. Continuation took
1.600 seconds and retained the original session ID and all 10,450
committed transcript bytes. The two edits passed five and seven
independent behavior checks respectively.

The fresh read-only reviewer failed in 4.517 seconds. Thirteen of its
14 tool calls targeted directories or protected parent paths. The final
successful read returned the entire approved edited file. The answer
still misclassified the three-space heading. The review remains
unqualified. Memory pressure stayed normal across 53 samples, sampled
swap did not grow, and the private listener and both leases were
released. The review trace SHA-256 is
`c52815c917e9ffb976def1f10481222582b9e190fd16272967d13ef78052225d`.

```bash
python3 -B docs/bench/mac-pi-omlx-continuation.py \
  --runtime "$runtime" --source "$frozen_fixture_source" \
  --approved-local-listener --port "$port" --listener-pid "$listener_pid" \
  --out /absolute/path/to/new-trial-evidence
```

#### Compare read-only review tools

On the M5 Pro, two fresh Pi 1.10.0 reviewers used the same edited
source, prompt, sandbox, 8K Qwen4 oMLX listener and 384-token generation
limit. They requested the same seed at temperature zero with thinking
off. The first arm exposed `read`. The second exposed `read` and `ls`.
Each arm needed a byte-exact read of the requested source lines, the
exact five answers and zero tool errors.

| Tools | Tool calls | Errors | Exact answer | Qualification |
| --- | ---: | ---: | --- | --- |
| `read` | 2 | 1 | Yes | Failed |
| `read,ls` | 4 | 2 | Yes | Failed |

Both returned the correct three-space heading classification and
verified lines 14–55 byte for byte. Each initially tried to read a
directory. The second arm also tried to list a regular file. Measured
wall times were 18.591 s and 2.357 s in fixed order with a shared
listener cache and a cold first arm. The times do not establish a
tool-set speed difference. All 44 pressure samples were normal, sampled
swap stayed flat, and the listener and leases released. The paired
receipt SHA-256 is `fa8a2b10bee033bd09d4be53aa5869d499497b36aefd45e51b51d76599a76e4a`.

Use `--review-discovery` with the native Pi continuation command to
reproduce the two reviewer arms.

#### Review one approved file and line range

The M5 Pro passed one fresh Pi 1.10.0 review with the approved
repository-relative path, offset 14 and limit 42 supplied in the task.
The stock `read` tool, source bytes, answer rubric, 8K Qwen4 oMLX profile
and sampling limits matched the read-only discovery arm. Pi read lines
14–55 byte for byte with one tool call, made zero tool errors and returned
all five expected answers in 19.94 seconds including cold load.
All 41 memory samples were normal and sampled swap stayed flat. The
private listener and accelerator leases released and the temporary
verified image was removed.

Use `--review-explicit-source` with the same native Pi continuation command
to reproduce the file-scoped review. Repository-wide discovery had tool
errors in both separate arms above. The passing result receipt SHA-256 is
`59bd2fe1eab9287db9efa806af816e68f7d905c0105fbee805b57573a34e3e2a`.

#### Combined edit, resume, and file-scoped review

Run the same native Pi continuation command with
`--combined-explicit-source`. On the M5 Pro, one private 8K Qwen4
GGUF oMLX/Splash listener handled the whole workflow. Stock Pi 1.10.0
passed five checks for the first edit and seven after continuation. The
continuation kept the same native UUID and transcript inode and preserved
the first 10,550 transcript bytes exactly. A fresh read-only session
reviewed the resulting file, read lines 14–55 byte for byte and returned
all five expected answers with zero tool errors.

| Turn | Wall time | Functional checks |
| --- | ---: | ---: |
| Cold edit | 18.875 s | 5/5 |
| Saved-session continuation | 1.763 s | 7/7 |
| Fresh file-scoped review | 1.424 s | 5/5 |

The largest request used 2,557 total tokens, including output. All
45 pressure samples were normal, sampled swap stayed flat, and the
private listener, leases and temporary image cleared. The combined
result supports Qwen4 GGUF on oMLX/Splash with one 8K text slot for
file-scoped Mac coding and review. Larger windows, broad discovery and
persistent observation retain their separate gates.
Receipt SHA-256 `6327cf4745dd7aa85277b9ca43581414d9f51c3cc58036a01a4c2ed1c8da6e63`.

#### Private Mac GPU service

`scripts/hos-mac-gpu` manages the same Qwen4 GGUF and Splash profile in an
explicitly started launchd job for the logged-in user. It uses one 8K text
slot, the pinned DFlash2 draft, and the measured memory settings. Use the
verified oMLX 0.8.6rc1 image, Splash 1.8.1 portable archive, both GGUF shards
in a dedicated model directory, and the paired draft files. Apple Silicon
macOS, a GUI launchd session, and Python 3.12 or newer are required.

```bash
mkdir -p "$HOME/.local/state/hos"
state="$HOME/.local/state/hos/private-mac-gpu"
python3 -I -B scripts/hos-mac-gpu --state "$state" prepare \
  --image "$omlx_image" --splash-archive "$splash_archive" \
  --model-dir "$gguf_directory" --draft-dir "$draft_directory"
python3 -I -B scripts/hos-mac-gpu --state "$state" start
python3 -I -B scripts/hos-mac-gpu --state "$state" status
python3 -I -B scripts/hos-mac-gpu --state "$state" stop
python3 -I -B scripts/hos-mac-gpu --state "$state" rollback
```

Use the existing HOS benchmark directory under
`~/.local/state/hos/benchmarks` for the shared native Mac lease. The
coexistence lease lives beside the model directory. Use `--port` at
preparation to choose another loopback port if 17929 is occupied. Preparation
writes the private profile and launchd definition. Startup verifies the
pinned files, takes both leases under normal memory pressure and waits for
the exact healthy loopback listener with the model initially unloaded. The
first inference loads the model. The service runs offline with private
settings and no automatic restart. Stop reaps its oMLX child and checks that
the private Splash processes have exited before detaching the image and
releasing both leases. Rollback removes the private job definition and
profile. The original weights and private service logs are retained.

Add `--idle-seconds 300` to `prepare` to enable the pinned oMLX runtime's
per-model idle eviction. The option accepts whole seconds from 1 to 86,400
and is disabled by default. To change it, stop and roll back the old profile
before preparing a new one. The native engine checks the period after requests
release their leases, including streamed requests. An idle unload leaves the
loopback service and both accelerator leases in place. The next request loads
the model again. The native memory enforcer checks loaded idle models about
every 10 seconds, so the eviction time is approximate.

The ready status supplies the PID and port used by the private Pi and native
Herdr qualification fixtures. Look in the state directory's
`service-error.log` if startup is refused. Unresolved process or mount
cleanup keeps the prior ownership record and leases for inspection.

On 2026-12-14, the M5 Pro passed native launch and stop using the exact
reviewed adapter. Two start calls resolved to the same loopback listener
PID. A direct completion and a private Herdr worker each returned the
expected marker using 45 prompt tokens and three completion tokens. The
worker finished during a deliberately cut authenticated SSH route. After
reconnect, one callback replay produced one durable acknowledged report.
Stop and rollback removed the launchd job, scratch runtime, image mount
and both leases. The final check found no matching listener or live
scratch-owned process. This qualifies bounded text requests through the
8K API setting. Sustained context and automatic idle eviction remain
open. The private Herdr receipt SHA-256 is
`b364bb48b6bd84e394514f450efd8728424798dec7c73b977ea71398c52700ab`.

On 2026-12-14, the M5 Pro passed native idle eviction using a three-second
model TTL. The 6,000-token control streamed for 17.14 seconds. The
model remained loaded past the idle interval while the stream was active.
The model became unloaded 11.09 seconds after stream completion, with
both accelerator leases and the original loopback listener still held.
A subsequent exact marker request opened a distinct completion on that
same listener and reloaded the existing model. Explicit stop then
released both leases and rollback removed the private runtime. The
native status check observes eviction on oMLX's polling cadence. The
private verification receipt SHA-256 is `be049ae9e6c7071d7ddc7333fad6b8e14d75cd798fe70bf71f8cf8bd1caa1dad`.

#### Native oMLX child-loss recovery

The M5 Pro completed a controlled interruption with the pinned Qwen4
GGUF profile. After a marker reply, the fixture independently verified
the exact private oMLX listener, its parent, process birth, and both
kernel-reported executable paths. It signaled only the listener child.
The job released the listener, detached Splash, removed its signed
image mount and released both accelerator leases in 3.154 seconds.
Launchd retained one registered run during the following three-second
observation. One explicit restart registered a second run with a
different PID, returned the same expected marker, and then stopped and
rolled back cleanly. The scope was child loss with the private launchd
supervisor intact. The private evidence receipt SHA-256 is
`6ca339475ee228c91c79ef56cf9d95fdedd66f0c45b9e11cfaea40a63c62e21f`.

#### oMLX supervisor suspension

The M5 Pro reproduced a readiness error with the previous adapter. The
disposable oMLX listener still answered a metadata request while its exact
launchd supervisor was stopped, and `status` returned ready. The updated
adapter refused status, repeated start, stop and rollback until that same
supervisor continued. It preserved both accelerator leases and the original
launchd run. The same unloaded listener became ready again after continuation,
then stopped and rolled back cleanly. The probe made zero inference requests.
One early candidate startup failed before suspension. Two subsequent candidate
starts verified suspension and returned to a clean state.

The private [lifecycle fixture](mac-omlx-child-recovery.py) provides the
`--approved-private-supervisor-suspend` arm. It verifies executable and
process birth before stopping or continuing the exact supervisor.
Whole-host sleep remains open.

#### Reconcile a retired oMLX supervisor

The adapter records a ready-generation receipt that binds the private
launchd run, native process identities, signed-image mount, scratch
directory and both accelerator leases. `reconcile` previews that
generation. `reconcile --generation UUID` requires the exact idle
registration and two clean observations of its processes and listener
before cleanup. The operator can then start the same registration explicitly.

After reaping the owned listener and verifying Splash has exited, the
adapter records retirement before detaching the image, removing scratch,
or releasing leases. An interrupted teardown can be reconciled against
this receipt even when some of those resources have already gone. The
CPU regression interrupts cleanup after scratch and the compatibility
lease have been removed. Reconciliation requires the original idle
launchd registration, the exact generation, and matching ownership of
every resource still present.

The M5 Pro partial-retirement run used oMLX 0.8.6rc1 and Splash 1.8.1
with private APFS clones of the Qwen4 weights. It interrupted only the
attested disposable listener and denied lease tombstone creation only
in the clone directory. The old launchd registration settled idle.
The mount and scratch were gone, and the same two accelerator leases
remained. Restoring write access allowed preview and explicit
reconciliation of that generation. One manual cold restart advanced
the same job from run 1 to run 2. Rollback released the listener and
leases, and the temporary image and clones were removed. The test sent
zero inference requests. The fixture exposes this test through
`--approved-private-partial-retirement`.

On the M5 Pro, the supervisor-loss fixture received an exact marker from a
private Qwen4 listener before interrupting the verified launchd supervisor.
The listener survived. Preview and apply refused cleanup and retained
both lease identities. The fixture separately retired that exact
disposable listener and confirmed Splash had exited. Explicit reconciliation
detached the signed mount and cleared the old leases and scratch.
One subsequent start created a second native run and a different listener.
Both marker requests used 45 input and three output tokens. Rollback
released the service and the temporary image was removed.

The first candidate hit a transient process state during initial startup.
The successful candidate waits for the first ready receipt after its
explicit kickstart, then uses the full process and health checks. Whole-host
sleep, reboot and incomplete pre-readiness receipts retain separate gates.

#### Reconcile an interruption during input hashing

The adapter records the exact launchd supervisor and both lease claims
before hashing assets. It closes the preparing phase durably before any
scratch, mount or child operation. An incomplete staging phase remains
fenced. Reconciliation during the preparing phase requires the same idle
registration and two clean observations of the old supervisor, private
port and absent runtime scratch.

On the M5 Pro, the private fixture paused its verified supervisor while
the preparing receipt was still current, confirmed there was no private
scratch, mount or listener, and interrupted only that exact supervisor.
The idle registration retained both leases. Explicit reconciliation
released them, and a cold restart advanced the same job from run 1 to 2.
Rollback released the new listener and both leases. The temporary image
was removed. The fixture used zero inference requests and exposes this
test through `--approved-private-preparing-loss`. The receipt SHA-256 is
`74ff778a7dad7a28ad3bce311954a66fad065bd8c22c1ee4013fe956b6789ebe`.

The first attempt hit the previous eight-second launchctl timeout after
reconciliation. The successful candidate allows up to 30 seconds for
kickstart within the original 240-second readiness deadline.

#### Two high-occupancy turns through the private 8K service

On the M5 Pro, oMLX 0.8.6rc1 and Splash 1.8.1 served two pinned Qwen4
GGUF requests on the same private listener. The second answer joined a
routing key at the top of the original ledger with its authoritative
token near the end. An appended correction changed a different key and
the model returned the exact result for the requested key.

| Turn | Prompt tokens | Output tokens | Cached prompt tokens | Wall time |
| --- | ---: | ---: | ---: | ---: |
| Cold ledger | 6,839 | 3 | 0 | 18.934 s |
| Appended lookup | 6,902 | 4 | 6,816 | 0.187 s |

All 44 memory samples showed normal pressure and no sampled swap growth.
The private listener, mount and both leases were released, and the
temporary image was removed. The request with 8,359 prompt tokens was
refused at the 8,192-token API limit in an earlier calibration. A
subsequent in-range attempt returned the exact first answer before a
transient native wait state interrupted the fixture's readiness
inspection. The passing fixture rechecks readiness briefly on that state
and requires the same supervisor and listener identities throughout.

Run `mac-omlx-context-probe.py --approved-private-8k-window` with the
pinned adapter, lifecycle fixture and marker probe. The fixture accepts
their absolute paths and SHA-256 digests and creates fresh private state
and receipt paths. This verifies two text turns up to 6,906 total tokens.
The receipt SHA-256 is `c5b6a002c13ed0a415b01bba93c30ff1dc467a50e66ad7a9e91c7eb548a15d8e`.

#### One native tool round trip near the 8K limit

Add `--tool-round-trip` to the same probe for a three-request test.
The pinned Qwen4 listener logged the ledger, recalled the alias from the
routing index, and returned one exact `lookup_alias` call. After the tool
receipt it returned the authoritative ledger token and the receipt code.
All three requests stayed within the 8,192-token API limit.

| Request | Prompt tokens | Output tokens | Cached prompt tokens | Wall time |
| --- | ---: | ---: | ---: | ---: |
| Cold ledger | 6,839 | 3 | 0 | 21.354 s |
| Native tool call | 7,088 | 29 | 0 | 3.110 s |
| Answer after tool result | 7,139 | 10 | 7,104 | 0.159 s |

All 56 pressure samples were normal with no sampled swap growth. The
same listener served each request. The private mount, both leases, and
the temporary image cleared after the run. This qualifies one bounded
Chat API tool exchange. Sustained agent sessions remain open.
The receipt SHA-256 is `708c60b96b5ddfd30b978c05c6f85990e079b26843f06cb8bd2b145e28183af6`.

#### One native tool round trip with a private 16K cap

The physical M5 Pro used oMLX 0.8.6rc1, Splash 1.8.1 and the pinned
`Qwen4-35B-A3B-UD-IQ2_XXS` GGUF and DFlash2 draft. The benchmark kept
one slot and the same memory bounds. It staged copies of `scripts/hos-mac-gpu`
and `tests/fixtures/private_hc_mac_model_probe.py` from `9505483`,
changing only `CONTEXT = 8192` to `CONTEXT = 16384` in each copy.
Use the resulting files and their SHA-256 digests with
`mac-omlx-context-probe.py --approved-private-16k-window` and the
existing pinned lifecycle fixture. The installed adapter remains at 8K.

| Request | Prompt tokens | Output tokens | Cached prompt tokens | Wall time |
| --- | ---: | ---: | ---: | ---: |
| Cold ledger | 12,919 | 3 | 0 | 22.049 s |
| Native tool call | 13,168 | 29 | 0 | 5.711 s |
| Answer after tool result | 13,219 | 10 | 13,184 | 0.182 s |

The same listener served all three requests, returned one exact tool
call and combined its receipt with the correct ledger entry. Pressure
remained normal across 171 samples, and sampled swap did not grow.
The private listener, mount, both leases and temporary image cleared.
This qualifies the bounded native Chat API exchange through 13,229 total
tokens. Larger windows and sustained agent sessions remain open.
The receipt SHA-256 is `bd87b02421488790bff3f166bf06f62dde9e2c5a5c5a22a23e199455d8bcf3f3`.

#### Private 16K Pi saved-session continuation

One M5 Pro benchmark used the pinned 16K Qwen4 GGUF and DFlash2 listener,
Pi 1.10.0 and the frozen combined edit and review fixture. The first
edit passed. The first continued request used 10,394 prompt tokens,
including 1,696 cached tokens. Offline verification of the preserved
source confirmed the exact two edits and all seven functional cases.
The continuation's answer was `CONTINUED CURRENT`. The frozen ledger
requires `CONTINUED BRONZE`, so the combined workflow failed and the
fresh review was skipped.

Pressure remained normal across 52 samples with no sampled swap growth.
The private listener, mount and leases cleared, and the temporary
image was removed. Use `--combined-16k-context` with the exact staged
16K adapter and its SHA-256 for another private run. The installed 8K
profile remains the qualified choice for this bounded Pi workflow.
The native result SHA-256 is `523874e685e56256d6ded75dd4e04cd45b4c2d87a2d85fb2fa6a482e064b9244`.

#### Interrupt startup while the signed image is being checked

The M5 Pro fixture observed the exact read-only image device and its
owned `codesign` verifier while the disposable supervisor was staging.
It paused and re-attested that supervisor, queued SIGTERM and resumed it.
The adapter reaped the verifier before starting an oMLX listener.
The image detached, scratch and both accelerator leases were removed,
and the same launchd registration stayed idle until one explicit cold
restart. The fixture sent zero inference requests. It uses
`--approved-private-mounted-signing-interrupt` and declines the trial
if the signer has already left the verified window.

The receipt SHA-256 for graceful shutdown is
`cac635f2f70fd334c2da755ca691a41e9b6baa2dfc95edb8e277f10fe3cfd142`.

#### Reconcile after supervisor loss during mounted verification

The adapter records the exact read-only image, scratch identity and
verifier before permitting model spawn. The M5 Pro replay used
`--approved-private-mounted-signing-loss` to end the disposable
supervisor during verification. The original mount and both leases
survived. The signer had exited when the fixture checked it after
supervisor loss. Explicit generation reconciliation detached the image
and released both leases while keeping the original registration idle.
One explicit restart obtained a new cold listener, and rollback removed
the private registration and temporary image. No inference requests
were sent.

The first attempt was inconclusive because the fixture expected refusal
while the signer was live and discarded the apply response. The updated
fixture records that response and requires independent signer absence
and verified teardown if the signer exits between preview and apply.
The passing native replay exercised the already-exited signer case.
CPU coverage exercises refusal while the recorded signer is still
present. Unwitnessed attach and model spawn remain fenced.

The passing receipt SHA-256 is
`27de1dcafd0148fb312263adabbf712d62573916cdfd517de32a2e19503a37ba`.

#### Matched native oMLX speculation benchmark

[The artifact pins](mac-omlx-qwen4-pins.json) select oMLX 0.8.6rc2 and the
maintainer's native Qwen4 oQ2.5h checkpoint. The release image matched its
published SHA-256 on the Mac. The signed 0.8.6rc2 runtime accepted both
MTP and DFlash2 in its metadata-only eligibility checks at 4K. The checkpoint's index declares
76 MTP tensors. Its tokenizer and processor Python files have the
same Git blob IDs as the upstream Qwen checkpoint. The publisher
lists about 14.0 GiB of weights in RAM with SSD n-gram offload enabled,
plus runtime buffers and the KV cache. The pinned checkpoint takes
about 26.0 GiB on disk.
[Release notes](https://github.com/jundot/omlx/releases/tag/v0.8.6rc2) · [Pinned MLX checkpoint](https://huggingface.co/Jundot/Qwen4-35B-A3B-oQ2.5h-mtp/tree/eef9f15679a025e29e548d878247ffee077db964)

Use the native MLX engine and one 4K slot for both trials. Enable
`qwen4_ple_ssd_offload` and leave MoE expert offload disabled in both
arms. Enable `mtp_enabled` for Lightning MTP or `dflash_enabled` with
the pinned RadixArk draft for DFlash2. Verify active speculation on
each timed request and preserve the same prompts, sampling,
reasoning, and cache policy.

On 2026-12-14, the M5 Pro completed both modes with the exact same
Qwen4 checkpoint and the same two 192-token decode prompts. The mode gate
confirmed native speculative work in both prompts. Each passing arm
returned the expected text marker and completed the same two-turn tool
exchange. The Mac used 24 GiB of unified memory and hosted one slot.

| Passing arm | Short code decode | Short prose decode | Cold marker wall time | Tool call and follow-up |
| --- | ---: | ---: | ---: | ---: |
| MTP retry | 55.78 t/s | 92.63 t/s | 8.38 s | 2.70 s + 0.23 s |
| DFlash2 | 48.75 t/s | 69.30 t/s | 8.03 s | 2.78 s + 0.22 s |

The first cold MTP attempt reached critical memory pressure before returning
text. System swap increased from 703 to 3,757 MiB across that attempt. The
fixture stopped the listener. DFlash2 ran next, followed by one MTP retry
under the same guard. Both passing arms reached warning pressure, returned
to normal, and had no observed net swap growth across the arm. These rates
describe the two short prompts in the observed run order. Matched coding
acceptance, repeated cold starts and sustained memory behavior need separate
measurements.

All 18 temporary checkpoint files were verified and removed after both
passing receipts had been saved. Available disk space increased from
105.59 GB to 133.52 GB during cleanup. The listeners closed and the
benchmark leases released. A subsequent cleanup removed 10.87 GB of
older Qwen3.8 test weights and a partial installer, bringing available
space to 144.39 GB. Its pinned manifest and benchmark receipts were kept.

Reproduce each arm with the signed release image mounted read-only and the
destination's exclusive Mac benchmark leases held. Use Python 3.11 or newer
and a fresh private output directory for each arm. The comparator checks the
pinned artifact hashes and uses a loopback-only process sandbox and memory
pressure guard.

```bash
python3 -I -B docs/bench/mac-qwen4-native-compare.py \
  "$private_arm_directory" "$verified_image_mount" mtp "$checkpoint" \
  docs/bench/mac-omlx-qwen4-pins.json "$pinned_radixark_draft"
```

For the DFlash2 arm, pass `dflash2` and a separate output directory.

The selected native Mac candidate is oQ2.5h with DFlash2. To exercise Pi on
the same loaded 4K profile, add `--pi-runtime "$pinned_pi_runtime"` and
`--pi-source "$frozen_fixture_source"`. The two stock Pi tasks use the same
source, tool profiles and acceptance checks as the measured 8K GGUF
oMLX/Splash fallback. They run against the exact loopback listener inside
their own sandbox. The comparison receipt reports their acceptance and
usage separately from the native decode and tool checks.

### Bounded Qwen4 regression edit, 2026-12-14

Stock Pi 1.10.0 used the one-slot 8K Qwen4 GGUF/DFlash2 oMLX profile
and its existing sandbox to edit one file in a disposable checkout of
`9ab4db1`. The two tools completed without error in 19.927 seconds.
The independent check reproduced the collector failure with the new
test on the old parser and passed after the repair. The listener stopped
and both Mac leases released.

The operator used the pinned SSH route. The Strix Herdr source had no
configured peer for managed dispatch and report acknowledgment. The
collector repair recovers the saved Gemma reply without changing its
score. The reply failed the bare-JSON rubric, leaving one scored case
and eleven unrun.

### Managed Mac Pi edit and durable report, 2026-12-14

The physical Strix source and M5 Pro destination used disposable Herdr
0.1.23 cores over the pinned SSH identity. HOS approved and dispatched one
worker to an exact disposable revision carrying the frozen attribution
source. Stock Pi 1.10.0 completed the existing bounded parser edit against
the owned one-slot 8K Qwen4 GGUF/DFlash2 oMLX listener. The read and edit
tools and all five independent parser assertions passed. Three native
model calls were recorded, with 1,694 tokens in the largest call.

The original worker completed while the native route was disconnected,
and replayed its callback once after reconnecting. The source verifier
bound the Pi session and transcript digests to one durable report and
acknowledged it under the original generation. The checkout stayed clean.
Both private cores exited. The Mac adapter stopped the listener, detached
the image, removed the private job, released both accelerator leases,
and left macOS at normal pressure. No persistent Herdr machine profile was
needed. Use this 8K profile for bounded native Mac coding. Production peer
enrollment and automated observation remain separately scoped.

To reproduce the explicitly scoped proof, start the private Mac service
with `hos-mac-gpu` and use the exact PID and port from its ready receipt.
Run the existing destination approval fixture from the Strix host.

```bash
python3 -B tests/fixtures/private_hc_authenticated_partition.py \
  --hc "$source_hc" --ssh-host "$mac_host" --ssh-host-key-alias "$mac_host_key_alias" \
  --remote-hc "$mac_hc" --ssh-timeout 30 --dispatch-remote-spawn \
  --mac-omlx-listener "$listener_pid" "$listener_port" --mac-pi-runtime "$mac_pi_runtime"
```

Stop and roll back the private service after the replay. The physical
verification receipt SHA-256 is
`08f8e1f08e444a4be29621d08ef3617236a9f70135fbfbf3de878cad8bca30e2`.
