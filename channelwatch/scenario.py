"""Scenarios: a channel's timeline with injected faults, the ad schedule, and the ground truth
(what went wrong, when, and which fix the runbook expects).

Faults and their root causes (what the simulated playout does, and what fixes it):

| fault          | what viewers see             | root cause          | correct fix          |
|----------------|------------------------------|---------------------|----------------------|
| black          | black picture, audio fine    | primary source lost | switch_to_backup     |
| freeze         | picture stuck, audio fine    | encoder hung        | restart_encoder      |
| silence        | picture fine, no audio       | audio encoder hung  | restart_encoder      |
| stall          | no new segments at all       | primary path down   | switch_to_backup     |
| missing_ad     | scheduled break never cued   | ad trigger failed   | escalate_to_human    |

Hard negatives that must NOT raise incidents: a dark but not black scene, quiet but present
audio, a still slide with a moving news ticker, a 0.8-second fade through black, and an ad cue that
arrives 2 seconds late (inside the 4-second tolerance).
"""
from __future__ import annotations

import json
import random
from dataclasses import asdict, dataclass, field

SEG = 2.0  # seconds per HLS segment

EXPECTED_ACTION = {"black": "switch_to_backup", "freeze": "restart_encoder", "silence": "restart_encoder",
                   "stall": "switch_to_backup", "missing_ad": "escalate_to_human"}
FAULTS = list(EXPECTED_ACTION)
NEGATIVES = ["dark_scene", "quiet_audio", "ticker_slide", "fade", "late_cue"]


@dataclass
class Segment:
    start: float
    duration: float
    kind: str                 # a fault, a negative, or "missing_ad" (marks a break whose cue is suppressed)


@dataclass
class Scenario:
    name: str
    duration: float
    events: list[Segment] = field(default_factory=list)          # faults and negatives on the primary feed
    ad_breaks: list[float] = field(default_factory=list)          # scheduled break start times (seconds)
    backup_healthy: bool = True                                   # if False, the backup feed is black too

    def kind_at(self, t: float, on_backup: bool, encoder_restarted_at: float | None) -> str:
        if on_backup:
            return "normal" if self.backup_healthy else "black"
        for e in self.events:
            if e.kind in ("missing_ad", "late_cue"):
                continue
            if e.start <= t < e.start + e.duration:
                if e.kind in ("freeze", "silence") and encoder_restarted_at is not None and encoder_restarted_at >= e.start:
                    return "normal"       # a restart clears an encoder hang
                return e.kind
        return "normal"

    def suppressed_breaks(self) -> set[float]:
        return {e.start for e in self.events if e.kind == "missing_ad"}

    def late_breaks(self) -> set[float]:
        return {e.start for e in self.events if e.kind == "late_cue"}

    def faults(self) -> list[Segment]:
        return [e for e in self.events if e.kind in FAULTS]

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @staticmethod
    def from_json(s: str) -> "Scenario":
        d = json.loads(s)
        return Scenario(d["name"], d["duration"], [Segment(**e) for e in d["events"]], d["ad_breaks"], d["backup_healthy"])


def generate(seed: int, duration: float = 240.0, n_faults: int = 4, n_negatives: int = 3,
             backup_healthy: bool = True) -> Scenario:
    """Non-overlapping faults and negatives on segment boundaries, with clean gaps between them."""
    r = random.Random(seed)
    sc = Scenario(f"scn{seed:03d}", duration, backup_healthy=backup_healthy)
    sc.ad_breaks = [t for t in range(30, int(duration) - 20, 60)]
    slots = list(range(10, int(duration) - 30, 2))
    taken: list[tuple[float, float]] = []

    def place(kind: str, dur: float, at: float | None = None):
        cands = [at] if at is not None else [s for s in slots]
        r.shuffle(cands)
        for s in cands:
            if all(s + dur + 12 <= a or s >= b + 12 for a, b in taken):
                taken.append((s, s + dur))
                sc.events.append(Segment(float(s), float(dur), kind))
                return True
        return False

    kinds = [r.choice([k for k in FAULTS if k != "missing_ad"]) for _ in range(n_faults)]
    if sc.ad_breaks and r.random() < 0.6:
        kinds[0] = "missing_ad"
    def place_break(kind: str):
        for brk in r.sample(sc.ad_breaks, len(sc.ad_breaks)):
            if all(brk + 30 <= a or brk >= b + 12 for a, b in taken):
                taken.append((brk, brk + 2))
                sc.events.append(Segment(float(brk), 2.0, kind))
                return

    for k in kinds:
        if k == "missing_ad":
            place_break(k)
            continue
        place(k, float(r.choice([8, 12, 20, 40])))     # unfixed faults would last this long
    for _ in range(n_negatives):
        k = r.choice(NEGATIVES)
        if k == "late_cue":
            place_break(k)
        else:
            place(k, float(r.choice([6, 10])))
    sc.events.sort(key=lambda e: e.start)
    return sc
