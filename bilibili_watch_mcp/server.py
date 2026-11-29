# -*- coding: utf-8 -*-
"""
server.py — MCP server (stdio)。

两个工具:
  watch_video    拉取一个视频的可读材料: 元数据/字幕全文/弹幕/sprite关键帧拼图/可选高清抽帧
  search_videos  免登录站内搜索

运行: python -m bilibili_watch_mcp.server   (或安装后命令 bilibili-watch-mcp)
环境: BILI_SESSDATA(可选,解锁AI字幕)  BILI_WATCH_OUT(产出目录,默认 ./bili_watch_out)
"""
import os

from mcp.server.mcpserver import MCPServer

from . import core

server = MCPServer(
    "bilibili-watch",
    instructions=(
        "Fetch Bilibili video materials for comprehension. "
        "Typical flow: search_videos(keyword) -> pick a bvid -> watch_video(bvid). "
        "watch_video returns subtitle text inline plus file paths for images; "
        "use your file-read tool on those paths to see frames. "
        "For lecture/PPT videos read subtitles first. "
        "For hands-on demos: locate time ranges on the sprite contact sheet, "
        "then read nearby frames/*.jpg (854px, screen text readable). "
        "Please keep request volume low; this talks to Bilibili as a guest client."
    ),
)


def _render(res) -> str:
    lines = [
        f"# {res['title']}",
        f"UP: {res['up']} | duration: {core.fmt_ts(res['duration'])} | BV: {res['bvid']}",
        f"out dir: {res['out_dir']}",
        "",
    ]
    if res["subtitle_files"]:
        lines.append(f"subtitles: {', '.join(res['subtitle_files'])}")
        lines.append("--- subtitle text ---")
        lines.append(res["subtitle_text"] or "(empty)")
        lines.append("--- end subtitle ---")
    else:
        lines.append(
            "subtitles: none (set BILI_SESSDATA env for AI subtitles, or the video has no CC)")
    lines.append(f"danmaku: {res['danmaku_n']} comments -> danmaku.txt")
    if res["sprite_files"]:
        total = res["sprite_total_cells"] or 0
        dur = res["duration"] or 0
        lines.append(
            f"sprite contact sheets ({len(res['sprite_files'])} jpg, {total} cells, "
            f"cell k ~= k*{dur}/{total:.0f}s):")
        lines += [f"  {p}" for p in res["sprite_files"]]
    if res["frame_files"]:
        lines.append(f"hi-res frames ({len(res['frame_files'])} jpg, 854px):")
        lines += [f"  {t}" for t in res["frame_times"]]
    lines += [
        "",
        "reading path: lectures -> read subtitle text above; "
        "hands-on demos -> find the time range on sprite sheets, then read nearby frames/*.jpg",
    ]
    return "\n".join(lines)


@server.tool()
def watch_video(video: str, with_frames: bool = False, max_frames: int = 12,
                subtitle_max_chars: int = 200000) -> str:
    """Fetch materials of a Bilibili video for comprehension: metadata, subtitle text,
    danmaku, sprite keyframe contact sheets, and optional hi-res frames.

    Args:
        video: BV id or full Bilibili video URL, e.g. "BV1GJ411x7h7".
        with_frames: also download a low-quality stream and extract frames
            (uniform samples + scene cuts, 854px wide; screen text is readable).
            Use for hands-on/coding-demo videos. Slower (downloads video stream).
        max_frames: frame budget for the with_frames mode.
        subtitle_max_chars: char budget for inline subtitle text.

    Returns a text report: metadata, inline subtitle text, and absolute file paths
    (read images with your file-read tool).
    """
    try:
        res = core.fetch_materials(video, with_frames=with_frames,
                                   max_frames=max_frames,
                                   subtitle_max_chars=subtitle_max_chars)
    except Exception as e:
        return (f"ERROR: {e}\n"
                "Hints: check the BV id; if fetching fails repeatedly the endpoint "
                "may be rate-limited — wait a while, or open the video in a browser "
                "and copy its BV/URL. AI subtitles need the BILI_SESSDATA env var.")
    return _render(res)


@server.tool()
def search_videos(keyword: str, limit: int = 10) -> str:
    """Search Bilibili videos without login. Returns title / BV id / uploader /
    duration / plays. Feed a BV id into watch_video next. Keep keywords specific
    and volume low (guest client, rate-limited)."""
    try:
        items = core.search_videos(keyword, limit=limit)
    except Exception as e:
        return f"SEARCH FAILED: {e}"
    if not items:
        return f"no results for {keyword!r}"
    out = [f"# search: {keyword} ({len(items)} results)"]
    for i, it in enumerate(items, 1):
        out.append(f"{i}. [{it['bvid']}] {it['title']}")
        out.append(f"   UP: {it['up']} | {it['duration']} | plays: {it['plays']}")
        if it["desc"]:
            out.append(f"   {it['desc']}")
    out.append("next: watch_video(bvid)")
    return "\n".join(out)


def main():
    server.run()  # stdio


if __name__ == "__main__":
    main()
