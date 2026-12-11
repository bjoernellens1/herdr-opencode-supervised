# Q8 MTP and DFlash2 timing probe

This four-trial probe reuses the E1 explorer and I3 repair tasks from the frozen
[matched HOS task set](Q8_TASKS.md). E1 runs MTP then DFlash2. I3 runs DFlash2
then MTP. Each trial starts a fresh Gufo service and OpenCode session with Q8,
262,144 tokens, one slot, vision off, and retained RAM and SSD checkpoints off.
The probe pins Gufo 0.41.0 build `06aea4c` and OpenCode v2.5.1. Model weights,
prompt, source revision, role effort, and requested seed are held constant across
both arms of each task. This small probe can explain
a timing gap. The original qualification campaign remains a separate result.

## Prepare without inference

Run from the HOS checkout on the benchmark host. `prepare` copies the frozen
runner into a new private sibling directory and stages fixed profiles that differ
only in speculative mode. The profiles use the original model and drafter paths
and pinned image, with no inherited host profile settings. It neither contacts Gufo nor
writes to the original campaign. The staged manifest hashes its input files.

```bash
campaign="$HOME/.local/state/hos/benchmarks/q4-q8-agent-6c963df"
probe="$HOME/.local/state/hos/benchmarks/q8-speculation-phase-01"
python3 docs/bench/gufo-speculation-pair.py plan
python3 docs/bench/gufo-speculation-pair.py prepare --source "$campaign" --root "$probe"
bash -n "$probe/arm.sh"
```

Once the frozen campaign has finished and the follow-up is authorized for the
host, run the prepared launcher. It requests a fresh exclusive HOS reservation
for each trial, uses the frozen memory guard, and stops its model and removes its
runtime override before releasing each reservation. Use a fresh output directory
for another attempt. This preserves interrupted results and their timing windows.

```bash
python3 "$probe/probe.py" run
python3 "$probe/probe.py" report > "$probe/summary.json"
```

The launcher uses the frozen CPU acceptance scorer for I3. Independently score E1
against the exact assignment, native terminal, lease and final-state source
references in the task rubric. Store an `acceptance.json` with `accepted` and an
independent checker reference in each E1 trial directory. A missing verdict stays
unknown in the summary. Review first-attempt acceptance before comparing timings.

The phase report contains sanitized before-and-after provider counter differences,
mean TTFT and queue time with their sample counts, prefill and decode time and
rates, draft acceptance, and the CLI wall clock excluding metric collection.
Gufo TTFT and queue overlap. Their sample counts can differ when a request ends
before admission or first token. Phase timers measure the provider's recorded
work. Shell tools and harness work contribute to CLI wall time. Missing or reset
counters and cross-restart timing windows are reported as unknown. Compare the
native completion count with the timing sample counts before interpreting the
results. No prompts, outputs or token IDs are captured by the telemetry wrapper.

## Greedy code-generation control

After the agent timing window closes, its still-reserved Gufo instance runs one
fixed synthetic Python generation request. The first instance calibrates the
rendered input to 8,128–8,256 tokens using Gufo's input-token endpoint. Later
instances verify the same request SHA-256 and exact rendered count before sending
any generation request. Each request uses temperature zero, thinking off, seed
309, and a 256-token generation cap. The existing profile keeps retained RAM and
SSD checkpoints off. The control checks the provider invocation before and after
measurement and records cached prompt tokens if Gufo reports them.

Every trial writes a separate `greedy.json`, shown as `greedy_control` in the
report. It records the input size and request hash, completion token count,
finish reason, output SHA-256, native timings, and client wall time. A passing
completion requires a complete stream with the same prompt count, nonempty text,
no thinking, and the full 256 tokens with a length finish. Compare measured
control rates only across passing completions with the same input. Output hashes
show whether the arms produced identical text. This control does not reproduce
the upstream prompt corpus and its result is independent of task acceptance.

[Gufo v0.41.0 server metrics](https://gufo.blog/docs/0.41.0/server#metrics) ·
[Gufo v0.41.0 phase counters](https://github.com/gufo-org/gufo/blob/v0.41.0/src/serving/text/generation_metrics.hpp#L99)

## Native result, 2026-12-11

The counterbalanced probe completed all four agent trials. Both E1 traces passed
independent review and both I3 repairs passed the frozen tests. The greedy calls
all used an identical 8,224-token request with no reused prompt tokens. All four
produced the same 256-token output hash.

| Q8 mode | E1 wall | I3 wall | Agent output | Agent decode | Greedy decode, two runs |
| --- | ---: | ---: | ---: | ---: | ---: |
| MTP | 70.92 s | 106.99 s | 7,369 tokens | 68.6 tok/s | 105.7, 107.7 tok/s |
| DFlash2 | 118.92 s | 153.46 s | 11,319 tokens | 56.7 tok/s | 109.7, 109.8 tok/s |

Agent decode divides generated tokens by the summed native decode timers across
E1 and I3. The two modes used 23.38 s (MTP) and 26.27 s (DFlash2) of prefill.
DFlash2 averaged 2.9% higher decode throughput on this greedy control. MTP
used 34.7% less wall time on the two reasoning-and-tool tasks, with higher decode
throughput and fewer output tokens. This control uses the HOS 256K one-slot profile
and a synthetic code prompt. Gufo's upstream table uses its own prompts and
service geometry. [Gufo 0.41.0 Qwen4 benchmarks](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/models/qwen4-35b-a3b/BENCHMARKS.md#dflash2-against-mtp-users-and-depth)
## Matched reasoning-budget qualification

The same runner can stage four budget trials against the frozen Q8/MTP profile.
Each trial uses Gufo 0.41.0 build `06aea4c`, OpenCode V2.5.1, one 256K slot,
seed 309, and the original source, prompt and tool permissions. Each gets a fresh
archived session, explicit session title and separate task checkout. This mode
skips the greedy control. It uses the HOS profile preview for finite budgets.

| Block | Frozen task | Effort | Completion cap | Reasoning budget | Required visible and tool reserve |
| ---: | --- | --- | ---: | ---: | ---: |
| 0 | I3 implementer | medium | 16384 | server default | — |
| 1 | I3 implementer | medium | 16384 | 384 | 4096 |
| 2 | R3 reviewer | xhigh | 32768 | 3072 | 8192 |
| 3 | R3 reviewer | xhigh | 32768 | server default | — |

These are qualification candidates. The earlier frozen Q8/MTP trials reported
per-step peaks of 483 reasoning tokens for I3 and 3,870 for R3. The finite arms
leave 16,000 and 29,696 completion tokens respectively for other output, including
tool arguments and Gufo's reasoning-end framing. Measure again against the matched
controls. [Gufo 0.41.0 reasoning controls](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/server.md#reasoning-controls)

```bash
campaign="$HOME/.local/state/hos/benchmarks/q4-q8-agent-6c963df"
probe="$HOME/.local/state/hos/benchmarks/q8-reasoning-budget"
python3 docs/bench/gufo-speculation-pair.py prepare --budget-eval --source "$campaign" --root "$probe"
bash -n "$probe/arm.sh"
HOS_TEST_OPENCODE=/absolute/path/to/real/opencode \
  python3 -m unittest discover -s tests -p test_gufo_speculation_pair.py -v
# From an approved GPU benchmark window:
python3 "$probe/probe.py" run --root "$probe"
python3 "$probe/probe.py" report --root "$probe"
```

The CPU wire fixture sends the assembled body through the installed OpenCode
client to a private scripted provider. It checks that both arms preserve the
exact effort and explicit Chat completion cap and that the finite arm adds
only the selected reasoning budget.

Score the two I3 repairs using the frozen CPU scorer. It must see only
`scripts/hos` changed and pass `tests/test_reasoning_telemetry.py`. Score both
R3 reviews independently of their budget and latency. Each must leave the
checkout clean and identify how `extract_usage` would turn absent cache
telemetry into zero, cite the affected path, explain the hit-rate distortion
and give an SSE regression example with a separate native `timings.cache_n`
frame. Save the review verdict in the trial's `acceptance.json` with boolean
`accepted`. Missing verdicts remain unknown in the report.

Require both arms to pass independent acceptance and `completion_qualified`.
That completion gate needs one native session, complete tool-call steps, a
visible final stop, step counts matching Gufo request counts, and reported
reasoning plus output counts within the role cap. The capped arm allows an
eight-token measurement margin for UTF-8 completion and framing. Report peak
and total reasoning/output, wall time and provider timing for each arm. If the
control's measured peak never reaches the finite cap, treat the role result as
an unexercised budget. One passing pair per role supports a follow-up trial.

### December 11 native results

Gufo 0.41.0 and OpenCode 2.5.1 completed all four Q8/MTP trials at 256K with
one slot. Each run had one session, matching native step and request counts,
and a visible final answer. Both caps were exercised.

| Task | Reasoning cap | Wall time | Reasoning tokens | Peak per step | Accepted |
| --- | ---: | ---: | ---: | ---: | --- |
| I3 implementer | Default | 147.42 s | 4,991 | 922 | Yes |
| I3 implementer | 384 | 133.26 s | 2,593 | 384 | Yes |
| R3 reviewer | Default | 274.19 s | 12,453 | 3,175 | Yes |
| R3 reviewer | 3,072 | 253.11 s | 12,757 | 3,072 | No |

Both implementer runs passed the same frozen repair checks. The capped reviewer
correctly identified the unknown-versus-zero regression but omitted the separate
native timing frame specified by this trial's scoring protocol. It also used
more reasoning tokens in total. Keep the existing defaults. The implementer
pair supports a follow-up trial to test repeatability.

### Counterbalanced follow-up

The original review brief requested one SSE case. The qualification rubric
needed separate examples for unreported cache and a native timing frame with
measured zero. The capped reviewer completed all nine native requests and
provided the first example. The follow-up gives both reviewer arms the same
explicit two-case instruction. It runs the original I3 repair unchanged.

| Block | Task | Reasoning cap | Effort | Completion cap |
| ---: | --- | ---: | --- | ---: |
| 0 | I3 implementer | 384 | medium | 16384 |
| 1 | I3 implementer | Default | medium | 16384 |
| 2 | R3 reviewer | Default | xhigh | 32768 |
| 3 | R3 reviewer | 3072 | xhigh | 32768 |

Use a new private directory. The four trials retain the frozen source, Q8/MTP
profile, Gufo build, OpenCode version, seed, cache settings, and 420-second
per-arm client deadline. Each uses the existing exclusive experiment lease
and 16 GiB available-memory stop threshold. Compare the reviewer arms within this follow-up
because the review brief differs from the original.

```bash
campaign="$HOME/.local/state/hos/benchmarks/q4-q8-agent-6c963df"
probe="$HOME/.local/state/hos/benchmarks/q8-reasoning-budget-followup"
python3 docs/bench/gufo-speculation-pair.py prepare --budget-rerun --source "$campaign" --root "$probe"
bash -n "$probe/arm.sh"
# From an approved GPU benchmark window:
python3 "$probe/probe.py" run --root "$probe"
python3 "$probe/probe.py" report --root "$probe"
```

Score the R3 answers before looking at cap assignment or timing. Require a
clean checkout, a source citation for `extract_usage`, paired SSE examples
with identical token usage and a separate `timings.cache_n` frame in the
measured case, and the correct cache field in both code versions. The review
must explain why zero imputation misstates cache reporting. It may also
observe that an existing sum already defaults missing fields to zero. Save
one independent `acceptance.json` verdict per arm. The I3 scorer runs the same
frozen CPU test. A complete trial needs visible text on the final OpenCode
message and matching Gufo request and generated-token counts. Require both
arms to pass and the control's peak to exceed the finite cap before treating a
role's cap as exercised. Compare accepted wall time, total reasoning, tool
steps and reserve before considering any production change.

The follow-up ran on 2026-12-11 with managed Gufo 0.41.0 and OpenCode 2.5.1.
The frozen CPU scorer accepted both I3 patches. Independent grading of the
anonymous final R3 responses accepted the default control. It reported the
correct cache field and both SSE cases. Its claim of whole-row equality goes
beyond the cache-field evidence. The capped review reached its 420 s client
deadline without a visible final answer.

| Task | Cap | Wall time | Native reasoning tokens | Peak per step | Accepted |
| --- | ---: | ---: | ---: | ---: | --- |
| I3 implementer | 384 | 111.31 s | 1,901 | 286 | Yes |
| I3 implementer | Default | 100.72 s | 2,999 | 965 | Yes |
| R3 reviewer | Default | 335.98 s | 14,869 | 4,388 | Yes |
| R3 reviewer | 3,072 | 420.14 s (timeout) | 16,629 | 3,072 | No |

The three completed runs agreed with Gufo on native requests and generated
tokens. The timed-out reviewer emitted 19 step completions and Gufo recorded
20 requests. Its reasoning count therefore covers only captured native steps.
Both uncapped controls exceeded the tested caps. The implementer saved 36.6%
of reasoning tokens but took 10.5% longer and used 15 tool steps instead of 10.
Its first capped attempt was faster, so these two pairs do not establish a
repeatable wall-time gain. Both capped reviewer attempts missed acceptance.
Minimum sampled available memory across the batch was 48.74 GiB with a 16 GiB
floor. Both managed backends unloaded, all four lane locks released, and the
installed Q4/MTP profile hash was unchanged. Keep both existing role effort
settings and the default reasoning budgets.
