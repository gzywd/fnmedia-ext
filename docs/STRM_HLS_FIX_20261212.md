# 飞牛影视 0.9.9 · 豆瓣墙 STRM 播放修复记录（2026-12-12）

> 适用：fnOS 影视应用 trim.media **0.9.9**（mediasrv 0.8.46），客户端 iOS 1.38.4 / TV 1.5.2
> 结论先说：飞牛 0.9.x 的 **STRM 302 直连不支持 HLS/m3u8**；本项目把墙的 strm 从“直连 m3u8”改成
> “`/<guid>/main.m3u8` + `/stream` 标记 `is_m3u8` + 绝对分片 + Range + 首片预热”，
> 让播放器走它原生支持的 HLS 通道。

---

## 1. 现象

- 网页端（浏览器 + hls.js）播放豆瓣墙一切正常。
- iOS / TV App 点任何墙片 → **立即**弹「STRM 直连播放异常（-99985）」；在线搜索结果却能播。
- 自建 STRM（夸克网盘）同样报错：`mediasrv` 日志 `avformat_open_input 'fnmov:https://openlist...mp4'` →
  `[ffmpeg] errno -1094995529, Invalid data found`。

## 2. 日志证据（升级前）

```
# 扩展侧：App 先 HEAD strm，再请求“文件名替换成 main.m3u8”的地址
HEAD /chartplay/chart_57a6….m3u8      UA=trim_player          -> 200
GET  /chartplay/main.m3u8             UA=trim-network/0.1.9   Range=bytes=0-1 -> 404

# 官方侧：strm 探测失败
[mediasrv] buildStreamResponse: could not get media quality for <guid>: Broken File
[mediasrv] avformat_open_input 'fnmov:https://openlist…/xxx.mp4?sign=…'
[mediasrv] [ffmpeg] errno -1094995529, msg 'Invalid data found when processing input'
```

对照验证：

```bash
curl -sIL "https://openlist….mp4?sign=…" | grep -i content-type
# -> application/vnd.apple.mpegurl   （.mp4 路径实际返回 HLS）
ffprobe "https://openlist….mp4?sign=…"
# -> h264 1440x810（ffmpeg 能读，但飞牛的 fnmov 按文件打开，失败）
```

## 3. 社区/上游结论（不是猜的）

- LibreTV-fnOS 最终验证记录（2026-10-19，trim.media 0.9.8-1）：
  `play/play` 对 HLS 类 STRM **一律返回 68157465 = DirectLinkPullError**；
  本地 HTTP 中转补齐 HEAD/Range 后 fnmov 仍报 `Invalid data` → 影视端协议限制。
  <https://github.com/HarmonyRun/LibreTV-fnOS/blob/main/docs/FINAL-VERIFY.md>
- SmartStrm issue #159：夸克 mkv 走 302 落地成 `application/vnd.apple.mpegurl`，
  飞牛报 `Invalid data`；同库 mp4 正常（整库约 29% 的 strm 会中招）。
  <https://gitmemories.com/Cp0204/SmartStrm/issues/159>
- 飞牛社区同款「网页能播、App 不能播」：
  <https://club.fnnas.com/forum.php?mod=viewthread&tid=55993>（清 App 数据/重装可解）

## 4. 修复内容

### 4.1 strm 结构（App 的行为约定）

实测 App 会把 strm 的**文件名替换成 `main.m3u8`** 再取，因此 strm 必须写成：

```
电影：http://<nas>:18930/chartplay/<chart_guid>/main.m3u8
剧集：http://<nas>:18930/chartplay/<chart_guid>/ep<N>/main.m3u8
```

对应路由（`proxy/app.py`）：

```python
@app.get("/chartplay/{guid}/main.m3u8")
async def chartplay_main(guid, request):
    request.scope["fnmedia_force_hls"] = True   # 名字是清单，始终给 HLS
    return await chartplay(guid, request)
```

`chartstrm.py` 的生成模板同步修改（否则下次榜单刷新会写回旧形态）。

### 4.2 `/stream` 直链标记 `is_m3u8`

飞牛 0.9.x 只对 **mp4 直链**做 strm 302；m3u8 会被当文件处理。社区解法是在
`/v/api/v1/stream` 的返回里把直链标成 HLS：

```python
async def _fix_direct_links(request, resp):
    data = json.loads(resp.body)["data"]
    for q in data.get("direct_link_qualities", []):
        u = q.get("url", "")
        if "/chartplay/" in u or u.split("?")[0].endswith(".m3u8"):
            q["is_m3u8"] = True
        else:  # 夸克 .mp4 落地 HLS 的情况
            r = await ext_client(request).get(u, headers={"Range": "bytes=0-1"},
                                             follow_redirects=True, timeout=4)
            if "mpegurl" in (r.headers.get("content-type") or ""):
                q["is_m3u8"] = True
```

### 4.3 清单内分片使用绝对 URL

部分原生播放器只认绝对地址：

```python
def _seg_url(mg, absolute, qs="", base=""):
    prefix = base.rstrip("/")
    return f"{prefix}/v/media/online/{mg}/seg.ts?u={b64e(absolute)}&{qs}"   # 必须带 .ts
```

`_render_main` 以 `str(request.base_url)` 作为 base。

### 4.4 HLS 清单支持 Range

App 先 `Range: bytes=0-1` 探测、再取全量；返回 200 整包会被判异常：

```python
# body 生成后按 Range 切片，返回 206 + Content-Range + Accept-Ranges
```

### 4.5 首片预热

App 对第一个分片超时很短。清单构建完后台预取前 4 片（复用 `_pf_fetch/_pf_put`），
首片 TTFB 从 ~2.5s 降到 **0.02s**。

### 4.6 媒体库元数据同步

批量改写 strm 后，`item_media.size/mod_time` 仍是旧值（例：黑客帝国3 记 73、实际 78），
导致客户端判定文件与入库信息不一致。脚本按实际 stat 更新（先备份数据库）：

```python
rows = c.execute("select guid,item_guid,path,size,mod_time from item_media where path like '%.strm'")
# 逐条 os.stat，size/mod_time/update_time 写回；item.update_time 一并刷新
```

备份：`trimmedia.db.bak-20261212`（158MB）。

## 5. 验证（App 同款 ffmpeg 内核）

```bash
# 清单可解
ffprobe -user_agent trim_player "http://<nas>:18930/chartplay/<guid>/main.m3u8"
# -> h264 1280x720 / 1920x1040

# Range 探测
curl -A trim_player -H 'Range: bytes=0-1' -D- ".../main.m3u8" -o /dev/null
# -> 206 Partial Content, Content-Range: bytes 0-1/533506

# 首片（预热命中）
# -> 200 video/mp2t, t=0.02s
```

## 6. 回滚

1. 代码：`app.py.bak.20261212` / `chartstrm.py` 旧版覆盖，`systemctl restart fnmedia-ext`。
2. strm：`strm-rewrite-20261212.tsv` 记录了 1710 条「文件 → 旧 URL → 新 URL」，反向替换即可。
3. 数据库：`sudo cp trimmedia.db.bak-20261212 .../trimmedia.db` 后重启影视应用。

## 7. 遗留与注意

- **单体差异**：若个别影片仍失败，先清一次飞牛影视 App 数据/重装（社区验证的客户端缓存问题）。
- **自建 STRm（夸克）**：`.mp4` 落地 HLS 的情况已由 `is_m3u8` 标记覆盖；若源站只给 HLS 且
  客户端仍拒收，需要做服务端 HLS 中转（LibreTV 方案 C）。
- 手动跑 `python -c "import chartstrm;chartstrm.sync_strm()"` 会因独立进程 `_chart_map` 为空
  而**误删剧集墙**；只能在服务进程内通过 `POST /v/api/ext/charts/refresh` 触发。
- 改动只涉及 `proxy/app.py`、`proxy/chartstrm.py` 和 strm/DB 数据，不动官方二进制。
