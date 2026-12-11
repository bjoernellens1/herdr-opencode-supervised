# Native context pack — HOS / Herdr-core

Status: implementation for staged host evaluation, not a fully installed bundle. Existing Herdr-core remains the only agent lifecycle and messaging layer. Existing native transcripts and Git remain authoritative. Do not copy private memory databases, logs, settings, credentials or benchmark data into this public repo.

## 1. Architecture and responsibilities

| Upstream | Single responsibility | Initial rollout |
| --- | --- | --- |
| [Memex](https://github.com/nicosuave/memex) | Exact native conversation history, source references and reconstructed usage | CPU-only continuous indexing, local skills and MCP |
| [Claude-Mem](https://github.com/thedotmack/claude-mem) | Distilled cross-session knowledge, native capture and recall | One shared local worker, NPU observer via HOS; opt-in |
| [Graft](https://github.com/h0rn3t/Graft) | Current repository graph, symbol lookup | Per-worktree index, native MCP |
| [RTK OSS](https://github.com/rtk-ai/rtk) | Routine tool output filtering | Supervisor hooks first |
| [Context Mode](https://github.com/mksglu/context-mode) | Large evidence storage and retrieval | Optional external supervisor plugin, not vendored |
| [Serena](https://github.com/oraios/serena) | Precise LSP navigation | Selective on demand |
| [Open Handoff](https://github.com/luan844/open-handoff) | Exact branch-scoped task checkpoint | Evaluate incrementally; retain only if better than memory alone |
| [Agent Chat](https://github.com/werlang/herdr-agent-chat), [Power Tools](https://github.com/stefanoginella/herdr-powertools), [Sessions](https://github.com/cunderw/herdr-sessions), [Redline](https://github.com/iampedii/herdr-redline) | Native Herdr UI | Install separately in an evaluation layout |

No new HOS database, vector service, agent scheduler or custom frontend. Store knowledge in upstream systems; keep exact evidence in native logs, Git and test artifacts. Use a short shared-context skill for progressive retrieval and handover conventions. Avoid duplicate task trackers and duplicate automatic injections. Agenttrail is an optional later evaluation, not a prerequisite.

## 2. Prepare safely

Review this branch and run the offline suite before installing. Work in a separate HOS checkout and disposable evaluation projects, not the live SceneWeave checkout. The installer copies HOS helpers and skills, preserves existing host configs, and does not start inference or install any third-party software. It does replace the installed HOS executable files and unit definitions, so run it only when the owner has agreed that all HOS jobs and experiments are idle. Existing services keep their old process until restarted. Back up prior HOS install and service/config state, plus agent and Herdr configuration. Use a private local backup directory with mode 0700.

```bash
python3 -m unittest discover -s tests -v
bash scripts/install.sh
hos doctor
hos-context doctor
hos-context plan
hos-context plan memex
```

For each third-party component, inspect its release/source and license, select a specific release/commit, verify downloaded hashes when published, and record exact installed version, source commit, license and config changes in the private host report. Do not run a remote install script or unpinned package blindly. The manifest lists native commands, not a tested version lock or an automatic installer. Re-check each upstream CLI's help at the chosen revision. Node/Go/Rust dependencies are per upstream; do not upgrade Fedora, ROCm, XRT or OpenCode to satisfy a plugin without separate approval.

Install only in a dedicated trusted evaluation profile at first. Native plugins and hooks run code as your user. Review their source and diffs. The local worker allowlist is not a security sandbox, and MCP/command rewrite plugins may bypass its intended boundaries. Do not give workers unrestricted Context Mode, Serena editing, RTK wrapper commands, shell, or global transcript search. Use project-scoped retrieval and verify the actual V2 permissions. Do not expose memory services outside loopback, and do not enable remote sync, telemetry, embeddings downloads, or cross-machine indexing without separate review. Inspect whether local indexing includes unrelated projects and secrets; avoid private/sensitive test data.

## 3. Persistent shared memory first

### 3.1 Memex (raw evidence and accounting)

HOS pins Memex `v0.37.0` from `nicosuave/memex` at `e364e0899a66941d5657a4cdb333ff723a3099a1`.
The upstream Linux x86_64 archive and its extracted executable hashes are recorded in `context/extensions.json`.
Run the fixture with the extracted executable in a disposable location. [Pinned release](https://github.com/nicosuave/memex/releases/tag/v0.37.0)

```bash
python3 context/eval/verify_memex.py --binary /path/to/verified/memex
```

The verifier checks the binary digest and version and starts it under Bubblewrap with networking disabled and generated transcripts mounted read-only. It explicitly builds a lexical index in scratch space and reads back records by session ID, exact source path and record ID. It checks Claude JSONL, Codex JSONL and the OpenCode V2 SQLite projection.

Live retrieval should use an explicitly reviewed corpus and the absolute checkout via `search --cwd`. Keep the source path and session/record IDs when retrieving the original. The pinned `usage` CLI has no `--cwd` filter and can scan sources to cache counters. Give it only the approved project corpus and a private writable index. Treat reconstructed counters as usage evidence alongside native logs. For the isolated OpenCode V2 profile, the reviewed corpus source derives from `~/.local/share/hos/opencode-v2/opencode` and is exposed through `OPENCODE_DATA_DIR`. HOS worker stdout JSONL and the OpenCode V2 database are distinct sources.

When a linked checkout needs evidence captured in another checkout, use the
approved source cwd and exact shared Git revision.

```bash
hos-context memex-find --source-checkout "$source_checkout" --worktree "$linked_checkout" \
  --expect-revision "$approved_head" --index-root "$private_index" \
  --memex "$verified_memex" --query "$search_phrase"
```

The operator supplies the canonical absolute paths and an owner-only index.
HOS verifies both registered worktrees and the pinned Memex binary. It runs a
bounded lexical search with the approved index mounted read-only in a private
network namespace, then rechecks both worktrees before printing JSONL records.
Each record carries the native source, session, record ID and source path.
The installed command reads its executable checksum from the packaged release
manifest alongside the operator's extension catalog.

Native Memex tools can search across projects. Worker MCP permissions, global indexing and daemon enablement remain behind live scope and lifecycle qualification. Verify actual HOS OpenCode records and project/session identity before enabling capture or resume on live work. Keep native transcripts authoritative.

### 3.2 Claude-Mem — one local worker, all three runtimes

Official sources: [platform integration](https://github.com/thedotmack/claude-mem/blob/main/docs/public/platform-integration.mdx), [custom endpoint](https://github.com/thedotmack/claude-mem/blob/main/docs/public/usage/openai-compatible-provider.mdx), [configuration](https://github.com/thedotmack/claude-mem/blob/main/docs/public/configuration.mdx).

First stop the existing Claude-Mem worker and capture hooks (if any), and review any existing memory settings and account/sync state. The helper manages the documented provider/observer keys, preserves unrelated settings, makes a private timestamped backup, and does not restart a worker. It sets quota fallback off, clears endpoint failover and source-specific routing, disables cloud sync configuration and observer by default, sets a local API token if absent, and configures git-remote project identity. This changes those managed settings intentionally; back up the original. It is not a network sandbox. Worker environments, dotenv files, other sessions, older plugin versions, install-time settings and hosted/server modes can override configuration. Use one pinned worker installation and one data directory across the harnesses.

```bash
hos-context memory-config
hos-context memory-config --apply
hos-context memory-config --check
```

Select a reviewed version that supports all configured options (including OpenCode V2, provider fallback off, observer batching and git-remote project names). Replace the placeholder with that version. Do not enable hosted observer signup or permit observer inference during installation.

```bash
CMEM_VERSION=REPLACE_WITH_REVIEWED_VERSION
npx "claude-mem@$CMEM_VERSION" install --help
# Confirm --provider openai-compatible and --ide are supported BEFORE proceeding.
export CLAUDE_MEM_ONLINE_OPTIN=false
export CLAUDE_MEM_SKIP_SHELL_RC=1
export CLAUDE_MEM_OBSERVER_ENABLED=false
export CLAUDE_MEM_QUOTA_FALLBACK_PROVIDER=off
export CLAUDE_MEM_PROVIDER=openai-compatible
export CLAUDE_MEM_OPENAI_COMPAT_PRESET=custom
export CLAUDE_MEM_OPENAI_COMPAT_BASE_URL=http://127.0.0.1:18091/observer/v1
export CLAUDE_MEM_OPENAI_COMPAT_MODEL=minicpm5:15b-a2.5b
# Run only if supported by the pinned install help.
npx "claude-mem@$CMEM_VERSION" install --provider openai-compatible --ide claude
npx "claude-mem@$CMEM_VERSION" install --provider openai-compatible --ide codex-cli
npx "claude-mem@$CMEM_VERSION" install --provider openai-compatible --ide opencode
npx "claude-mem@$CMEM_VERSION" telemetry disable
unset CLAUDE_MEM_ONLINE_OPTIN CLAUDE_MEM_SKIP_SHELL_RC CLAUDE_MEM_OBSERVER_ENABLED
unset CLAUDE_MEM_QUOTA_FALLBACK_PROVIDER CLAUDE_MEM_PROVIDER CLAUDE_MEM_OPENAI_COMPAT_PRESET
unset CLAUDE_MEM_OPENAI_COMPAT_BASE_URL CLAUDE_MEM_OPENAI_COMPAT_MODEL
hos-context memory-config --apply
hos-context memory-config --check
```

If the pinned CLI has different identifiers, refuses the local provider flag, uses the hosted worker, changes permissions/providers or still starts a paid observer, STOP and correct it before running any further capture. Do not use the cloud default as a workaround. Read effective worker settings (not merely this shell's environment), confirm no remote sync and telemetry disabled, native hooks/MCP load in all runtimes, and that OpenCode keeps V2 format (`mcp.servers`) and all local provider/role policies. Use the exact native installer/plugin path for that version rather than duplicate its hooks. Trust Codex hooks only after reviewing commands. Preserve existing HOS config and other plugin hooks; inspect before/after. The default HOS role policy denies non-allowlisted MCP actions: native capture and bounded SessionStart injection may work even when explicit memory search is denied. For local workers, enable only exact read-only search actions from the actual installed V2 catalog after proving the upstream server enforces the intended project/data boundary. A caller-supplied project filter alone is not enforcement. Do not grant a global memory-server wildcard or expose mutation/corpus-execution tools. If scoped retrieval is not supported, keep interactive memory search supervisor-only, retain local capture/injection, and report the gap. Do not print local API tokens or upload backups.

When idle and approved, add these lines to existing ~/.config/hos/host.env (do not duplicate or overwrite other settings):
```bash
HOS_CONTEXT_OBSERVER=1
HOS_CONTEXT_OBSERVER_PROFILE=balanced
```

Start paused and restart the already configured gateway only after verifying no active jobs:
```bash
hos-context observer pause
systemctl --user restart hos-gateway
hos-context observer status
```

The observer route advertises the expected model even when paused (no load). In a controlled dummy-project run, verify the upstream worker really uses the local endpoint with no fallback when paused, reserved or unreachable. Monitor actual worker outbound connections and native cloud usage; ideally constrain the observer worker to loopback with an OS-enforced policy supported by its installation (not the supervisors). Do not treat config strings alone as proof. Observer capture remains off in the default settings; for the controlled failure-path test only, enable it explicitly while the route is paused. Only after the local-only checks are satisfied, enable on approved projects:

```bash
hos-context memory-config --apply --enable
hos-context memory-config --check --enable
npx "claude-mem@$CMEM_VERSION" restart
hos-context observer resume
hos-context observer stats
```

The enabling helper refuses a missing or mismatched gateway model catalog. Verify actual observations and native SessionStart injection, then run the cross-harness/worktree tests in CONTEXT_EVAL.md. For the quality comparison choose `quality` both in host.env and `--profile quality` on all memory-config calls; restart gateway only while idle. Start with balanced (MiniCPM5, ~20 GiB documented host footprint) and compare Qwen4 quality (~43 GiB). No switch to GPU or cloud. A token budget of 32K and output cap 2048 plus batches of four keep the observer small; context injection starts at eight observations across harnesses in the current Git-remote project only. These are starting settings, not measured optimum. Turn off overlapping native auto-clears/work-state; handoff is branch-specific, and retrieval is on demand.

### 3.3 NPU resource policy and cataloging epochs

Observer route: 127.0.0.1:18091/observer/v1/chat/completions; model catalog: /observer/v1/models. Only balanced/quality profile is accepted. Same HOS gateway, memory admission, warm TTL, agent slot and experiment flags; no bypass of FLM, no added model scheduler. The route takes the existing agent-npu slot for a single request; if a managed NPU agent occupies it, returns 503 Retry-After (no load). A currently running observer is not preempted by a newly launched worker; that worker may need to retry after it finishes. An idle open HOS agent still owns its slot, so a busy/idle terminal can postpone observations indefinitely. The existing gateway warm TTL can also temporarily block old headless/direct-worker paths. Use the interactive gateway route, or pause and allow the warm lease to expire before legacy jobs. The guard protects managed requests, not arbitrary clients on the ordinary inference endpoint.

Claude-Mem's own batching/queue performs ongoing asynchronous cataloging; Memex's CPU daemon preserves exact history independently. No HOS epoch scheduler is introduced. Use `hos-context observer pause` before a latency-critical period, `resume` in an approved idle window, or leave enabled for opportunistic capture. Pausing does not cancel an in-flight call. `hos experiment --exclusive` reserves both accelerators; new warm requests now also refuse preempt flags. Measure representative contention before allowing NPU overlap during SceneWeave. A 503 or slow observer may cause upstream retry, pause or dropped observations (upstream queue TTL applies); do not claim durable deferred processing. Check queue depth/drop counts and recover missing facts from Memex/native transcripts. `hos-context observer stats` reports recorded observer requests, 503s, known tokens and latency separately from normal local requests. Absence of metrics is not proof of no cloud calls. For visibility run the native tools in an hc terminal or a status pane, e.g. `watch -n 10 hos-context observer stats`.

## 4. Repository and tool context

Graft: install pinned reviewed binary using upstream release or `go install github.com/h0rn3t/Graft/cmd/graft@<PIN>`. In a disposable worktree preview and apply the native init. Graft can learn local command microskills; initially opt out (`GRAFT_NO_MICROSKILLS=1`) to isolate structural savings. Review generated agent configs, ignore files and hooks. Do not commit generated graph/index. Do not overwrite preexisting provider or policy config. Run `graft check --json` before using a stale graph. Native supervisor registration can use `graft mcp` if init did not wire it; use correct cwd. For HOS V2, after native install and schema review:
```bash
hos-context wire-graft --settings "$HOME/.config/opencode/opencode.json"
# Apply only after a throwaway permission test:
hos-context wire-graft --settings "$HOME/.config/opencode/opencode.json" --apply
```
This adds a local hos-graft MCP server and four exact read/search permission actions to HOS agents; no changes to providers or shell permissions. Verify actual catalog and name normalization on installed V2. Graph lookup is not an OS sandbox, and its query paths may need further project restriction. No broad MCP wildcard or write tools. Reapply after regenerating HOS agents if desired; the role generator replaces the role section. Roll back using timestamped backup. V1-shaped or conflicting MCP config is refused.

RTK OSS: use upstream [Apache-only installation](https://github.com/rtk-ai/rtk/blob/develop/INSTALL.md) and verify binary identity with `rtk gain`. Use native Claude/Codex hooks first; compare failures, exit codes and essential evidence with unfiltered commands. Use the OpenCode native plugin only after validating the actual command rewrite and HOS policy; do not grant unrestricted `rtk *`. Use raw log artifacts when filtering could omit evidence.

Context Mode: [upstream install](https://github.com/mksglu/context-mode/blob/main/docs/install/README.md), Node >=24.15 for V2. Its ELv2 source-available license is not an OSI open-source license; keep it an optional external component. Use native Claude/Codex plugin commands in the manifest and `context-mode doctor`. Confirm complete raw evidence remains retrievable, including failed tool results. Initially keep execution tools off local workers; do not chain RTK and Context Mode on the same command until equivalence and provenance are verified.

Serena: [native client setup](https://github.com/oraios/serena/blob/main/docs/02-usage/030_clients.md). Evaluate its read-only symbolic navigation on Rust and Python when Graft lacks precision; verify clangd/other supported language-server behavior rather than assume HIP/GLSL support. Avoid dual auto-injection. Use the manifest's native setup commands. Only allow individually audited read-only tools in local roles; don't expose editing or unrelated project access.

Open Handoff: [upstream](https://github.com/luan844/open-handoff). Install pinned source if no released package; run native `open-handoff init --all` in a throwaway project, review diffs and Codex hook permissions. Test `status`, `resume`, and stale/diverged branch refusal. OpenCode idle hooks are best effort; explicit resume remains the reliable fallback. Do not copy complete transcripts or introduce a second canonical task tracker. Compare memory-only versus memory + handoff; keep only the extra benefit.

## 5. Native Herdr app mods

See `hos-context plan` for component repositories. Use the installed Herdr app's AGENTS.md and each upstream recipe. Start with Agent Chat and Power Tools Agent Usage. Then add Sessions, Power Tools Git/editor/quick actions, and Redline individually. Use a cloned or separate evaluation layout; never replace the production layout/keybindings. Agenttrail is a later optional read-only experiment.

Review pinned source, network access, permissions/model-selection and Git mutation controls. For Agent Chat use upstream sync recipe (copy reviewed mods/agent-chat to the app mod directory), `herdr-app check <path>` and `herdr-app do tab.new --name "Agent Chat" --mod agent-chat`. Confirm Claude, Codex and HOS OpenCode attach to their existing terminal/session; no separate model or agent. Disable model switch/quick approval if they can bypass HOS or normal approvals. For Power Tools use reviewed [herdr-pkg](https://github.com/manastalukdar/herdr-pkg) or its native copy recipe, only the selected package, not the full layout install. The documented package manager supports installation from its own reviewed checkout; record resolved revision. Agent Usage needs Node and may contain platform-specific integrations; Fedora test required. Compare native session browser vs Memex and Git review mods rather than duplicate panels.

The HOS app integration remains Herdr-core based. No separate daemon/dashboard or frontend is added by HOS. Existing mirror handles unmanaged backgrounds. Never use a mod to restart raw OpenCode outside HOS. If a mod cannot attach a managed session or is unsupported on Fedora, retain the native hc terminal instead and document the failure.

## 6. Rollback

Pause the observer, set upstream observer disabled with `hos-context memory-config --apply`, restart/stop upstream worker through its supported CLI, and set HOS_CONTEXT_OBSERVER=0 then restart HOS gateway during an idle window. Verify it returns 503 on observer endpoint and existing workers still work. Restore prior config from private timestamped backups as appropriate; uninstall each upstream hook/plugin with its native procedure after reviewing changes. Stop Memex daemon with the pinned CLI's supported command. Preserve upstream databases/transcripts unless explicitly deleting them. Restore previous Herdr layout; remove only mods installed for this evaluation. Never remove unrelated hooks or credentials. Record rollback and rerun HOS smoke tests.

See [evaluation protocol](CONTEXT_EVAL.md) and [host handover](CONTEXT_HANDOVER.md).
