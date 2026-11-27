"""Why the detector thresholds are what they are: run the hard negatives (and the real faults) through
the tuned settings and through looser 'naive' ones, and count false alarms."""
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from channelwatch import detect  # noqa: E402
from channelwatch.playout import render  # noqa: E402

SETTINGS = {
    "tuned": ("blackdetect=d=0.5:pix_th=0.10,freezedetect=n=-60dB:d=1", "silencedetect=n=-50dB:d=1", 0.5),
    "naive": ("blackdetect=d=0.5:pix_th=0.15,freezedetect=n=-40dB:d=1", "silencedetect=n=-35dB:d=1", 0.3),
}
KINDS = {"black": {"black"}, "freeze": {"freeze"}, "silence": {"silence"}, "normal": set(),
         "dark_scene": set(), "quiet_audio": set(), "ticker_slide": set(), "fade": set()}
out = {}
with tempfile.TemporaryDirectory() as d:
    for k in KINDS:
        render(k, Path(d) / f"{k}.ts", 0)
    for name, (vf, af, share) in SETTINGS.items():
        detect.VF, detect.AF = vf, af
        rows = {}
        for k, want in KINDS.items():
            got = detect.analyze(Path(d) / f"{k}.ts").flags(share)
            rows[k] = {"flags": sorted(got), "correct": got == want}
        out[name] = rows
print(json.dumps(out, indent=1))
(Path(__file__).resolve().parents[1] / "results" / "threshold_ablation.json").write_text(json.dumps(out, indent=1))
