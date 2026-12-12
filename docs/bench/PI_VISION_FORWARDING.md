# Pi image forwarding and continuation

```bash
python3 -B docs/bench/pi-vision-forwarding.py --pi-package /path/to/pinned/pi-installation
```

Use the Pi 1.10.0 installation root with `node_modules` and its npm lockfile.
The runner uses system Node, Bubblewrap and socat. Pi runs in a private network
namespace with an empty environment and disposable home, config and session
storage. The only reachable provider is a scripted Chat Completions server
over a private Unix socket. Pi's provider uses a fixed local placeholder and
the server rejects credential headers other than that placeholder.

The runner sends the canonical dashboard and latency PNGs from the [Gufo
vision benchmark](GUFO_VISION.md) through Pi's native `@file` CLI input. It
checks the exact PNG bytes and order in the `image_url` parts, the `hos-qwen4`
model ID and the visible streamed reply. It reopens the same native Pi session
with the benchmark's text-only follow-up. The second request must contain the
original text, both unchanged images, the exact prior assistant reply and no
new attachment. Both turns return scripted text. The check measures transport
and session replay on CPU.

## Managed Gufo Q8 qualification

Run inside the existing [managed candidate owner](GUFO_VISION.md#sustained-vision-session)
under `hos experiment --exclusive`. Export its absolute `HOS_HOST_ENV`
and use the invocation ID of its ready vision-enabled Gufo service.

```bash
invocation=$(systemctl --user show --value --property=InvocationID hos-gpu.service)
python3 -B docs/bench/pi-vision-forwarding.py --pi-package /path/to/pinned/pi-installation \
  --live --invocation "$invocation" --context 262144 --speculative mtp
```

The runner verifies the inherited exclusive leases, managed Gufo invocation,
Q8 profile, one-slot configuration, BF16 projector checksum and native vision
readiness. Pi's private relay requires the exact canonical prompts and images,
Pi's file-reference lines, one request per turn and matched sampling. It
forwards only the validated Chat Completions body to `127.0.0.1:18080`.
No authorization or other Pi request headers go to Gufo. Both responses must
provide native usage, finish with `stop` and deliver the same visible text to
Pi. The original rubric requires all five facts from the mixed image task
and its continuation. The report includes the fact scores, native token counts,
and minimum sampled host memory. This workload uses a short two-turn session.

The owner handles cleanup. After its command returns and the exclusive
reservation is released, verify the managed services and leases with a
read-only check.

```bash
python3 -B docs/bench/pi-vision-forwarding.py --check-unloaded
```

On 2026-12-12, Pi 1.10.0 completed this fixture on the physical Q8/MTP
Gufo profile at 256K and one slot with the pinned BF16 projector. Both
native requests finished cleanly in the same Pi session. The mixed-image
turn scored 3/3 in 6.123 seconds, and text-only recall scored 2/2 in 1.966
seconds. Minimum available host memory was 56.68 GiB against a 16 GiB
floor. The owned invocation shut down and both HOS experiment leases
released. The host service and configuration identities matched the
starting state. This qualifies the bounded native Pi vision fixture.
