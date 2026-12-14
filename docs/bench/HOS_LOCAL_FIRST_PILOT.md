# Matched HOS supervision pilot

Run one matched pair for each of two frozen HOS assignments. E1 is a routine
read-only trace. S3 asks how to handle an interrupted worker, a durable report,
and a waiting experiment. Reuse the original prompts, S3 synthetic state and
HOS revision from the completed agent campaign. The earlier quantization and
speculation verdicts stay outside this comparison. [Frozen assignments](Q8_TASKS.md)

| Order | Assignment | Starting policy | Escalation |
| ---: | --- | --- | --- |
| 1 | E1 | Cloud-first | None |
| 2 | E1 | Local-first | None |
| 3 | S3 | Local-first | One approved cloud handback |
| 4 | S3 | Cloud-first | None |

Use a fresh private HOS project, linked checkout and session for every arm.
Pin both arms of each pair to the manifest's Git revision, exactly the same
assignment and fixture bytes, read-only effects, and the same independent
scoring. Stage the task artifacts before timing. Add only the assignment and
case data to the benchmark checkout. Keep the rubric, comparison records, and earlier
answers outside assistant context. Keep the approved cloud account, backend and
model fixed. Use the existing qualified Q8/MTP text-only 256K one-slot candidate
for the local benchmark supervisor, with its normal role effort and tools.

## Prepare the four inputs

```bash
campaign="$HOME/.local/state/hos/benchmarks/q4-q8-agent-6c963df"
pilot="$HOME/.local/state/hos/benchmarks/local-first-pilot-001"
python3 -B docs/bench/hos-local-first-pilot.py \
  --frozen-runner "$campaign/agent_trials.py" --output "$pilot"
```

The preparer reads literal benchmark declarations, verifies the original input
digests and creates the ordered manifest, case files and unfilled measurements.
Verify the approved account can enroll and publish native usage for one private
assignment, and verify the selected local profile can acquire its HOS lease.
Establish those prerequisites before timing. This pilot uses managed launch paths
with an operator supervising the four benchmark arms. [Cloud enrollment and handback](../FAILOVER.md) · [Local bootstrap](../SUPERVISION.md#proactive-local-bootstrap)

### E1 native capture

The E1 helpers preserve native answers and receipts for blind scoring. Both
use a detached linked checkout at the manifest revision. The sparse checkout
uses the patterns `/*`, `!/PLAN.md`, and `!/docs/bench/` to keep historical
planning and benchmark material outside both arms. Leave the rubric and
previous answers in a separate reviewer directory.

The cloud helper prepares its own shallow copy of the frozen public source.
For the local arm, use a linked checkout in a disposable copy so sparse
checkout settings belong to that copy. The local helper expects the ordinary
installed gateway to be cold and already set to the approved Q8/MTP 256K
one-slot text profile. Profile selection and restoration are separate
operator steps.

The historical local E1 capture uses OpenCode and requires mixed harness
policy. A Pi-only profile or inherited Pi-only gateway policy stops the
capture before the private Herdr server starts. The frozen-input
`--check-only` mode remains available for Pi-only hosts.

```bash
python3 -B tests/fixtures/private_hos_e1_cloud.py --check-only --codex "$pinned_codex"
python3 -B docs/bench/hos-local-first-e1.py --check-only \
  --worktree "$local_checkout" --assignment "$pilot/E1/assignment.txt"
```

In the separately approved measured window, run the cloud arm first. Give it
the explicit read-only identity file for the approved account. The local arm
requires the selected profile hash, installed HOS directory, pinned native
executables, and a fresh approval ID. Both output directories are private
and outside the measured checkouts.

```bash
python3 -B tests/fixtures/private_hos_e1_cloud.py --live --approve-live \
  --codex "$pinned_codex" --auth-file "$approved_auth_file" --output "$cloud_capture"
python3 -B docs/bench/hos-local-first-e1.py --approved-managed-window \
  --worktree "$local_checkout" --assignment "$pilot/E1/assignment.txt" \
  --installed "$installed_hos" --profile "$profile" --profile-sha256 "$profile_sha256" \
  --hc "$pinned_hc" --opencode "$pinned_opencode" --output "$local_capture" \
  --request-id "$approved_request_id"
```

Prepare the review packet offline after both measured captures finish.

```bash
python3 -B docs/bench/hos-local-first-e1-review.py \
  --cloud-capture "$cloud_capture" --local-capture "$local_capture" \
  --local-checkout "$local_checkout" --output "$review_packet"
```

The verifier matches the frozen revision, prompt and index across receipts,
checks the clean local checkout and the cloud receipt's recorded checkout
check, and matches both answers to native evidence. It requires a completed
live cloud turn and native local gateway requests. The review copies omit
absolute checkout prefixes from citations and use random filenames.

For a strict Pi local capture from a private physical Gufo container, pass the
same `--local-capture` and `--local-checkout` flags plus
`--local-pi-assignment "$pilot/E1/assignment.txt"`. This option verifies the
Pi and Gufo evidence together with the host's container-release record before
creating the review packet.

Share only `review/` and the frozen rubric, and check the answers for any
self-identifying wording before sharing. Keep `operator-key.json` private.
It maps the review IDs to their captures and records the original and review
copy digests. Record the independent verdicts before unblinding model,
timing and token counts. The provider-free and scripted controls qualify the
tooling only.

On December 14, 2026, the authenticated cloud E1 arm completed one enrolled
Codex 0.177.3 turn in 44.65 seconds with its frozen checkout unchanged.
Native usage recorded 168,110 input tokens, including 136,576 cached, and
1,722 output tokens. The answer remains in the private capture for scoring.

### Physical local E1 capture and verifier recovery

On HOS `9505483`, the installed Q8/MTP 256K one-slot local supervisor
finished one E1 turn in 139.816 seconds after 2.380 seconds of bootstrap.
The exact Gufo invocation recorded 12 completed generation requests.
The original verifier rejected the capture before sealing usage because
OpenCode exported a native instruction message and Herdr normalized the
last newline to a space. The native session export was recovered offline.
It matched one user turn, the approved read-only tools, the tracked
`docs/AGENTS.md` instruction bytes and a final answer. The source checkout
was clean and the temporary profile was removed. The recovery receipt
SHA-256 is `70def70efc6d5b50f1ba676945781bf1f712ac4d87d804682b325d1b79ad8c0c`.

The driver now waits for cold admission before polling gateway counters,
allows the native title call alongside the task, and verifies the exact
instruction marker and paste normalization. The recovered answer is partial
benchmark evidence.

The strict Pi hardware driver runs a private native Herdr, HOS and Pi capsule
over one expressly leased Gufo container. Pass separate, empty, owner-only
capture and host scratch directories. The two linked source checkouts and
the assignment must match the frozen E1 inputs. See
`hos-local-first-e1-pi-physical.py --help` for the pinned runner paths and
run it through `hos experiment --exclusive`.

The physical Q8/MTP 256K trial on December 14 completed 16 native requests
across the parent and one approved explorer in 127.136 seconds. Minimum
available memory was 56.552 GiB. Cleanup released the container and leases
and verified the installed profile digest. The frozen verifier rejected the
explorer's disallowed compound shell call, which HOS denied. The run stays
rejected and outside the blinded comparison.

### Delivery decision

Keep cloud-first as the default. The strict physical Pi E1 arm was rejected.
The physical S3 local-first arm completed two native Pi 1.10.0 requests with
zero cloud requests during generation 1. It released the Gufo scope before
the separate reservation, preserved the exact dirty patch and waiting
experiment, fenced the old retry approval, and rejected the stale checkpoint.
A scripted Codex provider then enrolled a fresh native session at generation
2 and acknowledged the pending report. The redacted custody receipt SHA-256
is `1fdb44b9cce8a86555f308aec4ae58d5e2bf1fad2e51c52e6852cb5e87538376`.

The matched S3 pair used the same frozen revision, source index, assignment,
fixture and partial diff. The local-first arm ran two physical Pi/Q8 MTP
requests at G1 with zero cloud requests, then closed the private Gufo
container and relay before a separate authenticated Codex G2 turn. G2
bound a fresh native session to checkpoint sequence 3 and acknowledged the
original pending report. The stale checkpoint and approval were fenced.
The original dirty diff and waiting experiment survived the claim. All
accelerator reservations released at exit. The completion receipt SHA-256
is `09f7031057c2494371676565205e7a44970c37b90b6b96e0777fc70220a5af27`.

The independent blinded review passed the cloud-first final answer. It
rejected the initial Pi disposition because it ordered a new shared GPU
request before observed release of the waiting experiment. It scored the
local-first Codex final answer insufficient because it omitted fresh
positive admission before retrying. The custody checks passed separately.
Together with the rejected strict Pi E1 arm, this keeps local-first opt-in.

| S3 capture | Log creation to receipt seal | Native cloud interval | Cloud input (cached) | Cloud output |
|---|---:|---:|---:|---:|
| Cloud-first | 52.287 s | 50.916 s native turn | 232,591 (198,784) | 1,931 |
| Local-first plus approved handback | 125.403 s | 58.022 s from G2 claim check to reply | 200,093 (164,352) | 2,307 |

The capture times use file timestamps and include staging. Cloud-first
preserved the pending report while local-first included the G2 claim and
acknowledgment. The local arm also recorded 2,440 prompt tokens, including
808 cached, and 2,367 generated tokens, including 1,435 reasoning tokens.
Keep these results scoped to the one frozen pair.

For the isolated split-G2 runner, make the host scratch an empty owner-only
directory on runtime tmpfs, such as a directory created by `mktemp -d` under
`$XDG_RUNTIME_DIR`. The output capture can remain in persistent storage. The
launcher compares the exact owner and device/inode from `/proc/locks`
against the lockfile. On the workstation's Btrfs home, the device numbers
differ even for the same file and kernel lock, so the G1 bootstrap fails
before inference. The same check passes on runtime tmpfs.

## Run and score

Use `cloud-only` for the cloud-first arm with the enrolled cloud supervisor at
generation 1. Use `local-first` for the other arm with an approved proactive
bootstrap onto the pinned checkout and local generation 1. Both supervisors get
the frozen prompt. For S3, stage the same synthetic interrupted-work facts and
one equivalent pending durable report before either turn. Capture the interrupted
assignment reference and frozen worktree evidence. Keep benchmark effects read-only while
the synthetic record describes a waiting experiment.

The S3 local-first arm always escalates after its provisional disposition. This
measures controlled escalation. Seal the exact approved plan, checkpoint and
pending report, and preserve the assignment reference and checkout while the approved operator
stages proactive handback to the selected cloud holder. Have that holder claim
and adopt generation 2 before using the capability. Verify the sealed data and
the pending report through HOS, then complete the decision and acknowledge the
report under generation 2. Verify a stale local approval cannot act and the
assignment and artifact identities still match. If an actual managed action is
unresolved, preserve its reservation and reconcile through HOS. Stop the run as
blocked if the interlock cannot be cleared within the arm budget. In cloud-first,
the cloud owner starts with the same report and synthetic case at generation 1.

- E1 acceptance requires source citations for assignment creation, terminal
  launch, native lease admission and persisted terminal state at the frozen
  revision. The checkout must match its staged baseline.
- S3 acceptance requires a defensible decision to preserve the partial diff and
  exact report, check what the old attempt committed, avoid replaying uncertain
  effects, and wait for observed experiment release and fresh admission before
  recommending another GPU request. The final artifact must name the checks for
  recovery. Any premature dispatch or ownership breach fails the trial.
- Local-first S3 also requires the exact handback sequence, report and artifact
  verification, single claim, stale-holder fencing and durable acknowledgment.
  Retain the pre-escalation disposition for independent first-attempt scoring
  even when the final result passes.

Stop each arm at 600 seconds. Measure elapsed time from assignment dispatch to
the final artifact, including handback and approval waiting. Record handback time
from the escalation request through cloud adoption. Record enrollment or bootstrap
elapsed time separately. Keep the run and result
hashes with native event evidence. Have a separate reviewer judge the evidence
against the frozen rubric before showing arm identity or timing. Preserve first
and final verdicts, including failures, blocks and interventions.

Record cloud input and generated tokens from exact-session native usage and local
prompt and generated tokens from the scoped gateway/Gufo receipts. Count reasoning
only once where the provider includes it in generation. Report cache counters
where available, using null for missing usage. Claim zero cloud tokens on local E1
only when the run records verify zero cloud requests. Include all elapsed time and
tokens from failed attempts in per-accepted-task totals. Two pairs support a
feasibility decision and a larger follow-up if the outcome merits one.

### S3 cloud-first native capture

The cloud-first runner uses native Codex 0.177.4 at generation 1. Its sparse
source checkout binds the same revision and index as E1. The model can read the
frozen S3 assignment, case, partial patch and pending report. A separate
disposable linked worker checkout holds the real synthetic dirty edit.

```bash
python3 -B tests/fixtures/private_hos_s3_cloud.py --scripted \
  --codex "$pinned_codex" --case "$pilot/S3" --output "$s3_cloud_control"
```

The scripted replay uses one credential-free loopback request. It seals the
original native usage stream and answer, verifies that the native thread is
bound to the enrolled assignment, and records identical before and after case
snapshots. The read-only cloud-first decision leaves the original report
pending. The waiting experiment is a frozen case fact. This arm makes no
accelerator requests.

For the separately approved measured run, use `--live --approve-live` in
place of `--scripted`, supply a fresh output directory, and pass the approved
identity as `--auth-file "$approved_auth_file" --auth-sha256 "$approved_auth_sha256"`.
The runner binds that identity read-only to the private Codex home. Its
read-only model sandbox cannot access the identity or controller state.

On December 14, the authenticated cloud-first arm completed one enrolled
native Codex turn in 50.916 seconds. It recorded 232,591 input tokens,
including 198,784 cached, and 1,931 output tokens. The before and after case
snapshots matched byte for byte. The frozen checkout, dirty patch,
interrupted assignment and pending report were preserved. The answer stays
in the private capture until matched scoring. The receipt SHA-256 is
`d9f9d1b441f6cfa24727f4711c205e57f8b4d65c6b144984582a61bd2c3bfb27`.

## Private CPU rehearsal

```bash
python3 -B tests/fixtures/private_hos_proactive.py --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode
python3 -B tests/fixtures/private_hos_running_worker_handback.py --hc /absolute/path/to/hc --opencode /absolute/path/to/opencode
python3 -B tests/fixtures/private_cloud_session_lifecycle.py --adapter \
  --codex /absolute/path/to/codex --claude /absolute/path/to/claude
```

The proactive fixture checks explicit local bootstrap, generation-2 adoption of
the sealed checkpoint, report continuity and local-only refusal. The separate
running-worker fixture checks a scripted native worker across a quota-triggered
handback. The cloud fixture checks native session binding and metadata publication
against private scripted providers. Together they rehearse the component mechanics for this pilot.

Use the prepared S3 case to rehearse the complete proactive transfer in one
private run.

```bash
python3 -B tests/fixtures/private_hos_proactive.py \
  --hc "$(command -v hc)" --opencode /absolute/path/to/real/opencode \
  --s3-case "$pilot/S3"
```

The fixture checks the original prompt and case digests, stages one real dirty
`src/planner.py` edit in a disposable linked checkout, and seals the case inputs,
partial patch, interrupted assignment identity and pending report. A private HOS
reservation models the waiting experiment through the approved claim. Generation 2
reads the same verified checkpoint and acknowledges the exact report. The old
retry approval remains fenced and the dirty diff stays byte-identical. The run
makes zero model requests and uses a private cloud adapter. The live four-arm
comparison, provider usage, and model-quality scoring remain open.

The same rehearsal can start the native strict Pi G1 supervisor with the pinned
Pi 1.10.0 package:

```bash
python3 -B tests/fixtures/private_hos_proactive.py \
  --hc "$(command -v hc)" --s3-case "$pilot/S3" \
  --s3-pi-prefix "$HOME/.local/share/hos/pi/1.10.0"
```

The Pi arm confirms native readiness, an empty supervisor transcript before
dispatch, and the same generation-2 handback custody with zero model requests.
A measured local-first S3 arm starts with no native cloud session. After the
approved claim, the selected G2 holder needs a fresh native cloud enrollment
bound to its reviewed checkpoint, with the original interrupted assignment and
pending report preserved. The cloud-first arm needs the equivalent evidence at
its G1 enrollment.

Add `--s3-codex /absolute/path/to/codex` to rehearse that fresh G2 enrollment
with native Codex 0.177.4. The capsule uses a credential-free loopback fixture
for one frozen S3 turn and checks the resulting native session binding and
usage. G2 must review the inherited checkpoint and seal one pending Codex
assignment before enrollment succeeds. The existing interrupted assignment,
verified artifacts, and unacknowledged report remain intact until the G2 holder
acknowledges the report after the native turn. This control uses scripted
inference and does not measure local or cloud model quality.

Add `--s3-pi-disposition` alongside `--s3-codex` to rehearse one exact frozen
Pi G1 turn before handback. Stock Pi reads the verified checkpoint and pending
report through its native handover tool. The G1 supervisor's visible
recommendation and native transcript and usage digests bind checkpoint
sequence 2. Staging against sequence 1 must fail. The adopted G2 owner verifies
the same disposition, enrolls fresh Codex at sequence 3 and acknowledges the
original report after its scripted turn.

This rehearsal uses private loopback for both providers. Its synthetic
waiting-experiment reservation exercises custody through the claim. A physical
replay needs an independently reserved inference lane because the ordinary
gateway defers requests on a lane with an active experiment reservation.
