# 本地改动说明（gzywd fork）

本仓库是 `yujian0815/fnmedia-ext` 的 fork，用于记录在 NAS 上做的兼容性修补。
上游原版代码保持原样，本文件只说明额外改动。

## 2026-10-17 · 修复 iOS App 无法播放 + 搜索首屏慢

### 1. iOS / 移动端播放报「文件权限不足」

**现象**：iPhone 飞牛 App 搜索到在线影片，点播放立即报「文件权限不足」。
网页端正常。

**原因**：移动端播放器不走 `play/play` 返回的 `play_link`，而是直接请求

```
GET /v/api/v1/media/range/<media_guid>
```

在线条目没有本地文件，该请求被透传给官方影视后端，返回 403，App 把它翻译成「文件权限不足」。

**改动** `proxy/app.py`：

- 新增 `GET /v/api/v1/media/range/{mg}`：在线条目返回同源 HLS 播放列表（绝对路径），
  分片/密钥继续走 `/v/media/online/...` 代理；非 HLS 直链 302 到 `/direct`。
- 新增 `GET /v/api/v1/media/range/{mg}/{sub}`：播放列表相对路径兜底，重定向到对应的在线代理地址。

### 2. 搜索首屏等待过久

**现象**：搜索要等 5-6 秒才出结果，期间页面空白；源多时（8 个）甚至直接搜不到在线资源，
例如「极限挑战」。

**原因**：

1. `search_list` 串行等待在线聚合（`timeout=6.0`），本地结果被一起卡住。
2. 聚合要等**全部源**返回；只要有一个慢源（暴风/极速常 9 秒+）就会整体超时，
   已经抓到的结果被整包丢弃 → 表现为「明明有资源却搜不到」。

**改动**（硬性 3 秒上限，查到多少返回多少）：

- `providers.search_all` 增加 `timeout` 参数：到点立即返回已完成源的结果，
  未完成的请求取消，并返回 `complete` 标记；不再整包丢弃。
- `search_list` 用总预算 `_SEARCH_BUDGET = 2.0s`（再算上本地查询开销，实测 2.4-2.9s）。
- 结果按「完整 / 部分」分别缓存：完整 120s、部分 15s；命中缓存 13ms 返回。
- 部分结果的同时后台再跑一次完整抓取，跑完直接覆盖成完整缓存，
  下次搜索就能拿到全部线路（用户无感）。

> 注意：飞牛原生搜索接口是一次性响应，无法真正流式追加；所以只能在时间盒内
> 返回已有结果，剩余源靠后台补全。

### 3. 搜索偶发 500（InvalidStateError）

**原因**：同一关键词的并发请求共享同一个 `future`，`asyncio.wait_for` 超时会取消该
future；后台任务随后 `set_result` 抛 `InvalidStateError` → 500 → 客户端重试，进一步变慢。

**改动**：

- 用 `asyncio.shield(task)` 保护后台任务，超时不再取消。
- `set_result` 前检查 `fut.done()`。

### 4. 标题页「第 1 集」大按钮提示「文件不存在」

**现象**：剧集/综艺详情页点顶部大播放键报「文件不存在」，点下方选集里的同一集却能播。

**原因**（两处，都在 `proxy/app.py`）：

1. `stream/list` 对非 TV 条目调用 `store.media_guid(guid)`，而 `media_guid` 是模块级函数，
   `Store` 上没有这个方法 → AttributeError → 500 → 客户端报「文件不存在」。
   改成 `media_guid(guid)`。
2. 播放器有时请求 `play/play`、`stream` 时只带 `video_guid`、`media_guid` 留空；
   原逻辑只看 `media_guid`，空值直接透传官方 → 官方找不到该文件。
   现改为 `media_guid or video_guid` 兜底。

### 5. 剧集页大按钮修好后仍报「文件不存在」（play/info 条目一致性）

**原因**：客户端会拿「点进来的 guid」校验播放信息。
- 旧逻辑对 TV 返回的是 `Episode` 的 guid/type/item，与请求的 TV guid 对不上，
  App 判定条目被移动/删除，直接弹「文件不存在」，后续播放请求根本不发生。
- 部分场景还会拿「季 guid」当播放键，旧逻辑不认识季 guid，直接透传官方 → 失败。

**改动**：

- `play/info` 对 TV：保持 `guid/type/item` 与请求一致（TV），只把 `media/video guid`
  指向要播的那一集（智能续播/进度不变）。
- `play/info` 支持季 guid：映射回所属剧集再走智能续播。

### 6. 新功能：资源站自动体检（feature 3）

- 新增 `proxy/health.py`：每日定时（默认 04:10，可配）并发探测全部源，
  pushplus 推送报告；启用的源**连续 2 次**失败自动停用（可在管理页再启用）。
- 配置：`state/config.json` 的 `health` 键（enabled/hour/minute/fail_threshold/push）。
- API：`POST /v/api/ext/health/run`（立即体检，body `{"push":true}` 可推送）、
  `GET /v/api/ext/health/report`（最近报告）。

### 7. 新功能：卡顿自动换线（feature 6）

- 播放分片时实测各源速度（EWMA，持久化在 `state/seg_stats.json`）。
- `play/play` 在播放器未指定线路时，自动选实测最快的源；无数据保持原线路。
- master 播放列表按速度排序，快线给最大 BANDWIDTH（ABR 优先选中快线）。
- API：`GET /v/api/ext/seg-stats` 查看各源实测速度。

### 8. 弹幕匹配：虚拟文件名标准化（配合 danmu-api 容器）

- 在线条目的 `file_name/path` 从 `在线/HD国语.m3u8` 改为
  电影 `剧名.年份.备注.m3u8`、剧集 `剧名.S01E01.集标题.m3u8`，
  使 dandanplay 兼容弹幕服务能按文件名正确匹配。

### 9. 新增资源源（2026-10-18，来源 GitHub TVBox 配置合集）

- 从 GitHub 上多个 TVBox/苹果CMS 采集配置合集提取 131 个候选接口，
  三轮实测（搜索「庆余年/战狼」，校验 m3u8 直链）后新增 2 个稳定源：
  - 飞花资源 `http://fhapi9.com/api.php/provide/vod/at/json`（三轮全过，双关键词 2/2）
  - 蓝鲸资源 `https://apilj.com/api.php/provide/vod/at/json`（可用，体检自动考核）
- 其余候选绝大多数已失效或极不稳定（红牛/速播/lbapi9/huyaapi 等复核 0-1/2），未采用。
- 新源可在管理页停用；连续失败也会被自动体检停用。

### 10. 搜索结果排序改为「同名 → 季号 → 集数」（2026-10-18）

- 旧逻辑按「可播集数降序」，剧集多季结果会乱序（如绝命毒师 S1-S5）。
- 新逻辑：与关键词完全同名（本传/整部）最前 → 季号升序（第1季…第5季）→
  同季按可播集数降序 → 标题字典序。
- `_norm_title` 归一化中文季号与 Season X（第一季/第1季/Season 1 统一为 第1季），
  不同源的同一季现在能合并到一个条目。

### 11. 成人内容硬过滤 + 移除成人源（2026-10-18，用户红线）

- 昨日新增的「飞花资源 fhapi9」实测为**成人采集站**（分类全是伦理三级/自拍/偷拍等），
  当初仅用正常关键词测试未能识别——已**彻底移除**该源，此为本项目引入时的失误。
- 新增 `NSFW_RE` 硬过滤（`app.py`）：标题或分类命中即丢弃，**不受 `filter_junk` 开关影响**，
  覆盖伦理/三级/自拍/偷拍/写真/无码/人妻/援交/约炮等词。
- 服务启动时自动清除历史缓存中的成人条目（含播放记录），本次清除 9 条。
- 现启用源：非凡、量子、光速、新狼、电影天堂、蓝鲸（均已验证无成人分类）。

### 12. 多季剧集被条目上限截断（2026-10-18）

- `max_per_keyword` 12 → 16：极限挑战的正传第 1-7 季此前被「宝藏行」衍生版挤出前 12，
  用户看不到全部季。
- 排序加「标题贴近度」tiebreaker：同季号下正传（极限挑战第3季）排在衍生
  （宝藏行第3季 精编/加更版）之前。
- 追加三桶排序（用户要求）：正传季置顶——去掉季号后与搜索词同名的条目
  （极限挑战第N季）单独成桶、季号升序；本传/大电影同名条目最前；
  衍生综艺/大电影/动画（宝藏行、皇家宝藏等）整体靠后。

### 13. 搜索预算 2.5s + 三处性能修复（2026-10-18）

- 预算：`_SEARCH_BUDGET` 2.0 → 2.5s（用户指定，用满 3 秒上限换更全结果）。
- 修复一：`search_all` 超时后退出 `async with` 时，`httpx` 客户端关闭会同步等在途
  慢连接（最坏 ~2s）。改为 `create_task(client.aclose())` 后台关闭，主流程立即返回。
- 修复二：`remember_merged` 每次搜索都同步写 7MB 的 titles.json（~1.5s 且阻塞
  事件循环）。改为标脏 + 后台 flusher（20s 批量落盘，停机时兜底落盘）。
- 修复三：索引重建占 1.7s——① `_direct_eps` 在集数循环内重复调用（平方级），
  提出循环外；② 改为**增量索引**（`_idx_media/_idx_eps` 账本 + `_index_title`，
  只重建新增/线路变化的条目；`remember_merged` 内容未变时零索引开销）；
  新增 `drop_title()` 供 NSFW 清洗同步清索引。
- 实测：冷搜索 2.8s（预算 2.5 + 本地），缓存命中 11ms；播放链路回归通过。

### 14. 并发与性能审计：连接池复用 + 写盘线程化 + 并发去重（2026-10-18）

- 常驻共享连接池（`providers.shared_client`）：所有源搜索复用 keep-alive 连接，
  省去每次搜索的 DNS+TLS 握手；实测第 2 个未缓存关键词起总时长 4s+ → 2.5-2.7s。
- 相同关键词并发去重（`_search_inflight` + `asyncio.shield`）：客户端常连发两次
  同一查询，现共享同一后台任务，不重复打源站。
- titles.json 落盘瘦身：overview/actor/director 大文本不再写盘（内存保留全量，
  重启后详情页简介在下次搜索该词条时恢复），配合 `asyncio.to_thread` 后台落盘，
  事件循环不再被 7MB 级 json 序列化阻塞（播放代理更顺滑）。

### 15. 修复「自动换线」选到 AES 加密线路导致 HTTP 错误（2026-10-18）

- 雍正王朝 playback 失败：速度优先自动选线选中了光速线路，而光速/量子/新狼
  的该节目是 **AES-128 加密 HLS**（`#EXT-X-KEY`），飞牛播放器不支持 → 报「HTTP 错误」。
- 修复：`hls_main` 抓到真实播放列表后检测 `EXT-X-KEY:METHOD!=NONE`，
  给该源打 `encrypted` 标记（持久化在 seg_stats）；`_speed_rank` 对加密线路
  +50000 重罚 → 自动选线与 master 排序都把它们排到最后（全部加密时仍可用）。
- 实测：雍正王朝默认线路回到电影天堂（非加密），加密线路自动回避。

### 16. AES-128 HLS 服务端解密（2026-10-18）

- 加密线路（光速/量子/新狼等）现在由代理**服务端解密**：
  密钥由 NAS 获取并缓存（TTL 10 分钟），分片在 NAS 上解密后按明文 TS 下发，
  播放列表删除 `EXT-X-KEY` 行——任何播放器（含飞牛 iOS）都能直接播。
- 新增 `GET /v/media/online/<mg>/dseg` 解密端点（支持 Range，本地切片 206）。
- 依赖：venv 新增 `pycryptodome`（requirements.txt 已更新）。
  ⚠️ 应用中心升级/重装扩展重建 venv 后需重新 `pip install pycryptodome`，
  缺失时 dseg 返回 502，但明文线路播放不受影响。
- 代价：解密在 NAS 上进行（每分片 ~1MB AES-CBC，CPU 占用可忽略）；
  自动选线仍优先明文线路，加密线路作为兜底（此前 +50000 惩罚保留）。

### 17. 播放流畅度优化（2026-10-19）

- **HTTP 引擎升级**：venv 新增 `uvloop` + `httptools`，`supervise.py` 启动 uvicorn 时
  自动检测并追加 `--loop uvloop --http httptools`（未安装则静默回退，不影响启动）。
  代理转发层由纯 Python asyncio+h11 换成 C 实现的解析器与事件循环。
- **206 分片保留 Content-Length**：`forward_upstream` 对无压缩响应原样透传长度，
  大响应不再统一走 chunked，改善播放器 seek / 预读；上游带 `Content-Encoding`
  时改用 `aiter_bytes()` 解码转发，避免丢头后数据错乱。
- **GC 调优**：启动加载完 titles/charts 索引后执行 `gc.collect(); gc.freeze()`，
  常驻对象不再被反复扫描，减少播放中的偶发停顿。
- **慢请求日志**：`forward_upstream` 首字节耗时 >500ms 记 `[slow-upstream]`，
  便于区分代理延迟与片源延迟。

### 18. 在线分片服务端预取（2026-10-19）

- 播放器每取一个分片，后台按顺序预取后续 75 个分片（4s/片 ≈ 5 分钟），
  命中内存缓存直接返回；正在预取的请求会等待同一任务，避免重复下载。
- 限速：平均不超过实时码率的 2 倍，仍有明显预取效果但不至于触发源站风控。
- **内存硬约束（重点）**：
  - 全局缓存上限 256MB，超出按 LRU 淘汰；单分片超过 8MB 不缓存；
  - 切集/切线路时清空该条目的旧缓存；
  - 每 60s 巡检，10 分钟无播放活动的缓存整组释放；
  - 预取任务在 90s 无新分片请求时自动停止。
- 仅作用于明文 `/seg` 线路；AES 解密线路（dseg）不预取。
- 状态可观测：`GET /v/api/ext/status` 返回 `prefetch.segments/bytes/limit_bytes/window`。
- 实测：命中缓存 TTFB 约 5ms（未命中约 550ms）；预取 23 片约 15MB。

### 19. 影视 0.9.9 STRM 播放修复（2026-12-12）

- 背景：影视升 0.9.9 后，APP 点豆瓣墙（strm）立即报「STRM 直连播放异常(-99985)」；网页正常。
- 根因：飞牛 0.9.x 的 **STRM 302 直连不支持 HLS/m3u8**（LibreTV/SmartStrm 实证）。
- 修复：
  - strm 统一为 `/chartplay/<guid>/main.m3u8`（剧集 `…/ep<N>/main.m3u8`）；
  - `/v/api/v1/stream` 返回的直链置 `is_m3u8=true`（含夸克 `.mp4` 实际落地 HLS 的探测）；
  - 清单内分片改**绝对 URL** 且保留 `.ts`；清单支持 **Range(206)**；
  - 清单构建后台**预热前 4 片**（首片 TTFB 2.5s → 0.02s）；
  - `chartstrm.py` 模板同步，批量改写全墙 1710 条 strm；
  - 同步 `item_media.size/mod_time`（353 条旧元数据），DB 备份 `trimmedia.db.bak-20261212`。
- 详见 `docs/STRM_HLS_FIX_20261212.md`。

## 注意

- 只修改 `proxy/app.py`，不动官方二进制 / nginx / 数据库，卸载扩展仍可完整还原。
- 应用中心升级或重装扩展会覆盖这些改动，升级后需要重新应用本仓库的补丁。
