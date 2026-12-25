# 变更说明：v1.0.4 之后

> 基线：`2af82c3 chore(release): v1.0.4`
> 本文覆盖 v1.0.4 之后工作区里的全部改动，分为「全部改动清单」和「本轮改动详解」两部分。
> **本次发布 v1.0.6 → v1.0.7** 的改动见下方「本次改动速览」，以及 [二.8 历史记录](#8-历史记录新能力)、[二.9 下载文件名 .mp4.mp4 重复](#9-下载文件名-mp4mp4-重复缺陷修复)；对外发布的 Release 说明见 `build_tmp/release_notes_v1.0.7.md`。

## 本次改动速览（v1.0.6 → v1.0.7）

| 文件 | 增减 | 主要内容 |
|---|---|---|
| `reelporter/__init__.py` | 1 | 版本号 `1.0.6` → `1.0.7` |
| `reelporter/db.py` | +109 | 新增 `parse_history` 表（URL 唯一、空封面不覆盖）与 `add_parse_history` / `list_parse_history` / `delete_parse_history`；`stats()` 增加 `history` 计数 |
| `reelporter/server.py` | +60 | `/api/parse` 成功后写本地历史（失败不影响解析）；新增 `GET /api/history`（分页、搜索、排序）与 `DELETE /api/history`（单项 / 批量 / 全部） |
| `static/index.html` / `static/app.js` / `static/styles.css` | +303 | 侧边栏「历史记录」入口与角标、独立 `view-history` 页面、复制 / 删除、搜索 / 排序 / 全选 / 批量删除 |
| `reelporter/tiktok.py` | +5 | 描述末尾先剥视频扩展名再剥 `EP\d+` 标记 |
| `reelporter/engine.py` | +18 | 新增 `_strip_video_ext()`，下载文件名生成前剥掉标题自带扩展名 |
| `reelporter/jobs.py` | +13 | `_safe_filename()` 同样剥末尾扩展名，文件夹名与合并成片名不再叠后缀 |
| `README.md` | +5/−5 | 版本与下载链接更新至 1.0.7 |

**本地边界**：历史记录功能随新版打包上传；个人解析记录只写入本机 `data/reelporter.db`，`data/` 已被 `.gitignore` 与所有打包脚本排除，不进入任何发布包。

---

## 一、v1.0.4 之后的全部改动清单

### 新增文件

| 文件 | 作用 |
|---|---|
| `reelporter/fetcher.py` | 并行分片下载器。纯 `requests` 实现，把一个文件切成若干段、每段一条连接同时下载，按序拼回；支持进度回调、取消、分片级断点重试，不依赖 aria2c / ffmpeg |
| `reelporter/hongguo_app.py` | 红果 App 通道。匿名设备签名 + `app_detail` / `app_media` 接口，绕开网页端「仅前几集」限制，并在取流时一并拿到 CENC 密钥 |

### 修改文件

| 文件 | 增减 | 主要内容 |
|---|---|---|
| `reelporter/config.py` | +43 | 并发相关常量与校验：`DOWN_ITEM_WORKERS_MIN/MAX/POOL_SIZE`、`clamp_item_workers`、`DOWN_ITEM_WORKERS_DEFAULT`；`RANGE_CONNECTIONS_MIN/MAX`、`RANGE_CHUNK_MIN/MAX/DEFAULT`、`RANGE_READ_SIZE`、`clamp_range_connections`、`RANGE_CONNECTIONS_DEFAULT` |
| `reelporter/engine.py` | +351 | ①`EngineOptions` 新增 `item_workers` / `range_connections`；②新增快通道 `_can_fast_fetch` / `_fast_fetch`，`download_one` 先试分片下载、失败静默回落 videodl；③红果改走 App 通道：`_app_session`（设备注册一次复用）、`_app_catalog`、`_cenc_key_hex`、`_resolve_hongguo` 取流带密钥；④`_parse_hongguo` 支持 App 通道全量分集与对应提示文案；⑤`LazyResolver` 锁粒度收窄，只有 TikTok 取流需要串行 |
| `reelporter/hongguo.py` | +123 | Cookie 诊断：`_cookie_pairs`、`diagnose_cookie`、`_page_flag`、`_auth_state`。用于区分「Cookie 本身无效」「票据齐全但平台关了登录解锁」「账号被风控」等情形，给出可执行的提示 |
| `reelporter/jobs.py` | +326 | ①`JobManager` 增加 `item_workers` / `range_connections` 读写；②新增 `_fetch_episodes`，把「同一任务内多集并发下载」收敛成一个入口，进度按各集进度之和聚合；③`_run_download` / `_run_merge` 改用该入口，合并流程按序号还原顺序；④新增 `_Cancellation`（取消信号后台轮询）与 `_ProgressSink`（进度内存聚合、定时落库） |
| `reelporter/db.py` | +126 | ①新增 `reconcile_files` / `reconcile_file`，让视频库跟随磁盘；②新增 `flush_progress`，一个事务批量写进度；③`create_job` 增加封面兜底 `_fallback_cover`（同 `vid` / 同 `series_id` 复用历史封面） |
| `reelporter/server.py` | +39 | ①`/api/settings` 与 `PUT /api/settings` 支持单任务并发、分片连接数；②`/api/files` 查询前先做磁盘对账并返回 `removed`；③`stream` / `download` / `reveal` 命中缺失文件时先删记录再返回 404 |
| `static/index.html` | +14 | 「单任务并发」「单文件分片连接数」两个设置控件及说明；FFmpeg 用途说明补上 CENC 解密 |
| `static/app.js` | +130 | ①两个新设置项的读取/保存/与服务端同步；②任务卡片总耗时显示 `jobElapsed`（运行中滚动、结束后定格）；③文件卡片「保存到电脑」先发 HEAD 探测、缺失则提示并刷新库；④`reveal` 命中 `file_missing` 后自动刷新库；⑤窗口重新获得焦点时同步视频库；⑥启动静默检查更新 `autoCheckUpdate` |
| `static/styles.css` | +9 | `.job-elapsed` 徽标；`.main` 宽度回收至 1620px；`.job-files` / `.job-action-btns` 让按钮可换行不被裁；`.side-version.has-update` 新版角标 |

### 未纳入版本控制的临时目录

`.scratch/`（本次排查用的诊断脚本，可随时删除）、`data/tmp/bench` 等基准残留。

---

## 二、本轮改动详解

### 1. 分片文件残留（缺陷修复）

**现象**：并发下载完成后，下载目录里留下 `xxx.mp4.part0` … `xxx.mp4.part7`。

**原因**：`fetcher.fetch_file` 的清理逻辑只写在 `except` 分支里。成功路径拼接完直接 `return`，分片从未被删除。

**修复**：`tmp.replace(dest)` 之后立即按列表清理全部分片；同时新增 `_clean_stale_parts`，在每次下载前按前缀清掉上次中断遗留的碎片（按前缀逐条比对，不用 glob，避免片名里的 `[` `*` 被当成通配符）。

**验证**：本地起一个支持 Range 的测试服务，8 连接下载 9 MB 文件 —— 内容逐字节一致、目录内无任何 `.part*` 残留。

### 2. 并发任务的封面丢失（缺陷修复）

**现象**：并发验证跑出来的三张卡片只有占位图，没有剧照。

**原因**：文件卡片不存封面，是通过 `files` 与 `job_items` 关联查出来的。这次条目入库时 `cover` 是空 —— 提交给后端的 payload 没带封面字段，而 `create_job` 原样写空。

**修复**：`create_job` 落库前做一次兜底：条目没带 `cover` 就按 `vid`、其次按 `series_id` 从历史记录里取最近的封面补上。同时把库里已有的空封面回填了一次。

**验证**：`/api/files` 返回的三条记录封面均已恢复；App 通道实测每集封面齐全。

### 3. 视频库与磁盘不同步（新能力）

**现象**：在资源管理器里把视频移走或删掉后，视频库仍然显示该条目，点到才弹「文件已不在磁盘上」。

**需求**：移走和删除一律按「从库里移除」处理，不去猜新位置；数据（条数、占用）同步变化。

**实现**：
- `db.reconcile_files()` 逐条 `stat`，文件不在就直接删记录，并清掉 `job_items.file_id`、`jobs.output_file_id`；
- `GET /api/files` 每次查询前先对账（2 秒内复用结果），返回值多一个 `removed`；
- `stream` / `download` / `reveal` 三个接口命中缺失时，先删记录再返回 404，提示语改为「已从视频库移除」；
- 前端：窗口重新获得焦点（即从资源管理器切回来）自动同步；打开文件夹命中缺失后自动刷新；「保存到电脑」先 HEAD 探测，不再把 404 页面甩给用户。

**验证**：真实库 137 条 → 87 条（移除 50 条指向已删文件的记录）；另用临时记录分别验证「移走」「删除」「点开才发现」三种情形，均正确移除且不重复计数。

### 4. 任务总耗时 43s 的性能问题（缺陷修复）

**现象**：同样是 3 集，进程内并发只要 7.08s，走任务接口却要 43.23s。

**排查**：逐阶段计时显示取流 0.19s/集、下载 5.2s/集，都不慢；真正的问题在数据库访问密度——`update_job` 单次 103ms、`is_cancel_requested` 单次 6.2ms。下载线程每个 chunk 都要查一次取消状态（一个 16 MB 文件、8 分片就有几百次），进度回调又每 0.3s 写一次库，三路并发全堵在 SQLite 写锁上排队，把下载时间挤掉了。

**修复**：
- `_Cancellation`：取消信号改由后台线程每 0.5s 查一次库，下载线程只读内存 `Event`；
- `_ProgressSink`：进度只写内存，后台线程每 0.4s 合并落库一次，并新增 `db.flush_progress` 用单个事务批量写；
- `LazyResolver` 锁粒度收窄：只有 TikTok 需要串行（共享登录会话），红果 / 抖音每集是独立请求，不再排队。

**结果**：43.23s → 23.17s（关掉写放大）→ **11.88s**（再修锁粒度）。降幅约 72%，已接近进程内 7.08s 的理论下限。

**附带收益**：所有并发任务（含合并流程的分集下载阶段）都受益，不只是这一次测试。

### 5. Windows 更新改为「下载 exe 直接覆盖」（新能力）

**现象**：以前「版本与更新」里只能拿到便携 zip，更新要「下载 151MB → 校验 → 解压 → 覆盖目录」；用户希望的是直接拉 exe 覆盖旧版本，且**绝不能丢掉已下载的视频和任务库**。

**改动**：

- `_pick_asset` 在 Windows 上按 `-windows-x64-setup.exe` → `-windows-x64-portable.zip` 顺序挑资产，优先拿安装器；
- `_download_worker` 遇到 `.exe` 资产跳过解压，直接置 `phase=ready` 并记录 `payload_exe`；
- `apply_update` 拆出安装器分支：退出进程后由批处理静默执行 `setup.exe /S /D=<安装目录>`；
- `_write_windows_installer_helper` 收敛为「等旧进程退出 → 静默安装 → 拉起 `start.bat`」三步。

**关于视频库的保护方式（这条改过一轮）**：

最初的做法是「安装前把 `data/` 整个搬到安装目录之外，装完再搬回来」。这属于给一个并不存在的问题加保险，而且中途失败就有把视频库放不回去的风险。核实后确认**根本不需要搬**：

| 证据 | 结论 |
|---|---|
| `scripts/make_package.py` 的排除项含 `data` | 打包时就不带 `data/` |
| `build_tmp/portable_win/` 实际内容 | 没有 `data/` 目录 |
| `installer_rp.nsi` 的 `Section "Install"` | 只有 `File /r`，没有 `RMDir /r $INSTDIR` |

安装包既然不含 `data/`，装的时候自然覆盖不到用户数据。于是把那套搬运逻辑删掉，脚本只剩三步，既简单又少一个失败点。

**实测验证**（真安装包 + 真目录）：

- 在 `G:\...\.scratch\e2e test`（**路径故意带空格**）里预置 `data/downloads/KEEP_ME.mp4` 与 `data/reelporter.db`；
- 按真实写法执行 `"%EXE%" /S /D=%DST%`（`/D` 在行尾、不加引号），返回 `INSTALL_ERR=0`；
- 结果：`app.py / python / start.bat / static / tools / vendor` 全部就位；两个标记文件 **MD5 与安装前完全一致**（`65c09df3…` / `fec44314…`），内容原样保留。

**顺带修掉的一个坑**：等待旧进程退出时，`tasklist` 即使没匹配到任务也返回 `errorlevel=0`，不能拿它判断；原来靠 `find` 过滤，而裸写 `find` 会命中 Git Bash 的 GNU `find`（对存活进程也报「未找到」，安装会永远等不到启动）。现改为绝对路径 `%SystemRoot%\System32\find.exe` 匹配带引号的 PID，实测存活返回 `0`、已退出返回 `1`。

另外确认了 NSIS 的 `/D` **一旦带引号就会被忽略**（第一次测试从 shell 传参被自动加引号，安装器直接落到默认的 `%LOCALAPPDATA%\Programs\ReelPorter`），所以脚本里 `%DST%` 展开时必须保持不加引号。

### 6. 红果免登录即可下完整剧（缺陷修复，本次改动最大的一条）

**现象**：红果短剧在未登录状态下只能下到前几集，后面的集数怎么重试都出不来。此前的处理是提示用户去登录，或者怀疑 Cookie 失效——方向本身就错了。

**原因**：红果网页端对未登录用户只给预览。播放页 `/player/{series_id}` 的 HTML 只渲染前 5 集的 vid，登录后才渲染全部。所以问题不是「下载失败」，而是**解析出来的剧本里就只有 5 集**，下游再怎么重试也无济于事。

实测同一部 64 集的剧（`series_id=7714580924339342361`）：

| 条件 | 拿到 vid |
|---|---|
| 完整 Cookie（23 项） | 64/64 |
| 去掉 httpOnly 字段（15 项） | 5/64 |
| 无 Cookie | 5/64 |

**修复**：新增 App 通道 `reelporter/hongguo_app.py`，绕开网页端限制：

- 改打 `api5-normal-sinfonline*.fqnovel.com`，其 player detail 接口**在无登录态下就返回完整分集列表**；
- 每个请求带四个 Android 签名（`X-Gorgon`、`X-Argus`、`X-Ladon` 加 ticket 时间戳），启动时做一次匿名设备注册，设备信息全局复用；
- 取流时一并拿到 CENC 密钥，合并阶段直接解密，不需要再单独找 key；
- 网页端保留为回落路径，App 通道拿不到时才走原来的逻辑。

**配套**：`reelporter/hongguo.py` 新增 `diagnose_cookie` / `_cookie_pairs` / `_page_flag` / `_auth_state`，把笼统的「需登录」拆成三种情形——Cookie 本身无效、票据齐全但平台关了登录解锁、账号被风控——分别给出可执行的处理建议，避免在平台已放开的情况下还让用户反复去登录。

**验证**：同一 64 集剧集，App 通道匿名取到 64/64，与带完整 Cookie 的网页端持平。

### 7. TikTok 短剧下载无声（选流缺陷修复）

**现象**：`https://www.tiktok.com/shortdrama/episode/7721233700721234952/11` 这部剧下载的 20 集全部没有声音，网页原片正常有声。

**原因**：TikTok 对部分剧集同时下发两类流——`bitrateInfo` 里的 DASH 分离视频流（`Format=dash`、URL 形如 `.../media-video-hvc1/`）和合流 MP4（`Format=mp4`，H.264 + AAC）。分离流的码率与 `DataSize` 反而更大（第 11 集 30,025,178 字节 vs 合流 20,188,750 字节），旧的 `extract_playback_urls` 只按优先级与体积排序，把纯视频 DASH 顶到第一位；音频单独在 `bitrateAudioInfo` 里，从未被使用，于是下出来的 HEVC MP4 一条音轨都没有。

**修复**：
- `reelporter/tiktok.py`：`extract_playback_urls` 改为分层排序——2=音视频合流、1=DASH 纯视频（仅兜底）、0=纯音频；同层再按清晰度排。新增 `_is_dash_media_url` 与 `extract_audio_urls`。
- `reelporter/engine.py`：TikTok 解析出的 `VideoInfo` 携带 `playback_urls`，`_fast_fetch` 按顺序尝试候选直链，避开个别 CDN 节点 404。

**验证与修复存量**：
- 第 11 集端到端重下：`h264 + aac`，44.1kHz 双声道，186.5s / 20,188,750 字节；
- 库内 20 个无声文件全部原地替换为带音轨的合流 MP4，20/20 成功，数据库文件大小同步；全库 TikTok 文件 `silent count = 0`。

### 8. 历史记录（新能力）

**需求**：在左侧导航「视频库」下方增加独立的「历史记录」入口，保留每次解析的链接、封面和标题；卡片样式参考视频库，卡片按钮改为「复制」「删除」；支持搜索、排序、多选、删除；功能随新版打包发布，但历史数据只保留在本机，不打包上传。

**实现**：
- `reelporter/db.py`：新增 `parse_history` 表（URL 唯一，重复解析刷新标题 / 封面 / 时间，空封面不覆盖已有封面），提供 `add_parse_history` / `list_parse_history` / `delete_parse_history`；`stats()` 增加 `history` 计数。
- `reelporter/server.py`：`/api/parse` 成功后写入链接、标题、封面、平台（解析失败不写，也不影响解析本身）；新增 `GET /api/history`（分页、搜索、排序）与 `DELETE /api/history`（单项 / 批量 / 全部，只清记录不碰已下载文件）。
- `static/index.html`、`static/styles.css`、`static/app.js`：侧边栏新增第 4 项「历史记录」与条数角标，独立 `view-history` 页面复用视频库卡片样式；卡片按钮为「复制」「删除」（点封面也复制），工具栏含全选、已选统计、搜索（标题 / 链接 / 平台）、排序（最新优先 / 按标题 / 按链接）、删除所选。

**本地边界**：数据写入 `data/reelporter.db`，`data/` 已被 `.gitignore` 与所有打包脚本排除；已核对暂存目录与四个发布包，均无应用 `data/`，即功能进包、个人解析记录不进包。

**验证**：隔离数据目录端到端验证写入、去重刷新、搜索、排序、失败不写历史、单项 / 批量删除；本机浏览器实测侧边栏入口、计数、复制剪贴板、全选、搜索、排序、单项 / 批量删除并截图确认布局。

### 9. 下载文件名 `.mp4.mp4` 重复（缺陷修复）

**现象**：下载结果出现 `01 - 第 13 集 · The Dragon's Substitute Bride EP13.mp4.mp4`。

**原因**：TikTok 某集描述本身以 `.mp4` 结尾，`tiktok._normalize_episode` 只剥尾部 `EP13` 标记、不剥扩展名，导致标题变成「第 13 集 · ... EP13.mp4」；随后 `engine.download_one` 与合并成片命名又统一补一次 `.mp4`。

**修复**：
- `reelporter/tiktok.py`：先剥描述末尾的视频扩展名，再剥 `EP\d+` 标记；
- `reelporter/engine.py`：新增 `_strip_video_ext()`，生成文件名前剥掉标题末尾自带的视频扩展名（通用兜底，覆盖所有平台）；
- `reelporter/jobs.py`：`_safe_filename()` 同样剥末尾扩展名，文件夹名与合并成片名也不会再叠一次后缀。

**存量清理**：一次性清理数据库历史标题中的扩展名（`jobs` 3 条、`job_items` 77 条）；视频库中已失效的 `.mp4.mp4` 记录随磁盘对账清除。

**验证**：`_strip_video_ext` / `_safe_filename` / `_normalize_episode` 三组用例通过；新解析的标题不再带 `.mp4`。

---

## 三、尚未收口

- ~~Windows 更新方式待定~~ 已确定：Windows 走「下载 `setup.exe` → 静默覆盖安装目录」，用户数据不受影响（见二.5）。
- 源码运行模式（工作区直接跑）下 `_can_apply` 仍返回不可更新，理由见下：
- 打包方案：依赖用户环境 FFmpeg，还是三端自带 FFmpeg，尚未拍板。
