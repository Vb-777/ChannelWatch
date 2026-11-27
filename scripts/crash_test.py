"""Kill -9 the monitor twice in the middle of a live run and check that nothing is lost or repeated.

  python scripts/crash_test.py [--seed 8] [--speed 2]

Runs the playout in real time (sped up) as one process and the monitor as another. The monitor is
SIGKILLed right after it opens an incident, left down for a few seconds, restarted, killed again
later, restarted again. Afterwards every produced segment must have been analysed, every injected
fault detected, and no action taken twice."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from channelwatch.scenario import Scenario  # noqa: E402
from channelwatch.tracing import read_spans  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--seed", type=int, default=8)
ap.add_argument("--speed", type=float, default=2.0)
ap.add_argument("--duration", type=float, default=180.0)
ap.add_argument("--work", default="/tmp/cw_crash")
a = ap.parse_args()

work = Path(a.work)
shutil.rmtree(work, ignore_errors=True)
work.mkdir(parents=True)
live, db = work / "live", work / "state.db"
env = {**os.environ, "PYTHONPATH": str(ROOT)}
common = ["--dir", str(live), "--db", str(db), "--speed", str(a.speed)]


def monitor():
    return subprocess.Popen([sys.executable, "-m", "channelwatch.run", "monitor", *common],
                            env=env, stdout=open(work / "monitor.log", "a"), stderr=subprocess.STDOUT)


def n_incidents():
    try:
        with sqlite3.connect(db) as c:
            return c.execute("select count(*) from incident").fetchone()[0]
    except sqlite3.Error:
        return 0


play = subprocess.Popen([sys.executable, "-m", "channelwatch.run", "playout", "--seed", str(a.seed),
                         "--duration", str(a.duration), *common], env=env, stdout=open(work / "playout.log", "w"),
                        stderr=subprocess.STDOUT)
mon = monitor()
kills = []
for target in (1, 3):                      # kill right after the 1st and the 3rd incident opens
    while n_incidents() < target and play.poll() is None:
        time.sleep(0.05)
    if play.poll() is not None:
        break
    mon.send_signal(signal.SIGKILL)
    mon.wait()
    kills.append(time.time())
    time.sleep(4.0)                        # stay down: segments pile up meanwhile
    mon = monitor()
play.wait()
mon.wait(timeout=120)

sc = Scenario.from_json((live / "scenario.json").read_text())
truth = json.loads((live / "truth.json").read_text())
spans = read_spans(live / "spans.jsonl")
produced = sorted(r["seq"] for r in truth if "seq" in r)
seen = Counter(s["attributes"]["seq"] for s in spans if s["name"] == "monitor.segment")
gaps = [s["attributes"] for s in spans if s["name"] == "monitor.gap"]
with sqlite3.connect(db) as c:
    incs = c.execute("select id, kind, opened_at, status, report is not null from incident order by opened_at").fetchall()
    acts = c.execute("select incident_id, tool from action").fetchall()
pages = [json.loads(l) for l in (live / "pages.jsonl").read_text().splitlines()] if (live / "pages.jsonl").exists() else []
faults = [(f.kind, f.start) for f in sc.faults()]
detected = [f for f in faults if any(k == f[0] and abs(o - f[1]) <= 4 for _, k, o, _, _ in incs)]
res = {
    "kills": len(kills), "segments_produced": len(produced),
    "segments_analysed": len(seen), "missed": sorted(set(produced) - set(seen)),
    "analysed_twice": sorted(s for s, n in seen.items() if n > 1), "gap_spans": gaps,
    "faults": faults, "faults_detected": len(detected),
    "incidents": [{"id": i, "kind": k, "status": s, "report": bool(r)} for i, k, _, s, r in incs],
    "actions": len(acts), "duplicate_actions": len(acts) - len(set(acts)),
    "pages": len(pages), "duplicate_pages": len(pages) - len({p["incident"] for p in pages}),
}
print(json.dumps(res, indent=1))
(ROOT / "results" / "crash_test.json").write_text(json.dumps(res, indent=1))
ok = (not res["missed"] and res["faults_detected"] == len(faults) and res["duplicate_actions"] == 0
      and res["duplicate_pages"] == 0 and all(i["report"] for i in res["incidents"]) and len(kills) == 2)
print("PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
