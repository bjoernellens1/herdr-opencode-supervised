# Q8 vision qualification fixture

The earlier managed Q8 trial verified the BF16 projector hash, exact single- and two-image OCR using DFlash2 and MTP, and image forwarding through OpenCode V2. This fixture adds representative interpretation tasks using only synthetic HOS images. The images carry no live workload data. [Prior host evidence](../VALIDATION.md)

| Case | Expected facts |
| --- | --- |
| Text control | `status` is `route-ok` |
| Dashboard screenshot | `receipt` is `HOS-VS-27`, `active` is 1, `queued` is 3 and `status` is `READY` |
| Request-routing diagram | `first_hop` is `Gateway`, `cache_upstream` is `Gufo` and `inactive` is `NPU` |
| Latency plot | `cold_ms` is 900, `warm_ms` is 300 and `savings_ms` is 600 |
| Mixed dashboard and plot | `receipt` is `HOS-VS-27`, `queued` is 3 and `mixed_savings_ms` is 300 |

Each round has 13 image facts and one text control. A fact receives one point for an exact value and JSON type. The harness requires an object with exactly the specified keys and rejects a truncated answer, duplicates and extra fields. Mixed image order reverses in alternate rounds. Two-slot runs submit the text control and the mixed-image request concurrently. These checks cover bounded request pairs rather than a sustained session load.

Run the offline manifest and deterministic tests without an inference service.

```bash
python3 docs/bench/gufo-vision.py
python3 -m unittest discover -s tests -p test_vision_fixture.py
```

### Native run under an existing reservation

Reuse the documented controlled candidate setup from `docs/GPU_PROFILES.md`. Inside its existing `hos experiment --exclusive` foreground process, set the absolute `HOS_HOST_ENV` of the managed candidate and supply the actual active service invocation. Run only after the vision-enabled candidate is ready. This runner never starts, stops or replaces a service. It verifies both inherited accelerator and experiment leases, the managed service invocation and launch arguments, the configured model and projector checksum, and native `/ready` and `/props` before sending images. The sole chat destination is `127.0.0.1:18080/v1/chat/completions`. [Gufo 0.41 image request documentation](https://gufo.blog/docs/0.41.0/server#images)

```bash
python3 docs/bench/gufo-vision.py --live --invocation ACTUAL_INVOCATION_ID \
  --context 262144 --slots 1 --speculative dflash2 --rounds 2 > /private/path/vision-q8-dflash2.json
```

Match 256K one-slot MTP and DFlash2 using the same seeds, two image orders, reasoning effort `high`, temperature 1.0, top-p 0.95 and top-k 20. Use one slot at 512K and 256K for concurrent vision qualification. The historical two-slot 512K vision preview failed admission at the measured host headroom. The corresponding historical text profile passed its separate queue test. The runner records status, wall time, reported request token counts, per-fact results and sampled minimum host memory. The wall time includes prefill and generation. Require every fact and control to pass and the sampled HOS memory floor to hold. Record the private runtime and hardware measurements used for any performance decision. [Earlier admission evidence](../VALIDATION.md)

### Sustained vision session

`--sustained` runs three consecutive image and text pairs without resetting
conversation history. It submits a dashboard and plot together, then a
standalone screenshot, then a routing diagram. After each it sends a text-only
follow-up that depends on prior facts. The final follow-up combines the routing
hop with a dashboard status from an earlier pair. Across six turns the checks
require 14 exact facts, with strict JSON keys and types. The first failing turn
ends the run. The same candidate invocation must stay active and all samples
must meet the existing HOS memory floor. Memory is sampled before each turn,
every 250 ms, and at the end. Use matching contexts for comparisons across
speculation modes. The OpenCode model limit follows the verified managed
context, so the same fixture also runs at 512K with one slot.

```bash
# Run inside the approved existing managed service owner's reserved command.
invocation=$(systemctl --user show --value --property=InvocationID hos-gpu.service)
python3 docs/bench/gufo-vision.py --live --invocation "$invocation" --context 262144 \
  --slots 1 --speculative mtp --sustained > /private/path/vision-q8-mtp-sustained.json
python3 docs/bench/gufo-vision.py --live --invocation "$invocation" --context 262144 \
  --slots 1 --speculative mtp --sustained --opencode /absolute/path/to/real/opencode \
  > /private/path/vision-q8-mtp-opencode-sustained.json
```

Run the DFlash2 arm under its own already-admitted service invocation, with
`--speculative dflash2` and distinct output files. The OpenCode trial uses a
private standalone session, the same sampled fixture, pinned file attachments,
and a tool-denied loopback-only provider configuration. It scores completed
visible text and checks the session ID on every turn. A disposable loopback
relay forwards one verified Chat request per turn under the existing lease and
refuses a second request before it reaches Gufo. Acceptance requires native
`stop`, consistent usage, `[DONE]`, and the same visible reply in OpenCode.
The report includes the first native result and counts of attempted and
forwarded requests, even if OpenCode exits or retries. Native completion usage
includes reasoning, while the client output token count is reported separately.
Both arms request a JSON object and score the same exact output contract. The
relay buffers bounded SSE for terminal validation, so the OpenCode duration
covers the whole turn and does not measure TTFT.

The fixture gives OpenCode room for its first normal response. Setting its
agent to a single step injects a forced final-summary prompt into that first
request, conflicting with the JSON check. The relay enforces the one-request
limit independently. Add `--reasoning-budget-tokens 1024` to qualify the same
six turns with a bounded reasoning phase while retaining the 2,048-token total
cap. The option applies only to this fixture. Compare each transport and budget
variant using its own evidence.

This qualification measures a bounded warm session and reports elapsed time and
observed memory. Measure projector overhead and sustained concurrency at 256K.
Vision stays opt-in until the deployment checks are satisfied.

### Paired projector overhead at 256K

The one-slot Q8/MTP benchmark runs three separately owned managed invocations
with the BF16 projector off, on, then off. Both arms use the same pinned Gufo
and Q8 weights with retained RAM and SSD checkpoints disabled. Each load
warms up once. Four identical text controls are paired by seed and checked
for matching token counts, zero prompt reuse, and exact replies. The
vision-enabled load finishes with the existing dashboard-and-plot case.

```bash
hos experiment --exclusive -- python3 -B docs/bench/gufo-projector-overhead.py \
  --output /absolute/private/new-projector-run
```

The receipt shows pre-launch, ready and minimum available host memory, plus
wall time, Gufo time to first token, and native prefill and decode times.
Gufo TTFT comes from a single-request metric delta on the same invocation.
The host memory delta includes other on-host activity and is not an allocation
measurement. The mixed-image case bounds the observation to those two fixture
images. Its result does not change the configured 4 GiB admission allowance.
The runner verifies cleanup of its managed invocations and the original
host configuration and NPU holders. Verify lease release outside the command.

### Observed sustained-session results

On 2026-12-11, both native 256K one-slot arms scored 14/14 facts over all six
turns. MTP took 28.11 s and reached 60.13 GiB minimum available RAM. DFlash2
took 25.24 s and reached 57.95 GiB. Each arm ran once with a 16 GiB floor.
OpenCode on MTP initially failed the exact JSON check. With the Gufo JSON
constraint enabled, it passed the first two turns and hit the 2,048-token
generation limit on the screenshot turn. A private follow-up held the completion
limit at 2,048 and added a 1,024-token reasoning cap. Gufo recorded exactly
three requests ending in `stop`. The first pair scored 5/5, and the screenshot
scored 3/4, missing the active-count fact. The corrected OpenCode fixture
removed the forced first-step summary. With the same reasoning cap and guard,
MTP then scored 14/14 in 31.79 s across six native `stop` responses with one
request per turn and matching visible text. Minimum available RAM was
58.35 GiB. The matched DFlash2 OpenCode arm scored 14/14 in 30.95 s with the
same guard and 58.34 GiB minimum available RAM. This qualifies the bounded
one-slot OpenCode workload. The two-slot MTP follow-up occupied both slots with
at least 54.27 GiB available. One session scored 14/14 and the other stopped
on the screenshot JSON contract after a complete native reply. Under the
matched two-slot DFlash2 profile, both sessions scored 14/14. Their elapsed
times were 41.37 s and 32.92 s, with both slots observed processing and
54.80 GiB minimum available RAM. Both managed services unloaded. This is one
matched concurrent observation. Repeatability and larger vision profiles
still require qualification.

At 512K with one slot, the native Q8/MTP arm passed two rounds of five
requests with all 28 exact facts. It took 37.36 s and kept at least 55.82 GiB
available.

Two fresh 512K one-slot OpenCode V2.5.1 sessions on Q8/MTP both passed all
14 facts across six turns, with one complete native `stop` response per turn.
The runner used the same six-turn workload, the 1,024-token reasoning cap and
the 2,048-token total generation cap. The sessions ran serially on one managed
GPU invocation and took 38.34 s and 33.02 s. The minimum available memory was
55.28 GiB. The GPU unloaded after the reservation. These sessions qualify the
one-slot 512K configuration with the bounded fixture. The high-occupancy
working-context evidence is recorded below.

### Counted visual recall at 100K

The opt-in `--working-context` arm runs once with Q8/MTP, one 256K slot, the
verified BF16 projector and a private OpenCode session. The first turn
attaches the pinned dashboard and latency plot and requires a fixed
acknowledgement with reasoning disabled. The second turn adds a synthetic
archive with 100,000 repetitions and a unique audit value in the middle.
The same session must report the dashboard receipt, the Warm latency, and
that audit value. The relay requires both original images in the first
turn's history, only the acknowledgement in the prior assistant turn, and
no attachments on the second turn.

The relay sends the same second-turn body to
`/v1/chat/completions/input_tokens` and `/v1/chat/completions`. It allows
generation only with 95,000–110,000 rendered tokens and room for the
2,048-token completion cap. The count must equal Gufo's terminal prompt
usage. Both turns must stop with exact JSON and agree with OpenCode's
completed visible text. The runner requires an empty native slot and queue
before and after the trial, one unchanged service invocation, and sampled
memory above the existing HOS floor.

Use the [private vision profile](../GPU_PROFILES.md#q8-vision-qualification-profile)
with MTP and RAM and SSD checkpoints disabled. Run this from the owner
command of an existing exclusive experiment after the managed candidate
is ready.

```bash
invocation=$(systemctl --user show --value --property=InvocationID hos-gpu.service)
timeout --signal=TERM --kill-after=5s 240s python3 docs/bench/gufo-vision.py --live \
  --invocation "$invocation" --context 262144 --slots 1 --speculative mtp \
  --working-context --reasoning-budget-tokens 1024 --opencode /absolute/path/to/real/opencode \
  > /private/path/vision-q8-mtp-opencode-working-context.json
```

Budget about one to two minutes once Gufo is ready. Have the experiment
owner stop and verify unload of its invocation and release the accelerator
leases after the receipt is written. One run covers the combined long
text and image-history path at this occupancy.

The offline manifest and the optional installed OpenCode rehearsal use the
same synthetic inputs. The rehearsal scripts the count and model response
and checks the actual private session and loopback forwarding.

```bash
python3 docs/bench/gufo-vision.py --working-context --speculative mtp
HOS_TEST_OPENCODE=/absolute/path/to/real/opencode \
  python3 -m unittest discover -s tests -p test_vision_fixture.py
```

On 2026-12-11, installed OpenCode 2.5.1 passed the working-context vision
trial on managed Q8/MTP at 256K with one slot. The first turn acknowledged two
pinned synthetic images. The second had no new attachments and returned
both image facts and the archive marker exactly. Gufo counted 101,658 prompt
tokens on the forwarded body, and terminal completion usage matched that
count. Both turns used exactly one native generation request and completed
with `stop` and `[DONE]`. The two turns took 48.60 s in the fixture, and the
reserved run plus cleanup took 61.13 s. Available RAM stayed above 42.36 GiB
with a 16 GiB floor. The native slot and queue returned to idle, the managed
backends unloaded, and the leases released. The original host profile hash
matched. Wider vision workloads and the production profile selection remain
open.

### Concurrent counted visual recall at 256K

Under an admitted two-slot Q8/MTP reservation, the same working-context fixture
can seed two private OpenCode sessions in opposite image order, then send both
counted recalls together. Each session has a distinct buried archive marker.
Both recalls must match their native token counts and exact answers. The report
also requires distinct native session IDs and two processing slots observed
during the recall pair. It records an idle queue and slots before and after the
run and checks the existing memory floor throughout.

```bash
python3 docs/bench/gufo-vision.py --live --invocation "$invocation" --context 262144 \
  --slots 2 --speculative mtp --working-context --reasoning-budget-tokens 1024 \
  --opencode /absolute/path/to/real/opencode
```

A private run with installed OpenCode 2.5.1 and a scripted provider observed
both recalls overlap, verified count-to-generation body identity and matched
all eight facts. The host attempt on 2026-12-11 stopped at admission with
93.8 GiB available, an estimated 82.0 GiB footprint and a 16.0 GiB floor.
The host profile digests matched, both managed backends were unloaded and
the reservation was released. Live two-slot recall remains pending headroom.

### Counted visual recall at 300K–350K

Select `--context 524288 --working-context` for one further Q8/MTP trial with
one slot. Seed the same dashboard and plot in a fresh OpenCode session with
only an acknowledgment. The second turn contains no new image and adds
320,000 synthetic `note` units. Two independent archive values appear near
the first and third quarters of the archive. The reply must give both earlier
image facts and both archive values with exact JSON keys and values.

The probe admits generation only when Gufo counts 300,000–350,000 rendered
tokens. It forwards those same bytes once and requires matching native prompt
usage and an exact completed OpenCode reply in the same session. The private
OpenCode configuration keeps the managed 512K compaction settings. The relay
rejects an extra request or a rewritten history. Completion remains capped at
2,048 tokens. With the optional 1,024-token reasoning cap the settings match the
earlier counted visual run.

Use the same [exclusive qualification wrapper](../GPU_PROFILES.md#q8-vision-qualification-profile)
and verified BF16 projector. Select a private 512K Q8/MTP one-slot profile
with `HOS_GPU_CACHE_RAM_GIB=0`, `HOS_GPU_CACHE_DISK_GIB=0`, and no dynamic
RAM reserve. Keep the existing admission and 16 GiB minimum safety floor.
After the candidate is ready, run inside that wrapper:

```bash
invocation=$(systemctl --user show --value --property=InvocationID hos-gpu.service)
timeout --signal=TERM --kill-after=5s 525s python3 -B docs/bench/gufo-vision.py --live \
  --invocation "$invocation" --context 524288 --slots 1 --speculative mtp \
  --working-context --reasoning-budget-tokens 1024 --opencode /absolute/path/to/real/opencode \
  > /private/path/vision-q8-mtp-opencode-high-context.json
```

Require both exact replies, one native completion per turn, idle slot and
queue before and after the test, and the same managed invocation throughout.
The wrapper owns active floor monitoring and shutdown. Retain the result only
with verified model, port, drop-in and lease cleanup and the original profile
hash. The offline OpenCode test exercises the same inputs and path with
scripted token and reply data. Live quality and memory remain to be measured.

The reserved 512K one-slot Q8/MTP working-context test passed on 2026-12-11.
OpenCode 2.5.1 acknowledged the two image attachments, then returned all four
exact fields from those images and the two buried text markers in the same
session without new attachments. Gufo's count and terminal usage both reported
321,676 prompt tokens for the recall turn. Each turn reached Gufo once and
completed normally. The two turns took 148.50 seconds. The reservation and
cleanup took 160.22 seconds.

The minimum sampled available memory was 38.53 GiB against the 16 GiB floor.
The queue was empty before the test and after both turns. The managed backends
unloaded, the original profile digest matched, and the leases released. This
result qualifies the bounded one-slot high-occupancy workload. Two-slot
vision and production selection still require their own gates.

## Two-slot 256K working-context repeat

On 2026-12-12, two independent runs used source `807fb3b`, installed
OpenCode 2.5.1 and the managed Q8/MTP vision profile. Each of the two slots
had a 262,144-token context and the verified BF16 projector. Both persistent
and RAM checkpoints were off. The reasoning budget was 1,024 tokens with a
2,048-token total generation cap. The profile required 98 GiB available
including the 16 GiB safety floor.

| Run | Counted and observed recall prompt tokens | Exact responses | Peak processing slots | Wall time | Minimum available RAM |
| --- | --- | --- | --- | --- | --- |
| First | 101,664 and 101,669 | 4/4 | 2 | 90.07 s | 48.61 GiB |
| Repeat | 101,658 and 101,663 | 4/4 | 2 | 89.78 s | 49.26 GiB |

Each run used two distinct native OpenCode sessions. Each session acknowledged
two reference images, then recovered the visual receipt and latency and its
own buried archive marker without attaching new images. Each turn reached
Gufo once. The processing and queue counters returned to zero, the temporary
service override was removed, and both HOS accelerator reservations were
released.
These runs qualify the repeated 256K two-slot workload at the measured
prompt sizes. Production profile selection remains open.

### Measured 256K one-slot projector overhead

Two reserved Q8/MTP batches on 2026-12-12 compared text-only prompts across
off/on/off managed loads. Both used Gufo 0.41.0 (06aea4c). Each batch matched
four text pairs by seed and native token counts, confirmed zero prompt reuse,
and passed a three-field mixed-image request with vision enabled.

| Batch | Median text wall, off / on | Median native TTFT, off / on | Additional pressure at ready | Lowest available RAM with vision |
| --- | ---: | ---: | ---: | ---: |
| First | 0.375 / 0.363 s | 0.296 / 0.288 s | 7.45 GiB | 54.25 GiB |
| Repeat | 0.361 / 0.362 s | 0.287 / 0.287 s | 4.44 GiB | 54.14 GiB |

Additional pressure is the change in system-wide `MemAvailable` from before
startup to readiness for the vision load, less the mean change in the two
surrounding text-only loads. This includes host-wide memory variation. The
vision load reached readiness in 11.10 and 11.13 seconds. The adjoining
text-only loads took 8.80–9.14 seconds. The two mixed requests took 3.21 and
3.18 seconds.

Both sampled startup differences exceeded the initial 4 GiB planning
increment. HOS now reserves at least 8 GiB for Q8 vision at admission.
The short controls showed no reproducible text latency increase. Both
batches restored the original profile and backend states and released the
managed GPU and NPU leases.

### Bounded 256K one-slot medium media check

One reserved Q8/MTP run on 2026-12-12 used Gufo 0.41.0 (`06aea4c`), the
verified BF16 projector, one 256K slot, medium reasoning, and disabled
prompt reuse and retained checkpoints. The runner placed the pinned
dashboard, chart, and route diagram within three privately generated
1920 × 1080 screenshots. Each screenshot had a distinct audit ID present
only in its pixels. The request contained three inline PNG image parts and
one text instruction. It sent no workstation screenshots or live project
data. The positive request went directly to the owned native Gufo endpoint.

| Measurement | Result |
| --- | ---: |
| Total image pixels | 6,220,800 |
| Encoded request | 358,896 bytes |
| Exact facts in visible JSON | 6/6 |
| Native prompt / completion tokens | 6,236 / 271 |
| Reasoning tokens in the completion | 222 |
| Native time to first token / wall time | 8.90 s / 12.66 s |
| Lowest sampled host memory available | 54.48 GiB |

The visible JSON returned the three audit IDs, queue count, warm latency,
and first route hop. Gufo kept reasoning in a separate field. The model
passed the configured 16 GiB availability floor and the native slot and
queue drained after the request.

Before starting Gufo, the installed HOS gateway returned HTTP 413 for a
declared 8,388,609-byte body with zero body bytes sent. The gateway stayed
idle and the inference service stayed inactive. The private run released
both accelerator reservations and restored the original Q4/MTP 128K,
one-slot text profile.

### Provisioned Q8 vision default

The optional Q8/MTP 256K one-slot profile defaults to vision when the
BF16 projector is provisioned and `HOS_GPU_VISION` is absent. An explicit
`HOS_GPU_VISION=0` selects text for this profile. HOS adds 8 GiB to its
memory estimate for the projector and advertises image input to OpenCode
after Gufo confirms that it loaded the projector.

A second reserved native run on 2026-12-12 used the reviewed selection
code and left `HOS_GPU_VISION` unset. Gufo confirmed the exact projector
and returned all six facts from three fresh private 1080p screenshots.
It used 6,236 prompt and 286 completion tokens, first output arrived at
7.48 s, and the request completed in 11.66 s. Available RAM fell to
58.46 GiB. The cold gateway body-limit check passed again. The invocation
and both leases released.

The workstation activated `59c648f` with a sealed rollback snapshot,
passed the offline suite, and retained its primary Q4/MTP text profile.
The installed preview verified both Q8 projector selection and the
explicit text setting.

A separate reserved run used OpenCode 2.5.1 with the vision flag omitted.
The private relay verified the exact three fresh 1080p PNG attachments
and forwarded one request to Gufo. OpenCode displayed the same visible
reply as the native stream, scoring 6/6. Gufo used 6,656 prompt and 342
completion tokens. Native first output was at 6.96 s and the OpenCode
client completed in 11.45 s. Minimum available RAM was 58.58 GiB.
The owned invocation and reservations released.
