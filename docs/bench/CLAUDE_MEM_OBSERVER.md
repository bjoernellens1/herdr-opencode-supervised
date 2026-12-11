# Private Claude-Mem observer fixture

The fixture uses the [Claude-Mem v17.3.5 release](https://github.com/thedotmack/claude-mem/releases/tag/v17.3.5) at `aaf94e1535175a74003f723f398a9cfa79d868dc`. Its Apache-2.0 npm archive contains the native worker, hook entry points, lockfile, LICENSE and NOTICE. The GitHub Messages UI asset is separate. The [fixture lock](claude-mem-observer.lock.json) records the reviewed archive digest, npm integrity, publication key and tested runtimes. Both npm registry signatures verified during review. The tag and commit are unsigned. The npm provenance statement matched the archive digest, and its full Sigstore chain remains unverified.

Run from the HOS checkout in Bash with existing Python 3.12 or newer, Linux Bubblewrap, Bun and Node. The fixture verifies both archive digests and its member inventory before extracting into a private temporary directory. Adjust the executable paths to the installed binaries if needed.

```bash
cmem_fixture_dir=$(mktemp -d)
curl --disable --fail --location --noproxy '*' \
  https://registry.npmjs.org/claude-mem/-/claude-mem-17.3.5.tgz \
  --output "$cmem_fixture_dir/claude-mem-17.3.5.tgz"
python3 -B tests/fixtures/private_claude_mem_observer.py \
  --archive "$cmem_fixture_dir/claude-mem-17.3.5.tgz" \
  --bun "$(command -v bun)" --node "$(command -v node)"
```

The private network namespace exposes only loopback. The fixture uses an empty home and disposable data, mounts the reviewed worker read-only, and launches it with Bun's `--no-install` flag. Native hook entry points receive synthetic events. The HOS gateway runs the real observer HTTP handlers, pause check and agent-slot lock. Its model lifecycle calls are replaced by a scripted loopback HTTP provider. The worker's effective settings are checked with fallback, transcript watching, vector indexing and media capture disabled. In v17.3.5 the first boot migrates a saved media-capture `false` to `true`, so the fixture also pins `CLAUDE_MEM_MEDIA_CAPTURE_ENABLED=false` in the worker environment. [Pinned Claude-Mem settings](https://github.com/thedotmack/claude-mem/blob/v17.3.5/docs/public/configuration.mdx)

The fixture checks three outcomes.

- **O1 evidence.** The native hook produces an observation for the expected project and the native observation API returns the exact `ERROR` and `FIXTURE-R42` evidence with the original synthetic `build.log` path and bytes.
- **Default context isolation.** Alpha's native SessionStart context contains the observation. Beta's context omits it even though the two checkouts have the same folder name.
- **Pause across restart.** After `hos-context observer pause`, the worker restarts over its private database. The actual gateway returns 503 for the next native observation, its prior records stay intact, the agent-slot lease is free, and the scripted provider has received one request total with no Authorization header.

Explicit cross-project MCP query enforcement, Codex and OpenCode hook acceptance, real NPU routing and preemption, and deferred queue retry or drop behavior remain open. Claude-Mem's project naming scopes default context, and its documentation permits broader explicit queries. Synthetic replies verify the integration and source link. Observer accuracy on real logs requires a separate run. [Pinned project naming and explicit query behavior](https://github.com/thedotmack/claude-mem/blob/v17.3.5/docs/public/configuration.mdx#project-names)
