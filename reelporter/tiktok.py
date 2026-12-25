"""TikTok short-drama catalog expansion and logged-in playback resolution."""
from __future__ import annotations

import json
import queue
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import requests

from . import config

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
SHORTDRAMA_RE = re.compile(
    r"^https?://(?:www\.|m\.)?tiktok\.com/shortdrama/episode/(?P<drama_id>\d+)/(?P<episode>\d+)(?:[/?#]|$)",
    re.IGNORECASE,
)
SHORT_HOSTS = {"vt.tiktok.com", "vm.tiktok.com"}
VIDEO_RE = re.compile(
    r"^https?://(?:www\.|m\.)?tiktok\.com/(?:@(?P<user>[^/?#]+)/)?(?:video|photo)/(?P<video_id>\d+)",
    re.IGNORECASE,
)
EMBED_RE = re.compile(r"^https?://(?:www\.)?tiktok\.com/(?:embed/)?v2/(?P<video_id>\d+)", re.IGNORECASE)
PROFILE_RE = re.compile(r"^https?://(?:www\.|m\.)?tiktok\.com/@(?P<user>[^/?#]+)(?:[/?#]|$)", re.IGNORECASE)
SHORT_PATH_RE = re.compile(r"^https?://(?:www\.)?tiktok\.com/(?:t|v)/(?P<code>[A-Za-z0-9]+)", re.IGNORECASE)


class TikTokError(Exception):
    def __init__(self, message: str, code: str = "tiktok_error"):
        super().__init__(message)
        self.message = message
        self.code = code


def match_shortdrama_url(url: str) -> dict[str, str] | None:
    match = SHORTDRAMA_RE.match(str(url or "").strip())
    if not match:
        return None
    return {"drama_id": match.group("drama_id"), "episode": match.group("episode")}


def is_short_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host in SHORT_HOSTS:
        return True
    return bool(SHORT_PATH_RE.match(str(url or "")))


def is_tiktok_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def classify_url(url: str) -> dict[str, str]:
    """Classify a tiktok.com link into drama / video / profile / unsupported."""
    url = str(url or "").strip()
    match = SHORTDRAMA_RE.match(url)
    if match:
        return {"kind": "drama", "drama_id": match.group("drama_id"), "episode": match.group("episode")}
    match = VIDEO_RE.match(url)
    if match:
        return {"kind": "video", "video_id": match.group("video_id"), "user": match.group("user") or ""}
    match = EMBED_RE.match(url)
    if match:
        return {"kind": "video", "video_id": match.group("video_id"), "user": ""}
    match = PROFILE_RE.match(url)
    if match:
        return {"kind": "profile", "user": match.group("user"), "video_id": ""}
    return {"kind": "unsupported", "video_id": "", "user": ""}


def _cookie(options) -> str:
    """TikTok needs its own cookie; generic slot is the fallback for old settings."""
    if options is None:
        return ""
    return str(
        getattr(options, "tiktok_cookies", "")
        or getattr(options, "cookies", "")
        or ""
    ).strip()


def _request_headers(options, referer: str) -> dict[str, str]:
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": referer,
    }
    cookies = _cookie(options)
    if cookies:
        headers["Cookie"] = cookies
    return headers


def _browser_proxy(options) -> str:
    """User-configured proxy first, then the HTTPS/HTTP proxy inherited from the environment."""
    import os

    return (getattr(options, "proxy", "") or os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or "").strip()


def _get_json(session: requests.Session, path: str, params: dict[str, Any], options, referer: str) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "params": params,
        "headers": _request_headers(options, referer),
        "timeout": 20,
    }
    if getattr(options, "proxy", ""):
        kwargs["proxies"] = {"http": options.proxy, "https": options.proxy}
    resp = session.get("https://www.tiktok.com" + path, **kwargs)
    if resp.status_code != 200:
        raise TikTokError(f"TikTok 接口返回 HTTP {resp.status_code}，请稍后重试。", "tiktok_http")
    if not resp.text.strip():
        raise TikTokError("TikTok 返回了空数据，可能被地区限制或风控拦截。", "tiktok_empty")
    try:
        data = resp.json()
    except ValueError as exc:
        raise TikTokError("TikTok 返回的数据格式无法识别。", "tiktok_bad_json") from exc
    return data


def _normalize_episode(item: dict[str, Any], drama_id: str, fallback_number: int) -> dict[str, Any] | None:
    item_id = str(item.get("id") or (item.get("video") or {}).get("id") or "")
    if not item_id:
        return None
    video = item.get("video") or {}
    dv = ((item.get("dramaInfo") or {}).get("DramaVideoData") or {}) if isinstance(item.get("dramaInfo"), dict) else {}
    try:
        ep = int(dv.get("EpisodeNumber") or fallback_number)
    except (TypeError, ValueError):
        ep = fallback_number
    translated = str(dv.get("TranslatedDescription") or "").strip()
    original = str(item.get("desc") or "").strip()
    desc = translated or original
    # 平台描述偶尔自带 ".mp4" 之类的扩展名；不先剥掉，标题会变成
    # "第 13 集 · ... EP13.mp4"，下载器再补一次扩展名就成了 "EP13.mp4.mp4"。
    desc = re.sub(
        r"\.(?:mp4|mkv|webm|mov|m4v|avi|flv|ts)\s*$", "", desc, flags=re.IGNORECASE
    ).strip()
    # Remove a trailing "EP12" style marker; the episode number is shown separately.
    clean_desc = re.sub(r"\s*[·|\-–—]?\s*EP\s*\d+\s*$", "", desc, flags=re.IGNORECASE).strip()
    if clean_desc:
        title = f"第 {ep:02d} 集 · {clean_desc}"
    else:
        title = f"第 {ep:02d} 集"
    cover = None
    for candidate in (
        video.get("cover"),
        video.get("originCover"),
        video.get("dynamicCover"),
        (item.get("dramaInfo") or {}).get("cover", {}).get("urlList", [None])[0]
        if isinstance((item.get("dramaInfo") or {}).get("cover"), dict)
        else None,
    ):
        if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
            cover = candidate
            break
    try:
        duration = float(video.get("duration")) if video.get("duration") is not None else None
    except (TypeError, ValueError):
        duration = None
    return {
        "item_id": item_id,
        "episode": ep,
        "title": title,
        "description": desc,
        "duration": duration,
        "cover": cover,
        "page_url": f"https://www.tiktok.com/shortdrama/episode/{drama_id}/{ep}?item_id={item_id}",
        "source": "TikTokShortDramaClient",
        "platform": "TikTok 短剧",
    }


def _fetch_covers_from_region(session, base: dict[str, Any], drama_id: str, referer: str, options, region: str) -> dict[str, str]:
    """从指定地区重新拉一遍剧集目录，只返回 {item_id: cover} 映射，用于补齐封面。"""
    covers: dict[str, str] = {}
    cursor = "0"
    for _ in range(1, 30):
        try:
            data = _get_json(
                session,
                "/api/drama/episode/item_list/",
                {**base, "region": region, "dramaID": drama_id, "cursor": cursor, "count": "24", "coverFormat": "2"},
                options,
                referer,
            )
        except Exception:
            break
        if data.get("statusCode") not in (0, None):
            break
        items = data.get("itemList") or []
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            video = item.get("video") or {}
            candidate = None
            for key in ("cover", "originCover", "dynamicCover"):
                value = video.get(key)
                if isinstance(value, str) and value.startswith("http"):
                    candidate = value
                    break
            if item_id and candidate:
                covers[item_id] = candidate
        next_cursor = str(data.get("cursor") or "")
        if not data.get("hasMore") or not items or not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return covers


def fetch_catalog(drama_id: str, options) -> dict[str, Any]:
    """Fetch drama detail + every episode-list page using TikTok's public web API."""
    session = requests.Session()
    base = {
        "aid": "1988",
        "app_language": "en",
        "app_name": "tiktok_web",
        "channel": "tiktok_web",
        "device_platform": "web_pc",
        "language": "en",
        "region": "US",
    }
    referer = f"https://www.tiktok.com/shortdrama/episode/{drama_id}/1"
    detail = _get_json(session, "/api/drama/detail/", {**base, "dramaID": drama_id}, options, referer)
    info = detail.get("dramaInfo") if isinstance(detail, dict) else None
    if not isinstance(info, dict) or not info:
        msg = detail.get("statusMsg") or detail.get("status_msg") or "没有找到这部剧"
        raise TikTokError(f"TikTok 短剧详情获取失败：{msg}。", "tiktok_detail_failed")
    title = str(info.get("dramaName") or f"TikTok 短剧 {drama_id}").strip()
    total_hint = 0
    try:
        total_hint = int(info.get("numVideos") or 0)
    except (TypeError, ValueError):
        total_hint = 0
    author = ((info.get("author") or {}).get("user") or {}) if isinstance(info.get("author"), dict) else {}
    unique_id = str(author.get("uniqueId") or "")
    cover = None
    if isinstance(info.get("cover"), dict):
        urls = info["cover"].get("urlList") or []
        if urls and isinstance(urls[0], str):
            cover = urls[0]

    episodes: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_eps: set[int] = set()
    cursor = "0"
    total_from_list = 0
    cap_reached = False
    for page in range(1, 30):
        data = _get_json(
            session,
            "/api/drama/episode/item_list/",
            {**base, "dramaID": drama_id, "cursor": cursor, "count": "24", "coverFormat": "2"},
            options,
            referer,
        )
        if data.get("statusCode") not in (0, None):
            raise TikTokError(f"TikTok 剧集目录获取失败：{data.get('statusMsg') or data.get('statusCode')}", "tiktok_list_failed")
        try:
            total_from_list = max(total_from_list, int(data.get("totalEpisodeCount") or 0))
        except (TypeError, ValueError):
            pass
        page_items = data.get("itemList") or []
        for item in page_items:
            if not isinstance(item, dict):
                continue
            normalized = _normalize_episode(item, drama_id, len(episodes) + 1)
            if not normalized:
                continue
            if normalized["item_id"] in seen_ids or normalized["episode"] in seen_eps:
                continue
            seen_ids.add(normalized["item_id"])
            seen_eps.add(normalized["episode"])
            episodes.append(normalized)
            if len(episodes) >= config.MAX_COLLECTION_ITEMS:
                cap_reached = True
                break
        next_cursor = str(data.get("cursor") or "")
        if cap_reached or not data.get("hasMore") or not page_items or not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    episodes.sort(key=lambda ep: ep["episode"])
    if not episodes:
        raise TikTokError("这部剧没有返回可用的剧集目录，可能是地区限制或已下架。", "tiktok_no_episodes")
    # 实测美区（region=US）的短剧剧集接口已不再下发封面（video.cover / originCover 都是空串），
    # 而 SG / JP / GB / CA 等区仍会返回。这里只在整份目录一条封面都没有时，用 SG 区补一轮，
    # 且只回填封面，不改变剧集列表本身，避免为了封面影响目录完整性。
    if not any(ep.get("cover") for ep in episodes):
        covers = _fetch_covers_from_region(session, base, drama_id, referer, options, region="SG")
        if covers:
            for ep in episodes:
                if not ep.get("cover"):
                    found = covers.get(ep.get("item_id"))
                    if found:
                        ep["cover"] = found
            if not cover:
                cover = episodes[0].get("cover")
    expected_total = max(total_hint, total_from_list)
    # "truncated" must mean we hit our safety cap, not that some episodes are missing.
    truncated = cap_reached and expected_total > len(episodes)
    missing: list[int] = []
    if expected_total and expected_total <= 1000 and not truncated:
        present = {ep["episode"] for ep in episodes}
        missing = [n for n in range(1, expected_total + 1) if n not in present]
    return {
        "drama_id": drama_id,
        "title": title,
        "cover": cover,
        "unique_id": unique_id,
        "episodes": episodes,
        "total_expected": expected_total,
        "truncated": truncated,
        "missing": missing,
    }


def _is_dash_media_url(url: str, kind: str) -> bool:
    """识别 TikTok DASH 分离流的路径特征：media-video-hvc1/、media-audio-und-mp4a/。"""
    path = url.split("?", 1)[0].lower()
    return f"/media-{kind}-" in path or path.endswith(f"/media-{kind}")


def _urls_from(value: Any) -> list[str]:
    out: list[str] = []
    if isinstance(value, str):
        if value.startswith(("http://", "https://")):
            out.append(value)
    elif isinstance(value, list):
        for entry in value:
            out.extend(_urls_from(entry))
    elif isinstance(value, dict):
        for key in ("UrlList", "url_list", "urlList", "urls", "Url", "url", "MainUrl", "BackupUrl", "FallbackUrl"):
            if key in value:
                out.extend(_urls_from(value[key]))
    return out


def _dedupe_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            result.append(url)
    return result


def extract_playback_urls(item_struct: dict[str, Any]) -> list[str]:
    """Extract playable MP4 URLs from a TikTok itemInfo.itemStruct object.

    关键是「合流优先」：TikTok 部分短剧会同时下发 DASH 分离流（bitrateInfo.Format=dash，
    URL 形如 .../media-video-hvc1/）和合流 MP4（Format=mp4，H.264+AAC）。DASH 那条
    码率/体积更大，但只有画面没有音轨，音频单独放在 bitrateAudioInfo 里。以前只按
    DataSize 排序，会把它顶到第一位，导致下载出的整部剧全是无声视频。现在按层级排：
    2=音视频合流，1=DASH 纯视频（兜底），0=纯音频，层级内再按清晰度排。
    """
    if not isinstance(item_struct, dict):
        return []
    video = item_struct.get("video") or {}
    if not isinstance(video, dict):
        return []

    # (tier, priority, size, -order, url)
    candidates: list[tuple[int, int, int, int, str]] = []
    order = 0

    def add(value: Any, priority: int, size: int = 0, *, dash: bool = False, audio_only: bool = False):
        nonlocal order
        for url in _urls_from(value):
            order += 1
            if audio_only or _is_dash_media_url(url, "audio"):
                tier = 0
            elif dash or _is_dash_media_url(url, "video"):
                tier = 1
            else:
                tier = 2
            candidates.append((tier, priority, size, -order, url))

    for key, priority in (
        ("playAddr", 3),
        ("downloadAddr", 2),
        ("playAddrH264", 3),
        ("playAddrBytevc1", 2),
        ("playApi", 2),
        ("video_url", 2),
    ):
        add(video.get(key), priority)
    bitrates = video.get("bitrateInfo") or []
    if isinstance(bitrates, list):
        def bitrate_size(entry: Any) -> int:
            if not isinstance(entry, dict):
                return 0
            play = entry.get("PlayAddr") or entry.get("playAddr") or {}
            try:
                return int(play.get("DataSize") or play.get("data_size") or entry.get("Bitrate") or 0)
            except (TypeError, ValueError):
                return 0
        for entry in sorted(bitrates, key=bitrate_size, reverse=True):
            if not isinstance(entry, dict):
                continue
            play = entry.get("PlayAddr") or entry.get("playAddr") or {}
            dash = str(entry.get("Format") or "").lower().startswith("dash")
            # Prefer the highest-quality muxed variant advertised in bitrateInfo.
            add(play, 4, bitrate_size(entry), dash=dash)
    # 纯音频地址排在最末，仅供后续需要补音轨时使用，不会被当成主下载地址。
    for entry in video.get("bitrateAudioInfo") or []:
        if isinstance(entry, dict):
            add(entry.get("UrlList") or entry, 1, int(entry.get("Bitrate") or 0), audio_only=True)
    # Dedupe, keep best tier / priority / size first.
    candidates.sort(key=lambda row: (row[0], row[1], row[2], row[3]), reverse=True)
    return _dedupe_urls([row[4] for row in candidates])


def extract_audio_urls(item_struct: dict[str, Any]) -> list[str]:
    """Return standalone DASH audio URLs (bitrateAudioInfo), best quality first."""
    if not isinstance(item_struct, dict):
        return []
    video = item_struct.get("video") or {}
    if not isinstance(video, dict):
        return []
    entries = [e for e in (video.get("bitrateAudioInfo") or []) if isinstance(e, dict)]
    entries.sort(key=lambda e: int(e.get("Bitrate") or 0), reverse=True)
    urls: list[str] = []
    for entry in entries:
        urls.extend(_urls_from(entry.get("UrlList") or entry))
    return _dedupe_urls(urls)


def extract_item_struct(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    item_info = payload.get("itemInfo") if isinstance(payload.get("itemInfo"), dict) else {}
    item = item_info.get("itemStruct") or item_info.get("item")
    if isinstance(item, dict) and item:
        return item
    return None


# 短剧分集要用 /api/drama/episode/item_list/ 取。单条视频走的 /api/item/detail/
# 对短剧集只会返回 200 + 空体，拿不到任何播放地址——这正是“没有返回这一集的
# 播放数据”的来源。
EPISODE_LIST_PATH = "/api/drama/episode/item_list/"
_EPISODE_CACHE: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
_EPISODE_CACHE_MAX = 6


def _episode_list_base() -> dict[str, str]:
    return {
        "aid": "1988",
        "app_language": "en",
        "app_name": "tiktok_web",
        "channel": "tiktok_web",
        "device_platform": "web_pc",
        "language": "en",
        "browser_language": "en-US",
        "browser_name": "Mozilla",
        "browser_online": "true",
        "browser_platform": "Win32",
        "region": "US",
        "priority_region": "US",
        "coverFormat": "2",
        "video_encoding": "dash",
    }


def fetch_drama_episodes(drama_id: str, options, referer: str = "", ttl: float = 600.0) -> dict[str, dict[str, Any]]:
    """Return {item_id: itemStruct} for one drama, straight from the episode-list API.

   每一条 itemList 本身就是完整的集对象（含 id / desc / video.playAddr），
    比走浏览器省下十几秒，也不受签名影响。同一部剧的多集在 TTL 内共用一次翻页结果。
    """
    drama_id = str(drama_id or "").strip()
    if not drama_id:
        return {}
    cached = _EPISODE_CACHE.get(drama_id)
    if cached and cached[0] > time.time():
        return cached[1]
    session = requests.Session()
    page_referer = referer or f"https://www.tiktok.com/shortdrama/episode/{drama_id}/1"
    items: dict[str, dict[str, Any]] = {}
    cursor = "0"
    for _ in range(40):
        try:
            data = _get_json(
                session,
                EPISODE_LIST_PATH,
                {**_episode_list_base(), "dramaID": drama_id, "cursor": cursor, "count": "24"},
                options,
                page_referer,
            )
        except TikTokError:
            break
        if data.get("statusCode") not in (0, None):
            break
        page_items = data.get("itemList") or []
        for item in page_items:
            if isinstance(item, dict) and item.get("id"):
                items[str(item["id"])] = item
        next_cursor = str(data.get("cursor") or "")
        if not data.get("hasMore") or not page_items or not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    if items:
        if len(_EPISODE_CACHE) >= _EPISODE_CACHE_MAX:
            oldest = min(_EPISODE_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _EPISODE_CACHE.pop(oldest, None)
        _EPISODE_CACHE[drama_id] = (time.time() + ttl, items)
    return items


def parse_cookie_header(raw: str) -> list[dict[str, Any]]:
    raw = str(raw or "").strip()
    if raw.lower().startswith("cookie:"):
        raw = raw.split(":", 1)[1].strip()
    cookies: list[dict[str, Any]] = []
    for part in raw.split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if not name:
            continue
        cookies.append({"name": name, "value": value, "domain": ".tiktok.com", "path": "/"})
    return cookies


class TikTokProfileSession:
    """Runs all browser work for a TikTok profile inside one dedicated thread.

    Playwright's sync API binds to the thread/loop that started it, so the request
    thread only enqueues work and waits; the browser never crosses threads.
    """

    def __init__(self, options):
        self.options = options
        self._inbox: "queue.Queue[tuple[Callable[[], Any], dict[str, Any], threading.Event] | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._last_error: BaseException | None = None

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop_main, name="tiktok-profile-browser", daemon=True)
        self._thread.start()

    def _loop_main(self) -> None:
        from playwright.sync_api import sync_playwright

        pw = None
        browser = None
        context = None
        page = None
        try:
            pw = sync_playwright().start()
            launch_args = ["--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage", "--no-first-run"]
            last_error: Exception | None = None
            for channel in ("chrome", "msedge", None):
                try:
                    kwargs: dict[str, Any] = {"headless": True, "args": launch_args}
                    if channel:
                        kwargs["channel"] = channel
                    proxy_server = _browser_proxy(self.options)
                    if proxy_server:
                        kwargs["proxy"] = {"server": proxy_server}
                    browser = pw.chromium.launch(**kwargs)
                    break
                except Exception as exc:
                    last_error = exc
                    browser = None
            if browser is None:
                raise TikTokError(f"无法启动 Chrome / Edge 浏览器来读取 TikTok 主页：{last_error}", "tiktok_browser_failed")
            context = browser.new_context(user_agent=UA, locale="en-US", viewport={"width": 1366, "height": 900})
            cookies = parse_cookie_header(_cookie(self.options) or "")
            if cookies:
                context.add_cookies(cookies)
            page = context.new_page()
            browser_ready = True
        except BaseException as exc:  # noqa: BLE001
            browser_ready = False
            error = exc
        # 处理任务
        while True:
            task = self._inbox.get()
            if task is None:
                break
            fn, box, done = task
            if not browser_ready:
                box["error"] = error
                done.set()
                continue
            try:
                box["value"] = fn(page)
            except BaseException as exc:  # noqa: BLE001
                box["error"] = exc
            finally:
                done.set()
        for obj, method in ((page, "close"), (context, "close"), (browser, "close")):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass

    def _submit(self, fn, timeout: float) -> Any:
        self._ensure_thread()
        box: dict[str, Any] = {}
        done = threading.Event()
        self._inbox.put((fn, box, done))
        if not done.wait(timeout):
            raise TikTokError("TikTok 主页读取超时，页面没有在限定时间内响应。", "tiktok_profile_timeout")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    # ---------- 浏览器内执行的步骤 ----------
    def _dismiss_consent(self, page) -> None:
        for label in ("Accept all", "Accept cookies", "全部接受", "同意"):
            try:
                locator = page.get_by_role("button", name=label)
                if locator.count() > 0:
                    locator.first.click(timeout=1500)
                    page.wait_for_timeout(500)
                    return
            except Exception:
                continue

    def _harvest(self, page, limit: int) -> list[dict[str, Any]]:
        script = """
        () => {
          const out = [];
          document.querySelectorAll('a[href*="/video/"]').forEach((a) => {
            const href = a.href || '';
            const m = href.match(/\\/video\\/(\\d+)/);
            if (!m) return;
            const card = a.closest('[data-e2e="user-post-item"]') || a.parentElement || a;
            const img = card.querySelector('img');
            const raw = (img && img.alt) ? img.alt : (a.getAttribute('title') || card.innerText || '');
            const text = raw.replace(/\\s*created by .*$/i, '').replace(/\\s+/g, ' ').trim();
            out.push({ video_id: m[1], page_url: href.split('?')[0], cover: img ? img.src : '', title: text.slice(0, 90) });
          });
          return out;
        }
        """
        try:
            return page.evaluate(script) or []
        except Exception:
            return []

    def _harvest_from_html(self, page, limit: int) -> list[dict[str, Any]]:
        try:
            html = page.content() or ""
        except Exception:
            return []
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        for match in re.finditer(r"/video/(\d+)", html):
            vid = match.group(1)
            if vid in seen:
                continue
            seen.add(vid)
            found.append({"video_id": vid, "page_url": "", "cover": "", "title": ""})
            if len(found) >= limit:
                break
        return found

    def _collect(self, page, username: str, limit: int, budget: float) -> dict[str, Any]:
        profile_url = f"https://www.tiktok.com/@{username}"
        try:
            page.goto(profile_url, wait_until="domcontentloaded", timeout=35000)
        except Exception as exc:
            raise TikTokError(f"打开 TikTok 主页超时：{exc}", "tiktok_navigation_failed") from exc
        try:
            page.wait_for_selector('a[href*="/video/"]', timeout=15000)
        except Exception:
            pass
        self._dismiss_consent(page)
        nickname = username
        try:
            title = page.title() or ""
            if "(@" in title:
                nickname = title.split("(@")[0].strip() or username
        except Exception:
            pass
        deadline = time.time() + budget
        collected: dict[str, dict[str, Any]] = {}
        stagnant = 0
        for _ in range(40):
            for entry in self._harvest(page, limit):
                vid = str(entry.get("video_id") or "")
                if vid and vid not in collected:
                    collected[vid] = entry
            if len(collected) >= limit or time.time() > deadline:
                break
            before = len(collected)
            try:
                page.mouse.wheel(0, 2600)
                page.wait_for_timeout(1200)
            except Exception:
                break
            if len(collected) == before:
                stagnant += 1
                if stagnant >= 4:
                    break
            else:
                stagnant = 0
        if len(collected) < limit and time.time() < deadline:
            for entry in self._harvest_from_html(page, limit):
                vid = str(entry.get("video_id") or "")
                if vid and vid not in collected:
                    collected[vid] = entry
        if not collected:
            page_text = ""
            try:
                page_text = page.locator("body").inner_text(timeout=3000)
            except Exception:
                pass
            lowered = page_text.lower()
            if "verify" in lowered or "captcha" in lowered:
                raise TikTokError("TikTok 主页要求人机验证，匿名读取失败。请先在「解析设置」填写已登录 TikTok 的 Cookie 后再试。", "tiktok_verify_required")
            if "couldn't find this account" in lowered or "couldn’t find this account" in lowered:
                raise TikTokError(f"没有找到账号 @{username}，请检查账号名是否写对。", "tiktok_profile_not_found")
            if not page_text.strip():
                # 页面被强制走免登录壳（没有内容、接口返回空）：再等几轮，仍空就明确告知。
                for _ in range(3):
                    try:
                        page.wait_for_timeout(5000)
                        page.mouse.wheel(0, 1800)
                    except Exception:
                        break
                    for entry in self._harvest(page, limit):
                        vid = str(entry.get("video_id") or "")
                        if vid and vid not in collected:
                            collected[vid] = entry
                    if collected:
                        break
                if not collected:
                    raise TikTokError(
                        "TikTok 这次返回的是空壳页面，没能读到视频列表。通常是触发了平台风控或需要登录：请在「解析设置」填写已登录 TikTok 的 Cookie 后重试；"
                        "或直接粘贴单条视频链接，单条视频不需要浏览器也能解析。",
                        "tiktok_profile_blocked",
                    )
            if not collected:
                raise TikTokError(
                    "没有从这个 TikTok 主页读到视频。可能是主页为空、地区受限，或需要登录。可在「解析设置」填写 Cookie 后重试，或直接粘贴单条视频链接。",
                    "tiktok_profile_empty",
                )
        items: list[dict[str, Any]] = []
        for vid, entry in collected.items():
            if not entry.get("page_url"):
                entry["page_url"] = f"https://www.tiktok.com/@{username}/video/{vid}"
            if not entry.get("title"):
                entry["title"] = f"TikTok 视频 {vid}"
            items.append(entry)
            if len(items) >= limit:
                break
        return {"username": username, "nickname": nickname, "items": items, "truncated": len(collected) >= limit}

    def list_videos(self, username: str, limit: int = 60, budget: float = 55.0) -> dict[str, Any]:
        return self._submit(lambda page: self._collect(page, username, limit, budget), timeout=budget + 45)

    def close(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            try:
                self._inbox.put(None)
                self._thread.join(timeout=8)
            except Exception:
                pass
        self._thread = None


def fetch_profile_videos(username: str, options, limit: int = 60) -> dict[str, Any]:
    session = TikTokProfileSession(options)
    try:
        return session.list_videos(username, limit=limit)
    finally:
        session.close()


class TikTokPlaybackSession:
    """Persistent headless Chrome session for resolving logged-in TikTok episode URLs."""

    def __init__(self, options):
        self.options = options
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._started = False
        self._loaded = False
        self._items: dict[str, dict[str, Any]] = {}
        self._last_url = ""

    def _ensure_started(self) -> None:
        if self._started:
            return
        cookie_text = _cookie(self.options)
        if not cookie_text:
            raise TikTokError(
                "TikTok 短剧播放需要登录。请先打开「解析设置 → TikTok Cookie」，粘贴已登录 TikTok 的浏览器 Cookie，再重新提交下载。",
                "tiktok_login_required",
            )
        cookie_items = parse_cookie_header(cookie_text)
        if not cookie_items:
            raise TikTokError("Cookie 格式无法识别，请粘贴形如 name=value; name2=value2 的 Cookie 字符串。", "tiktok_cookie_invalid")
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            raise TikTokError("缺少浏览器自动化依赖 playwright，请重新安装 requirements.txt。", "tiktok_browser_missing") from exc
        self._pw = sync_playwright().start()
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-first-run",
        ]
        last_error: Exception | None = None
        for channel in ("chrome", "msedge", None):
            try:
                kwargs: dict[str, Any] = {"headless": True, "args": launch_args}
                if channel:
                    kwargs["channel"] = channel
                self._browser = self._pw.chromium.launch(**kwargs)
                break
            except Exception as exc:
                last_error = exc
                self._browser = None
        if self._browser is None:
            self._stop_playwright()
            raise TikTokError(f"无法启动 Chrome / Edge 浏览器来读取登录态：{last_error}", "tiktok_browser_failed")
        self._context = self._browser.new_context(
            user_agent=UA,
            locale="en-US",
            viewport={"width": 1280, "height": 900},
            timezone_id="Asia/Shanghai",
        )
        self._context.add_cookies(cookie_items)
        self._page = self._context.new_page()
        self._page.on("response", self._on_response)
        self._started = True

    def _on_response(self, response) -> None:
        try:
            url = response.url
            if "/api/item/detail/" in url:
                text = response.text()
                if not text:
                    return
                item = extract_item_struct(json.loads(text))
                if item and item.get("id"):
                    self._items[str(item["id"])] = item
            elif EPISODE_LIST_PATH in url:
                text = response.text()
                if not text:
                    return
                data = json.loads(text)
                for item in data.get("itemList") or []:
                    if isinstance(item, dict) and item.get("id"):
                        self._items[str(item["id"])] = item
        except Exception:
            pass

    def _wait_for_item(self, item_id: str, timeout: float) -> dict[str, Any] | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if item_id in self._items:
                return self._items[item_id]
            try:
                self._page.wait_for_timeout(300)
            except Exception:
                break
        return self._items.get(item_id)

    def _open_episode(self, episode_url: str, item_id: str, timeout: float) -> dict[str, Any] | None:
        """浏览器兜底：打开剧集页，让页面自己发 item_list 请求，再截获响应。"""
        try:
            self._page.goto(episode_url, wait_until="domcontentloaded", timeout=50000)
        except Exception as exc:
            raise TikTokError(f"打开 TikTok 剧集页面超时：{exc}", "tiktok_navigation_failed") from exc
        self._loaded = True
        hit = self._wait_for_item(item_id, timeout)
        if hit:
            return hit
        # 首屏只返回 24 集时，翻页由页面自身完成；刷新一次通常就能命中目标集。
        try:
            self._page.reload(wait_until="domcontentloaded", timeout=45000)
            return self._wait_for_item(item_id, 10)
        except Exception:
            return None

    def _page_text(self) -> str:
        if self._page is None:
            return ""
        try:
            return self._page.locator("body").inner_text(timeout=3000).lower()
        except Exception:
            return ""

    def _item_for_episode(self, item_id: str, episode_url: str) -> dict[str, Any] | None:
        """取一集的对象（含 video.playAddr）。优先走剧集列表接口，浏览器只做兜底。"""
        drama_id = (match_shortdrama_url(episode_url) or {}).get("drama_id", "")
        if drama_id:
            try:
                hit = fetch_drama_episodes(drama_id, self.options, episode_url).get(item_id)
            except Exception:
                hit = None
            if hit:
                return hit
        self._ensure_started()
        hit = self._items.get(item_id)
        if hit:
            return hit
        return self._open_episode(episode_url, item_id, 16)

    def get_detail(self, item_id: str, episode_url: str) -> dict[str, Any]:
        """兼容旧调用：返回集对象本身（不再是 API 外层信封）。"""
        item = self._item_for_episode(str(item_id), episode_url)
        if not item:
            raise TikTokError(
                "TikTok 没有返回这一集的播放数据：剧集列表里也没有这一集，"
                "可能该集未在网页端公开、需要登录，或在 App 内解锁后才能观看。",
                "tiktok_detail_empty",
            )
        return item

    def resolve_episode(self, item: dict[str, Any]) -> dict[str, Any]:
        item_id = str(item.get("item_id") or "")
        episode_url = str(item.get("page_url") or "")
        if not item_id:
            raise TikTokError("短剧条目缺少视频 ID。", "tiktok_bad_item")
        item_struct = self._item_for_episode(item_id, episode_url)
        if not item_struct:
            raise TikTokError(
                "TikTok 没有返回这一集的播放数据：剧集列表里没有这一集。"
                "可能该集未在网页端公开、需要登录，或在 App 内解锁后才能观看。",
                "tiktok_detail_empty",
            )
        urls = extract_playback_urls(item_struct)
        if not urls:
            if "log in to start watching" in self._page_text():
                raise TikTokError(
                    "TikTok 登录态无效或已过期：页面仍提示登录。请在浏览器重新登录 TikTok 后，重新复制 Cookie 到「解析设置」。",
                    "tiktok_login_invalid",
                )
            raise TikTokError(
                "这一集拿到了详情但没有播放地址：通常需要付费/解锁，或该集在当前地区不可播放。",
                "tiktok_no_playback",
            )
        video = item_struct.get("video") or {}
        return {
            "download_url": urls[0],
            "title": item.get("title") or item_struct.get("desc") or f"第 {item.get('episode', '')} 集",
            "cover": item.get("cover") or video.get("cover") or video.get("originCover"),
            "duration": item.get("duration") or video.get("duration"),
            "item_id": item_id,
            "page_url": episode_url,
            "playback_urls": urls,
        }

    def _stop_playwright(self) -> None:
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None

    def close(self) -> None:
        for obj, method in ((self._page, "close"), (self._context, "close"), (self._browser, "close")):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
        self._page = self._context = self._browser = None
        self._stop_playwright()
        self._started = False
        self._loaded = False
        self._items.clear()
