#!/usr/bin/env python3
"""版本号自增、打 tag、推送。

版本真源只有一处：reelporter/__init__.py 里的 __version__。
打包脚本（zip_win.py / zip_mac.py / build_mac.py / installer_rp.nsi）
都在运行时读这个值，所以这里只改一行就够了。

默认行为：补丁号 +1（1.0.0 → 1.0.1），写回文件、提交、打 tag、推 main 与 tag。

用法：
  python scripts/release.py --keep        # 本次沿用当前版本号，只提交 + 打 tag + 推送
  python scripts/release.py               # 版本号 +1，然后提交 + 打 tag + 推送
  python scripts/release.py --dry-run     # 只打印将要做什么，不落盘
  python scripts/release.py --no-push     # 改文件、提交、打 tag，但不推送

Release 的源码包由 GitHub 按 tag 现打，所以打完 tag 还要让
scripts/tag_source_sync.py 校验一次源码包与 tag 是否一致。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INIT_FILE = ROOT / "reelporter" / "__init__.py"
VERSION_RE = re.compile(r'__version__\s*=\s*"([^"]+)"')


def read_version() -> str:
    text = INIT_FILE.read_text(encoding="utf-8")
    match = VERSION_RE.search(text)
    if not match:
        raise SystemExit(f"在 {INIT_FILE} 里找不到 __version__")
    return match.group(1)


def write_version(version: str) -> None:
    text = INIT_FILE.read_text(encoding="utf-8")
    new_text, count = VERSION_RE.subn(f'__version__ = "{version}"', text, count=1)
    if count != 1:
        raise SystemExit("写入版本号失败：没有匹配到 __version__")
    INIT_FILE.write_text(new_text, encoding="utf-8", newline="\n")


def bump_patch(version: str) -> str:
    parts = version.split(".")
    if not parts or not parts[-1].isdigit():
        raise SystemExit(f"版本号格式不支持自增：{version}（期望形如 1.0.0）")
    parts[-1] = str(int(parts[-1]) + 1)
    return ".".join(parts)


def run(cmd: list[str], check: bool = True, capture: bool = False) -> str:
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=capture, text=True, encoding="utf-8")
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise SystemExit(f"命令失败：{' '.join(cmd)}\n{detail}")
    return (proc.stdout or "").strip() if capture else ""


def main() -> int:
    parser = argparse.ArgumentParser(description="版本号自增 + 打 tag + 推送")
    parser.add_argument("--keep", action="store_true", help="沿用当前版本号，不自增")
    parser.add_argument("--dry-run", action="store_true", help="只打印，不落盘")
    parser.add_argument("--no-push", action="store_true", help="不推送")
    parser.add_argument("--message", default="", help="附加到提交说明末尾的补充描述")
    args = parser.parse_args()

    current = read_version()
    target = current if args.keep else bump_patch(current)
    tag = f"v{target}"
    print(f"当前版本 {current} → 目标版本 {target}（tag {tag}）")

    if args.dry_run:
        print("dry-run：不写文件、不提交、不推送")
        return 0

    if target != current:
        write_version(target)
        print(f"已写入 {INIT_FILE.relative_to(ROOT)}")

    # 提交：版本号变更 + 其余工作区改动一起进同一个提交，避免出现孤立的版本提交。
    run(["git", "add", "-A"])
    status = run(["git", "status", "--porcelain"], capture=True)
    if status:
        subject = f"chore(release): {tag}"
        body = args.message.strip()
        message = f"{subject}\n\n{body}" if body else subject
        run(["git", "commit", "-m", message])
        print(f"已提交：{subject}")
    else:
        print("工作区干净，跳过提交")

    # tag 指向 HEAD，保证 Release 的源码包就是这份代码。
    run(["git", "tag", "-f", tag])
    print(f"已把 {tag} 指向 {run(['git', 'rev-parse', '--short', 'HEAD'], capture=True)}")

    if args.no_push:
        print("已跳过推送（--no-push）")
        return 0

    run(["git", "push", "origin", "HEAD:main"])
    print("已推送 main")
    run(["git", "push", "--force", "origin", f"refs/tags/{tag}"])
    print(f"已推送 tag {tag}")
    print("下一步：打包并上传 Release，然后 python scripts/tag_source_sync.py --tag " + tag + " 校验源码包")
    return 0


if __name__ == "__main__":
    sys.exit(main())
