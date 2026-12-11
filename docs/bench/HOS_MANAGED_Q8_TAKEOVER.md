# Managed Q8 gateway takeover qualification

Use a dedicated window with the qualified Q8/MTP text profile already selected
in the installed GPU and gateway user units. The fixture expects Gufo 0.41.0,
Qwen4 UD-Q8_K_XL, 256K context, one session, no persistent checkpoints, and
`HOS_FAILOVER_GPU_QUALIFIED=1`. Record the candidate file digest before the
window. Keep the GPU lane cold and release all experiment reservations before
activation. The gateway rejects inference during a reservation.

```bash
python3 -B tests/fixtures/private_hos_managed_q8_gateway.py --approved-managed-window \
  --profile "$profile" --profile-sha256 "$recorded_sha256" \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode \
  > /private/path/managed-q8-takeover.json
```

The fixture uses the real runtime lease directory, an isolated Herdr socket,
private HOME and OpenCode state, and a synthetic linked worktree. It verifies
that the selected HOS profile applies to both installed services and that the
GPU stays cold through `hos-activate`. The real installed gateway on
`127.0.0.1:18090` acquires the GPU lease at turn 0 and starts the managed Gufo
unit on native port `18080`. It must hold the actual GPU lock. The test verifies
its systemd invocation, confirmed model and runtime memory floor, and observes
the newly appended body-free gateway request receipts.

The same native OpenCode session must contain one completed handover tool call
with `verify=true`, the exact independently verified checkpoint and one plain
visible reply with the approved task ID. The old cloud generation must be
fenced. The fixture retains no wire transcript in its report and forwards the
native request unchanged. The reserved relay's `--terminal-tool-choice-none`
intervention is outside this trial. Extra tool calls, a marker appearing only
in reasoning, or an incomplete stream leave the trial unqualified.

After exit the fixture checks normal gateway unload and agent and GPU lease
release. Profile selection and restoration belong to the operator's benchmark
window. Keep the original Q4 profile and drop-ins, and remove only the temporary
overrides created for the managed Q8 trial after the lanes drain.

On 2026-12-11, installed HOS `3391c82` passed the live benchmark with an
idle, temporarily selected Q8/MTP 256K one-slot profile. Private Herdr and
OpenCode activated generation 2 under a simulated quota event, fenced the old
holder, and completed native turn 0. The gateway recorded three GPU HTTP 200
requests. The native session contained the exact verified checkpoint call and
approved visible task receipt. The GPU and agent leases released. The original
Q4/MTP profile returned byte-identical and both backends were unloaded.

```bash
python3 -B -m unittest discover -s tests -p test_managed_q8_gateway_takeover.py -v
```
