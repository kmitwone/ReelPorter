# ReelPorter

基于 [CharlesPikachu/videodl](https://github.com/CharlesPikachu/videodl) 的本地视频下载控制面板。粘贴链接即可解析，勾选想要的单集，支持批量下载、整包下载和合集合并成一个 MP4。

## 下载

不想配环境就直接下现成包，解压或安装后双击启动：

| 平台 | 文件 | 说明 |
| --- | --- | --- |
| Windows 64 位（免安装） | [ReelPorter-1.0.0-windows-x64-portable.zip](https://github.com/kmitwone/ReelPorter/releases/latest/download/ReelPorter-1.0.0-windows-x64-portable.zip) | 解压即用，内置 Python、FFmpeg、N_m3u8DL-RE |
| Windows 64 位（安装版） | [ReelPorter-1.0.0-windows-x64-setup.exe](https://github.com/kmitwone/ReelPorter/releases/latest/download/ReelPorter-1.0.0-windows-x64-setup.exe) | 装到 `%LOCALAPPDATA%`，带桌面与开始菜单快捷方式、卸载器 |
| macOS（Intel + Apple 芯片） | [ReelPorter-1.0.0-macOS-universal.zip](https://github.com/kmitwone/ReelPorter/releases/latest/download/ReelPorter-1.0.0-macOS-universal.zip) | 通用二进制，首次打开需右键「打开」绕过 Gatekeeper |
| Android（遥控端） | [ReelPorter-1.0.0-android-remote.apk](https://github.com/kmitwone/ReelPorter/releases/latest/download/ReelPorter-1.0.0-android-remote.apk) | 伴侣 App，连接电脑上开启的局域网模式面板，本身不下载 |

校验值见 [SHA256SUMS.txt](https://github.com/kmitwone/ReelPorter/releases/latest/download/SHA256SUMS.txt)，全部产物在 [Releases](https://github.com/kmitwone/ReelPorter/releases) 页。

从源码运行见下方「启动」。

## 已具备的能力

- **粘贴即解析**：自动匹配 videodl 的平台专用解析器和通用解析器（共 107 个来源）。
- **批量链接**：一次粘贴多条链接，逐条解析后合并到一个待选列表。
- **选择下载**：逐条勾选需要的视频，任务在后台串行下载，不阻塞页面。
- **批量收集**：多个视频分别保存为独立文件，任务完成后可一键打包成 ZIP。
- **合集合并**：按勾选顺序首尾拼接为一个 MP4。视频参数一致时无损 stream copy；分辨率 / 帧率 / 音频参数不一致时自动统一画布、帧率、采样率后重编码。
- **合集展开**：自动展开哔哩哔哩「合集 / 系列 / 收藏夹」链接，以及解析器返回的多 P / 多视频结果。
- **TikTok 短剧整剧展开**：粘贴 `tiktok.com/shortdrama/episode/...` 链接后，通过 TikTok 公开详情接口拉取完整剧集目录（按 `hasMore` / `cursor` 分页，自动去重、排序并报告缺集），一次显示整部剧。该示例《My Lottery Prize, Not My Brother's》的 74 集目录已验证。
- **素材库**：已完成文件在浏览器内预览、单独保存、ZIP 打包、删除。
- **任务恢复**：任务与文件索引保存在本机 SQLite；服务重启时，排队任务继续执行，执行中的任务标记中断，已完成文件保留。
- **高级选项**：可指定解析源、填写 Cookie、设置 HTTP/HTTPS 代理。

## 启动

在 Windows 上双击 `start.bat`，或在本目录执行：

```bash
.venv/Scripts/python.exe app.py --port 8765
```

浏览器会自动打开 <http://127.0.0.1:8765>。如果希望自己控制端口：

```bash
.venv/Scripts/python.exe app.py --port 9000 --no-browser
```

服务只绑定 `127.0.0.1`，默认不向局域网暴露。

## 使用方式

1. 在输入框粘贴视频、合集或直链地址；多条链接可每行一条。
2. 点击「解析链接」。合集链接会展开为选集；单个视频若属于某个合集，会出现「展开整个合集」入口。
3. 勾选需要的视频。
4. 选择：
   - **单独下载**：每个视频保存为独立文件；完成后可「打包下载」全部结果。
   - **合并为一部**：按勾选后的编号顺序拼成一个 MP4，在任务页或视频库预览 / 保存。
5. 在「下载任务」查看进度；在「视频库」播放、保存、打包或删除文件。

数据与成品位置：

- 数据库：`data/studio.db`
- 视频成品：`data/downloads/<任务ID>/`
- 运行时日志：`data/server.log`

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

TikTok 的链接分四类，面板会先分类再动手，不再把主页链接丢进"两百个解析器逐个试"的慢路径：

| 链接形态 | 解析方式 | 是否需要 Cookie |
| --- | --- | --- |
| 短剧 `/shortdrama/episode/<剧ID>/<集>` | 公开接口展开整部剧目录 | 目录不需要；**播放地址需要** |
| 单条视频 `/@账号/video/<视频ID>` | 直接识别视频 ID，秒级返回条目 | 下载播放地址通常需要 |
| 作者主页 `/@账号` | 无头浏览器读取主页视频网格 | **强烈建议填写**，匿名常被风控拦成空壳页面 |
| `/foryou`、`/tag`、`/search` 等 | 立即返回明确提示，不解析 | — |

解析有硬超时：TikTok 类 75 秒、通用平台 120 秒。超时或失败都会给出中文原因，页面上的解析按钮会显示已等待秒数，不会再无限转圈。

> TikTok 主页有时会向无登录浏览器返回"空壳页面"（HTML 有内容但视频网格为空，`/api/post/item_list/` 返回空）。此时面板会提示填写 Cookie，而不是继续等待。这是平台风控行为，不是本地服务卡死。

## 分享给同伴使用

**不要直接把整个文件夹打包发出去。** 里面有三类东西不适合分享：

| 内容 | 为什么不能带 |
| --- | --- |
| `.venv/` | 约 240 MB，且里面的路径写死为本机绝对路径，换台电脑 100% 跑不起来 |
| `data/` | 含 `studio.db`（任务记录与**你填过的 TikTok Cookie**）、下载的视频、日志和调试产物 |
| `reelporter_outputs/`、`__pycache__/` | 下载中间文件与缓存，无意义 |

正确做法是用仓库自带脚本生成干净包：

```bash
.venv/Scripts/python.exe scripts/make_package.py --list
# 输出 dist/ReelPorter-<日期>.zip（约 28 MB，含 230+ 个文件）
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
- 其他平台：只要 videodl 解析器返回多个视频，UI 会同样展示为可批量 / 可合并列表

> 单个 BV 视频默认只解析该视频本身；若它属于合集，页面会提示展开，而不会擅自下载整个合集。

## 环境与依赖

- Python 3.10+（本项目已使用 `.venv` 与 Python 3.13 验证）
- **FFmpeg / ffprobe**：合并视频和处理 HLS 必需；当前机器已安装
- **N_m3u8DL-RE v0.6.0-beta**：已放入 `tools/`，启动时自动加入 PATH，用于增强 HLS / 加密流下载
- **Playwright + 本机 Chrome / Edge**：用于带登录 Cookie 读取 TikTok 短剧真实播放地址；依赖已加入 `requirements.txt`
- 可选：`aria2c`、`mp4decrypt`（Bento4）；未安装时会自动退回 FFmpeg / 内置下载器
- Python 依赖见 `requirements.txt` / `requirements-engine.txt`

### 上限

- 单个任务 / 单个合集最多 **300** 项
- 目录接口报告集数超过上限时会提示截断；目录缺集会按 EP 编号显示警告

### 依赖安装

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt
```

如果 PyPI 解析 `pyfreeproxy` / `quickjs` 在 Python 3.13 上冲突，本项目已把该可选自动代理依赖从 `requirements-engine.txt` 剔除；面板使用显式 HTTP/HTTPS 代理，不依赖 `pyfreeproxy`。

## 已验证的能力

1.0.0 发版前在 Windows 13 代机器上做过一轮完整验证，覆盖：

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
  server.py            Flask API / 文件流 / ZIP
  engine.py            videodl 适配、链接解析、合集展开、单条下载
  merger.py            FFmpeg 无损拼接 / 统一参数重编码
  jobs.py              后台任务队列、进度、取消、文件登记
  db.py                SQLite 持久化
  config.py            路径与上限
static/                控制面板 UI
vendor/                引擎源码（videodl 与上游许可）
tools/                 内置 N_m3u8DL-RE
scripts/               浏览器 UI 检查
data/                  运行时数据（数据库、成品、日志）
```

## 说明

videodl 与 N_m3u8DL-RE 均为第三方开源项目；videodl 上游声明仅用于学习、禁止商业使用。部分平台依赖第三方解析接口，接口失效或需要登录时请填写 Cookie / 切换解析源。DRM 受保护内容不在本工具的破解范围内。
