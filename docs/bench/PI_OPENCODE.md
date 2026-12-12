# Pi and OpenCode short harness pilot

Keep Qwen4 Q4/MTP with the managed OpenCode harness as the HOS default. Pi reduced input-token overhead in this pilot. Q8 took longer in both lean harnesses and had the same task outcomes.

## Setup

Pi 1.10.0 and OpenCode 2.5.1 ran in fresh network-isolated sandboxes connected only to the same local Gufo 0.41.0 Chat Completions endpoint. The GPU was reserved through `hos experiment`. Both quantizations used Qwen4-35B-A3B, MTP, one slot, a 131,072-token context, greedy sampling, reasoning off, a 256-token response cap per request, and disabled prefix caches. Both hardware runs released their private server afterward.

Pi enabled `read` and `edit`. Lean OpenCode permitted `read` and `edit`; its requests also advertised `write` and `opencode_worktree_remove`. The stock reference used the HOS Light Editor role prompt and permissions inside the same isolated OpenCode setup. Tool schemas and harness scaffolding both contribute to the measured token counts. The stock reference was run only on Q4.

Each arm ran one two-turn task. The first turn changed only `limit=5` to `limit=7` in `policy.txt` and preserved the backup decoy. The second resumed the same persisted session and asked for the continuation key on one line with no tools. The benchmark checked the exact work files, whether the same session resumed, whether any tool was used during recall, and whether the recall reply was exactly the raw value.

## Results

| Model | Harness | First input tokens | Peak input tokens | Cumulative input tokens | Generated tokens | Requests | Both turns |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Q4/MTP | Pi | 1,085 | 1,261 | 4,707 | 91 | 4 | 3.407 s |
| Q4/MTP | Lean OpenCode | 1,446 | 1,630 | 6,182 | 88 | 4 | 4.266 s |
| Q4/MTP | Stock HOS Light Editor | 2,278 | 2,576 | 12,140 | 150 | 5 | 6.826 s |
| Q8/MTP | Pi | 1,085 | 1,274 | 4,746 | 104 | 4 | 5.038 s |
| Q8/MTP | Lean OpenCode | 1,446 | 1,637 | 6,201 | 92 | 4 | 5.848 s |

Gufo reported usage on all 21 requests and zero cached tokens. Cumulative input sums the prompt tokens for each request. Peak input is the largest individual prompt within the two turns. Both-turn time sums the client wall time for the two invocations and excludes server startup.

All five arms made the exact edit and recalled the right key without tools. Each replied `continuation_key=AX7-HAWK` on one line, so the exact raw-value check failed in all five arms. The prompt asked for one line and left the key prefix implicit. The edit acceptance checked file contents. The assistant also added prose around `DONE` in the stock OpenCode and Q8/Pi arms.

Pi used 24% fewer cumulative prompt tokens on Q4 and 23% fewer on Q8 compared with lean OpenCode. Peak prompts were 23% and 22% smaller, respectively. Q8 took 48% longer with Pi and 37% longer with lean OpenCode at the same observed acceptance. One small edit and one short continuation give a measurement of harness overhead. Reasoning-heavy tasks, long sessions, and managed Pi permissions remain unqualified by this pilot.
