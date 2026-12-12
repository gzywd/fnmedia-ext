#!/usr/bin/env python3
"""fnmedia-ext 主代理（FastAPI）。

链路：nginx(/v) -> 本代理(UDS) -> trim-media 官方后端(upstream UDS)
策略：
  - 搜索 GET /v/api/v1/search/list   透传本地结果 + 追加在线资源
  - 详情 GET /v/api/v1/item/<guid>   在线 guid 返回伪造详情
  - 播放 POST /play/info、GET /stream/list、POST /stream、POST /play/play
                                     在线 guid/media_guid 返回伪造链路
  - 流   GET /v/media/online/<mg>/*  HLS 代理（重写 m3u8 分片/密钥）
  - 海报 GET /v/online/poster        外站海报同源代理
  - 其余全部原样透传官方后端
"""
from __future__ import annotations

import asyncio
import base64
import gc
import hashlib
import json
import os
import re
import time
from pathlib import Path
import urllib.parse
from collections import OrderedDict
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import (JSONResponse, RedirectResponse,
                               StreamingResponse)
from starlette.background import BackgroundTask

import providers
import health
import inject as inj
import config as cfgmod
from config import config
import history as histmod
from history import history
from store import (store, make_guid, media_guid, video_guid, is_online_guid,
                   season_guid, episode_guid, ep_media_guid, ep_video_guid)

UPSTREAM_SOCK = os.environ.get("FNMEDIA_UPSTREAM_SOCK",
                               "/var/run/trim_media_upstream.sock")
ONLINE_PREFIX = "/v/media/online"
_search_cache: dict[str, tuple[float, list, bool]] = {}
_search_inflight: dict[str, asyncio.Future] = {}
# 线路速度统计：provider -> {ewma_ms, n, fails, last}（分片实测，卡顿自动换线用）
_SEG_STATE = Path(__file__).resolve().parent.parent / "state" / "seg_stats.json"
_seg_stats: dict[str, dict] = {}
_seg_dirty = False
_seg_last_save = 0.0


def _seg_load() -> None:
    global _seg_stats
    try:
        _seg_stats = json.loads(_SEG_STATE.read_text())
    except Exception:
        _seg_stats = {}


def _seg_flush() -> None:
    global _seg_dirty, _seg_last_save
    if not _seg_dirty:
        return
    try:
        _SEG_STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _SEG_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_seg_stats, ensure_ascii=False))
        tmp.replace(_SEG_STATE)
        _seg_dirty = False
        _seg_last_save = time.time()
    except Exception:
        pass


def _seg_record(provider: str, ms: float, ok: bool) -> None:
    global _seg_dirty
    if not provider:
        return
    st = _seg_stats.setdefault(
        provider, {"ewma_ms": float(ms), "n": 0, "fails": 0, "last": 0.0})
    st["ewma_ms"] = round(st["ewma_ms"] * 0.7 + ms * 0.3, 1) if st["n"] else round(ms, 1)
    st["n"] = int(st["n"]) + 1
    st["fails"] = 0 if ok else int(st.get("fails", 0)) + 1
    st["last"] = time.time()
    _seg_dirty = True
    if time.time() - _seg_last_save > 60:
        _seg_flush()


def _speed_rank(provider: str) -> float:
    """线路排序键：越小越快。没实测过的给中性值，排在中游。

    注：AES-128 加密线路早期因飞牛播放器报错被重罚回避；
    后经服务端完整解密（/dseg 端点 + 播放列表剥 KEY）并端到端验证
    （解密 TS 同步字节校验通过），2026-10-18 起取消惩罚，按真实速度竞争。
    """
    st = _seg_stats.get(provider)
    if not st:
        return 2000.0
    return float(st.get("ewma_ms", 2000)) + int(st.get("fails", 0)) * 800
_PARTIAL_TTL = 15.0   # 只抓了部分源的结果缓存时间
_SEARCH_BUDGET = 2.5  # 在线搜索总预算（秒），用户 2026-10-18 指定：用满 3 秒上限换更全结果
CACHE_TTL = 120


def b64e(u: str) -> str:
    return base64.urlsafe_b64encode(u.encode()).decode().rstrip("=")


def b64d(s: str) -> str:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)).decode()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.up = httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(uds=UPSTREAM_SOCK),
        timeout=httpx.Timeout(120), trust_env=False)
    app.state.ext = httpx.AsyncClient(
        timeout=httpx.Timeout(30), trust_env=False, follow_redirects=True)
    _seg_load()
    # 成人内容硬过滤：清掉历史缓存里的 NSFW 条目（含其播放记录）
    try:
        purged = [g for g, b in list(store._titles.items())
                  if _is_nsfw(b.get("title", ""), b.get("type_name", ""))]
        for g in purged:
            store.drop_title(g)
            history._rec.pop(g, None) if hasattr(history, "_rec") else None
        if purged:
            history._dirty = True if hasattr(history, "_dirty") else None
            store.flush_if_dirty()
            _log.warning(f"[nsfw-purge] 清除成人缓存条目 {len(purged)} 条")
    except Exception:
        _log.exception("nsfw purge 失败")
    async def _store_flusher():
        # titles.json 数 MB，不能在搜索路径同步写；这里 20s 批量落盘
        while True:
            await asyncio.sleep(20)
            try:
                # 7MB 级 json 序列化扔线程池，不阻塞事件循环（播放不受影响）
                await asyncio.to_thread(store.flush_if_dirty)
            except Exception:
                _log.exception("store flush 失败")

    tasks = [asyncio.create_task(health.loop()),
             asyncio.create_task(_store_flusher()),
             asyncio.create_task(_pf_gc_loop()),
             asyncio.create_task(_charts_loop_factory()())]
    _chart_load()
    # 启动期缓存（titles/charts 等）已成常驻对象，冻结后 GC 不再反复扫描，
    # 减少播放过程中的偶发停顿。
    gc.collect()
    gc.freeze()
    yield
    for t in tasks:
        t.cancel()
    try:
        store.flush_if_dirty()
    except Exception:
        pass
    _seg_flush()
    await app.state.up.aclose()
    await app.state.ext.aclose()


app = FastAPI(lifespan=lifespan)

import logging
_log = logging.getLogger("fnmedia")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")


@app.middleware("http")
async def _access(request: Request, call_next):
    resp = await call_next(request)
    p = request.url.path
    if "/api/" in p or p.startswith(ONLINE_PREFIX) or p.startswith("/v/media"):
        _log.info("%s %s -> %s", request.method,
                  (p + ("?" + request.url.query if request.url.query else ""))[:120],
                  resp.status_code)
    # 临时诊断（2026-12-12）：播放路径记录 UA/Origin，区分 App 与网页客户端
    if p.startswith(ONLINE_PREFIX) or p.startswith("/chartplay") or p in (
            "/v/api/v1/stream", "/v/api/v1/stream/list", "/v/api/v1/play/play",
            "/v/api/v1/play/info", "/v/api/v1/media/range") or \
            p.startswith("/v/api/v1/media/range/") or \
            p.startswith("/v/api/v1/stream/list/"):
        _log.info("[dbg] %s %s UA=%r Origin=%r Range=%r Accept=%r ct=%r cl=%r",
                  request.method, p[:90],
                  (request.headers.get("user-agent") or "")[:90],
                  request.headers.get("origin") or "",
                  request.headers.get("range") or "",
                  (request.headers.get("accept") or "")[:60],
                  resp.headers.get("content-type") or "",
                  resp.headers.get("content-length") or "")
    return resp


def up_client(req: Request) -> httpx.AsyncClient:
    return req.app.state.up


def ext_client(req: Request) -> httpx.AsyncClient:
    return req.app.state.ext


async def forward_upstream(request: Request) -> Response:
    """原样透传官方后端（走 unix socket）。

    大响应/流式内容（本地播放的 media/range 视频分片等）边收边发，
    不在进程内整块缓冲——否则播本地片时内存随分片暴涨（历史 5G+ 泄漏根因）。
    """
    client = up_client(request)
    url = "http://localhost" + request.url.path
    if request.url.query:
        url += "?" + request.url.query
    body = await request.body()
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in ("connection", "content-length", "host")}
    headers["Host"] = "localhost"
    req = client.build_request(request.method, url, headers=headers, content=body)
    t0 = time.monotonic()
    try:
        r = await client.send(req, stream=True)
    except Exception as exc:
        return JSONResponse({"code": -1, "msg": f"upstream {type(exc).__name__}", "data": None},
                            status_code=502)
    ttfb = time.monotonic() - t0
    if ttfb > 0.5:
        _log.warning("[slow-upstream] %.0fms %s %s", ttfb * 1000,
                     request.method, (request.url.path + "?" +
                                      request.url.query)[:120])
    ctype = (r.headers.get("content-type") or "").lower()
    clength = int(r.headers.get("content-length") or 0)
    encoded = bool(r.headers.get("content-encoding"))
    resp_headers = {k: v for k, v in r.headers.items()
                    if k.lower() not in ("content-length", "content-encoding",
                                         "transfer-encoding", "connection")}
    # 媒体分片等大响应保留原始 Content-Length：206 定长比 chunked 更利于
    # 播放器 seek / 预读。上游带压缩时不能透传（解码后长度不同）。
    if clength > 0 and not encoded:
        resp_headers["content-length"] = str(clength)
    # JSON/小响应：整块读出（调用方普遍依赖返回值 .body 解析）
    if "json" in ctype or (0 < clength <= 1_000_000) or request.method == "HEAD":
        content = await r.aread()
        await r.aclose()
        return Response(content=content, status_code=r.status_code,
                        headers=resp_headers,
                        media_type=r.headers.get("content-type"))
    # 大响应/未知长度流：直接透传字节流（压缩响应需解码后再转发）
    stream = r.aiter_bytes() if encoded else r.aiter_raw()
    return StreamingResponse(
        stream, status_code=r.status_code, headers=resp_headers,
        media_type=r.headers.get("content-type"),
        background=BackgroundTask(r.aclose))


# ------------------------------------------------------------- 在线搜索

def _merge_items(titles: list, keyword: str = "") -> list:
    """跨源同名合并 + 噪音过滤，生成注入用的搜索结果条目。

    排序：与关键词完全同名（且无季号，即本传/整部）最前 →
    按季号升序（第1季、第2季…）→ 同季按可播集数降序 → 标题字典序。
    """
    maxn = int(config.get().get("max_per_keyword", 12))
    # 跨源同名合并：同 规范化片名+年份 聚成一个条目，每个来源各成一条
    # 播放线路（供播放器「切换线路」）；过滤解说/预告/无直链。
    groups: dict[tuple, dict] = {}
    for t in titles:
        if config.is_junk(t.title, t.remarks) or _is_nsfw(t.title, t.type_name):
            continue
        playable = [e for line in t.sources.values() for e in line
                    if e.direct or e.resolve]
        if not playable:
            continue
        key = (_norm_title(t.title), t.year)
        g = groups.get(key)
        if g is None:
            g = {"rep": t, "members": [], "lines": {}}
            groups[key] = g
        g["members"].append(t)
        for lname, eps in t.sources.items():
            play = [e for e in eps if e.direct or e.resolve]
            if not play:
                continue
            lkey = f"{t.provider}::{lname}"
            # 同 key 保留直链更多（更优）者；否则集数更多者
            cur = g["lines"].get(lkey)
            nd_new = sum(1 for e in play if e.direct)
            nd_cur = sum(1 for e in (cur or []) if e.get("direct"))
            if cur is None or nd_new > nd_cur or \
                    (nd_new == nd_cur and len(play) > len(cur)):
                g["lines"][lkey] = [e.__dict__ for e in play]
    # 排序：完全同名 → 季号升序 → 集数降序（原来是纯集数降序，剧集会乱序）
    kw = _norm_title(keyword or "")
    _SEASON_STRIP = re.compile(
        r"第\s*[0-9一二三四五六七八九十]{1,3}\s*[季部]|season\s*\d+", re.I)

    def _order(g: dict) -> tuple:
        title = g["rep"].title
        nt = _norm_title(title)
        epn = sum(len(v) for v in g["lines"].values())
        # 桶排序：0=与搜索词完全同名（本传/整部大电影）
        #         1=正传各季（去掉季号后与搜索词同名，如「极限挑战第3季」）
        #         2=衍生/大电影/动画（宝藏行、皇家宝藏等）
        if kw and nt == kw:
            bucket = 0
        elif kw and _SEASON_STRIP.sub("", nt) == kw:
            bucket = 1
        else:
            bucket = 2
        # 同桶内：季号升序，标题越贴近搜索词越前，集数多者优先
        closeness = abs(len(nt) - len(kw)) if kw else 0
        return (bucket, _season_num(title), closeness, -epn, nt)
    ordered = sorted(groups.values(), key=_order)[:maxn]
    briefs = []
    for g in ordered:
        rep = g["rep"]
        brief = inj.brief_of(rep)
        brief["lines"] = g["lines"]
        briefs.append(brief)
    briefs = store.remember_merged(briefs)
    return [inj.search_item(b) for b in briefs]


async def online_search(keyword: str, budget: float = _SEARCH_BUDGET) -> list:
    """在线搜索：最多花 budget 秒，查到多少返回多少，慢源直接放弃。"""
    now = time.time()
    hit = _search_cache.get(keyword)
    if hit:
        ts, items, complete = hit
        if now - ts < (CACHE_TTL if complete else _PARTIAL_TTL):
            return items
    # 相同关键词并发去重：客户端常连发两次同一查询，共享同一个任务
    fut = _search_inflight.get(keyword)
    if fut is not None and not fut.done():
        return await asyncio.shield(fut)
    fut = asyncio.ensure_future(_do_online_search(keyword, budget))
    _search_inflight[keyword] = fut
    fut.add_done_callback(lambda _t, k=keyword: _search_inflight.pop(k, None))
    return await asyncio.shield(fut)


async def _do_online_search(keyword: str, budget: float) -> list:
    sources = config.enabled_sources()
    titles, complete = await providers.search_all(keyword, sources,
                                                  timeout=budget)
    items = _merge_items(titles, keyword)
    if complete or items:
        _search_cache[keyword] = (time.time(), items, complete)
        # 无淘汰会随关键词数无限累积（慢性泄漏），超 300 条删最旧 100 条
        if len(_search_cache) > 300:
            for k in sorted(_search_cache, key=lambda k: _search_cache[k][0])[:100]:
                _search_cache.pop(k, None)
    if not complete:
        _schedule_fill(keyword)
    return items


_bg_fill: set = set()


def _schedule_fill(keyword: str) -> None:
    """这次没抓全：后台把剩下的源跑完，下次搜索直接吃完整缓存。"""
    if keyword in _bg_fill:
        return
    _bg_fill.add(keyword)

    async def work():
        try:
            titles, complete = await providers.search_all(
                keyword, config.enabled_sources(), timeout=15.0)
            if complete:
                items = _merge_items(titles, keyword)
                _search_cache[keyword] = (time.time(), items, True)
        except Exception:
            pass
        finally:
            _bg_fill.discard(keyword)

    try:
        task = asyncio.create_task(work())
    except RuntimeError:
        _bg_fill.discard(keyword)
        return
    _bg_fill.add(task)  # 持有引用，避免任务被 GC
    task.add_done_callback(_bg_fill.discard)


# ── 成人内容硬过滤（绝对禁区，不受 filter_junk 开关影响）──────────────
# 命中标题或分类即丢弃，且启动时从已缓存条目中清除
NSFW_RE = re.compile(
    r"伦理|三级|福利|自拍|偷拍|写真|激情|成人|无码|巨乳|丝袜|萝莉|群交|淫|裸聊|"
    r"欲奴|情色|色情|换爱|女优|做爱|床戏|援交|约炮|人妻|少妇|性爱|高潮|内射|"
    r"勃起|榨精|紫薇|露出|强暴|轮奸|卖淫|嫖|妓|风月|一夜情|口交|肛交|自慰", re.I)


def _is_nsfw(title: str = "", type_name: str = "") -> bool:
    return bool(NSFW_RE.search(f"{title} {type_name}"))


_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7,
           "八": 8, "九": 9}


def _cn2num(s: str) -> int:
    """中文数字（一~九十九）转阿拉伯数字；已是数字直接转。"""
    s = (s or "").strip()
    if s.isdigit():
        return int(s)
    if "十" in s:
        a, _, b = s.partition("十")
        return _CN_NUM.get(a, 1) * 10 + (_CN_NUM.get(b, 0) if b else 0)
    return _CN_NUM.get(s, 0)


_SEASON_RE = re.compile(r"第\s*([0-9]+|[一二三四五六七八九十]{1,3})\s*[季部]|season\s*(\d+)",
                        re.I)


def _season_num(title: str) -> int:
    """从标题提取季号：第X季/第X部/Season X；无季号返回 0（本传/整部）。"""
    m = _SEASON_RE.search(title or "")
    if not m:
        return 0
    return _cn2num(m.group(1)) if m.group(1) else int(m.group(2))


def _norm_title(t: str) -> str:
    """跨源同名归并的片名规范化：去空白/标点/常见后缀，便于把不同站的同一部片聚到一起。"""
    t = (t or "").strip().lower()
    # 中文季号先统一成阿拉伯数字（第一季/第1季/Season 1 → 第1季），
    # 这样不同源的同一季才能聚到一个条目
    t = re.sub(r"第\s*([一二三四五六七八九十]{1,3})\s*季",
               lambda m: f"第{_cn2num(m.group(1))}季", t)
    t = re.sub(r"season\s*(\d+)", lambda m: f"第{m.group(1)}季", t, flags=re.I)
    # 去掉空格与常见分隔标点
    t = re.sub(r"[\s·・:：,，.。!！?？'’\"\-—_()（）\[\]【】]+", "", t)
    # 去掉年份尾缀（年份单独作为合并键）
    t = re.sub(r"(19|20)\d{2}$", "", t)
    return t


_CJK_RE = re.compile(r"[一-鿿]")
# 拼音输入碎片：含音节分隔符 ' 或 ’（gan、gang't、gang'tie'xia）
_PINYIN_SEP_RE = re.compile(r"['’]")


def _should_online(q: str) -> bool:
    """只对"整词"触发在线搜索：
       - 含中文（输入法上屏后）→ 触发
       - 拼音碎片（含 ' 分隔符，或纯小写短音节 ≤6 字符）→ 不触发
       - 英文整词：含空格的多词，或长度 ≥7 的单词（Inception）→ 触发
    """
    if _CJK_RE.search(q):
        return True
    if _PINYIN_SEP_RE.search(q):
        return False
    if " " in q.strip() and len(q.strip()) >= 4:
        return True
    # 纯单词：拼音音节最长 6（zhuang），用 7 作为英文词门槛
    return len(q) >= 7


# ------------------------------------------------------------- 豆瓣榜单
# 用户搜"豆瓣Top250 / 热门电影 / 热门综艺"等关键词时，返回豆瓣榜单条目；
# 点开某条时才真正去资源站搜索该片名（懒加载），成功后记住映射，
# 后续详情/选集/播放全部复用既有在线链路。

_CHART_GUID_PFX = "chart_"
_CHART_STATE = Path(__file__).resolve().parent.parent / "state" / "chart_map.json"
# chart guid -> 榜单条目（key/rank/title/year/poster/rating）
_chart_items: dict[str, dict] = {}
# chart guid -> 已解析出的真实在线 guid
_chart_map: dict[str, str] = {}
# 在线 guid -> 资源直链最近一次刷新时间（strm 点开时超时自动重搜保鲜）
_chart_fresh: dict[str, float] = {}
_CHART_LINK_TTL = 6 * 3600   # 资源站直链一般几小时到几天，6 小时保底足够新
_chart_locks: dict[str, asyncio.Lock] = {}


def _chart_load() -> None:
    global _chart_items, _chart_map, _chart_fresh
    try:
        j = json.loads(_CHART_STATE.read_text())
        _chart_items = j.get("items", {})
        _chart_map = j.get("map", {})
        _chart_fresh = j.get("fresh", {})
        _log.warning(f"[charts] 启动加载 items={len(_chart_items)} map={len(_chart_map)}")
    except Exception as _e:
        _chart_items, _chart_map, _chart_fresh = {}, {}, {}
        _log.warning(f"[charts] 启动加载失败: {type(_e).__name__}: {_e}")


def _chart_flush() -> None:
    try:
        tmp = _CHART_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"items": _chart_items, "map": _chart_map,
                                   "fresh": _chart_fresh}, ensure_ascii=False))
        tmp.replace(_CHART_STATE)
    except Exception:
        pass


def _chart_guid(key: str, ent: dict) -> str:
    raw = (ent.get("raw_title") or ent.get("title") or "").strip()
    h = hashlib.md5(f"{key}:{raw}:{ent.get('year', '')}".encode()).hexdigest()[:24]
    return _CHART_GUID_PFX + h


def _find_cached_brief(ent: dict) -> dict | None:
    """榜单条目若与已缓存的在线条目同名同年，直接复用（点开即播零等待）。"""
    nt, yr = _norm_title(ent.get("title", "")), (ent.get("year") or "").strip()
    best, bestn = None, -1
    for b in store._titles.values():
        if _norm_title(b.get("title", "")) != nt:
            continue
        if yr and (b.get("year") or "").strip() and (b.get("year") or "").strip() != yr:
            continue
        n = sum(len(e) for e in b.get("lines", {}).values())
        if n > bestn:
            best, bestn = b, n
    return best


def _chart_map_get(guid: str) -> str:
    """已解析的映射直接返回（各路由入口做无感转接）。"""
    if guid.startswith(_CHART_GUID_PFX):
        return _chart_map.get(guid, "")
    return ""


async def _chart_resolve(guid: str, max_age: float | None = None) -> str:
    """把 chart guid 解析成真实在线 guid：搜索该片名并记住映射。

    max_age=None：有映射且资源在库即直接返回（飞牛客户端详情流程）。
    max_age=秒数：映射时间超过该值就重新实时搜索（strm 点开即实时搜资源，
    保证拿到的是新鲜直链；资源站直链本身会过期）。
    """
    if not guid.startswith(_CHART_GUID_PFX):
        return ""
    real = _chart_map.get(guid)
    if real and store.get_title_by_guid(real) and (
            max_age is None
            or time.time() - _chart_fresh.get(real, 0) < max_age):
        return real
    ent = _chart_items.get(guid)
    if not ent:
        # 进程重启后内存为空：从榜单缓存按 guid 反查条目
        try:
            import charts
            for key in charts.CHARTS:
                for e in await charts.get_chart(key):
                    if _chart_guid(key, e) == guid:
                        ent = {"key": key, "rank": e.get("rank", 0),
                               "title": e.get("title", ""),
                               "raw_title": e.get("raw_title", ""),
                               "year": e.get("year", ""),
                               "poster": e.get("poster", ""),
                               "rating": e.get("rating", "")}
                        _chart_items[guid] = ent
                        break
                if ent:
                    break
        except Exception:
            _log.exception("[charts] guid 反查失败")
        if not ent:
            return ""
    lock = _chart_locks.setdefault(guid, asyncio.Lock())
    async with lock:
        real = _chart_map.get(guid)
        if real and store.get_title_by_guid(real) and (
                max_age is None
                or time.time() - _chart_fresh.get(real, 0) < max_age):
            return real
        # 明确点击，愿意多等：给到 6s 预算（默认搜索 2.5s）
        # 先搜纯中文标题（资源站命中率最高），失败再试 raw_title
        nt, yr = _norm_title(ent.get("title", "")), (ent.get("year") or "").strip()
        for kw in (ent.get("title"), ent.get("raw_title") or ent.get("title")):
            if not kw:
                continue
            try:
                results = await online_search(kw, budget=3.5)
            except Exception:
                results = []
            cand = []
            best_exact = None   # (可播集数, guid)：同名候选里集数最多者优先
            for r in results:
                b = store.get_title_by_guid(r.get("guid", ""))
                if not b or not sum(len(e) for e in b.get("lines", {}).values()):
                    continue
                nb = _norm_title(b.get("title", ""))
                by = (b.get("year") or "").strip()
                if yr and by and by != yr:
                    continue
                if nb == nt:
                    n_eps = sum(len(e) for e in b.get("lines", {}).values())
                    if best_exact is None or n_eps > best_exact[0]:
                        best_exact = (n_eps, r["guid"])
                elif nt and (nt in nb or nb in nt):
                    cand.append(r["guid"])      # 包含关系：次优
            if best_exact:
                pick = best_exact[1]
            elif cand:
                pick = cand[0]
            else:
                pick = ""
            if pick:
                _chart_map[guid] = pick
                _chart_fresh[pick] = time.time()
                _chart_flush()
                _log.warning(f"[charts] 「{ent.get('title')}」实时搜索到可播资源")
                return pick
        _log.warning(f"[charts] 「{ent.get('title')}」未找到可播资源")
        # 实时搜索失败时回退旧映射兜底（有旧资源总比直接失败好）
        real = _chart_map.get(guid)
        if real and store.get_title_by_guid(real):
            return real
    return ""


async def _resolve_tv_charts():
    """解析剧集/综艺的集数（每集 strm 需要集数信息）。

    已解析出多集的跳过；只解析出 0/1 集的重搜（可能之前匹配到了
    单集版本，换个资源能有完整集数）。
    """
    import charts as _ch
    for k2, info2 in _ch.CHARTS.items():
        if info2.get("subject_type") != "TV":
            continue
        for e2 in await _ch.get_chart(k2):
            g2 = _chart_guid(k2, e2)
            r0 = _chart_map.get(g2)
            b0 = store.get_title_by_guid(r0) if r0 else None
            if b0 and b0.get("lines") and \
                    sum(len(e) for e in b0.get("lines", {}).values()) > 1:
                continue
            await _chart_resolve(g2, max_age=0)
            await asyncio.sleep(3)


def _charts_loop_factory():
    async def _charts_loop():
        # 启动稍等片刻再校验；之后每天一轮：榜单数据满 7 天才重抓
        # （豆瓣周更节奏），strm 同步 + 预热每天补（直链寿命只有几小时）
        await asyncio.sleep(30)
        while True:
            try:
                import charts
                st = charts.charts_state()
                now = time.time()
                stale = (not st) or min(
                    v.get("fetched_at", 0) for v in st.values()) < now - 7 * 86400
                if stale:
                    r = await charts.refresh_all()
                    _log.warning(f"[charts] 定时刷新 ok={r.get('ok')} "
                                 f"{({k: v.get('count') for k, v in r.get('stats', {}).items()})}")
                    # 每周刷榜后：解析剧集/综艺的集数（每集 strm 需要集数信息）。
                    # 已有线路的跳过；每 3 秒一个，约百来部，几十分钟内完成。
                    try:
                        await _resolve_tv_charts()
                    except Exception:
                        _log.exception("[charts] 剧集解析失败")
                # 榜单落成 strm/nfo/海报（豆瓣仓库影视墙），幂等。
                # 含海报下载，放线程池跑，不阻塞事件循环。
                try:
                    import chartstrm
                    st = await asyncio.to_thread(chartstrm.sync_strm)
                    _log.warning("[charts] strm 同步 " +
                                 " ".join(f"{k}={v['count']}" for k, v in st.items()))
                except Exception:
                    _log.exception("[charts] strm 同步失败")
                # 预热改为"点谁热谁附近"（见 _schedule_neighbor_warm）：
                # 全量预热每天向每个资源站发几百个请求，易触发风控，已废弃
            except Exception:
                _log.exception("[charts] 刷新失败")
                await asyncio.sleep(3600)
                continue
            await asyncio.sleep(24 * 3600)   # 每天巡检一次（榜单满 7 天才重抓）
    return _charts_loop


# 点开某条后，后台顺带预热同榜单相邻几部：流量跟着用户真实兴趣走，
# 每次点击最多额外 5 个搜索（间隔 3 秒），资源站几乎无感。
_chart_warming: set[str] = set()


def _schedule_neighbor_warm(guid: str) -> None:
    ent = _chart_items.get(guid)
    if not ent:
        return

    async def _work():
        try:
            import charts
            items = await charts.get_chart(ent["key"])
            key = ent["key"]
            # 倒序预热（用户指定）：从点开的这部起，按添加时间往更早的方向热
            # （创建顺序=榜单排名顺序，点谁就从谁的位置接着往回）
            idx = next((i for i, e in enumerate(items)
                        if _chart_guid(key, e) == guid), len(items) - 1)
            warmed = 0
            for off in range(len(items)):
                if warmed >= 5:
                    break
                e = items[(idx - off) % len(items)]
                g = _chart_guid(key, e)
                if g in _chart_warming:
                    continue
                r0 = _chart_map.get(g)
                if r0 and (time.time() - _chart_fresh.get(r0, 0)
                           < _CHART_LINK_TTL):
                    continue
                _chart_warming.add(g)
                try:
                    await _chart_resolve(g, max_age=0)
                    warmed += 1
                finally:
                    _chart_warming.discard(g)
                await asyncio.sleep(3)
        except Exception:
            _log.exception("[charts] 邻近预热失败")

    asyncio.create_task(_work())


def _line_pool(og: str) -> list[str]:
    """候选线路（按实测速度排序）：直链优先，其次解析型。"""
    brief = store.get_title_by_guid(og)
    if not brief:
        return []
    pool = [ln for ln, eps in brief.get("lines", {}).items()
            if any(e.get("direct") for e in eps)]
    if not pool:
        pool = [ln for ln, eps in brief.get("lines", {}).items()
                if any(e.get("resolve") for e in eps)]
    pool.sort(key=lambda ln: (_speed_rank(ln.split("::", 1)[0]), ln))
    return pool


async def _validated_line(request: Request, og: str, ep_idx: int | None,
                          pool: list[str]) -> str:
    """按速度顺序实际拉一次播放列表验活，跳过死链/超时；全死返回空。

    资源站直链会过期（6h 缓存期内也可能死），光按速度排会选中死链。
    """
    if not pool:
        return ""
    try:
        client = ext_client(request)
    except Exception:
        return pool[0]
    for ln in pool[:4]:
        target = store.resolve_episode(og, ln, ep_idx or 0)
        if not target or target.get("resolve") or not target.get("url"):
            continue
        try:
            r = await client.get(target["url"],
                                 headers=target.get("headers") or None,
                                 timeout=4)
        except Exception:
            continue
        if r.status_code == 200 and "#EXTM3U" in (r.text or ""):
            return ln
    return ""


def _fastest_line(og: str) -> str:
    """有直链的线路里按实测 EWMA 速度选最快（旧接口，保留兼容）。"""
    pool = _line_pool(og)
    return pool[0] if pool else ""


def _chart_mg(og: str, ep_idx: int | None = None) -> str:
    """榜单在线 guid -> 对应的 media guid（电影取正片，剧集取指定/续播集）。"""
    mg = ""
    brief = store.get_title_by_guid(og)
    if ep_idx is not None:
        egs = store.tv_episode_guids(og)
        if egs:
            n = ep_idx if 0 <= ep_idx < len(egs) else len(egs) - 1
            mg = ep_media_guid(egs[n])
    if not mg and brief and inj.is_tv(brief):
        egs = store.tv_episode_guids(og)
        if egs:
            target_eg, _ts = history.resume_episode(egs)
            mg = ep_media_guid(target_eg or egs[0])
    if not mg:
        mg = media_guid(og)
    return mg


def _chart_play_redirect(request: Request, og: str, ep_idx: int | None = None,
                         line: str = ""):
    """chartplay 共用出口：解析出的 og（+可选集序号）-> 302 到 HLS preset。"""
    mg = _chart_mg(og, ep_idx)
    url = f"{str(request.base_url).rstrip('/')}{ONLINE_PREFIX}/{mg}/preset.m3u8"
    # 选线：优先传入的已验证线路，其次按实测速度，最后兜底 best_line
    best = line or _fastest_line(og) or store.best_line(og)
    if best:
        url += "?line=" + urllib.parse.quote(best, safe="")
    return RedirectResponse(url, status_code=302)


@app.get("/chartplay/{guid}.m3u8")
@app.get("/chartplay/{guid}")
async def chartplay(guid: str, request: Request):
    """strm 直连播放入口：豆瓣仓库里的 strm 文件指向这里。

    解析榜单条目 -> 电影取正片 / 剧集取智能续播集 -> 302 到 HLS preset。
    """
    # 装饰器自下而上注册，通配路由先命中，guid 会带上 .m3u8 后缀
    guid = guid.removesuffix(".m3u8")
    # 点海报：映射 6 小时内视为新鲜（预热/近期点过）直接秒开；
    # 超过 6 小时才实时重搜（资源站直链会过期）。搜索失败回退旧映射。
    real = await _chart_resolve(guid, max_age=_CHART_LINK_TTL)
    if not real:
        return Response("no playable resource", status_code=404)
    # 验活选线：跳过死链；全死则强制重搜一次拿新直链
    line = await _validated_line(request, real, None, _line_pool(real))
    if not line:
        fresh = await _chart_resolve(guid, max_age=0)
        if fresh:
            real = fresh
            line = await _validated_line(request, real, None, _line_pool(real))
    # 点谁热谁附近：顺带预热同榜单相邻 5 部，下次点隔壁就是秒开
    _schedule_neighbor_warm(guid)
    mg = _chart_mg(real, 0)
    picked = _picked_from(mg, line, 0)
    if not picked:
        return Response("not found", status_code=404)
    # App/mediasrv 的 strm 直连不认 HLS → 渐进式 MKV；网页继续给 HLS 清单。
    if _wants_progressive(request) and not request.scope.get("fnmedia_force_hls"):
        return await _relay_mkv(picked, request)
    # 直接返回媒体清单（200）。官方 mediasrv 对 strm 的 302 会判“STRM 直连播放异常(-99985)”，
    # 原生播放器也不解析 master，所以这里跳过 preset/302，一次性给出可播清单。
    return await _render_main(mg, picked, request)


@app.get("/chartplay/{guid}/ep{num}.m3u8")
@app.get("/chartplay/{guid}/ep{num}")
async def chartplay_ep(guid: str, num: str, request: Request):
    """每集 strm 入口：/chartplay/<guid>/ep<N>.m3u8，N 为 0 起集序。"""
    guid = guid.removesuffix(".m3u8")
    num = num.removesuffix(".m3u8")
    real = await _chart_resolve(guid, max_age=_CHART_LINK_TTL)
    if not real:
        return Response("no playable resource", status_code=404)
    try:
        n = int(num)
    except ValueError:
        return Response("bad episode", status_code=404)
    line = await _validated_line(request, real, n, _line_pool(real))
    if not line:
        fresh = await _chart_resolve(guid, max_age=0)
        if fresh:
            real = fresh
            line = await _validated_line(request, real, n, _line_pool(real))
    _schedule_neighbor_warm(guid)
    mg = _chart_mg(real, n)
    picked = _picked_from(mg, line, n)
    if not picked:
        return Response("not found", status_code=404)
    if _wants_progressive(request) and not request.scope.get("fnmedia_force_hls"):
        return await _relay_mkv(picked, request)
    return await _render_main(mg, picked, request)


@app.get("/chartplay/{guid}/main.m3u8")
async def chartplay_main(guid: str, request: Request):
    """App 的 strm 通道会把文件名替换成 main.m3u8 再取（实测）
    —— strm 改写成 /chartplay/<guid>/main.m3u8；名字是清单，这里始终给 HLS。"""
    request.scope["fnmedia_force_hls"] = True
    return await chartplay(guid, request)


@app.get("/chartplay/{guid}/ep{num}/main.m3u8")
async def chartplay_ep_main(guid: str, num: str, request: Request):
    request.scope["fnmedia_force_hls"] = True
    return await chartplay_ep(guid, num, request)


@app.head("/chartplay/{guid}/ep{num}/main.m3u8")
async def chartplay_ep_main_head(guid: str, num: str, request: Request):
    return Response(status_code=200, headers={
        "Content-Type": "application/vnd.apple.mpegurl",
        "Cache-Control": "no-cache",
        "Access-Control-Allow-Origin": "*"})


@app.head("/chartplay/{guid}/main.m3u8")
async def chartplay_main_head(guid: str, request: Request):
    ct = "application/vnd.apple.mpegurl"
    return Response(status_code=200, headers={
        "Content-Type": ct, "Cache-Control": "no-cache",
        "Access-Control-Allow-Origin": "*"})


# 官方 mediasrv 探测 strm 时先发 HEAD；FastAPI 的 GET 路由不自动挂 HEAD，
# 请求会落到兜底路由被透传给官方（返回 SPA HTML）→ 判 STRM 异常(-99985)。
# 这里显式应答 HEAD，给出正确的 HLS Content-Type，不触发清单构建。
@app.head("/chartplay/{guid}.m3u8")
@app.head("/chartplay/{guid}")
async def chartplay_head(guid: str, request: Request):
    ct = ("video/mp4" if _wants_progressive(request)
          else "application/vnd.apple.mpegurl")
    h = {"Content-Type": ct, "Cache-Control": "no-cache",
         "Access-Control-Allow-Origin": "*"}
    if ct.startswith("video/"):
        h["Accept-Ranges"] = "none"
    return Response(status_code=200, headers=h)


@app.head("/chartplay/{guid}/ep{num}.m3u8")
@app.head("/chartplay/{guid}/ep{num}")
async def chartplay_ep_head(guid: str, num: str, request: Request):
    ct = ("video/mp4" if _wants_progressive(request)
          else "application/vnd.apple.mpegurl")
    h = {"Content-Type": ct, "Cache-Control": "no-cache",
         "Access-Control-Allow-Origin": "*"}
    if ct.startswith("video/"):
        h["Accept-Ranges"] = "none"
    return Response(status_code=200, headers=h)


@app.head(f"{ONLINE_PREFIX}/{{mg}}/main.m3u8")
@app.head(f"{ONLINE_PREFIX}/{{mg}}/preset.m3u8")
async def hls_head(mg: str):
    return Response(status_code=200,
                    headers={"Content-Type": "application/vnd.apple.mpegurl",
                             "Cache-Control": "no-cache",
                             "Access-Control-Allow-Origin": "*"})


def _wants_progressive(request: Request) -> bool:
    """App/mediasrv 的 strm 直连不支持 HLS，需要渐进式封装；
    浏览器（网页 hls.js）继续走媒体清单。"""
    ua = (request.headers.get("user-agent") or "").lower()
    if not ua:
        return True
    browser = any(k in ua for k in ("mozilla", "chrome", "safari",
                                    "firefox", "edg/"))
    return not browser


async def _relay_mkv(picked: dict, request: Request):
    """ffmpeg remux 源 HLS 为 MKV 渐进流（-c copy，不转码），边生成边下发。"""
    await _resolve_if_needed(picked, request)
    src = picked.get("url") or ""
    if not re.search(r"\.m3u8(\?|$)", src, re.I):
        return RedirectResponse(src, status_code=302)
    args = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin"]
    hdr = picked.get("headers") or {}
    if hdr.get("Referer"):
        args += ["-referer", hdr["Referer"]]
    if hdr.get("User-Agent"):
        args += ["-user_agent", hdr["User-Agent"]]
    args += ["-analyzeduration", "20000000", "-probesize", "20000000",
             "-i", src, "-map", "0:v:0?", "-map", "0:a:0?",
             "-c", "copy", "-bsf:a", "aac_adtstoasc",
             "-f", "mp4", "-movflags",
             "frag_keyframe+empty_moov+default_base_moof", "pipe:1"]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
    except Exception as exc:
        _log.warning("[relay] ffmpeg 启动失败: %r", exc)
        return Response(f"relay fail {type(exc).__name__}", status_code=502)

    async def gen():
        try:
            while True:
                chunk = await proc.stdout.read(262144)
                if not chunk:
                    break
                yield chunk
        finally:
            try:
                if proc.returncode is None:
                    proc.kill()
            except Exception:
                pass

    return StreamingResponse(
        gen(), media_type="video/mp4",
        headers={"Access-Control-Allow-Origin": "*",
                 "Cache-Control": "no-cache", "Accept-Ranges": "none"})




async def _fix_direct_links(request: Request, resp: Response) -> Response:
    """飞牛 0.9.x 的 strm 直连不支持 HLS（社区/LibreTV 实测）。
    /stream 返回的 direct_link_qualities[].url 若是 m3u8 必须置 is_m3u8=true，
    否则播放器按“文件”处理直接报 -99985。quark 的 .mp4 落地成 HLS 也在这里纠正。"""
    import json
    try:
        data = json.loads(resp.body)
    except Exception:
        return resp
    d = data.get("data") if isinstance(data, dict) else None
    if not isinstance(d, dict):
        return resp
    qs = d.get("direct_link_qualities") or []
    if not isinstance(qs, list):
        return resp
    changed = False
    for q in qs:
        if not isinstance(q, dict):
            continue
        u = str(q.get("url") or "")
        if not u:
            continue
        is_hls = "/chartplay/" in u or u.split("?")[0].lower().endswith(".m3u8")
        if not is_hls and u.startswith("http"):
            try:
                r = await ext_client(request).get(u, headers={"Range": "bytes=0-1"},
                                                follow_redirects=True, timeout=4)
                ct = (r.headers.get("content-type") or "").lower()
                is_hls = "mpegurl" in ct or "m3u8" in ct
            except Exception:
                pass
        if is_hls and not q.get("is_m3u8"):
            q["is_m3u8"] = True
            changed = True
    _log.info("[stream-q] %s", json.dumps(
        {k: d.get(k) for k in ("is_direct_link", "direct_link_enable",
                               "direct_link_qualities", "cloud_storage_info")},
        ensure_ascii=False)[:1200])
    if changed:
        _log.info("[stream] 标记 is_m3u8: %s", [str(q.get("url"))[:70] for q in qs])
        return JSONResponse(data, status_code=resp.status_code,
                            headers={"Content-Type": "application/json; charset=utf-8"})
    return resp


@app.get("/v/api/v1/search/list")
async def search_list(request: Request):
    t0 = time.time()
    local = await forward_upstream(request)
    q = request.query_params.get("q", "").strip()
    try:
        import json
        data = json.loads(local.body)
    except Exception:
        return local
    if not isinstance(data, dict):
        return local
    items = data.get("data")
    if not isinstance(items, list):
        items = []
    # 用户指定：搜索结果里去掉豆瓣仓库（榜单墙）的本地条目，
    # 只留本地真实影片 + 在线资源。条目自带所属媒体库名（ancestor_name），
    # 墙条目库名均含"豆瓣"，以此识别最可靠。
    if items:
        items = [it for it in items if not (
            isinstance(it, dict) and "豆瓣" in (it.get("ancestor_name") or ""))]
    online = []
    if q and _should_online(q):
        # 硬性时间盒：本地 + 在线合计不超过 3 秒，到点查到什么返回什么
        budget = max(0.3, _SEARCH_BUDGET - (time.time() - t0))
        try:
            # 超时由 search_all 内部兜住，这里不再套 wait_for，避免把
            # 已经抓到一半的结果整个取消掉
            online = await online_search(q, budget)
        except Exception:
            online = []
    # 在线片库更齐全，默认把在线结果排到前面；可在管理页关闭
    if config.get().get("online_first", True):
        data["data"] = online + items
    else:
        data["data"] = items + online
    return JSONResponse(data, status_code=200,
                        headers={"Content-Type": "application/json; charset=utf-8"})


# ------------------------------------------------------------- 详情 / 播放

@app.get("/v/api/v1/item/{guid}")
async def item_detail(guid: str, request: Request):
    # 豆瓣榜单条目：懒加载解析成真实在线资源后再继续
    if guid.startswith(_CHART_GUID_PFX):
        real = await _chart_resolve(guid)
        if not real:
            return JSONResponse({"code": 1, "msg": "榜单条目暂无可播资源，稍后重试",
                                 "data": None}, status_code=200)
        guid = real
    # 伪造的 Season / Episode 节点
    if store.get_episode(guid):
        ep = store.get_episode(guid)
        data = inj._base_item(
            guid=guid, type="Episode", title=ep["ep_title"],
            parent_guid=ep["season_guid"], parent_title="第 1 季",
            tv_title=ep["title"], season_number=1, episode_number=ep["index"] + 1,
            number_of_seasons=1, can_play=1,
            media_guid=ep_media_guid(guid), video_guid=ep_video_guid(guid))
        return JSONResponse({"code": 0, "msg": "", "data": data})
    from store import season_guid as _sg
    # 反查 season guid
    tv = None
    for g in store._titles:
        if _sg(g) == guid:
            tv = g
            break
    if tv:
        brief = store.get_title_by_guid(tv)
        data = inj._base_item(
            guid=guid, type="Season", title="第 1 季", parent_guid=tv,
            parent_title=brief["title"], tv_title=brief["title"],
            season_number=1, number_of_seasons=1,
            number_of_episodes=store.episode_count(tv), can_play=None,
            poster=inj._poster(brief.get("poster")))
        return JSONResponse({"code": 0, "msg": "", "data": data})
    brief = store.get_title_by_guid(guid)
    if not brief:
        return await forward_upstream(request)
    return JSONResponse({"code": 0, "msg": "", "data": inj.detail_item(brief)})


@app.get("/v/api/v1/season/list/{guid}")
async def season_list_route(guid: str, request: Request):
    guid = _chart_map_get(guid) or guid
    brief = store.get_title_by_guid(guid)
    if not brief or not inj.is_tv(brief):
        return await forward_upstream(request)
    return JSONResponse({"code": 0, "msg": "", "data": inj.season_list(brief)})


@app.get("/v/api/v1/episode/list/{guid}")
async def episode_list_route(guid: str, request: Request):
    guid = _chart_map_get(guid) or guid
    # guid 可能是伪造的 season guid，也可能是 tv guid
    tv = None
    from store import season_guid as _sg
    for g in store._titles:
        if _sg(g) == guid:
            tv = g
            break
    if not tv:
        brief = store.get_title_by_guid(guid)
        if brief and inj.is_tv(brief):
            tv = guid
    if not tv:
        return await forward_upstream(request)
    return JSONResponse({"code": 0, "msg": "",
                         "data": inj.episode_list(store.get_title_by_guid(tv))})


@app.get("/v/api/v1/stream/list/{guid}")
async def stream_list(guid: str, request: Request):
    guid = _chart_map_get(guid) or guid
    ep = store.get_episode(guid)
    target = None
    if ep:
        sl = inj.episode_stream_list(ep)
        target = store.get_episode_target(guid)
    else:
        brief = store.get_title_by_guid(guid)
        if not brief:
            return await forward_upstream(request)
        sl = inj.stream_list(brief)
        if inj.is_tv(brief):
            # 标题播放键实际播放智能续播集，线路菜单也以该集为准
            egs = store.tv_episode_guids(guid)
            if egs:
                target = store.get_episode_target(egs[0])
        else:
            target = store.resolve_media_guid(media_guid(guid))
    quals = _qualities(target) if target else []
    if quals:
        sl["video_streams"][0]["resolution_type"] = quals[0]["resolution"]
        sl["video_streams"][0]["bps"] = quals[0]["bitrate"]
        sl["qualities"] = quals
        sl["cloud_storage_info"] = None
    return JSONResponse({"code": 0, "msg": "", "data": sl})


@app.post("/v/api/v1/play/info")
async def play_info(request: Request):
    import json
    body = json.loads(await request.body() or b"{}")
    guid = body.get("item_guid", "")
    guid = _chart_map_get(guid) or guid
    ep = store.get_episode(guid)
    rec = history.get(guid)
    if ep:
        info = inj.episode_play_info(ep)
        if rec:
            info["ts"] = rec.get("ts", 0)
        return JSONResponse({"code": 0, "msg": "", "data": info})
    brief = store.get_title_by_guid(guid)
    if not brief:
        # 季 guid 也可能被当播放键：映射回所属剧集
        for _og in list(store._titles):
            if season_guid(_og) == guid:
                brief = store.get_title_by_guid(_og)
                guid = _og
                break
    if not brief:
        _log.info("[dbg-fwd] play/info guid=%r", guid)
        return await forward_upstream(request)
    # 多集（TV）：标题播放键 → 智能续播（没看过=第1集；看过未看完=该集+进度；
    # 已看完=下一集）。返回该集的 play info，后续 stream/play 都按集走。
    if inj.is_tv(brief):
        ep_guids = store.tv_episode_guids(guid)
        if ep_guids:
            target_eg, resume_ts = history.resume_episode(ep_guids)
            if target_eg:
                ep = store.get_episode(target_eg)
                if ep:
                    info = inj.episode_play_info(ep)
                    info["ts"] = resume_ts
                    # 客户端是拿「点进来的 guid」去校验的：保持 guid/type/item 与请求一致，
                    # 只把 media/video 指向要播的那一集（续播逻辑不变）。
                    # 否则 iOS 会认为条目已被移动/删除，弹「文件不存在」。
                    info["guid"] = guid
                    info["type"] = "TV"
                    info["parent_guid"] = ""
                    info["grand_guid"] = guid
                    info["item"] = inj.detail_item(brief)
                    return JSONResponse({"code": 0, "msg": "", "data": info})
    info = inj.play_info(brief)
    if rec:
        info["ts"] = rec.get("ts", 0)  # 续播位置（秒），播放器据此恢复
    return JSONResponse({"code": 0, "msg": "", "data": info})


def _line_choices(target: dict) -> list[dict]:
    """该播放目标可切换的线路：按资源站去重（同一站直链优先于 share 页），
    当前播放线路排第一。"""
    raw = store.target_lines(target)
    cur = target.get("line")
    # 当前线路置顶，其余直链在前、可解析页在后
    raw.sort(key=lambda t: (t["line"] != cur, not t["m3u8"]
                            and not re.search(r"\.mp4(\?|$)", t["url"], re.I),
                            t.get("resolve", False)))
    out, seen_provider, seen_name = [], set(), set()
    for t in raw:
        provider = t["line"].split("::", 1)[0]
        name = _PROVIDER_CN.get(provider, provider)
        if provider in seen_provider:
            continue
        # 极端情况下不同 provider 映射到同名，加序号区分
        if name in seen_name:
            k = 2
            while f"{name}{k}" in seen_name:
                k += 1
            name = f"{name}{k}"
        seen_provider.add(provider)
        seen_name.add(name)
        out.append({**t, "label": name})
    # 保持当前线路第一
    out.sort(key=lambda t: t["line"] != cur)
    return out


def _line_bitrate(line: str, lines: list[str]) -> int:
    # 用 9000 万段的稳定整数编码线路，避免与真实码率（通常<3000万）冲突
    try:
        idx = lines.index(line)
    except ValueError:
        idx = 0
    return 90_000_000 + idx * 10001


def _line_of_bitrate(br, lines: list[str]) -> str | None:
    try:
        b = int(br or 0)
    except (TypeError, ValueError):
        return None
    if 90_000_000 <= b < 91_000_000:
        idx = (b - 90_000_000) // 10001
        if 0 <= idx < len(lines):
            return lines[idx]
    return None


def _qualities(target: dict) -> list[dict]:
    """把每条播放线路表达成播放器「清晰度」菜单里的一个可选项。"""
    lines = _line_choices(target)
    if len(lines) <= 1:
        return []
    out = []
    for i, t in enumerate(lines):
        out.append({
            "resolution": t.get("label") or _friendly_line(t["line"]),
            "bitrate": 90_000_000 + i * 10001,
            "progressive": True,
            "is_m3u8": False,  # 置 False 才不会被菜单项置灰
        })
    return out


@app.post("/v/api/v1/stream")
async def stream_post(request: Request):
    import json
    body = json.loads(await request.body() or b"{}")
    # 播放器有时只带 video_guid（如剧集标题页的「第 1 集」按钮）
    mg = body.get("media_guid") or body.get("video_guid") or ""
    target = store.resolve_media_guid(mg)
    if not target:
        _log.info("[dbg-fwd] stream mg=%r body=%r", mg,
                  {k: body.get(k) for k in ("item_guid", "media_guid", "video_guid", "guid")})
        r = await forward_upstream(request)
        try:
            _log.info("[stream-body] %s", bytes(r.body)[:900].decode("utf-8", "ignore"))
        except Exception:
            pass
        return await _fix_direct_links(request, r)
    if target.get("kind") == "episode":
        sl = inj.episode_stream_list(target)
    else:
        brief = store.get_title_by_guid(target["online_guid"])
        sl = inj.stream_list(brief)
    f = sl["files"][0]
    v = sl["video_streams"][0]
    quals = _qualities(target)
    if quals:
        # 默认选中第一条线路，让播放器初始分辨率/码率与之一致
        v["resolution_type"] = quals[0]["resolution"]
        v["bps"] = quals[0]["bitrate"]
    return JSONResponse({"code": 0, "msg": "", "data": {
        "file_stream": f, "video_stream": v,
        "audio_streams": [], "subtitle_streams": [],
        "qualities": quals, "cloud_storage_info": None}})


@app.post("/v/api/v1/play/play")
async def play_play(request: Request):
    import json
    body = json.loads(await request.body() or b"{}")
    # 只在 media_guid 为空时用 video_guid 兜底（标题页大播放键走这条）
    mg = body.get("media_guid") or body.get("video_guid") or ""
    base_target = store.resolve_media_guid(mg)
    if not base_target:
        _log.info("[dbg-fwd] play/play mg=%r video=%r body=%r", mg,
                  body.get("video_guid"),
                  {k: body.get(k) for k in ("item_guid", "media_guid", "video_guid", "guid")})
        return await forward_upstream(request)
    # 播放器「清晰度/线路」菜单切换时会带我们编码的 bitrate，据此选线路
    choices = _line_choices(base_target)
    chosen_line = None
    if len(choices) > 1:
        chosen_line = _line_of_bitrate(body.get("bitrate"), [t["line"] for t in choices])
        if chosen_line is None:
            # 播放器没指定线路：选实测最快的源（无数据时保持原线路）
            ranked = sorted(
                choices, key=lambda t: _speed_rank(t["line"].split("::", 1)[0]))
            if ranked and ranked[0]["line"] != base_target.get("line") \
                    and _speed_rank(ranked[0]["line"].split("::", 1)[0]) < \
                    _speed_rank(base_target.get("line", "").split("::", 1)[0]):
                chosen_line = ranked[0]["line"]
    if chosen_line and chosen_line != base_target.get("line"):
        if base_target.get("kind") == "episode" and base_target.get("ep_guid"):
            target = store.get_episode_target(base_target["ep_guid"], chosen_line) or base_target
        else:
            target = store.resolve_episode(
                base_target["online_guid"], chosen_line,
                int(base_target.get("index", 0) or 0))
            if target:
                target = dict(target, online_guid=base_target["online_guid"],
                              ep_guid="", kind="title")
            else:
                target = base_target
    else:
        target = base_target
    await _resolve_if_needed(target, request)
    # mg 已与"标题第一集"或"具体某集"绑定；按源类型返回 HLS 或直链代理
    src_url = target.get("url", "")
    if re.search(r"\.m3u8(\?|$)", src_url, re.I):
        q = urllib.parse.urlencode({"line": target["line"], "index": target["index"]})
        play_link = f"{ONLINE_PREFIX}/{mg}/preset.m3u8?{q}"
        wrapper = "HLS"
    else:
        q = urllib.parse.urlencode({"line": target["line"], "index": target["index"]})
        play_link = f"{ONLINE_PREFIX}/{mg}/direct?{q}"
        wrapper = "MP4"
    return JSONResponse({"code": 0, "msg": "", "data": {
        "audio_guid": "", "audio_index": -1, "hls_time": 6,
        "is_subtitle_external": 0, "media_guid": mg,
        "play_link": play_link, "subtitle_guid": "", "subtitle_index": -1,
        "subtitle_link": "", "video_guid": body.get("video_guid", vg_for(mg)),
        "video_index": 0, "wrapper": wrapper,
        "non_fatal_errno": None, "video_encoder": "",
        "not_supported_resolution": "", "supported_highest_resolution": ""}})


@app.get(f"{ONLINE_PREFIX}/{{mg}}/direct")
async def direct_proxy(mg: str, request: Request):
    """mp4 等非 HLS 直链代理：同源、带 Range 支持（播放器 seek）。"""
    target = store.resolve_media_guid(mg)
    if not target:
        return Response("not found", status_code=404)
    await _resolve_if_needed(target, request)
    src_url = target["url"]
    if re.search(r"\.m3u8(\?|$)", src_url, re.I):
        # 源是 HLS 却走到直链：重定向到 preset
        return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/preset.m3u8", status_code=302)
    fwd = dict(target.get("headers") or {})
    if request.headers.get("range"):
        fwd["Range"] = request.headers["range"]
    try:
        req = ext_client(request).build_request("GET", src_url, headers=fwd)
        r = await ext_client(request).send(req, stream=True)
    except Exception as exc:
        return Response(f"direct fail {type(exc).__name__}", status_code=502)
    drop = {"content-length", "content-encoding", "transfer-encoding",
            "connection", "content-security-policy"}
    h = {k: v for k, v in r.headers.items() if k.lower() not in drop}
    h["Access-Control-Allow-Origin"] = "*"

    async def pump():
        try:
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()

    return StreamingResponse(pump(), status_code=r.status_code, headers=h,
                             media_type=r.headers.get("content-type", "video/mp4"))


@app.get("/v/api/v1/media/range/{mg}")
async def media_range(mg: str, request: Request):
    """iOS/移动端播放器直接拉取 media_guid 字节时走这里：
    在线条目无本地文件，改为返回本代理的 HLS 播放列表（绝对路径）。"""
    target = store.resolve_media_guid(mg)
    if not target:
        return await forward_upstream(request)
    await _resolve_if_needed(target, request)
    src_url = target.get("url", "")
    q = urllib.parse.urlencode({"line": target.get("line", ""),
                                "index": target.get("index", 0)})
    if re.search(r"\.m3u8(\?|$)", src_url, re.I):
        # 直接给媒体清单（部分原生播放器不解析 master）
        return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/main.m3u8?{q}",
                                status_code=302,
                                headers={"Cache-Control": "no-cache",
                                         "Access-Control-Allow-Origin": "*"})
    return RedirectResponse(f"{ONLINE_PREFIX}/{mg}/direct?{q}", status_code=302)


@app.get("/v/api/v1/media/range/{mg}/{sub:path}")
async def media_range_sub(mg: str, request: Request):
    """同上的子路径（播放列表相对请求）兜底。"""
    if not store.resolve_media_guid(mg):
        return await forward_upstream(request)
    url = f"{ONLINE_PREFIX}/{mg}/{sub}"
    if request.url.query:
        url += "?" + request.url.query
    return RedirectResponse(url, status_code=302)


def vg_for(mg: str) -> str:
    t = store.resolve_media_guid(mg)
    if not t:
        return ""
    if t.get("kind") == "episode":
        return ep_video_guid(t["ep_guid"])
    return video_guid(t["online_guid"])


@app.post("/v/api/v1/person/list/{guid}")
async def person_list(guid: str, request: Request):
    if not store.get_title_by_guid(guid) and not store.get_episode(guid):
        return await forward_upstream(request)
    return JSONResponse({"code": 0, "msg": "", "data": {"total": 0, "list": []}})


@app.post("/v/api/v1/play/record")
async def play_record(request: Request):
    import json
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        body = {}
    ig = body.get("item_guid", "")
    if store.get_title_by_guid(ig) or store.get_episode(ig):
        # 记录在线播放进度到本地（继续观看），不上报官方库
        history.record(body)
        return JSONResponse({"code": 0, "msg": "", "data": True})
    return await forward_upstream(request)


@app.delete("/v/api/v1/play/record")
async def play_record_delete(request: Request):
    import json
    ids = []
    try:
        body = await request.body()
        if body:
            j = json.loads(body)
            if isinstance(j, dict):
                g = j.get("item_guid") or j.get("guid")
                ids = g if isinstance(g, list) else ([g] if g else [])
            elif isinstance(j, list):
                ids = [x.get("item_guid") if isinstance(x, dict) else x for x in j]
    except Exception:
        ids = []
    ids = [g for g in ids if g and (store.get_title_by_guid(g) or store.get_episode(g))]
    if ids:
        history.delete(ids)
        return JSONResponse({"code": 0, "msg": "", "data": True})
    return await forward_upstream(request)


@app.get("/v/api/v1/play/list")
async def play_list(request: Request):
    upstream = await forward_upstream(request)
    try:
        import json
        data = json.loads(upstream.body)
    except Exception:
        return upstream
    local_items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(local_items, list):
        local_items = []

    online_items = []
    for rec in history.all():
        ig = rec.get("item_guid", "")
        ep = store.get_episode(ig)
        brief = store.get_title_by_guid(ig)
        if ep:
            brief = store.get_title_by_guid(ep["online_guid"])
        if not brief:
            continue  # 缓存已淘汰的标题不再展示
        online_items.append(inj.history_item(brief, rec, ep))

    # 在线历史按最近播放排序，置顶；按 guid 与官方去重
    online_items.sort(key=lambda x: x.get("_updated_at", 0), reverse=True)
    seen = {x.get("guid") for x in local_items}
    merged = online_items + [x for x in local_items if x.get("guid") not in
                             {o["guid"] for o in online_items}]
    # 剥掉私有字段
    for o in online_items:
        o.pop("_online", None)
        o.pop("_updated_at", None)
        o.pop("_year", None)
    return JSONResponse({"code": 0, "msg": "", "data": merged},
                        headers={"Content-Type": "application/json; charset=utf-8"})


# media/p 的 RPC（quit/checkPlayLink 等）对在线 playLink 直接回 succ
@app.post("/v/api/v1/media/p")
async def media_p(request: Request):
    import json
    try:
        body = json.loads(await request.body() or b"{}")
    except Exception:
        body = {}
    link = body.get("playLink", "")
    if isinstance(link, str) and link.startswith(ONLINE_PREFIX):
        # 在线播放的清晰度/线路切换（resetQuality）等无官方媒体任务，直接成功
        return JSONResponse({"code": 0, "msg": "",
                             "data": {"reqid": body.get("reqid", ""), "result": "succ"}})
    return await forward_upstream(request)


# ------------------------------------------------------------- HLS 代理

def _pick_episode(mg: str, request: Request) -> dict | None:
    # 优先：mg 已绑定具体某集（TV 选集）或标题第一集
    target = store.resolve_media_guid(mg)
    if target:
        # query 可显式覆盖集序/线路（master 变体、STRM/调试用）
        if request.query_params.get("index") is not None or request.query_params.get("line"):
            try:
                idx = int(request.query_params.get("index", target.get("index", 0)))
            except ValueError:
                idx = target.get("index", 0)
            r = store.resolve_episode(
                target["online_guid"], request.query_params.get("line"), idx)
            if r:
                return dict(r, online_guid=target["online_guid"],
                            ep_guid=target.get("ep_guid", ""), kind=target.get("kind"))
        return target
    # 兼容：未在索引中的旧 mg，退回标题解析
    og = store.online_guid_by_media(mg)
    if not og:
        return None
    try:
        index = int(request.query_params.get("index", "0"))
    except ValueError:
        index = 0
    return store.resolve_episode(og, request.query_params.get("line"), index)


def _picked_from(mg: str, line: str | None = None, index: int = 0) -> dict | None:
    """按指定线路/集序取播放目标（供 chartplay 直接渲染媒体清单用）。"""
    t = store.resolve_media_guid(mg)
    if not t:
        return None
    if not line:
        return t
    if t.get("kind") == "episode" and t.get("ep_guid"):
        return store.get_episode_target(t["ep_guid"], line) or t
    r = store.resolve_episode(t["online_guid"], line, index or 0)
    if not r:
        return t
    return dict(r, online_guid=t["online_guid"], ep_guid="", kind="title")


def _seg_url(mg: str, absolute: str, qs: str = "", base: str = "") -> str:
    # 路径必须带 .ts 扩展名：飞牛播放器 1.13 / ffmpeg 系 HLS 解析器会拒绝
    # 无扩展名的分片 URL（"not in allowed_segment_extensions"→Invalid data）。
    # base 非空时输出完整绝对 URL——部分原生 strm 播放器只认绝对地址。
    suffix = f"&{qs}" if qs else ""
    prefix = base.rstrip("/") if base else ""
    return f"{prefix}{ONLINE_PREFIX}/{mg}/seg.ts?u={b64e(absolute)}{suffix}"


async def _resolve_if_needed(picked: dict, request: Request) -> dict:
    """播放页(/share/<id>)在播放时解析出真实媒体地址（原地更新 picked）。"""
    if picked and picked.get("resolve"):
        real = await providers.resolve_share(
            ext_client(request), picked["url"],
            (picked.get("headers") or {}).get("Referer", ""))
        if real:
            picked["url"] = real
            picked["resolve"] = False
    return picked


@app.get(f"{ONLINE_PREFIX}/{{mg}}/preset.m3u8")
async def hls_preset(mg: str, request: Request):
    picked = _pick_episode(mg, request)
    if not picked:
        return Response("not found", status_code=404)
    await _resolve_if_needed(picked, request)
    # play/play 选定线路后会带 line/index；此时只输出该线路，避免与清晰度菜单重复
    explicit_line = request.query_params.get("line")
    if explicit_line:
        targets = [{"line": picked["line"], "url": picked["url"],
                    "m3u8": bool(re.search(r"\.m3u8(\?|$)", picked["url"], re.I)),
                    "resolve": False}]
    else:
        targets = store.target_lines(picked)
    # 枚举该集/正片在各播放线路下的地址；可解析页先解析
    hls_targets = []
    for t in targets:
        if t.get("resolve"):
            real = await providers.resolve_share(
                ext_client(request), t["url"],
                (t.get("headers") or {}).get("Referer", ""))
            if real:
                t["url"] = real
                t["m3u8"] = bool(re.search(r"\.m3u8(\?|$)", real, re.I))
        if t["m3u8"]:
            hls_targets.append(t)
    if not hls_targets:
        return Response("no hls line", status_code=404)

    idx = int(picked.get("index", 0) or 0)

    def variant_uri(t: dict) -> str:
        q = {"index": idx, "line": t["line"]}
        # 透传可能存在的额外选集参数
        return "main.m3u8?" + urllib.parse.urlencode(q)

    if len(hls_targets) == 1:
        # 单线路：直接 302 到媒体清单。飞牛 App 的原生播放器（UA=trim_player）
        # 不解析 master（日志：连拉两次 preset 200 后放弃），顶层给 media playlist 才能起播。
        q = {"index": idx, "line": hls_targets[0]["line"]}
        return RedirectResponse(
            f"{ONLINE_PREFIX}/{mg}/main.m3u8?{urllib.parse.urlencode(q)}",
            status_code=302,
            headers={"Cache-Control": "no-cache",
                     "Access-Control-Allow-Origin": "*"})
    else:
        # 多线路：无 RESOLUTION 的变体，飞牛 HLS 播放器呈现为可切换「线路」
        out = ["#EXTM3U", "#EXT-X-VERSION:3"]
        # 按实测速度排序（快在前），快的线路给更大的 BANDWIDTH，
        # 播放器 ABR 会优先选带宽最大的变体 → 默认走快线
        hls_targets = sorted(
            hls_targets,
            key=lambda t: _speed_rank(t["line"].split("::", 1)[0]))
        for i, t in enumerate(hls_targets):
            name = _friendly_line(t["line"])
            # NAME 供支持的播放器显示线路名；BANDWIDTH 差异化避免被合并
            out.append(f'#EXT-X-STREAM-INF:BANDWIDTH={3000000 - i * 100000},'
                       f'PROGRAM-ID=1,NAME="{name}"')
            out.append(variant_uri(t))
        master = "\n".join(out) + "\n"
    return Response(master, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-cache",
                             "Access-Control-Allow-Origin": "*"})


@app.options(f"{ONLINE_PREFIX}/{{rest:path}}")
@app.options("/v/api/v1/media/range/{rest:path}")
async def hls_cors_preflight(rest: str):
    # 移动/TV 等跨域播放端在拉 m3u8/seg/key 前会先发 OPTIONS；必须本服务直接应答，
    # 否则兜底透传给官方后端（返回 SPA HTML 且无 CORS 头）→ 客户端判跨域失败。
    return Response(status_code=204, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "Access-Control-Allow-Headers": "*",
        "Access-Control-Max-Age": "3600",
        "Content-Length": "0",
    })


_PROVIDER_CN = {
    "baofeng": "暴风", "ffzy": "非凡", "lzi": "量子", "wujin": "无尽",
    "youku": "优酷", "guangsu": "光速", "ruyi": "如意", "jisu": "极速",
    "xinlang": "新狼", "dytt": "电影天堂", "s360": "360",
    "fh": "飞花", "lj": "蓝鲸",
}
_GROUP_CN = {"m3u8": "主线路", "yun": "云播", "ff": "非凡", "uk": "优酷",
             "gs": "光速", "bf": "暴风", "lz": "量子"}


def _friendly_line(key: str) -> str:
    """把 'provider::组名' 转成好认的线路名，如 baofeng::bfzym3u8 -> 暴风。"""
    provider, _, group = key.partition("::")
    pcn = _PROVIDER_CN.get(provider, provider)
    if not group:
        return pcn
    if group in _GROUP_CN:
        return f"{pcn}·{_GROUP_CN[group]}"
    stem = group
    for suf in ("zym3u8", "m3u8", "yun"):
        if stem.endswith(suf):
            stem = stem[:-len(suf)]
            break
    stem = stem.upper() if stem.isascii() and stem else ""
    return f"{pcn}·{stem}" if stem else pcn


def _is_media_playlist(text: str) -> bool:
    return "#EXTINF" in text or "#EXT-X-TARGETDURATION" in text


def _first_variant(text: str, base: str) -> str | None:
    """从 master 播放列表里取第一个变体（子 m3u8）的绝对地址。"""
    uri = None
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        uri = s
        break
    if not uri:
        return None
    return urllib.parse.urljoin(base, uri)


# ------------------------------------------------------------- 分片预取缓存
# 播放器每取一片，后台按顺序把后续分片下好放内存，命中即秒回。
# 只作用于明文 /seg 线路；AES 解密线路（dseg）不预取。
_PF_SEGS = max(0, int(os.environ.get("FNMEDIA_PREFETCH_SEGS", "75") or 0))   # 5min@4s
_PF_MAX_BYTES = max(0, int(os.environ.get("FNMEDIA_PREFETCH_MAX_MB", "256") or 0)) * 1024 * 1024
_PF_RATE = max(0.5, float(os.environ.get("FNMEDIA_PREFETCH_RATE", "2.0") or 2.0))
_PF_IDLE_STOP = 90.0

_pf_cache: "OrderedDict[tuple[str, str], tuple[bytes, str]]" = OrderedDict()
_pf_bytes = 0
_pf_inflight: dict[tuple[str, str], asyncio.Task] = {}
_pf_pl: dict[str, dict] = {}       # mg -> {urls, durs, headers, index, ts}
_pf_cursor: dict[str, int] = {}    # mg -> 播放器最后请求的分片序号
_pf_seen: dict[str, float] = {}    # mg -> 最后活动时间
_pf_tasks: dict[str, asyncio.Task] = {}
_pf_warned: dict[str, float] = {}


def _pf_trim() -> None:
    global _pf_bytes
    while _pf_cache and _pf_bytes > _PF_MAX_BYTES:
        _, (data, _) = _pf_cache.popitem(last=False)
        _pf_bytes -= len(data)


def _pf_clear_mg(mg: str) -> None:
    global _pf_bytes
    for k in [k for k in _pf_cache if k[0] == mg]:
        data, _ = _pf_cache.pop(k)
        _pf_bytes -= len(data)


def _pf_put(mg: str, u: str, data: bytes, ctype: str) -> None:
    global _pf_bytes
    if not _PF_MAX_BYTES or not data or len(data) > 8 * 1024 * 1024:
        return
    old = _pf_cache.pop((mg, u), None)
    if old:
        _pf_bytes -= len(old[0])
    _pf_cache[(mg, u)] = (data, ctype)
    _pf_bytes += len(data)
    _pf_trim()


async def _pf_gc_loop() -> None:
    """兜底回收：10 分钟无播放活动整组释放；总量超限由 LRU 淘汰。"""
    while True:
        await asyncio.sleep(60)
        cutoff = time.monotonic() - 600
        for mg in [m for m, t in _pf_seen.items() if t < cutoff]:
            _pf_seen.pop(mg, None)
            _pf_cursor.pop(mg, None)
            _pf_pl.pop(mg, None)
            _pf_clear_mg(mg)
            _pf_warned.pop(mg, None)
        _pf_trim()


def _pf_warn(mg: str, msg: str) -> None:
    """同一部片 60s 内只告警一次，避免坏源刷屏。"""
    now = time.monotonic()
    if now - _pf_warned.get(mg, 0) < 60:
        return
    _pf_warned[mg] = now
    _log.warning("[pf] %s", msg)


async def _pf_fetch(mg: str, u: str, urls: list, i: int, headers: dict) -> None:
    try:
        r = await app.state.ext.get(urls[i], headers=headers)
        if r.status_code in (200, 206):
            _pf_put(mg, u, r.content, r.headers.get("content-type", "video/mp2t"))
        else:
            _pf_warn(mg, f"seg {i} -> HTTP {r.status_code}")
    except Exception as exc:
        _pf_warn(mg, f"seg {i} fail {type(exc).__name__}")
    finally:
        _pf_inflight.pop((mg, u), None)


async def _pf_worker(mg: str) -> None:
    """从播放器当前位置往后预取，追平窗口后退出；有新请求会再次拉起。"""
    try:
        while True:
            pl = _pf_pl.get(mg)
            if not pl:
                return
            urls, durs = pl["urls"], pl["durs"]
            cur = _pf_cursor.get(mg, -1)
            if cur < 0:
                return
            end = min(cur + _PF_SEGS, len(urls))
            did = False
            for i in range(cur + 1, end):
                if time.monotonic() - _pf_seen.get(mg, 0) > _PF_IDLE_STOP:
                    return
                if _pf_cursor.get(mg, -1) != cur:
                    break          # 播放位置变了，回到外层重新对齐
                u = b64e(urls[i])
                if (mg, u) in _pf_cache or (mg, u) in _pf_inflight:
                    continue
                t0 = time.monotonic()
                task = asyncio.create_task(_pf_fetch(mg, u, urls, i, pl["headers"]))
                _pf_inflight[(mg, u)] = task
                await task
                did = True
                # 预取限速：平均不超过实时码率的 _PF_RATE 倍
                budget = (durs[i] if i < len(durs) else 4.0) / _PF_RATE - (time.monotonic() - t0)
                if budget > 0:
                    await asyncio.sleep(budget)
            if not did:
                return
    finally:
        _pf_tasks.pop(mg, None)


def _pf_note_request(mg: str, u: str) -> None:
    """记录播放器位置并拉起预取。"""
    if not _PF_SEGS:
        return
    pl = _pf_pl.get(mg)
    if not pl:
        return
    idx = pl["index"].get(u)
    if idx is None:
        return
    _pf_seen[mg] = time.monotonic()
    _pf_cursor[mg] = idx
    task = _pf_tasks.get(mg)
    if not task or task.done():
        _pf_tasks[mg] = asyncio.create_task(_pf_worker(mg))


def _pf_range(data: bytes, rng: str) -> tuple[bytes, dict] | None:
    m = re.match(r"bytes=(\d*)-(\d*)\s*$", rng or "")
    if not m:
        return None
    start_s, end_s = m.group(1), m.group(2)
    if not start_s and not end_s:
        return None
    total = len(data)
    if start_s:
        start = int(start_s)
        end = min(int(end_s) if end_s else total - 1, total - 1)
    else:  # bytes=-N
        start = max(0, total - int(end_s))
        end = total - 1
    if start > end or start >= total:
        return None
    return data[start:end + 1], {
        "Content-Range": f"bytes {start}-{end}/{total}",
        "Content-Length": str(end - start + 1)}


@app.get(f"{ONLINE_PREFIX}/{{mg}}/main.m3u8")
async def hls_main(mg: str, request: Request):
    picked = _pick_episode(mg, request)
    if not picked:
        return Response("not found", status_code=404)
    return await _render_main(mg, picked, request)


async def _render_main(mg: str, picked: dict, request: Request):
    await _resolve_if_needed(picked, request)
    _seg_base = str(request.base_url).rstrip("/")
    src_url, headers = picked["url"], picked["headers"]
    # 跟随嵌套 master（如 index.m3u8 -> 3000k/hls/mixed.m3u8），最多 4 层
    cur, text = src_url, None
    for _ in range(4):
        try:
            r = await ext_client(request).get(cur, headers=headers)
            if r.status_code != 200:
                return Response(f"upstream {r.status_code}", status_code=502)
            text = r.text
        except Exception as exc:
            return Response(f"fetch fail {type(exc).__name__}", status_code=502)
        if _is_media_playlist(text):
            break
        nxt = _first_variant(text, cur)
        if not nxt or nxt == cur:
            break
        cur = nxt
    # AES-128 加密 HLS：飞牛播放器兼容性差（报 HTTP 错误），打上标记，
    # 自动选线时把这类线路排到最后（全部都加密时仍可用）
    if re.search(r"#EXT-X-KEY:METHOD=(?!NONE)[A-Za-z0-9-]+", text):
        provider = (picked.get("line") or "").split("::", 1)[0]
        if provider:
            st = _seg_stats.setdefault(
                provider, {"ewma_ms": 2000.0, "n": 0, "fails": 0, "last": 0.0})
            if not st.get("encrypted"):
                st["encrypted"] = 1
                _seg_flush()
            _log.warning(f"[line] {provider} 为 AES 加密 HLS，自动选线将回避")
    base_url = cur  # 分片相对地址以最终媒体列表为基准

    sel_qs = ""
    if picked.get("line"):
        sel_qs = f"line={urllib.parse.quote(picked['line'])}&index={picked['index']}"

    # AES-128 服务端解密：密钥由本代理获取并缓存，分片解密后按明文 TS 下发，
    # 播放列表删掉 EXT-X-KEY 行——任何播放器都能直接播
    dseg_ctx = None
    m_key = re.search(r'#EXT-X-KEY:METHOD=AES-128[^\n]*URI="([^"]+)"(?:[^\n]*IV=0x([0-9a-fA-F]+))?', text)
    if m_key:
        key_url = urllib.parse.urljoin(base_url, m_key.group(1))
        key = await _get_hls_key(key_url, ext_client(request), picked.get("headers") or {})
        if key:
            dseg_ctx = {"key_url": key_url, "iv": (m_key.group(2) or "").lower()}

    seq_base = 0
    m_seq = re.search(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text)
    if m_seq:
        seq_base = int(m_seq.group(1))
    seg_i = 0
    out_lines = []
    seg_urls: list[str] = []
    seg_durs: list[float] = []
    last_dur = 4.0
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF:"):
            try:
                last_dur = float(line.split(":", 1)[1].split(",")[0])
            except ValueError:
                last_dur = 4.0
            out_lines.append(raw)
        elif line.startswith("#EXT-X-KEY"):
            if dseg_ctx:
                continue  # 服务端解密，密钥不下发
            def repl(m):
                uri = m.group(1)
                absu = urllib.parse.urljoin(base_url, uri)
                return f'URI="{_seg_url(mg, absu, sel_qs, _seg_base)}"'
            raw = re.sub(r'URI="([^"]+)"', repl, raw)
            out_lines.append(raw)
        elif line.startswith("#EXT-X-MAP"):
            def repl(m):
                uri = m.group(1)
                absu = urllib.parse.urljoin(base_url, uri)
                return f'URI="{_seg_url(mg, absu, sel_qs, _seg_base)}"'
            raw = re.sub(r'URI="([^"]+)"', repl, raw)
            out_lines.append(raw)
        elif line.startswith("#") or not line:
            out_lines.append(raw)
        else:
            absu = urllib.parse.urljoin(base_url, line)
            seg_urls.append(absu)
            seg_durs.append(last_dur)
            if dseg_ctx:
                iv = dseg_ctx["iv"] or f"{seq_base + seg_i:032x}"
                out_lines.append(
                    f"{ONLINE_PREFIX}/{mg}/dseg?u={b64e(absu)}"
                    f"&k={b64e(dseg_ctx['key_url'])}&iv={iv}"
                    + (f"&{sel_qs}" if sel_qs else ""))
                seg_i += 1
            else:
                out_lines.append(_seg_url(mg, absu, sel_qs, _seg_base))
    if seg_urls and not dseg_ctx:
        prev = _pf_pl.get(mg)
        if not prev or prev["urls"] != seg_urls:
            _pf_clear_mg(mg)   # 切集/切线路：旧分片缓存作废
            _pf_cursor.pop(mg, None)
        _pf_pl[mg] = {"urls": seg_urls, "durs": seg_durs,
                      "headers": dict(picked.get("headers") or {}),
                      "index": {b64e(x): i for i, x in enumerate(seg_urls)},
                      "ts": time.time()}
        if len(_pf_pl) > 4:
            for old in sorted(_pf_pl, key=lambda k: _pf_pl[k]["ts"])[:-4]:
                _pf_pl.pop(old, None)
                _pf_clear_mg(old)

        # 首片预热：App 播放器对第一个分片超时很短，先缓存前 4 片
        async def _warm_first(mg=mg, urls=seg_urls,
                             headers=dict(picked.get("headers") or {})):
            for i in range(min(4, len(urls))):
                u = b64e(urls[i])
                if (mg, u) in _pf_cache or (mg, u) in _pf_inflight:
                    continue
                task = asyncio.create_task(_pf_fetch(mg, u, urls, i, headers))
                _pf_inflight[(mg, u)] = task
                await task
        try:
            asyncio.create_task(_warm_first())
        except Exception:
            pass
    body = "\n".join(out_lines) + "\n"
    hdrs = {"Cache-Control": "no-cache",
            "Access-Control-Allow-Origin": "*"}
    rng = request.headers.get("range")
    if rng and rng.startswith("bytes="):
        raw = body.encode()
        total = len(raw)
        try:
            spec = rng.split("=", 1)[1]
            a, _, b = spec.partition("-")
            start = int(a) if a else 0
            end = int(b) if b else total - 1
            end = min(end, total - 1)
            if start <= end < total:
                return Response(raw[start:end + 1], status_code=206,
                                media_type="application/vnd.apple.mpegurl",
                                headers={**hdrs,
                                         "Content-Range": f"bytes {start}-{end}/{total}",
                                         "Accept-Ranges": "bytes"})
        except Exception:
            pass
    return Response(body, media_type="application/vnd.apple.mpegurl",
                    headers=hdrs)


@app.get(f"{ONLINE_PREFIX}/{{mg}}/seg.ts")
@app.get(f"{ONLINE_PREFIX}/{{mg}}/seg")
async def hls_seg(mg: str, request: Request):
    u = request.query_params.get("u", "")
    try:
        src_url = b64d(u)
    except Exception:
        return Response("bad u", status_code=400)
    picked = _pick_episode(mg, request)
    headers = picked["headers"] if picked else {}
    # 预取缓存命中直接返回；正在预取则短暂等待同一个任务，避免重复下载
    _pf_note_request(mg, u)
    hit = _pf_cache.get((mg, u))
    if not hit:
        job = _pf_inflight.get((mg, u))
        if job and not job.done():
            try:
                await asyncio.wait_for(asyncio.shield(job), 8)
            except Exception:
                pass
            hit = _pf_cache.get((mg, u))
    if hit:
        _pf_cache.move_to_end((mg, u))
        data, ctype = hit
        hdr = {"Access-Control-Allow-Origin": "*"}
        rng = request.headers.get("range")
        if rng:
            sliced = _pf_range(data, rng)
            if sliced:
                body, extra = sliced
                return Response(body, status_code=206,
                                headers={**hdr, **extra}, media_type=ctype)
        return Response(data, headers=hdr, media_type=ctype)
    # 透传 Range（播放器 seek）
    fwd = dict(headers)
    if "range" in request.headers:
        fwd["Range"] = request.headers["range"]
    t0 = time.monotonic()
    client = ext_client(request)
    try:
        req = client.build_request("GET", src_url, headers=fwd)
        r = await client.send(req, stream=True)
    except Exception as exc:
        _seg_record(picked["line"].split("::", 1)[0] if picked else "",
                    (time.monotonic() - t0) * 1000, False)
        return Response(f"seg fail {type(exc).__name__}", status_code=502)
    drop = ("content-length", "content-encoding", "transfer-encoding",
            "connection", "content-security-policy")
    h = {k: v for k, v in r.headers.items() if k.lower() not in drop}
    h["Access-Control-Allow-Origin"] = "*"
    _seg_record(picked["line"].split("::", 1)[0] if picked else "",
                (time.monotonic() - t0) * 1000,
                r.status_code in (200, 206))
    # 小分片整块返回；大分片流式透传（播放高频路径，避免内存峰值堆积）
    if int(r.headers.get("content-length") or 0) > 1_000_000:
        return StreamingResponse(r.aiter_raw(), status_code=r.status_code,
                                 headers=h,
                                 background=BackgroundTask(r.aclose))
    body = await r.aread()
    await r.aclose()
    return Response(content=body, status_code=r.status_code, headers=h)


# ------------------------------------------------------------- AES-128 服务端解密

_hls_key_cache: dict[str, tuple[float, bytes]] = {}


async def _get_hls_key(key_url: str, client: httpx.AsyncClient,
                       headers: dict) -> bytes | None:
    """获取并缓存 HLS AES-128 密钥（16B），TTL 10 分钟。"""
    hit = _hls_key_cache.get(key_url)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    try:
        r = await client.get(key_url, headers=headers or None, timeout=15)
        if r.status_code == 200 and len(r.content) == 16:
            _hls_key_cache[key_url] = (time.time(), r.content)
            # 上限防累积（每条仅 16B+URL，防患于未然）
            if len(_hls_key_cache) > 500:
                for k in sorted(_hls_key_cache,
                                key=lambda k: _hls_key_cache[k][0])[:200]:
                    _hls_key_cache.pop(k, None)
            return r.content
    except Exception:
        pass
    return None


@app.get(f"{ONLINE_PREFIX}/{{mg}}/dseg")
async def hls_dseg(mg: str, request: Request):
    """AES-128 加密分片的服务端解密端点：返回明文 TS（支持 Range）。"""
    u = request.query_params.get("u", "")
    ku = request.query_params.get("k", "")
    ivh = request.query_params.get("iv", "")
    try:
        src_url, key_url = b64d(u), b64d(ku)
        iv = bytes.fromhex(ivh) if ivh else b"\x00" * 16
        if len(iv) != 16:
            return Response("bad iv", status_code=400)
    except Exception:
        return Response("bad u/k/iv", status_code=400)
    picked = _pick_episode(mg, request)
    headers = picked["headers"] if picked else {}
    key = await _get_hls_key(key_url, ext_client(request), headers)
    if key is None:
        return Response("key fail", status_code=502)
    try:
        r = await ext_client(request).get(src_url, headers=headers, timeout=30)
    except Exception as exc:
        return Response(f"dseg fail {type(exc).__name__}", status_code=502)
    if r.status_code != 200:
        return Response(f"upstream {r.status_code}", status_code=502)
    data = r.content
    try:
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import unpad
    except ImportError:
        return Response("pycryptodome missing", status_code=502)
    plain = AES.new(key, AES.MODE_CBC, iv).decrypt(data)
    try:
        plain = unpad(plain, 16)
    except ValueError:
        plain = plain[:len(plain) // 16 * 16]
    # 播放器可能带 Range：在解密后的明文上自行切片
    rng = request.headers.get("range")
    if rng:
        m = re.match(r"bytes=(\d+)-(\d*)", rng)
        if m:
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else len(plain) - 1
            end = min(end, len(plain) - 1)
            chunk = plain[start:end + 1]
            return Response(chunk, status_code=206, headers={
                "Content-Range": f"bytes {start}-{end}/{len(plain)}",
                "Accept-Ranges": "bytes",
                "Access-Control-Allow-Origin": "*"})
    return Response(plain, media_type="video/mp2t",
                    headers={"Access-Control-Allow-Origin": "*"})


# ------------------------------------------------------------- 海报代理

def _decode_tok(tok: str) -> str:
    tok = tok.split(".", 1)[0]
    return b64d(tok)


@app.get("/v/api/v1/sys/img/online/{tok_path:path}")
async def online_poster(tok_path: str, request: Request):
    try:
        u = _decode_tok(tok_path)
    except Exception:
        return Response("", status_code=400)
    if not u.startswith("http"):
        return Response("", status_code=400)
    try:
        hdrs = {"User-Agent": "Mozilla/5.0"}
        # 豆瓣图床反外链：必须带豆瓣 Referer 才回图
        if "doubanio.com" in urllib.parse.urlparse(u).netloc:
            hdrs["Referer"] = "https://movie.douban.com/"
        r = await ext_client(request).get(u, headers=hdrs)
    except Exception:
        return Response("", status_code=502)
    return Response(content=r.content, status_code=r.status_code,
                    media_type=r.headers.get("content-type", "image/jpeg"),
                    headers={"Cache-Control": "max-age=86400",
                             "Access-Control-Allow-Origin": "*"})


@app.get("/_ext/healthz")
async def healthz():
    return {"ok": True, "service": "fnmedia-ext", "upstream": _up_status()}


def _up_status() -> str:
    return "unknown"


# ------------------------------------------------------------- 管理 API

@app.get("/v/api/ext/status")
async def ext_status(request: Request):
    return {"ok": True,
            "config": {k: v for k, v in config.get().items() if k != "admin_token"},
            "cached_titles": len(store._titles),
            "prefetch": {"segments": len(_pf_cache),
                         "bytes": _pf_bytes,
                         "limit_bytes": _PF_MAX_BYTES,
                         "window": _PF_SEGS}}


@app.get("/v/api/ext/online")
async def ext_online(q: str = "", limit: int = 200):
    items = []
    for g, b in store._titles.items():
        items.append({
            "guid": g, "title": b.get("title"), "year": b.get("year"),
            "area": b.get("area"), "remarks": b.get("remarks"),
            "score": b.get("score"), "provider": b.get("online_id", "").split(":")[0],
            "episodes": sum(len(e) for e in b.get("lines", {}).values()),
            "poster": b.get("poster"),
        })
    items.sort(key=lambda x: x.get("year") or "", reverse=True)
    if q:
        items = [x for x in items if q.lower() in (x["title"] or "").lower()]
    return {"code": 0, "data": items[:limit]}


@app.post("/v/api/ext/config")
async def ext_set_config(request: Request):
    body = await request.json()
    allowed = {"max_per_keyword", "filter_junk", "junk_keywords", "online_first"}
    patch = {k: v for k, v in body.items() if k in allowed}
    if "sources" in body and isinstance(body["sources"], list):
        cur = {s["id"]: s for s in config.all_sources()}
        for ch in body["sources"]:
            sid = ch.get("id")
            if sid in cur and isinstance(ch.get("enabled"), bool):
                cur[sid]["enabled"] = ch["enabled"]
        patch["sources"] = list(cur.values())
    config.save(patch)
    _search_cache.clear()
    return {"code": 0, "msg": "saved"}


@app.post("/v/api/ext/junk-keywords")
async def ext_junk_keywords(request: Request):
    body = await request.json()
    if body.get("reset"):
        kws = config.reset_junk_keywords()
    else:
        kws = config.set_junk_keywords(body.get("keywords", []))
    _search_cache.clear()
    return {"code": 0, "msg": "saved", "data": {"junk_keywords": kws}}


@app.post("/v/api/ext/source/add")
async def ext_source_add(request: Request):
    body = await request.json()
    ok, info = config.add_source(body.get("name", ""), body.get("api", ""),
                                 bool(body.get("enabled", True)))
    if not ok:
        return JSONResponse({"code": 400, "msg": info}, status_code=400)
    _search_cache.clear()
    return {"code": 0, "msg": "added", "data": {"id": info}}


@app.post("/v/api/ext/source/delete")
async def ext_source_delete(request: Request):
    body = await request.json()
    ok, info = config.remove_source(body.get("id", ""))
    if not ok:
        return JSONResponse({"code": 404, "msg": info}, status_code=404)
    _search_cache.clear()
    return {"code": 0, "msg": "deleted"}


@app.post("/v/api/ext/source/restore")
async def ext_source_restore(request: Request):
    config.restore_builtin()
    _search_cache.clear()
    return {"code": 0, "msg": "restored"}


@app.post("/v/api/ext/source/test")
async def ext_source_test(request: Request):
    body = await request.json()
    api = (body.get("api") or "").strip()
    sid = body.get("id")
    if not api and sid:
        src = next((s for s in config.all_sources() if s["id"] == sid), None)
        if not src:
            return JSONResponse({"code": 404, "msg": "源不存在"}, status_code=404)
        api = src["api"]
    keyword = (body.get("keyword") or "庆余年").strip()
    result = await providers.probe_source(api, keyword=keyword)
    return {"code": 0, "msg": "", "data": result}


@app.post("/v/api/ext/source/test-all")
async def ext_source_test_all(request: Request):
    """并发探测全部源，返回 [{id,name,...result}]。"""
    async def one(s):
        r = await providers.probe_source(s["api"])
        r.update(id=s["id"], name=s["name"], enabled=bool(s.get("enabled")),
                 builtin=bool(s.get("builtin")))
        return r
    results = await asyncio.gather(*[one(s) for s in config.all_sources()],
                                   return_exceptions=True)
    out = [r for r in results if isinstance(r, dict)]
    return {"code": 0, "msg": "", "data": out}


@app.post("/v/api/ext/health/run")
async def ext_health_run(request: Request):
    """立即体检一次（可选推送），返回报告。"""
    import json as _json
    body = _json.loads(await request.body() or b"{}")
    report = await health.run_check(push=bool(body.get("push", False)))
    return {"code": 0, "msg": "", "data": report}


@app.get("/v/api/ext/health/report")
async def ext_health_report():
    st = health._load_state()
    return {"code": 0, "msg": "", "data": st.get("last_report")}


@app.get("/v/api/ext/seg-stats")
async def ext_seg_stats():
    """各源分片实测速度（EWMA 毫秒），供管理页展示/调试。"""
    return {"code": 0, "msg": "", "data": _seg_stats}


# ------------------------------------------------------------- 豆瓣榜单 API

@app.get("/v/api/ext/charts")
async def ext_charts():
    """榜单概览（名称/条数/更新时间）。"""
    try:
        import charts
    except Exception as exc:
        return JSONResponse({"code": 500, "msg": str(exc)}, status_code=500)
    st = charts.charts_state()
    out = []
    for key, info in charts.CHARTS.items():
        s = st.get(key, {})
        out.append({"key": key, "name": info.get("name", key),
                    "count": s.get("count", 0),
                    "fetched_at": s.get("fetched_at", 0)})
    return {"code": 0, "msg": "", "data": out}


@app.get("/v/api/ext/chart/{key}")
async def ext_chart(key: str):
    try:
        import charts
    except Exception as exc:
        return JSONResponse({"code": 500, "msg": str(exc)}, status_code=500)
    if key not in charts.CHARTS:
        return JSONResponse({"code": 404, "msg": "榜单不存在"}, status_code=404)
    items = await charts.get_chart(key)
    st = charts.charts_state().get(key, {})
    return {"code": 0, "msg": "", "data": {"name": charts.CHARTS[key].get("name", key),
                                           "fetched_at": st.get("fetched_at", 0),
                                           "items": items}}


@app.post("/v/api/ext/charts/refresh")
async def ext_charts_refresh():
    """后台强制刷新全部榜单，立即返回。"""
    async def _run():
        try:
            import charts
            r = await charts.refresh_all(force=True)
            _log.warning(f"[charts] 手动刷新 ok={r.get('ok')}")
            await _resolve_tv_charts()
            import chartstrm
            await asyncio.to_thread(chartstrm.sync_strm)
            _log.warning("[charts] 手动刷新全流程完成")
        except Exception:
            _log.exception("[charts] 手动刷新失败")
    asyncio.create_task(_run())
    return {"code": 0, "msg": "refreshing"}


@app.get("/v/online-admin")
async def admin_page():
    from admin_ui import ADMIN_HTML
    return Response(ADMIN_HTML, media_type="text/html; charset=utf-8")


# ------------------------------------------------------------- 兜底透传

@app.api_route("/{full_path:path}",
               methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def catch_all(request: Request, full_path: str):
    return await forward_upstream(request)
