# -*- coding: utf-8 -*-
"""Offline unit tests: no network access. CI-safe."""
import asyncio
import os
import subprocess

import pytest

from bilibili_watch_mcp import core


def test_fmt_ts_string_passthrough():
    # Bilibili search API returns duration as "MM:SS" strings
    assert core.fmt_ts("23:42") == "23:42"
    assert core.fmt_ts("1:02:03") == "1:02:03"


def test_fmt_ts_seconds():
    assert core.fmt_ts(142) == "2:22"
    assert core.fmt_ts(3723) == "1:02:03"


def test_fmt_ts_garbage_is_safe():
    assert core.fmt_ts(None) == "None"
    assert core.fmt_ts("abc") == "abc"


def test_parse_video_id_extracts_bv():
    assert core.parse_video_id("BV1GJ411x7h7") == "BV1GJ411x7h7"
    assert core.parse_video_id("https://www.bilibili.com/video/BV1GJ411x7h7?p=1") == "BV1GJ411x7h7"
    assert core.parse_video_id("看看这个 https://b23.tv/BV1GJ411x7h7 吧") == "BV1GJ411x7h7"


def test_parse_video_id_rejects_garbage():
    with pytest.raises(ValueError):
        core.parse_video_id("not a bilibili link")


def test_wbi_sign_shape():
    signed = core._wbi_sign({"keyword": "x"}, "a" * 32)
    assert "wts" in signed and "w_rid" in signed
    assert len(signed["w_rid"]) == 32  # md5 hex


def test_server_registers_two_tools():
    from bilibili_watch_mcp import server as srv

    async def _go():
        res = await srv.server.list_tools()
        return [t.name for t in res] if isinstance(res, list) else [t.name for t in res.tools]

    tools = asyncio.run(_go())
    assert sorted(tools) == ["list_creator_videos", "search_videos", "watch_video"]


def test_compact_srt_merges_one_line_per_minute(tmp_path):
    p = tmp_path / "a.srt"
    p.write_text(
        "1\n00:00:00,100 --> 00:00:01,400\n同一张显卡\n\n"
        "2\n00:00:01,400 --> 00:00:02,870\n同一个模型\n\n"
        "3\n00:01:02,000 --> 00:01:03,000\n左边用最朴素的方式跑推理\n",
        encoding="utf-8")
    assert core.compact_srt(str(p)) == "[0:00] 同一张显卡同一个模型\n[1:00] 左边用最朴素的方式跑推理"


def test_space_card_numbers():
    # play counts on a creator's space page come as plain numbers or with 万
    assert core._count("8132") == 8132
    assert core._count("1.2万") == 12000
    assert core._count("49.2万") == 492000
    assert core._count("") is None
    assert core._seconds("07:17") == 437
    assert core._seconds("1:02:03") == 3723
    assert core._seconds("") is None
    assert core._seconds("many") is None


def test_space_card_falls_back_to_text():
    # selectors may miss the title or duration; recover them from the card text
    card = {"bvid": "BV1GJ411x7h7", "title": "", "play": "", "length": "",
            "text": "8132 31 07:17 这是一段足够长的视频标题文字 2026-10-29"}
    got = core._clean_card(card)
    assert got["title"] == "这是一段足够长的视频标题文字"
    assert got["play"] == 8132 and got["length"] == 437
    # when the selectors worked, the text is not consulted
    card = {"bvid": "BV1GJ411x7h7", "title": "标题", "play": "5", "length": "01:00", "text": "x"}
    assert core._clean_card(card)["length"] == 60


def test_uniform_frame_fallback_is_interval_midpoint():
    # only used when ffmpeg reported no timestamps: frame i sits in the middle of interval i
    got = [core._uniform_frame_sec(i, 6, 169) for i in range(1, 7)]
    assert got == pytest.approx([14.1, 42.25, 70.4, 98.6, 126.75, 154.9], abs=0.06)


def test_uniform_frames_report_real_timestamps(tmp_path):
    # a synthetic 10 s clip, one sample every 5 s -> the frames at 0 s and 5 s
    ff = core.ffmpeg_exe()
    vid = tmp_path / "clip.mp4"
    subprocess.run([core.ffmpeg_exe(), "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=duration=10:size=320x180:rate=30", "-pix_fmt", "yuv420p", str(vid)],
                   check=True, capture_output=True)
    files, times = core._uniform_frames(str(vid), str(tmp_path), 5.0, ff)
    assert [os.path.basename(f) for f in files] == ["uniform_001.jpg", "uniform_002.jpg"]
    assert [round(t, 2) for t in times] == [0.0, 5.0]
    # a second run with fewer frames must not leave the old ones behind
    files, _ = core._uniform_frames(str(vid), str(tmp_path), 4.0, ff)
    assert len(files) == 3


def test_scene_frames_are_extracted(tmp_path):
    # a hard cut between two flat colours is a scene change; ffmpeg 9 has no -vsync any more
    ff = core.ffmpeg_exe()
    vid = tmp_path / "cut.mp4"
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", "color=white:size=320x180:rate=30:duration=2",
                    "-f", "lavfi", "-i", "color=black:size=320x180:rate=30:duration=2",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0", "-pix_fmt", "yuv420p", str(vid)],
                   check=True, capture_output=True)
    out = tmp_path / "frames"
    os.makedirs(out)
    files, times = core._scene_frames(str(vid), str(out), 12, ff)
    assert [os.path.basename(p) for p in files] == ["scene_001.jpg"]
    assert [round(t, 2) for t in times] == [2.0]
    # with a minimum gap, cuts closer than that are skipped (budget no longer all on the intro)
    files, times = core._scene_frames(str(vid), str(out), 12, ff, gap=10.0)
    assert len(files) == 1 and round(times[0], 2) == 2.0


def test_scene_gap_spreads_frames_over_long_video(tmp_path):
    # 3 hard cuts at 2 s, 4 s, 6 s; a 3 s gap keeps 2 s and 6 s (the cut at 4 s is skipped)
    ff = core.ffmpeg_exe()
    vid = tmp_path / "cuts.mp4"
    parts, fc = [], []
    for i, c in enumerate(["white", "black", "white", "black"]):
        parts += ["-f", "lavfi", "-i", f"color={c}:size=160x90:rate=30:duration=2"]
        fc.append(f"[{i}:v]")
    subprocess.run([ff, "-v", "error", "-y", *parts, "-filter_complex", "".join(fc) + "concat=n=4:v=1:a=0",
                    "-pix_fmt", "yuv420p", str(vid)], check=True, capture_output=True)
    files, times = core._scene_frames(str(vid), str(tmp_path), 12, ff, gap=3.0)
    assert [round(t, 2) for t in times] == [2.0, 6.0]


def _res(**over):
    res = {"title": "t", "up": "u", "duration": 169, "bvid": "BV1", "out_dir": "x",
           "subtitle_files": [], "subtitle_text": "", "danmaku_n": 0,
           "sprite_files": [], "sprite_total_cells": None,
           "frame_files": [], "frame_times": []}
    res.update(over)
    return res


def test_report_sprite_cells_when_counted():
    from bilibili_watch_mcp import server as srv

    text = srv._render(_res(sprite_files=["a.jpg"], sprite_total_cells=22))
    assert "1 jpg, 22 cells, cell k ~= k*169/22s" in text


def test_report_sprite_cells_unknown_has_no_zero_division():
    from bilibili_watch_mcp import server as srv

    text = srv._render(_res(sprite_files=["a.jpg"], sprite_total_cells=None))
    assert "0 cells" not in text and "/0s" not in text
    assert "cell count unknown" in text


def _grid_jpg(path, cells, cols=2, cell=20):
    """A sprite-like grid image; `cells` lists cell brightness in order (0 = black)."""
    rows = len(cells) // cols
    boxes = []
    for k, v in enumerate(cells):
        if v:
            boxes.append(f"drawbox=x={(k % cols) * cell}:y={(k // cols) * cell}:w={cell}:h={cell}"
                         f":color=0x{v:02x}{v:02x}{v:02x}:t=fill")
    vf = ",".join(boxes) or "null"
    subprocess.run([core.ffmpeg_exe(), "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"color=black:s={cols * cell}x{rows * cell}", "-vf", vf,
                    "-frames:v", "1", str(path)], check=True, capture_output=True)


def test_count_sprite_cells_skips_trailing_black(tmp_path):
    a, b = tmp_path / "s1.jpg", tmp_path / "s2.jpg"
    _grid_jpg(a, [200, 30, 0, 200])  # a black shot in the middle is not a gap
    _grid_jpg(b, [200, 0, 0, 0])
    assert core._count_sprite_cells([str(a), str(b)], 2, 2) == 5
    assert core._count_sprite_cells([str(b)], 2, 2) == 1
