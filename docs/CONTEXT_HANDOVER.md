# Local agent handover — native context pack

> Delivery policy: [AGENTS.md](../AGENTS.md) defines the normal development gate. The procedures below are feature-specific reference protocols and historical evidence, not a mandatory rerun list. Reuse relevant recorded results, recheck changed behavior, and use the full comparison protocol only when the corresponding quantitative claim is needed. Keep evidence and unresolved limitations intact.

Owner objective: preserve Herdr-core as orchestration, add native shared knowledge and automatic handover, spend no paid model tokens on background memory processing, protect local research workloads. HOS-specific code, tests, extension manifest, local Claude-Mem settings helper and evaluation tool are provided in this branch. Native third-party packages, hooks, UI mods and hardware/runtime acceptance remain host work.

## Work order

1. Read CONTEXT.md, CONTEXT_EVAL.md, AGENTS.md, RESOURCES.md, PERMISSIONS.md. Record exact checked-out commit and `git status --short`. Run offline checks. Audit patch; do not merge until acceptance. Do not replace existing worktree/config or interrupt active sessions/experiments. Use a separate checkout and private backups.
2. Build the disposable fixture. Install pinned Memex on the host from exact upstream after source/license review; record versions/checksums. Enable CPU indexing and token accounting; verify source/project/session identity and cross-agent history. Run in an isolated profile before indexing real history. Test pause/rollback.
3. Prepare the local-only Claude-Mem settings (observer disabled, sync/fallback off), use its native installers on reviewed versions for Claude, Codex, OpenCode V2. Audit effective configs and hooks; disable telemetry. Never allow the upstream default cloud observer. If setup is ambiguous, report BLOCKED. Verify local worker actual environment and egress, preferably enforce loopback-only for the observer process using supported host isolation. Do not remove supervisor credentials or globally disable their network. Use only dummy fixtures while proving no cloud fallback. Check local gateway disabled, pause, wrong model, existing NPU slot busy, exclusive reservation, warm preemption and cleanup. Enable on dummy project only after checks; compare MiniCPM5 balanced and Qwen4 quality for accurate observations, backlog and resource impact. Measure actual error/dropped events and fail closed. No direct flm service bypass.
4. Run M1–M5, H1/H2, P1/R1 first. Check actual native SessionStart memory injection across linked worktrees and runtimes, Memex exact evidence, and read-only access. Ensure stale results are not treated as fresh test results. Audit exact memory MCP action names; native OpenCode capture/injection is separate from permission to query the MCP server. Do not grant cross-project search or mutation to a restricted role. If upstream cannot enforce the project boundary, leave worker search disabled and report this limitation. Confirm project filtering and negative fixture isolation. Evaluate upstream Open Handoff only if helpful. Do not create a duplicate memory database or tracker.
5. Install audited pinned Graft, RTK OSS, Context Mode (optional external), Serena one at a time; use native setup commands and backups, inspect generated V2 configs. Re-run permission tests including tool rewrites, deny cloud provider, deny writes from explorer, deny network/GPU/commit/push. No broad shell or MCP allowances. Test raw log evidence retrieval and exit status preservation. Test Graft freshness after source changes. Keep Context Mode execution tools out of workers unless safely scoped. Avoid duplicate context injection.
6. Install reviewed Herdr Agent Chat and Agent Usage first, followed by session browser and Git/review modules independently. Use native mod installation, a separate evaluation layout and normal approvals. Check Fedora compatibility, live visibility, correct terminal/session identity, attach/steer/interruption, correct provider and model routing. Never bypass HOS to resume local sessions. Keep native hc terminal fallback. Record actual pinned sources and rollback.
7. Run paired evaluation and collect real native cloud usage, accepted tasks, time, handover effort, retrieval correctness and local observer metrics; no estimates presented as measurement. Run actual contention validation only when owner permits a disposable GPU workload; strict experiments stay exclusive and background indexing is paused. Use CONTEXT_EVAL.md acceptance gates. Record versions, configurations and evidence paths in private host report. Share sanitized aggregate results only.
8. Return concise implementation and validation report, remaining blockers, exact commits/PRs, and recommended enablement settings. Keep all failures and negative results. If a tool duplicates another without measured benefit, propose leaving it disabled. Only merge or enable on real projects with owner approval.

## Required output from local agent

- Component/version/license/provenance matrix with status: installed, verified, failed, deferred; distinguish native package setup from tested integration.
- Before/after HOS and agent configuration changes (sanitized), no private tokens/logs.
- M1–M5, H1/H2, G1/O1, P1/R1/U1 results, including exact evidence locations and failed cases.
- Actual observer local model, confirmed no unexpected cloud requests, capture quality, blocked/deferred/dropped observations, tokens and latency, cleanup/experiment evidence.
- Paired evaluation JSON and summary, incomplete usage coverage and caveats.
- Native Herdr mod tests and rollback instructions.
- Small focused patch/PR for any required HOS extension or upstream compatibility issue; no wholesale rewrite, no fake success.

Do not treat offline CI as proof of hardware, native plugin, or cross-agent behavior. The configured local-only policy is not a security boundary against arbitrary same-user code; use supported OS isolation and verify real processes.

## Durable supervisor handover

The supervisor stores the latest approved checkpoint in the existing SQLite database. Use the
same explicit logical project as ownership, quota signals and the supervisor MCP server.
The checkpoint carries the approving holder, generation and sequence. A different owner can
read an existing checkpoint after transfer. Only the active holder at the current generation
can save a replacement. A save also verifies the sequence the writer last read, so simultaneous
writes cannot silently overwrite one another.

| Command | Behavior |
|---|---|
| `hos-supervisor --project team-hos handover-read` | Read the checkpoint, current ownership and up to 50 project report ACK records. |
| `hos-supervisor --project team-hos handover-save --holder codex --generation 1 --expect-sequence 0 < checkpoint.json` | Save an approved, redacted JSON checkpoint. Use sequence 0 for the first save and the last read sequence thereafter. |
| `hos-supervisor --project team-hos handover-context --artifact-root /path/to/approved-evidence` | Read the checkpoint and verify the referenced plan and evidence files. |
| `hos_handover` with `verify: true` | Verify evidence within the MCP server's configured project and `HOS_HANDOVER_ARTIFACT_ROOT`. |

The MCP tool accepts only the verification flag. It uses the project and supervisor identity
configured on that server. A prospective supervisor can read the checkpoint while ownership
is pending. Saves take place through the generation-fenced CLI.

`checkpoint.json` is a JSON object of at most 32 KiB. It includes these fields.

| Field | Contents |
|---|---|
| `repository`, `revision` | Stable repository identifier and full Git commit SHA. |
| `branch` (optional) | Exact `refs/heads/<name>` verified at save against `--checkout /absolute/worktree`. Omit for a revision-only or detached checkout. |
| `plan` | Relative `path` and lowercase `sha256` for the approved plan. |
| `tasks` | Up to 64 entries with `id`, `title`, `state` (`open`, `active`, `blocked` or `accepted`) and an `acceptance` list of one to eight criteria. |
| `assignments` | Up to 32 entries with a native assignment `name`, approved `task` ID, `source` (`claude`, `codex`, `opencode`, or `pi`) and `session` ID or null. Pi transcript evidence requires the assignment's exact UUIDv7. |
| `pending_decisions` | Up to 24 entries with `id`, `task` ID and `question`. |
| `evidence` | Up to 16 entries with `id`, `task` ID, `kind`, `source`, relative `path`, lowercase `sha256` and `session` (null for non-transcripts). |

Accepted tasks must cite an `artifact` with `source: "host"`. Verify that the plan and acceptance
artifact are present before relying on an accepted state. The repository and revision are
assertions from the approving supervisor. File verification checks local bytes against the
registered SHA-256. It does not rerun tests or prove that a file came from a Git commit.

The receiver gets the checkpoint even when the evidence root or optional memory is absent.
The report projection includes acknowledgement metadata and omits report bodies. It lists
unacknowledged reports first and flags a truncated projection. Use the original project inbox
to check other report IDs. Match assignment names and sessions to live HOS state before
steering or resuming work.

Evidence verification accepts regular files up to 128 KiB under the configured artifact
directory. It refuses symbolic links below that root. For a `transcript`, register an immutable
copy of a bounded native JSONL segment with a session ID that matches the assignment. Codex
segments need a `session_meta` record. The result records session identity and an assistant
event count. Assistant text, user text, tool arguments and provider payloads stay in the
original transcript. Review checkpoint prose before saving. Known credential patterns and
control characters fail validation.

A `memory` export from `memex`, `claude-mem` or `graft` is optional. Its local JSON file must name
the same `project`, `repository`, `revision`, `source` and `task`. The reader verifies identity
and digest and reports `missing`, `stale`, `conflicting`, `oversized`, `unavailable` or
`verified` as applicable. It does not inject memory prose or change approved task state.

Use a canonical evidence directory for `handover-context`. The reader holds that
directory open while checking the plan and all evidence. A move or replacement during
verification makes the bundle unavailable. A read pinned to a holder, generation and
checkpoint sequence checks that scope again after the filesystem checks.

After reviewing a local export, the current holder can approve its exact digest and attach
it to the current checkpoint.

Run supervisor examples from the HOS checkout. The default installation places the
controller at `~/.local/lib/herdr-opencode-supervised/hos-supervisor`. Use that full
path to run the installed controller.

```sh
scripts/hos-supervisor --project team-hos handover-memory-attach \
  --holder codex --generation 1 --expect-sequence 3 \
  --checkout /path/to/hos-plan-worktree --artifact-root /path/to/approved-evidence \
  --id reviewed-memory --task approved-task-id --source memex \
  --path reviewed-memory.json --sha256 "$reviewed_sha256" --approve
```

The command verifies the exact approved Git revision and branch, task and export metadata
before it appends the reference. It checks the current holder, generation and sequence again
at commit. The first attachment advances the sequence by one. An identical retry with the
current sequence returns `added: false`. A reused ID with different evidence fails.

### Prepare a reviewed Memex export

Start with an attached native Codex or Claude capture for the active task. Select one supported,
active Memex dream with one resolved local assistant citation. Provide its full dream,
generation, and record IDs from the approved private index.

```sh
hos-context memex-export --approve --project team-hos \
  --holder "$holder" --generation "$generation" --expect-sequence "$sequence" \
  --task "$task" --checkout "$checkout" --artifact-root "$evidence_dir" \
  --index-root "$private_index" --memex "$pinned_memex" \
  --native-transcript "$rollout" --transcript-evidence "$capture_id" \
  --dream-id "$dream_id" --dream-generation "$dream_generation" --record-id "$record_id"
```

The command reads the named index through a read-only, network-isolated Memex process.
It verifies the exact cited assistant record against the captured transcript bytes and
writes a private evidence file containing provenance and digests. The returned receipt
contains the ID, path and SHA-256 for a separate `handover-memory-attach --approve`.
The export leaves the index and checkpoint unchanged. [Native fixture](bench/HOS_OPTIONAL_MEMORY_EXPORT.md)

### Capture metadata from a named OpenCode assignment

Run the helper from the HOS checkout with an existing evidence directory. The canonical
plan task needs a unique stable ID and an explicit `by:` entry naming the HOS assignment.

```sh
scripts/hos-handover-capture --project team-hos --repo /path/to/hos-plan-worktree \
  --task approved-task-id --artifact-root /path/to/approved-evidence
```

The helper checks the assignment belongs to the same Git project, verifies any recorded
logical project, and reads only the named assignment's registered HOS JSONL log. Each assistant
event must carry the recorded OpenCode session ID. Missing, ambiguous, changing, oversized,
symlinked or mixed-session evidence fails capture. A session must already be recorded in HOS
assignment metadata. The helper does not search for an interactive session whose record has
no native log.

The private, content-addressed file records session and task identity, the source-byte hash
and assistant-event markers. New assignments record the Git revision and named branch
when the worker enters its native turn with the worktree lock held. Capture checks those
anchors against the current checkout. A change observed across turn boundaries clears the
shared log's checkout binding while preserving the session. The branch in the projection
identifies the worker's checkout. The supervisor checkpoint may name a different branch at
the same revision. Handover verifies the exact approved artifact, session and revision, and
marks it `stale` when the approved revision differs. Detached and older captures retain the
revision check. Logs without a verified revision still export session metadata with
revision verification `unavailable`.

Assistant prose, user messages, tool arguments and absolute log paths stay out of the
file and command output. Save the emitted `assignment` and `evidence` objects with
`handover-save`. Use the same artifact directory for `handover-context` to verify them.
The capture leaves owner and checkpoint state to the fenced save.

### Capture metadata from a completed Pi assignment

Assign the stable plan task to the exact HOS worker name and use the same
capture command. HOS records a completed Pi assignment's native UUID,
checkout identity, Git revision, and transcript fingerprint. A continuation
can include its preceding turns when they still match the last fingerprint
at the same revision. Capture verifies the private native JSONL file and
exports only the session header, provenance, and assistant-event markers.
Pi transcripts larger than 2 MiB are outside this capture path.

The private native replay used two turns of one Pi 1.10.0 session. The real
controller verified the resulting checkpoint. Capture refused a replacement
file with identical bytes after its inode changed. Run it with
`tests/fixtures/private_hos_pi_launcher.py --operator-default --handover-capture`
and the pinned `--pi-prefix` and native `--hc` arguments.

### Capture metadata from a registered Codex rollout

For a Codex assignment, use a trusted HOS assignment record containing `name`,
`source: codex`, `project`, `task`, `worktree`, `session`, `revision` and `log`.
Register the exact native rollout path under the selected account's absolute
sessions root. The helper opens only the registered session. Its output uses
the same assignment and evidence fields as the OpenCode capture.

```sh
scripts/hos-handover-capture --project team-hos --repo /path/to/hos-plan-worktree \
  --task approved-task-id --artifact-root /path/to/approved-evidence \
  --codex-sessions-root /absolute/path/to/selected-account/sessions
```

It verifies the session header, exact worktree and Git revision before reading
the recorded rollout body. The artifact includes assistant event markers and
the source hash. The checkpoint verifier checks the project, task, assignment
and session and reports a different Git revision as stale. Installed Codex
0.177.1 produced a native fixture rollout over stdio without a model turn. The
supervisor verified its artifact at the captured revision and reported it stale
after the checkpoint advanced. Automatic session registration and live cloud
handback remain separate checks.

### Enroll one cloud session for an approved assignment

An operator can enroll a pending Codex or Claude assignment from the active
owner's reviewed checkpoint before launching the native session. The checkpoint
must name the active task and pending assignment. The launcher supplies the
canonical plan checkout, session worktree, and exact provider directory. Use the
full Git revision and digest saved in that checkpoint.

A checkpoint with a named branch binds enrollment to that branch in the
session worktree. Bind, capture and cloud resume check the same ref again.
A named checkpoint requires a matching branch pin in its enrollment. Earlier
revision-only enrollments continue to work with revision-only checkpoints.

```sh
scripts/hos-supervisor --project team-hos cloud-session-enroll \
  --holder "$holder" --generation "$generation" --source "$provider" \
  --expect-sequence "$sequence" --task approved-task-id --assignment "$assignment" \
  --repo "$plan_checkout" --worktree "$session_worktree" \
  --provider-root "$provider_directory" --approve
```

A trusted launcher passes the returned ID to `cloud-session-bind` along with
the same holder, generation and provider, and supplies the native lifecycle
event on standard input. The first bind requires a fresh root startup. The
same session can supply a late transcript path when it closes. The controller
rechecks the exact owner and checkpoint before committing the binding. This
operation records the local enrollment receipt. The explicit capture command
publishes transcript metadata, and the checkpoint save retains its separate
approval. Production hooks and provider authentication still require live
qualification.

The private lifecycle fixture uses installed Codex and Claude Code with
scripted loopback providers. Both pinned versions emitted root SessionStart
and SessionEnd events, and HOS bound the exact native session and path for
each. Both paths were present at startup. The late path is covered by the
separate deterministic regression.

```sh
python3 -B tests/fixtures/private_cloud_session_lifecycle.py \
  --codex /absolute/path/to/codex --claude /absolute/path/to/claude
```

After the launcher binds the exact session and path, capture its metadata
under the same current owner and generation.

```sh
scripts/hos-handover-capture --project team-hos \
  --enrollment "$enrollment" --holder "$holder" --generation "$generation" \
  --source "$provider" --artifact-root /absolute/path/to/approved-evidence
```

The enrolled mode takes its source paths from the controller. It rechecks
the approved plan task, assignment, Git revision, and provider directory. It
publishes a metadata-only receipt bound to the exact session and checkpoint
sequence. Identical retries reuse the receipt. The approved checkpoint can
incorporate the evidence after separate operator approval.

For a new branch-bound Claude publication, each native main-session user and
assistant record must report the approved Git branch. This catches a recorded
turn on a same-commit alias even after the checkout returns to the approved
branch. A replay verifies the exact prefix of the previously published receipt
under its original validation scope. Revision-only enrollments still work.
For a new branch-bound Codex publication, the initial `session_meta.git.branch`
must match the approved branch. Codex stores Git metadata at session level.

New branch-bound Codex and Claude projections include the full ref in the artifact digest.
Attachment checks it against the enrolled branch. Readback reports the evidence
as stale if the current checkpoint names a same-commit alias or drops its branch.
Restoring the approved branch verifies the original bytes again. Historical
branchless receipts retain their original revision-only evidence checks.

```bash
python3 -B -m unittest discover -s tests -p test_cloud_session_enrollment.py -k new_claude_publication
python3 -B -m unittest discover -s tests -p test_cloud_session_enrollment.py -k new_codex_publication
python3 -B -m unittest discover -s tests -p test_cloud_session_enrollment.py -k existing_claude_publication
python3 -B -m unittest discover -s tests -p test_cloud_session_enrollment.py -k follows_the_approved_checkpoint_branch
```

The private Claude Code 2.1.345 callback also passed branch-bound publication,
explicit attachment, and reviewed export using scripted loopback providers.
The pinned native reproduction is in
[Optional memory export](bench/HOS_OPTIONAL_MEMORY_EXPORT.md#reviewed-claude-mem-observation-export).
The private Codex 0.177.1 callback passed branch-bound publication, exact
receipt replay, explicit attachment, and evidence readback using a scripted
loopback provider.

Build the proposed checkpoint from the published receipt. The command
verifies the artifact again and emits the prior checkpoint with the exact
assignment session and evidence reference added. Review the result before
approving the receipt.

```sh
scripts/hos-supervisor --project team-hos cloud-capture-propose \
  --holder "$holder" --generation "$generation" --source "$provider" \
  --expect-sequence "$sequence" --artifact-root /absolute/path/to/approved-evidence \
  < receipt.json > checkpoint.proposed.json
```

Attach the same reviewed publication at the same sequence.

```sh
scripts/hos-supervisor --project team-hos cloud-capture-attach --approve \
  --holder "$holder" --generation "$generation" --source "$provider" \
  --expect-sequence "$sequence" --artifact-root /absolute/path/to/approved-evidence \
  < receipt.json
```

The attachment rechecks the verified artifact and commits the exact assignment
session and evidence reference under the current owner. It advances the checkpoint
by one sequence and returns the enrollment and evidence IDs. It leaves tasks,
pending decisions, and report acknowledgments intact. If the reply is lost, check
the current sequence and evidence ID using `handover-context` before issuing
another approval. The previous sequence cannot be used to commit again.

The private lifecycle fixture with `--publish-metadata` exercised both
pinned native CLIs, including receipt publication and an identical retry.
Run its opt-in attachment check with the same private loopback responses.

```sh
python3 -B tests/fixtures/private_cloud_session_lifecycle.py \
  --codex /absolute/path/to/codex --claude /absolute/path/to/claude \
  --publish-metadata --adapter --attach-capture
```

Codex 0.177.1 and Claude Code 2.1.345 each published a metadata-only
receipt through their native close hook. The fixture attached the receipt
with explicit approval, verified checkpoint sequence 2 and its transcript
reference, and refused the stale approval. Each client used one scripted
loopback turn and no account credentials.

For a single explicitly enrolled launch, copy the fields from
`config/cloud-session-hook.example.json` into an owner-only manifest with the
approved values. Configure that launch's native root SessionStart and
SessionEnd hooks to call the reviewed checkout's absolute script path.

```sh
python3 -I -B /absolute/path/to/hos/scripts/hos-cloud-session-hook \
  --manifest /absolute/path/to/private-enrollment.json
```

At startup the adapter binds the exact session. On a verified close it
publishes metadata only when the manifest explicitly sets `capture_on_close`
to `true`, and writes the private `cloud-capture-<enrollment>.json` receipt
in the approved evidence directory. Review a proposal from that receipt
before approving attachment. The example leaves capture off. Keep the hook
configuration scoped to that launch and worktree.

For one Claude Code launch, generate the hook settings from the approved
manifest while in the enrolled worktree. Pass the JSON to Claude Code's
session-scoped settings flag. The command writes no settings files.
[Claude Code per-session settings](https://code.claude.com/docs/en/settings#change-a-setting-for-one-session)

```bash
settings=$(python3 -I -B /absolute/path/to/hos/scripts/hos-cloud-session-hook \
  --manifest /absolute/path/to/private-enrollment.json --claude-settings) &&
  claude --settings "$settings"
```

In the private `--adapter --claude-per-launch` fixture, Claude Code 2.1.345
bound the enrolled session before sending its scripted provider request.
The close hook published the exact metadata receipt and left the approved
checkpoint intact. No user or project settings files were created.

For Codex 0.177.1, the launch flags declare a fixed hook command. Review only
its two SessionFlags entries in the native hooks review before launching the
enrolled session. Codex stores the reviewed hashes through the normal hook
trust mechanism. Keep the same interpreter and HOS script paths for subsequent
launches. The owner-only manifest is selected separately for each launch.
[Codex hook review and trust](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)

```bash
manifest=/absolute/path/to/private-enrollment.json
if settings=$(python3 -I -B /absolute/path/to/hos/scripts/hos-cloud-session-hook \
  --manifest "$manifest" --codex-settings); then
  mapfile -t overrides <<< "$settings"
  env -u HOS_CODEX_SESSION_MANIFEST codex --config "${overrides[0]}" --config "${overrides[1]}"
fi
```

Exit that review session, then launch from the enrolled worktree in the same
shell with the identical flags and the private manifest attached.

```bash
HOS_CODEX_SESSION_MANIFEST="$manifest" \
  codex --config "${overrides[0]}" --config "${overrides[1]}"
```

Without a launch manifest the hook is inert. With a manifest it uses the usual
owner, generation, project and checkout checks before binding a root session.
An isolated Codex 0.177.1 run used native review for the two fixed declarations.
The same reviewed commands bound distinct manifests and native sessions in
two linked worktrees and produced both metadata receipts. Selecting the
second manifest from the first worktree failed to bind. Both checkpoints and
the preexisting hook's trust status stayed intact.


Both pinned native CLIs passed the private `--adapter` lifecycle fixture.
It verified empty hook output, an exact private receipt, and an unchanged
approved checkpoint with a scripted loopback provider.

Codex 0.177.1 also discovered per-launch SessionStart and SessionEnd hooks
supplied as config overrides in a private loopback run. It listed both under
the session-flags source with untrusted status, completed the scripted
provider turn, and skipped both hooks. Existing private user settings and
hooks stayed byte-identical. An enrolled Codex launch needs native review
of the exact hook definitions before using those hooks.
[Codex hook review and trust](https://learn.chatgpt.com/docs/hooks#review-and-trust-hooks)

### Capture metadata from a registered Claude Code session

Use the same trusted registration fields with `source: claude` and include
`log_sha256`, the SHA-256 of the completed native JSONL file. The native rows
identify the session, working directory and branch. The registered full Git
revision and transcript digest tie those exact bytes to the approved checkout.

```sh
scripts/hos-handover-capture --project team-hos --repo /path/to/hos-plan-worktree \
  --task approved-task-id --artifact-root /path/to/approved-evidence \
  --claude-project-dir /absolute/path/to/selected-claude-project
```

The helper opens the exact `<session>.jsonl` file in the registered project
directory and verifies main-session conversation records. It publishes only
assistant event markers and provenance. Installed Claude Code 2.1.345 produced
a native transcript using one scripted loopback response. The supervisor
verified the artifact at the registered revision and reported it stale after
the checkpoint advanced.

### Verify evidence across managed handover

```sh
python3 -m unittest discover -s tests -p test_handover_capture.py -v
```

The lifecycle fixture captures OpenCode event metadata on a disposable linked checkout at
the approved revision. The real supervisor CLI commits a cloud checkpoint, transfers
ownership to the reserved local holder using a synthetic ready receipt, then returns
ownership to the original cloud holder using a linked quota recovery and explicit handback
approval. New MCP processes verify the checkpoint while each receiver is pending and after
the ownership transfer commits.

All four reads recover the same plan digest, revision, task, pending decision, approved
assignment, exact session and assistant-event count. The acknowledged report stays
acknowledged, and the previous holder is fenced. Supplemental files are marked missing,
stale or conflicting according to their evidence, with the original context intact.
An unrelated logical project returns no checkpoint or reports. Raw transcript and memory
prose stay out of the verified context.

On 2026-12-14, all 22 capture tests passed on reviewed revision `26f4c0c`.
The lifecycle test compared the entire checkpoint in each state, including
the repository, revision, plan, acceptance criteria, pending decision,
assignment, session and exact evidence. Fresh native H1 replays for Codex
and Claude passed against Herdr 0.1.23 and OpenCode 2.5.1 with scripted
providers. Each refused a same-commit branch alias and preserved the
earlier report acknowledgment. This completes the F5 persistence gate.
Authenticated provider publication and installed shared-gateway continuation
retain their F6 and production acceptance gates.

For an activated local supervisor, the MCP handler rechecks the owner,
generation and checkpoint sequence after verifying the artifact and native
checkout. If the owner saves a newer checkpoint during that verification,
the handler refuses the earlier result. A private Git and SQLite test
advanced the sequence under the same holder and generation and verified
that a fresh read returns the new checkpoint.

The fixture exercises durable ownership and evidence retrieval with private synthetic
records. Live OpenCode capture and continuation, Claude and Codex session selection,
and optional memory export wiring remain separate qualification steps.

### Scoped checkpoint and optional memory acceptance

The native H1 replays used Codex 0.177.1, Claude Code 2.1.345, Herdr
0.1.23 and OpenCode 2.5.1 with scripted loopback providers. Both source
sessions preserved the exact branch, revision, remaining check, session
and evidence in the receiving checkout. A same-HEAD alias was refused.
Restoring the approved branch also restored the same verification
result. Existing report acknowledgments and the pending report survived.

The Memex 0.37.0 replay exercised all optional evidence states through
the same read-only MCP. The missing, conflicting, and stale cases
preserved the approved task, decision and reports. The result contained
only scoped metadata and dispositions. It made zero model requests.
The reproducible invocation is in the
[optional memory verification report](bench/HOS_OPTIONAL_MEMORY_EXPORT.md).

If an intentionally scoped reader encounters an unknown project,
the controller's initial `FENCED` response is preserved. The fallback
owner lookup only supplies a candidate generation for an audited
native rebind. The proactive control still verifies the exact
checkpoint after that rebind. Authenticated publication and continued
work through the installed gateway remain tracked in the roadmap.
