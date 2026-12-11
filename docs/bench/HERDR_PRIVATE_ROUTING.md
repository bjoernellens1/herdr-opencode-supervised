# Private Herdr routing check

This CPU-only fixture supports `#remote-messaging` in the [HOS plan](../../PLAN.md#remote-herdr).
It starts two installed Herdr cores in a disposable Linux namespace with separate state,
config homes, and Unix sockets. Each core independently launches a harmless terminal with
the same name. The source reaches the destination through Herdr's native `--via` transport
over a local byte pipe. [Herdr machine and transport docs](https://github.com/herdrdev/herdr-core/blob/master/docs/machines.md#use-another-way-in)

```bash
python3 -B tests/fixtures/private_hc_routing.py --hc "$(command -v hc)"
```

Bubblewrap provides private PID, network and IPC namespaces, scratch `/tmp` and `/run`,
and a read-only host filesystem. The harness requires an existing absolute `hc` path.
It exposes that binary under both `hc` and `herdr-core` in the destination's scratch `PATH`.
Installed hc 0.1.23 uses `herdr-core` when bootstrapping the destination byte protocol.
The probe makes zero SSH connections and requests no installation.

The recorded hc 0.1.23 run returned `t1` from each core. A bare `t1` lookup on the source
returned its own terminal. The qualified `peer/t1` returned the destination terminal with
matching labels, name, PID and working directory. Running a read-only status query over the
same route returned the exact destination core ID. The JSON reports these results with the
disposable core IDs. [Herdr qualified addressing](https://github.com/herdrdev/herdr-core/blob/master/docs/machines.md#what-runs-where)

Authenticated Mac-to-Strix transport, remote lifecycle and reverse peer reporting need
separate qualification. Managed HOS delegation additionally needs destination identity and
authority checks for the selected core, terminal and checkout. [Herdr remote trust](https://github.com/herdrdev/herdr-core/blob/master/docs/security.md#remote-trust)
