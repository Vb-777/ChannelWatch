"""Minimal live-HLS playlist reader: (sequence number, programme time, file) for each segment."""
from __future__ import annotations

from pathlib import Path

from .playout import from_pdt


def read_playlist(path: Path) -> list[tuple[int, float, str]]:
    if not path.exists():
        return []
    seq, t, out = 0, None, []
    for line in path.read_text().splitlines():
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            seq = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            t = from_pdt(line.split(":", 1)[1])
        elif line and not line.startswith("#"):
            out.append((seq, t, line))
            seq += 1
            t = None
    return out
