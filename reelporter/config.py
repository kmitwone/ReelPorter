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

# 下载并发。
# 线程池固定开 DOWNLOAD_POOL_SIZE 个线程，真正同时跑几个下载任务由信号量许可数决定，
# 所以设置里调大 / 调小都不需要重建线程池，也不会打断正在跑的任务。
DOWNLOAD_WORKERS_MIN = 1
DOWNLOAD_WORKERS_MAX = 6
DOWNLOAD_POOL_SIZE = 8


def clamp_download_workers(value, default: int = 2) -> int:
    """把任意输入收敛到合法的许可数，非法值退回 default。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(DOWNLOAD_WORKERS_MIN, min(DOWNLOAD_WORKERS_MAX, n))


DOWNLOAD_WORKERS_DEFAULT = clamp_download_workers(os.environ.get("REELPORTER_DOWNLOAD_WORKERS"), 2)

# 单任务内部并发：一个任务里同时下载几集。
# 200 集的合集串行下载要几十分钟，改成并发后总耗时基本等于「总时长 / 并发数」。
# 上限 16 是经验值：再往上收益被带宽吃满，反而更容易触发平台限流。
DOWN_ITEM_WORKERS_MIN = 1
DOWN_ITEM_WORKERS_MAX = 16
# 线程池按上限 + 2 开线程，留出两格给「正在收尾（解密 / 探片）」的条目。
DOWN_ITEM_POOL_SIZE = DOWN_ITEM_WORKERS_MAX + 2


def clamp_item_workers(value, default: int = 4) -> int:
    """把任意输入收敛到合法的单任务并发数，非法值退回 default。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(DOWN_ITEM_WORKERS_MIN, min(DOWN_ITEM_WORKERS_MAX, n))


DOWN_ITEM_WORKERS_DEFAULT = clamp_item_workers(os.environ.get("REELPORTER_ITEM_WORKERS"), 4)

# 单文件分片下载：把一个大文件切成 N 段，每条连接各下一段，最后按顺序拼接。
# 这是单集下载从 1 MB/s 提到接近本地带宽的关键——原来的实现只有一条 HTTP 连接顺序读。
RANGE_CONNECTIONS_MIN = 1
RANGE_CONNECTIONS_MAX = 16
RANGE_CHUNK_MIN = 1024 * 1024
RANGE_CHUNK_MAX = 32 * 1024 * 1024
# 分片粒度：每段至少 4 MB；文件小的时候段数会按总大小自动收缩，避免切成几千个小段。
RANGE_CHUNK_DEFAULT = 4 * 1024 * 1024
# 单条连接的读取块大小（不是分片大小）。256 KB 足够摊平 TCP 开销，又不会吃太多内存。
RANGE_READ_SIZE = 256 * 1024


def clamp_range_connections(value, default: int = 8) -> int:
    """把任意输入收敛到合法的分片连接数，非法值退回 default。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(RANGE_CONNECTIONS_MIN, min(RANGE_CONNECTIONS_MAX, n))


RANGE_CONNECTIONS_DEFAULT = clamp_range_connections(os.environ.get("REELPORTER_RANGE_CONNECTIONS"), 8)
MAX_PROFILE_ITEMS = 60
# 抖音主页 / 合集的条目上限只是安全阀，不是业务上限：能拿多少取决于接口翻页和登录状态。
# 之前这里借用了 MAX_PROFILE_ITEMS(60)，导致主页永远只出 61 条，比平台真实作品数少很多。
MAX_DOUYIN_LIST_ITEMS = 3000
# 抖音列表靠滚动触发翻页，预算给足才能翻到后面；engine 侧的等待必须比它更长。
DOUYIN_LIST_BUDGET = 95.0
DOUYIN_LIST_TIMEOUT = 130.0
PARSE_TIMEOUT = float(os.environ.get("REELPORTER_PARSE_TIMEOUT", "75"))
PARSE_TIMEOUT_GENERIC = float(os.environ.get("REELPORTER_PARSE_TIMEOUT_GENERIC", "120"))
PARSE_CACHE_TTL = 2 * 60 * 60
PARSE_CACHE_MAX = 6000
DEFAULT_HOST = os.environ.get("REELPORTER_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("REELPORTER_PORT", "8765"))


def ensure_directories() -> None:
    for path in (DATA_DIR, DOWNLOAD_DIR, TMP_DIR, PARSE_WORK_DIR):
        path.mkdir(parents=True, exist_ok=True)
