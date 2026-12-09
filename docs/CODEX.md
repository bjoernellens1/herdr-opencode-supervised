# Codex as an alternative supervisor

Codex CLI can replace Claude Code entirely. The workers remain OpenCode 2.x, Gufo Qwen4 and optional FastFlowLM. No separate orchestration backend or cloud API wrapper is needed.

## Install

Install Codex from https://github.com/openai/codex (for npm: npm install -g @openai/codex). Run codex and authenticate using your supported account. Select a capable supervisor model available to you; no model ID is hardcoded. Install HOS normally:

```bash
bash scripts/install.sh
hos doctor
# After Codex initial setup (config directory must exist):
herdr integration install codex
herdr integration install opencode
```

The installer places the Codex skill at ~/.agents/skills/local-worker/SKILL.md without overwriting an existing skill. Merge codex/AGENTS.md into your global Codex AGENTS.md (normally ~/.codex/AGENTS.md; respect CODEX_HOME) or project AGENTS.md. Do not replace existing instructions. Start codex from the target project in a Herdr pane. Use $local-worker explicitly or ask Codex to follow the delegation policy. Restart Codex if the new skill is not discovered.

## Example steering prompt

> Act as supervisor. Use $local-worker for bounded coding, exploration and testing. Reserve your reasoning for planning and acceptance. Use GPU workers only outside experiment leases; NPU workers (eligible small-worker roles) may keep running during an experiment unless it uses --exclusive. Verify each diff and test independently. Do not silently fall back to another cloud agent.

The actual delegation interface is the same `hos worktree` and `hos worker` commands documented in SUPERVISION.md. The supervisor can run deterministic shell commands directly instead of consuming worker inference for trivial tasks.

## Sandbox and approval

Codex's default sandbox may block sibling worktree creation, loopback HTTP, user systemd, Podman or accelerator device access. Keep the normal sandbox and approval policy. Approve only specific trusted hos invocations when host permissions are required; do not set dangerous global bypass flags. If policy prevents approval, run the prepared command manually in a trusted Herdr shell and return the bounded report to Codex, or report BLOCKED. Worktrees are not a security sandbox, and host-approved local workers must only run against trusted projects. Do not use blanket approval of arbitrary shell commands. HOS is for local CLI execution, not a remote Codex cloud environment.

## Switch supervisors

Start either claude or codex. Both read the same role configuration and share resource leases. If switching in the middle of a project, pass only task files, worktree paths, diffs and verified status. Do not give both supervisors write ownership of the same worktree. Full conversation state is not transferred. Herdr's native integration supports supervisor session restoration; don't resume raw OpenCode workers outside hos.

## Verification

Run the supervisor parity checks in VALIDATION.md. This integration is a skill and instruction policy over the existing local CLI, not an end-to-end validated Codex runtime or a guarantee of paid-token savings. Measure each supervisor separately.

References: https://github.com/openai/codex , https://learn.chatgpt.com/docs/build-skills , https://herdr.ink/docs/integrations , https://opencode.ai/docs/cli/commands/ .
