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

Install at least one supervisor: Claude Code from https://code.claude.com/docs/en/setup (select Opus), or Codex CLI from https://github.com/openai/codex (select a capable model available to your account). Authenticate normally; no cloud credentials belong in the worker config. See CODEX.md.

Install OpenCode **2.x**, not V1, from https://opencode.ai/docs/ (`npm install -g @opencode/cli` or the official V2 installer). Back up existing V1 settings first; V1 and V2 share config paths and the command name. See https://opencode.ai/docs/migrate-v1. Verify `opencode --version` reports 2.x and `opencode run --help` shows --standalone, --model, --agent and --format. If your V2 binary is opencode2, pass `--opencode opencode2` to hos worker (or adjust your local PATH). Herdr supports V2 in recent versions. Install Herdr from https://herdr.dev/ and inspect version/help.

```bash
bash scripts/install.sh
export PATH="$HOME/.local/bin:$PATH"
mkdir -p ~/.config/opencode
# For Claude Code, after initial setup: herdr integration install claude
# For Codex, after initial setup: herdr integration install codex
herdr integration install opencode
hos doctor
```

The installer does not overwrite existing OpenCode settings or Claude/Codex skills. If a config already exists, merge the providers, policies and agents from config/opencode.json manually and review conflicting project/managed settings. The provider allowlist intentionally limits OpenCode to these two local providers; use the selected cloud supervisor separately. Do not mix V1 keys with V2. Existing plugins/MCP servers may have their own network behavior. For trusted projects only, verify the effective config and disable unwanted plugins before running.

## 3. Gufo model provisioning

```bash
mkdir -p ~/.local/share/hos/models
podman pull ghcr.io/gufo-org/toolboxes/gufo-runtime:0.41.0
```

Download the two UD-Q4_K_XL shards from https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF into the model directory. Download Qwen4-35B-A3B-DFlash2-Q4_K_M.gguf from https://huggingface.co/gufo-org/Qwen4-35B-A3B-DFlash2-GGUF for the optional drafter. Keep shard filenames intact. The official alternative is `gufo model install qwen4-35b-a3b-q4` inside a persistent Gufo environment, then copy the printed files into the dedicated directory. Approx 37 GB disk for model, projector and drafter; text-only does not need the projector. Record model revisions and hashes for reproducibility.

Edit ~/.config/hos/host.env: set GUFO_MODEL_REL to the actual first shard relative to GUFO_MODEL_DIR; GUFO_DRAFT_REL to the actual drafter. MTP is the default baseline. After acceptance, set GUFO_SPECULATIVE=dflash2 and repeat. Do not mount arbitrary project folders as the model directory; :Z relabels the dedicated directory. The container uses only GPU devices, one session, 128K context, loopback port 18080. No autostart.

For the optional Q8/MTP profile at 262,144 tokens and one slot, set
`GUFO_MMPROJ_REL` to the provisioned `mmproj-BF16.gguf` path relative to
`GUFO_MODEL_DIR`. With that path configured and `HOS_GPU_VISION` omitted,
HOS enables the projector and budgets its memory. Set `HOS_GPU_VISION=0`
to force text only or `HOS_GPU_VISION=1` to enable vision explicitly on
Q8. Other profiles and Q8 without a provisioned path default to text.
Keep the projector separate from the model shards so Gufo cannot
auto-discover it in text mode. OpenCode advertises image input after the
running Gufo model reports its vision capability. [Gufo 0.41.0 server readiness](https://gufo.blog/docs/0.41.0/server)

## 4. FastFlowLM (NPU)

Use the portable Linux build from https://github.com/ROCm/FastFlowLM/releases (`fastflowlm_<ver>_linux.tar.gz`, tested with 1.0.15 on Fedora 44, kernel 7.2, in-tree amdxdna 0.10, NPU firmware 1.1.2.65). It bundles its own XRT runtime, so it needs no root and does not touch a system XRT:

```bash
v=1.0.15; d=$HOME/.local/lib/fastflowlm-$v
mkdir -p "$d" && tar -xzf fastflowlm_${v}_linux.tar.gz -C "$d"
ln -sfn "$d/flm" ~/.local/bin/flm
flm pull qwen3.5:4b            # light (default) profile
flm pull minicpm5:15b-a2.5b    # optional profiles: balanced, fast, quality
flm pull inkling-2-dflash2:mini
flm pull qwen4:35b-a3b         # ~42 GiB
```

FLM needs a large locked-memory limit. `flm validate` in an ordinary shell may report "Memlock limit is too low (8MB)"; a limits.d entry (e.g. `<user> - memlock 33554432`) applies to new login sessions, and hos-npu.service sets `LimitMEMLOCK=infinity` because systemd user units otherwise get 8 MiB and FLM fails with `mmap ... Resource temporarily unavailable`. Check with `systemd-run --user --pipe -p LimitMEMLOCK=infinity flm validate`. Set FLM_BIN to the absolute path in host.env. `xrt-smi` is not part of the portable build; FLM sets the power mode itself (`--pmode`, default performance). Test alone first, and check `journalctl -k | grep amdxdna` for timeouts. Other NPU users on the host (containers using the NPU directly) are not covered by the hos lease.

## 5. Acceptance

Follow [VALIDATION.md](VALIDATION.md) for the path you changed. Services are never enabled at login. Start workers only through hos. To inspect logs use journalctl --user -u hos-gpu.service or hos-npu.service. For upgrades, use the installer at an idle maintenance boundary, review config diffs, and smoke-test the affected installed behavior. To remove managed inference: stop both user units, delete only the installed HOS unit files and launcher files, daemon-reload; preserve logs/models unless explicitly deleting them. Remove the HOS config entries and supervisor skills manually to avoid erasing unrelated settings.

References: [Gufo 0.41 install](https://gufo.blog/docs/0.41.0/install), [Gufo Qwen4](https://gufo.blog/docs/0.41.0/models/qwen4-35b-a3b), [Gufo CLI](https://gufo.blog/docs/0.41.0/cli), [OpenCode custom models](https://opencode.ai/docs/models/), [Herdr integrations](https://github.com/herdrdev/herdr), [FastFlowLM](https://github.com/ROCm/FastFlowLM).

## Updating an installed runtime safely

`scripts/hos-install` replaces ad-hoc activation helpers:

```bash
scripts/hos-install backup                       # snapshot with manifest + sha256
scripts/hos-install activate --expect <sha> [--config staged-opencode.json] [--ci-run RUN_ID]
scripts/hos-install rollback [--backup DIR]      # latest snapshot if omitted
```

It refuses to run while any HOS agent or accelerator lease is active, runs the
offline test suite by default, preserves `host.env`, and replaces
`opencode.json` only when `--config` is given. Backup and activation use the
same package inventory from the selected commit. Activation checks the revision
and tracked files again after validation. If passing CI already exists, pass
`--ci-run` with the numeric ID of a successful canonical **Offline checks**
main-push run for the exact release commit. The installer uses `gh` to verify
the run and its `checks` job. PR and manual runs, mismatched revisions, and
unavailable evidence fall back to the local suite. Both routes run the idle,
inventory, rollback and health checks. Release staging and activation
tests use a private scratch directory on the HOS runtime filesystem when its
parent is an owned, private `XDG_RUNTIME_DIR` or the default `/run/user/<uid>`.
When that directory is unavailable, the installer uses the standard `mktemp`
location, which honors `TMPDIR`. Activation installs new templates and skills
and preserves existing customizations. For Pi-only hosts it retires the installed
OpenCode wrapper and worker templates that exactly match the stock copies.
Rollback restores files, removes
files that did not exist before, and verifies checksums. Backups live in
`~/.local/state/hos/repair-backups/` (mode 700) and are never committed.

## Opt-in Pi headless qualification

The headless candidate takes an absolute npm prefix containing the pinned
Pi 1.10.0 package and its lockfile. Select it explicitly on a disposable,
revision-pinned linked worktree during qualification.

```bash
hos assign implementer --backend gpu --harness pi \
  --pi-package /absolute/path/to/pinned/pi-installation \
  --worktree /absolute/path/to/linked-worktree --task /absolute/path/to/task.txt \
  --pi-writable-file src/example.py --name pi-qualification
```

The worktree is read-only by default. Each `--pi-writable-file` permits
writes to one existing named file. Review, exploration, and triage remain
read-only. `hos steer` resolves the assignment's owned native Pi session
before stopping or resuming it. The candidate runs with a private home,
restricted tools, and one local model route. Existing OpenCode assignments
continue through their original harness. Production qualification is tracked
in [PLAN.md](../PLAN.md#native-pi).

Pi implementers and testers can run `python3 -m pytest` or `pytest` when
pytest is installed for the host's `/usr/bin/python3`. HOS exposes pytest and
its allowlisted runtime dependencies from that interpreter's user site as
read-only imports. The sandbox disables pytest's workspace cache and automatic
plugin loading when it provides user-site pytest.

For project-specific dependencies, pass `--pi-python-package IMPORT` for each
operator-approved top-level package directory in that interpreter's user site.
This option is available to Pi implementers and testers on `hos worker` and
`hos assign`. Declare required dependency packages individually. The sandbox
mounts those directories and any matching `<package>.libs` directories read-only,
checks imports before inference, and preserves the selection on `hos steer`.
Workers keep their private home and use the system interpreter.

Explicit standalone Pi also supports the pinned Q8/MTP profile at 256K and
one slot. Select the [Q8 text profile](GPU_PROFILES.md#q8-candidate)
with `HOS_GPU_VISION=0`, and pass `--harness pi` on the job. The worker verifies
the running Gufo model, speculation mode, context, slots and vision setting
before starting Pi. Sharing and managed Pi Chat use Q4/MTP at 128K. A Q8
assignment needs the Q8 profile again when it resumes.

### PNG attachments on standalone Q8

Use the Q8/MTP 256K one-slot profile with `HOS_GPU_VISION=1` and the
provisioned `GUFO_MMPROJ_REL` BF16 projector. Attach screenshots explicitly
with `--harness pi --pi-image` on a new `hos worker` or `hos assign`.

```bash
hos assign explorer --backend gpu --harness pi \
  --worktree /absolute/path/to/linked-worktree --task /absolute/path/to/task.txt \
  --pi-image screenshots/dashboard.png --pi-image screenshots/latency.png \
  --name inspect-screenshots
```

Attach up to three PNGs from paths the role may read in the linked
worktree. The limit is 2 MiB combined and 4,096 pixels on either side of
each image. Pi saves the initial images in its private session. A text
follow-up via `hos steer` uses that session and the same Q8 vision
profile. The images already approved for the session are the only ones
the relay permits in its history.

### Operator policy for new GPU workers

Set the following in `~/.config/hos/host.env` to select Pi by default for
eligible new `hos worker` and `hos assign` calls.

```bash
HOS_GPU_WORKER_HARNESS=pi
HOS_PI_PACKAGE=/absolute/path/to/pinned/pi-installation
```

Omit `--backend` or use `--backend gpu` with Q4/MTP, 128K, one slot and text input.
Explorers, reviewers and triage workers can use the policy as read-only jobs.
Writers must name the approved existing files with `--pi-writable-file`.
The policy covers new standalone jobs and explicit `--share` jobs on an
already-running, gateway-owned instance of that exact Q4 profile. HOS checks
ownership without starting a GPU server. OpenCode remains the default for
shared jobs when the owner cannot be verified, including cold and externally
owned lanes, and for sharing requested only via `HOS_SHARE`. Automatic backend
routing, NPU work and OpenCode-specific options continue to select OpenCode.
Pi-only options still require a Pi route, including the named writable-file
scope. See the [matched Q4/MTP evidence](bench/PI_OPENCODE.md).

Explicit `--harness pi` also uses `HOS_PI_PACKAGE` if `--pi-package` is omitted.
Use `--harness opencode` to override the policy for one job. Restore the
operator setting to `opencode` to switch new jobs back. Assignments retain
their original harness and package on resume. The installer preserves
`host.env`, so a runtime rollback and a policy change are separate steps.

### Pi-only HOS routing

Set `HOS_WORKER_HARNESS_POLICY=pi-only` and `HOS_PI_PACKAGE` to the canonical
absolute path to the pinned Pi 1.10.0 installation. Restart `hos-gateway.service`
when both accelerator lanes and all local assignments are idle. Set the policy
back to `mixed` and restart the gateway to restore mixed routing.

- `hos assign` and `hos worker` use Pi for GPU, NPU and automatic routing. For
  writes, declare each existing path with `--pi-writable-file`. Pi implementers,
  testers, documenters and light editors require that scope at launch.
  Use `--pi-read-only` for a deliberately read-only assignment in these roles.
  A filesystem permission denial from Pi's edit or write tool stops that turn
  with a `BLOCKED` report.
  Shared admission requires `--share` and a compatible gateway-owned GPU invocation.
- On the 32K NPU profile, assign a bounded set of source excerpts and give the
  worker the relevant paths. Use the GPU for repo-wide reading. If FastFlowLM
  rejects an oversized prompt, `hos logs` and the assignment record show
  `context_exhausted` with the requested and allowed token counts.
- `hos chat` and the `local-chat` Herdr template open a tool-free Pi conversation
  on the active supported GPU profile. In a terminal, Pi opens its full-screen
  editor. Pi uses the system `fd` or `fdfind` for file lookup. For a user-only
  installation, put a trusted executable at `$HOS_PI_PACKAGE/bin/fd` to make it
  available inside the offline sandbox. Legacy auto-closing worker templates such
  as `hc run implementer <task>` are OpenCode entry points. Launch standalone
  work from the supervisor with `hos assign --harness pi` and explicit scope,
  or use an approved managed Pi spawn.
  Managed Agent Chat keeps its separate project-owner approval and exact Send
  and Stop controls.

  ```bash
  hos assign implementer --backend gpu --harness pi --worktree "$worktree" \
    --pi-writable-file src/example.py --task-text 'Update the named file and report the check.'
  ```

  HOS supplies the verified Git HEAD of the projected checkout to Pi. Its shell
  starts at `/work`. Use individual calls to `git rev-parse HEAD` and
  `git status --short` to check the revision and worktree state.
- The local Pi supervisor requires the qualified Q8/MTP 256K one-slot text
  profile. It reports ready only after the actual Pi session and tool bridge are
  live. Automatic failover has no eligible local supervisor on a Q4-only host.
- Existing OpenCode records still support logs, results and cancellation. The
  strict policy blocks relaunching headless OpenCode sessions. Codex and Claude
  keep their existing cloud supervisor roles.

In the physical qualification fixture, one privately owned Q4/MTP
invocation ran the candidate driver under the real HOS experiment,
agent, and worktree locks. Pi changed the one approved file and recovered
an exact conversation marker on a second turn in the same native Pi UUID.
The candidate invocation and leases released. This check exercised the
scoped driver without changing the active Herdr workspace.

The numbered-read extension corrected the E1 citation failure in a
separate 33.65-second Q4 replay of the frozen task. The response located the
required record persistence, Herdr launch, lease acquisition, and terminal
outcome anchors. The original 24-trial scores remain in the
[matched Pi report](bench/PI_OPENCODE.md).

## Opt-in Pi Agent Chat

Inside an approved, labeled managed Herdr terminal, select the Pi
candidate with the existing managed Chat entry point.

```bash
hos agent --managed-chat --harness pi --backend gpu --role light-editor \
  --pi-package /absolute/path/to/pinned/pi-installation /absolute/path/to/worktree
```

The candidate uses one 128K Q4/MTP slot. It accepts text and mounts the
checkout read-only with tools disabled. Send and Stop use the existing
project and execution approvals. A separately approved Send after Stop
resumes the same Pi session. The private CPU qualification uses a
scripted provider with the real GPU gateway and Herdr lifecycle.

```bash
python3 -B tests/fixtures/private_hos_managed_chat.py \
  --hc /absolute/path/to/hc --pi-package /absolute/path/to/pinned/pi-installation
```
