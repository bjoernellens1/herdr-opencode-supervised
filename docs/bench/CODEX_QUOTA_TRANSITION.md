# Codex 0.177.3 quota transport replay

Run from the HOS checkout with Codex 0.177.3 and Bubblewrap installed.

```sh
python3 -B tests/fixtures/private_codex_quota_transition.py
```

The fixture uses the installed Codex app-server, its default Unix control socket
and the actual `codex app-server proxy`. It gives the daemon a private Codex home,
a loopback-only network namespace and no accelerator devices. The loopback HTTP
fixture responds with a scripted 429 and a successful Responses API stream.
Neither request carries account credentials.

| Check | Observed |
| --- | --- |
| Native account read without credentials | JSON-RPC error `-32600`. The standalone HOS watcher exits with a redacted diagnostic. |
| Native custom-provider account read | Provider-specific monthly spend, both rolling windows null and `ordinaryUsageAllowed` null. The default HOS watcher connects and reads this snapshot. |
| Connection that created the thread | Native `account/rateLimits/updated` reports 100% primary usage after the 429 and 20% after the successful turn, with the same five-hour window and reset time. |
| Separate initialized connection with no attached thread | No turn quota notifications. The standalone HOS watcher remains active and writes zero quota signals. |

The proxy relays bytes. The Codex control socket negotiates WebSocket at
`/rpc`, so sending JSONL through the proxy without an upgrade fails during
initialization. The HOS watcher now verifies the WebSocket handshake and
reads framed JSON-RPC. The explicit `codex --stream` hook continues to
accept JSONL from an existing app-server client.
[Codex proxy](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/cli/src/app_server_proxy.rs),
[Codex Unix socket protocol test](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server-transport/src/transport/unix_socket_tests.rs#L123).

Codex emits the in-turn updates through its thread-scoped sender. An
account read on a custom provider only returns monthly spend. The private
fixture therefore cannot establish an authenticated canonical account
transition or its handback. The HOS quota tests exercise recovery of the
matching exhaustion episode using scripted JSON-RPC responses.
[Codex in-turn event delivery](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server/src/bespoke_event_handling.rs#L1632-L1657),
[Codex account processor](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server/src/request_processors/account_processor.rs#L1211-L1265),
[Codex provider spend mapping](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/app-server/src/request_processors/account_processor/usage.rs).

## Authenticated read-only account snapshot

On 2026-12-12, a private native Codex 0.177.3 app-server read the current
account, requested one canonical quota snapshot and read the account
again. The expected user and workspace came from the existing local login
state before the app-server started. The provider attributed the snapshot
to the expected workspace and returned the ordinary usage permission and
fresh canonical windows. The same active session matched on both sides
of the read. The check used HOS's existing account and quota validators
over the app-server's native standard-input transport.

The private process received the login file as a read-only mount. Its
original bytes matched after shutdown. The check started no model turn,
wrote no HOS signal, and retained only qualification booleans. It does
not qualify the authenticated Unix-socket watcher, a live exhaustion
or recovery event, or automatic handback.
