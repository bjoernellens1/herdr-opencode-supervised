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

For live Q8 qualification, use the same prompts, PNG hashes and scoring
against a candidate checked by `verify_candidate` in `gufo-vision.py`. Keep
the existing exclusive HOS leases, exact invocation and BF16 projector checks,
and the single loopback Gufo destination. Replace the scripted response with
the existing bounded Gufo relay and terminal response validation. The relay
must account for the exact file reference lines Pi adds to `@file` prompts
when comparing expected user text. Forward only the validated Chat
Completions payload and omit the local placeholder header. Match the Gufo
workload's cap and sampling settings on the wire and score the model's real
replies with the existing `score_response` checks.
