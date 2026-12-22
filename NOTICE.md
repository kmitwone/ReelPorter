# 第三方组件与许可声明

本仓库包含自有代码与第三方组件，两者的许可**不相同**，请分别阅读。

## 1. 本仓库自有代码

范围：`app.py`、`reelporter/`、`static/`、`scripts/`、`tests/`、`start.bat`、`install.bat`、`README.md`、本文档，以及 `build_tmp/` 中的打包脚本。

许可：MIT，见根目录 `LICENSE`。版权归 ReelPorter contributors。

## 2. videodl 解析引擎（`vendor/`）

- 项目：[CharlesPikachu/videodl](https://github.com/CharlesPikachu/videodl)
- 版权：Copyright (c) CharlesPikachu
- 许可：**PolyForm Noncommercial License 1.0.0**（非商业许可）
- 本仓库中的 `vendor/` 为上游代码的副本，版本对应上游提交 `41fd351`（2026-12-21）。运行时由 `reelporter/config.py` 的 `ENGINE_SRC_DIR` 指向该目录，`import videodl` 从这里加载。
- 该目录仅保留运行所必需及署名所需的文件：`videodl/`（引擎包）、`LICENSE`、`README.md`、`CITATION.cff`、`CODE_OF_CONDUCT.md`、`docs/*.md`、`docs/logo.png`、`docs/pikachu.jpg`、`setup.py`、`requirements.txt`。其中上游 `LICENSE`、`README.md`、`CITATION.cff`、`CODE_OF_CONDUCT.md` **原样保留，未做任何修改**。
- 未收录的仅为与运行无关的上游仓库资产：`.github/`（issue 模板、赞助商 banner、workflow）、`daily_test_results/`（上游 CI 产物）、`docs/screenshot.gif` 与 `docs/screenshot.mp4`（演示图，上游通过 GitHub raw 远程地址引用）、`mcp/`、`scripts/`、`index.html`、`Makefile`、`MANIFEST.in`、`.readthedocs.yaml`。这些文件均不影响引擎运行，可从上游仓库按同一提交取回。

**这意味着**：任何包含 `vendor/` 或打包了 videodl 引擎的发行物（`打包/` 下的 Windows、macOS 包）都受 PolyForm Noncommercial 1.0.0 约束，**不得用于商业用途**。商业使用需另行向上游作者取得授权。

## 3. 其他第三方组件

| 组件 | 许可 | 说明 |
| --- | --- | --- |
| FFmpeg / ffprobe | GPL v3（或 LGPL，取决于构建） | 未随源码仓库分发；`tools/` 与发行包中的二进制按 GPL 条款分发，需随附许可文本与源码获取方式 |
| N_m3u8DL-RE | MIT | `tools/N_m3u8DL-RE.exe`，v0.6.0-beta |
| Python 依赖 | 各自许可 | 见 `requirements.txt`、`requirements-engine.txt`，以 PyPI 页面声明为准 |

## 4. 使用限制

- 本工具只处理用户自行提供的链接，不提供任何内容源、不绕过 DRM。
- 请仅下载你有权保存的内容，并遵守目标平台的服务条款与当地法律。
- 控制面板无鉴权，仅限本机 `127.0.0.1` 使用。

## 5. 免责

本项目为个人自用的本地工具封装，与上述第三方项目的作者无隶属或背书关系。第三方解析接口随时可能失效，作者不对可用性作任何担保。
