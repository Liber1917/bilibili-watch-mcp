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
_CDP_CACHE = {"value": None, "checked": 0.0, "all_cookies": None, "all_checked": 0.0}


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


def _cdp_all_cookies(port=9222, timeout=5):
    """CDP 拿浏览器里全部 B站域 cookie(含 bili_jct/DedeUserID/buvid 等完整登录态)。缓存120秒。"""
    now = time.time()
    if _CDP_CACHE["all_cookies"] is not None and now - _CDP_CACHE["all_checked"] < 120:
        return _CDP_CACHE["all_cookies"]
    import urllib.request
    cookies = []
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as r:
            ws_url = json.load(r).get("webSocketDebuggerUrl")
        if ws_url:
            async def _grab():
                import websockets
                async with websockets.connect(ws_url, max_size=None) as ws:
                    await ws.send(json.dumps({"id": 1, "method": "Storage.getCookies", "params": {}}))
                    while True:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=timeout))
                        if msg.get("id") == 1:
                            return msg.get("result", {}).get("cookies", [])

            allc = asyncio.run(_grab())
            cookies = [c for c in allc if "bilibili.com" in (c.get("domain") or "")]
    except Exception:
        pass
    _CDP_CACHE["all_cookies"] = cookies
    _CDP_CACHE["all_checked"] = now
    return cookies


def _sessdata_via_cdp(port=9222, timeout=5):
    for c in _cdp_all_cookies(port, timeout):
        if c.get("name") == "SESSDATA":
            return c.get("value")
    return None


def get_session():
    """进程级共享 session(复用 cookie, 天然降频)。登录态自动从环境变量或CDP浏览器取。

    CDP 可用时把浏览器里全部 B站域 cookie 灌入(空间/投稿等接口需要完整登录态四件套)。"""
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
        _SESSION.headers.update(UA)
    ck = os.environ.get("BILI_SESSDATA", "").strip()
    if ck:
        _SESSION.cookies.set("SESSDATA", ck, domain=".bilibili.com")
    else:
        for c in _cdp_all_cookies():
            try:
                _SESSION.cookies.set(c["name"], c.get("value", ""),
                                     domain=c.get("domain") or ".bilibili.com", path=c.get("path") or "/")
            except Exception:
                pass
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


# ---------------------------------------------------------------- UP 主投稿列表
# 直连投稿接口会被拦（服务端直连 403，翻页 412）。这里改为让带调试端口的浏览器自己打开
# 空间页，脚本只读页面上渲染出来的视频卡片，像人工一样一页一页往后翻。
# 每页之间停几秒；页面要求验证或翻页后不再变化时立即停止，不做任何绕过。

_JS_READ_CARDS = r"""(() => {
    const out = [];
    for (const c of document.querySelectorAll('.upload-video-card, .bili-video-card')) {
        const a = c.querySelector('a[href*="/video/BV"]');
        if (!a) continue;
        const m = (a.getAttribute('href') || '').match(/BV[0-9A-Za-z]{10}/);
        if (!m) continue;
        const t = c.querySelector('.bili-video-card__info--tit') || c.querySelector('a[title]');
        const items = [...c.querySelectorAll('.bili-video-card__stats--item')].map(x => (x.innerText || '').trim());
        const dur = c.querySelector('.bili-video-card__stats__duration, .bili-video-card__stats__duration-inside');
        const date = c.querySelector('.bili-video-card__info--date');
        out.push({
            bvid: m[0],
            title: ((t && (t.getAttribute('title') || t.textContent)) || '').trim(),
            play: items[0] || '', danmaku: items[1] || '',
            length: dur ? (dur.innerText || '').trim() : '',
            date: date ? (date.innerText || '').trim() : '',
            text: (c.innerText || '').replace(/\s+/g, ' ').slice(0, 120),
        });
    }
    const mm = (document.body.innerText || '').match(/视频\s*([\d.]+万?)\s*图文/);
    return JSON.stringify({total: mm ? mm[1] : null, cards: out});
})()"""

_JS_CLICK_NEXT = r"""(() => {
    const flat = [...document.querySelectorAll('button, a, li, span')];
    window.scrollTo(0, document.body.scrollHeight);
    const btns = flat.filter(e => e.children.length === 0 && /下一页/.test(e.textContent || '')
                            && e.offsetParent !== null);
    const btn = btns[0];
    if (!btn) return 'no-next-button';
    const holder = btn.closest('button') || btn;
    if (holder.disabled || /disabled/.test(String(holder.className))) return 'next-disabled';
    holder.click();
    return 'clicked';
})()"""

_JS_COUNT = ("document.querySelectorAll('.upload-video-card a[href*=\"/video/BV\"], "
              ".bili-video-card a[href*=\"/video/BV\"]').length")

_JS_HEAD_BV = ("(document.querySelector('.upload-video-card a[href*=\"/video/BV\"], "
                ".bili-video-card a[href*=\"/video/BV\"]')?.getAttribute('href') || '')"
                ".match(/BV[0-9A-Za-z]{10}/)?.[0] || ''")


def _count(s):
    """「8132」「1.2万」转成整数；认不出返回 None。"""
    s = (s or "").strip()
    m = re.match(r"([\d.]+)(万)?", s)
    if not m:
        return None
    return int(float(m.group(1)) * (10000 if m.group(2) else 1))


def _seconds(s):
    """「07:17」「1:02:03」转成秒；认不出返回 None。"""
    parts = (s or "").strip().split(":")
    if not all(p.isdigit() for p in parts) or not 1 <= len(parts) <= 3:
        return None
    secs = 0
    for p in parts:
        secs = secs * 60 + int(p)
    return secs


def _clean_card(card):
    """把页面卡片整理成统一字段；选择器没取到的，从卡片文本里回退解析。"""
    title = card.get("title") or ""
    play, length = _count(card.get("play")), _seconds(card.get("length"))
    if not title or play is None or length is None:
        lines = [x.strip() for x in card.get("text", "").split(" ") if x.strip()]
        for i, ln in enumerate(lines):
            if length is None and re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", ln):
                length = _seconds(ln)
                if play is None and i >= 2 and re.fullmatch(r"[\d.]+万?", lines[i - 2]):
                    play = _count(lines[i - 2])
        if not title:
            long = [x for x in lines if len(x) >= 6 and not re.fullmatch(r"[\d.:万-]+", x)]
            title = max(long, key=len) if long else ""
    return {"bvid": card["bvid"], "title": title, "play": play, "length": length,
            "date": card.get("date", "")}


async def _grab_space(mid, max_pages, port, pause):
    import urllib.request
    import websockets
    space_url = f"https://space.bilibili.com/{mid}/upload/video"
    # 新开一个标签页；Chrome 要求用 PUT
    req = urllib.request.Request(f"http://127.0.0.1:{port}/json/new?{space_url}", method="PUT")
    with urllib.request.urlopen(req, timeout=15) as r:
        tab = json.load(r)
    videos, order, total_raw, stopped = {}, [], None, None
    async with websockets.connect(tab["webSocketDebuggerUrl"], max_size=None) as ws:
        seq = 0

        async def ev(expression):
            nonlocal seq
            seq += 1
            await ws.send(json.dumps({"id": seq, "method": "Runtime.evaluate",
                                      "params": {"expression": expression, "returnByValue": True}}))
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 30))
                if msg.get("id") == seq:
                    return (msg.get("result") or {}).get("result", {}).get("value")

        async def read_cards():
            nonlocal total_raw
            data = json.loads(await ev(_JS_READ_CARDS) or "{}")
            added = 0
            for c in data.get("cards") or []:
                if c["bvid"] not in videos:
                    videos[c["bvid"]] = _clean_card(c)
                    order.append(c["bvid"])
                    added += 1
            total_raw = data.get("total") or total_raw
            return added

        n, t0 = 0, time.time()
        while True:  # 等首屏卡片出现
            n = int(await ev(_JS_COUNT) or 0)
            if n or time.time() - t0 > 40:
                break
            await asyncio.sleep(1.5)
        if not n:
            text = await ev("(document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 300)") or ""
            return {"mid": str(mid), "total": None, "videos": [],
                    "stopped": "页面没有加载出视频卡片：" + text[:120]}
        await read_cards()
        clicks = 0
        while clicks < max_pages:
            if total_raw and _count(total_raw) and len(order) >= _count(total_raw):
                break
            before_head = await ev(_JS_HEAD_BV)
            action = await ev(_JS_CLICK_NEXT)
            if action != "clicked":
                stopped = None if action == "next-disabled" else f"翻页动作：{action}"
                break
            clicks += 1
            t0 = time.time()
            while time.time() - t0 < 25:  # 等当前页的第一张卡片换成新的
                await asyncio.sleep(1.5)
                if await ev(_JS_HEAD_BV) != before_head:
                    break
            await asyncio.sleep(1.0)  # 等整页渲染完
            if not await read_cards():
                stopped = "翻页后没有新的卡片"
                break
            await asyncio.sleep(pause)
    return {"mid": str(mid), "total": _count(total_raw) if total_raw else None,
            "videos": [videos[b] for b in order], "stopped": stopped}


def list_creator_videos(mid, max_pages=60, port=None, pause=5.0):
    """列出一位 UP 主的全部投稿：BV 号、标题、播放量、时长。按发布时间从新到旧。

    需要带调试端口的浏览器开着（见 README 的 Authentication 一节）。
    每翻一页停 pause 秒，所以几百个视频要一两分钟。页面要求验证或翻页停滞时停止，
    在返回的 stopped 里说明原因。返回 dict：mid、total、videos、stopped。
    """
    import urllib.request
    port = port or int(os.environ.get("BILI_CDP_PORT") or 9222)
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5)
    except Exception:
        raise RuntimeError(
            f"带调试端口的浏览器没有开着（端口 {port}）。"
            "启动方法见 README 的 Authentication 一节：用专用 profile 启动 Chrome 并加 --remote-debugging-port")
    return asyncio.run(_grab_space(str(mid).strip(), max_pages, port, pause))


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
    imgs = dt.get("image") or []
    # 接口已不返回 img_total / index，实际格数只能从图片里数
    x_len = int(dt.get("img_x_len") or 10)
    y_len = int(dt.get("img_y_len") or 10)
    got = []
    for i, u in enumerate(imgs[:max_sheets]):
        u = ("https:" + u) if u.startswith("//") else u
        try:
            fn = os.path.join(out, f"sprite_{i + 1}.jpg")
            open(fn, "wb").write(sess.get(u, timeout=30).content)
            got.append(fn)
        except Exception:
            pass
    return got, _count_sprite_cells(got, x_len, y_len)


def _sprite_cell_luma(path, x_len, y_len, px=16):
    """拼图每个格子的平均亮度(0-255)。整张图压成每格 px×px 像素，只取格子中央，
    免得相邻格子的亮色渗进来。读不出来返回 None。"""
    ff = ffmpeg_exe()
    if not ff:
        return None
    w, h = x_len * px, y_len * px
    try:
        r = subprocess.run([ff, "-v", "error", "-i", path, "-vf", f"scale={w}:{h}:flags=area",
                            "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                           capture_output=True, timeout=60)
    except Exception:
        return None
    buf = r.stdout
    if len(buf) < w * h:
        return None
    lo, hi = px // 4, px - px // 4  # 中央一半
    lumas = []
    for cy in range(y_len):
        for cx in range(x_len):
            s = 0
            for yy in range(lo, hi):
                a = (cy * px + yy) * w + cx * px + lo
                s += sum(buf[a:a + hi - lo])
            lumas.append(s / float((hi - lo) * (hi - lo)))
    return lumas


def _count_sprite_cells(paths, x_len, y_len, blank_below=8):
    """数拼图里实际有画面的格数。格子按时间先后排，末尾没画面的格是纯黑的。
    取最后一个亮度高于 blank_below 的格子，中间的黑屏镜头不会被算丢。数不了返回 None。"""
    last, per_sheet = 0, x_len * y_len
    for i, p in enumerate(paths):
        lumas = _sprite_cell_luma(p, x_len, y_len)
        if lumas is None:
            return None
        for k, v in enumerate(lumas):
            if v > blank_below:
                last = i * per_sheet + k + 1
    return last or None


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


def get_meta(bvid):
    """视频元数据(view 接口, 免登录可用; 旧接口被拦时自动换 wbi 版)。拿不到返回 None。"""
    sess = get_session()
    for path in ("x/web-interface/view", "x/web-interface/wbi/view"):
        try:
            d = sess.get(f"{API}/{path}", params={"bvid": bvid}, timeout=15).json()
        except Exception:
            continue
        v = d.get("data") if d.get("code") == 0 else None
        if v:
            st = v.get("stat") or {}
            owner = v.get("owner") or {}
            pub = v.get("pubdate")
            return {
                "bvid": v.get("bvid", bvid), "aid": v.get("aid"),
                "title": v.get("title", ""), "up": owner.get("name", ""),
                "mid": owner.get("mid"), "duration": int(v.get("duration") or 0),
                "pubdate": pub,
                "upload_date": time.strftime("%Y%m%d", time.localtime(pub)) if pub else None,
                "view": st.get("view"), "like": st.get("like"),
                "danmaku_count": st.get("danmaku"),
                "tname": v.get("tname", ""), "desc": v.get("desc") or "",
                "webpage_url": f"https://www.bilibili.com/video/{bvid}",
                "thumbnail": v.get("pic"),
            }
    return None


_PTS_TIME = re.compile(r"pts_time:(-?[0-9.]+)")


def _uniform_frames(vid, fdir, interval, ff=None):
    """均匀取样: 每隔 interval 秒, 取该时刻起的第一帧。
    返回 (文件列表, 每一帧在视频里的真实秒数)。秒数从 ffmpeg 的 showinfo 读, 不靠公式推。"""
    ff = ff or ffmpeg_exe()
    for old in glob.glob(os.path.join(fdir, "uniform_*.jpg")):
        os.remove(old)  # 上一次抽的帧不清掉, 时间会对不上
    r = subprocess.run([ff, "-y", "-i", vid,
                        "-vf", "select='isnan(prev_selected_t)+gte(t-prev_selected_t,"
                               f"{interval:.6f})',scale=854:-2,showinfo",
                        "-fps_mode", "vfr", os.path.join(fdir, "uniform_%03d.jpg")],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=600)
    times = [float(x) for x in _PTS_TIME.findall(r.stderr)]
    return sorted(glob.glob(os.path.join(fdir, "uniform_*.jpg"))), times


def _scene_frames(vid, fdir, n_frames, ff=None, gap=0.0):
    """镜头切换处各取一帧, 最多 n_frames 张, 两次取样至少隔 gap 秒
    (不然长视频的额度会全花在片头)。返回 (文件列表, 每一帧的真实秒数)。"""
    ff = ff or ffmpeg_exe()
    for old in glob.glob(os.path.join(fdir, "scene_*.jpg")):
        os.remove(old)
    r = subprocess.run([ff, "-y", "-i", vid,
                        "-vf", "select='gt(scene,0.35)*(isnan(prev_selected_t)"
                               f"+gte(t-prev_selected_t,{gap:.6f}))',scale=854:-2,showinfo",
                        "-frames:v", str(n_frames), "-fps_mode", "vfr",
                        os.path.join(fdir, "scene_%03d.jpg")],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=600)
    times = [float(x) for x in _PTS_TIME.findall(r.stderr)]
    return sorted(glob.glob(os.path.join(fdir, "scene_*.jpg"))), times


def _step_frames(bvid, out, n_frames, dur=0):
    ff = ffmpeg_exe()
    if not ff:
        return [], []
    cmd = _ytdlp_cmd(["-f", "worstvideo[ext=mp4]/worstvideo/worst",
                      "-o", os.path.join(out, "_tmp_video.%(ext)s"), "--no-part",
                      f"https://www.bilibili.com/video/{bvid}"])
    subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    hits = glob.glob(os.path.join(out, "_tmp_video.*"))
    if not hits:
        return [], []
    vid = hits[0]
    fdir = os.path.join(out, "frames")
    os.makedirs(fdir, exist_ok=True)
    files, times = [], []
    try:
        interval = min(max(dur / float(n_frames), 1.0), 600.0) if dur else 0.0
        files, times = _scene_frames(vid, fdir, n_frames, ff, gap=interval)
        if dur:
            uniform, utimes = _uniform_frames(vid, fdir, interval, ff)
            files, times = uniform + files, utimes + times
    finally:
        try:
            os.remove(vid)
        except OSError:
            pass
    return files, times


_SRT_TS = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


def compact_srt(path, seg_sec=60):
    """逐句字幕合并成按分钟分段的纯文本，每段开头带时间戳。

    体积约为 srt 原文的四分之一，更适合直接交给模型阅读。"""
    segs, start, buf = [], None, []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            m = _SRT_TS.search(line)
            if m:
                if buf and start is not None:
                    segs.append((start, "".join(buf)))
                g = m.groups()
                start = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2])
                buf = []
            elif line and not line.isdigit() and start is not None:
                buf.append(line)
    if buf and start is not None:
        segs.append((start, "".join(buf)))
    buckets, cur_key, cur = [], None, []
    for s, text in segs:
        key = s // seg_sec
        if key != cur_key and cur:
            buckets.append((cur_key, "".join(cur)))
            cur = []
        cur_key = key
        cur.append(text)
    if cur:
        buckets.append((cur_key, "".join(cur)))
    return "\n".join(f"[{fmt_ts(k * seg_sec)}] {t}" for k, t in buckets)


def _read_subtitles(sub_files, out, max_chars):
    """内联返回紧凑字幕（每分钟一段、带时间戳），受 max_chars 限制。

    B站常同时提供中文和英文两条 AI 字幕轨，内容重复；中文轨优先，只内联第一条，
    其余只列出文件名。"""
    ordered = sorted(sub_files, key=lambda fn: 0 if "zh" in fn else 1)
    parts, used = [], 0
    for i, fn in enumerate(ordered):
        if i:  # 其余字幕轨不重复内联
            parts.append(f"--- {fn} (other track, same content; read the file if needed) ---")
            continue
        text = compact_srt(os.path.join(out, fn))
        head = f"--- {fn} (compact, one line per minute) ---\n"
        room = max_chars - used - len(head)
        if room <= 0:
            parts.append(f"--- {fn} --- (omitted, char budget used up)")
            break
        parts.append(head + text[:room])
        used += len(head) + min(len(text), room)
    return "\n".join(parts)


def _uniform_frame_sec(i, n, dur):
    """均匀帧时间的兜底估算(秒): 第 i 帧落在第 i 个取样区间的中点。正常情况下
    时间直接从 ffmpeg 读(见 _uniform_frames), 这里只在读不到时用。"""
    return (i - 0.5) * dur / n


def fetch_materials(video, out_root=None, with_frames=False, max_frames=12,
                    subtitle_max_chars=200000):
    """完整取料流水线。返回结构化 dict(供 MCP 工具渲染文本报告)。"""
    bvid = parse_video_id(video)
    sess = get_session()
    out_root = out_root or os.environ.get("BILI_WATCH_OUT") or "./bili_watch_out"
    out = os.path.join(out_root, bvid)
    os.makedirs(out, exist_ok=True)

    info, sub_files = _step_metadata_subtitles(bvid, out)
    meta = get_meta(bvid)
    if meta:
        title = meta["title"] or bvid
        dur = meta["duration"]
        up = meta["up"]
        cover = meta["thumbnail"]
    elif info:
        title = info.get("title") or bvid
        dur = int(info.get("duration") or 0)
        up = info.get("uploader") or info.get("channel") or ""
        cover = info.get("thumbnail")
    else:
        raise RuntimeError(f"yt-dlp 与直连接口均无法获取 {bvid}")
    meta_out = dict(meta or {})
    if info:
        meta_out["yt_duration"] = info.get("duration")
        meta_out["yt_view_count"] = info.get("view_count")
        meta_out["yt_like_count"] = info.get("like_count")
    with open(os.path.join(out, "metadata.json"), "w", encoding="utf-8") as f:
        json.dump(meta_out, f, ensure_ascii=False, indent=1)
    if cover:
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

    frame_files, frame_secs = [], []
    if with_frames:
        frame_files, frame_secs = _step_frames(bvid, out, max_frames, dur)

    sub_text = _read_subtitles(sub_files, out, subtitle_max_chars) if sub_files else ""
    frame_times = []
    if frame_files and dur:
        n_uni = len([f for f in frame_files if "uniform" in os.path.basename(f)])
        for k, f in enumerate(frame_files):
            b = os.path.basename(f)
            t = frame_secs[k] if k < len(frame_secs) else None
            if b.startswith("uniform_"):  # 均匀帧排在前面, 后面是镜头切换帧
                if t is None:
                    t = _uniform_frame_sec(k + 1, n_uni, dur)
                frame_times.append(f"{b} ≈ {fmt_ts(t)}")
            else:
                frame_times.append(f"{b} @ {fmt_ts(t)} (scene cut)" if t is not None
                                   else f"{b} (scene cut)")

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
