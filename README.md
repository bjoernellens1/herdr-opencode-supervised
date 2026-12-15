# HOS · Herdr-supervised local workers

Use Claude Code or Codex CLI to supervise scoped local Pi workers in Herdr.
HOS manages accelerator admission, worktree scope, sessions, and reports.

## Quick start

```bash
git clone https://github.com/bjoernellens1/herdr-opencode-supervised.git
cd herdr-opencode-supervised
bash scripts/install.sh
hos doctor
```

Follow [setup](docs/SETUP.md) to provision Pi, Gufo Qwen4, and optionally
FastFlowLM. Start `supervisor-claude` or `supervisor-codex` inside Herdr.
Their local-worker skill uses the managed spawn interface for managed projects
and `hos assign` for standalone work.

```bash
hos worktree /path/to/project task-001
hos assign implementer --harness pi --backend gpu --worktree /path/to/project-hos-task-001 \
  --pi-writable-file src/example.py --task /path/to/task.md --name t1
hos agents
hos logs t1 --follow
hos steer t1 "also cover empty input"
hos cancel t1
hos models status   # daily models on local NVMe, unused ones archived to the NAS
hos experiment -- ./run-benchmark.sh
hos chat            # native Pi chat on the GPU under Pi-only policy
```

Everything runs in hc terminals, so the hc app is the one place to watch and talk to all agents; see [supervision](docs/SUPERVISION.md).

## GPU agent autonomy and long-context profiles

Use `hos gpu-profile` to inspect the effective context and role budgets.
128K is the standard GPU context. See [the plan](PLAN.md) for the status
of alternate profiles.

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

Accelerator leases coordinate inference, experiments, and memory admission.
`hos status` shows the current owners. `--backend auto` prefers the NPU for
eligible light roles. See [resources](docs/RESOURCES.md) for reservation and
sharing rules. Pi receives a restricted checkout, a scoped toolset, and a
pinned local model. See [setup](docs/SETUP.md) for the current Pi permissions.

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
