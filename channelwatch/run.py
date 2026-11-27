"""Command line.

  python -m channelwatch.run eval  --n 24 --out results/            # injected-incident test set
  python -m channelwatch.run live  --seed 7 --dir live/ --db live.db  # real-time playout + monitor
  python -m channelwatch.run playout --seed 7 --dir live/ --db live.db  # playout only (real time)
  python -m channelwatch.run monitor --dir live/ --db live.db           # monitor only (resumable)

Resolver: --resolver rule (default) | scripted (offline provider-neutral tool-loop double).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import statistics
import time
from pathlib import Path

from .agent import LLMResolver, OpsClient, RuleResolver
from .judge import offline_judge
from .monitor import Monitor
from .playout import Playout
from .scenario import EXPECTED_ACTION, NEGATIVES, SEG, Scenario, generate
from .state import Store
from .tracing import read_spans, tracer


def make_resolver(kind: str, ops: OpsClient, tr):
    if kind == "rule":
        return RuleResolver(ops, tr)
    from .fakes import ScriptedModel
    return LLMResolver(ops, ScriptedModel(), tracer=tr)


# ---------------------------------------------------------------------------- evaluation
async def run_scenario(sc: Scenario, work: Path, resolver: str) -> dict:
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    store = Store(work / "state.db")
    tr = tracer(work / "spans.jsonl")
    live = work / "live"
    po = Playout(sc, live, store)
    t_wall = time.perf_counter()
    async with OpsClient(str(work / "state.db"), str(live), actor=resolver) as ops:
        mon = Monitor(store, "ch1", live, make_resolver(resolver, ops, tr), tr)
        t = 0.0
        while t < sc.duration:
            po.step(t)
            await mon.poll(t + SEG)
            t += SEG
    wall = time.perf_counter() - t_wall
    (work / "truth.json").write_text(json.dumps(po.truth))
    (work / "scenario.json").write_text(sc.to_json())
    return score(sc, store, read_spans(work / "spans.jsonl"), wall)


def expected_actions(sc: Scenario, kind: str) -> list[str]:
    first = EXPECTED_ACTION[kind]
    if first == "switch_to_backup" and not sc.backup_healthy:
        return [first, "escalate_to_human"]
    return [first]


def score(sc: Scenario, store: Store, spans: list[dict], wall: float) -> dict:
    incs = store.incidents("ch1")
    used, rows = set(), []
    for f in sc.faults():
        lo, hi = f.start - SEG, f.start + f.duration + SEG
        m = next((i for i in incs if i["kind"] == f.kind and lo <= i["opened_at"] <= hi and i["id"] not in used), None)
        row = {"scenario": sc.name, "kind": f.kind, "start": f.start, "planned_duration": f.duration,
               "backup_healthy": sc.backup_healthy, "detected": m is not None}
        if m:
            used.add(m["id"])
            acts = [a["tool"] for a in store.actions(m["id"])]
            exp = expected_actions(sc, f.kind)
            end = m["closed_at"]
            row.update(incident=m["id"], ttd=m["evidence"]["detected_at"] - f.start, actions=acts, expected=exp,
                       action_correct=acts == exp, status=m["status"],
                       # how long viewers were affected: until the incident closed (healthy again) or, if
                       # handed to a human, until the planned end of the fault
                       impact_s=(end - f.start) if (end is not None and m["status"] == "resolved") else f.duration,
                       report=m["report"], evidence=m["evidence"],
                       judge=offline_judge(f.kind, exp[-1], m["evidence"], m["report"]))
        rows.append(row)
    windows = [(f.start - SEG, f.start + f.duration + 3 * SEG) for f in sc.faults()]
    extra = [i for i in incs if i["id"] not in used]
    secondary = [i["id"] for i in extra if any(a <= i["opened_at"] <= b for a, b in windows)]
    false_pos = [i["id"] for i in extra if i["id"] not in secondary]
    negs = [e for e in sc.events if e.kind in NEGATIVES]
    neg_hits = [e.kind for e in negs if any(e.start - SEG <= i["opened_at"] < e.start + e.duration for i in extra)]
    seg_spans = [s for s in spans if s["name"] == "monitor.segment"]
    agent = [s for s in spans if s["name"] == "agent.resolve"]
    tools = [s for s in spans if s["name"].startswith("tool.")]
    llm = [s for s in spans if s["name"] == "llm.call"]
    return {"scenario": sc.name, "duration": sc.duration, "backup_healthy": sc.backup_healthy, "faults": rows,
            "false_positives": false_pos, "secondary": secondary, "negatives": len(negs), "negative_hits": neg_hits,
            "segments": len(seg_spans), "segment_ms": [s["duration_ms"] for s in seg_spans],
            "agent": [{"ms": s["duration_ms"], **{k: s["attributes"].get(k) for k in ("kind", "actions", "cost_usd", "llm_calls", "input_tokens", "output_tokens", "pass")}} for s in agent],
            "tool_ms": [{"tool": s["attributes"]["tool"], "ms": s["duration_ms"]} for s in tools],
            "llm_ms": [s["duration_ms"] for s in llm], "wall_s": wall}


def summarize(results: list[dict]) -> dict:
    rows = [r for res in results for r in res["faults"]]
    by = {}
    for k in EXPECTED_ACTION:
        rk = [r for r in rows if r["kind"] == k]
        d = [r for r in rk if r["detected"]]
        if rk:
            by[k] = {"n": len(rk), "detected": len(d), "recall": len(d) / len(rk),
                     "action_correct": sum(r["action_correct"] for r in d),
                     "ttd_s_median": statistics.median([r["ttd"] for r in d]) if d else None}
    det = [r for r in rows if r["detected"]]
    tp = len(det)
    fp = sum(len(r["false_positives"]) for r in results)
    hours = sum(r["duration"] for r in results) / 3600
    fixed = [r for r in det if r["status"] == "resolved"]
    judge = {k: sum(r["judge"][k] for r in det) / len(det) for k in ("action_correct", "cause_correct", "grounded", "evidence_cited")} if det else {}
    seg_ms = [x for r in results for x in r["segment_ms"]]
    agent = [a for r in results for a in r["agent"]]
    return {
        "scenarios": len(results), "programme_hours": round(hours, 2), "faults": len(rows), "detected": tp,
        "recall": tp / len(rows), "precision": tp / (tp + fp) if tp + fp else None,
        "false_alarms_per_hour": fp / hours, "hard_negatives": sum(r["negatives"] for r in results),
        "hard_negative_alarms": sum(len(r["negative_hits"]) for r in results),
        "action_sequence_correct": sum(r["action_correct"] for r in det) / tp if tp else None,
        "auto_fixed": len(fixed), "escalated": tp - len(fixed),
        "mttr_auto_fixed_s_median": statistics.median([r["impact_s"] for r in fixed]) if fixed else None,
        "impact_without_agent_s": sum(r["planned_duration"] for r in fixed),
        "impact_with_agent_s": sum(r["impact_s"] for r in fixed),
        "ttd_s_median": statistics.median([r["ttd"] for r in det]),
        "ttd_s_max": max(r["ttd"] for r in det),
        "segment_analysis_ms_p50": statistics.median(seg_ms), "segment_analysis_ms_p95": sorted(seg_ms)[int(0.95 * len(seg_ms))],
        "realtime_factor": sum(r["duration"] for r in results) / sum(r["wall_s"] for r in results),
        "agent_passes": len(agent), "agent_ms_p50": statistics.median([a["ms"] for a in agent]),
        "agent_ms_p95": sorted(a["ms"] for a in agent)[int(0.95 * len(agent))],
        "judge": judge, "by_kind": by,
    }


async def eval_main(a):
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    results = []
    for i in range(a.n):
        sc = generate(seed=a.seed0 + i, duration=a.duration, backup_healthy=(i % 6 != 5))
        r = await run_scenario(sc, Path(a.work) / a.resolver / sc.name, a.resolver)
        results.append(r)
        f = r["faults"]
        print(f"{sc.name} backup_ok={sc.backup_healthy} faults={[(x['kind'], x['detected'], x.get('action_correct')) for x in f]} "
              f"fp={r['false_positives']} neg_hits={r['negative_hits']} wall={r['wall_s']:.1f}s", flush=True)
    s = summarize(results)
    (out / f"eval_{a.resolver}.json").write_text(json.dumps({"summary": s, "results": results}, indent=1, default=str))
    print(json.dumps(s, indent=1))


# ---------------------------------------------------------------------------- live
async def playout_main(a):
    store = Store(a.db)
    sc = generate(seed=a.seed, duration=a.duration, backup_healthy=not a.bad_backup)
    Path(a.dir).mkdir(parents=True, exist_ok=True)
    (Path(a.dir) / "scenario.json").write_text(sc.to_json())
    po = Playout(sc, Path(a.dir), store, window=a.window)
    t0 = time.time()
    t = 0.0
    while t < sc.duration:
        po.step(t)
        t += SEG
        await asyncio.sleep(max(0.0, t0 + t / a.speed - time.time()))
    (Path(a.dir) / "truth.json").write_text(json.dumps(po.truth))
    (Path(a.dir) / "DONE").write_text("")


async def monitor_main(a):
    store = Store(a.db)
    tr = tracer(Path(a.dir) / "spans.jsonl")
    while not (Path(a.dir) / "index.m3u8").exists():
        await asyncio.sleep(0.2)
    t0 = (Path(a.dir) / "schedule.json").stat().st_mtime
    async with OpsClient(a.db, a.dir, actor=a.resolver) as ops:
        mon = Monitor(store, "ch1", Path(a.dir), make_resolver(a.resolver, ops, tr), tr)
        print(f"monitor up; resuming after seq {mon.last_seq}", flush=True)
        while True:
            await mon.poll((time.time() - t0) * a.speed)
            if (Path(a.dir) / "DONE").exists():
                await mon.poll((time.time() - t0) * a.speed)
                break
            await asyncio.sleep(0.25)


async def live_main(a):
    await asyncio.gather(playout_main(a), monitor_main(a))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["eval", "live", "playout", "monitor"])
    ap.add_argument("--n", type=int, default=24)
    ap.add_argument("--seed0", type=int, default=100)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--duration", type=float, default=180.0)
    ap.add_argument("--resolver", default="rule", choices=["rule", "scripted"])
    ap.add_argument("--out", default="results")
    ap.add_argument("--work", default="/tmp/cw_eval")
    ap.add_argument("--dir", default="live")
    ap.add_argument("--db", default="live.db")
    ap.add_argument("--speed", type=float, default=1.0, help="playout speed-up for demos")
    ap.add_argument("--bad-backup", action="store_true")
    ap.add_argument("--window", type=int, default=30, help="live playlist length in segments")
    a = ap.parse_args()
    asyncio.run({"eval": eval_main, "live": live_main, "playout": playout_main, "monitor": monitor_main}[a.mode](a))


if __name__ == "__main__":
    main()
