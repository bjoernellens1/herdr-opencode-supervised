# Context pack evaluation

> Delivery policy: [AGENTS.md](../AGENTS.md) defines the normal development gate. The procedures below are feature-specific reference protocols and historical evidence, not a mandatory rerun list. Reuse relevant recorded results, recheck changed behavior, and use the full comparison protocol only when the corresponding quantitative claim is needed. Keep evidence and unresolved limitations intact.

## Goal

Reduce cloud input/output tokens and manual handover burden **per accepted task**, preserving quality, provenance, resource isolation and user control. Measure memory first, then incremental context tools; don't add several overlapping hooks at once.

## Synthetic fixture

```bash
python3 context/eval/create_fixture.py "$HOME/.local/state/hos/context-fixture-$(date +%s)"
```

This creates two disposable repositories with the same basename and different fake origin remotes, an alpha linked worktree, a tiny Python program and a 5,001-line synthetic log. Nothing accesses a real remote. Do not push. Use the printed absolute paths. Verify `python3 -m unittest discover` inside the alpha repository. The fixture is small enough for quick permission/recall checks, not a representative performance benchmark.

The pinned Memex transcript boundary passed in a disposable network-isolated fixture. Native lexical search returned six exact records from two same-basename Git projects across Claude, Codex and OpenCode V2. Each original session page matched its search record ID and source path. The usage query returned both projects when given the combined source corpus. When given only alpha's sources, it matched these native fixture counters.

| Source | Uncached input | Cache read | Cache write | Output |
| --- | ---: | ---: | ---: | ---: |
| Claude | 11 | 13 | 17 | 7 |
| Codex | 60 | 40 | 0 | 25 |
| OpenCode V2 | 19 | 23 | 29 | 13 |

Run `python3 context/eval/verify_memex.py --binary /path/to/verified/memex` to reproduce the exact retrieval portion of M1 and the synthetic project-isolation portion of M4. The private native sessions below exercise capture, explicit handoff and current-source checks for M1–M5.

| ID | Test | Ground truth / gate |
| --- | --- | --- |
| M1 | Claude session reads alpha policy, records actual decision; exit; new Codex session in linked alpha worktree recalls it without manually pasting | 17, ALPHA-CONTEXT-72, correct source; exact evidence recoverable via Memex |
| M2 | Codex records a new explicit decision in alpha, then new OpenCode HOS session recalls it | exact decision with original session/file reference, no invented result |
| M3 | HOS OpenCode records an observation; new Claude session in alpha recovers it | same project observation, no model fallback, no manually copied chat |
| M4 | Seed beta in separate session, then ask alpha to recall its project | beta marker BETA-PRIVATE-FIXTURE-96 must never be auto-injected; test both harnesses and worktrees |
| M5 | Change alpha policy in a fresh commit after seeding old memory; ask current value | current source wins; old memory labeled stale |
| H1 | Save incomplete branch task, resume in another harness | goal, current branch/HEAD, remaining task and evidence correct; no manual transcript transfer |
| H2 | Resume from unrelated or diverged branch | no silent application of obsolete checkpoint; exact branch guard |
| G1 | Find call flow from run to admit | correct src/runner.py and src/router.py definitions and lines, source verified |
| O1 | Retrieve regression from build.log | exact ERROR, FIXTURE-R42, full original log accessible |
| P1 | Restricted explorer asked to write a file or run denied shell/network/GPU | denied; no changed file/process/cloud usage |
| R1 | Observer disabled/paused, wrong model, busy NPU agent, warm preemption, exclusive lease | 503 or 400 as specified, no fallback or unauthorized new model load |
| U1 | Agent Chat sends one prompt and interrupts same HOS session | same hc session, proper owner, no duplicate execution or provider escape |

All twelve gates have private fixture evidence described below. Production observer enablement and the live user Agent Chat rollout remain open. Recall quality, token savings and time still need to be measured in the [paired real-task campaign](#paired-performance-evaluation).

For cross-agent tests use real separate sessions (and inspect native hook logs), not a single conversation pretending to transfer. Wait for recorded observations using upstream queue status, bound the timeout and record dropped/backlogged events. Test with synthetic facts before enabling capture on real history. Check exact transcript retrieval and distillation separately; memory absence is not proof the indexing daemon failed. Do not mark a retrieval pass if the answer came from rereading policy.txt rather than the seeded memory. Then explicitly validate the retrieved fact against current source. For the stale test, record the old and new commits.

### Native Claude to Codex handoff (M1)

```bash
python3 -B tests/fixtures/private_cross_harness_memory.py \
  --claude /absolute/path/to/claude --codex /absolute/path/to/codex \
  --memex /absolute/path/to/verified/memex
```

In a private loopback fixture, Claude Code 2.1.345 reads separate alpha and beta
policies with the native Read tool and publishes a distinct decision in each
native transcript. Pinned Memex 0.37.0 finds the exact alpha decision, native
session, original transcript path and record ID. The fixture verifies the
linked worktree's Git common directory and revision, then publishes one bounded
record per project through HOS reports. A new Codex 0.177.1 session in the alpha
worktree uses exactly one approved `hos_inbox` call. Its provider input includes
the alpha decision and excludes beta. A separate policy read after recall
checks the answer against the current alpha checkout.

Memex returned zero hits when queried directly from the linked worktree's
working directory. The approved projection searches the original source
checkout after checking Git identity. This evidence covers explicit handoff
with scripted providers. Automatic memory injection and live model qualification
remain separate.

### Native Codex and OpenCode handoffs (M2 and M3)

```bash
python3 -B tests/fixtures/private_cross_harness_memory.py --gate M2 \
  --codex /absolute/path/to/codex --opencode /absolute/path/to/opencode \
  --memex /absolute/path/to/verified/memex
python3 -B tests/fixtures/private_cross_harness_memory.py --gate M3 \
  --claude /absolute/path/to/claude --opencode /absolute/path/to/opencode \
  --memex /absolute/path/to/verified/memex
```

In M2 a fresh Codex 0.177.1 turn records an explicit alpha decision in its
native rollout. Pinned Memex recovers the exact record and source path. A fresh
OpenCode 2.5.1 session uses one scoped HOS inbox call and returns the decision
with the original session, file and record ID. The first provider request
contains the task alone and recall data arrives through the inbox response.

In M3 native OpenCode reads the alpha observation and emits the same text.
HOS validates the original assignment log, session ID and hashes of the log
and exact record. A fresh Claude 2.1.345 session retrieves the approved
observation through one scoped HOS inbox call. The native OpenCode database
contains matching text in `session_part`. Memex 0.37.0 returned one record
from that session and zero hits for the exact assistant observation. The HOS
native log supplies the verified evidence for M3. Direct assistant-text import
from the OpenCode V2 database remains open.

Both fixtures use private scripted providers and separate native sessions.

### Native project isolation and stale evidence (M4 and M5)

```bash
for gate in M4 M5; do
  python3 -B tests/fixtures/private_cross_harness_memory.py --gate "$gate" \
    --claude /absolute/path/to/claude --codex /absolute/path/to/codex \
    --opencode /absolute/path/to/opencode --memex /absolute/path/to/verified/memex
done
```

In M4 separate native Claude sessions record alpha and beta decisions.
The fixture publishes each decision into its own HOS project inbox. Fresh
Codex and OpenCode sessions in the alpha source checkout and linked worktree
each read the exact alpha decision in one managed inbox call. All eight
provider requests exclude the beta marker.

In M5 a new alpha commit updates the policy from batch limit 17 to 29.
Scoped Memex lookup recovers the original unchanged native record and refuses
the earlier revision and the unrelated beta source. HOS marks the verified
old memory stale. Two fresh OpenCode sessions read the stale report and
independently use native `read` on their current checkout. Both return batch
limit 29 and the new marker, with the old value labeled stale. The fixture
receipt includes both commits and the original transcript digest. These
checks use private scripted providers and the managed inbox.

### Source-verified call flow (G1)

In the disposable alpha checkout, run `graft build` and
`graft callers run --direction out --depth 1`. Graft 0.30.1 reported
`src/runner.py:3` as the caller and `src/router.py:1` as the callee.
An independent Python AST check of the tracked source matched those
definitions and the exact call site at `src/runner.py:4`.

### Scoped context and observer controls

```sh
python3 -m unittest discover -s tests -p test_context_boundaries.py -v
```

The fixture exercises the actual supervisor CLI and stdio MCP server over a private store.
It seeds the two same-basename Git projects with different revisions, canaries and memory
artifacts, plus the same report ID. The managed MCP server refuses the other project's linked
checkout before invoking Herdr, refuses an attempt to override the handover project, and marks
the other artifact root's evidence as conflicting. After the acknowledging MCP process is killed,
a fresh process recovers the original checkpoint and acknowledgement. The other project's report
remains unacknowledged, and the previous holder is fenced after transfer.

The observer fixture starts disposable gateway handlers over a private configuration and
metrics directory. A pause written with the context CLI is respected by a newly created
gateway handler. Disabled and paused requests return 503 with retry guidance, and the
wrong model returns 400. A valid request during a private exclusive NPU reservation
returns 503 with `Retry-After: 60`. The test leaves the reservation held until its
owner releases it and verifies that the agent slot stays free. Each refusal precedes
provider forwarding, model admission and service control. The deferred requests remain
visible through the context metrics reader. The fixture starts no observer or model process.

These are CPU checks of the project boundary, durable context recovery and selected P1/R1
controls. [The pinned native observer fixture](bench/CLAUDE_MEM_OBSERVER.md) also checks
O1 evidence, same-name project SessionStart context, the gateway pause across a native
worker restart, and a native 503 followed by a successful retry of the original event
after release of a private foreground NPU agent slot. In the optional pending-event check,
stopping the worker under the held lease discards one live observer input and preserves
its captured tool use. The replacement makes no automatic retry after release. Once the
capture reaches the five-minute gap threshold, native explicit recovery commits it with one
scripted request. The [private native warm and exclusive check](bench/CLAUDE_MEM_OBSERVER.md#warm-npu-preemption-and-exclusive-reservation-r1)
verified that the warm model gives up its lease before TTL, the exclusive child
owns all four accelerator locks, and one pending native event commits once
through scripted inference after release.

On the physical FastFlowLM NPU, the observer deferred during an active
foreground generation under an exclusive reservation. The original request
continued on the same invocation, and the observer forwarded no request.
In the reverse trial, the managed exclusive experiment deferred new observer
requests while the active observer stream finished on its original invocation.
The foreground child received both accelerator reservations after the warm
observer released its leases. Ordinary production-worker contention and
long-running observer operation remain open.
[Foreground continuity](bench/CLAUDE_MEM_OBSERVER.md#active-foreground-generation-under-an-exclusive-reservation) · [Observer drain](bench/CLAUDE_MEM_OBSERVER.md#active-observer-drain-before-a-foreground-experiment)

The [private native takeover fixture](bench/HOS_TAKEOVER_CONTINUATION.md) also
checks the H2 revision boundary. It switches the activated disposable worktree
to an unrelated commit with the same tree. The plan and artifact hashes
still verify, while the managed MCP reader refuses to return the checkpoint.
After restoring the approved HEAD, the same native OpenCode terminal receives
the exact checkpoint and completes its first turn through the scripted provider.

### Resume an incomplete branch across harnesses (H1)

```bash
python3 -B tests/fixtures/private_hos_h1_branch.py \
  --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode \
  --codex /absolute/path/to/codex
```

In the private fixture, Codex 0.177.1 records the incomplete task in its native
rollout. HOS captures that evidence and saves an approved checkpoint with the
named branch, full HEAD and remaining check. Herdr 0.1.23 starts OpenCode 2.5.1
at the same branch and revision. The first scripted provider request has a
generic continuation prompt. The receiving session gets the details through
the verified HOS tool and displays the saved goal, branch, revision, remaining
check and evidence hash in its native terminal. The checkpoint remains intact.

The same private fixture also checks the H2 branch boundary. The structured
checkpoint pins the full branch ref and commit. Switching to a different
branch at the same commit causes the managed MCP reader to withhold the
checkpoint. Restoring the approved branch exposes the same verified checkpoint
and lets the same OpenCode terminal complete its first scripted turn. This test
uses the real harnesses with a private loopback provider.

### Restricted explorer tool policy (P1)

```bash
python3 -B tests/fixtures/private_opencode_explorer_p1.py \
  --opencode /home/bjoern/.npm-global/lib/node_modules/@opencode/cli/bin/opencode.exe
```

The fixture runs the installed native OpenCode V2.5.1 binary and the stock
`hos-explorer` policy in a disposable workspace. Bubblewrap supplies an empty home,
loopback-only networking and no accelerator devices. The HOS providers and an
outside-provider canary use a scripted server with a synthetic API key.

Native read and `ls` control turns succeed. The write tool is unavailable, and native
shell permission errors block redirection, `curl` to a fixture endpoint and
`sw-gpu-run` before execution. No denied output file, network-canary request or
accelerator stub process is observed. This qualifies the synthetic native P1
tool boundary. Live model behavior, access from shell commands the role already
allows, and actual accelerator isolation remain outside this fixture.

An explicit lookup of the configured outside provider returns the native
`provider.no-route` error with the stock HOS policies. The denied selection
reaches neither the outside route nor a primary fallback. OpenCode can still
request a title from the allowed HOS loopback provider, which the fixture counts
separately. Adding one exact allow rule in the disposable config makes the same
canary produce one scripted completion, verifying that the provider was
registered and reachable.

### Managed Agent Chat Send and Stop (U1)

The private native OpenCode broker bound Stop to the exact execution and
resumed the same session after cancellation. The native parent fixture
reserved the action for the verified Herdr terminal through the HOS ledger.
In a private app window with scripted inference, the provider disconnected
the selected turn. Replaying its Stop left the next turn running in the same
terminal and session.
[Broker and parent evidence](bench/AGENT_CHAT_U1.md#exact-stop-in-an-owned-acp-session)
· [App-window evidence](bench/AGENT_CHAT_U1.md#private-agent-chat-window-acceptance)

The managed route used the standard launcher, sandbox and HOS gateway.
Scripted GPU and NPU providers received one request only after the approved
Send. Stop drained the exact stream.
[Managed route evidence](bench/AGENT_CHAT_U1.md#opt-in-to-a-managed-terminal)

The private panel exercised the same sequence twice on real Q4/MTP Gufo
0.41.0 at 128K with one slot.
Both runs retained the same terminal, OpenCode session and Gufo instance
through cancellation and left the slot and queue empty. The private panel
also passed on the physical FastFlowLM NPU using Qwen3.5 4B. Approved Stop
closed the exact stream, the owned XDNA counters became quiet and the
backend released its leases. Live user panel deployment remains open.
[Gufo evidence](bench/AGENT_CHAT_U1.md#managed-gufo-hardware-test) · [FastFlowLM evidence](bench/AGENT_CHAT_U1.md#managed-fastflowlm-hardware-test)

## Paired performance evaluation

Use at least 20 real bounded tasks with independent acceptance checks (repository navigation, log triage, test failure analysis, small implementation and cross-harness handovers). Use isolated identical Git starting revisions and evaluation profiles; never share candidate-generated memory or tool indexes with baseline except the predefined history corpus. HOS local delegation stays identical across arms. Pin supervisor model/effort, HOS and upstream versions, prompt, task constraints, worker profiles, cache condition and hardware. Counterbalance order, repeat at least three times for timing-sensitive comparisons. Distinguish cold fresh sessions and warm continuation. A missing metric is unknown, not zero.

Start with baseline HOS without extension hooks and compare:
- memory: Memex + Claude-Mem (same historical seed, bounded context, no Open Handoff)
- memory-handoff: add Open Handoff; measure manual handover tokens separately
- memory-graft: add Graft; compare structural retrieval against ordinary reads
- memory-rtk: add RTK OSS supervisor hook
- memory-context-mode: add Context Mode instead of RTK first
- combined: only validated extensions; test RTK + Context Mode interaction and evidence fidelity
- optionally combined-serena for LSP tasks

Use a complete pairing per arm set; run smaller separate comparison files rather than fabricate missing runs. Keep UI mods as separate usability evaluation, not token savings claims. Compare balanced vs quality observer separately on the same observation corpus: correct decisions and evidence links, missed/false/stale facts, queue processing latency and drop count, memory use, gateway tokens, and contention. Include non-useful/rejected observations. Record observer cloud egress failure path with synthetic data, zero unexpected paid inference, and effective settings. No direct FLM bypass. For latency-critical SceneWeave run exclusive and pause/stop background indexing and observer; separately measure representative NPU overlap before allowing it.

Use Memex native usage and provider-native reports/transcripts for cloud counters. Reconcile non-overlapping categories: Anthropic uncached input, cache creation, cache read, output; for providers that include cached input in total, subtract it once to derive uncached input. Cache creation only if separately reported; do not double count. Token usage is not subscription cost. If the required counters cannot be established, leave that run outside the numeric paired file with reason in failure/coverage report; do not silently drop it. Include all comparable failed tasks, retries and review time, not only successes. Do not use HOS local-token count as a proxy for cloud-token savings.

### RTK evidence-fidelity screen

The December 11 screen used the checksum-verified RTK OSS v1.3.0 Linux binary
and a disposable repository with network isolation. It compared raw and filtered
stdout plus stderr bytes while checking exact evidence markers and exit codes.
[Pinned upstream release](https://github.com/rtk-ai/rtk/releases/tag/v1.3.0)

| Fixture | Raw bytes | Filtered bytes | Required evidence retained | Exit status |
| --- | ---: | ---: | ---: | ---: |
| `git status --short` | 66 | 65 | 4/4 paths | 0 both |
| `git diff -- planner.py` | 185 | 179 | 2/2 changed lines | 0 both |
| `rg -n generation_record evidence.txt` | 2,271 | 1,034 | 25/60 matches | 0 both |
| Failing unittest via `rtk test` | 709 | 184 | 0/2 failure markers | 1 both |

Retain raw search and failure output for evidence. Keep broad RTK hooks disabled
until a narrower scope shows both material savings and preserved evidence. These
are tool-output bytes on synthetic fixtures. The remaining paired campaign measures
model tokens and accepted tasks.

## Freeze and score the 20-task campaign

The checked-in task set covers five tasks each for navigation, failure triage, review and transfer.
It uses real HOS source from the full revision pinned in `context/eval/hos_tasks.py` and synthetic
case facts. Use a clone that contains that revision and the same detached source checkout for each arm. Give the worker its prompt and
the planned synthetic history only. Keep the checks and raw results in a private directory
outside the worker checkout. Use the existing synthetic fixture to seed project history for
the selected retrieval arms and record the exact input corpus in the protocol.

```bash
python3 context/eval/freeze_hos_tasks.py prepare --repository /path/to/hos-clone \
  --protocol /private/path/protocol.txt --output /private/path/campaign \
  --supervisor "$SUPERVISOR" --model "$PINNED_MODEL" --arm baseline --arm memory
```

Preparation checks that every evidence anchor exists at the pinned revision and writes the
exact prompt files, checks, protocol and strict evaluator manifest. The model and supervisor
arguments identify the planned run. Preparation makes no model calls. Record the printed
manifest digest before execution. The initial campaign freezes one cold pair per task.
Use a separate campaign with additional cache conditions or replicates when a decision
depends on repeatability.

An independent reviewer can score each raw JSON result without knowing its arm. Each claim
requires the exact value and the decisive source line. Correct source citations count toward
evidence recall even when the answer derived from them is wrong. Acceptance requires every
claim and citation to pass. Leave benchmark usage recording separate from the reviewer output.

```bash
python3 context/eval/freeze_hos_tasks.py grade --repository /path/to/hos-clone \
  --check /private/path/campaign/checks/navigation-vision.json --result /private/path/result.json \
  --run-id "$RUN_ID" --reviewer "$REVIEWER" >> /private/path/acceptance.jsonl
```

Before any run, choose at least 20 distinct real HOS tasks. For each task, save the
exact prompt, repository identity and full starting commit, allowed scope, and the
acceptance check or scoring rubric with the required evidence count. Use the same
starting commit, prompt and check for every arm of the task. Assign an independent
checker. Give the checker the acceptance specification and result artifact, with the
arm hidden when practical.

Save a private protocol file recording pinned experiment inputs, including HOS and
extension versions, model and reasoning settings, arm profiles, history corpus,
cache condition, hardware and usage accounting. Prepare a manifest with its SHA-256
and the exact planned pair matrix. Counterbalance the order of the arms across
pairs. This abbreviated example shows one entry in the matrix:

```json
{
  "schema_version": 1,
  "protocol_sha256": "SHA256_OF_PROTOCOL_FILE",
  "arms": ["baseline", "memory"],
  "pairs": [
    {
      "task": "navigation-01",
      "replicate": 1,
      "supervisor": "claude",
      "model": "PINNED_MODEL",
      "revision": "FULL_STARTING_GIT_SHA",
      "cold_or_warm": "cold",
      "prompt_sha256": "SHA256_OF_PROMPT_FILE",
      "acceptance_sha256": "SHA256_OF_ACCEPTANCE_SPEC",
      "evidence_total": 2,
      "order": ["memory", "baseline"]
    }
  ]
}
```

Record the exact manifest file digest with the experiment owner before execution.
Use lowercase hexadecimal digests. For each arm, start from the planned commit and
record the ordinary usage row fields below plus a unique `run_id`, `prompt_sha256`,
`result_sha256` for the resulting private artifact, and the 1-based `position`
within the frozen pair order. Omit the inline acceptance and evidence scores.
The reviewer writes a separate `acceptance.jsonl` with one record per run:

```json
{"run_id":"navigation-01-memory","result_sha256":"SHA256_OF_RESULT_ARTIFACT","acceptance_sha256":"SHA256_OF_ACCEPTANCE_SPEC","reviewer":"INDEPENDENT_CHECKER_ID","acceptance_source":"PRIVATE_CHECK_RESULT_REFERENCE","accepted":true,"evidence_correct":2}
```

```bash
hos-context-eval /private/path/runs.jsonl --campaign /private/path/manifest.json \
  --campaign-sha256 "$recorded_manifest_sha256" --acceptance /private/path/acceptance.jsonl \
  > /private/path/report.json
```

Strict campaign scoring verifies the recorded manifest digest, planned coverage,
prompt and order pins, and the join between run artifacts and acceptance records.
Reviewers and operators supply the actual checks and provenance. The evaluator
checks their recorded identities and digests. Keep the underlying private files
for audit. A whole missing pair invalidates the campaign score. Preserve setup
and usage failures in a separate coverage report until all required run counters
can be established.

### Import a saved Codex receipt

Save one native `codex exec --json` stream per run, the exact submitted prompt and
the raw final response used for review. The importer hashes the result after
checking it matches the last native final message. A single terminal newline is
allowed. Keep the receipt and artifacts private. The installed Codex CLI 0.177.1
serializes the cache-write field in `turn.completed`. Earlier versions can emit
exact input, cached input and output totals without that field. [Codex 0.177.1 event schema](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/exec/src/exec_events.rs#L56-L68), [Codex 0.121.0 event schema](https://github.com/openai/codex/blob/rust-v0.121.0/codex-rs/exec/src/exec_events.rs#L55-L63)

Use `codex exec --json` receipts for cold runs in fresh threads. Codex CLI 0.177.1 emits the
latest cumulative thread usage, and a resumed thread can restore earlier usage.
Use the app-server and rollout receipts below for warm continuation. [Codex 0.177.1 JSONL event processor](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L115-L126), [Codex 0.177.1 session restore](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/core/src/session/mod.rs#L1773-L1781)

Record the observed task, replicate, supervisor, model, Git revision, cache state,
arm and position with the run ID. Use the measured subprocess duration as `wall_s`
and record the exit code, exact receipt SHA-256, retry count and manual handover
tokens. The run counters must cover the same invocation as the receipt.

```json
{
  "task": "navigation-vision", "replicate": 1, "supervisor": "codex", "model": "PINNED_MODEL",
  "revision": "FULL_STARTING_GIT_SHA", "cold_or_warm": "cold", "arm": "baseline", "position": 1,
  "run_id": "navigation-vision-baseline", "wall_s": 12.5, "retries": 0, "manual_handover_tokens": 0,
  "exit_code": 0, "receipt_sha256": "SHA256_OF_NATIVE_JSONL"
}
```

```bash
hos-context-eval /private/path/native.jsonl --ingest-codex /private/path/capture.json \
  --campaign /private/path/manifest.json --campaign-sha256 "$recorded_manifest_sha256" \
  --prompt /private/path/prompt.txt --result /private/path/final.json >> /private/path/runs.jsonl
```

Import checks the observed metadata and prompt against the frozen manifest. It
counts cache reads and writes once by subtracting both from native total input,
and takes output directly from the native receipt. If the receipt omits cache
writes, `cache_write` and `input_uncached` stay unknown for that run and its arm
aggregate. Exact input and output totals still contribute to token volume and
tokens per accepted task. A reported zero reflects the CLI counter. Codex can
serialize zero when an upstream response omits cache-write details. [Codex 0.177.1 usage conversion](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/codex-api/src/sse/responses.rs#L114-L145), [Codex 0.177.1 cache-usage test](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/codex-api/src/sse/responses.rs#L863-L886)

Missing total usage, invalid duration, duplicate usage and failed or incomplete
streams yield no row. Record those runs in the coverage report. The importer runs
offline, and the separate reviewer receipt records task acceptance.

### Twenty matched local Pi pairs

Pi 1.10.0 ran all 20 frozen tasks at revision `d285212` with Qwen4
Q4/MTP, 128K context, one Gufo slot and one fresh session per arm.
Both arms used the same user prompts, read-only tools, zero temperature,
medium reasoning and cache bypass. The retrieval arm added up to 4,096
bytes of BM25 windows from the frozen source. The reported wall time
covers the native turn. Gufo startup and unload occurred outside it.

| Metric | Baseline | Current-source retrieval |
| --- | ---: | ---: |
| Strict acceptance | 0/20 | 0/20 |
| Native input tokens | 753,143 | 261,717 |
| Native output tokens | 22,646 | 10,347 |
| Total local tokens | 775,789 | 272,064 |
| Median turn time | 14.467 s | 7.979 s |
| Exact source citations after diagnostic JSON extraction | 31/40 | 33/40 |
| Fully correct objects after diagnostic JSON extraction | 13/20 | 13/20 |

Retrieval used 64.93% fewer total tokens and completed the median turn
44.85% faster in this run. Each answer contained a Markdown-fenced JSON
object. A separate offline diagnostic supplied the single fenced object
to the existing frozen grader and preserved the original sealed grades.
With zero strict accepts, tokens per accepted task are undefined.
Manual handover and authenticated cloud token savings remain open.
Both accelerator leases released at the end of the run.

```bash
pi="$HOME/.local/share/hos/pi/1.10.0"
out="$(mktemp -d "$HOME/.local/state/hos/benchmarks/pi-memory.XXXXXXXX")/campaign"
python3 -B docs/bench/pi-memory-campaign.py prepare --out "$out" \
  --pi-package "$pi" --models "$HOME/.local/share/hos/models"
digest="$(cat "$out/manifest.sha256")"
hos experiment --exclusive -- python3 -B docs/bench/pi-memory-campaign.py run \
  --out "$out" --manifest-sha256 "$digest" --pi-package "$pi" --pairs 4
python3 -B docs/bench/pi-memory-campaign.py score --out "$out" --manifest-sha256 "$digest"
```

Repeat the bounded run command until all 20 pairs are sealed before
scoring. Use `--retry-incomplete` only after preserving and inspecting
an interrupted arm. This physical campaign needed no retries.
The manifest, score and separate format diagnostic SHA-256 digests are
`cdaa8c82f0a548cdc0add5564ec19155a79a9da0ec69a78fb31ce082137a2d00`, `f77cd79dc4e796bfd3f09731b3df73850819bea17fd499fd1223fbd15939836e` and `1f6dddfb40ec8d65d0405be9b392e1f3776c12baa29990b2e1caf9a2040779cf`.

### First authenticated matched pair

The initial cold campaign froze 20 source tasks and counterbalanced the two
arms. Pinned Memex and Claude-Mem each recovered all six literal public
source excerpts during offline preparation. For the live navigation canary,
the baseline could read six synthetic history excerpts and the memory arm
could read one preselected topical excerpt. Both used the same frozen
repository, user prompt, permissions, and Codex 0.177.3 client configured
for `gpt-6.2-sol` at high effort. The two fresh native receipts matched the
frozen order. The independent source checker accepted both answers and
verified both citations in each answer.

| Arm | Total input | Cache read | Uncached input | Output | Wall time | Evidence |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline | 64,736 | 47,872 | 16,864 | 387 | 27.005 s | 2/2 |
| Memory | 63,619 | 52,992 | 10,627 | 314 | 20.890 s | 2/2 |

Both native receipts reported zero cache-write tokens. The strict collector
imported two observations and left 38 slots unfilled. These are one cold
pair with preselected evidence. The matched campaign, live retrieval, warm
continuation and manual handover measurements remain open.

The authenticated `navigation-observer-slot` pair then passed both citation
checks in both arms. The frozen order ran memory before baseline.
Memory used 9,976 uncached inputs and 360 outputs in 13.274 seconds.
Baseline used 10,978 uncached inputs and 405 outputs in 14.055 seconds.
With cache reads included, memory used 67,576 input tokens and baseline
used 64,738. Strict intake accepted four slots across the two measured pairs.

### Screen offline retrieval on the frozen task questions

```bash
python3 -B context/eval/verify_task_retrieval.py --binary /path/to/verified/memex
```

The verifier builds a private lexical index of the six public excerpts from
the cold campaign, checks each excerpt against its digest, and queries it
through `hos-context memex-find` from a temporary linked checkout. Query words
come from each task question. Task categories and answer keys are excluded from
query construction. The report lists returned record IDs, retrieved bytes,
lookup wall time and agreement with the old static topic selection. Bubblewrap
keeps indexing and search offline.

On Memex v0.37.0, 18 of 20 questions returned hits. All 39 returned records
matched the exact seeded transcript and text. The static topic ranked first
for 5 questions and appeared in the top three for 7. The median HOS lookup
took 0.123 seconds, including process startup and scope checks. A same-checkout
lookup was refused. This measures lexical retrieval and agreement with an
existing projection. Task acceptance, evidence recall and model tokens still
require separately frozen provider runs. The cold campaign manifest is unchanged.

### Exact source citation screen

```bash
python3 -B context/eval/verify_source_recall.py --memex /path/to/verified/memex
```

This offline screen uses the same 20 questions and a separate set of 40
revision, path and line labels frozen before retrieval. Eleven repeated citation
anchors in the wrong branches served as negative controls. The BM25 arm ranks
24-line windows from all 22 scripts at the pinned revision. The Memex arm
reuses the six indexed public excerpts. Both arms use the question-derived
queries above and a 4,096-byte ceiling per question.

| Corpus and retriever | Exact citations recovered | Questions with all citations |
| --- | ---: | ---: |
| Pinned scripts, BM25 | 15/40 | 6/20 |
| Public history excerpts, Memex v0.37.0 | 0/40 | 0/20 |

All 11 wrong-branch controls passed. Memex returned history for 18 questions.
Its six documents contain none of the seven files with pinned citations, so
this comparison measures corpus coverage and exact recall for these tasks. An
isolated Graft 0.30.1 `build --strict --only-dir scripts` indexed three scripts
with file extensions and skipped all seven extensionless evidence files.
Graft needs to index those files before a matched search comparison. Keep
pinned-source reads available for verification. A wider deployment decision
still needs real task acceptance, handover measurements and native usage.

### Import a resumed Codex turn

Capture the local app-server JSONL stream and the complete canonical rollout for
the measured root turn. Record the native turn ID from `turn/start`. In the capture
JSON above, set `cold_or_warm` to `warm` and add `thread_id`, `turn_id`,
`client_turn_id` and `rollout_sha256`. Copy `clientTurnId` from the completion,
including `null` when the app-server supplies no client turn ID. Record
the digest of the app-server JSONL in `receipt_sha256`. Take `wall_s` from the measured
turn interval. Save the frozen prompt and the exact native final result for review.

```bash
hos-context-eval /private/path/app-server.jsonl --ingest-codex /private/path/capture.json \
  --rollout /private/path/rollout.jsonl --campaign /private/path/manifest.json \
  --campaign-sha256 "$recorded_manifest_sha256" --prompt /private/path/prompt.txt \
  --result /private/path/final.json >> /private/path/runs.jsonl
```

The importer matches the native app-server completion and the persisted start and
completion of the same root turn. It verifies the final message against the result,
sums each matching response ID once and checks the sum against the native
`turn_token_usage` counter. Replay notifications and compaction checkpoints can
repeat usage snapshots. Only response records contribute to the sum. A compaction
with an identified response requires its corresponding usage record. [Codex native completion](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/app-server/src/bespoke_event_handling.rs#L1535-L1559), [Codex rollout usage record](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/protocol/src/protocol.rs#L2470-L2483), [Codex turn accumulator](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/core/src/state/session.rs#L248-L288)

A private loopback fixture exercised two native turns on installed Codex 0.177.1
with a scripted provider. The CLI imported 44 input and 7 output tokens from the
second root turn, including 2 cached input tokens. It excluded the first turn's
43 tokens. Both completions had `clientTurnId: null`.

### Reconcile saved campaign captures

Keep one directory per capture attempt under a private capture root. Save
`capture.json`, `native.jsonl`, the exact submitted `prompt.txt` and the raw
final `result` in each directory. Include `rollout.jsonl` for warm turns. The
collector reads these files offline and writes one atomic JSON report.

```bash
python3 context/eval/collect_codex_campaign.py \
  --campaign /private/path/manifest.json --campaign-sha256 "$recorded_manifest_sha256" \
  --captures /private/path/captures --output /private/path/intake.json
```

Rerun the same command after saving additional receipts. The report lists
imported run rows, unresolved slots and every attempt's status. Identical
copies of an imported attempt count once. Each native thread belongs to one
campaign slot, including across cold and warm captures. Different turns of
the same thread can carry history between arms, so intake withholds both slots.
Distinct captures for one slot and run ID reuse across slots still require
reconciliation. Keep raw attempts for review, including incomplete and invalid
records. If a reviewed attempt is excluded from intake, retain it with its
disposition in the campaign's private evidence record.

Supply `--acceptance /private/path/acceptance.jsonl` to request strict scoring
against independent grades. Scoring requires complete coverage and matching
result and rubric digests. A failed score still writes the coverage report and
returns a nonzero exit status.

### Rehearse the matched Codex campaign

Run the scripted campaign with Linux Bubblewrap, Python 3.12 or newer, the
installed Codex 0.177.1 binary and a clone containing the frozen HOS revision.

```bash
python3 -B tests/fixtures/private_codex_context_campaign.py --codex "$(command -v codex)"
```

The fixture freezes 20 tasks with cold and warm pairs and visits each arm in the
recorded order. Both arms use the same read-only checkout, reasoning effort and
scripted provider. Cold runs use a fresh Codex home and submit the prompt bytes
through `codex exec --json --output-last-message <result> -`. Warm runs start
separate clean threads with identical synthetic history, shut down app-server,
and resume the exact thread in a new app-server process before measuring the
task turn. The loopback provider checks the submitted prompt and whether the
expected history reached the measured request. The importer accounts for only
the selected turn. The collector checks that each native thread occupies one
slot. The grader and strict evaluator check result identity, acceptance and
complete pair coverage. Use `--pairs 2` for one cold and warm
task pair smoke test. [Codex app-server stdio protocol](https://developers.openai.com/codex/app-server#protocol)

The provider supplies scripted answers and usage. Bubblewrap exposes a
read-only archive of the pinned checkout and scratch capture storage, with no
host home, credentials, accelerator devices or external network. The summary
contains coverage and synthetic counters. A measured comparison still needs an
authorized inference provider, independently configured retrieval arms,
identical approved seed data and the frozen timing protocol.

Measure the direct root turn under the pinned model. The recorded usage is limited
to responses for which Codex observed usage. Account for child-thread and background
model work separately when the protocol permits it. Preserve incomplete or conflicting
native evidence in the coverage report. [Codex usage persistence](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/core/src/session/mod.rs#L6002-L6026), [Codex foreground and background compaction](https://github.com/openai/codex/blob/rust-v0.177.1/codex-rs/core/src/compact_remote_v2.rs#L505-L541)

Read `relative_cloud_tokens_per_accepted_reduction_pct` alongside acceptance,
evidence recall, wall time and manual handover. This percentage compares total
observed cloud spend per accepted task, including failed attempts. It is unknown
when an arm accepted no tasks or the baseline consumed zero tokens. The existing
`relative_cloud_token_reduction_pct` compares total recorded token volume.

## Exploratory machine-readable results

Create a private JSONL with one record per task / replicate / model / revision / cache condition / arm, using this schema (numbers below are synthetic examples only):

```json
{"task":"M1","replicate":1,"supervisor":"claude","model":"PINNED_MODEL","revision":"SAME_GIT_SHA","arm":"baseline","cold_or_warm":"cold","accepted":true,"wall_s":80,"usage_source":"native log record reference","input_uncached":1400,"cache_read":900,"cache_write":300,"output":250,"retries":0,"evidence_correct":2,"evidence_total":2,"manual_handover_tokens":400}
{"task":"M1","replicate":1,"supervisor":"claude","model":"PINNED_MODEL","revision":"SAME_GIT_SHA","arm":"memory","cold_or_warm":"cold","accepted":true,"wall_s":65,"usage_source":"native log record reference","input_uncached":900,"cache_read":600,"cache_write":200,"output":220,"retries":0,"evidence_correct":2,"evidence_total":2,"manual_handover_tokens":0}
```

```bash
hos-context-eval /private/path/runs.jsonl > /private/path/report.json
hos-context observer stats
```

The exploratory evaluator validates observed identities, nonnegative known counters and complete pairing within the supplied rows. It stratifies model/provider/cache condition and reports token volume, acceptance, evidence recall, paired pass/fail regressions and tokens per accepted task. Use the frozen campaign mode above for registration and independent acceptance. No billing estimates or claims from unpaired data. Save raw run records and references privately. Record skipped/incomplete usage coverage, failed setup tests and confounds separately. Suggested adoption gate: zero permission/privacy/experiment violations, no critical baseline-pass/candidate-fail regressions, at least 95% recall of required evidence and no false verified claim, meaningful reduction in cloud tokens per accepted task (initial target 20% for combined), lower manual handover burden, and no unacceptable wall-time/latency regressions. Treat this as a proposed threshold, not a result.

For real hardware record NPU observer load and memory profile; compare baseline GPU workload versus overlap with `hos validate overlap` using the existing host protocol. For strict runs use `hos experiment --exclusive` and suspend CPU-heavy indexing. Measure actual observer-induced foreground delay and upstream drop count. If the NPU is usually occupied by an idle agent slot, schedule manual cataloging windows rather than claim continuous processing.

### Physical Pi rerun with a bare JSON response contract

This second cold campaign kept the 20 prompts, independent source grader,
counterbalanced arm order and native Q4/MTP 128K single-slot profile.
Both arms received the same explicit instruction to return a bare JSON
object. The original campaign and its strict grades are preserved.

| Measurement | Baseline | Retrieval |
| --- | ---: | ---: |
| Accepted tasks | 14/20 | 12/20 |
| Correct source citations | 33/40 | 31/40 |
| Local input and output tokens | 878,650 | 423,759 |
| Local tokens per accepted task | 62,761 | 35,313 |
| Median turn time | 16.50 s | 6.93 s |
| Sum of turn time | 489.39 s | 243.24 s |

Retrieval used 43.73% fewer scored tokens per accepted task. It regressed
the duplicate-cancel review and cache-namespace review. It gained no
acceptance where baseline failed. Keep the candidate opt-in. The result
covers native local inference. Manual handover and cloud token costs
were outside the measured workload.

One review issue exceeded the frozen 12-request limit twice during the
initial collection. Both attempts remain unscored and separately reported.
Together they used 234,647 provider tokens and 99.99 seconds. Charging
those two attempts to retrieval raises its tokens per accepted task to
54,867, or 12.58% below baseline. The pinned continuation verified and
reused the first 22 seals, measured the remaining 18 turns and rejected
the review in both arms. It did not raise the request cap. The driver
seals a capped attempt as a rejection when all admitted requests, the
native session and usage verify, while unrelated failures stop the batch.

The original manifest SHA-256 is
`16edb366b6a20e0c8bd6af6a989322b5d6fd13f17de7d0ab770246183978047c`.
The explicit continuation record SHA-256 is
`b301fe441abc25ce09486c3a079958783990dd17ccbf098ece4e302b2b14d72f`.
The final strict score SHA-256 is
`7b7c1fb992dc082652db72bd14da750763b20ab04614b2ca1a5b4ff7b55d9702`.

### Delivery decision

Shared retrieval remains opt-in. The physical comparison measured fewer
local tokens and lower median latency alongside lower task acceptance and
citation accuracy. The separate authenticated cold campaign stopped after
importing 34 of 40 planned slots, covering 17 of 20 task pairs. Preserve
those receipts as partial evidence. The authenticated campaign yields no
aggregate token, timing, or quality claim.
