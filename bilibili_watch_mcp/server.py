# -*- coding: utf-8 -*-
"""
server.py — MCP server (stdio)。

三个工具:
  watch_video          拉取一个视频的可读材料: 元数据/字幕全文/弹幕/sprite关键帧拼图/可选高清抽帧
  search_videos        免登录站内搜索
  list_creator_videos  列出一位 UP 主的全部投稿(需要带调试端口的浏览器)

运行: python -m bilibili_watch_mcp.server   (或安装后命令 bilibili-watch-mcp)
环境: BILI_SESSDATA(可选,解锁AI字幕)  BILI_WATCH_OUT(产出目录,默认 ./bili_watch_out)
      BILI_CDP_PORT(可选,浏览器调试端口,默认 9222)
"""
import json
import os

from mcp.server.mcpserver import MCPServer

from . import core

server = MCPServer(
    "bilibili-watch",
    instructions=(
        "Fetch Bilibili video materials for comprehension. "
        "Typical flow: search_videos(keyword) -> pick a bvid -> watch_video(bvid). "
        "To cover everything one creator uploaded: list_creator_videos(mid) first. "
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
        total = res.get("sprite_total_cells") or 0
        dur = res["duration"] or 0
        if total:
            lines.append(
                f"sprite contact sheets ({len(res['sprite_files'])} jpg, {total} cells, "
                f"cell k ~= k*{dur}/{total:.0f}s):")
        else:
            lines.append(f"sprite contact sheets ({len(res['sprite_files'])} jpg; "
                         "cell count unknown, look at the sheet to see where frames end):")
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


@server.tool()
def list_creator_videos(mid: str, limit: int = 100, max_pages: int = 60) -> str:
    """List everything one creator has uploaded: BV id, title, plays, duration.
    Newest first. The full list is also saved as a JSON file.

    Args:
        mid: the creator's numeric id, from their space page URL
            (https://space.bilibili.com/<mid>). Not the display name.
        limit: how many entries to show inline. 0 shows all. The saved JSON
            file always has every entry found.
        max_pages: safety cap on how many times to click "next page".

    Requires a debug-enabled browser window to be open (see README,
    Authentication). It pages through the creator's space like a human would,
    about 5 seconds per page, so a few hundred videos take a minute or two.
    Direct calls to the upload-list API get blocked; this reads the rendered
    page instead and stops if verification is demanded.
    """
    mid = str(mid).strip()
    if not mid.isdigit():
        return f"ERROR: mid must be numeric, got {mid!r}. Take it from https://space.bilibili.com/<mid>"
    try:
        state = core.list_creator_videos(mid, max_pages=max_pages)
    except Exception as e:
        return f"ERROR: {e}"
    videos = state["videos"]
    out_root = os.environ.get("BILI_WATCH_OUT") or "./bili_watch_out"
    os.makedirs(out_root, exist_ok=True)
    path = os.path.abspath(os.path.join(out_root, f"creator_{mid}.json"))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    head = f"# creator {mid}: page says {state['total']} videos, read {len(videos)}"
    if state.get("stopped"):
        head += f" (stopped early: {state['stopped']})"
    lines = [head, f"full list saved to: {path}", ""]
    shown = videos if limit <= 0 else videos[:limit]
    if len(shown) < len(videos):
        lines.append(f"showing first {len(shown)} of {len(videos)}; "
                     "read the saved file or raise limit to see the rest")
    lines.append("bvid | plays | length | title")
    for v in shown:
        length = core.fmt_ts(v["length"]) if v.get("length") else "?"
        plays = v["play"] if v.get("play") is not None else "?"
        lines.append(f"{v['bvid']} | {plays} | {length} | {v['title']}")
    return "\n".join(lines)


def main():
    server.run()  # stdio


if __name__ == "__main__":
    main()
