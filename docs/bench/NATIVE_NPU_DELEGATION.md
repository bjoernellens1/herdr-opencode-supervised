# Private native NPU delegation

The earlier native Claude-to-NPU explorer trial delivered a report to the parent terminal. This fixture checks the current approval and durable-report ledger using a private supervisor terminal, disposable linked Git checkout, native Herdr, and OpenCode 2.5.1. The default run uses a scripted loopback provider without cloud credentials, accelerator access, or the user's Herdr server.

```bash
scratch=$(mktemp -d)
/usr/bin/python3 -B tests/fixtures/private_hos_native_npu_delegation.py \
  --hc "$HOME/.local/bin/hc" --opencode "$HOME/.npm-global/bin/opencode" \
  --output "$scratch/verification.json"
```

The action approval covers the exact task, Git common directory, full HEAD and linked checkout. The adapter rejects stale authority before making a provider request, and replay reuses the same applied native terminal reference. The worker's exported transcript must correlate with one approved provider request and contain the exact synthetic marker. The private verifier publishes under the applied spawn, native reference and current owner generation. The ledger refuses foreign terminal and stale-generation publications, and replay leaves one durable report in the private inbox. The checkout must remain clean.

The physical run requires both HOS experiment reservations.

```bash
scratch=$(mktemp -d)
hos experiment --exclusive -- /usr/bin/python3 -B tests/fixtures/private_hos_native_npu_delegation.py \
  --hc "$HOME/.local/bin/hc" --opencode "$HOME/.npm-global/bin/opencode" \
  --output "$scratch/verification.json" --live
```

The physical arm uses the same pinned `light` FastFlowLM model and ownership checks as the private NPU Agent Chat panel. Only the exact validated primary request crosses the private Unix relay. Real XDNA completion counters must advance for a process in the reserved service invocation during that request, with no foreign contexts observed and available memory above the configured floor. The fixture checks service teardown and verifies that the exact original NPU selector was restored before writing its receipt.

The supervisor terminal in this fixture is a private benchmark stand-in. The worker uses a tool-free benchmark profile in an isolated `explorer` template, and the verifier authors the report. Installed interactive worker routing, worker-authored scoped reporting and a model-backed supervisor remain separate qualification gates.

## Physical result, 2026-12-12

Native Herdr 0.1.23 and OpenCode 2.5.1 completed one approved synthetic
worker turn on FastFlowLM `light`. The relay measured 1.110 seconds for the
request. The sampler attributed 235 XDNA completions to the owned service
across 25 samples contained in that interval. Available memory stayed above
102.46 GiB against the 16 GiB floor. The verifier rejected the stale
generation and foreign terminal, then accepted and replayed the exact report
with one durable entry. Teardown restored the original NPU selector and
released the service and experiment leases.

The verification receipt SHA-256 is
`9cf34284a11729a2500fe1b444a630443314a2d849b6150a25f96a63bdfb6824`.
