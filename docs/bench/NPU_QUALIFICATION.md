# Managed NPU qualification

The initial campaign runs four independent two-turn trials, one per installed
profile. Each trial starts from the same disposable fixture revision and gets a
fresh native OpenCode session and managed FastFlowLM service. It resumes the same
session in the still-running service for the second turn.

| HOS profile | FastFlowLM model | Role and first acceptance check |
| --- | --- | --- |
| `light` | `qwen3.5:4b` | Light editor changes only the limit in `policy.txt` and preserves the marker. |
| `balanced` | `minicpm5:15b-a2.5b` | Triage finds the exact log line, severity and run ID. |
| `fast` | `inkling-2-dflash2:mini` | Documenter records the inclusive boundary in `README.md` and leaves code alone. |
| `quality` | `qwen4:35b-a3b` | Explorer gives the exact call and definition locations and leaves files alone. |

Preflight checks the HOS profile table and all eligible roles. The initial result
is a role-specific smoke. A model or routing decision that depends on comparative
quality needs matched tasks across the relevant profiles. Add a separately frozen
comparison only when it is needed.

## CPU preflight and fixture preparation

Run in the repository. The optional inventory and installed config reads are
scoped to the FastFlowLM catalog and NPU model entries. The preflight does not
contact the model endpoint. Keep the fixture under `/tmp` so the existing role edit
permissions apply to its disposable files.

```bash
umask 077
run_dir=$(mktemp -d /tmp/hos-npu-qualification-XXXXXX)
flm list > "$run_dir/flm-list.txt"
python3 docs/bench/npu-qualification.py preflight \
  --check-device \
  --flm-list "$run_dir/flm-list.txt" \
  --installed-config "$HOME/.config/hos/opencode-v2/opencode/opencode.json"
python3 docs/bench/npu-qualification.py prepare --root "$run_dir/trials"
```

Preflight on this workstation observed FLM v1.0.15, four locally listed models,
and the required `inkling-2:mini` base for `fast`. All four installed OpenCode V2
model entries matched the repository settings. The managed unit was inactive and
its device node was present. A libcurl version-info warning appeared on catalog
and version commands, which succeeded. These checks do not establish device
availability or model readiness for a live trial.

The optional `--check-device` preflight reports the unprivileged `fuser`
observation for `/dev/accel/accel0`. It returns a visible holder count for
`busy`, zero for `no_visible_holders`, or a reason for `unavailable`. It omits
process IDs. The probe may miss holders outside its process visibility.
Check the availability of the hardware and coordinate unrelated workloads
before reserving a benchmark window.

## Native benchmark phase

After the other accelerator campaign has finished and the benchmark window is
available, run one foreground trial at a time through the ordinary exclusive HOS
reservation. The child checks inherited leases and reuses HOS admission, model
selection and readiness. It only starts its reserved managed NPU service. The
isolated OpenCode profile exposes only its selected local provider model. The same
runtime invocation ID and OpenCode session ID must survive both turns. Cleanup
checks the exact invocation before stopping the owned service, including when
startup or readiness fails. An unexpected replacement invocation causes the trial
to fail and is left running. The original managed runtime model selection is
restored with its prior bytes and permissions, or removed if it was absent. No
pull is issued. Each trial requires a usable `fuser` probe and refuses
visible holders before writing trial state. It repeats the check immediately
before starting the managed service. If the second check refuses the launch,
the runner restores its model selection and leaves the prepared trial unused.

```bash
for profile in light balanced fast quality; do
  hos experiment --exclusive -- python3 docs/bench/npu-qualification.py run-one \
    --root "$run_dir/trials" --profile "$profile" --flm-list "$run_dir/flm-list.txt" \
    --opencode "$HOME/.local/bin/opencode" || break
done
```

Keep the `native/turn1.jsonl`, `native/turn2.jsonl`, and both `turn*-identity.json`
files private. The second prompt asks for the first turn's continuation key without
repeating it and without using tools. Review the answer, tool scope and native
session independently. Record wall time, errors, and cache evidence when available.
For cache, use the matching managed FLM request usage or the numeric fields from
its `Request done` log for that turn. When a turn has multiple provider requests,
use the same matched request accounting for both turns. Preserve the reference and
record `cached_tokens` and `prompt_tokens` together. Absent cache telemetry stays
unknown. Same session and service alone establish the continuation, while native
cache counters establish the reported reuse. A retained-cache comparison across
service restarts is outside these four smoke trials.

Write an `observations.json` keyed by profile. For each profile record `role`,
`model`, `reviewer`, `first`, and `warm`. Start each turn object by copying the
launcher-generated identity receipt. Add the independently checked `answer` JSON
object. Record `tool_calls` on the warm turn. Optionally add `cached_tokens`,
`prompt_tokens`, and the private `usage_source`. The scorer verifies the native
turn identity, exact task answer, worktree scope, follow-up result and cache fields.
Missing trial receipts remain visible as unrecorded.

```bash
python3 docs/bench/npu-qualification.py score --root "$run_dir/trials" \
  --observations "$run_dir/observations.json" > "$run_dir/report.json"
```

## Managed workstation run, 2026-12-12

The workstation completed all four role-specific trials in one reserved
hardware window. Each profile kept the same native OpenCode session and
managed FastFlowLM invocation for both turns. All four warm continuations
recovered the exact key with zero tool calls. The matched native FastFlowLM
requests showed positive prefix reuse in every warm turn.

| Profile | Full acceptance | First wall | Warm wall | First-turn result |
| --- | --- | ---: | ---: | --- |
| Light | Fail | 15.544 s | 2.373 s | Exact scoped edit, prose in place of required JSON |
| Balanced | Pass | 42.848 s | 2.119 s | Exact diagnosis and clean checkout |
| Fast | Fail | 497.864 s | 8.732 s | Step limit, no required edit or final JSON |
| Quality | Pass | 35.265 s | 10.061 s | Exact source references and clean checkout |

All eight native turns exited successfully at the process level. The score
also checks the requested output and diff, which is why the light and fast
cases failed. Wall times reflect different role tasks. They do not measure
a matched quantization or speed comparison. The raw transcripts and exact
scorer results are retained privately.

### Targeted worker-instruction rerun

The rerun used the original light and fast task prompts, exact scoring
rubric and two-turn managed NPU procedure with the revised generated roles.
Light made the exact edit and returned one fenced JSON answer, which the
original rubric accepts. Its first and warm turns took 14.991 and 2.120 s.
Fast reached its step limit again without the required edit or JSON. Its
first and warm turns took 224.131 and 41.700 s. Both continuations recovered
the exact key in the same session and service with zero tool calls.
### Fast with a shell-free documenter

One further trial used the frozen task and scorer with a private role
overlay that denied shell and directed the documenter to native read and
edit. The managed `inkling-2-dflash2:mini` made the exact README edit,
returned the required JSON, and recalled the key without tools in the same
native session and FastFlowLM invocation. The first turn took 144.670 s
and the warm turn took 5.376 s. The warm request reused 5,407 of 5,535
prompt tokens. The provider journal matched all 19 scored native steps by
prompt, cached, and completion counts. One additional provider request
had no corresponding scored step and is excluded from that accounting.
The managed NPU service shut down and both accelerator reservations
released.

Prepare a fresh trial directory using the CPU preflight above, then run
the isolated overlay with the existing exclusive reservation.

```bash
hos experiment --exclusive -- python3 docs/bench/npu-qualification.py run-one \
  --root "$run_dir/trials" --profile fast --lean-documenter \
  --flm-list "$run_dir/flm-list.txt" --opencode "$HOME/.local/bin/opencode"
```

Across the original trials and the two targeted role variants, all four
profiles passed their assigned smoke task and warm continuation. Fast
passed only with the shell-free overlay. The measured result supports
that scoped use, and the managed routing defaults still use the existing
role configuration.
