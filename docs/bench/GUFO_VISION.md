# Q8 vision qualification fixture

The earlier managed Q8 trial verified the BF16 projector hash, exact single- and two-image OCR using DFlash2 and MTP, and image forwarding through OpenCode V2. This fixture adds representative interpretation tasks using only synthetic HOS images. The images carry no live workload data. [Prior host evidence](../VALIDATION.md)

| Case | Expected facts |
| --- | --- |
| Text control | `status` is `route-ok` |
| Dashboard screenshot | `receipt` is `HOS-VS-27`, `active` is 1, `queued` is 3 and `status` is `READY` |
| Request-routing diagram | `first_hop` is `Gateway`, `cache_upstream` is `Gufo` and `inactive` is `NPU` |
| Latency plot | `cold_ms` is 900, `warm_ms` is 300 and `savings_ms` is 600 |
| Mixed dashboard and plot | `receipt` is `HOS-VS-27`, `queued` is 3 and `mixed_savings_ms` is 300 |

Each round has 13 image facts and one text control. A fact receives one point for an exact value and JSON type. The harness requires an object with exactly the specified keys and rejects a truncated answer, duplicates and extra fields. Mixed image order reverses in alternate rounds. Two-slot runs submit the text control and the mixed-image request concurrently. These checks cover bounded request pairs rather than a sustained session load.

Run the offline manifest and deterministic tests without an inference service.

```bash
python3 docs/bench/gufo-vision.py
python3 -m unittest discover -s tests -p test_vision_fixture.py
```

### Native run under an existing reservation

Reuse the documented controlled candidate setup from `docs/GPU_PROFILES.md`. Inside its existing `hos experiment --exclusive` foreground process, set the absolute `HOS_HOST_ENV` of the managed candidate and supply the actual active service invocation. Run only after the vision-enabled candidate is ready. This runner never starts, stops or replaces a service. It verifies both inherited accelerator and experiment leases, the managed service invocation and launch arguments, the configured model and projector checksum, and native `/ready` and `/props` before sending images. The sole chat destination is `127.0.0.1:18080/v1/chat/completions`. [Gufo 0.41 image request documentation](https://gufo.blog/docs/0.41.0/server#images)

```bash
python3 docs/bench/gufo-vision.py --live --invocation ACTUAL_INVOCATION_ID \
  --context 262144 --slots 1 --speculative dflash2 --rounds 2 > /private/path/vision-q8-dflash2.json
```

Match 256K one-slot MTP and DFlash2 using the same seeds, two image orders, reasoning effort `high`, temperature 1.0, top-p 0.95 and top-k 20. Use `--context 524288 --slots 2` only after admission approves that profile. The last two-slot text-only attempt failed closed at admission, and this fixture does not relax that check. The runner records status, wall time, reported request token counts, per-fact results and sampled minimum host memory. The wall time includes prefill and generation. It does not report TTFT. Require every fact and control to pass and the sampled HOS memory floor to hold. Record the private runtime and hardware measurements used for any performance decision. [Earlier admission evidence](../VALIDATION.md)

Live representative acceptance, sustained mixed loads, projector overhead and the 512K two-slot gate remain separate from the CPU fixture. Vision stays opt-in until those deployment checks are satisfied.
