"""把本工作台打包成一个可以直接发给同伴的 zip（不含本机虚拟环境、数据与下载内容）。"""
from __future__ import annotations

import argparse
import fnmatch
import subprocess
import sys
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST_DIR = ROOT / "dist"

# 这些目录/文件不进包：虚拟环境绑定了本机绝对路径，data 里有 Cookie、任务记录和下载文件。
EXCLUDE_DIRS = [
    ".venv", "data", "dist", "reelporter_outputs", "__pycache__", ".workbuddy",
    ".git", ".pytest_cache", ".playwright-cli", ".Playwright", "tmp",
]
EXCLUDE_GLOBS = [
    "*.pyc", "*.pyo", "*.log", "*.zip", "*.tmp", "*.part",
    "tiktok-*.html", "tiktok-*.json", "tiktok-*.png", "tiktok-*.txt", "tiktok-*.js",
]
# 这些必须带上
REQUIRED = [
    "app.py", "start.bat", "install.bat", "requirements.txt", "requirements-engine.txt",
    "README.md", "reelporter", "static", "videodl-src", "tools",
]


def build_archive(out_dir: Path | None = None) -> Path:
    out_dir = out_dir or DIST_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    missing = [name for name in REQUIRED if not (ROOT / name).exists()]
    if missing:
        raise SystemExit(f"缺少必要文件：{', '.join(missing)}")
    stamp = datetime.now().strftime("%Y%m%d")
    archive = out_dir / f"ReelPorter-{stamp}.zip"
    root_prefix = "ReelPorter"
    added = 0
    skipped = 0
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for path in sorted(ROOT.rglob("*")):
            rel = path.relative_to(ROOT)
            parts = rel.parts
            if any(part in EXCLUDE_DIRS for part in parts):
                skipped += 1
                continue
            if path.is_dir():
                continue
            name = rel.name
            if any(fnmatch.fnmatch(name, pattern) for pattern in EXCLUDE_GLOBS):
                skipped += 1
                continue
            # 跳过藏在子目录里的临时数据目录，例如 data/downloads 之外的历史调试产物
            arcname = f"{root_prefix}/{rel.as_posix()}"
            zf.write(path, arcname)
            added += 1
    size_mb = archive.stat().st_size / 1048576
    print(f"已生成：{archive}")
    print(f"包含 {added} 个文件，跳过 {skipped} 项（虚拟环境 / 数据 / 下载 / 缓存），体积 {size_mb:.1f} MB")
    return archive


def list_archive(archive: Path) -> None:
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
    top = sorted({n.split("/")[1] for n in names if n.count("/") >= 1 and n.split("/")[1]})
    print("包内顶层目录/文件：", ", ".join(top))
    for bad in ("data/", ".venv/", "reelporter_outputs/"):
        hit = any(bad in n for n in names)
        print(f"  检查 {bad:<18} {'存在（异常）' if hit else '已排除'}")


def main() -> int:
    parser = argparse.ArgumentParser(description="生成可分发的 zip 包")
    parser.add_argument("--out", default="", help="输出目录，默认 dist/")
    parser.add_argument("--list", action="store_true", help="打包后打印包内结构校验")
    args = parser.parse_args()
    archive = build_archive(Path(args.out).resolve() if args.out else None)
    if args.list:
        list_archive(archive)
    return 0


if __name__ == "__main__":
    sys.exit(main())
