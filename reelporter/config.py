"""Runtime paths and limits for ReelPorter."""
from __future__ import annotations

import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
ENGINE_SRC_DIR = ROOT_DIR / "vendor"
STATIC_DIR = ROOT_DIR / "static"
DATA_DIR = Path(os.environ.get("REELPORTER_DATA", str(ROOT_DIR / "data"))).resolve()
DOWNLOAD_DIR = DATA_DIR / "downloads"
TMP_DIR = DATA_DIR / "tmp"
PARSE_WORK_DIR = DATA_DIR / "parse_work"
DB_PATH = DATA_DIR / "reelporter.db"
LEGACY_DB_PATH = DATA_DIR / "studio.db"

MAX_ITEMS_PER_JOB = 3000
MAX_URL_LENGTH = 4096
MAX_COOKIES_LENGTH = 30000
# 这里不再是"业务上限"，只是防止异常页面无限翻页的安全阀。
# 真实总数单独记录在 total_episodes 里，永远不因这个值而丢失。
MAX_COLLECTION_ITEMS = 3000
# 自动分批下载时每个任务的集数。
BATCH_SIZE = 200
MAX_PROFILE_ITEMS = 60
PARSE_TIMEOUT = float(os.environ.get("REELPORTER_PARSE_TIMEOUT", "75"))
PARSE_TIMEOUT_GENERIC = float(os.environ.get("REELPORTER_PARSE_TIMEOUT_GENERIC", "120"))
PARSE_CACHE_TTL = 2 * 60 * 60
PARSE_CACHE_MAX = 6000
DEFAULT_HOST = os.environ.get("REELPORTER_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("REELPORTER_PORT", "8765"))


def ensure_directories() -> None:
    for path in (DATA_DIR, DOWNLOAD_DIR, TMP_DIR, PARSE_WORK_DIR):
        path.mkdir(parents=True, exist_ok=True)
