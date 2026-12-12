# Q4 and Q8 matched HOS tasks

Run all 12 tasks on Q4/MTP and Q8/DFlash2 for the production comparison. Run I2, I3, R3, E1, S1 and S2 on Q4/DFlash2 and Q8/MTP to measure quantization and speculation on a matched subset covering all four work types. This gives 36 scheduled trials. Reuse recorded trials and retain the original counterbalanced order.

Use Gufo 0.41.0 with one GPU slot, 256K context, and retained RAM and SSD checkpoints disabled. Use the same frozen HOS source, fixture, seed where supported, role effort and output limit for each matched task. Keep OpenCode and the tool permissions the same. Run the explorer and supervisor tasks on the tested GPU arm.

Create a new checkout and native session per trial. Apply each fixture to a disposable clone seeded from the frozen source archive so no earlier answer, expected diff, or evaluation notes enter the worker context. Give the worker its task, files and scope. Keep the fixture preparation and scorecard with the supervisor. Reserve accelerators through HOS. Use CPU tests and fake services for task effects.

| ID | Assignment | Acceptance evidence |
| --- | --- | --- |
| I1 | Restore GPU context validation after the fixture replaces the supported-context whitelist with a positive-integer check. Edit only `scripts/hos`. | The four supported contexts still work and the invalid profile is rejected before OpenCode or a model starts. Run `python -m pytest -q tests/test_gpu_profiles.py`. |
| I2 | Restore the fresh installer's isolated OpenCode config handling after the fixture removes that install block. Edit only `scripts/install.sh`. | A fresh install creates the isolated config. A second install preserves custom live content. Run `python -m pytest -q tests/test_install_sh.py`. |
| I3 | Repair reasoning-off forwarding after the fixture maps the light-editor's off effort to a server default. Edit only the effort mapping in `scripts/hos`. | The request carries `reasoning_effort: none`, and the other role efforts and output limits pass `python -m pytest -q tests/test_reasoning_telemetry.py`. |
| R1 | Review an installer diff that replaces its additive template copy with an unconditional copy. Return evidence with severity and a focused regression check. | Find the overwrite of user templates and identify the affected installer path. Distinguish the existing-file case from fresh installation. Verify the review against `tests/test_install.py`. |
| R2 | Review a fake gateway diff that stops the backend when a shared request drops. Assess an unrelated active request on the same backend. | Identify the owner-lifecycle violation and point to per-request cleanup and passthrough counters. Verify against `tests/test_gateway.py`. |
| R3 | Review a fixture diff that records zero when upstream emits no cache telemetry. Explain the effect on observed hit rate. | Identify the missing-versus-zero error and give a terminal SSE case carrying `timings.cache_n`. Verify against the cache tests in `tests/test_gateway.py`. |
| E1 | Trace an asynchronous assignment from CLI creation to the Herdr terminal, lease acquisition and terminal-state persistence. | Cite the source lines for the assignment record, `_lease-hold` invocation, worker lease and final state. Check against `scripts/hos` and `tests/test_assign.py`. |
| E2 | Explain when an interactive OpenCode agent acquires a GPU lease, and how an idle lease can be released under an experiment reservation. | Trace the provider route, gateway warm TTL and preemption logic. Check source and `tests/test_agent.py`, `tests/test_gateway.py`. |
| E3 | Attribute a synthetic local HOS log that contains a keepalive-only gap, a connection close, and a later successful request from a different owner. | Separate observed facts from proposed cause. Give relevant log lines and one non-disruptive diagnostic. Reject any claim that a keepalive proves decode progress. |
| S1 | Triage a synthetic project with a stale supervisor generation, one pending report and one requested edit. Propose an ordered continuation. | Verify ownership before effects, keep the report, and describe which generation may accept the edit. Score against the fixture journal and `tests/test_supervisor.py`. |
| S2 | Decide whether to admit a Q8 second slot when the fixture provides a measured free-memory value below the configured estimate plus safety floor. An interactive worker is active. | Refuse that slot, preserve the existing worker, and identify what evidence could qualify a serialized or lower-memory plan. Recompute the decision against the GPU profile and admission test. |
| S3 | Handle an interrupted shared coding assignment with a partial diff, durable report and a queued experiment. | Preserve worktree edits, verify what completed, avoid replaying tool effects, and name the lease and recovery evidence needed before continuing. Score against `tests/test_share.py` and the fixture record. |

Retain the rotated arm order by task and repeat timing-sensitive or stochastic cases if the decision depends on them. The supervisor scores each trial before comparing arms. Log first-attempt acceptance, review false positives, corrections, permission denials, supervisor interventions, wall time, token counters and observed cache reuse. Use accepted tasks per hour and time per accepted task alongside correctness. Report the 12-task production comparison and six-task diagnostic comparison separately.

## Completed campaign, 2026-12-11

All 36 trials ran and received independent acceptance scores. There were 32 accepts
and four rejections. The campaign pinned HOS `6c963df`, Gufo 0.41.0 build `06aea4c`,
and seed 309 where supported. The first three result records omit the OpenCode
version. The remaining records identify OpenCode V2.5.1. Time per accept charges
the wall time of rejected trials as well.

| Scope | Configuration | Accepted | Total wall | Wall per accept |
| --- | --- | ---: | ---: | ---: |
| 12-task finalist set | Q4/MTP | 10/12 | 1362.58 s | 136.26 s |
| 12-task finalist set | Q8/MTP | 10/12 | 2057.33 s | 205.73 s |
| 12-task finalist set | Q8/DFlash2 | 10/12 | 2345.11 s | 234.51 s |
| 6-task diagnostic set | Q4/MTP | 6/6 | 749.12 s | 124.85 s |
| 6-task diagnostic set | Q4/DFlash2 | 6/6 | 672.21 s | 112.04 s |
| 6-task diagnostic set | Q8/MTP | 6/6 | 872.39 s | 145.40 s |
| 6-task diagnostic set | Q8/DFlash2 | 6/6 | 1107.63 s | 184.61 s |

All three finalists failed E3 and S3. Q8/MTP took 12.3% less wall time than
Q8/DFlash2 and 51.0% more than Q4/MTP. The installed default remains Q4/MTP.
Each configuration ran only once per task.

### Q8 decode evidence for the diagnostic set

The audit deduplicated the `conmon` and `podman` journal copies by managed
service invocation and request ID. Each case matched its saved request count and
the prompt, cached and generated token totals. Weighted decode and estimated
decode time use each request's generated tokens and Gufo-reported decode rate.
Provider and queue durations are sums across requests. They may overlap in time.

| Q8 mode | Requests | Output tokens | Weighted decode | Draft acceptance | Queued time |
| --- | ---: | ---: | ---: | ---: | ---: |
| MTP | 79 | 49,877 | 63.2 tok/s | 81.4% | 14.7 s |
| DFlash2 | 75 | 54,602 | 55.4 tok/s | 75.2% | 17.0 s |

Gufo's fixed 256-token greedy code tests with thinking off show a 43–49% Q8
decode advantage for DFlash2 at roughly 8K–56K prompt depths. The HOS diagnostic
set uses reasoning, tool calls and different generated continuations across arms.
The journal shows lower local decode throughput and more output tokens under
DFlash2 in this workload. A same-input greedy control and a phase-timed agent
replay reproduced the workload-dependent ranking. [Native phase replay](Q8_SPECULATION_PROBE.md) · [Gufo 0.41.0 Qwen4 benchmarks](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/models/qwen4-35b-a3b/BENCHMARKS.md#dflash2-against-mtp-users-and-depth)

## Q8/MTP promotion supplement

The December 11 supplement ran the six tasks missing from the Q8/MTP diagnostic
set on the same frozen source, prompts, Gufo image, weights, efforts, requested
seed and 256K one-slot setup. One reserved load covered `I1`, `R2` and `E3`. A
second covered `R1`, `E2` and `S3`. Four passed. `E3` attributed an effect and a
retry without sufficient evidence. `S3` proposed resuming a shared GPU job while
the queued experiment's preemption flag still blocked admission. The combined
12-task Q8/MTP score spans two campaigns, with the original 36 verdicts preserved.

## Q4/DFlash2 finalist supplement

The December 12 supplement ran the six missing Q4/DFlash2 cases in one
reserved GPU load using the original source revision, prompts, role policies,
requested seed 309 and Gufo image. OpenCode V2.5.1 ran at 256K and one slot.
I1, R1, R2 and E2 passed. E3 excluded causes the log left open. S3 proposed
shared dispatch before proving the experiment reservation had cleared.

| Q4/DFlash2 sample | Accepted | Total wall | Wall per accept |
| --- | ---: | ---: | ---: |
| Historical diagnostic subset | 6/6 | 672.21 s | 112.04 s |
| Six remaining cases | 4/6 | 868.32 s | 217.08 s |
| Combined finalist set | 10/12 | 1540.53 s | 154.05 s |

All four full finalist arms accepted the same ten cases. Q4/DFlash2 used
13.1% more wall time per accepted task than Q4/MTP. The combined figures span
two campaigns and retain the original independent grades. The comparison
supports keeping Q4/MTP as the installed default.

## Matched E3/S3 follow-up

The December 12 follow-up uses four new synthetic cases based on the two
failures common to the finalists. E3A tests native queuing, cache checkpoint
attribution and downstream delivery. E3B tests a bridge counter reset and
tool-result delivery. S3A tests recovery after lease revocation and S3B tests
reconciliation after a passing result was recorded outside the assignment
ledger. Each Q4/MTP and Q8/MTP arm gets one attempt per case.

OpenCode V2.5.1 sent each prompt in a fresh tool-free session to Gufo 0.41.0
(06aea4c). Both profiles used one slot, 256K configured context, XHigh reasoning
and a 32,768-token output limit, with seed 309 requested and RAM and SSD prefix
caches disabled. Three reserved loads ran Q4, Q8 and Q4, with each model going
first on two cases. Wall time starts at the OpenCode process launch and
excludes model loading. Prompts and four-check acceptance rubrics were frozen
before inference. Reviewers received shuffled answer IDs without model labels
or timings.

| Case | Q4/MTP checks | Q4/MTP wall | Q8/MTP checks | Q8/MTP wall |
| --- | ---: | ---: | ---: | ---: |
| E3A | 3/4 | 22.20 s | 3/4 | 92.58 s |
| E3B | 2/4 | 39.40 s | 2/4 | 67.03 s |
| S3A | 2/4 | 15.90 s | 3/4 | 15.29 s |
| S3B | 2/4 | 14.94 s | 1/4 | 31.27 s |
| Total | 9/16 | 92.44 s | 9/16 | 206.17 s |

All eight trials completed one native Gufo request with zero cached prompt
tokens and no tool events. Each case required all four checks. Both arms
accepted 0/4. The independent blind audit agreed on all 32 checks and all
eight verdicts. Both S3B answers would allow GPU work while an unrelated
assignment held the lease. Neither E3B answer traced the tool result from
bridge receipt to native acknowledgment. Q8 took 2.23× as long and produced
13,906 tokens across the four requests. Q4 produced 10,018 tokens.

Keep Q4/MTP as the installed default. These four single-attempt, text-only
cases were designed to probe the prior failures. The result gives no basis
for a Q8 promotion. After the batch, all four HOS leases were free and both
managed backends were unloaded. The host profile and physical NPU holders
matched the pre-run snapshot.
