"""Flask application: JSON API, static control panel, and file downloads."""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path

from flask import Flask, after_this_request, jsonify, request, send_file, send_from_directory

from . import __version__, config, db, engine, updater
from .jobs import JobManager

logger = logging.getLogger("reelporter.server")


def _json_body() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise engine.EngineError("请求格式不正确，需要 JSON。", 400, "bad_request")
    return data


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _windows_reveal(path: Path) -> bool:
    """用 Shell API 打开父目录并选中文件，返回是否成功。

    explorer 的 `/select,` 有个坑：它要求逗号后面**紧跟引号**，而 subprocess 用列表传参时
    会把整个 `/select,C:\\...` 参数包上引号再剥掉，路径里只要有空格，参数就被空格截断成
    `/select,C:\\...\\抖音短剧`，explorer 找不到目标就退回「文档」目录。
    SHOpenFolderAndSelectItems 走 PIDL，完全绕开命令行解析，中文和空格都不影响。
    """
    try:
        import ctypes
        from ctypes import wintypes

        shell32 = ctypes.windll.shell32
        ole32 = ctypes.windll.ole32
        # STA 初始化，和后面 CoUninitialize 配对；重复初始化只会返回 S_FALSE，不报错。
        ole32.CoInitializeEx(None, 2)
        try:
            shell32.ILCreateFromPathW.restype = ctypes.c_void_p
            shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
            pidl = shell32.ILCreateFromPathW(str(path))
            if not pidl:
                return False
            try:
                shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long
                shell32.SHOpenFolderAndSelectItems.argtypes = [
                    ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
                ]
                return shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0) == 0
            finally:
                ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
                ole32.CoTaskMemFree(ctypes.c_void_p(pidl))
        finally:
            ole32.CoUninitialize()
    except Exception:
        return False


def _reveal_in_file_manager(path: Path) -> bool:
    """在系统文件管理器里定位这个文件，返回是否打开了。

    Windows 优先走 Shell API（能选中文件）；失败再退回正确加引号的 explorer /select；
    还不行就只打开目录 —— 至少不会把人送到「文档」里。
    """
    folder = path.parent
    if sys.platform.startswith("win"):
        if _windows_reveal(path):
            return True
        try:
            # 逗号后面紧跟引号，中间不能有空格，否则路径会被空格截断。
            subprocess.Popen(f'explorer /select,"{path}"', close_fds=True)
            return True
        except Exception:
            pass
        try:
            os.startfile(str(folder))  # type: ignore[attr-defined]
            return True
        except OSError as exc:
            raise engine.EngineError(
                f"打开文件夹失败：{exc}", 501, "reveal_unsupported"
            ) from exc

    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)], close_fds=True)
        else:
            subprocess.Popen(["xdg-open", str(folder)], close_fds=True)
    except FileNotFoundError as exc:
        raise engine.EngineError(
            "这台机器上没找到文件管理器，只能按路径手动打开。",
            501,
            "reveal_unsupported",
        ) from exc
    return True


def _build_archive(file_records: list[dict], prefix: str) -> Path:
    if not file_records:
        raise engine.EngineError("没有可打包的文件。", 404, "not_found")
    config.ensure_directories()
    archive_path = config.TMP_DIR / f"archive-{uuid.uuid4().hex[:12]}.zip"
    used: set[str] = set()
    added = 0
    try:
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as zf:
            for record in file_records:
                path = Path(record["path"])
                if not path.exists() or not path.is_file() or not _is_within(path, config.DOWNLOAD_DIR):
                    continue
                arcname = record["name"]
                if arcname in used:
                    stem, suffix = os.path.splitext(arcname)
                    counter = 2
                    while f"{stem} ({counter}){suffix}" in used:
                        counter += 1
                    arcname = f"{stem} ({counter}){suffix}"
                used.add(arcname)
                zf.write(path, arcname=arcname)
                added += 1
        if added == 0:
            archive_path.unlink(missing_ok=True)
            raise engine.EngineError("文件已不在磁盘上，无法打包。", 404, "file_missing")
        return archive_path
    except engine.EngineError:
        raise
    except Exception as exc:
        archive_path.unlink(missing_ok=True)
        raise engine.EngineError(f"打包失败：{exc}", 500, "archive_failed") from exc


def _send_archive(archive_path: Path, download_name: str):
    @after_this_request
    def _cleanup(response):
        try:
            archive_path.unlink(missing_ok=True)
        except OSError:
            pass
        return response

    return send_file(
        archive_path,
        as_attachment=True,
        download_name=download_name,
        mimetype="application/zip",
        conditional=True,
        max_age=0,
    )


def create_app(manager: JobManager | None = None) -> Flask:
    config.ensure_directories()
    db.init_db()
    app = Flask(__name__, static_folder=str(config.STATIC_DIR), static_url_path="/static")
    app.config["JSON_AS_ASCII"] = False
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
    job_manager = manager or JobManager()
    job_manager.start()
    app.extensions["job_manager"] = job_manager

    def _settings_payload() -> dict:
        return {
            "download_workers": job_manager.download_workers(),
            "active_downloads": job_manager.active_downloads(),
            "download_workers_min": config.DOWNLOAD_WORKERS_MIN,
            "download_workers_max": config.DOWNLOAD_WORKERS_MAX,
            # 单任务内部并发：一个任务里同时下几集，与上面的任务级并发互不影响。
            "item_workers": job_manager.item_workers(),
            "item_workers_min": config.DOWN_ITEM_WORKERS_MIN,
            "item_workers_max": config.DOWN_ITEM_WORKERS_MAX,
            "range_connections": config.RANGE_CONNECTIONS_DEFAULT,
            "range_connections_min": config.RANGE_CONNECTIONS_MIN,
            "range_connections_max": config.RANGE_CONNECTIONS_MAX,
        }

    @app.after_request
    def _headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        if request.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        if request.path == "/" or request.path.startswith("/static/"):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data: http: https:; media-src 'self' blob:; "
                "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; font-src 'self' data:; frame-ancestors 'self'",
            )
        return response

    @app.errorhandler(engine.EngineError)
    def _engine_error(exc: engine.EngineError):
        return jsonify({"ok": False, "error": exc.message, "code": exc.code}), exc.status

    @app.errorhandler(404)
    def _not_found(_exc):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "接口不存在。", "code": "not_found"}), 404
        return send_from_directory(config.STATIC_DIR, "index.html")

    @app.errorhandler(413)
    def _too_large(_exc):
        return jsonify({"ok": False, "error": "请求内容过大。", "code": "too_large"}), 413

    @app.errorhandler(Exception)
    def _unexpected(exc: Exception):
        logger.exception("Unhandled server error")
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "服务内部错误，请查看终端日志。", "code": "internal_error"}), 500
        raise exc

    @app.get("/")
    def index():
        return send_from_directory(config.STATIC_DIR, "index.html")

    @app.get("/api/health")
    def health():
        return jsonify(
            {
                "ok": True,
                "name": "ReelPorter",
                "version": __version__,
                "engine": engine.engine_health(),
                "stats": db.stats(),
                "limits": {"max_items": config.MAX_ITEMS_PER_JOB, "max_collection_items": config.MAX_COLLECTION_ITEMS},
                "data_dir": str(config.DATA_DIR),
            }
        )

    @app.get("/api/settings")
    def get_settings():
        return jsonify({"ok": True, **_settings_payload()})

    @app.put("/api/settings")
    def put_settings():
        body = _json_body()
        if "download_workers" in body:
            workers = job_manager.set_download_workers(body.get("download_workers"))
            db.set_setting("download_workers", str(workers))
        if "item_workers" in body:
            workers = job_manager.set_item_workers(body.get("item_workers"))
            db.set_setting("item_workers", str(workers))
        if "range_connections" in body:
            conns = job_manager.set_range_connections(body.get("range_connections"))
            db.set_setting("range_connections", str(conns))
        return jsonify({"ok": True, **_settings_payload()})

    # ---- 自动更新 ----
    @app.get("/api/update/check")
    def update_check():
        force = str(request.args.get("force") or "").lower() in ("1", "true", "yes")
        try:
            info = updater.check_latest(force=force)
        except updater.UpdateError as exc:
            raise engine.EngineError(exc.message, 502, exc.code) from exc
        return jsonify({"ok": True, **info})

    @app.post("/api/update/download")
    def update_download():
        try:
            state = updater.start_download()
        except updater.UpdateError as exc:
            raise engine.EngineError(exc.message, 409 if exc.code == "busy" else 400, exc.code) from exc
        return jsonify({"ok": True, "status": state})

    @app.get("/api/update/status")
    def update_status():
        return jsonify({"ok": True, **updater.status()})

    @app.post("/api/update/install")
    def update_install():
        try:
            result = updater.apply_update()
        except updater.UpdateError as exc:
            status_code = 409 if exc.code in ("busy_jobs", "not_ready", "busy") else 400
            raise engine.EngineError(exc.message, status_code, exc.code) from exc
        return jsonify({"ok": True, **result})

    def _record_parse_history(text: str, result: dict) -> None:
        """把成功解析的链接、封面、标题记到本地历史；失败不影响解析本身。"""
        items = result.get("items") or []
        title = str(result.get("title") or "").strip()
        if not title and items:
            title = str(items[0].get("title") or "").strip()
        cover = str(result.get("cover") or "").strip()
        if not cover:
            for item in items:
                if item.get("cover"):
                    cover = str(item["cover"]).strip()
                    break
        link = str(result.get("input_url") or "").strip() or str(text or "").strip()
        if not link:
            return
        try:
            db.add_parse_history(
                link, title=title, cover=cover, platform=str(result.get("platform") or "")
            )
        except Exception:
            logger.warning("写入解析历史失败", exc_info=True)

    @app.post("/api/parse")
    def parse():
        body = _json_body()
        text = body.get("url") or body.get("text") or ""
        if not isinstance(text, str):
            raise engine.EngineError("链接内容格式不正确。", 400, "bad_request")
        options = body.get("options") if isinstance(body.get("options"), dict) else {}
        result = engine.parse_url(text, options)
        _record_parse_history(text, result)
        return jsonify({"ok": True, **result})

    @app.post("/api/jobs")
    def create_job():
        body = _json_body()
        items = body.get("items")
        mode = body.get("mode") or "download"
        options = body.get("options") if isinstance(body.get("options"), dict) else {}
        title = str(body.get("title") or "").strip()
        job = job_manager.submit(items, mode, options, title)
        return jsonify({"ok": True, "job": job}), 201

    @app.get("/api/jobs")
    def jobs():
        try:
            limit = int(request.args.get("limit", "30"))
        except ValueError:
            limit = 30
        try:
            item_limit = int(request.args.get("item_limit", "200"))
        except ValueError:
            item_limit = 200
        # 上千集的任务不把全部明细塞进列表响应；真实条数用 items_total 返回。
        return jsonify({"ok": True, "jobs": db.list_jobs(limit, item_limit=item_limit)})

    @app.get("/api/jobs/<job_id>")
    def get_job(job_id: str):
        job = db.get_job(job_id)
        if not job:
            raise engine.EngineError("任务不存在。", 404, "not_found")
        return jsonify({"ok": True, "job": job})

    @app.delete("/api/jobs")
    def clear_jobs():
        body = request.get_json(silent=True)
        body = body if isinstance(body, dict) else {}
        ids = body.get("ids")
        if ids is None and not body.get("all"):
            raise engine.EngineError("请指定要清除的任务，或传 all=true 清除全部。", 400, "bad_request")
        if ids is not None:
            if not isinstance(ids, list) or not ids:
                raise engine.EngineError("请选择要清除的任务。", 400, "bad_request")
            if len(ids) > 200:
                raise engine.EngineError("一次最多清除 200 个任务。", 400, "bad_request")
        result = db.hide_jobs(None if body.get("all") else [str(i) for i in ids])
        return jsonify({"ok": True, **result})

    @app.post("/api/jobs/<job_id>/cancel")
    def cancel_job(job_id: str):
        job = job_manager.cancel(job_id)
        return jsonify({"ok": True, "job": job})

    @app.get("/api/jobs/<job_id>/archive")
    def archive_job(job_id: str):
        job = db.get_job(job_id)
        if not job:
            raise engine.EngineError("任务不存在。", 404, "not_found")
        records = [f for f in job.get("files", []) if f.get("kind") in ("video", "merged")]
        archive = _build_archive(records, f"reelporter-{job_id}")
        return _send_archive(archive, f"{job['title']}.zip")

    @app.get("/api/files")
    def files():
        try:
            limit = int(request.args.get("limit", "60"))
        except ValueError:
            limit = 60
        try:
            offset = int(request.args.get("offset", "0"))
        except ValueError:
            offset = 0
        query = (request.args.get("q") or "").strip()
        sort = request.args.get("sort") or "recent"
        # 列视频库前先和磁盘对一次账：用户在资源管理器里移走或删掉的文件，
        # 不应该继续占着库里的位置。2 秒内的重复请求复用上一次结果。
        removed = db.reconcile_files(config.DOWNLOAD_DIR, min_interval=2.0)["removed"]
        data = db.list_files(limit=limit, offset=offset, query=query, sort=sort)
        return jsonify({"ok": True, "removed": removed, **data})

    @app.get("/api/files/<file_id>/stream")
    def stream_file(file_id: str):
        record = db.get_file(file_id)
        if not record:
            raise engine.EngineError("文件不存在或已清理。", 404, "not_found")
        path = Path(record["path"])
        if not path.exists() or not path.is_file():
            db.reconcile_file(file_id)
            raise engine.EngineError("文件已不在磁盘上，已从视频库移除。", 404, "file_missing")
        if not _is_within(path, config.DOWNLOAD_DIR):
            raise engine.EngineError("文件不在下载目录内，已拒绝访问。", 403, "file_outside")
        return send_file(
            path,
            as_attachment=False,
            download_name=record["name"],
            mimetype=record.get("mime") or "video/mp4",
            conditional=True,
            max_age=0,
        )

    @app.get("/api/files/<file_id>/download")
    def download_file(file_id: str):
        record = db.get_file(file_id)
        if not record:
            raise engine.EngineError("文件不存在或已清理。", 404, "not_found")
        path = Path(record["path"])
        if not path.exists() or not path.is_file():
            db.reconcile_file(file_id)
            raise engine.EngineError("文件已不在磁盘上，已从视频库移除。", 404, "file_missing")
        if not _is_within(path, config.DOWNLOAD_DIR):
            raise engine.EngineError("文件不在下载目录内，已拒绝访问。", 403, "file_outside")
        return send_file(
            path,
            as_attachment=True,
            download_name=record["name"],
            mimetype=record.get("mime") or "application/octet-stream",
            conditional=True,
            max_age=0,
        )

    @app.post("/api/files/<file_id>/reveal")
    def reveal_file(file_id: str):
        """在本机文件管理器里定位这个文件，省得用户按路径一层层翻。"""
        record = db.get_file(file_id)
        if not record:
            raise engine.EngineError("文件不存在或已清理。", 404, "not_found")
        path = Path(record["path"])
        if not path.exists() or not path.is_file():
            db.reconcile_file(file_id)
            raise engine.EngineError("文件已不在磁盘上，已从视频库移除。", 404, "file_missing")
        if not _is_within(path, config.DOWNLOAD_DIR):
            raise engine.EngineError("文件不在下载目录内，已拒绝访问。", 403, "file_outside")
        _reveal_in_file_manager(path)
        return jsonify({"ok": True, "path": str(path), "folder": str(path.parent)})

    @app.delete("/api/files/<file_id>")
    def delete_file(file_id: str):
        record = db.get_file(file_id)
        if not record:
            raise engine.EngineError("文件不存在或已清理。", 404, "not_found")
        path = Path(record["path"])
        if path.exists() and _is_within(path, config.DOWNLOAD_DIR):
            try:
                path.unlink()
            except OSError as exc:
                raise engine.EngineError(f"无法删除文件，可能仍被播放器占用：{exc}", 409, "file_in_use") from exc
        db.delete_file_record(file_id)
        return jsonify({"ok": True})

    @app.post("/api/files/archive")
    def archive_files():
        body = _json_body()
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids:
            raise engine.EngineError("请选择要打包的文件。", 400, "bad_request")
        if len(ids) > 200:
            raise engine.EngineError("一次最多打包 200 个文件。", 400, "bad_request")
        records = []
        for file_id in ids:
            record = db.get_file(str(file_id))
            if record:
                records.append(record)
        archive = _build_archive(records, "reelporter-selection")
        return _send_archive(archive, f"ReelPorter-素材-{time.strftime('%Y%m%d-%H%M%S')}.zip")

    # ---- 本地解析历史（只存 data/reelporter.db，不打包上传）----
    @app.get("/api/history")
    def history():
        try:
            limit = int(request.args.get("limit", "60"))
        except ValueError:
            limit = 60
        try:
            offset = int(request.args.get("offset", "0"))
        except ValueError:
            offset = 0
        query = (request.args.get("q") or "").strip()
        sort = request.args.get("sort") or "recent"
        return jsonify(
            {"ok": True, **db.list_parse_history(limit=limit, offset=offset, query=query, sort=sort)}
        )

    @app.delete("/api/history")
    def delete_history():
        body = request.get_json(silent=True)
        body = body if isinstance(body, dict) else {}
        ids = body.get("ids")
        all_rows = bool(body.get("all"))
        if ids is None and not all_rows:
            raise engine.EngineError(
                "请指定要删除的历史记录，或传 all=true 清空全部。", 400, "bad_request"
            )
        if ids is not None:
            if not isinstance(ids, list) or not ids:
                raise engine.EngineError("请选择要删除的历史记录。", 400, "bad_request")
            if len(ids) > 500:
                raise engine.EngineError("一次最多删除 500 条历史记录。", 400, "bad_request")
        deleted = db.delete_parse_history(
            None if all_rows else [str(item) for item in ids], all_rows=all_rows
        )
        return jsonify({"ok": True, "deleted": deleted})

    return app
