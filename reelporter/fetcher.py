"""Parallel range downloader.

videodl 自带的朴素下载器是一条 HTTP 连接顺序读 `iter_content`，实测单集只有 1 MB/s，
而同一条 CDN 地址用 curl 能跑到 10 MB/s —— 瓶颈在「一条连接」，不在带宽。

这个模块干的事就是把一个文件切成若干段，每段一条连接同时下，最后按顺序拼回去。
不依赖 aria2c / ffmpeg，纯 requests；支持进度回调、取消、断点续传式重试。
"""
from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable

import requests

from . import config

# 一次分片下载至少要这么多字节，否则段数会被文件名塞爆，收益也不大。
_MIN_PART_SIZE = 512 * 1024
_MAX_RETRIES = 3
_REPORT_INTERVAL = 0.12


class FetchCancelled(Exception):
    """用户取消下载。"""


class FetchError(Exception):
    """分片下载不可用，调用方应该回落到普通下载。"""


ProgressCb = Callable[[float, str], Any] | None
CancelCb = Callable[[], bool] | None


def _session(proxies: dict[str, str] | None) -> requests.Session:
    session = requests.Session()
    if proxies:
        session.proxies.update(proxies)
    return session


def _content_range_total(value: str) -> int:
    match = re.search(r"bytes\s+\d+-\d+/(\d+)", value or "")
    return int(match.group(1)) if match else 0


def _probe(session: requests.Session, url: str, headers: dict[str, str], timeout: tuple[float, float]) -> tuple[int, int]:
    """探测服务端是否支持分片。

    返回 (range_total, full_total)：range_total > 0 表示支持 Range 且总长已知；
    range_total == 0 表示只能整条流式下载，full_total 可能是 0（服务端不给长度）。
    """
    try:
        resp = session.get(url, headers={**headers, "Range": "bytes=0-1"}, stream=True, timeout=timeout)
    except requests.RequestException as exc:
        raise FetchError(f"探测下载地址失败：{exc}") from exc
    try:
        resp.raise_for_status()
        if resp.status_code != 206:
            total = int(resp.headers.get("Content-Length") or 0)
            return 0, total
        total = _content_range_total(resp.headers.get("Content-Range") or "")
        return total, total
    finally:
        resp.close()


class _Reporter:
    """把多个分片的字节进度合并成一个 0~1 的进度，并且限流通知。"""

    def __init__(self, total: int, progress_cb: ProgressCb, label: str):
        self.total = total
        self.progress_cb = progress_cb
        self.label = label
        self._lock = threading.Lock()
        self._got = 0
        self._last = 0.0
        self._ended = False

    def advance(self, size: int, *, force: bool = False) -> None:
        with self._lock:
            self._got += size
            now = time.monotonic()
            if not force and now - self._last < _REPORT_INTERVAL:
                return
            self._last = now
            got = self._got
        if self.progress_cb is None:
            return
        if self.total > 0:
            ratio = min(0.99, got / self.total)
            text = f"正在接收 {got / 1048576:.1f} / {self.total / 1048576:.1f} MB"
        else:
            ratio = 0.5
            text = f"正在接收 {got / 1048576:.1f} MB"
        self.progress_cb(ratio, text)

    def finish(self) -> None:
        if self.progress_cb is None:
            return
        self.progress_cb(0.99, f"已接收 {self._got / 1048576:.1f} MB")


def _download_part(
    url: str,
    start: int,
    end: int,
    part_path: Path,
    headers: dict[str, str],
    proxies: dict[str, str] | None,
    timeout: tuple[float, float],
    reporter: _Reporter,
    cancel_cb: CancelCb,
) -> None:
    """下载 [start, end] 这一段，失败时按已写字节续传，最多重试 _MAX_RETRIES 次。"""
    expected = end - start + 1
    written = part_path.stat().st_size if part_path.exists() else 0
    if written > expected:  # 上次写了残缺数据，重来
        part_path.unlink(missing_ok=True)
        written = 0
    attempt = 0
    while written < expected:
        if cancel_cb and cancel_cb():
            raise FetchCancelled
        attempt += 1
        if attempt > _MAX_RETRIES:
            raise FetchError(f"分片下载失败：{start + written}-{end} 段重试 {_MAX_RETRIES} 次仍未完成")
        session = _session(proxies)
        try:
            range_headers = {**headers, "Range": f"bytes={start + written}-{end}"}
            with session.get(url, headers=range_headers, stream=True, timeout=timeout) as resp:
                if resp.status_code not in (200, 206):
                    raise FetchError(f"分片请求返回 {resp.status_code}")
                mode = "ab" if written else "wb"
                with open(part_path, mode) as fp:
                    for chunk in resp.iter_content(config.RANGE_READ_SIZE):
                        if cancel_cb and cancel_cb():
                            raise FetchCancelled
                        if not chunk:
                            continue
                        if written + len(chunk) > expected:
                            chunk = chunk[: expected - written]
                        fp.write(chunk)
                        written += len(chunk)
                        reporter.advance(len(chunk))
                        if written >= expected:
                            break
        except FetchCancelled:
            raise
        except (requests.RequestException, OSError, FetchError):
            # 网络抖动很常见，这里不直接失败，交给上面的 attempt 计数决定
            if attempt > _MAX_RETRIES:
                raise
            time.sleep(min(1.2, 0.2 * attempt))
        finally:
            session.close()
    reporter.advance(0, force=True)


def _clean_stale_parts(dest: Path) -> None:
    """清掉上一次中断留下的分片，避免和这次下载的文件混在一起。

    用前缀逐条比对而不是 glob：片名里可能出现 `[` `*` 这类字符，走 glob 会匹配错。
    """
    prefix = dest.name + ".part"
    try:
        siblings = list(dest.parent.iterdir())
    except OSError:
        return
    for item in siblings:
        if not item.name.startswith(prefix):
            continue
        if not item.is_file():
            continue
        try:
            item.unlink(missing_ok=True)
        except OSError:
            pass


def _download_single(
    session: requests.Session,
    url: str,
    dest: Path,
    headers: dict[str, str],
    total: int,
    reporter: _Reporter,
    cancel_cb: CancelCb,
    timeout: tuple[float, float],
) -> None:
    """服务端不支持 Range 时的兜底：一条连接整条流式写盘。"""
    tmp = dest.with_name(dest.name + ".part")
    tmp.unlink(missing_ok=True)
    try:
        with session.get(url, headers=headers, stream=True, timeout=timeout) as resp:
            resp.raise_for_status()
            if not total:
                total = int(resp.headers.get("Content-Length") or 0)
                reporter.total = total
            with open(tmp, "wb") as fp:
                for chunk in resp.iter_content(config.RANGE_READ_SIZE):
                    if cancel_cb and cancel_cb():
                        raise FetchCancelled
                    if not chunk:
                        continue
                    fp.write(chunk)
                    reporter.advance(len(chunk))
        tmp.replace(dest)
    except FetchCancelled:
        tmp.unlink(missing_ok=True)
        raise
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def fetch_file(
    url: str,
    dest: Path,
    *,
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    proxies: dict[str, str] | None = None,
    connections: int | None = None,
    progress_cb: ProgressCb = None,
    cancel_cb: CancelCb = None,
    timeout: tuple[float, float] = (10.0, 90.0),
    label: str = "",
) -> Path:
    """把 url 下载到 dest。支持分片并发，失败抛 FetchError（调用方可回落到普通下载）。"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    merged_headers = {"Accept": "*/*", "Accept-Encoding": "identity"}
    merged_headers.update(headers or {})
    if cookies:
        # 有的 CDN 只认 Cookie 头，requests 的 cookies 参数在分片场景下不一定带上
        merged_headers.setdefault("Cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()))
    _clean_stale_parts(dest)
    parts: list[Path] = []
    session = _session(proxies)
    try:
        total, _ = _probe(session, url, merged_headers, timeout)
    except FetchError:
        session.close()
        raise

    reporter = _Reporter(total, progress_cb, label)
    try:
        wanted = config.clamp_range_connections(
            connections if connections is not None else config.RANGE_CONNECTIONS_DEFAULT
        )
        count = max(1, min(wanted, total // _MIN_PART_SIZE)) if total else 1
        if total <= 0 or count <= 1:
            _download_single(session, url, dest, merged_headers, total, reporter, cancel_cb, timeout)
            reporter.finish()
            return dest

        step = total // count
        ranges: list[tuple[int, int]] = []
        for index in range(count):
            start = index * step
            end = total - 1 if index == count - 1 else start + step - 1
            ranges.append((start, end))

        errors: list[BaseException] = []

        def worker(index: int, start: int, end: int) -> None:
            part_path = dest.with_name(f"{dest.name}.part{index}")
            parts.append(part_path)
            try:
                _download_part(url, start, end, part_path, merged_headers, proxies, timeout, reporter, cancel_cb)
            except BaseException as exc:  # noqa: BLE001 - 原样抛给主线程
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(i, s, e), name=f"reelporter-part-{i}", daemon=True)
            for i, (s, e) in enumerate(ranges)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            while thread.is_alive():
                thread.join(timeout=0.4)
                if cancel_cb and cancel_cb():
                    raise FetchCancelled

        if errors:
            raise errors[0]
        if cancel_cb and cancel_cb():
            raise FetchCancelled

        # 顺序拼接：分片是各自 Range 写的，只有按 index 拼接才能还原成原始字节序。
        tmp = dest.with_name(dest.name + ".part")
        with open(tmp, "wb") as out:
            for part_path in sorted(parts, key=lambda p: int(p.name.rsplit(".part", 1)[1])):
                with open(part_path, "rb") as fp:
                    while True:
                        chunk = fp.read(config.RANGE_CHUNK_DEFAULT)
                        if not chunk:
                            break
                        out.write(chunk)
        size = tmp.stat().st_size
        if total and size != total:
            tmp.unlink(missing_ok=True)
            raise FetchError(f"分片拼接后大小不一致：{size} != {total}")
        tmp.replace(dest)
        # 拼接成功必须把分片删干净：之前这里直接 return，.part0/.part1… 会一直躺在下载目录里。
        for part_path in parts:
            part_path.unlink(missing_ok=True)
        reporter.finish()
        return dest
    except FetchCancelled:
        for part_path in parts:
            part_path.unlink(missing_ok=True)
        dest.with_name(dest.name + ".part").unlink(missing_ok=True)
        raise
    except Exception:
        for part_path in parts:
            part_path.unlink(missing_ok=True)
        dest.with_name(dest.name + ".part").unlink(missing_ok=True)
        raise
    finally:
        session.close()
