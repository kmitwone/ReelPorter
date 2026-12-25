"""Background job manager for batch downloads and collection merges."""
from __future__ import annotations

import json
import logging
import pickle
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from . import config, db, engine, merger

logger = logging.getLogger("reelporter.jobs")


class _DbCancelFlag:
    def __init__(self, job_id: str):
        self.job_id = job_id

    def is_set(self) -> bool:
        return db.is_cancel_requested(self.job_id)


class _Cancellation:
    """取消信号：后台每 0.5 秒查一次数据库，下载线程只读内存标志。

    下载线程要按 chunk 判断是否取消（16MB 分片有几十上百次），直接查库一次约 6ms，
    叠加到下载主循环里等于凭空多出几秒；并发时这些读还会和写抢同一把锁。
    """

    def __init__(self, job_id: str, interval: float = 0.5):
        self._job_id = job_id
        self._event = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, name="reelporter-cancel", daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        while not self._stop.wait(0.5):
            try:
                if db.is_cancel_requested(self._job_id):
                    self._event.set()
                    return
            except Exception:  # pragma: no cover - 查库失败不该阻断下载
                logger.debug("检查取消状态失败", exc_info=True)

    def is_set(self) -> bool:
        return self._event.is_set()

    def set(self) -> None:
        self._event.set()

    def close(self) -> None:
        self._stop.set()


class _ProgressSink:
    """把高频进度回调留在内存里，每 0.4 秒合并写一次库。

    实测单条 update_job 约 100ms（新建连接 + commit + 抢写锁），
    三路并发每 0.3 秒写一次，下载线程会成片堵在锁上，总耗时翻了约 6 倍。
    """

    def __init__(
        self,
        job_id: str,
        total: int,
        *,
        progress_base: float,
        progress_span: float,
        stage_prefix: str,
        interval: float = 0.4,
    ):
        self._job_id = job_id
        self._total = max(1, int(total))
        self._base = progress_base
        self._span = progress_span
        self._prefix = stage_prefix
        self._lock = threading.Lock()
        self._items: dict[str, tuple[float, str]] = {}
        self._note = ""
        self._dirty = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="reelporter-progress", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(0.4):
            try:
                self.flush()
            except Exception:  # pragma: no cover - 落盘失败不该杀掉任务
                logger.debug("进度落盘失败", exc_info=True)

    def push(self, item_id: str, value: float, text: str, title: str) -> None:
        with self._lock:
            self._items[item_id] = (min(max(value, 0.0), 0.999), text)
            self._note = f"{title} · {text}"
            self._dirty = True

    def note(self, text: str, title: str) -> None:
        with self._lock:
            self._note = f"{title} · {text}"
            self._dirty = True

    def flush(self) -> None:
        with self._lock:
            if not self._dirty:
                return
            self._dirty = False
            entries = [(iid, v, t) for iid, (v, t) in self._items.items()]
            note = self._note
        aggregate = sum(v for _, v, _ in entries)
        finished = sum(1 for _, v, _ in entries if v >= 0.999)
        fields: dict[str, Any] = {
            "progress": min(self._base + self._span, self._base + (aggregate / self._total) * self._span),
            "stage": f"{self._prefix} {finished}/{self._total}",
        }
        if note:
            fields["message"] = note
        db.flush_progress(self._job_id, fields, entries)

    def close(self) -> None:
        # 只停线程，不再补写进度：收尾时调用方会写最终状态，
        # 这里再 flush 一次反而会把 progress 从 1.0 覆盖回 0.999。
        self._stop.set()
        self._thread.join(timeout=1)


_VIDEO_EXTS = frozenset(
    ("mp4", "mkv", "webm", "flv", "mov", "m4v", "avi", "ts", "mp3", "m4a")
)


def _safe_filename(title: str, fallback: str = "合集") -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(title or ""))
    name = re.sub(r"\s+", " ", name).strip(" .")
    name = name[:100].strip(" .")
    # 平台标题偶尔自带 ".mp4" 后缀，生成文件夹名 / 合并成片名时还会再补一次
    # 扩展名，不在这里剥掉就会出现 "EP13.mp4.mp4"。
    for _ in range(2):
        stem, dot, ext = name.rpartition(".")
        if dot and ext.lower() in _VIDEO_EXTS and stem.strip(" ."):
            name = stem.strip(" .")
        else:
            break
    return name or fallback


_DIR_LOCK = threading.Lock()


def _allocate_dir_name(title: str) -> str:
    """给任务分配一个按剧名命名的下载文件夹，重名时追加 (2)、(3)…

    文件夹名只用于人工查找，唯一性靠这里在下载根目录下查重保证；并发提交时用锁串行。
    """
    base = _safe_filename(title, "下载任务")
    if len(base) > 90:
        # 超长剧名优先按词边界截断，避免把最后一个单词切成半截。
        cut = base[:90]
        space = cut.rfind(" ")
        base = (cut[:space] if space > 40 else cut).strip(" .")
    base = base.strip(" .") or "下载任务"
    with _DIR_LOCK:
        root = config.DOWNLOAD_DIR
        used: set[str] = set()
        if root.exists():
            used = {p.name for p in root.iterdir() if p.is_dir()}
        name = base
        counter = 2
        while name in used:
            name = f"{base} ({counter})"
            counter += 1
    return name


def _job_dir(job: dict[str, Any]) -> Path:
    """任务目录。新任务用剧名，老任务（dir_name 为空）继续用 job_id。"""
    name = str(job.get("dir_name") or "").strip() or str(job.get("id") or "")
    return config.DOWNLOAD_DIR / name


class JobManager:
    def __init__(self) -> None:
        # 线程池按上限开线程，真正的并发度由下面的信号量许可数决定；
        # 改设置时只动许可数，既不用重建线程池，也不会打断正在跑的任务。
        self._download_executor = ThreadPoolExecutor(
            max_workers=config.DOWNLOAD_POOL_SIZE, thread_name_prefix="reelporter-download"
        )
        self._merge_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="reelporter-merge")
        self._submit_lock = threading.Lock()
        self._enqueued: set[str] = set()
        self._started = False
        # 下载并发闸门（计数信号量）：_dl_active 是当前占用数，_dl_target 是许可数。
        # 全项目只有 set_download_workers() 会改 _dl_target。
        self._dl_cv = threading.Condition()
        self._dl_active = 0
        self._dl_target = config.clamp_download_workers(
            db.get_setting("download_workers", str(config.DOWNLOAD_WORKERS_DEFAULT))
        )
        # 单任务内部并发（同时下几集）：与上面的任务级并发互不影响。
        self._item_workers = config.clamp_item_workers(
            db.get_setting("item_workers", str(config.DOWN_ITEM_WORKERS_DEFAULT))
        )
        # 单文件分片连接数（把一集切成几段并行下）。
        self._range_connections = config.clamp_range_connections(
            db.get_setting("range_connections", str(config.RANGE_CONNECTIONS_DEFAULT))
        )

    # ---- 单任务内并发 ----
    def item_workers(self) -> int:
        """当前生效的单任务并发分集数。"""
        return self._item_workers

    def set_item_workers(self, value: Any) -> int:
        """调整单任务内并发分集数，返回收敛后的值。只影响之后启动的任务。"""
        self._item_workers = config.clamp_item_workers(value, self._item_workers)
        return self._item_workers

    def range_connections(self) -> int:
        """当前生效的单文件分片连接数。"""
        return self._range_connections

    def set_range_connections(self, value: Any) -> int:
        self._range_connections = config.clamp_range_connections(value, self._range_connections)
        return self._range_connections

    # ---- 下载并发闸门 ----
    def download_workers(self) -> int:
        """当前生效的下载并发许可数。"""
        with self._dl_cv:
            return self._dl_target

    def active_downloads(self) -> int:
        """当前正在占位下载的任务数。"""
        with self._dl_cv:
            return self._dl_active

    def set_download_workers(self, value: Any) -> int:
        """调整下载并发许可数，返回收敛后的值。运行中的任务不会被中断。"""
        n = config.clamp_download_workers(value, self.download_workers())
        with self._dl_cv:
            self._dl_target = n
            # 调大时立刻唤醒排队的任务；调小时它们醒来会重新判断，等占位自然降下来。
            self._dl_cv.notify_all()
        return n

    def _acquire_download_slot(self, job_id: str) -> bool:
        """占一个下载位；占不到就在条件变量上等，等待期间被取消则返回 False。"""
        with self._dl_cv:
            while self._dl_active >= self._dl_target:
                if db.is_cancel_requested(job_id):
                    return False
                self._dl_cv.wait(0.4)
            self._dl_active += 1
            return True

    def _release_download_slot(self) -> None:
        with self._dl_cv:
            self._dl_active = max(0, self._dl_active - 1)
            self._dl_cv.notify_all()

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        pending = db.recover_interrupted_jobs()
        for job_id in pending:
            self._enqueue(job_id)

    def submit(self, raw_items: list[dict[str, Any]], mode: str, raw_options: dict[str, Any], title: str = "") -> dict[str, Any]:
        if mode not in ("download", "merge"):
            raise engine.EngineError("任务类型不合法。", 400, "bad_request")
        if not isinstance(raw_items, list) or not raw_items:
            raise engine.EngineError("请先选择至少一个视频。", 400, "bad_request")
        if len(raw_items) > config.MAX_ITEMS_PER_JOB:
            raise engine.EngineError(f"单个任务最多支持 {config.MAX_ITEMS_PER_JOB} 项。", 400, "bad_request")
        if mode == "merge" and len(raw_items) < 2:
            raise engine.EngineError("合并下载至少需要选择 2 个视频。", 400, "bad_request")
        options = engine.EngineOptions.from_raw(raw_options)
        seen: set[str] = set()
        items: list[dict[str, Any]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                raise engine.EngineError("视频条目格式不合法。", 400, "bad_request")
            token = str(raw.get("token") or "")
            if not token or token in seen:
                continue
            info = engine._cache_get(token)
            if info is None and not str(raw.get("page_url") or "").startswith(("http://", "https://")):
                raise engine.EngineError("部分视频的解析结果已过期，请重新解析链接。", 409, "parse_expired")
            seen.add(token)
            item = {
                "id": uuid.uuid4().hex,
                "token": token,
                "title": engine._safe_text(raw.get("title") or getattr(info, "title", "") or "视频", "视频"),
                "source": engine._safe_text(raw.get("source") or getattr(info, "source", ""), ""),
                "page_url": str(raw.get("page_url") or ""),
                "duration": raw.get("duration"),
                "cover": raw.get("cover"),
                # 红果等平台下载时需要分集媒体 id 和剧集号，光有 page_url 会令下载阶段重新猜；
                # 这里原样落库，避免任务创建后丢失分集信息。
                "vid": str(raw.get("vid") or ""),
                "series_id": str(raw.get("series_id") or ""),
                "episode": raw.get("episode"),
                "lazy": 1 if (info is None or bool(raw.get("lazy"))) else 0,
                "info_blob": pickle.dumps(info, protocol=5) if info is not None else None,
            }
            items.append(item)
        if not items:
            raise engine.EngineError("请先选择至少一个视频。", 400, "bad_request")
        if mode == "merge" and len(items) < 2:
            raise engine.EngineError("合并下载至少需要选择 2 个不同的视频。", 400, "bad_request")

        job_id = uuid.uuid4().hex[:12]
        job_title = _safe_filename(title, "合并下载" if mode == "merge" else "批量下载")[:80]
        if not str(title or "").strip():
            if mode == "merge":
                job_title = f"合并 · {items[0]['title']}"[:80]
            else:
                job_title = f"批量下载 · {len(items)} 项"
        stored_options = {
            "source": options.source,
            "cookies": options.cookies,
            "cookies_tiktok": options.tiktok_cookies,
            "cookies_hongguo": options.hongguo_cookies,
            "proxy": options.proxy,
            "common_only": options.common_only,
        }
        dir_name = _allocate_dir_name(job_title)
        db.create_job(job_id, mode, job_title, stored_options, items, dir_name)
        self._enqueue(job_id)
        job = db.get_job(job_id)
        assert job is not None
        return job

    def _enqueue(self, job_id: str) -> None:
        with self._submit_lock:
            if job_id in self._enqueued:
                return
            job = db.get_job(job_id)
            if not job or job["status"] not in ("queued",):
                return
            self._enqueued.add(job_id)
        if job["type"] == "merge":
            self._merge_executor.submit(self._run_guarded, job_id)
        else:
            self._download_executor.submit(self._run_guarded, job_id)

    def cancel(self, job_id: str) -> dict[str, Any]:
        job = db.get_job(job_id)
        if not job:
            raise engine.EngineError("任务不存在。", 404, "not_found")
        if job["status"] in ("completed", "partial", "failed", "cancelled"):
            return job
        if job["status"] == "queued":
            db.set_cancel_requested(job_id)
            db.update_job(
                job_id,
                status="cancelled",
                stage="已取消",
                message="任务已取消",
                finished_at=time.time(),
            )
            for item in job.get("items") or []:
                if item["status"] == "queued":
                    db.update_item(item["id"], status="cancelled", message="任务已取消")
        else:
            db.set_cancel_requested(job_id)
            db.update_job(job_id, status="cancelling", stage="正在取消", message="当前文件完成后停止")
        refreshed = db.get_job(job_id)
        assert refreshed is not None
        return refreshed

    def _run_guarded(self, job_id: str) -> None:
        acquired = False
        try:
            job = db.get_job(job_id)
            # 合并任务走自己的单线程池，不占下载并发位。
            if job and job["type"] != "merge":
                acquired = self._acquire_download_slot(job_id)
                if not acquired:
                    return
            self._run_job(job_id)
        except Exception as exc:  # pragma: no cover - defensive last resort
            logger.exception("Job %s crashed", job_id)
            db.update_job(
                job_id,
                status="failed",
                stage="任务异常",
                message="任务执行时发生内部错误",
                error=str(exc)[:500],
                finished_at=time.time(),
            )
        finally:
            if acquired:
                self._release_download_slot()
            with self._submit_lock:
                self._enqueued.discard(job_id)

    def _run_job(self, job_id: str) -> None:
        job = db.get_job(job_id)
        if not job or job["status"] != "queued":
            return
        items = db.get_job_items_with_blob(job_id)
        raw_options = json.loads(db.get_job_options_json(job_id) or "{}")
        try:
            options = engine.EngineOptions.from_raw(raw_options)
        except engine.EngineError as exc:
            db.update_job(job_id, status="failed", stage="配置错误", error=exc.message, finished_at=time.time())
            return
        db.update_job(
            job_id,
            status="running",
            started_at=time.time(),
            stage="准备任务",
            message="正在初始化下载器",
            progress=1,
        )
        resolver = engine.LazyResolver(options)
        try:
            if job["type"] == "merge":
                self._run_merge(job, items, options, resolver)
            else:
                self._run_download(job, items, options, resolver)
        except Exception as exc:
            logger.exception("Job %s failed unexpectedly", job_id)
            detail = re.sub(r"\s+", " ", str(exc))[:600]
            db.update_job(
                job_id,
                status="failed",
                stage="任务异常",
                message="任务执行时发生内部错误，已下载内容已保留",
                error=f"内部错误：{detail}",
                finished_at=time.time(),
            )
        finally:
            resolver.close()

    def _finish_item_failure(self, item_id: str, exc: Exception) -> str:
        message = getattr(exc, "message", None) or str(exc) or "未知错误"
        message = re.sub(r"\s+", " ", message)[:500]
        db.update_item(item_id, status="failed", message=message, error=message)
        return message

    def _register_file(
        self,
        job_id: str,
        path: Path,
        *,
        kind: str,
        title: str,
        item_id: str | None = None,
        name: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        meta = meta or engine.probe_media(path)
        file_id = uuid.uuid4().hex[:14]
        mime = "video/mp4" if path.suffix.lower() == ".mp4" else "application/octet-stream"
        db.add_file(
            file_id,
            job_id,
            kind=kind,
            name=name or path.name,
            path=str(path.resolve()),
            size=path.stat().st_size,
            duration=meta.get("duration"),
            width=meta.get("width"),
            height=meta.get("height"),
            mime=mime,
            title=title,
        )
        if item_id:
            db.update_item(item_id, file_id=file_id)
        record = db.get_file(file_id)
        assert record is not None
        return record

    def _fetch_episodes(
        self,
        job_id: str,
        items: list[dict[str, Any]],
        work_dir: Path,
        options: engine.EngineOptions,
        resolver: engine.LazyResolver,
        *,
        progress_base: float,
        progress_span: float,
        stage_prefix: str,
        done_label: str,
        index_base: int = 1,
        register: bool = True,
    ) -> tuple[dict[int, Path], list[str], list[str], bool]:
        """并发下载一组分集。

        并发度取「单任务并发数」设置（任务级并发只决定同时跑几个任务，管不到这里）。
        进度按「所有分集的进度之和 / 总数」聚合，所以并发下总进度仍然单调增长。
        返回 (按序号排列的产物路径, 文件 id 列表, 错误信息列表, 是否被取消)。
        """
        total = len(items)
        if total == 0:
            return {}, [], [], False
        workers = max(1, min(int(options.item_workers or self.item_workers()), total))
        paths: dict[int, Path] = {}
        file_ids: list[str] = []
        errors: list[str] = []
        state = threading.Lock()
        cancelled = _Cancellation(job_id)
        sink = _ProgressSink(
            job_id,
            total,
            progress_base=progress_base,
            progress_span=progress_span,
            stage_prefix=stage_prefix,
        )

        def report(value: float, text: str, item: dict[str, Any]) -> None:
            # 只更新内存；落库交给 _ProgressSink 的后台线程每 0.4 秒合并写一次。
            if value < 0:
                sink.note(text, item["title"])
                return
            sink.push(item["id"], value, text, item["title"])

        def worker(index: int, item: dict[str, Any]) -> None:
            if cancelled.is_set():
                db.update_item(item["id"], status="cancelled", message="任务已取消")
                return
            preparing = "正在获取播放地址" if item.get("source") in ("TikTokShortDramaClient", "TikTokVideoClient") else "准备下载"
            db.update_item(item["id"], status="running", progress=0, message=preparing, error="")
            try:
                if item.get("info_blob"):
                    info = pickle.loads(item["info_blob"])
                else:
                    info = resolver.resolve(item, work_dir)
                output = engine.download_one(
                    info,
                    item,
                    index + index_base,
                    work_dir,
                    options,
                    lambda value, text, _item=item: report(value, text, _item),
                    cancelled.is_set,
                )
                size_mb = output.stat().st_size / 1048576
                if register:
                    record = self._register_file(job_id, output, kind="video", title=item["title"], item_id=item["id"])
                    with state:
                        file_ids.append(record["id"])
                with state:
                    paths[index] = output
                db.update_item(item["id"], status="completed", progress=1, message=f"{done_label} · {size_mb:.1f} MB", error="")
            except Exception as exc:
                if getattr(exc, "code", "") == "item_cancelled" or cancelled.is_set():
                    cancelled.set()
                    db.update_item(item["id"], status="cancelled", message="任务已取消")
                    return
                logger.exception("Download item failed: %s", item["title"])
                message = self._finish_item_failure(item["id"], exc)
                with state:
                    errors.append(message)

        # 所有分集一次性投递到线程池，由 workers 决定真正同时跑几个。
        # 取消时未开始的条目会在线程池里立即返回，不会继续消耗下载连接。
        try:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reelporter-item") as pool:
                futures = [pool.submit(worker, index, item) for index, item in enumerate(items)]
                for future in as_completed(futures):
                    future.result()

            done = len(paths)
            db.update_job(
                job_id,
                done_items=done,
                progress=min(progress_base + progress_span, progress_base + (done / total) * progress_span),
            )
        finally:
            sink.close()
            cancelled.close()
        return paths, file_ids, errors, cancelled.is_set()

    def _run_download(self, job: dict[str, Any], items: list[dict[str, Any]], options: engine.EngineOptions, resolver: engine.LazyResolver) -> None:
        job_id = job["id"]
        job_dir = _job_dir(job)
        job_dir.mkdir(parents=True, exist_ok=True)
        total = len(items)
        paths, file_ids, errors, cancelled = self._fetch_episodes(
            job_id,
            items,
            job_dir,
            options,
            resolver,
            progress_base=2.0,
            progress_span=94.0,
            stage_prefix="正在下载",
            done_label="已完成",
            index_base=1,
            register=True,
        )
        done = len(paths)

        if db.is_cancel_requested(job_id) or cancelled:
            db.update_job(
                job_id,
                status="cancelled",
                stage="已取消",
                message=f"任务已取消，保留已完成的 {done} 个文件",
                progress=round(done / total * 100, 1),
                done_items=done,
                finished_at=time.time(),
                output_file_id=file_ids[0] if len(file_ids) == 1 else None,
            )
            return
        if done == total:
            db.update_job(
                job_id,
                status="completed",
                stage="全部完成",
                message=f"{done} 个文件已保存，可单独下载或打包下载",
                progress=100,
                done_items=done,
                finished_at=time.time(),
                output_file_id=file_ids[0] if len(file_ids) == 1 else None,
                error="",
            )
        elif done > 0:
            db.update_job(
                job_id,
                status="partial",
                stage="部分完成",
                message=f"{done}/{total} 项成功，{total - done} 项失败",
                progress=100,
                done_items=done,
                finished_at=time.time(),
                output_file_id=file_ids[0] if len(file_ids) == 1 else None,
                error=errors[0] if errors else "部分条目下载失败",
            )
        else:
            db.update_job(
                job_id,
                status="failed",
                stage="下载失败",
                message="所有条目均未下载成功",
                progress=0,
                done_items=0,
                finished_at=time.time(),
                error="；".join(dict.fromkeys(errors))[:800] or "未知错误",
            )

    def _register_existing_parts(self, job_id: str, parts_dir: Path, registered: dict[Path, str], items_by_index: dict[int, dict[str, Any]]) -> None:
        if not parts_dir.exists():
            return
        for path in sorted(parts_dir.glob("*")):
            if not path.is_file() or path.stat().st_size <= 0 or ".audio." in path.name or path.suffix.lower() in (".part", ".tmp", ".txt"):
                continue
            resolved = path.resolve()
            if resolved in registered:
                continue
            prefix = path.name[:2]
            item = items_by_index.get(int(prefix) - 1) if prefix.isdigit() else None
            record = self._register_file(
                job_id,
                path,
                kind="video",
                title=item["title"] if item else path.stem,
                item_id=item["id"] if item else None,
            )
            registered[resolved] = record["id"]

    def _run_merge(self, job: dict[str, Any], items: list[dict[str, Any]], options: engine.EngineOptions, resolver: engine.LazyResolver) -> None:
        job_id = job["id"]
        job_dir = _job_dir(job)
        parts_dir = job_dir / "parts"
        output_dir = job_dir / "output"
        parts_dir.mkdir(parents=True, exist_ok=True)
        output_dir.mkdir(parents=True, exist_ok=True)
        total = len(items)
        parts: list[Path] = []
        done = 0
        errors: list[str] = []
        registered: dict[Path, str] = {}
        items_by_index = {i: item for i, item in enumerate(items)}

        def register_parts() -> None:
            nonlocal done
            self._register_existing_parts(job_id, parts_dir, registered, items_by_index)
            done = len(registered)

        parts_by_index, _, errors, cancelled = self._fetch_episodes(
            job_id,
            items,
            parts_dir,
            options,
            resolver,
            progress_base=2.0,
            progress_span=58.0,
            stage_prefix="下载分集",
            done_label="分集就绪",
            index_base=1,
            register=False,
        )
        # 合并必须按分集顺序拼接，所以这里按序号还原，而不是按完成先后。
        parts = [parts_by_index[i] for i in sorted(parts_by_index)]
        done = len(parts)

        if cancelled or db.is_cancel_requested(job_id):
            register_parts()
            db.update_job(
                job_id,
                status="cancelled",
                stage="已取消",
                message=f"合并已取消，已下载的 {done} 个分集已保留，可在素材库单独下载",
                progress=round(2 + done / total * 58, 1),
                done_items=done,
                finished_at=time.time(),
            )
            return

        if len(parts) < 2:
            register_parts()
            reason = f"仅成功下载 {len(parts)}/{total} 集，至少需要 2 集才能合并。"
            if errors:
                reason += f" {errors[0]}"
            db.update_job(
                job_id,
                status="failed",
                stage="合并失败",
                message="没有足够的完整分集可用于合并，已下载内容已保留",
                progress=round(2 + done / total * 58, 1),
                done_items=done,
                finished_at=time.time(),
                error=reason[:800],
            )
            return

        final_name = _safe_filename(job.get("title") or "合集", "合集") + ".mp4"
        final_path = output_dir / final_name
        db.update_job(
            job_id,
            stage="正在合并",
            message=f"{len(parts)} 集已就绪，正在生成 {final_name}",
            progress=62,
        )

        def on_merge_progress(value: float, text: str):
            db.update_job(
                job_id,
                progress=62 + min(max(value, 0.0), 1.0) * 37,
                stage=text or "正在合并",
                message=f"{len(parts)} 集 · {final_name}",
            )

        try:
            merge_meta = merger.merge_videos(
                parts,
                final_path,
                job_dir / "merge_work",
                progress_cb=on_merge_progress,
                cancel_event=_DbCancelFlag(job_id),
            )
            meta = engine.probe_media(final_path)
            meta.update({k: v for k, v in merge_meta.items() if k != "mode" and v is not None})
            record = self._register_file(
                job_id,
                final_path,
                kind="merged",
                title=job.get("title") or final_name,
                name=final_name,
                meta=meta,
            )
            shutil.rmtree(parts_dir, ignore_errors=True)
            shutil.rmtree(job_dir / "merge_work", ignore_errors=True)
            omitted = total - len(parts)
            if omitted:
                status = "partial"
                stage = "合并完成（部分分集失败）"
                message = f"已合并 {len(parts)}/{total} 集为 1 个视频，{omitted} 集下载失败"
                error = "；".join(dict.fromkeys(errors))[:800]
            else:
                status = "completed"
                stage = "合并完成"
                message = f"{len(parts)} 集已合并为 1 个视频，时长 {self._format_duration(meta.get('duration'))}"
                error = ""
            db.update_job(
                job_id,
                status=status,
                stage=stage,
                message=message,
                progress=100,
                done_items=done,
                output_file_id=record["id"],
                finished_at=time.time(),
                error=error,
            )
        except merger.MergeCancelled:
            register_parts()
            db.update_job(
                job_id,
                status="cancelled",
                stage="已取消",
                message=f"合并已取消，已下载的 {done} 个分集已保留",
                progress=62,
                done_items=done,
                finished_at=time.time(),
            )
        except Exception as exc:
            logger.exception("Merge failed for job %s", job_id)
            register_parts()
            detail = re.sub(r"\s+", " ", str(exc))[:600]
            db.update_job(
                job_id,
                status="failed",
                stage="合并失败",
                message="FFmpeg 合并未完成，已下载的分集已保留，可在素材库单独下载",
                progress=62,
                done_items=done,
                finished_at=time.time(),
                error=f"合并失败：{detail}",
            )

    @staticmethod
    def _format_duration(seconds: Any) -> str:
        try:
            total = int(float(seconds or 0))
        except (TypeError, ValueError):
            total = 0
        if total <= 0:
            return "未知"
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
