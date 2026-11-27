# ChannelWatch

A 24x7 monitoring agent for a live TV channel. It watches the channel's HLS output and catches black
picture, frozen picture, lost audio, a stalled stream and missed ad breaks. Then it hands each incident
to a resolution agent. The agent works through MCP tools: it switches to the backup feed, restarts the
encoder, or pages a human with the evidence. Every decision and tool call is traced with OpenTelemetry.

```
 playout (FFmpeg)                 monitor (asyncio, always on)                 ops server (MCP, stdio)
 ───────────────                  ───────────────────────────                  ──────────────────────
 2 s MPEG-TS segments ──► index.m3u8 ──► blackdetect / freezedetect /           get_incident
 + SCTE-35-style cues     (live window,   silencedetect per segment            get_channel_status
 obeys control state ◄─┐  PROGRAM-DATE-   stall watch, ad-cue check            switch_to_backup
                       │  TIME)           incident open / retry / close        restart_encoder
                       │                       │  checkpoint after every       escalate_to_human
                       │                       ▼  segment (SQLite WAL)         submit_report (schema-checked)
                       │                  resolver ──── MCP tool calls ──────────────►│
                       └──────────────── control table (backup on air, encoder restart) ◄┘
```

The playout simulator follows the control plane, so a fix really changes the next segments. Once the
agent switches to backup, the next segments are rendered from the backup feed. If the backup itself is
broken, the picture stays black, and the agent has to notice that and escalate.

## What gets detected, and how it gets fixed

| fault | detector | runbook action |
|---|---|---|
| black picture, audio fine | `blackdetect` ≥ 50 % of a segment | `switch_to_backup` |
| frozen picture | `freezedetect` (black takes priority) | `restart_encoder` |
| audio silence | `silencedetect` at −50 dBFS | `restart_encoder` |
| stall: no new segments | no new segment for 2 segment periods | `switch_to_backup` |
| missing ad cue | no cue within 4 s of a scheduled break | `escalate_to_human` (ad ops) |
| a fix that did not work, or backup already on air | still failing 3 segments after acting | `escalate_to_human` (master control) |

**Hard negatives** that must not raise an alarm:
- a dark (but not black) scene;
- quiet audio (about −41 dBFS);
- a still slide with a moving news ticker;
- a 0.8 s fade through black;
- an ad cue that arrives 2 s late but inside the tolerance.

`scripts/threshold_ablation.py` shows why the thresholds matter. Looser "naive" thresholds alarm on 2 of the
4 signal negatives: the quiet audio reads as silence and the fade reads as black.

## Resolvers

- **`RuleResolver`**: the runbook as code. It is the baseline and the safe fallback.
- **`LLMResolver`**: a provider-neutral tool-use loop over the same MCP tools, exercised with an offline scripted stand-in. Its safeguards:
  - a step cap and a per-incident cost budget;
  - actions are pinned to the incident at hand, so the model cannot act on another incident;
  - if the model stops, errors or runs out of budget without acting, a guardrail escalates to a human;
  - every action is idempotent per (incident, tool), so a retry or a replay after a crash returns `already_done` instead of acting twice.

## Results (measured; `results/`)

**Injected-incident test set** (`python -m channelwatch.run eval`). The test set is 24 generated
scenarios of 5 minutes each, so 2 programme hours. It holds 96 injected faults and 67 hard negatives. In
4 of the scenarios the backup feed is broken too.

| | rule resolver | scripted tool-loop resolver |
|---|---|---|
| faults detected | 96 / 96 | 96 / 96 |
| false alarms (incl. 67 hard negatives) | 0 | 0 |
| correct action sequence | 96 / 96 | 96 / 96 |
| auto-fixed / escalated | 77 / 19 | 77 / 19 |
| median time to detect | 2 s (stall and missing cue: 4 s) | same |
| viewer impact of auto-fixed faults | 352 s, vs 1,580 s if left unfixed | same |
| per-segment analysis | p50 92 ms, p95 117 ms (~8.6× faster than real time on 2 vCPU) | |
| resolve pass (all MCP calls) | p50 11 ms, p95 18 ms | p50 13 ms, p95 23 ms |

**Crash test** (`scripts/crash_test.py`). The playout and the monitor run as separate real-time
processes. The monitor is SIGKILLed twice, right after an incident opens, and left down for 4 s each time.
- 87/87 segments were analysed and none was analysed twice.
- 4/4 faults were detected and all 4 incidents got reports.
- 0 duplicate actions and 0 duplicate pages.

**Bug the evaluation caught.** A stall that the agent "fixed" by switching onto a broken backup was
first scored as resolved, and the black backup opened a second, unrelated incident. Now a stall closes
only on *healthy* segments, so a black backup counts as the same incident still failing, and the agent
escalates (`test_stall_onto_black_backup_stays_one_incident_and_escalates`).

### What is and isn't proven here

- The **tool-use loop** is exercised end to end against an offline scripted model double. Token counts are deterministic estimates (characters / 4).
  `python -m channelwatch.run eval --resolver llm --judge llm`.
- Report quality is scored by the deterministic rubric in `judge.py`:
  - correct action;
  - correct root cause;
  - grounded, meaning every number cited is in the evidence;
  - evidence cited.
- **The signals are synthetic** (FFmpeg test sources). Real broadcast content will need threshold tuning
  per channel, which is the purpose of the hard-negative set.
- The Dockerfile and the CI workflow were not run here.

## Run it

```bash
pip install -e ".[dev]"          # needs ffmpeg on PATH
pytest -q                         # 20 tests, ~1 min
python -m channelwatch.run eval --n 24 --duration 300            # rule resolver
python -m channelwatch.run eval --resolver scripted --n 24        # provider-neutral tool loop, offline
python -m channelwatch.run live --seed 8 --dir live --db live.db  # watch it in real time
python scripts/crash_test.py                                      # kill -9 test
python -m channelwatch.dashboard results/eval_rule.json results/eval_scripted.json -o results/dashboard.html
```

Traces are written to `<live dir>/spans.jsonl`, one span per segment, incident, resolve pass, model call
and tool call.

## Layout

- `channelwatch/scenario.py`: fault and hard-negative injection, plus ground truth
- `channelwatch/playout.py`: FFmpeg playout, HLS playlist and cues; obeys the control plane
- `channelwatch/detect.py`: FFmpeg detectors per segment
- `channelwatch/monitor.py`: event loop, incident lifecycle, checkpoint and resume
- `channelwatch/ops_server.py`: MCP server (tools, idempotency, report schema)
- `channelwatch/agent.py`: rule and LLM resolvers, MCP client, guardrails
- `channelwatch/judge.py`: deterministic report-quality rubric
- `channelwatch/tracing.py`: OpenTelemetry setup, JSONL exporter
- `channelwatch/dashboard.py`: HTML dashboard
- `channelwatch/run.py`: CLI for eval, live, playout and monitor
- `scripts/`: crash test, threshold ablation, shard merge

## License

MIT License. See `LICENSE`.
