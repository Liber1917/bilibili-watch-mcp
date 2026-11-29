# -*- coding: utf-8 -*-
"""
core.py — 取料与搜索的全部实现。

两条线:
  字幕/元数据线  yt-dlp(活跃维护, 跟进B站风控)  → dump-json + srt 字幕
  画面/弹幕线    直连免签名接口                  → sprite 进度条拼图 + 弹幕XML
  可选抽帧       低画质视频流 → ffmpeg → 均匀帧+场景帧 → 删视频
  搜索           WBI签名 + buvid3(免登录, 低频)

设计原则: 不依赖任何已被律师函关停的第三方SDK(如 bilibili-api-python)。
"""
import os
import re
import json
import glob
import time
import asyncio
import hashlib
import shutil
import subprocess
import urllib.parse

import requests

UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Referer": "https://www.bilibili.com/",
}
API = "https://api.bilibili.com"
MIXIN_TAB = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
             33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
             26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
             20, 34, 44, 52]

_SESSION = None
_BUVID_OK = False
_CDP_CACHE = {"value": None, "checked": 0.0}


def get_sessdata():
    """登录态三级来源: 环境变量 → 调试中的浏览器(CDP, 只取SESSDATA不落盘) → None。

    CDP 路线说明: Chrome 136+ 禁止默认 profile 配调试端口, 需专用 profile:
      chrome.exe --user-data-dir=<dir> --remote-debugging-port=9222
    结果缓存60秒, 避免每次调用都探测端口。"""
    ck = os.environ.get("BILI_SESSDATA", "").strip()
    if ck:
        return ck
    now = time.time()
    if now - _CDP_CACHE["checked"] < 60:
        return _CDP_CACHE["value"]
    _CDP_CACHE["checked"] = now
    _CDP_CACHE["value"] = _sessdata_via_cdp()
    return _CDP_CACHE["value"]


def _sessdata_via_cdp(port=9222, timeout=5):
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            ws_url = json.load(r).get("webSocketDebuggerUrl")
        if not ws_url:
            return None

        async def _grab():
            import websockets
            async with websockets.connect(ws_url, max_size=None) as ws:
                await ws.send(json.dumps({"id": 1, "method": "Storage.getCookies", "params": {}}))
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
                    if msg.get("id") == 1:
                        return msg.get("result", {}).get("cookies", [])

        cookies = asyncio.run(_grab())
        for c in cookies:
            if c.get("name") == "SESSDATA":
                return c.get("value")
    except Exception:
        pass
    return None


def get_session():
    """进程级共享 session(复用 cookie, 天然降频)。登录态自动从环境变量或CDP浏览器取。"""
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
        _SESSION.headers.update(UA)
    ck = get_sessdata()
    if ck and _SESSION.cookies.get("SESSDATA", domain=".bilibili.com") != ck:
        _SESSION.cookies.set("SESSDATA", ck, domain=".bilibili.com")
    return _SESSION


# ---------------------------------------------------------------- WBI 签名

def _wbi_keys(sess):
    d = sess.get(f"{API}/x/web-interface/nav", timeout=10).json()["data"]["wbi_img"]
    me = re.sub(r"\.webp$|\.png$", "", d["img_url"].split("/")[-1])
    ms = re.sub(r"\.webp$|\.png$", "", d["sub_url"].split("/")[-1])
    raw = me + ms
    return "".join(raw[i] for i in MIXIN_TAB)[:32]


def _wbi_sign(params, key):
    q = urllib.parse.urlencode(sorted(params.items())) + "&wts=" + str(int(time.time()))
    params = dict(params)
    params["wts"] = int(time.time())
    params["w_rid"] = hashlib.md5(q.encode()).hexdigest()
    return params


def _ensure_buvid(sess):
    """搜索接口要求 cookie 里有 buvid3: 访问一次首页即可, 进程内只做一次。"""
    global _BUVID_OK
    if _BUVID_OK:
        return
    if not sess.cookies.get("buvid3", domain=".bilibili.com"):
        sess.get("https://www.bilibili.com/", timeout=15)
    _BUVID_OK = True


# ---------------------------------------------------------------- 基础工具

def fmt_ts(sec):
    # B站搜索接口的 duration 是 "MM:SS"/"HH:MM:SS" 字符串, 其他接口是秒数
    if isinstance(sec, str) and ":" in sec:
        return sec
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return str(sec)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_video_id(text):
    """从 URL/字符串提取 BV 号; 支持 av 号(经接口换算)。统一返回 BV 字符串。"""
    m = re.search(r"(BV[0-9A-Za-z]{10})", text or "")
    if m:
        return m.group(1)
    m = re.search(r"av(\d+)", text or "", re.I)
    if m:
        d = get_session().get(f"{API}/x/web-interface/view",
                              params={"aid": int(m.group(1))}, timeout=15).json()
        if d.get("code") == 0:
            return d["data"]["bvid"]
        raise ValueError(f"av号换算失败: {d}")
    raise ValueError(f"无法从输入解析 BV 号: {text!r}")


def ffmpeg_exe():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except ImportError:
        return shutil.which("ffmpeg")


def _ytdlp_cmd(extra):
    cmd = ["yt-dlp"] if shutil.which("yt-dlp") else ["python", "-m", "yt_dlp"]
    cmd += list(extra)
    ff = ffmpeg_exe()
    if ff:
        cmd += ["--ffmpeg-location", ff]
    ck = get_sessdata()
    if ck:
        cmd += ["--add-headers", f"Cookie: SESSDATA={ck}"]
    cmd += ["--no-warnings", "--socket-timeout", "30"]
    return cmd


# ---------------------------------------------------------------- 搜索
# 搜索是 B站风控重点: 匿名请求常返回空列表(code=0 但 result=[])或 412, 间歇性放行。
# 因此实现两级降级: ① 直连 WBI 接口 → ② yt-dlp bilisearch(仅拿视频链接) + view 接口补详情。
# 两级都空时抛错并给出替代路径, 不静默返回假成功。

def _search_direct(keyword, limit):
    sess = get_session()
    _ensure_buvid(sess)
    params = _wbi_sign({"keyword": keyword, "page": 1,
                        "page_size": max(1, min(int(limit), 20))},
                       _wbi_keys(sess))
    r = sess.get(f"{API}/x/web-interface/wbi/search/all/v2",
                 params=params, timeout=15)
    payload = r.json()
    if payload.get("code") != 0:
        return []
    groups = (payload.get("data") or {}).get("result") or []
    items = []
    for g in groups:  # all/v2 按 result_type 分组
        if isinstance(g, dict) and g.get("result_type") == "video":
            items = g.get("data") or []
            break
    if not items:  # 防御: 结构变体时扁平扫描
        def _walk(o):
            if isinstance(o, dict):
                if "bvid" in o:
                    items.append(o)
                for v in o.values():
                    _walk(v)
            elif isinstance(o, list):
                for v in o:
                    _walk(v)
        _walk(groups)
    em = re.compile(r"<.*?>")
    return [{
        "bvid": it["bvid"],
        "title": em.sub("", it.get("title", "")),
        "up": it.get("author", ""),
        "duration": fmt_ts(it.get("duration", 0)),
        "plays": it.get("play", ""),
        "desc": (it.get("description") or "")[:80],
    } for it in items if it.get("bvid")][:limit]


def _search_ytdlp(keyword, limit):
    """yt-dlp bilisearch 只给视频链接(还常被412拦); 拿到链接后用免登录 view 接口补详情。"""
    cmd = _ytdlp_cmd(["--flat-playlist", "--dump-json", f"bilisearch{limit}:{keyword}"])
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    ids = []
    for line in (r.stdout or "").splitlines():
        if line.strip().startswith("{"):
            try:
                d = json.loads(line)
                url = d.get("url") or d.get("webpage_url") or ""
                m = re.search(r"(BV[0-9A-Za-z]{10})", url) or re.search(r"av(\d+)", url)
                if m:
                    ids.append(m.group(1) if m.group(0).startswith("BV") else f"av{m.group(1)}")
            except Exception:
                continue
    sess = get_session()
    out = []
    for vid in ids:
        q = {"bvid": vid} if vid.startswith("BV") else {"aid": vid[2:]}
        try:
            d = sess.get(f"{API}/x/web-interface/view", params=q, timeout=15).json()
            if d.get("code") != 0:
                continue
            v = d["data"]
            out.append({"bvid": v["bvid"], "title": v.get("title", ""),
                        "up": (v.get("owner") or {}).get("name", ""),
                        "duration": fmt_ts(v.get("duration", 0)),
                        "plays": (v.get("stat") or {}).get("view", ""),
                        "desc": (v.get("desc") or "")[:80]})
        except Exception:
            continue
        if len(out) >= limit:
            break
    return out


def search_videos(keyword, limit=10):
    """免登录站内搜索, 两级降级。结果不稳是B站风控所致, 失败时抛错并给替代路径。"""
    items = _search_direct(keyword, limit)
    if not items:
        items = _search_ytdlp(keyword, limit)
    if not items:
        raise RuntimeError(
            f"搜索 {keyword!r} 无结果: B站对匿名搜索有软风控(返回空/412, 间歇放行)。"
            "替代: 从浏览器复制视频URL/BV号直接 watch_video; 配 BILI_SESSDATA 可提高搜索成功率。")
    return items


# ---------------------------------------------------------------- 取料

def _step_metadata_subtitles(bvid, out):
    cmd = _ytdlp_cmd(["--skip-download", "--dump-json",
                      "--write-subs", "--write-auto-subs",
                      "--sub-langs", "all.*", "--sub-format", "srt/vtt/best",
                      "--convert-subs", "srt",
                      "--playlist-items", "1",
                      "-o", os.path.join(out, "%(id)s.%(ext)s"),
                      f"https://www.bilibili.com/video/{bvid}"])
    r = subprocess.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    info = None
    for line in (r.stdout or "").splitlines():
        if line.strip().startswith("{"):
            try:
                info = json.loads(line)
                break
            except Exception:
                pass
    subs = sorted(f for f in os.listdir(out) if f.endswith((".srt", ".vtt")))
    return info, subs


def _step_cid(bvid, sess):
    d = sess.get(f"{API}/x/player/pagelist", params={"bvid": bvid}, timeout=15).json()
    if d.get("code") == 0 and d.get("data"):
        return d["data"][0]["cid"]
    return None


def _step_sprite(bvid, cid, out, sess, max_sheets=6):
    vs = sess.get(f"{API}/x/player/videoshot",
                  params={"bvid": bvid, "cid": cid, "index": 1, "ptoken": "",
                          "md5": "", "type": "json2"}, timeout=15).json()
    dt = vs.get("data") or {}
    imgs, total = dt.get("image") or [], dt.get("img_total") or 0
    got = []
    for i, u in enumerate(imgs[:max_sheets]):
        u = ("https:" + u) if u.startswith("//") else u
        try:
            fn = os.path.join(out, f"sprite_{i + 1}.jpg")
            open(fn, "wb").write(sess.get(u, timeout=30).content)
            got.append(fn)
        except Exception:
            pass
    return got, total


def _step_danmaku(cid, out, sess, cap=6000):
    r = sess.get(f"{API}/x/v1/dm/list.so", params={"oid": cid}, timeout=15)
    body = r.content
    try:
        import zlib
        body = zlib.decompress(body, 16 + 15)
    except Exception:
        pass
    dan = re.findall(rb"<d[^>]*>([^<]+)</d>", body)[:cap]
    fn = os.path.join(out, "danmaku.txt")
    open(fn, "w", encoding="utf-8").write("\n".join(x.decode("utf-8", "replace") for x in dan))
    return fn, len(dan)


def _fmt_srt_ts(sec):
    ms = int(round((float(sec) % 1) * 1000))
    sec = int(float(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _step_subtitle_direct(bvid, cid, out, sess):
    """yt-dlp 不吐 B站AI字幕(ai-zh); 登录态直连 player/wbi/v2 补拉, 存成 srt。"""
    if not sess.cookies.get("SESSDATA", domain=".bilibili.com"):
        return []
    try:
        p = _wbi_sign({"bvid": bvid, "cid": cid}, _wbi_keys(sess))
        pl = sess.get(f"{API}/x/player/wbi/v2", params=p, timeout=15).json()
        tracks = ((pl.get("data") or {}).get("subtitle") or {}).get("subtitles") or []
        if not tracks:
            return []
        tracks = sorted(tracks, key=lambda t: 0 if "zh" in (t.get("lan") or "") else 1)
        files = []
        for i, t in enumerate(tracks[:2]):  # 最多两条(通常 zh + en)
            url = t.get("subtitle_url") or t.get("json_url") or ""
            url = ("https:" + url) if url.startswith("//") else url
            body = sess.get(url, timeout=15).json().get("body") or []
            if not body:
                continue
            lines = []
            for j, seg in enumerate(body, 1):
                lines.append(f"{j}")
                lines.append(f"{_fmt_srt_ts(seg['from'])} --> {_fmt_srt_ts(seg['to'])}")
                lines.append(seg.get("content", ""))
                lines.append("")
            fn = f"subtitle_direct_{t.get('lan', i)}.srt"
            open(os.path.join(out, fn), "w", encoding="utf-8").write("\n".join(lines))
            files.append(fn)
        return files
    except Exception:
        return []


def _step_frames(bvid, out, n_frames):
    ff = ffmpeg_exe()
    if not ff:
        return [], 0
    cmd = _ytdlp_cmd(["-f", "worstvideo[ext=mp4]/worstvideo/worst",
                      "-o", os.path.join(out, "_tmp_video.%(ext)s"), "--no-part",
                      f"https://www.bilibili.com/video/{bvid}"])
    subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    hits = glob.glob(os.path.join(out, "_tmp_video.*"))
    if not hits:
        return [], 0
    vid = hits[0]
    fdir = os.path.join(out, "frames")
    os.makedirs(fdir, exist_ok=True)
    files = []
    try:
        subprocess.run([ff, "-y", "-i", vid,
                        "-vf", "select='gt(scene,0.35)',scale=854:-2",
                        "-frames:v", str(n_frames), "-vsync", "vfr",
                        os.path.join(fdir, "scene_%03d.jpg")],
                       capture_output=True, timeout=600)
        files = sorted(glob.glob(os.path.join(fdir, "scene_*.jpg")))
        uniform = 0
        meta = os.path.join(out, "metadata.json")
        dur = 0
        if os.path.exists(meta):
            try:
                dur = json.load(open(meta, encoding="utf-8")).get("duration") or 0
            except Exception:
                pass
        if dur:
            fps = max(n_frames / float(dur), 1 / 600)
            subprocess.run([ff, "-y", "-i", vid,
                            "-vf", f"fps={fps:.6f},scale=854:-2",
                            os.path.join(fdir, "uniform_%03d.jpg")],
                           capture_output=True, timeout=600)
            uniform = sorted(glob.glob(os.path.join(fdir, "uniform_*.jpg")))
            files = uniform + files
        n = len(files)
    finally:
        try:
            os.remove(vid)
        except OSError:
            pass
    return files, n


def _read_subtitles(sub_files, out, max_chars):
    parts, used = [], 0
    for fn in sub_files:
        text = open(os.path.join(out, fn), encoding="utf-8", errors="replace").read()
        head = f"--- {fn} ---\n"
        room = max_chars - used - len(head)
        if room <= 0:
            parts.append(f"--- {fn} --- (omitted, char budget used up)")
            break
        parts.append(head + text[:room])
        used += len(head) + min(len(text), room)
    return "\n".join(parts)


def fetch_materials(video, out_root=None, with_frames=False, max_frames=12,
                    subtitle_max_chars=30000):
    """完整取料流水线。返回结构化 dict(供 MCP 工具渲染文本报告)。"""
    bvid = parse_video_id(video)
    sess = get_session()
    out_root = out_root or os.environ.get("BILI_WATCH_OUT") or "./bili_watch_out"
    out = os.path.join(out_root, bvid)
    os.makedirs(out, exist_ok=True)

    info, sub_files = _step_metadata_subtitles(bvid, out)
    if info:
        title = info.get("title") or bvid
        dur = int(info.get("duration") or 0)
        up = info.get("uploader") or info.get("channel") or ""
        cover = info.get("thumbnail")
    else:
        d = sess.get(f"{API}/x/web-interface/view", params={"bvid": bvid}, timeout=15).json()
        if d.get("code") != 0:
            raise RuntimeError(f"yt-dlp 与直连接口均失败: {d}")
        v = d["data"]
        title, dur, up, cover = v["title"], int(v["duration"]), v["owner"]["name"], v["pic"]
    try:
        open(os.path.join(out, "cover.jpg"), "wb").write(sess.get(cover, timeout=20).content)
    except Exception:
        pass

    cid = _step_cid(bvid, sess)
    sprites, sprite_total, danmaku_n = [], 0, 0
    if cid:
        sprites, sprite_total = _step_sprite(bvid, cid, out, sess)
        _step_danmaku(cid, out, sess)
        danmaku_n = len(open(os.path.join(out, "danmaku.txt"), encoding="utf-8").read().splitlines())
        if not sub_files:  # yt-dlp 拿不到(AI字幕)时直连补拉
            direct = _step_subtitle_direct(bvid, cid, out, sess)
            if direct:
                print(f"[+] direct AI subtitles: {', '.join(direct)}")
                sub_files = direct

    frame_files = []
    if with_frames:
        frame_files, _ = _step_frames(bvid, out, max_frames)

    sub_text = _read_subtitles(sub_files, out, subtitle_max_chars) if sub_files else ""
    frame_times = []
    if frame_files and dur:
        n_uni = len([f for f in frame_files if "uniform" in os.path.basename(f)])
        for f in frame_files:
            b = os.path.basename(f)
            if b.startswith("uniform_"):
                i = int(re.search(r"(\d+)", b).group(1))
                frame_times.append(f"{b} ≈ {fmt_ts((i + 0.5) * dur / (n_uni + 1))}")
            else:
                frame_times.append(f"{b} (scene cut)")

    return {
        "bvid": bvid, "title": title, "up": up, "duration": dur,
        "out_dir": os.path.abspath(out),
        "subtitle_files": sub_files, "subtitle_text": sub_text,
        "danmaku_n": danmaku_n,
        "sprite_files": [os.path.abspath(p) for p in sprites],
        "sprite_total_cells": sprite_total,
        "frame_files": [os.path.abspath(p) for p in frame_files],
        "frame_times": frame_times,
    }
