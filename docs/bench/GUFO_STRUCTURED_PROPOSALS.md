# Gufo structured HOS proposal qualification

The fixture uses the five arguments that the managed HOS `hos_spawn` tool consumes.
The synthetic approval pins a review action ID, worker role and name, task text and full
checkout revision. A separate fixture observation carries the current project, holder,
generation, worktree HEAD and consumed action IDs. Proposal validation checks that context
and requires the full arguments to match the approval. Actual dispatch continues through
the managed HOS action ledger. [Managed HOS delegation](../SCOPED_DELEGATION.md)

Gufo v0.41.0 supports closed strict function parameters and strict JSON Schema response
formats in Chat Completions. The fixture's function arm uses automatic tool selection
with `strict: true`, so the test does not rely on using a named tool to force constrained
decoding. The second arm uses a strict JSON Schema response with no tools. The third
adds the documented unsupported `logit_bias` field to the successful JSON request and
expects HTTP 400. [Pinned Gufo structured-output contract](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/server.md#structured-output) · [Gufo errors](https://gufo.blog/docs/0.41.0/server#errors)

The probe assembles the streamed function arguments or response content, ignores
reasoning, and requires one appropriate finish and the terminal SSE marker. It rejects
length-limited or incomplete output, duplicate JSON keys, multiple or repeated tool
calls, unknown fields, wrong revisions, stale ownership and consumed action IDs. Each
request uses the bounded loopback fixture transport and allows up to 1,024 completion
tokens. The report consists of case outcomes and HTTP statuses, with generated content
kept out of the report.

```sh
python3 -m unittest discover -s tests -p 'test_gufo*.py' -v
```

The CPU suite uses a disposable scripted localhost provider. It verifies both request
shapes, fragmented streaming, exact match to the fixture approval, and fail-closed
handling of HTTP and semantic rejections.

## Later native Q8 replay

From the reserved qualification window for a pre-started Gufo v0.41.0 Q8 backend, point
the fixture at its loopback port and select the role's reasoning effort.

```sh
python3 docs/bench/gufo-structured-proposals.py --port 18080 --reasoning-effort medium \
  > /tmp/hos-q8-structured-proposals.json
```

The command makes at most three synthetic requests and stops at the first unexpected
outcome. It produces no actionable proposal. Actual native Gufo Q8 results and an
OpenCode agent-loop replay of the same strict fields remain pending.
