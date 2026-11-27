"""Simulated playout: renders the channel as a live HLS stream (2-second MPEG-TS segments and a
sliding-window m3u8 playlist) with FFmpeg, plus SCTE-35-style cue events for ad breaks.

It obeys the control plane: once an operator (or agent) switches to the backup feed or restarts
the encoder, the next segments come out accordingly, so fixes close the loop for real.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
from pathlib import Path

from .scenario import SEG, Scenario
from .state import Store

W, H, FPS = 480, 270, 25
EPOCH = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)      # channel clock t=0 maps to this wall time


def pdt(t: float) -> str:
    return (EPOCH + dt.timedelta(seconds=t)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def from_pdt(s: str) -> float:
    return (dt.datetime.fromisoformat(s.replace("Z", "+00:00")) - EPOCH).total_seconds()

VIDEO = {
    "normal": "testsrc2=size={W}x{H}:rate={FPS}",
    "dark_scene": "testsrc2=size={W}x{H}:rate={FPS},eq=brightness=-0.45",
    "black": "color=c=black:size={W}x{H}:rate={FPS}",
    "fade": "testsrc2=size={W}x{H}:rate={FPS},drawbox=enable='between(t\\,0.6\\,1.4)':color=black:t=fill",
    "freeze": "testsrc2=size={W}x{H}:rate={FPS},trim=end_frame=1,loop=loop=-1:size=1:start=0,setpts=N/{FPS}/TB",
}
TICKER = ("testsrc2=size={W}x{H}:rate={FPS},trim=end_frame=1,loop=loop=-1:size=1:start=0,setpts=N/{FPS}/TB[bg];"
          "color=c=white:size=120x40:rate={FPS}[box];[bg][box]overlay=x='mod(t*120\\,{W})':y={H}-40")
AUDIO = {"normal": "sine=frequency=440:sample_rate=48000", "silence": "anullsrc=r=48000:cl=mono",
         "quiet_audio": "sine=frequency=440:sample_rate=48000,volume=0.1"}


def render(kind: str, path: Path, offset: float) -> None:
    fmt = dict(W=W, H=H, FPS=FPS)
    if kind == "ticker_slide":
        v = TICKER.format(**fmt)
    else:
        v = VIDEO.get(kind, VIDEO["normal"]).format(**fmt)
    a = AUDIO.get(kind, AUDIO["normal"])
    graph = f"{v},trim=duration={SEG},setpts=PTS-STARTPTS+{offset}/TB[v];{a},atrim=duration={SEG},asetpts=PTS-STARTPTS+{offset}/TB[a]"
    tmp = path.with_suffix(".part")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-filter_complex", graph,
                    "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast", "-g", str(FPS * 2),
                    "-c:a", "aac", "-b:a", "64k", "-f", "mpegts", str(tmp)],
                   check=True)
    os.replace(tmp, path)       # atomic: a reader never sees a half-written segment


class Playout:
    def __init__(self, scenario: Scenario, out_dir: Path, store: Store, channel: str = "ch1", window: int = 6):
        self.sc, self.dir, self.store, self.channel, self.window = scenario, Path(out_dir), store, channel, window
        self.dir.mkdir(parents=True, exist_ok=True)
        self.seq = 0
        self.times: dict[int, float] = {}
        self.truth: list[dict] = []
        (self.dir / "schedule.json").write_text(json.dumps({"channel": channel, "segment_s": SEG,
                                                            "ad_breaks": scenario.ad_breaks, "cue_tolerance_s": 4.0}))

    def step(self, t: float) -> dict | None:
        """Produce the segment for time t (or nothing during a stall). Returns what was rendered."""
        ctl = self.store.control(self.channel)
        on_backup = ctl["on_backup"]
        if on_backup and self.sc.kind_at(t, False, ctl["encoder_restarted_at"]) not in ("black", "stall"):
            self.store.set_control(self.channel, on_backup=0)      # primary restored: automatic failback
            on_backup = False
        kind = self.sc.kind_at(t, on_backup, ctl["encoder_restarted_at"])
        rec = {"t": t, "kind": kind, "on_backup": on_backup}
        # ad cues: a scheduled break gets a cue unless the scenario suppresses it (and only on primary)
        late = self.sc.late_breaks()
        for b in self.sc.ad_breaks:
            at = b + 2.0 if b in late else b
            if t <= at < t + SEG and (on_backup or b not in self.sc.suppressed_breaks()):
                with open(self.dir / "cues.jsonl", "a") as f:
                    f.write(json.dumps({"type": "splice_insert", "break_at": b, "pts": b, "duration": 30}) + "\n")
        if kind == "stall":
            self.truth.append(rec)
            return None
        name = f"seg{self.seq:06d}.ts"
        render(kind, self.dir / name, t)
        rec.update(seq=self.seq, file=name)
        self.times[self.seq] = t
        self.truth.append(rec)
        self.seq += 1
        self._playlist()
        return rec

    def _playlist(self) -> None:
        first = max(0, self.seq - self.window)
        lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{int(SEG)}", f"#EXT-X-MEDIA-SEQUENCE:{first}"]
        for s in range(first, self.seq):
            lines += [f"#EXT-X-PROGRAM-DATE-TIME:{pdt(self.times[s])}", f"#EXTINF:{SEG:.3f},", f"seg{s:06d}.ts"]
        tmp = self.dir / "index.m3u8.part"
        tmp.write_text("\n".join(lines) + "\n")
        os.replace(tmp, self.dir / "index.m3u8")
