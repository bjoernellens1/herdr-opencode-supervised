# Herdr + OpenCode supervised workers

Claude Code (Opus) plans, delegates and reviews. Local OpenCode workers execute bounded coding tasks. Herdr is the interactive workspace, not the scheduler. First target: Fedora on AMD Ryzen AI Max+ 395 (Strix Halo, 128 GB). This is an initial implementation, not a hardware-validated release.

## Resource contract

GPU inference and GPU experiments must not overlap. The launcher holds cooperative per-user GPU and NPU locks. GPU workers acquire both; strict experiments acquire both; NPU workers acquire only the NPU lock. An explicitly opted-in experiment can hold only the GPU lock, allowing a small NPU worker after contention validation. No automatic cloud fallback. Workers are serialized initially, with an on-demand model process that stops after the job. No resident GPU model between jobs.

## Setup

See [installation](docs/SETUP.md), [supervisor workflow](docs/SUPERVISION.md), [resource policy](docs/RESOURCES.md), and [acceptance tests](docs/VALIDATION.md).

```bash
git clone https://github.com/bjoernellens1/herdr-opencode-supervised.git
cd herdr-opencode-supervised
bash scripts/install.sh
hos doctor
```

Install and configure models using SETUP.md before running workers. Start Claude Code with Opus inside Herdr; the installed local-worker skill delegates through `hos`, not another cloud agent.

```bash
hos worktree /path/to/project task-001
hos worker --backend gpu --role implementer --worktree /path/to/project-hos-task-001 --task /path/to/task.md
hos experiment -- ./run-benchmark.sh
```

Do not launch Gufo or FastFlowLM independently while using this resource contract. Directly launched workloads, other users and detached child processes are not automatically controlled. Never use concurrent NPU inference in latency-critical measurements by default.

## Status

Initial scaffold; GPU/NPU model loading, OpenCode API integration, actual task quality and resource isolation must pass host acceptance tests before production use. No model weights, secrets, or private research data are stored here.
