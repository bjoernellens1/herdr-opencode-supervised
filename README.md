# Herdr + OpenCode supervised workers

Choose Claude Code (Opus) or Codex CLI as supervisor: either plans, delegates and reviews. Local OpenCode workers execute bounded coding tasks. Herdr is the interactive workspace, not the scheduler. First target: Fedora on AMD Ryzen AI Max+ 395 (Strix Halo, 128 GB). Initial implementation; host acceptance tests are required.

## Quick start

```bash
git clone https://github.com/bjoernellens1/herdr-opencode-supervised.git
cd herdr-opencode-supervised
bash scripts/install.sh
hos doctor
```

Follow [setup](docs/SETUP.md) to provision Gufo Qwen4 and optionally FastFlowLM. Start either `claude` (Opus) or `codex` inside Herdr; both have an installed local-worker skill that delegates through `hos`, not another cloud agent. Claude Code is not a prerequisite for Codex. OpenCode 2.x is required for workers; legacy 1.x is not supported.

```bash
hos worktree /path/to/project task-001
hos worker --backend gpu --role implementer --worktree /path/to/project-hos-task-001 --task /path/to/task.md
hos worker --backend npu --role explorer --worktree /path/to/project-hos-task-001 --task /path/to/task.md
hos assign implementer --worktree /path/to/project-hos-task-001 --task /path/to/task.md --name t1   # async, returns at once
hos agents; hos logs t1 --follow; hos steer t1 "also cover empty input"; hos cancel t1
hos models status   # daily models on local NVMe, unused ones archived to the NAS
hos experiment -- ./run-benchmark.sh
hos chat                      # talk to a local model yourself (NPU by default; --backend gpu)
hc run --bg implementer "..."   # Herdr-core agent templates + gateway: see docs/AGENTS.md
systemctl --user enable --now hos-mirror   # every background task gets an hc terminal
```

Everything runs in hc terminals, so the hc app is the one place to watch and talk to all agents; see [supervision](docs/SUPERVISION.md).

## GPU agent autonomy and long-context profiles

See [GPU worker tuning](docs/GPU_PROFILES.md) for role budgets, expanded shell access, opt-in PR reads, 128K–1M context selection and safe Gufo checkpoint storage. Use `hos gpu-profile` to inspect the effective profile. 128K stays the default (validated on real assignments: 512K gave no quality gain on tasks under ~35K working context and had one intermittent stall); 512K is an opt-in long-context profile and 1M is unevaluated. The NPU retains its separate smaller budgets.

## Native shared context pack (opt-in)

See [context setup](docs/CONTEXT.md) and [host validation / handover](docs/CONTEXT_HANDOVER.md).
Memex indexes native transcripts, Claude-Mem distills project observations through an opt-in NPU gateway route,
Graft supplies repository navigation, and RTK / Context Mode reduce tool output. Upstream Herdr mods are used for UI.
No duplicate memory database, agent scheduler or UI is introduced.

```bash
hos-context doctor
hos-context plan
hos-context memory-config   # preview, observer disabled
hos-context observer status
hos-context observer stats
```

[Paired evaluation protocol](docs/CONTEXT_EVAL.md) measures actual accepted tasks and cloud token counts, not inferred savings.

## Resource policy

GPU inference and GPU experiments must not overlap. The launcher holds cooperative per-user locks: a GPU worker holds only the GPU lock, an NPU worker only the NPU lock, so one worker per accelerator runs side by side and `--backend auto` prefers the NPU for light roles. `hos experiment` reserves only the GPU (`--exclusive` also the NPU), so NPU workers stay available during experiments. A unified-memory floor guards every model start, and `hos status` shows what runs per accelerator; `hos validate` re-checks GPU/NPU contention on demand. See [resources](docs/RESOURCES.md). Workers run a local model, so they get broad read access and CPU tooling (python, pytest, ruff, cargo, make, read-only kubectl) while commits, pushes, network, installs, systemd/containers and accelerators stay denied; see [permissions](docs/PERMISSIONS.md). No intentional automatic cloud fallback: OpenCode is explicitly pinned to a local provider, and its policy denies other providers.

Each worker starts and stops its model process on demand. No model is intentionally kept resident between jobs. Experiments drain existing managed jobs and block new GPU workers until exit. A process stopped with SIGSTOP would retain memory and is not sufficient.

| Role | GPU | NPU |
| --- | --- | --- |
| implementer | yes | no |
| tester | yes | no |
| reviewer | yes | no |
| explorer | yes | yes |
| triage | yes | yes |
| documenter | yes | yes |
| light-editor | yes | yes |

- [Worker permissions](docs/PERMISSIONS.md)
- [Async assignments, steering, cancel](docs/ASSIGNMENTS.md)
- [Installation](docs/SETUP.md)
- [Supervisor and Herdr workflow](docs/SUPERVISION.md)
- [Codex setup](docs/CODEX.md)
- [Resource policy, idle unloading, experiment modes](docs/RESOURCES.md)
- [Acceptance tests and measurement protocol](docs/VALIDATION.md)
- [Measured tuning: context, NPU models, GPU+NPU overlap](docs/TUNING.md)

Do not launch Gufo or FastFlowLM independently while using this resource contract. Directly launched workloads, other users and detached child processes are not automatically controlled. Never use concurrent NPU inference in latency-critical measurements by default. Worktrees are change isolation, not a security sandbox.

No model weights, secrets, or private research data are stored here.
