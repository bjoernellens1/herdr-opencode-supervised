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

The scoped watcher carries the earliest observed window reset into each
ledger write. The writer checks it after getting the write lock and again
before commit. If the snapshot expires in either interval, the watcher
needs a fresh account and quota read. The private socket regression advances
the writer's clock to the reset boundary in each case and then supplies a
fresh read. It verifies one linked recovery and one matching journal entry.

```sh
python3 -B -m unittest discover -s tests -p test_codex_account_binding.py -k earliest_reset
```

## Authenticated read-only account snapshot

On 2026-12-12, a private native Codex 0.177.3 app-server read the current
account, requested one canonical quota snapshot and read the account
again. The expected user and workspace came from the existing local login
state before the app-server started. The provider attributed the snapshot
to the expected workspace and returned the ordinary usage permission and
fresh canonical windows. The same active session matched on both sides
of the read. HOS validated both native standard input and the actual
same-user WebSocket on Codex's protected Unix control socket. A
mismatched expected user was refused before a quota read.

The private process received the login file as a read-only mount. Its
original bytes matched after shutdown. The check started no model turn,
wrote no production HOS signal, and retained no account identifiers or
provider payloads in the receipt.

One cycle of the installed scoped watcher used the same authenticated
Unix connection path with a private HOS ledger and an explicitly
simulated exhaustion. The watcher recorded one recovery linked to that
exact episode and left the private cloud owner unchanged. A subsequent
simulated local takeover hit the watcher's account-change fence before
recording a recovery. After qualifying the workspace-readiness retry, the
[linked handback](../FAILOVER.md#linked-authenticated-codex-handback)
recovered synthetic exhaustion with authenticated quota evidence and
resumed the original authenticated Codex thread. Natural provider
exhaustion and recovery still require qualification.
