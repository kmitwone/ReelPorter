#!/usr/bin/env python3
"""Keep GitHub's auto-generated source archives in sync with the release tag.

GitHub does not build "Source code (zip)" / "Source code (tar.gz)" from the
default branch. It builds them on demand from the **tag** the release points
at. So after the tag has drifted behind `main`, moving `main` changes nothing:
the download page keeps serving the old commit's code.

This script:
  1. compares the remote tag with the intended commit (default: HEAD)
  2. optionally pins the tag to that commit and force-pushes it (--fix)
  3. downloads the archives GitHub just generated and verifies a set of
     sentinel files byte-for-byte against the commit's blobs
  4. retries with a cache-buster, because codeload caches archives for a while

Usage:
  python scripts/tag_source_sync.py                 # verify current tag
  python scripts/tag_source_sync.py --fix           # pin tag to HEAD, then verify
  python scripts/tag_source_sync.py --tag v1.0.0 --commit <sha> --fix
  python scripts/tag_source_sync.py --install-hook  # guard future tag pushes

Exit codes: 0 in sync, 1 drift/verification failure, 2 usage or network error.
"""
from __future__ import annotations

import argparse
import io
import os
import random
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

# Files that must match between the archive and the commit. Chosen to cover
# every layer that broke before: engine, Hongguo parser, and the web UI.
SENTINELS = (
    "app.py",
    "requirements.txt",
    "reelporter/engine.py",
    "reelporter/hongguo.py",
    "reelporter/server.py",
    "static/app.js",
    "static/index.html",
    "static/styles.css",
)

HOOK_MARKER = "# reelporter:tag-source-guard"
UA = "ReelPorter-tag-source-sync"


def info(msg: str) -> None:
    print(f"  {msg}")


def ok(msg: str) -> None:
    print(f"  [OK] {msg}")


def warn(msg: str) -> None:
    print(f"  [!] {msg}")


def fail(msg: str) -> None:
    print(f"  [X] {msg}")


def run_git(args: list[str], cwd: Path, check: bool = True) -> str:
    cmd = ["git", *args]
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8")
    if check and proc.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} 失败：{(proc.stderr or proc.stdout).strip()}")
    return proc.stdout


def repo_root() -> Path:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"当前目录不是 git 仓库：{exc}")
    return Path(out)


def resolve_commit(repo: Path, ref: str) -> str:
    return run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], repo).strip()


def remote_slug(repo: Path) -> tuple[str, str]:
    url = run_git(["remote", "get-url", "origin"], repo).strip()
    if url.startswith("git@") and ":" in url:
        path = url.split(":", 1)[1]
    else:
        path = urllib.parse.urlparse(url).path
    parts = [p for p in path.strip("/").removesuffix(".git").split("/") if p]
    if len(parts) < 2:
        raise SystemExit(f"无法从 origin 地址解析仓库名：{url}")
    return parts[-2], parts[-1]


def local_tag_commit(repo: Path, tag: str) -> str:
    out = run_git(["rev-list", "-n", "1", f"refs/tags/{tag}"], repo, check=False).strip()
    return out


def remote_tag_shas(repo: Path, tag: str) -> tuple[str, str]:
    """Return (tag_object_sha, peeled_commit_sha); either may be empty."""
    out = run_git(["ls-remote", "--tags", "origin", f"refs/tags/{tag}"], repo, check=False)
    plain = peeled = ""
    for line in out.splitlines():
        sha, _, ref = line.partition("\t")
        if ref == f"refs/tags/{tag}":
            plain = sha.strip()
        elif ref == f"refs/tags/{tag}^{{}}":
            peeled = sha.strip()
    return plain, peeled


def git_blob(repo: Path, commit: str, path: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "show", f"{commit}:{path}"], cwd=str(repo), capture_output=True
    )
    return proc.stdout if proc.returncode == 0 else None


# 线路选择：直连与代理谁更快由实测决定，并按主机缓存结果。
# 只取一小段做探测并不可靠——直连常常前几百 KB 很快，随后被限速到几十 KB/s，
# 所以这里让两条线路同时完整下载，谁先完成就用谁的结果，另一条立即中断。
_ROUTE_TIMEOUT = 300
_ROUTE_CACHE: dict[str, bool] = {}  # host -> prefer_direct


def _open_route(url: str, direct: bool, timeout: float):
    handlers: list[urllib.request.BaseHandler] = []
    if direct:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return opener.open(req, timeout=timeout)


def _download_with_cancel(url: str, direct: bool, done: threading.Event, timeout: float) -> tuple[bytes, float]:
    """完整下载一条线路；另一条先完成时立即放弃这条。"""
    resp = _open_route(url, direct, timeout)
    started = time.monotonic()
    chunks: list[bytes] = []
    try:
        while True:
            if done.is_set():
                raise RuntimeError("另一条线路已先完成")
            chunk = resp.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
    return b"".join(chunks), time.monotonic() - started


def _race_routes(url: str, host: str, timeout: int) -> bytes:
    """两条线路同时下载，取先完成的那条，并记住这个主机的选择。"""
    done = threading.Event()
    results: dict[bool, tuple[bytes, float]] = {}
    errors: dict[bool, Exception] = {}

    def worker(direct: bool) -> None:
        try:
            data, elapsed = _download_with_cancel(url, direct, done, timeout)
        except Exception as exc:  # noqa: BLE001
            errors[direct] = exc
            return
        results[direct] = (data, elapsed)
        done.set()

    threads = [threading.Thread(target=worker, args=(d,), daemon=True) for d in (True, False)]
    for t in threads:
        t.start()
    # 谁先完成就立刻返回，不等另一条（慢的那条会在下一次读块时自行退出）。
    deadline = time.monotonic() + timeout + 30
    while not results and time.monotonic() < deadline:
        if all(not t.is_alive() for t in threads):
            break
        time.sleep(0.1)

    if not results:
        detail = "；".join(f"{'直连' if d else '代理'}：{e}" for d, e in errors.items()) or "两条线路都没有返回数据"
        raise RuntimeError(f"下载失败：{url}（{detail}）")

    direct, (data, elapsed) = min(results.items(), key=lambda kv: kv[1][1])
    info(
        f"线路竞速 {host}：采用{'直连' if direct else '代理'}（{len(data) / 1e6:.1f} MB，"
        f"用时 {elapsed:.1f}s）；直连{'完成' if True in results else '失败'}，"
        f"代理{'完成' if False in results else '失败'}"
    )
    _ROUTE_CACHE[host] = direct
    return data


def fetch(url: str, timeout: int = _ROUTE_TIMEOUT) -> bytes:
    """GET a URL, automatically choosing the faster route (direct or env proxy).

    小请求（API、HTML）和下载（codeload 源码包）在不同网络下快慢可能相反，
    所以第一次访问某个主机时让两条线路同时完整下载、取先完成的那条，
    并记住结果；同一主机的后续请求直接走记住的线路，失败再回退到另一条，
    这样只有代理才能上网的环境也能用。
    """
    host = urllib.parse.urlparse(url).hostname or ""
    prefer_direct = _ROUTE_CACHE.get(host)
    if prefer_direct is None:
        return _race_routes(url, host, timeout)

    last_exc: Exception | None = None
    for direct in (prefer_direct, not prefer_direct):
        for attempt in range(3):
            started = time.monotonic()
            try:
                data, elapsed = _download_with_cancel(url, direct, threading.Event(), timeout)
                info(
                    f"下载 {len(data) / 1e6:.1f} MB，线路：{'直连' if direct else '代理'}，"
                    f"用时 {elapsed:.1f}s"
                )
                return data
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                time.sleep(1.0 + attempt)
    raise RuntimeError(f"下载失败：{url}（{last_exc}）")


def archive_url(owner: str, repo_name: str, tag: str, kind: str, bust: str = "") -> str:
    path = f"/{owner}/{repo_name}/{kind}/refs/tags/{tag}"
    url = f"https://codeload.github.com{path}"
    return f"{url}?cb={bust}" if bust else url


def members_from_zip(blob: bytes) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        for name in zf.namelist():
            if name.endswith("/"):
                continue
            parts = name.split("/", 1)
            if len(parts) == 2:
                out[parts[1]] = zf.read(name)
    return out


def members_from_tar(blob: bytes) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        for item in tf:
            if not item.isfile():
                continue
            parts = item.name.split("/", 1)
            if len(parts) != 2:
                continue
            fh = tf.extractfile(item)
            if fh is not None:
                out[parts[1]] = fh.read()
    return out


def verify_members(repo: Path, commit: str, members: dict[str, bytes], label: str) -> list[str]:
    problems: list[str] = []
    for path in SENTINELS:
        expected = git_blob(repo, commit, path)
        if expected is None:
            continue  # file absent at that commit
        actual = members.get(path)
        if actual is None:
            problems.append(f"{label}: 缺少 {path}")
            continue
        if actual == expected:
            continue
        # Tolerate CRLF noise only; anything else is a real content drift.
        if actual.replace(b"\r\n", b"\n") == expected.replace(b"\r\n", b"\n"):
            info(f"{label}: {path} 仅换行符差异（内容一致）")
            continue
        exp_sha = subprocess.run(
            ["git", "hash-object", f"--stdin"], cwd=str(repo), input=expected,
            capture_output=True, text=True,
        ).stdout.strip()
        act_sha = subprocess.run(
            ["git", "hash-object", f"--stdin"], cwd=str(repo), input=actual,
            capture_output=True, text=True,
        ).stdout.strip()
        problems.append(f"{label}: {path} 内容不一致（提交 {exp_sha[:12]} / 压缩包 {act_sha[:12]}）")
    return problems


def check_archives(repo: Path, owner: str, repo_name: str, tag: str, commit: str, attempts: int = 3) -> bool:
    all_ok = True
    for kind, loader in (("zip", members_from_zip), ("tar.gz", members_from_tar)):
        problems: list[str] = []
        for attempt in range(attempts):
            bust = f"{int(time.time())}{random.randint(0, 999)}"
            try:
                blob = fetch(archive_url(owner, repo_name, tag, kind, bust))
            except Exception as exc:  # noqa: BLE001
                problems = [f"{kind}: 下载失败 {exc}"]
                continue
            members = loader(blob)
            problems = verify_members(repo, commit, members, kind)
            if not problems:
                info(f"{kind}: {len(blob) / 1e6:.1f} MB，{len(members)} 个文件，校验通过")
                break
            if attempt + 1 < attempts:
                info(f"{kind}: 第 {attempt + 1} 次校验未通过，换缓存键重试 …")
                time.sleep(1.5)
        if problems:
            all_ok = False
            for line in problems:
                fail(line)
    return all_ok


def install_hook(repo: Path) -> None:
    hooks = Path(run_git(["rev-parse", "--git-path", "hooks"], repo).strip())
    hooks = hooks if hooks.is_absolute() else repo / hooks
    hook = hooks / "pre-push"
    body = f"""#!/bin/sh
{HOOK_MARKER}
# A release's source archives are generated from the tag, not from main.
# Pushing a tag that lags behind HEAD silently ships old code, so warn first.
status=0
head=$(git rev-parse HEAD 2>/dev/null) || exit 0
while read local_ref local_sha remote_ref remote_sha; do
  case "$remote_ref" in
    refs/tags/*)
      tag=${{remote_ref#refs/tags/}}
      if [ "$local_sha" != "$head" ]; then
        echo "" >&2
        echo "  [!] 标签 $tag 指向 $local_sha，而不是 HEAD $head" >&2
        echo "      Release 的源码包按 tag 的提交生成，这样会发布旧代码。" >&2
        echo "      同步：python scripts/tag_source_sync.py --fix" >&2
        if [ "${{REELPORTER_STRICT_TAG:-0}}" = "1" ]; then
          echo "      已启用严格模式（REELPORTER_STRICT_TAG=1），本次推送被阻止。" >&2
          status=1
        else
          echo "      当前仅提示；设 REELPORTER_STRICT_TAG=1 可改为阻止推送。" >&2
        fi
      fi
      ;;
  esac
done
exit $status
"""
    hook.write_text(body, encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    ok(f"已安装 pre-push 钩子：{hook}")


def main() -> int:
    parser = argparse.ArgumentParser(description="同步 / 校验 Release tag 的 GitHub 源码包")
    parser.add_argument("--tag", default="v1.0.0", help="发布标签，默认 v1.0.0")
    parser.add_argument("--commit", default="HEAD", help="标签应指向的提交，默认 HEAD")
    parser.add_argument("--fix", action="store_true", help="标签指向不对时自动改名并强推")
    parser.add_argument("--install-hook", action="store_true", help="安装 pre-push 守卫钩子")
    parser.add_argument("--skip-archives", action="store_true", help="只比对 tag，不下载压缩包")
    parser.add_argument("--retries", type=int, default=3, help="压缩包校验重试次数，默认 3")
    args = parser.parse_args()

    repo = repo_root()
    if args.install_hook:
        install_hook(repo)
        return 0

    owner, repo_name = remote_slug(repo)
    commit = resolve_commit(repo, args.commit)
    print(f"仓库 {owner}/{repo_name} · 标签 {args.tag} · 目标提交 {commit[:12]}")
    info(f"目标提交：{run_git(['log', '-1', '--format=%ci %s', commit], repo).strip()}")

    plain, peeled = remote_tag_shas(repo, args.tag)
    remote_commit = peeled or plain
    local_commit = local_tag_commit(repo, args.tag)

    if not remote_commit:
        warn(f"远端还没有标签 {args.tag}")
    elif remote_commit != commit:
        fail(f"远端标签指向 {remote_commit[:12]}，应是 {commit[:12]}")
        info("这正是源码包停留在旧提交的原因（GitHub 按 tag 生成源码包）。")
    else:
        ok(f"远端标签已指向 {commit[:12]}")
    if local_commit and local_commit != commit:
        warn(f"本地标签指向 {local_commit[:12]}，与目标不一致")

    needs_fix = remote_commit != commit or local_commit != commit
    if needs_fix:
        if not args.fix:
            info("加上 --fix 可把标签改到目标提交并强推。")
            return 1
        run_git(["tag", "-f", args.tag, commit], repo, check=False)
        info(f"已把本地 {args.tag} 指向 {commit[:12]}")
        proc = subprocess.run(
            ["git", "push", "--force", "origin", f"refs/tags/{args.tag}"],
            cwd=str(repo), capture_output=True, text=True,
        )
        if proc.returncode != 0:
            fail(f"强推标签失败：{(proc.stderr or proc.stdout).strip()}")
            return 2
        ok("已推送标签")
        time.sleep(2)
        plain, peeled = remote_tag_shas(repo, args.tag)
        if (peeled or plain) != commit:
            fail("推送后远端标签仍不匹配，请检查分支保护或权限")
            return 1
        ok("远端标签已确认更新")
        info("GitHub 会自动按新 tag 重新生成源码包，下面直接校验内容。")

    if args.skip_archives:
        return 0

    info("下载并校验 GitHub 现生成的源码包（缓存未命中时可能需要重试）…")
    return 0 if check_archives(repo, owner, repo_name, args.tag, commit, args.retries) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:  # noqa: BLE001
        fail(str(exc))
        sys.exit(2)
