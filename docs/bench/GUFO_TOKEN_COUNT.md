# Gufo rendered-input token count qualification

Gufo v0.41.0 accepts the Chat Completions request body at
`POST /v1/chat/completions/input_tokens`. Its response is JSON with
`object: "response.input_tokens"` and an integer `input_tokens`, including when the request
sets `stream: true`. The count includes the rendered message roles, system instructions,
reasoning options, tool definitions and history, schema instructions and supported image
tokens. It represents the full prompt before any cache reuse. Use Chat
`usage.prompt_tokens` for the completion-side comparison. [Pinned Gufo server reference](https://github.com/gufo-org/gufo/blob/v0.41.0/docs/internal/server.md#openai-input-token-counts)

The route can return a count larger than the loaded execution context. It returns 501 on a
backend without chat counting support. Gufo's v0.41.0 API tests check that counting leaves
slot state and generation-call counts unchanged and that tools and multimodal request options
reach the count backend. [Pinned Gufo API tests](https://github.com/gufo-org/gufo/blob/v0.41.0/tests/serving/api/http_server_test.cpp#L718)

## Fixture

The Python probe uses four fixed synthetic requests covering messages, tools, a replayed tool
call and result, and a JSON Schema response. Each pair sends identical request bytes first
to the count route and then to Chat Completions. The client checks that the remaining
context can cover the specified role generation reserve before making the companion request.
The short completion has a separate 16-token cap. The report compares counts exactly,
including on cache hits, and records the delta if they disagree.

The probe requires terminal usage and the SSE `[DONE]` marker. Unsupported counts, malformed
telemetry, missing or truncated stream usage, and an insufficient token budget fail the
qualification. HTTP status and probe stage are preserved without logging request or error
bodies. Fixture limits are 16 KiB per request, 256 KiB per response, and an explicit timeout.
These limits belong to this short probe. Production body limits and large-image stress
tests remain separate.

```sh
python3 -m unittest discover -s tests -p test_gufo_token_count.py -v
```

The tests use disposable localhost fake servers. They check exact request parity, optional
cached-token telemetry, unsupported and error responses, token-count disagreement,
context/headroom boundaries, malformed telemetry and bounded reads. They run without
starting Gufo or using an accelerator.

## Later live replay

Run the probe inside the qualification window for an already-running, reserved Gufo backend.
Use its actual port, loaded context, and the generation reserve and reasoning effort for the
role being qualified. The following example matches a 512K medium-effort candidate with a
16K output reserve.

```sh
python3 docs/bench/gufo-token-count.py --port 18080 --context 524288 \
  --generation-reserve 16384 --reasoning-effort medium > /tmp/hos-q8-token-count.json
```

The probe performs at most four count requests and four short completions to its explicit
loopback port, stopping at the first failed pair. It has no model or service lifecycle
management.

A reserved managed Q8/MTP trial with the BF16 projector and one 256K slot matched the
native count against completion usage for long text and synthetic visual inputs.

| Request | Native count | Completion prompt tokens |
| --- | ---: | ---: |
| Long text | 110,034 | 110,034 |
| One screenshot | 619 | 619 |
| Screenshot and chart | 1,196 | 1,196 |
| Reserve control | 240,034 | Skipped |

Only 22,110 tokens remained for the reserve control, so the fixture refused to submit
it against a 32,768-token reserve. The count used the same request bytes as each submitted
completion. Use parity for this pinned Gufo build in qualification and explicit admission
previews. Gateway admission policy and saturation behavior remain separate checks.

## Two-slot high-occupancy pilot

Run the pilot from the existing exclusive HOS experiment after the managed
text-only Q8/MTP profile is ready with 524,288 tokens per slot and two slots.
Disable fixed and dynamic RAM checkpoints and SSD checkpoints in that candidate
profile. The operator's existing experiment owns service cleanup. From its
reserved command, run

```bash
invocation=$(systemctl --user show hos-gpu.service --property=InvocationID --value)
timeout --signal=TERM --kill-after=10s 1150s python3 docs/bench/gufo-native-queue.py \
  --high-occupancy --invocation "$invocation"
```

The probe renders and counts two different prompts using Gufo's native count
route. It submits exactly one pair together, with 390,000–435,000 rendered
tokens per request and up to 900 seconds for generation. A counted prompt
must match the decoder's terminal usage. Both completions must report zero
cache reuse and return their own exact markers. A pass also needs a native
sample with two processing slots, at least 16 GiB available RAM or the higher
configured floor throughout sampling, and zero active and pending requests
afterward. The sampler reports available active and processed prompt totals
during overlap. A failed runtime or memory sample aborts both probe clients.
[Gufo 0.41.0 server](https://gufo.blog/docs/0.41.0/server)

On 2026-12-11, the managed admission check refused the staged pilot. The host
reported 96.0 GiB available with no shared HOS reservations. The candidate
requires a 90 GiB footprint plus a 16 GiB floor. No GPU service was started.
The focused CPU tests passed the scripted transport and refusal cases.

### Measured two-slot text result

On 2026-12-12, the host passed the existing 106 GiB admission check and
ran the cold text pair on Gufo 0.41.0 at HOS source `9990318`.

| Request | Counted and observed prompt tokens | Cached tokens | Exact marker | Duration |
| --- | ---: | ---: | --- | ---: |
| South | 408,933 | 0 | Yes | 382.36 s |
| North | 411,877 | 0 | Yes | 390.56 s |

Gufo reported both slots processing with 820,810 prompt tokens resident in
active requests and up to 807,269 already prefilled while both were active.
Each response generated ten tokens. Minimum available memory was 38.01 GiB
against the configured 16 GiB floor. Both processing and pending counts
returned to zero. The temporary service unloaded, the installed service
configuration matched its pre-run state, and all HOS leases released.
External NPU holders were the same before and after the pilot.

This establishes cold text capacity for one bounded pair at the measured
occupancy. Sustained native agent loops on both slots, two-slot vision and
production profile selection remain separate acceptance gates.
