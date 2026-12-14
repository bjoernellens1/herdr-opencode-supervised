# Pi and OpenCode short harness pilot

The workstation qualified Pi as the default for eligible new standalone Qwen4
Q4/MTP 128K single-slot text work. The extended operator policy also prefers
Pi for eligible `--share` jobs when the gateway already owns that verified
profile. The installed implicit shared-selection check is pending. OpenCode
continues to cover other shared workloads, NPU and automatic routing. Pi
reduced input-token overhead in the pilot. Q8 took longer in both lean
harnesses and had the same task outcomes. See the [operator policy](../SETUP.md#operator-policy-for-new-gpu-workers)
and the [shared qualification](GUFO_MANAGED_Q4_SHARING.md#installed-implicit-shared-selection).

## Setup

Pi 1.10.0 and OpenCode 2.5.1 ran in fresh network-isolated sandboxes connected only to the same local Gufo 0.41.0 Chat Completions endpoint. The GPU was reserved through `hos experiment`. Both quantizations used Qwen4-35B-A3B, MTP, one slot, a 131,072-token context, greedy sampling, reasoning off, a 256-token response cap per request, and disabled prefix caches. Both hardware runs released their private server afterward.

Pi enabled `read` and `edit`. Lean OpenCode permitted `read` and `edit`. Its requests also advertised `write` and `opencode_worktree_remove`. The stock reference used the HOS Light Editor role prompt and permissions inside the same isolated OpenCode setup. Tool schemas and harness scaffolding both contribute to the measured token counts. The stock reference was run only on Q4.

Each arm ran one two-turn task. The first turn changed only `limit=5` to `limit=7` in `policy.txt` and preserved the backup decoy. The second resumed the same persisted session and asked for the continuation key on one line with no tools. The benchmark checked the exact work files, whether the same session resumed, whether any tool was used during recall, and whether the recall reply was exactly the raw value.

## Results

| Model | Harness | First input tokens | Peak input tokens | Cumulative input tokens | Generated tokens | Requests | Both turns |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Q4/MTP | Pi | 1,085 | 1,261 | 4,707 | 91 | 4 | 3.407 s |
| Q4/MTP | Lean OpenCode | 1,446 | 1,630 | 6,182 | 88 | 4 | 4.266 s |
| Q4/MTP | Stock HOS Light Editor | 2,278 | 2,576 | 12,140 | 150 | 5 | 6.826 s |
| Q8/MTP | Pi | 1,085 | 1,274 | 4,746 | 104 | 4 | 5.038 s |
| Q8/MTP | Lean OpenCode | 1,446 | 1,637 | 6,201 | 92 | 4 | 5.848 s |

Gufo reported usage on all 21 requests and zero cached tokens. Cumulative input sums the prompt tokens for each request. Peak input is the largest individual prompt within the two turns. Both-turn time sums the client wall time for the two invocations and excludes server startup.

All five arms made the exact edit and recalled the right key without tools. Each replied `continuation_key=AX7-HAWK` on one line, so the exact raw-value check failed in all five arms. The prompt asked for one line and left the key prefix implicit. The edit acceptance checked file contents. The assistant also added prose around `DONE` in the stock OpenCode and Q8/Pi arms.

Pi used 24% fewer cumulative prompt tokens on Q4 and 23% fewer on Q8 compared with lean OpenCode. Peak prompts were 23% and 22% smaller, respectively. Q8 took 48% longer with Pi and 37% longer with lean OpenCode at the same observed acceptance. One small edit and one short continuation give a measurement of harness overhead. Reasoning-heavy tasks, long sessions, and managed Pi permissions remain unqualified by this pilot.

## Full 12-task finalist suite

The full comparison reuses the 12 frozen HOS tasks at `6c963df` from the
[matched OpenCode benchmark](Q8_TASKS.md). Pi 1.10.0 runs each task once
with Q4/MTP and Q8/MTP on Gufo 0.41.0 build `06aea4c`, at 256K and one
slot. The archived task source, user prompts, role prompts, requested
seed 309, role-specific reasoning and output limits, and 420-second trial
cutoff are pinned. The Pi shell and native file tools use a fresh isolated
worktree, with only the exact repair file writable for the three
implementation tasks. The private network permits only the reserved Gufo
endpoint through the controlled relay. Retained RAM and SSD checkpoints
are disabled. Gufo's live in-slot prefix reuse remains enabled.

The `--frozen` directory contains the archived `agent_trials.py` and
`score_repairs.py` from the OpenCode campaign. The runner verifies both
file digests before loading the original task data and fixture generator.
Set `$pi_package` to the official pinned Pi npm prefix and `$receipt` to a
new private output directory.

```bash
python3 -B docs/bench/pi-finalists.py --check-only \
  --pi-package "$pi_package" --frozen "$frozen"
hos experiment --exclusive -- python3 -B docs/bench/pi-finalists.py \
  --quant both --pi-package "$pi_package" --frozen "$frozen" --out "$receipt"
python3 -B docs/bench/pi-finalists.py --score-repairs \
  --pi-package "$pi_package" --frozen "$frozen" --out "$receipt"
```

The independent repair checks use the frozen target file and original
pytest selection. Reviews, exploration, and supervision use anonymized
answer pairs with the original acceptance rubric and separate completion
and write-scope checks. Some answers included their worktree path. Compare
elapsed time and provider-side usage across matched quantizations. The
elapsed metric excludes model loading and includes rejected attempts.

### Measured results, 2026-12-12

All 24 Pi trials completed with one native session each. All six scoped
implementation repairs passed their independent CPU tests. Native usage
and cached-token counts reconciled with Gufo's request journal on every
Pi trial. Both owned invocations released and the host configuration
checksums matched after the campaign.

| Model | Harness | Strict accepts | Total wall | Input tokens | Uncached input tokens | Wall per accept |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Q4/MTP | OpenCode | 9/12 | 1362.58 s | 3,014,325 | 308,224 | 151.40 s |
| Q4/MTP | Pi | 8/12 | 777.16 s | 1,589,733 | 211,170 | 97.15 s |
| Q8/MTP | OpenCode | 8/12 | 2057.33 s | 2,735,971 | 277,969 | 257.17 s |
| Q8/MTP | Pi | 7/12 | 1447.98 s | 2,045,344 | 207,836 | 206.85 s |

The published OpenCode baseline remains 10/12 on each model. The same
strict regrade applied to both harnesses rejected OpenCode R3 on both
quantizations for omitting a terminal positive `timings.cache_n` SSE
example. The Q8 OpenCode answer also failed S1 on project scoping. The Pi
runs grouped all Q4 tasks before all Q8 tasks. OpenCode used earlier
rotated blocks and a Q8 supplement.

Pi cut total time and input tokens by 43.0% and 47.3% on Q4/MTP. It cut
uncached input by 31.5%. On Q8/MTP the reductions were 29.6% in total time,
25.2% in input, and 25.2% in uncached input. Pi generated 71,155 tokens on
Q4 and 79,782 on Q8. Pi on Q8 took 86.3% more wall time than Pi on Q4 and
accepted one fewer case in this single run per configuration.

Pi rejected cases were E1, E3, R3, and S3 on Q4 and E2, E3, R1, R3, and S3
on Q8. The Q4 E1 answer received the correct unnumbered source windows
and cited several incorrect lines. Q8 met the E1 citation requirement and
missed the E2 drain/admission order plus the R1 fresh-install distinction.
The candidate's numbered-read remediation is evaluated separately from
these first-attempt scores.

The verified model default was Q4/MTP at 128K and one slot. The workstation
activated HOS revision `28f2fca` and selected Pi 1.10.0 for eligible new
standalone text jobs. Edits required named existing writable files. At that
revision, shared GPU, NPU and automatic routing still defaulted to OpenCode.
Assignments resume with their recorded harness. See the [operator policy and rollback](../SETUP.md#operator-policy-for-new-gpu-workers).

## Managed Pi hardware checks, 2026-12-12

These focused checks used native Pi 1.10.0 and Gufo on the Linux GPU with
Q4/MTP, a 128K context, and one slot. Each GPU run used a reserved,
private managed Gufo invocation and released it afterward.

| Check | Result | Client wall time |
| --- | --- | ---: |
| E1 with numbered reads | Cited all four required source anchors for the assignment record, `_lease-hold` invocation, worker lease, and final state. The worktree stayed clean. | 40.558 s |
| I1 with the frozen prompt | Changed only `scripts/hos` and passed the frozen GPU-profile tests. An independent check found that the patch accepted `0131072`, which the shell launcher rejects. | 42.064 s |
| I1 with the shell contract made explicit | Changed only `scripts/hos`. Passed the frozen GPU-profile tests and independent checks covering the allowed spellings, the default, and eight malformed values including zero-padded input. | 48.657 s |

Both I1 patches passed the frozen 16 tests and 19 subtests. The replay
added an explicit requirement to match the shell launcher's accepted
spellings. These 128K checks leave the 256K first-attempt scores above
unchanged.

### Standalone Q8/MTP text session

The explicit headless Q8 profile uses 256K, one slot and text input. A
private physical benchmark verified the running Gufo invocation, passed the
real GPU, agent and checkout leases to the normal Pi worker driver, and
recalled its exact marker in the original native session on turn two.
The read-only checkout stayed clean and the owned GPU invocation released.
Separate assignment tests verify profile selection, rejection of shared Q8,
and refusal to resume after changing to Q4.

```bash
hos experiment --exclusive -- python3 -B docs/bench/pi-q8-standalone.py \
  --pi-prefix /absolute/path/to/pinned/pi-installation
```

The two-turn receipt SHA-256 is
`2ad9a287f3cf8475420097080910c6947994439e74785d14f804002143eae474`.

### Private Agent Chat on physical Q4/MTP

The private Agent Chat fixture exercised one approved Send and Stop
through the actual HOS agent entry point, native Pi terminal, private
gateway, and managed Gufo. The gateway observed one primary request and
no title requests. Stop disconnected the request, the gateway drained,
and the private runtime and owned GPU invocation were released. A later
private graphical replay also passed continuation on the same physical Q4
session. See [Agent Chat hardware checks](AGENT_CHAT_U1.md#managed-pi-and-gufo-hardware-test).

### Private shared assignment on physical Gufo

```bash
hos experiment --exclusive -- python3 -B tests/fixtures/private_hos_pi_launcher.py \
  --live-shared --pi-prefix /absolute/path/to/pi-installation --hc /absolute/path/to/hc
```

The host held the exclusive experiment leases and independently verified
the physical Gufo Q4/MTP 128K single-slot profile and the exact unit and
container identities. The private HOS shared gateway rejected missing and
unknown registrations, then admitted one registered Pi 1.10.0 assignment
over its dedicated Unix relay. Pi returned the exact answer, kept the checkout
clean and released the registration without acquiring an agent lease. The
physical invocation stayed stable, its slot and queue drained, and the fixture
unloaded it. Minimum available host memory was 77.333 GiB against a 16 GiB
floor. The installed shared gateway was a follow-up to this private run.
See the [installed result](GUFO_MANAGED_Q4_SHARING.md#installed-healthy-pi-result).

### Pi parent loss and session recovery on physical Gufo

```bash
hos experiment --exclusive -- python3 -B tests/fixtures/private_hos_pi_launcher.py \
  --live-shared --parent-recovery --pi-prefix /absolute/path/to/pi-installation \
  --hc /absolute/path/to/hc
```

On 2026-12-12, a disposable native Herdr parent exited while its Pi 1.10.0
child was generating on the private Q4/MTP 128K shared test lane. The original
child's terminal, PID, and registration survived. The physical Gufo slot was
active after the parent exited, and native output continued for 3.962 seconds.
After the first turn finished, one operator `hos steer` created a new terminal
for the same assignment, checkout, and Pi UUID. It preserved the original
transcript and retrieved the exact synthetic key. The same Gufo invocation
served both requests, the slot and queue drained, and the fixture unloaded
its GPU service. Minimum available memory was 75.802 GiB against a 16 GiB
floor. The scripted control uses `--shared --parent-recovery`. This recovery
uses the persisted first-turn transcript. A subsequent run verified the
separate [installed Gufo process-loss gate](GUFO_MANAGED_Q4_SHARING.md#installed-process-loss-result).

## Installed standalone default

The workstation activation of HOS `59c648f` preserved the selected Pi
1.10.0 package and the Q4/MTP 128K one-slot text profile. A fresh private
replay with the reviewed launcher selected Pi implicitly, completed two
scripted requests in the same native Pi session, refused a stale turn, and
resumed the original assignment after switching the private policy to
OpenCode. The replay verified exact lease release and teardown. Real
standalone Q4 inference is covered by the hardware checks above.

The standalone launcher verifies the running Gufo unit, container, command
line and `/props` against the approved text profile before starting Pi.
New assignments record the configured model shard path for continuation.
Older assignments still resume when their saved profile matches and the
running model passes verification. The private `--operator-default` replay
also presents the expected process arguments with a different model path
in `/props`. The launcher refuses the assignment before sending a model
request and releases the temporary service and leases.

### Managed Q8 vision

```bash
hos experiment --exclusive -- python3 -B docs/bench/pi-q8-standalone.py --vision \
  --pi-prefix /absolute/path/to/pinned/pi-installation
```

The physical fixture used Gufo 0.41.0 with Q8/MTP, one 256K slot, the
checksum-verified BF16 projector, and Pi 1.10.0 at medium effort. It
passed all three dashboard and chart checks on the initial two-image
request and both recall checks after a text follow-up. Both turns used
the same native Pi UUID, Gufo invocation, and real HOS leases. Available
RAM stayed above 59.9 GiB. Cleanup released the model and restored the
original profile. The benchmark uses the standalone driver and launcher
options under an exclusive experiment.

The private CPU replay checked exact image bytes and order over the
native Pi relay. After removing one original file and modifying the
other, continuation replayed the same authorized image history. The
relay refuses remote URLs, modified images and images inserted into
later user or tool turns.

### Headless cancellation and session recovery

```bash
python3 -B tests/fixtures/private_hos_pi_launcher.py --operator-default --cancel-recovery \
  --pi-prefix /absolute/path/to/pi-installation --hc /absolute/path/to/hc
```

The private CPU fixture runs one assignment with the eligible standalone
default. After a successful seed, `hos steer` starts a held turn. The exact
provider stream emits a partial response, then closes before its terminal
frame when `hos cancel` retires the native Pi terminal. An unrelated private
terminal stays live, and the scripted service and GPU, agent, and worktree
leases release. One subsequent `hos steer` returns the exact key from a new
terminal using the original assignment, checkout, Pi UUID, and transcript.
The provider receives exactly three requests.

### Gateway stream completion

```bash
HOS_TEST_PI_PACKAGE=/absolute/path/to/pi-installation \
  python3 -B -m unittest discover -s tests -p test_shared_gateway_lifecycle.py -k terminal
```

This private CPU test uses the real HOS gateway handler, a scripted
loopback upstream, and the pinned Pi 1.10.0 package. Both Pi gateway
routes pass complete `Content-Length` and chunked responses. The gateway
streams partial text promptly and releases the finish event, usage, and
`[DONE]` in order after the upstream body completes and the watchdog
clears. Chunked responses require valid chunk delimiters and a complete
final trailer block. Truncated responses and watchdog timeouts withhold
the success events. A provider error still reaches the client.

On the previous gateway, native Pi reported success after a complete
SSE ending arrived inside a truncated HTTP body. With the new check, the
same response commits an assistant error. A separately requested turn
then completes through the private gateway on the same Pi UUID.

### Standalone relay stream completion

```bash
HOS_TEST_PI_PACKAGE=/absolute/path/to/pi-installation \
  python3 -B -m unittest discover -s tests -p test_pi_worker.py -k standalone_pi_refuses_truncated
```

The standalone Pi worker uses the same stream checks when its private relay
connects directly to Gufo. Both Pi retry settings are disabled. The private
CPU replay sends a complete SSE ending inside a truncated HTTP body. Native
Pi records one assistant error from one upstream request. One explicitly
requested continuation then returns the expected reply on the same UUID and
preserves the original transcript prefix.

## Managed launcher check

```bash
python3 -B tests/fixtures/private_hos_pi_launcher.py \
  --pi-prefix /absolute/path/to/pi-installation --hc /absolute/path/to/hc
```

The Linux fixture uses pinned Pi 1.10.0, a private native Herdr core and
the installed HOS command layout inside Bubblewrap. Run it with a Pi
installation that contains `node_modules` and its npm lockfile. A
scripted Gufo endpoint and unit shim serve two requests on CPU. The
fixture checks that `hos assign --harness pi` and `hos steer` each hold
the GPU, agent and worktree leases, preserve the native Pi session and
original transcript, reject the old turn token and release the leases.
It also verifies the worktree remains clean. Physical inference is
covered separately by the scoped text and vision qualifications.

## Supervisor-approved Pi delegation

```bash
python3 -B tests/fixtures/private_hos_pi_launcher.py --scoped \
  --pi-prefix /absolute/path/to/pi-installation --hc /absolute/path/to/hc
```

The scoped fixture uses the real SQLite supervisor, Herdr core, Pi 1.10.0,
and HOS gateway against a scripted CPU provider. The controller approves a
cloud worker, then advances ownership to a private terminal standing in
for an NPU supervisor. One separately approved continuation keeps the
same native Pi session and appends to the original transcript. The fixture
checks durable reports for both generations, replay without a duplicate
dispatch, and rejection of an old approval, a stale owner, and a
superseded continuation source. It also drops the first reply immediately
after a real SQLite commit, then verifies an idempotent report retry and
resumes the committed native session. It exercises no accelerator.

```bash
python3 -B tests/fixtures/private_hos_pi_launcher.py --native-scoped \
  --opencode /absolute/path/to/native/opencode \
  --pi-prefix /absolute/path/to/pi-installation --hc /absolute/path/to/hc
```

The private native replay activates an OpenCode NPU supervisor using the
normal launcher and calls its real scoped MCP tool. One separately approved
Pi assignment reaches the private registered Q4 lane. The fixture verifies
the exact Herdr ancestry, separate agent locks, the Pi UUID and transcript
fingerprint in the durable report, and cleanup. The same active scope
refuses Pi delegation when the package option is absent. The retired cloud
generation is also fenced. Both providers use scripted loopback responses.

To expose the opt-in scoped candidate, the operator supplies a canonical
absolute `HOS_MCP_PI_PACKAGE` for the managed cloud MCP process or the
local NPU supervisor environment. The Pi candidate reuses an already-owned
Q4/MTP 128K single-slot text gateway lane. A local GPU supervisor continues
to use its existing OpenCode Q8 worker path.

Use the existing scoped `hos_spawn` with `harness: "pi"`. The operator
approves the existing linked worktree, Git common directory, full HEAD,
worker name, role and task, plus `mode: "shared-gpu-q4-pi"` and the
following `pi` object in the canonical sorted JSON payload digest.

```json
{
  "package": "/absolute/path/to/pi-installation",
  "writable_files": [],
  "resume_action_id": null,
  "session_id": null
}
```

Writable files are optional and must be existing paths relative to the
approved checkout. For a continuation, approve a fresh spawn action and
terminal name and replace both nulls with the previous completed action
and exact native session UUID from its report. Use the same checkout,
role, package, and file scope. The current action remains subject to
normal approval, generation fencing and gateway admission. The controller
commits the report and its native transcript evidence in one transaction
and verifies that pair before a continuation can use it.

### A retired in-flight continuation

A managed continuation can finish after handback changes its owner.
When the controller explicitly fences the worker before publication, or
rejects the first report request with a definitive fence, HOS verifies the
committed prefix under the worktree and Pi assignment locks. It saves the
full retired transcript to an owner-only `retired-<action-digest>.jsonl`
audit file outside `sessions/` before restoring the prefix on the same
inode. An uncertain publication outcome keeps the transcript intact.

```bash
python3 -B tests/fixtures/private_hos_pi_launcher.py --scoped --inflight-handback \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package
```

In the private native replay, the handback retired a Pi worker whose
second request was already admitted. The replacement MCP adapter verified
the current checkpoint. The retired worker saved its complete 9,391-byte
transcript and restored the committed 8,370-byte prefix. The successor
continued the same UUID on the third scripted request and published one
durable report. Its model input contained the committed conversation and
the new prompt. The retired report stayed absent, and the fixture released
its private registrations and leases.

The installed-package variant uses seven read-only HOS assets from the host
library and verifies their digests against the checkout before and after the
replay. Herdr 0.1.23 and Pi 1.10.0 preserved the original Pi session and
private gateway owner across the generation-3 claim. The successor's report
produced one publication and one acknowledgment despite the replayed ack.
All three requests used a scripted CPU provider.

```bash
python3 -B tests/fixtures/private_hos_pi_launcher.py --scoped --inflight-handback \
  --installed-lib "$HOME/.local/lib/herdr-opencode-supervised" \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package
```

### Physical Gufo output during a Pi handback

```bash
hos experiment --exclusive -- /usr/bin/python3 -B tests/fixtures/private_hos_pi_launcher.py \
  --scoped --inflight-handback --live-handback \
  --installed-lib "$HOME/.local/lib/herdr-opencode-supervised" \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package
```

On 2026-12-14, the reserved Q4/MTP run used seven verified installed HOS
assets and one physical Gufo request for the retiring Pi turn. The seed and
successor used scripted responses. Native Gufo emitted content before the
generation-3 claim and for 2.46 seconds after it. The bridge held the terminal
event across the claim. The actual assistant output matched the archive digest.
Pi restored the committed prefix on its original session inode and the
successor published and acknowledged one report. The retired report stayed
fenced, the gateway kept its owner, and all leases released.

The first physical attempt stopped when the model attempted a tool call during
the text-only turn. The successful run used the read-only Explorer role and
an explicit marker prompt. Minimum available RAM was 70.58 GiB. The accepted
private receipt SHA-256 is
`c3fbf479ea41bc24498578833587b3dcc893daf22fc5ee4ff697eed22c80596b`.

### A committed report whose reply is lost during handback

The private native replay held the original worker after SQLite committed
its generation-2 continuation report and transcript custody. Generation 3
claimed custody while the reply was held. The wrapper discarded the reply
and the controller fenced the retired worker's retry. The successor
acknowledged the exact pending report once and made one approved
continuation on the same Pi UUID and transcript inode. The committed
9,390-byte prefix was preserved byte for byte. The two original turns and
one successor turn produced three scripted provider requests. The report
journal contained one publication and one acknowledgment. The fixture
released its registration and worktree lock.

```bash
python3 -B tests/fixtures/private_hos_pi_launcher.py --scoped --inflight-handback \
  --report-commit-reply-loss --hc /absolute/path/to/hc \
  --pi-prefix /absolute/path/to/pinned/pi/package
```

### A worker killed before restoration

HOS saves a durable intent before a managed Pi continuation can append.
If the worker dies, a freshly approved successor from a later generation
can recover the same session. The controller checks the current and
interrupted actions, the exact committed Pi custody, and whether a later
report or custody record exists for that job or session. With matching
proof, HOS archives the abandoned transcript and its full SHA-256 before
restoring the committed prefix. A restart can verify the archive against
that checksum even after the original inode has been truncated.

```bash
python3 -B tests/fixtures/private_hos_pi_launcher.py --scoped --inflight-handback --inflight-worker-death \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package
```

In the private native replay, the old Pi child appended a turn while its
HOS parent was stopped. The fixture killed that exact parent before it
could publish a report or restore the transcript. The freshly approved
successor kept the same Pi UUID and made the third scripted request with
the committed history and new prompt. Its durable report committed once.
The original report and exact abandoned transcript bytes were retained.

The same-generation recovery path requires a fresh approved action and the
exact finished Herdr terminal record. HOS checks that the pinned Linux
process has exited and commits a retirement fence in the same ledger that
accepts worker reports. Before restoring the committed prefix it verifies
the source custody and archives the abandoned append. Older intent records
continue to require a newer generation.

```bash
python3 -B tests/fixtures/private_hos_pi_launcher.py --scoped --same-owner-worker-death \
  --hc /absolute/path/to/hc --pi-prefix /absolute/path/to/pinned/pi/package
```

In the private scripted replay, the supervisor stayed at generation 1.
The attempt preserved the original report and 8,370-byte committed prefix,
sealed the 9,390-byte abandoned transcript, and rejected a late report
from the retired action. The newly approved worker resumed the original
Pi UUID in a new terminal and committed one report from one new request.

### Pi-only worker policy and physical FastFlowLM

`HOS_WORKER_HARNESS_POLICY=pi-only` selects Pi for new `hos worker` and
`hos assign` calls and refuses explicit OpenCode worker overrides.
Standalone auto routing records the admitted Gufo or FastFlowLM backend
before model startup. A resumed assignment retains its recorded harness,
backend and native session. Named-project MCP spawns require an explicit
Pi harness in this mode. Read-only ACP sessions can use the Pi assignment
path. Existing OpenCode sessions keep their own lifecycle.

The private native Pi 1.10.0 run on FastFlowLM Light used
`qwen3.5:4b`, a 32K context, and two marker turns within one physically
owned NPU invocation. Both turns used the same Pi UUID and append-only
transcript. Native request times were 2.51 s and 0.84 s, with 413 and
221 owned XDNA command completions. Minimum available RAM was 102.75
GiB. The NPU selector and all private leases released. The private
receipt SHA-256 is
`57da490ec30bfdc09e0e7cd2aa01e874f50a19fe16e86db16317eaf402767333`.

This policy does not itself cut over existing installations. Native Pi
supervisor startup, shared NPU and broad interactive role coverage are
separate live acceptance gates. Where the requested strict worker route
cannot start Pi, HOS refuses the request before starting a substitute
harness.
