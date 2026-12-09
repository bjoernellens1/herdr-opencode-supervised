# Fedora / Strix Halo setup

Target Fedora, Ryzen AI Max+ 395 / gfx1151. Preserve existing ROCm and XRT. Gufo is pinned to 0.41.0; OpenCode configuration targets V2 (not V1). FastFlowLM small worker is optional. Commands here are host setup, not evidence that the hardware has been validated.

## 1. Inspect before installation

```bash
cat /etc/os-release
uname -r
free -h
df -h "$HOME"
ls -l /dev/kfd /dev/dri/renderD* /dev/accel/accel*
id
getenforce
rocminfo | grep gfx1151
xrt-smi examine
sudo dnf install podman git python3 curl jq util-linux
podman info --format '{{.Host.OCIRuntime.Name}}'
```

Rootless Podman requires crun for keep-groups. Check device access, shared-memory configuration and memlock. Do not change kernel args, firmware, ROCm or SELinux globally just to install this repo. Gufo's troubleshooting guide covers SELinux device access; use narrowly scoped policy changes only after diagnosis.

## 2. Install upstream tools

Install Claude Code from https://code.claude.com/docs/en/setup and sign in using your normal supported account. Select Opus in Claude Code; no Anthropic credentials belong in the worker config.

Install OpenCode V2 from https://opencode.ai/docs/ and verify `opencode run --help` shows --standalone, --model, --agent and --format. If your V2 binary is opencode2, pass `--opencode opencode2` to hos worker (or adjust your local PATH). Herdr supports V2 in recent versions. Install Herdr from https://herdr.dev/ and inspect version/help.

```bash
bash scripts/install.sh
export PATH="$HOME/.local/bin:$PATH"
mkdir -p ~/.config/opencode ~/.claude
herdr integration install claude
herdr integration install opencode
hos doctor
```

The installer does not overwrite existing OpenCode settings or Claude skills. If a config already exists, merge the providers, policies and agents from config/opencode.json manually and review conflicting project/managed settings. The provider allowlist intentionally limits OpenCode to these two local providers; use Claude Code separately. Do not mix V1 keys with V2. Existing plugins/MCP servers may have their own network behavior. For trusted projects only, verify the effective config and disable unwanted plugins before running.

## 3. Gufo model provisioning

```bash
mkdir -p ~/.local/share/hos/models
podman pull ghcr.io/gufo-org/toolboxes/gufo-runtime:0.41.0
```

Download the two UD-Q4_K_XL shards from https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF into the model directory. Download Qwen4-35B-A3B-DFlash2-Q4_K_M.gguf from https://huggingface.co/gufo-org/Qwen4-35B-A3B-DFlash2-GGUF for the optional drafter. Keep shard filenames intact. The official alternative is `gufo model install qwen4-35b-a3b-q4` inside a persistent Gufo environment, then copy the printed files into the dedicated directory. Approx 37 GB disk for model, projector and drafter; text-only does not need the projector. Record model revisions and hashes for reproducibility.

Edit ~/.config/hos/host.env: set GUFO_MODEL_REL to the actual first shard relative to GUFO_MODEL_DIR; GUFO_DRAFT_REL to the actual drafter. MTP is the default baseline. After acceptance, set GUFO_SPECULATIVE=dflash2 and repeat. Do not mount arbitrary project folders as the model directory; :Z relabels the dedicated directory. The container uses only GPU devices, one session, 32K context, loopback port 18080. No autostart.

## 4. Optional FastFlowLM

Use https://github.com/ROCm/FastFlowLM/releases and official Linux instructions. Confirm the release is compatible with your existing Fedora kernel/XRT; don't replace a working XRT stack blindly. If no compatible Linux build exists, leave NPU disabled. Verify `flm --version`, `flm list`, `flm serve --help`. Pull `flm pull qwen3.5:4b`. If needed set FLM_BIN to its absolute path in host.env. The service uses a fixed 4B model, 8K context and loopback port 18081. Test alone first. Large Qwen4 NPU is supported by recent FLM releases, but is deliberately not the concurrent experiment worker.

## 5. Acceptance

Follow VALIDATION.md. Services are never enabled at login. Start workers only through hos. To inspect logs use journalctl --user -u hos-gpu.service or hos-npu.service. For upgrades stop all jobs/experiments, install updated files, review config diffs, and repeat validation. To remove managed inference: stop both user units, delete only the installed HOS unit files and launcher files, daemon-reload; preserve logs/models unless explicitly deleting them. Remove the HOS config entries and skill manually to avoid erasing unrelated settings.

References: [Gufo 0.41 install](https://gufo.blog/docs/0.41.0/install), [Gufo Qwen4](https://gufo.blog/docs/0.41.0/models/qwen4-35b-a3b), [Gufo CLI](https://gufo.blog/docs/0.41.0/cli), [OpenCode custom models](https://opencode.ai/docs/models/), [Herdr integrations](https://github.com/herdrdev/herdr), [FastFlowLM](https://github.com/ROCm/FastFlowLM).
