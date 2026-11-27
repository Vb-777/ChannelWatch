"""Per-segment signal checks with FFmpeg's own detectors: blackdetect, freezedetect, silencedetect.

Thresholds were chosen so the hard negatives pass: a dark scene (mean luma about 29/255) is not
black, quiet audio (about -41 dBFS) is not silence, and a still slide with a moving ticker is not
frozen."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

VF = "blackdetect=d=0.5:pix_th=0.10,freezedetect=n=-60dB:d=1"
AF = "silencedetect=n=-50dB:d=1"


@dataclass
class Signals:
    black_s: float
    freeze_s: float
    silence_s: float
    duration: float

    def flags(self, min_share: float = 0.5) -> set[str]:
        out = set()
        if self.black_s >= min_share * self.duration:
            out.add("black")
        elif self.freeze_s >= min_share * self.duration:     # a black picture is also "frozen": report it once
            out.add("freeze")
        if self.silence_s >= min_share * self.duration:
            out.add("silence")
        return out


def _intervals(text: str, kind: str, total: float) -> float:
    starts = [float(x) for x in re.findall(rf"{kind}_start: ?([0-9.]+)", text)]
    ends = [float(x) for x in re.findall(rf"{kind}_end: ?([0-9.]+)", text)]
    tot = 0.0
    for i, s in enumerate(starts):
        e = ends[i] if i < len(ends) else total     # an interval still open at the end of the segment
        tot += max(0.0, e - s)
    return min(tot, total)


def analyze(path: Path, duration: float = 2.0) -> Signals:
    p = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-copyts", "-i", str(path), "-vf", VF, "-af", AF,
                        "-f", "null", "-"], capture_output=True, text=True)
    text = p.stderr
    # timestamps are absolute (copyts); rebase to the segment's first timestamp
    base = 0.0
    m = re.search(r"start: ([0-9.]+)", text)
    if m:
        base = float(m.group(1))
    rebased = re.sub(r"(_(?:start|end): ?)([0-9.]+)", lambda mm: f"{mm.group(1)}{max(0.0, float(mm.group(2)) - base):.4f}", text)
    return Signals(_intervals(rebased, "black", duration), _intervals(rebased, "freeze", duration),
                   _intervals(rebased, "silence", duration), duration)
