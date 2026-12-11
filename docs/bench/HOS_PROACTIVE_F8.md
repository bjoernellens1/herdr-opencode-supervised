# Native proactive supervisor policy

Use the installed Herdr and OpenCode V2 executables with the disposable F8
fixture. Bubblewrap supplies private loopback, a private Herdr socket and HOS
state, and no accelerator nodes. A local fixture supplies readiness only.

```bash
python3 -B tests/fixtures/private_hos_proactive.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode \
  > /private/path/hos-proactive-f8.json
```

Each policy starts a fresh, unowned project and runs the actual
`hos-activate bootstrap` path with an approved full Git revision and linked checkout. The
fixture checks OpenCode readiness, the native activation label, the HOS agent
lock, and generation 1 ownership. Retrying the same approval ID must resolve to
the original attempt. Both trials require zero quota signals and zero inference
requests.

- **Local-first.** Generation 1 saves a checkpoint and leaves a pending
  report. The native local handover tool reads the exact verified checkpoint.
  Staged transfer fences both holders. The controller rejects an unapproved
  claim and the wrong cloud identity. The selected synthetic cloud identity
  claims generation 2, adopts it through the private MCP adapter, verifies the
  same checkpoint and acknowledges the same pending report. The old local tool
  stays fenced while its native terminal stays alive.
- **Local-only.** Generation 1 starts through the same native path. Approved
  attempts to stage and claim a cloud transfer are refused. The local holder
  retains its generation, verified checkpoint and unacknowledged report.

This verifies native ownership and handover fencing with synthetic admission
and a private cloud adapter. Model quality, real cloud authentication, and a
matched cloud-first versus local-first workload need separate qualification.
