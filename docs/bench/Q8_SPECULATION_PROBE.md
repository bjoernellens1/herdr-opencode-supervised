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
