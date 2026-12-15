#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
[[ "$(id -u)" != 0 ]] || { echo "Run as your normal user, not root." >&2; exit 1; }
umask 077
lib="$HOME/.local/lib/herdr-opencode-supervised"
strict_plugin=hos-strict-scoped-gpu
oc="$HOME/.config/opencode"
skill="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/local-worker"
codex_skill="$HOME/.agents/skills/local-worker"
mkdir -p "$lib" "$HOME/.local/bin" "$HOME/.config/hos" "$HOME/.config/systemd/user" "$oc" "$skill" "$codex_skill"
[[ ! -L "$lib/$strict_plugin" ]] || { echo "HOS strict plugin directory cannot be a symbolic link." >&2; exit 1; }
[[ -d "$lib/$strict_plugin" ]] || install -d -m 700 "$lib/$strict_plugin"
install -m 600 "opencode-plugins/$strict_plugin/index.js" "$lib/$strict_plugin/index.js"
install -m 600 pi-extensions/hos-numbered-read.mjs pi-extensions/hos-supervisor.mjs "$lib/"
install -m 755 scripts/hos scripts/hos-supervisor scripts/hos-activate scripts/hos-quota-hook \
  scripts/gpu-server scripts/npu-server scripts/hos-mirror scripts/hos-dash scripts/hos-gateway scripts/hos-mcp \
  scripts/hos-acp scripts/hos-transcript-follow scripts/hos-context scripts/hos-context-eval \
  scripts/hos-cloud-resume scripts/hos-cloud-session-hook scripts/hos-handover-capture scripts/hos-plan-attribution \
  scripts/hos-managed-chat scripts/hos-managed-chat-sandbox scripts/hos-managed-acp scripts/hos-managed-acp-parent.py scripts/hos-pi-acp \
  scripts/hos-pi-supervisor scripts/hos-pi-supervisor-bridge scripts/hos-native-report scripts/hos-remote-scope \
  scripts/hos_pi_worker.py scripts/hos_gpu_activity.py scripts/hos_xdna_activity.py scripts/hos_overlap_measure.py \
  scripts/hos_rocp_session.py scripts/hos_rocp_unit.py scripts/hos_rocp_activity.py \
  scripts/hos_rocp_lifecycle.py scripts/hos_rocp_clock.py docs/bench/gufo-profiler-clock.py "$lib/"
ln -sfn "$lib/hos" "$HOME/.local/bin/hos"
ln -sfn "$lib/hos-activate" "$HOME/.local/bin/hos-activate"
for name in hos-quota-hook hos-cloud-resume hos-managed-chat; do
  entry="$HOME/.local/bin/$name"
  if [[ ! -e "$entry" && ! -L "$entry" ]]; then
    ln -sT "$lib/$name" "$entry"
  fi
done
install -d -m 700 "$lib/context"
install -m 600 context/extensions.json context/claude-mem.json "$lib/context/"
install -m 600 context/extensions.json "$lib/context/release-extensions.json"
install -m 600 config/opencode.json "$lib/context/managed-chat-opencode.json"
ln -sfn "$lib/hos-context" "$HOME/.local/bin/hos-context"
ln -sfn "$lib/hos-context-eval" "$HOME/.local/bin/hos-context-eval"
# Backend-aware OpenCode wrapper (routes `opencode --backend <gpu|npu>` through
# hos agent). An existing ~/.local/bin/opencode is preserved; compare it with
# scripts/opencode-wrapper.sh if this is not the HOS wrapper.
policy=$(
  host_env="${HOS_HOST_ENV:-$HOME/.config/hos/host.env}"
  [[ ! -f "$host_env" ]] || source "$host_env" >/dev/null
  printf '%s' "${HOS_WORKER_HARNESS_POLICY:-mixed}"
)
if [[ "$policy" != pi-only ]]; then
  if [[ -e "$HOME/.local/bin/opencode" || -L "$HOME/.local/bin/opencode" ]]; then
    echo "Existing ~/.local/bin/opencode preserved; review scripts/opencode-wrapper.sh if this is not the HOS wrapper."
  else
    install -m 755 scripts/opencode-wrapper.sh "$HOME/.local/bin/opencode"
  fi
fi
# Shared context instructions are inert until invoked; never overwrite existing skills.
for dest in "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/shared-context" "$HOME/.agents/skills/shared-context"; do
  mkdir -p "$dest"
  [[ -e "$dest/SKILL.md" ]] || install -m 600 context/skills/shared-context/SKILL.md "$dest/SKILL.md"
done
# Herdr-core agent templates (hc run <role> "<task>"); existing files are preserved.
hc_templates="$HOME/.config/herdr-core/templates"
mkdir -p "$hc_templates"
for t in herdr/templates/*.md; do
  if [[ "$policy" == pi-only ]] && grep -Eq '^command: hos agent --role [a-z-]+ --backend (gpu|npu|auto) --exit-after-idle [1-9][0-9]*$' "$t"; then
    continue
  fi
  dest="$hc_templates/$(basename "$t")"
  [[ -e "$dest" || -L "$dest" ]] || install -m 644 "$t" "$dest"
done
# Don't overwrite host settings, existing OpenCode config, or Claude skill.
[[ -e "$HOME/.config/hos/host.env" ]] || install -m 600 config/host.env.example "$HOME/.config/hos/host.env"
for unit in systemd/*.service systemd/*.timer; do install -m 644 "$unit" "$HOME/.config/systemd/user/"; done
if [[ ! -e "$oc/opencode.json" && ! -e "$oc/opencode.jsonc" ]]; then
  install -m 600 config/opencode.json "$oc/opencode.json"
else
  echo "Existing OpenCode config preserved. Review/merge config/opencode.json (including policies and roles) before running."
fi
# Isolated HOS OpenCode config: the wrapper and `hos agent` read
# $XDG_CONFIG_HOME/opencode/opencode.json with XDG_CONFIG_HOME=~/.config/hos/opencode-v2.
hos_oc="$HOME/.config/hos/opencode-v2/opencode"
mkdir -p "$hos_oc"
if [[ ! -e "$hos_oc/opencode.json" ]]; then
  install -m 600 config/opencode.json "$hos_oc/opencode.json"
else
  echo "Existing HOS OpenCode config preserved. Review/merge config/opencode.json (including policies and roles) before running."
fi
if [[ ! -e "$skill/SKILL.md" ]]; then
  install -m 600 claude/skills/local-worker/SKILL.md "$skill/SKILL.md"
else
  echo "Existing local-worker skill preserved; compare with repository version."
fi
if [[ ! -e "$codex_skill/SKILL.md" ]]; then
  install -m 600 codex/skills/local-worker/SKILL.md "$codex_skill/SKILL.md"
else
  echo "Existing Codex local-worker skill preserved; compare with repository version."
fi
systemctl --user daemon-reload
echo "Installed files only; no services enabled or models downloaded."
echo 'Ensure ~/.local/bin is on PATH; run hos doctor and read docs/SETUP.md.'
