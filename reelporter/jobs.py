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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import config, db, engine, merger

logger = logging.getLogger("reelporter.jobs")


class _DbCancelFlag:
    def __init__(self, job_id: str):
        self.job_id = job_id

    def is_set(self) -> bool:
        return db.is_cancel_requested(self.job_id)


def _safe_filename(title: str, fallback: str = "合集") -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(title or ""))
    name = re.sub(r"\s+", " ", name).strip(" .")
    name = name[:100].strip(" .")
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

    def _run_download(self, job: dict[str, Any], items: list[dict[str, Any]], options: engine.EngineOptions, resolver: engine.LazyResolver) -> None:
        job_id = job["id"]
        job_dir = _job_dir(job)
        job_dir.mkdir(parents=True, exist_ok=True)
        total = len(items)
        done = 0
        file_ids: list[str] = []
        errors: list[str] = []
        cancelled = False

        for idx, item in enumerate(items):
            if db.is_cancel_requested(job_id):
                cancelled = True
                db.update_item(item["id"], status="cancelled", message="任务已取消")
                continue
            preparing = "正在获取播放地址" if item.get("source") in ("TikTokShortDramaClient", "TikTokVideoClient") else "准备下载"
            db.update_item(item["id"], status="running", progress=0, message=preparing, error="")
            db.update_job(
                job_id,
                stage=f"正在下载 {idx + 1}/{total}",
                message=item["title"],
                progress=max(1.0, (idx / total) * 94 + 2),
            )

            def on_progress(value: float, text: str, *, _item=item, _idx=idx):
                db.update_item(_item["id"], progress=value, message=text)
                if value < 0:
                    db.update_job(job_id, message=f"{_item['title']} · {text}")
                else:
                    job_progress = ((_idx + min(max(value, 0.0), 0.99)) / total) * 94 + 2
                    db.update_job(job_id, progress=min(96.0, job_progress), message=f"{_item['title']} · {text}")

            try:
                if item.get("info_blob"):
                    info = pickle.loads(item["info_blob"])
                else:
                    info = resolver.resolve(item, job_dir)
                output = engine.download_one(info, item, idx + 1, job_dir, options, on_progress, lambda: db.is_cancel_requested(job_id))
                meta = engine.probe_media(output)
                record = self._register_file(job_id, output, kind="video", title=item["title"], item_id=item["id"], meta=meta)
                file_ids.append(record["id"])
                done += 1
                size_mb = output.stat().st_size / 1048576
                db.update_item(item["id"], status="completed", progress=1, message=f"已完成 · {size_mb:.1f} MB", error="")
            except Exception as exc:
                logger.exception("Download item failed: %s", item["title"])
                errors.append(self._finish_item_failure(item["id"], exc))
            db.update_job(job_id, done_items=done, progress=min(97.0, ((idx + 1) / total) * 94 + 2))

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

        for idx, item in enumerate(items):
            if db.is_cancel_requested(job_id):
                break
            preparing = "正在获取本集播放地址" if item.get("source") in ("TikTokShortDramaClient", "TikTokVideoClient") else "准备下载分集"
            db.update_item(item["id"], status="running", progress=0, message=preparing, error="")
            db.update_job(
                job_id,
                stage=f"下载分集 {idx + 1}/{total}",
                message=item["title"],
                progress=max(2.0, 2 + (idx / total) * 58),
            )

            def on_progress(value: float, text: str, *, _item=item, _idx=idx):
                db.update_item(_item["id"], progress=value, message=text)
                if value < 0:
                    db.update_job(job_id, message=f"{_item['title']} · {text}")
                else:
                    p = 2 + ((_idx + min(max(value, 0.0), 0.99)) / total) * 58
                    db.update_job(job_id, progress=min(60.0, p), message=f"{_item['title']} · {text}")

            try:
                if item.get("info_blob"):
                    info = pickle.loads(item["info_blob"])
                else:
                    info = resolver.resolve(item, parts_dir)
                output = engine.download_one(info, item, idx + 1, parts_dir, options, on_progress, lambda: db.is_cancel_requested(job_id))
                parts.append(output)
                done += 1
                size_mb = output.stat().st_size / 1048576
                db.update_item(item["id"], status="completed", progress=1, message=f"分集就绪 · {size_mb:.1f} MB", error="")
            except Exception as exc:
                logger.exception("Merge part failed: %s", item["title"])
                errors.append(self._finish_item_failure(item["id"], exc))
            db.update_job(job_id, done_items=done, progress=min(61.0, 2 + ((idx + 1) / total) * 58))

        if db.is_cancel_requested(job_id):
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
