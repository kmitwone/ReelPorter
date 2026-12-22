"""SQLite persistence for jobs, job items and downloadable files."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

from . import config


_INIT_LOCK = threading.Lock()
_INITIALIZED = False


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(config.DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


@contextmanager
def _session() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    global _INITIALIZED
    if _INITIALIZED:
        return
    with _INIT_LOCK:
        if _INITIALIZED:
            return
        config.ensure_directories()
        # 历史版本留下的任务库文件自动迁移，避免已有任务丢失
        legacy = getattr(config, "LEGACY_DB_PATH", None)
        if legacy and not config.DB_PATH.exists() and legacy.exists():
            try:
                legacy.rename(config.DB_PATH)
            except OSError:
                pass
        with _session() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    progress REAL NOT NULL DEFAULT 0,
                    stage TEXT NOT NULL DEFAULT '',
                    message TEXT NOT NULL DEFAULT '',
                    total_items INTEGER NOT NULL DEFAULT 0,
                    done_items INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    options_json TEXT NOT NULL DEFAULT '{}',
                    output_file_id TEXT,
                    error TEXT NOT NULL DEFAULT '',
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    hidden INTEGER NOT NULL DEFAULT 0,
                    dir_name TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS job_items (
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    position INTEGER NOT NULL,
                    token TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    page_url TEXT NOT NULL DEFAULT '',
                    vid TEXT NOT NULL DEFAULT '',
                    series_id TEXT NOT NULL DEFAULT '',
                    episode INTEGER,
                    status TEXT NOT NULL DEFAULT 'queued',
                    progress REAL NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    file_id TEXT,
                    error TEXT NOT NULL DEFAULT '',
                    duration REAL,
                    cover TEXT,
                    lazy INTEGER NOT NULL DEFAULT 0,
                    info_blob BLOB,
                    UNIQUE(job_id, position)
                );

                CREATE TABLE IF NOT EXISTS files (
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    kind TEXT NOT NULL DEFAULT 'video',
                    name TEXT NOT NULL,
                    path TEXT NOT NULL,
                    size INTEGER NOT NULL DEFAULT 0,
                    duration REAL,
                    width INTEGER,
                    height INTEGER,
                    mime TEXT NOT NULL DEFAULT 'video/mp4',
                    title TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_items_job ON job_items(job_id, position);
                CREATE INDEX IF NOT EXISTS idx_files_job ON files(job_id);
                """
            )
            _ensure_columns(conn)
        _INITIALIZED = True


# 旧版本库不会自动长出新增列，这里统一补齐，避免启动时 PRAGMA 报 no such column。
_EXTRA_COLUMNS = {
    "jobs": {
        "hidden": "INTEGER NOT NULL DEFAULT 0",
        # 下载文件夹名。空表示老任务，运行时回退到 job_id。
        "dir_name": "TEXT NOT NULL DEFAULT ''",
    },
    "job_items": {
        "vid": "TEXT NOT NULL DEFAULT ''",
        "series_id": "TEXT NOT NULL DEFAULT ''",
        "episode": "INTEGER",
    },
}


def _ensure_columns(conn: sqlite3.Connection) -> None:
    for table, columns in _EXTRA_COLUMNS.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def _now() -> float:
    return time.time()


def _file_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    item = dict(row)
    item["download_url"] = f"/api/files/{item['id']}/download"
    return item


def get_setting(key: str, default: str = "") -> str:
    """读取一条服务端设置。没有记录时返回 default。"""
    init_db()
    with _session() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def set_setting(key: str, value: str) -> None:
    """写入一条服务端设置，重复写入覆盖旧值。"""
    init_db()
    with _session() as conn:
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def create_job(
    job_id: str,
    job_type: str,
    title: str,
    options: dict[str, Any],
    items: list[dict[str, Any]],
    dir_name: str = "",
) -> None:
    now = _now()
    with _session() as conn:
        conn.execute(
            """
            INSERT INTO jobs (id, type, title, status, total_items, created_at, options_json, dir_name)
            VALUES (?, ?, ?, 'queued', ?, ?, ?, ?)
            """,
            (job_id, job_type, title, len(items), now, _json_dumps(options), dir_name),
        )
        for position, item in enumerate(items):
            conn.execute(
                """
                INSERT INTO job_items
                    (id, job_id, position, token, title, source, page_url, vid, series_id, episode,
                     status, duration, cover, lazy, info_blob)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)
                """,
                (
                    item["id"],
                    job_id,
                    position,
                    item.get("token", ""),
                    item["title"],
                    item.get("source", ""),
                    item.get("page_url", ""),
                    item.get("vid", ""),
                    item.get("series_id", ""),
                    item.get("episode"),
                    item.get("duration"),
                    item.get("cover"),
                    1 if item.get("lazy") else 0,
                    item.get("info_blob"),
                ),
            )


def _json_dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def update_job(job_id: str, **fields: Any) -> None:
    if not fields:
        return
    allowed = {
        "status",
        "progress",
        "stage",
        "message",
        "done_items",
        "started_at",
        "finished_at",
        "output_file_id",
        "error",
        "cancel_requested",
        "title",
    }
    pairs = [(key, value) for key, value in fields.items() if key in allowed]
    if not pairs:
        return
    sql = "UPDATE jobs SET " + ", ".join(f"{key} = ?" for key, _ in pairs) + " WHERE id = ?"
    with _session() as conn:
        conn.execute(sql, [value for _, value in pairs] + [job_id])


def update_item(item_id: str, **fields: Any) -> None:
    if not fields:
        return
    allowed = {"status", "progress", "message", "file_id", "error"}
    pairs = [(key, value) for key, value in fields.items() if key in allowed]
    if not pairs:
        return
    sql = "UPDATE job_items SET " + ", ".join(f"{key} = ?" for key, _ in pairs) + " WHERE id = ?"
    with _session() as conn:
        conn.execute(sql, [value for _, value in pairs] + [item_id])


def add_file(
    file_id: str,
    job_id: str,
    *,
    kind: str,
    name: str,
    path: str,
    size: int,
    duration: float | None = None,
    width: int | None = None,
    height: int | None = None,
    mime: str = "video/mp4",
    title: str = "",
) -> None:
    with _session() as conn:
        conn.execute(
            """
            INSERT INTO files
                (id, job_id, kind, name, path, size, duration, width, height, mime, title, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (file_id, job_id, kind, name, path, size, duration, width, height, mime, title, _now()),
        )


def _job_to_dict(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    include_details: bool = True,
    item_limit: int | None = None,
) -> dict[str, Any]:
    job = dict(row)
    try:
        stored = json.loads(job.pop("options_json", None) or "{}")
    except (TypeError, ValueError):
        stored = {}
    job["cancel_requested"] = bool(job.get("cancel_requested"))
    job["options_summary"] = "自定义解析源" if stored.get("source") else ""
    if include_details:
        total_items = int(job.get("total_items") or 0)
        sql = """
            SELECT id, job_id, position, title, source, page_url, vid, series_id, episode,
                   status, progress, message, file_id, error, duration, cover, lazy
            FROM job_items WHERE job_id = ? ORDER BY position
        """
        if item_limit and total_items > item_limit:
            # 列表接口只带前若干条，避免上千集任务把响应撑大；
            # 真实条数放在 items_total，前端据此显示"共 N 集"，不会丢数量。
            sql += f" LIMIT {int(item_limit)}"
        items = conn.execute(sql, (job["id"],)).fetchall()
        files = conn.execute(
            _FILE_SELECT + " WHERE files.job_id = ? ORDER BY created_at, rowid", (job["id"],)
        ).fetchall()
        job["items"] = [dict(item) for item in items]
        job["items_total"] = total_items
        job["items_truncated"] = bool(item_limit and total_items > item_limit)
        job["files"] = [_file_to_dict(item) for item in files]
        video_files = [f for f in job["files"] if f["kind"] in ("video", "merged")]
        job["file_count"] = len(video_files)
        job["has_archive"] = job["type"] == "download" and len(video_files) > 1 and job["status"] in (
            "completed",
            "partial",
        )
    return job


def get_job(job_id: str) -> dict[str, Any] | None:
    with _session() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return _job_to_dict(conn, row) if row else None


def get_job_options_json(job_id: str) -> str | None:
    with _session() as conn:
        row = conn.execute("SELECT options_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return row["options_json"] if row else None


def get_job_items_with_blob(job_id: str) -> list[dict[str, Any]]:
    with _session() as conn:
        rows = conn.execute(
            "SELECT * FROM job_items WHERE job_id = ? ORDER BY position", (job_id,)
        ).fetchall()
        return [dict(row) for row in rows]


def list_jobs(limit: int = 30, item_limit: int | None = None) -> list[dict[str, Any]]:
    with _session() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE hidden = 0 ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 100)),),
        ).fetchall()
        return [_job_to_dict(conn, row, item_limit=item_limit) for row in rows]


def hide_jobs(job_ids: list[str] | None = None) -> dict[str, int]:
    """Clear task cards without touching downloaded files in the library.

    Rows are flagged instead of deleted: job_items/files reference jobs with
    ON DELETE CASCADE, so a hard delete would wipe library records. Running
    jobs are skipped and reported so the caller can tell the user why.
    """
    hidden = 0
    skipped = 0
    with _session() as conn:
        if job_ids is None:
            rows = conn.execute("SELECT id, status FROM jobs WHERE hidden = 0").fetchall()
        else:
            rows = []
            for job_id in job_ids:
                row = conn.execute(
                    "SELECT id, status FROM jobs WHERE id = ? AND hidden = 0", (str(job_id),)
                ).fetchone()
                if row:
                    rows.append(row)
        for row in rows:
            if row["status"] in ("queued", "running", "cancelling"):
                skipped += 1
                continue
            conn.execute("UPDATE jobs SET hidden = 1 WHERE id = ?", (row["id"],))
            hidden += 1
    return {"hidden": hidden, "skipped": skipped}


def pending_job_ids() -> list[str]:
    with _session() as conn:
        rows = conn.execute(
            "SELECT id FROM jobs WHERE status = 'queued' ORDER BY created_at"
        ).fetchall()
        return [row["id"] for row in rows]


_FILE_SELECT = """
    SELECT files.*, COALESCE(
        (SELECT cover FROM job_items WHERE job_items.file_id = files.id AND cover IS NOT NULL LIMIT 1),
        (SELECT cover FROM job_items WHERE job_items.job_id = files.job_id AND cover IS NOT NULL LIMIT 1),
        ''
    ) AS cover
    FROM files
"""


def list_files(
    limit: int = 200,
    offset: int = 0,
    query: str = "",
    sort: str = "recent",
) -> dict[str, Any]:
    """分页列出文件，并返回真实总数。

    老实现固定最多给 500 条，超出部分静默消失；现在改成 offset 分页 + total，
    前端可以「加载更多」，也不会丢文件。
    """
    limit = max(1, min(int(limit or 60), 200))
    offset = max(0, int(offset or 0))
    keyword = str(query or "").strip()
    where = ""
    params: list[Any] = []
    if keyword:
        like = f"%{keyword}%"
        where = " WHERE (files.name LIKE ? OR files.title LIKE ?)"
        params = [like, like]
    order = {
        "recent": " ORDER BY files.created_at DESC",
        "name": " ORDER BY files.name COLLATE NOCASE ASC",
        "size": " ORDER BY files.size DESC",
    }.get(str(sort or ""), " ORDER BY files.created_at DESC")
    with _session() as conn:
        total = conn.execute("SELECT COUNT(*) AS n FROM files" + where, params).fetchone()["n"]
        rows = conn.execute(
            _FILE_SELECT + where + order + " LIMIT ? OFFSET ?", [*params, limit, offset]
        ).fetchall()
        return {
            "files": [_file_to_dict(row) for row in rows],
            "total": int(total),
            "limit": limit,
            "offset": offset,
        }


def get_file(file_id: str) -> dict[str, Any] | None:
    with _session() as conn:
        row = conn.execute(_FILE_SELECT + " WHERE files.id = ?", (file_id,)).fetchone()
        return _file_to_dict(row) if row else None


def delete_file_record(file_id: str) -> None:
    with _session() as conn:
        conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
        conn.execute("UPDATE jobs SET output_file_id = NULL WHERE output_file_id = ?", (file_id,))
        conn.execute("UPDATE job_items SET file_id = NULL WHERE file_id = ?", (file_id,))


def set_cancel_requested(job_id: str) -> None:
    with _session() as conn:
        conn.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = ?", (job_id,))


def is_cancel_requested(job_id: str) -> bool:
    with _session() as conn:
        row = conn.execute("SELECT cancel_requested FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return bool(row and row["cancel_requested"])


def recover_interrupted_jobs() -> list[str]:
    """Mark in-flight jobs from a previous process as failed; return queued jobs to enqueue."""
    with _session() as conn:
        running = conn.execute("SELECT id FROM jobs WHERE status IN ('running', 'cancelling')").fetchall()
        for row in running:
            conn.execute(
                """
                UPDATE jobs SET status = 'failed', stage = '已中断', finished_at = ?,
                    error = '服务曾重启，任务已中断。已完成的文件仍保留在素材库，可重新提交。'
                WHERE id = ?
                """,
                (_now(), row["id"]),
            )
            conn.execute(
                "UPDATE job_items SET status = 'failed', message = '服务重启导致中断' WHERE job_id = ? AND status IN ('running', 'queued')",
                (row["id"],),
            )
        return [
            row["id"]
            for row in conn.execute("SELECT id FROM jobs WHERE status = 'queued' ORDER BY created_at").fetchall()
        ]


def stats() -> dict[str, int]:
    with _session() as conn:
        jobs = conn.execute("SELECT COUNT(*) AS n FROM jobs WHERE hidden = 0").fetchone()["n"]
        files = conn.execute("SELECT COUNT(*) AS n FROM files").fetchone()["n"]
        total_size = conn.execute("SELECT COALESCE(SUM(size), 0) AS n FROM files").fetchone()["n"]
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('queued', 'running', 'cancelling')"
        ).fetchone()["n"]
        return {"jobs": jobs, "files": files, "total_size": total_size, "active_jobs": active}
