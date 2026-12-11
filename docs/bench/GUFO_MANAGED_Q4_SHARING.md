# Managed Q4 sharing qualification

Use a dedicated GPU benchmark window with the installed HOS gateway running,
no other GPU clients, no GPU reservations, and Gufo fully unloaded. Use the
known Q4 profile with Qwen4 UD-Q4_K_XL, 128K context, one session, MTP and text
only. The standard installation uses the gateway's optional
`%h/.config/hos/host.env` environment file and the GPU launcher's default
`$HOME/.config/hos/host.env`. The probe derives that path from the running
gateway's home, checks the installed unit settings and user manager environment,
and verifies the same home in the GPU process after startup. Record the approved
weights and Gufo release with the host profile. [Pinned Q4 GGUF files](https://huggingface.co/api/models/unsloth/Qwen4-35B-A3B-GGUF/tree/3260a77d6f04ad2a5b227b1915b6a1d148140fad/UD-Q4_K_XL), [systemd service environment](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#Environment%20Variables%20in%20Spawned%20Processes)

```bash
python3 -B docs/bench/gufo-managed-q4-sharing.py --approved-managed-window \
  > /private/path/q4-sharing.json
```

For an existing explicit profile, both managed services must already select
the same `HOS_HOST_ENV`. Supply `--profile /absolute/path/to/approved-q4-host.env`
to verify an expected profile path.

The probe takes HOS's existing GPU agent slot to keep ordinary HOS jobs out of
the test and verifies the gateway uses the same runtime lease directory. The
installed gateway acquires the GPU lease and starts the managed service on the
first readiness request. The script confirms the running model, context, slot
count, service invocation and launch arguments. It adds one
synthetic client to HOS's normal shared-worker registry and submits two different
marker prompts through separate connections to the gateway. Passing requires two
in-flight gateway requests with one Gufo request processing and another queued,
the exact distinct final markers, a drained queue and available memory above the
HOS floor. The report records both invocations and the profile digest. [Gufo 0.41.0 ready, slots and queue telemetry](https://gufo.blog/docs/0.41.0/server#metrics)

The probe unregisters its worker before waiting for normal gateway idle unload.
Passing also requires the same gateway instance, an inactive GPU unit, closed
native port, absent Gufo container and free GPU lease. Use ordinary HOS status
tools if cleanup is unverified. An active `hos experiment` reservation causes
the gateway to refuse new requests, so run this test in the managed window
after the experiment reservation releases.

## Native supervisor and worker baseline

For the additional OpenCode baseline, use two disposable linked HOS worktrees
and the same approved Q4 profile. In one terminal run a supervised marker turn in
the GPU owner. While the owner stays warm, run the shared worker with a private
task file asking for a different exact marker and no tools or edits.

```bash
hos chat --backend gpu --role reviewer --effort off "$owner_worktree"
hos worker --backend gpu --role tester --effort off --share \
  --worktree "$worker_worktree" --task "$worker_marker_file" --timeout 120
```

These commands run in separate terminals. Record the native OpenCode sessions,
both exact markers, gateway `passthrough_active` during the worker, and the same
GPU invocation before and after the shared worker exits. Exit the owner TUI
normally and verify lease and unit release. The synthetic two-connection probe
covers gateway ownership and serialization. This native baseline covers
passthrough under a separate owner. The CPU lifecycle test covers a cancelled
client, admission fencing and simulated owner loss without a second lease or
replay.

```bash
python3 -B -m unittest discover -s tests -p test_managed_q4_sharing_probe.py -v
python3 -B -m unittest discover -s tests -p test_shared_gateway_lifecycle.py -v
```
