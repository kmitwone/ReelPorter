"""Runtime paths and limits for ReelPorter."""
from __future__ import annotations

import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
ENGINE_SRC_DIR = ROOT_DIR / "videodl-src"
STATIC_DIR = ROOT_DIR / "static"
DATA_DIR = Path(os.environ.get("REELPORTER_DATA", str(ROOT_DIR / "data"))).resolve()
DOWNLOAD_DIR = DATA_DIR / "downloads"
TMP_DIR = DATA_DIR / "tmp"
PARSE_WORK_DIR = DATA_DIR / "parse_work"
DB_PATH = DATA_DIR / "reelporter.db"
LEGACY_DB_PATH = DATA_DIR / "studio.db"

MAX_ITEMS_PER_JOB = 300
MAX_URL_LENGTH = 4096
MAX_COOKIES_LENGTH = 30000
MAX_COLLECTION_ITEMS = 300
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
