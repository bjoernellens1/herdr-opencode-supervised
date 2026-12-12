# Authenticated Claude handback preflight

The opt-in fixture creates a private Git checkout and HOS controller. It
runs one seed turn and one approved resume using the pinned Claude Code
2.1.345 client and Sonnet 4.6. It verifies the original transcript inode and
prefix, the three scoped MCP operations and one durable exact report
acknowledgment at generation 3. Controller quota and local takeover events
are synthetic.

The first-party Claude provider refused the seed during the December 12
attempt. The native client returned an error with a quota or rate-limit
hint. No live resume or durable acknowledgment was observed.

Run after the approved account can serve a turn. In the first command the
fixture checks its private runtime with the network disabled and no
credentials mounted. In the second it mounts only the selected OAuth file
read-only and uses a fresh Claude profile without pre-existing transcripts.

```bash
python3 -B tests/fixtures/private_claude_authenticated_handback.py \
  --claude "$(command -v claude)" --check-only
python3 -B tests/fixtures/private_claude_authenticated_handback.py \
  --claude "$(command -v claude)" --credentials /absolute/path/to/approved/.credentials.json \
  --approve-two-turns
```
