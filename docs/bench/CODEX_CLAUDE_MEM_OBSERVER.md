# Native Codex Claude-Mem observer fixture

This fixture verifies the native `UserPromptSubmit`, `PostToolUse` and `Stop` hooks from Codex CLI 0.177.3 to Claude-Mem v17.3.5. It loads those three hooks from the reviewed npm archive into the disposable namespace’s managed Codex hook file. A scripted Responses provider asks Codex to read a synthetic build log through its own shell tool. The native Codex process sends the hook inputs. [Pinned Claude-Mem hooks](https://github.com/thedotmack/claude-mem/blob/v17.3.5/plugin/hooks/codex-hooks.json)

Reuse the [reviewed Claude-Mem archive](CLAUDE_MEM_OBSERVER.md) and run from the HOS checkout in Bash.

```bash
python3 -B tests/fixtures/private_codex_claude_mem_observer.py \
  --archive "$cmem_fixture_dir/claude-mem-17.3.5.tgz" \
  --bun "$(command -v bun)" --node "$(command -v node)" --codex "$(command -v codex)"
```

The fixture checks one native shell read, two scripted Codex requests and two HTTP 200 responses from the HOS observer gateway. The observation links to the original Codex thread, project, checkout and native tool-use row and contains the exact synthetic marker and source path. The second observer request produces a separate persisted session summary linked to the same Codex thread and project. Both scripted providers verify the absence of an Authorization header, and the private observer slot must be free after completion.

The sandbox starts with empty client and observer data, exposes only loopback, and has no accelerator nodes. A reserved hardware window is still needed for physical NPU preemption and observer accuracy on real logs.
