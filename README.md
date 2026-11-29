# bilibili-watch-mcp

An MCP server that turns Bilibili videos into **agent-readable materials**:
subtitle text, danmaku (bullet comments), sprite keyframe contact sheets, and
optional hi-res frames. Built for tool-using agents (Claude Code, Cline, etc.)
that need to *understand* a video, not download it.

**Bilibili 视频 → agent 可读材料** 的 MCP server：字幕全文、弹幕、进度条关键帧拼图、可选高清抽帧。给 Claude Code 这类工具型 agent 提供"看懂视频"的能力。

## Why this exists

- Most Bilibili MCP servers only expose search/metadata. The ones that expose
  subtitles depend on `bilibili-api-python`, which was taken down by a legal
  notice in 2026 and is unmaintained. This project's fetching is built on
  **yt-dlp** (actively maintained, quick to follow Bilibili's anti-bot changes)
  plus two signature-free endpoints for danmaku and sprite sheets — no dead
  dependencies.
- The sprite contact sheet trick: one request returns Bilibili's own progress-bar
  preview thumbnails covering the whole video — no login, no video download.
  Good for coarse "where am I in this video" localization. Hi-res frames (854px)
  make on-screen code / slide text readable.

## Tools

| Tool | What it does |
|---|---|
| `search_videos(keyword, limit)` | Login-free site search. Returns BV id, title, uploader, duration, plays. |
| `watch_video(video, with_frames, max_frames, subtitle_max_chars)` | Fetch one video: metadata + subtitle text inline + danmaku + sprite sheets. `with_frames=True` additionally downloads a low-quality stream and extracts uniform frames + scene-cut frames (854px), then deletes the video. |

`video` accepts a BV id or a full URL. AI-generated subtitles require the
account cookie (see `BILI_SESSDATA` below); CC subtitles and everything else
work login-free.

## Install

```bash
pip install bilibili-watch-mcp        # or: uvx bilibili-watch-mcp
```

Runtime dependencies (`requests`, `yt-dlp`, `imageio-ffmpeg`, `mcp`) are pulled
in automatically. No ffmpeg installation needed — `imageio-ffmpeg` ships a
static binary.

## Configure your client

Claude Code:

```bash
claude mcp add bilibili-watch -- bilibili-watch-mcp
```

Or `.mcp.json` / `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "bilibili-watch": {
      "command": "bilibili-watch-mcp",
      "env": {
        "BILI_SESSDATA": "",
        "BILI_WATCH_OUT": "./bili_watch_out"
      }
    }
  }
}
```

Environment variables:

| Var | Meaning |
|---|---|
| `BILI_SESSDATA` | Optional. Your Bilibili session cookie value (browser DevTools → Cookies). Unlocks AI-generated subtitles. Give it only if you accept the account implications. |
| `BILI_WATCH_OUT` | Output directory for fetched materials. Default `./bili_watch_out`. |

## How an agent should use the output

`watch_video` returns a text report with:

1. **subtitle text inline** — for lecture/slide videos, this alone is usually
   90% of the content. Read it first.
2. **sprite contact sheet paths** — one or a few JPGs, each a 10x10 grid of
   thumbnails evenly covering the whole video. Cell *k* ≈ *k × duration / total
   cells*. Use for coarse time localization.
3. **frames paths (if `with_frames`)** — `uniform_*.jpg` with a timestamp table,
   and `scene_*.jpg` at detected scene cuts. 854px wide; on-screen text
   (slides, code) is readable. Read these with your file/image tool.

Typical flows:

- Lecture / tutorial → `search_videos` → `watch_video(bvid)` → read subtitle text.
- Hands-on coding demo → `watch_video(bvid, with_frames=true)` → locate the
  segment on sprite sheets → read nearby `frames/*.jpg`.

## Legal & etiquette

- Personal, low-volume use only. This project talks to Bilibili as a guest
  client; abusive request rates will get your IP rate-limited (-352 / HTTP 412)
  and may put your account at risk if you attach `BILI_SESSDATA`.
- Not affiliated with or endorsed by Bilibili. You are responsible for
  complying with their terms of service and local law. Bilibili has been
  actively sending legal notices to third-party API projects since 2026 —
  this project deliberately keeps its footprint minimal (yt-dlp + two
  signature-free endpoints) but cannot promise that never changes.

## 中文说明（简要）

给 agent 用的 B站视频理解 MCP。`search_videos` 免登录搜视频，`watch_video` 一键取字幕全文（直接返回文本）+ 弹幕 + 进度条关键帧拼图（粗定位画面）+ 可选高清抽帧（854px，PPT/代码可读，实操演示类用 `with_frames=True`）。取料底座是 yt-dlp（活跃维护、跟进B站风控），弹幕和拼图走两个免签名接口，不依赖任何已关停的第三方 SDK。AI 字幕需要 `BILI_SESSDATA`（浏览器 Cookie 里取）。仅供个人低频使用，请尊重平台条款。

## License

MIT. See [LICENSE](LICENSE).
