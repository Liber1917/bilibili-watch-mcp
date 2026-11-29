# -*- coding: utf-8 -*-
"""Offline unit tests: no network access. CI-safe."""
import asyncio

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
    assert sorted(tools) == ["search_videos", "watch_video"]


def test_compact_srt_merges_one_line_per_minute(tmp_path):
    p = tmp_path / "a.srt"
    p.write_text(
        "1\n00:00:00,100 --> 00:00:01,400\n同一张显卡\n\n"
        "2\n00:00:01,400 --> 00:00:02,870\n同一个模型\n\n"
        "3\n00:01:02,000 --> 00:01:03,000\n左边用最朴素的方式跑推理\n",
        encoding="utf-8")
    assert core.compact_srt(str(p)) == "[0:00] 同一张显卡同一个模型\n[1:00] 左边用最朴素的方式跑推理"
