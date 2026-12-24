"""2.0: episode matching, pairing by hand, presets, result check, sync scoring. No MKVToolNix or alass needed."""
import pytest

from zerostudio import sync
from zerostudio.batch import Rules, episode_info, match_subtitles, plan_episode
from zerostudio.commands import compare_result, expected_result
from zerostudio.mediainfo import MediaFile, Track
from zerostudio.settings import Settings


@pytest.mark.parametrize("name,info", [
    ("Show.S01E01-E02.mkv", (1, (1, 2))), ("Show.S01E01E02.mkv", (1, (1, 2))), ("Show.S01E01-E03.mkv", (1, (1, 2, 3))),
    ("Show.S01E02-1080p.mkv", (1, (2,))), ("Show S01E01 - 24 Hours.mkv", (1, (1,))), ("Show S2 - 05.mkv", (2, (5,))),
    ("Show.2024.01.15.mkv", (2024, (115,))), ("Season 2/Show - 05.mkv", (2, (5,))), ("[G] Show - 1071v2 [1080p].mkv", (0, (1071,))),
    ("Movie - 1999.mkv", None), ("Se7en.mkv", None), ("Subs/Show.S01E03.1080p/2_English.srt", (1, (3,))),
])
def test_episode_info(name, info):
    assert episode_info(name) == info


def test_double_episodes_match():
    eps = ["S.S01E01-E02.mkv", "S.S01E03.mkv"]
    got, left = match_subtitles(eps, ["S.S01E01-E02.bg.srt", "S.S01E03.bg.srt", "S.S01E02.srt"])
    assert got == {eps[0]: ["S.S01E01-E02.bg.srt"], eps[1]: ["S.S01E03.bg.srt"]} and left == ["S.S01E02.srt"]


def test_manual_pairing_wins():
    eps = ["S.S01E01.mkv", "S.S01E02.mkv"]
    subs = ["S.S01E01.srt", "S.S01E02.srt", "odd.srt"]
    got, left = match_subtitles(eps, subs, {"odd.srt": eps[1], "S.S01E01.srt": ""})
    assert got == {eps[0]: [], eps[1]: ["S.S01E02.srt", "odd.srt"]} and left == ["S.S01E01.srt"]
    assert match_subtitles(eps[:1], ["S.S01E01.srt"], {"S.S01E01.srt": "gone.mkv"})[0] == {eps[0]: ["S.S01E01.srt"]}


def _episode():
    return MediaFile("e.mkv", is_matroska=True, duration_ns=int(60e9), chapters=3, tracks=[
        Track(0, "video", "AVC"), Track(1, "audio", "AC-3", language="eng"), Track(2, "audio", "AC-3", language="ger")])


def test_synced_copy_is_muxed():
    sub = MediaFile("e.srt", tracks=[Track(0, "subtitles", "SubRip/SRT", props={"text_subtitles": True})])
    spec, summ = plan_episode(_episode(), [("e.srt", sub)], Rules(), "o.mkv", synced={"e.srt": ("fixed.srt", "+2.4 s")})
    assert spec["inputs"][1]["path"] == "fixed.srt" and "charset" not in spec["inputs"][1]["tracks"][0]
    x = summ["tracks"][-1]
    assert (x["path"], x["synced"], x["language"]) == ("e.srt", "+2.4 s", "bul")


def test_result_check():
    ep = _episode()
    spec, _ = plan_episode(ep, [], Rules(), "o.mkv")
    want = expected_result(spec, {"e.mkv": ep})
    assert want == {"tracks": [["video", "und"], ["audio", "eng"]], "duration_ns": int(60e9), "chapters": True}
    good = MediaFile("o.mkv", duration_ns=int(59.5e9), chapters=3, tracks=ep.tracks[:2])
    assert compare_result(want, good) == []
    bad = MediaFile("o.mkv", duration_ns=int(30e9), tracks=ep.tracks[:1])
    assert [p.split(":")[0].split(" (")[0] for p in compare_result(want, bad)] == [
        "missing", "shorter than the source", "chapters are missing"]
    assert expected_result(dict(spec, split="size:1G"), {}) == {}


def test_presets():
    s = Settings()
    assert s.current_preset() == "BG + EN"
    s.batch_sub_keep = "bul"
    assert s.current_preset() == ""
    s.batch_presets["Mine"] = s.rules_dict()
    s.apply_preset("BG + EN, clean")
    assert s.batch_drop_sdh and s.batch_sub_keep == "bul, eng"
    s.apply_preset("Mine")
    assert (s.batch_drop_sdh, s.batch_sub_keep, s.current_preset()) == (False, "bul", "Mine")


ROWS = [(i * 7000 + (i * i * 37) % 3000 + 2000, i * 7000 + (i * i * 37) % 3000 + 4500) for i in range(100)]


def test_match_score_and_shift_text():
    late = [(a + 2400, b + 2400) for a, b in ROWS]
    assert sync.match_score(ROWS, ROWS) > 0.99 > 0.4 > sync.match_score(ROWS, late)
    assert sync.describe(late, ROWS) == ("-2.4 s", 2400, 1)
    fps = [(int(a * 25 / 23.976), int(b * 25 / 23.976)) for a, b in ROWS]
    assert "other frame rate" in sync.describe(fps, ROWS)[0]
    split = [(a + (0 if i < 50 else 30000), b + 30000) for i, (a, b) in enumerate(ROWS)]
    assert sync.describe(split, ROWS)[0] == "2 parts: +0.0 s, -30.0 s"


def test_lines_before_start_are_dropped():
    text = "1\n00:00:01,000 --> 00:00:02,000\nrecap\n\n2\n00:01:05,000 --> 00:01:06,000\nhi\n\nthere\n\n"
    before, after = sync.timings(text), [(0, 1000), (5000, 6000)]
    assert sync.drop_lines_before_start(text, before, after) == "2\n00:01:05,000 --> 00:01:06,000\nhi\n\nthere\n\n"
