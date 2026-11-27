"""The always-on monitor: tails the live HLS playlist, checks every new segment, watches for stalls
and missing ad cues, opens and closes incidents, and hands each incident to a resolver.

Crash safety: incident ids are deterministic, state is checkpointed after every segment, and every
action is idempotent per (incident, tool). After a kill -9 the monitor resumes from its checkpoint,
finishes any resolution that was cut off, and cannot double-act.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from opentelemetry.trace import Status, StatusCode

from .detect import analyze
from .hls import read_playlist
from .scenario import SEG
from .state import Store

SEGMENT_KINDS = ("black", "freeze", "silence")


class Monitor:
    def __init__(self, store: Store, channel: str, live_dir: Path, resolver, tracer,
                 clean_to_close: int = 2, retry_after: int = 3, max_passes: int = 3, thumbs: bool = True):
        self.store, self.channel, self.dir, self.resolver, self.tr = store, channel, Path(live_dir), resolver, tracer
        self.clean_to_close, self.retry_after, self.max_passes, self.thumbs = clean_to_close, retry_after, max_passes, thumbs
        ck = store.load_checkpoint(channel)
        if ck:
            self.last_seq, self.now, self.st = ck
        else:
            self.last_seq, self.now = -1, 0.0
            self.st = {"open": {}, "last_seg_t": None, "breaks_done": [], "history": []}
        self.restored = ck is not None

    # ------------------------------------------------------------------ main step
    async def poll(self, now: float) -> None:
        """Process everything new up to programme time `now`."""
        if self.restored:                         # finish resolutions a crash may have cut short
            self.restored = False
            for kind, o in list(self.st["open"].items()):
                if o["passes_done"] < o["passes_wanted"]:
                    await self._resolve(kind)
        for seq, t, name in read_playlist(self.dir / "index.m3u8"):
            if seq <= self.last_seq:
                continue
            if self.last_seq >= 0 and seq > self.last_seq + 1:     # segments slid out of the window unseen
                with self.tr.start_as_current_span("monitor.gap") as sp:
                    sp.set_attributes({"from_seq": self.last_seq + 1, "to_seq": seq - 1, "missed": seq - self.last_seq - 1})
            await self._segment(seq, t, self.dir / name)
        self.now = max(self.now, now)
        await self._check_stall()
        await self._check_ads()
        self._checkpoint()

    async def _segment(self, seq: int, t: float, path: Path) -> None:
        with self.tr.start_as_current_span("monitor.segment") as sp:
            sig = analyze(path, SEG)
            flags = sig.flags()
            sp.set_attributes({"seq": seq, "t": t, "flags": ",".join(sorted(flags)), "black_s": sig.black_s,
                               "freeze_s": sig.freeze_s, "silence_s": sig.silence_s})
        reading = {"seq": seq, "t": t, "black_s": round(sig.black_s, 2), "freeze_s": round(sig.freeze_s, 2),
                   "silence_s": round(sig.silence_s, 2), "flags": sorted(flags)}
        self.st["history"] = (self.st["history"] + [reading])[-6:]
        self.last_seq, self.now, self.st["last_seg_t"] = seq, max(self.now, t + SEG), t
        self.st["stall_periods"] = 0
        if "stall" in self.st["open"]:
            # segments are flowing again, but the stall is only over once they are healthy: a backup that
            # comes up black means the fix did not work, not that a new, separate incident started
            await self._observe("stall", bad=bool(flags), t=t, path=None,
                                extra={"segments_resumed_but_flagged": sorted(flags)} if flags else None)
            if flags:
                self._checkpoint()
                return
        for k in SEGMENT_KINDS:
            await self._observe(k, bad=k in flags, t=t, path=path)
        self._checkpoint()

    async def _check_stall(self) -> None:
        last = self.st["last_seg_t"]
        if last is None:
            return
        gap = self.now - (last + SEG)
        periods = int(gap // SEG)                # count missed segment periods, not polls: the live loop polls
        if periods >= 2 and periods > self.st.get("stall_periods", 0):      # several times per segment
            self.st["stall_periods"] = periods
            await self._observe("stall", bad=True, t=last + SEG, path=None, extra={"seconds_without_segments": round(gap, 2)})

    async def _check_ads(self) -> None:
        sched_p, cues_p = self.dir / "schedule.json", self.dir / "cues.jsonl"
        if not sched_p.exists():
            return
        sched = json.loads(sched_p.read_text())
        cues = [json.loads(l) for l in cues_p.read_text().splitlines()] if cues_p.exists() else []
        cued = {c["break_at"] for c in cues}
        for b in sched["ad_breaks"]:
            if b in self.st["breaks_done"] or self.now < b + sched["cue_tolerance_s"]:
                continue
            self.st["breaks_done"].append(b)
            if b not in cued:
                iid = self._open("missing_ad", float(b), {"scheduled_break_at": b, "tolerance_s": sched["cue_tolerance_s"],
                                                          "cues_seen_near": sorted(c for c in cued if abs(c - b) <= 60),
                                                          "checked_at": self.now})
                if iid:
                    await self._resolve("missing_ad")

    # ------------------------------------------------------------------ incident lifecycle
    async def _observe(self, kind: str, bad: bool, t: float, path: Path | None, extra: dict | None = None) -> None:
        o = self.st["open"].get(kind)
        if bad and o is None:
            ev = {"recent_segments": self.st["history"][-5:], **(extra or {})}
            if path is not None and self.thumbs:
                ev["thumbnail"] = self._thumb(path, kind, t)
            if self._open(kind, t, ev):
                await self._resolve(kind)
        elif bad and o is not None:
            o["clean"] = 0
            o["bad_since_pass"] += 1
            if (o["bad_since_pass"] >= self.retry_after and o["passes_wanted"] < self.max_passes
                    and not o.get("escalated")):
                inc = self.store.incident(o["id"])
                ev = dict(inc["evidence"])
                ev["recent_segments"] = self.st["history"][-5:]
                ev["still_failing_after_actions"] = True
                if extra:
                    ev.update(extra)
                self.store.update_incident(o["id"], evidence=ev)
                await self._resolve(kind)
        elif not bad and o is not None:
            o["clean"] += 1
            if o["clean"] >= self.clean_to_close:
                self._close(kind, t)

    def _open(self, kind: str, t: float, evidence: dict) -> str | None:
        iid = f"{self.channel}-{kind}-{int(t):06d}"
        evidence = {**evidence, "detected_at": self.now}
        with self.tr.start_as_current_span("incident.open") as sp:
            sp.set_attributes({"incident": iid, "kind": kind, "t": t})
            self.store.open_incident(iid, self.channel, kind, t, evidence)
        self.st["open"][kind] = {"id": iid, "clean": 0, "bad_since_pass": 0, "passes_wanted": 0, "passes_done": 0}
        self._checkpoint()
        return iid

    def _close(self, kind: str, t: float) -> None:
        o = self.st["open"].pop(kind)
        inc = self.store.incident(o["id"])
        status = "escalated" if o.get("escalated") else "resolved"
        self.store.update_incident(o["id"], closed_at=t, status=status if inc["status"] == "open" else inc["status"])
        with self.tr.start_as_current_span("incident.close") as sp:
            sp.set_attributes({"incident": o["id"], "kind": kind, "t": t, "status": status})

    async def _resolve(self, kind: str) -> None:
        o = self.st["open"][kind]
        if o["passes_done"] == o["passes_wanted"]:
            o["passes_wanted"] += 1
        self._checkpoint()                       # intent is durable before acting
        with self.tr.start_as_current_span("agent.resolve") as sp:
            sp.set_attributes({"incident": o["id"], "kind": kind, "pass": o["passes_wanted"],
                               "resolver": type(self.resolver).__name__})
            try:
                out = await self.resolver.resolve(o["id"])
            except Exception as e:                # the resolver must never take the monitor down
                sp.set_status(Status(StatusCode.ERROR, str(e)))
                out = {"actions": [], "error": str(e)}
            sp.set_attributes({"actions": ",".join(out.get("actions", [])), "cost_usd": out.get("cost_usd", 0.0),
                               "llm_calls": out.get("llm_calls", 0), "input_tokens": out.get("input_tokens", 0),
                               "output_tokens": out.get("output_tokens", 0)})
        o["passes_done"] = o["passes_wanted"]
        o["bad_since_pass"] = 0
        acts = [a["tool"] for a in self.store.actions(o["id"])]
        if "escalate_to_human" in acts:
            o["escalated"] = True
            if kind == "missing_ad":             # nothing to watch: handed over to ad ops
                self.st["open"].pop(kind)
                self.store.update_incident(o["id"], closed_at=self.now, status="escalated")
        self._checkpoint()

    # ------------------------------------------------------------------ helpers
    def _thumb(self, path: Path, kind: str, t: float) -> str:
        out = self.dir / "thumbs" / f"{kind}-{int(t):06d}.jpg"
        out.parent.mkdir(exist_ok=True)
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", "1", "-i", str(path),
                        "-frames:v", "1", "-vf", "scale=160:-1", str(out)], check=False)
        return str(out.relative_to(self.dir))

    def _checkpoint(self) -> None:
        self.store.save_checkpoint(self.channel, self.last_seq, self.now, self.st)
