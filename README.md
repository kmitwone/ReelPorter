# ReelPorter

基于 [CharlesPikachu/videodl](https://github.com/CharlesPikachu/videodl) 的本地视频下载控制面板。粘贴链接即可解析，勾选想要的单集，支持批量下载、整包下载和合集合并成一个 MP4。

当前版本 **1.0.7**，最新改动见 [CHANGELOG.md](CHANGELOG.md) 与 [Releases](https://github.com/kmitwone/ReelPorter/releases)。

## 下载

不想配环境就直接下现成包，安装或解压后启动：

| 平台 | 文件 | 说明 |
| --- | --- | --- |
| Windows 64 位（安装版） | [ReelPorter-1.0.7-windows-x64-setup.exe](https://github.com/kmitwone/ReelPorter/releases/latest/download/ReelPorter-1.0.7-windows-x64-setup.exe) | 双击安装到 `%LOCALAPPDATA%\Programs\ReelPorter`；带桌面/开始菜单快捷方式与卸载器。应用内「版本与更新」可直接拉新版 exe 覆盖，**不碰 `data/` 里的视频与任务库** |
| Windows 64 位（免安装） | [ReelPorter-1.0.7-windows-x64-portable.zip](https://github.com/kmitwone/ReelPorter/releases/latest/download/ReelPorter-1.0.7-windows-x64-portable.zip) | 解压即用，内置 Python、FFmpeg、N_m3u8DL-RE；适合放 U 盘或不希望写注册表 |
| macOS（Intel + Apple 芯片） | [ReelPorter-1.0.7-macOS-universal.zip](https://github.com/kmitwone/ReelPorter/releases/latest/download/ReelPorter-1.0.7-macOS-universal.zip) | 通用二进制，解压得到 `ReelPorter.app`，首次打开需在「系统设置 → 隐私与安全性」放行 |
| Linux x86_64 | [ReelPorter-1.0.7-linux-x64.tar.gz](https://github.com/kmitwone/ReelPorter/releases/latest/download/ReelPorter-1.0.7-linux-x64.tar.gz) | 源码 + 一键建虚拟环境，约 2.4 MB；需自备 Python 3.10+ 与 FFmpeg，见下方「Linux 启动」 |
| Android（遥控端） | [ReelPorter-1.0.0-android-remote.apk](https://github.com/kmitwone/ReelPorter/releases/latest/download/ReelPorter-1.0.0-android-remote.apk) | 伴侣 App，连接电脑上开启的局域网模式面板，本身不下载 |

校验值见 [SHA256SUMS.txt](https://github.com/kmitwone/ReelPorter/releases/latest/download/SHA256SUMS.txt)，全部产物在 [Releases](https://github.com/kmitwone/ReelPorter/releases) 页。

从源码运行见下方「启动」。

## 已具备的能力

- **粘贴即解析**：自动匹配 videodl 的平台专用解析器和通用解析器（共 107 个来源）。
- **红果免登录下完整剧**：走 App 接口（`api5-normal-sinfonline*.fqnovel.com`）在无登录态下取全量分集与 CENC 密钥，绕开网页端「匿名只给前 5 集预览」的限制；附带 Cookie 诊断，区分 Cookie 无效、平台关闭登录解锁、账号风控。
- **批量链接**：一次粘贴多条链接，逐条解析后合并到一个待选列表。
- **选择下载**：逐条勾选需要的视频，任务在后台执行，不阻塞页面。
- **多集并发 + 分片并行**（1.0.5 新增）：同一任务内可同时下多集（默认 4，范围 1~8），单个文件可切成多段多连接并行下载（默认 8，范围 1~16），两个参数都可在设置页调整。纯 `requests` 实现，失败自动回落原通道；取消信号后台轮询、进度内存聚合批量落库，避免 SQLite 写放大。
- **批量收集**：多个视频分别保存为独立文件，任务完成后可一键打包成 ZIP。
- **合集合并**：按勾选顺序首尾拼接为一个 MP4。视频参数一致时无损 stream copy；分辨率 / 帧率 / 音频参数不一致时自动统一画布、帧率、采样率后重编码。
- **合集展开**：自动展开哔哩哔哩「合集 / 系列 / 收藏夹」链接，以及解析器返回的多 P / 多视频结果。
- **TikTok 短剧整剧展开**：粘贴 `tiktok.com/shortdrama/episode/...` 链接后，通过 TikTok 公开详情接口拉取完整剧集目录（按 `hasMore` / `cursor` 分页，自动去重、排序并报告缺集），一次显示整部剧。该示例《My Lottery Prize, Not My Brother's》的 74 集目录已验证。
- **TikTok 有声合流优先**（1.0.6 修复）：TikTok 对部分剧集会同时下发体积更大的 DASH 纯视频流和带 AAC 音轨的合流 MP4；现在优先选合流 MP4，并携带多条候选地址自动回落，不再下出「画面正常但全集无声」的文件。
- **视频库与磁盘同步**（1.0.5 新增）：打开视频库、窗口重新聚焦、保存/打开文件时都会比对磁盘；文件被移走、改名或删除后记录直接从库里移除，条数与占用统计同步变化。
- **素材库**：已完成文件在浏览器内预览、单独保存、打开所在文件夹、ZIP 打包、删除。
- **任务恢复**：任务与文件索引保存在本机 SQLite；服务重启时，排队任务继续执行，执行中的任务标记中断，已完成文件保留。任务卡片运行中显示「已用 xx」，结束后定格「耗时 xx」。
- **新版自动提醒**（1.0.5 新增）：启动时静默检查更新，有新版本就在侧边栏「版本与更新」点亮角标，同一版本只提示一次，每 6 小时复查。Windows 安装版可在面板内直接拉取 exe 覆盖，视频库不受影响。
- **高级选项**：可指定解析源、填写 Cookie、设置 HTTP/HTTPS 代理、调整单任务并发与单文件分片连接数。

## 启动

### Windows

双击 `start.bat`，或在本目录执行：

```bash
.venv/Scripts/python.exe app.py --port 8765
```

### Linux / macOS（从源码）

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python app.py --port 8765
```

下载的 Linux 包里已经把上述步骤做成脚本：

```bash
tar -xzf ReelPorter-1.0.7-linux-x64.tar.gz
cd ReelPorter-1.0.7
./install.sh      # 只需一次：建 .venv 并装依赖
./start.sh        # 启动
```

浏览器会自动打开 <http://127.0.0.1:8765>。如果希望自己控制端口或不开浏览器：

```bash
.venv/Scripts/python.exe app.py --port 9000 --no-browser   # Windows
REELPORTER_PORT=9000 REELPORTER_NO_BROWSER=1 ./start.sh    # Linux / macOS
```

服务只绑定 `127.0.0.1`，默认不向局域网暴露。

## 使用方式

1. 在输入框粘贴视频、合集或直链地址；多条链接可每行一条。
2. 点击「解析链接」。合集链接会展开为选集；单个视频若属于某个合集，会出现「展开整个合集」入口。
3. 勾选需要的视频。
4. 选择：
   - **单独下载**：每个视频保存为独立文件；完成后可「打包下载」全部结果。
   - **合并为一部**：按勾选后的编号顺序拼成一个 MP4，在任务页或视频库预览 / 保存。
5. 在「下载任务」查看进度；在「视频库」播放、保存、打开文件夹、打包或删除文件。

数据与成品位置（全部在 `data/` 下，更新应用时不会被覆盖）：

- 数据库：`data/reelporter.db`（旧版 `data/studio.db` 会自动迁移）
- 视频成品：`data/downloads/<任务ID>/`
- 临时与解析工作目录：`data/tmp/`、`data/parse_work/`

可用环境变量 `REELPORTER_DATA` 把整个数据目录指到别处，例如外置硬盘：

```bash
REELPORTER_DATA=/mnt/data/reelporter ./start.sh
```

## TikTok 短剧下载与登录

TikTok 短剧的**目录**是公开的，不登录也能完整展开；但单集**播放**页面在未登录时会显示 “Log in to start watching”，TikTok 也不会返回播放地址。

因此整剧下载需要一次性配置登录 Cookie：

1. 在电脑浏览器打开 TikTok 并登录，确认这部剧可以正常播放。
2. 按 `F12` → `Network` → 刷新任意一个 `www.tiktok.com` 请求 → 复制请求头里的完整 `Cookie`。
3. 打开控制面板左侧「解析设置」→ 粘贴到 **Cookie** → 保存。
4. 重新解析整部短剧，勾选剧集后下载，或选择「合并为一部」。

下载时会复用这台电脑上的 Chrome / Edge（通过 Playwright 无头浏览器）读取剧集真实播放地址；Cookie 失效时会提示重新复制。未填写 Cookie 时，整剧目录仍会正常展开，点击下载会引导打开 Cookie 设置。

> 当前环境没有你的 TikTok 登录态，因此整剧目录、分页、缺集校验和下载管线已自动化验证；真实单集播放地址的获取需要你按上述步骤填入 Cookie 后在本机验证。

## TikTok 链接类型与解析行为

TikTok 的链接分四类，面板会先分类再动手，不再把主页链接丢进「两百个解析器逐个试」的慢路径：

| 链接形态 | 解析方式 | 是否需要 Cookie |
| --- | --- | --- |
| 短剧 `/shortdrama/episode/<剧ID>/<集>` | 公开接口展开整部剧目录 | 目录不需要；**播放地址需要** |
| 单条视频 `/@账号/video/<视频ID>` | 直接识别视频 ID，秒级返回条目 | 下载播放地址通常需要 |
| 作者主页 `/@账号` | 无头浏览器读取主页视频网格 | **强烈建议填写**，匿名常被风控拦成空壳页面 |
| `/foryou`、`/tag`、`/search` 等 | 立即返回明确提示，不解析 | — |

解析有硬超时：TikTok 类 75 秒、通用平台 120 秒。超时或失败都会给出中文原因，页面上的解析按钮会显示已等待秒数，不会再无限转圈。

> TikTok 主页有时会向无登录浏览器返回「空壳页面」（HTML 有内容但视频网格为空，`/api/post/item_list/` 返回空）。此时面板会提示填写 Cookie，而不是继续等待。这是平台风控行为，不是本地服务卡死。

## 分享给同伴使用

**不要直接把整个文件夹打包发出去。** 里面有三类东西不适合分享：

| 内容 | 为什么不能带 |
| --- | --- |
| `.venv/` | 约 240 MB，且里面的路径写死为本机绝对路径，换台电脑 100% 跑不起来 |
| `data/` | 含 `reelporter.db`（任务记录与**你填过的 Cookie**）、下载的视频、日志和调试产物 |
| `reelporter_outputs/`、`__pycache__/` | 下载中间文件与缓存，无意义 |

正确做法是用仓库自带脚本生成干净包：

```bash
.venv/Scripts/python.exe scripts/make_package.py --list
# 输出 dist/ReelPorter-<日期>.zip，含源码与 vendor，不含 data 与 .venv
```

同伴拿到 zip 后：

1. 解压，双击 `install.bat`：自动建 `.venv`、装依赖、装 Playwright 浏览器（直连失败会自动切清华镜像）。
2. 安装前提：Windows + **Python 3.10+**（安装时勾选 Add to PATH）；需要「合并为一部」时再装 **FFmpeg**。
3. 双击 `start.bat` 启动，浏览器自动打开 `http://127.0.0.1:8765`。
4. 如果要下 TikTok，让对方在「解析设置」里填自己的 Cookie —— Cookie 不要共用。

包内保留 `vendor/`（引擎源码与上游许可）和 `tools/N_m3u8DL-RE.exe`，所以对方不需要再拉 GitHub 仓库；`data/` 首次启动会自动重建。

## 当前支持的合集形态

- 哔哩哔哩新版合集：`https://space.bilibili.com/<mid>/lists/<id>?type=season`
- 哔哩哔哩系列：`.../lists/<id>?type=series`、`.../channel/seriesdetail?sid=...`
- 哔哩哔哩频道合集：`.../channel/collectiondetail?sid=...`
- 哔哩哔哩收藏夹：`.../favlist?fid=...`（私密收藏夹需 Cookie）
- 哔哩哔哩多 P 视频、番剧、课程：由 videodl 解析器返回多集后自动进入待选列表
- 红果短剧：App 通道匿名展开全部分集，无需登录
- 其他平台：只要 videodl 解析器返回多个视频，UI 会同样展示为可批量 / 可合并列表

> 单个 BV 视频默认只解析该视频本身；若它属于合集，页面会提示展开，而不会擅自下载整个合集。

## 环境与依赖

- Python 3.10+（本项目已使用 `.venv` 与 Python 3.13 验证）
- **FFmpeg / ffprobe**：合并视频和处理 HLS 必需；Windows / macOS 现成包已内置，Linux 请用系统包管理器安装（`sudo apt install ffmpeg`）
- **N_m3u8DL-RE v0.6.0-beta**：Windows / macOS 包内置，启动时自动加入 PATH；Linux 包不带 `.exe`，需要的话把 Linux 版可执行文件放到 `tools/` 并给可执行权限，缺了不影响主流程
- **Playwright + 本机 Chrome / Edge**：用于带登录 Cookie 读取 TikTok 短剧真实播放地址，以及抖音/TikTok 的浏览器通道；依赖已加入 `requirements.txt`，装完依赖后首次使用还需 `.venv/bin/python -m playwright install chromium`（Linux/macOS）或 `.venv/Scripts/python.exe -m playwright install chromium`（Windows）
- 可选：`aria2c`、`mp4decrypt`（Bento4）；未安装时会自动退回 FFmpeg / 内置下载器
- Python 依赖见 `requirements.txt` / `requirements-engine.txt`

### 上限

- 单个任务 / 单个合集最多 **3000** 项
- 目录接口报告集数超过上限时会提示截断；目录缺集会按 EP 编号显示警告

### 依赖安装

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt      # Windows
.venv/bin/python -m pip install -r requirements.txt              # Linux / macOS
```

如果 PyPI 解析 `pyfreeproxy` / `quickjs` 在 Python 3.13 上冲突，本项目已把该可选自动代理依赖从 `requirements-engine.txt` 剔除；面板使用显式 HTTP/HTTPS 代理，不依赖 `pyfreeproxy`。

## 已验证的能力

1.0.7 新增「历史记录」页面（写入 / 去重刷新 / 搜索 / 排序 / 复制 / 单项与批量删除，本地浏览器实测并截图确认）及下载文件名 `.mp4.mp4` 重复修复；历史记录只写本机 `data/reelporter.db`，不进发布包。

1.0.6 在 Windows 上做过完整验证，覆盖：

- TikTok 短剧选流修复：20 个无声文件（HEVC 纯视频）原地替换为 H.264 + AAC 合流 MP4，20/20 成功；全库 TikTok 文件无声数 0
- 红果 App 通道匿名取全量分集（64 集剧集实测 64/64，网页端匿名仅 5/64）
- 单任务多集并发与单文件分片并行：8 连接 / 9MB 逐字节一致、0 分片残留；任务总耗时 43.23s → 11.88s
- 并发任务封面兜底、视频库与磁盘对账（真实库 137 → 87 条，移走与删除统一移除）
- Windows `setup.exe` 静默覆盖安装到带空格路径，`data/downloads` 与 `data/reelporter.db` 的 MD5 保持不变
- TikTok 整剧目录分页、去重、排序、缺集与截断判定
- 短剧条目的登录门槛，播放地址优先级与 Cookie 解析
- 短剧条目 → VideoInfo → MP4 的完整下载管线
- API 参数校验与错误边界
- 真实 HTTP 下载、批量下载、单文件下载、ZIP 打包
- 同格式无损合并（`-c copy`）与混合参数重编码合并
- 无声分集自动补音轨
- 部分分集失败时保留已成功文件
- 任务取消、文件锁与 SQLite 生命周期
- 便携版与安装版启动后 `/api/health` 返回 200；安装/卸载路径清理干净

界面级冒烟检查（需要本机 Chrome 与 Playwright）：

```bash
.venv/Scripts/python.exe scripts/ui_check.py
```

## 安全边界

- 控制面板**没有登录鉴权**，只适合在本机 `127.0.0.1` 使用；不要把它直接暴露到公网或局域网。
- Cookie / 代理设置保存在浏览器 localStorage；提交任务时 Cookie 会存入本机 SQLite 供后台下载使用，不会发送到第三方服务。
- 只接受 `http://` / `https://` 媒体链接，不接受 `file://` 等本地协议。
- 所有文件下载、删除、ZIP 打包均通过数据库中的文件 ID 访问，并限制在 `data/downloads` 内，不提供任意路径读取。
- 合并与下载只处理用户提供的链接；请仅保存你有权下载的内容。

## 项目结构

```text
app.py                 启动入口
reelporter/
  server.py            Flask API / 文件流 / ZIP / 视频库对账
  engine.py            videodl 适配、链接解析、合集展开、单条下载
  fetcher.py           并行分片下载器（Range 多连接 + 顺序拼接 + 分片清理）
  hongguo_app.py       红果 App 通道（匿名设备签名、全量分集、CENC 密钥）
  hongguo.py           红果 Cookie 诊断
  tiktok.py            TikTok 目录展开、Cookie 会话与合流优先选流
  merger.py            FFmpeg 无损拼接 / 统一参数重编码
  jobs.py              后台任务队列、多集并发、进度聚合、取消
  db.py                SQLite 持久化、视频库对账、封面兜底
  updater.py           版本检查与 Windows/macOS 自动更新
  config.py            路径与上限
static/                控制面板 UI
vendor/                引擎源码（videodl 与上游许可）
tools/                 内置 N_m3u8DL-RE、FFmpeg（Windows/macOS 包）
scripts/               UI 检查、打包与发布脚本
build_tmp/             打包暂存与安装器脚本（zip_win / zip_mac / zip_linux / installer_rp.nsi）
data/                  运行时数据（数据库、成品、日志）
CHANGELOG.md           v1.0.4 之后的逐项变更说明
```

## 说明

videodl 与 N_m3u8DL-RE 均为第三方开源项目；videodl 上游声明仅用于学习、禁止商业使用。部分平台依赖第三方解析接口，接口失效或需要登录时请填写 Cookie / 切换解析源。DRM 受保护内容不在本工具的破解范围内。
