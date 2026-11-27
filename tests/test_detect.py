import pytest

from channelwatch.detect import analyze
from channelwatch.hls import read_playlist
from channelwatch.playout import from_pdt, pdt, render

CASES = {"normal": set(), "black": {"black"}, "freeze": {"freeze"}, "silence": {"silence"},
         # hard negatives: must not be flagged
         "dark_scene": set(), "quiet_audio": set(), "ticker_slide": set(), "fade": set()}


@pytest.mark.parametrize("kind,flags", CASES.items())
def test_detector_flags(tmp_path, kind, flags):
    p = tmp_path / f"{kind}.ts"
    render(kind, p, 10.0)
    assert analyze(p).flags() == flags


def test_fade_is_measured_but_below_threshold(tmp_path):
    p = tmp_path / "f.ts"
    render("fade", p, 0)
    s = analyze(p)
    assert 0.5 <= s.black_s <= 1.0 and s.flags() == set()


def test_program_date_time_roundtrip(tmp_path):
    assert from_pdt(pdt(1234.5)) == 1234.5
    (tmp_path / "index.m3u8").write_text("#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:7\n"
                                         f"#EXT-X-PROGRAM-DATE-TIME:{pdt(14)}\n#EXTINF:2.000,\nseg000007.ts\n"
                                         f"#EXT-X-PROGRAM-DATE-TIME:{pdt(16)}\n#EXTINF:2.000,\nseg000008.ts\n")
    assert read_playlist(tmp_path / "index.m3u8") == [(7, 14.0, "seg000007.ts"), (8, 16.0, "seg000008.ts")]
