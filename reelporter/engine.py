"""Adapter around the CharlesPikachu/videodl engine plus collection expansion."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

from . import config, douyin, fetcher, hongguo, hongguo_app, tiktok

_ENGINE_LOCK = threading.Lock()
_ENGINE_READY = False
_CACHE_LOCK = threading.Lock()
logger = logging.getLogger(__name__)
_ITEM_CACHE: "OrderedDict[str, tuple[float, Any]]" = OrderedDict()

URL_RE = re.compile(r"https?://[^\s<>\"'，。；、）】》]+", re.IGNORECASE)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)

PLATFORM_NAMES = {
    "BilibiliVideoClient": "哔哩哔哩",
    "YouTubeVideoClient": "YouTube",
    "DouyinVideoClient": "抖音",
    "KuaishouVideoClient": "快手",
    "RednoteVideoClient": "小红书",
    "WeiboVideoClient": "微博",
    "AcFunVideoClient": "AcFun",
    "TencentVideoClient": "腾讯视频",
    "IQiyiVideoClient": "爱奇艺",
    "YoukuVideoClient": "优酷",
    "MGTVVideoClient": "芒果 TV",
    "CCTVVideoClient": "央视网",
    "CCTVNewsVideoClient": "央视新闻",
    "XiguaVideoClient": "西瓜视频",
    "HaokanVideoClient": "好看视频",
    "HuyaVideoClient": "虎牙",
    "DouyinVideoClient": "抖音",
    # 主页 / 合集列表由本地浏览器抓取，下载仍走单条视频链路。
    "DouyinWebClient": "抖音",
    "DailymotionVideoClient": "Dailymotion",
    "RedditVideoClient": "Reddit",
    "TEDVideoClient": "TED",
    "TedVideoClient": "TED",
    "XinpianchangVideoClient": "新片场",
    "XuexiCNVideoClient": "学习强国",
    "SohuVideoClient": "搜狐视频",
    "PipixVideoClient": "皮皮虾",
    "WeishiVideoClient": "微视",
    "KugouMVVideoClient": "酷狗 MV",
    "BaiduTiebaVideoClient": "百度贴吧",
    "ZhihuVideoClient": "知乎",
    "IYFVideoClient": "爱壹帆",
    "RutubeVideoClient": "Rutube",
    "KakaoVideoClient": "Kakao TV",
    "ArteTVVideoClient": "Arte TV",
    "DailyMotionVideoClient": "Dailymotion",
    "TikTokShortDramaClient": "TikTok 短剧",
    "TikTokVideoClient": "TikTok",
    "WebMediaGrabber": "直链媒体",
}


class EngineError(Exception):
    def __init__(self, message: str, status: int = 422, code: str = "parse_failed"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


class DownloadCancelled(Exception):
    pass


@dataclass
class EngineOptions:
    source: str = ""
    cookies: str = ""
    proxy: str = ""
    common_only: bool = False
    # 每个平台的登录 Cookie 互不通用：TikTok 的 Cookie 对红果无效，反之亦然。
    # 分开存，避免用户在一格 Cookie 里来回替换、结果下错平台。
    tiktok_cookies: str = ""
    hongguo_cookies: str = ""
    # 单任务内同时下载几集 / 单文件切成几条连接下载。0 表示用全局默认值。
    item_workers: int = 0
    range_connections: int = 0

    @property
    def cookie_tiktok(self) -> str:
        return self.tiktok_cookies or self.cookies

    @property
    def cookie_hongguo(self) -> str:
        return self.hongguo_cookies or self.cookies

    @classmethod
    def from_raw(cls, raw: dict[str, Any] | None) -> "EngineOptions":
        raw = raw or {}
        source = str(raw.get("source") or "").strip()
        cookies = str(raw.get("cookies") or "").strip()
        tiktok_cookies = str(raw.get("cookies_tiktok") or "").strip()
        hongguo_cookies = str(raw.get("cookies_hongguo") or "").strip()
        proxy = str(raw.get("proxy") or "").strip()
        common_only = bool(raw.get("common_only", False))
        if len(source) > 80 or (source and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", source)):
            raise EngineError("解析源名称不合法。", 400, "bad_request")
        if max(len(cookies), len(tiktok_cookies), len(hongguo_cookies)) > config.MAX_COOKIES_LENGTH:
            raise EngineError("Cookie 内容过长。", 400, "bad_request")
        if proxy:
            parsed = urlparse(proxy)
            if parsed.scheme not in ("http", "https") or not parsed.hostname or len(proxy) > 500:
                raise EngineError("代理地址仅支持 http:// 或 https:// 开头，例如 http://127.0.0.1:7890。", 400, "bad_request")
        return cls(
            source=source,
            cookies=cookies,
            proxy=proxy,
            common_only=common_only,
            tiktok_cookies=tiktok_cookies,
            hongguo_cookies=hongguo_cookies,
            item_workers=config.clamp_item_workers(raw.get("item_workers"), 0)
            if raw.get("item_workers") not in (None, "")
            else 0,
            range_connections=config.clamp_range_connections(raw.get("range_connections"), 0)
            if raw.get("range_connections") not in (None, "")
            else 0,
        )

    def fingerprint(self) -> str:
        import hashlib

        raw = json.dumps(
            [
                self.source,
                self.cookies,
                self.tiktok_cookies,
                self.hongguo_cookies,
                self.proxy,
                self.common_only,
            ],
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]


def _import_engine():
    global _ENGINE_READY
    if _ENGINE_READY:
        return
    with _ENGINE_LOCK:
        if _ENGINE_READY:
            return
        src = str(config.ENGINE_SRC_DIR)
        if src not in sys.path:
            sys.path.insert(0, src)
        # Importing the package registers every platform and common parser.
        import videodl as _videodl_pkg  # noqa: F401
        from videodl import videodl as _vd  # noqa: F401
        from videodl import modules as _modules  # noqa: F401
        _ENGINE_READY = True


def _vd():
    _import_engine()
    from videodl import videodl as vd

    return vd


def _modules():
    _import_engine()
    from videodl import modules as modules

    return modules


def extract_urls(text: str) -> list[str]:
    seen: set[str] = set()
    urls: list[str] = []
    for match in URL_RE.finditer(str(text or "")):
        url = match.group(0).rstrip(").,;:!?，。；：！？")
        if url and url not in seen:
            seen.add(url)
            urls.append(url)
    return urls


def validate_url(url: str) -> str:
    url = str(url or "").strip()
    if not url or len(url) > config.MAX_URL_LENGTH:
        raise EngineError("请输入有效的视频链接。", 400, "bad_request")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise EngineError("仅支持 http:// 或 https:// 开头的链接。", 400, "bad_request")
    return url


def _request_overrides(options: EngineOptions, source: str | None = None) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if options.proxy:
        proxies = {"http": options.proxy, "https": options.proxy}
        overrides["proxies"] = proxies
    return overrides


def _client_cfg(source: str, work_dir: Path, options: EngineOptions) -> dict[str, Any]:
    return {
        "type": source,
        "auto_set_proxies": False,
        "random_update_ua": False,
        "max_retries": 3,
        "maintain_session": False,
        "logger_handle": _modules().LoggerHandle(),
        "disable_print": True,
        "work_dir": str(work_dir),
        "freeproxy_settings": None,
        "default_search_cookies": {},
        "default_download_cookies": options.cookies or {},
        "default_parse_cookies": options.cookies or {},
    }


def _all_source_names() -> list[str]:
    modules = _modules()
    return list(modules.VideoClientBuilder.REGISTERED_MODULES.keys()) + list(
        modules.CommonVideoClientBuilder.REGISTERED_MODULES.keys()
    )


class _DirectMediaParser:
    """Adapter so WebMediaGrabber can be selected explicitly like any other source."""

    def __init__(self, options: EngineOptions):
        cfg = _client_cfg("WebMediaGrabber", config.PARSE_WORK_DIR, options)
        cfg.pop("type", None)
        self.grabber = _modules().WebMediaGrabber(**cfg)
        self.overrides = _request_overrides(options)

    def parsefromurl(self, url: str):
        return self.grabber.parsefromurl(url, request_overrides=self.overrides)


def _validate_source(options: EngineOptions) -> None:
    if not options.source:
        return
    names = set(_all_source_names())
    if options.source not in names and options.source != "WebMediaGrabber":
        raise EngineError(f"未找到解析源：{options.source}", 400, "bad_request")


def _make_parser(options: EngineOptions):
    vd = _vd()
    modules = _modules()
    _validate_source(options)
    if options.source == "WebMediaGrabber":
        return _DirectMediaParser(options)
    proxy = _request_overrides(options)
    if options.source:
        names = [options.source]
        cfg = {name: _client_cfg(name, config.PARSE_WORK_DIR, options) for name in names}
        overrides = {name: copy.deepcopy(proxy) for name in names}
        is_common = options.source in modules.CommonVideoClientBuilder.REGISTERED_MODULES
        return vd.VideoClient(
            allowed_video_sources=names,
            init_video_clients_cfg=cfg,
            requests_overrides=overrides,
            clients_threadings={name: 1 for name in names},
            apply_common_video_clients_only=is_common,
        )
    names = _all_source_names()
    cfg = {name: _client_cfg(name, config.PARSE_WORK_DIR, options) for name in names}
    overrides = {name: copy.deepcopy(proxy) for name in names + ["WebMediaGrabber"]}
    return vd.VideoClient(
        allowed_video_sources=names,
        init_video_clients_cfg=cfg,
        requests_overrides=overrides,
        clients_threadings={name: 1 for name in names + ["WebMediaGrabber"]},
    )


def _api_get(url: str, options: EngineOptions, params: dict[str, Any] | None = None, referer: str = "https://www.bilibili.com/") -> dict[str, Any]:
    headers = {"User-Agent": USER_AGENT, "Referer": referer, "Accept": "application/json, text/plain, */*"}
    if options.cookies:
        headers["Cookie"] = options.cookies
    kwargs: dict[str, Any] = {"headers": headers, "params": params, "timeout": 18}
    if options.proxy:
        kwargs["proxies"] = {"http": options.proxy, "https": options.proxy}
    resp = requests.get(url, **kwargs)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") not in (0, None):
        raise RuntimeError(data.get("message") or f"Bilibili API code {data.get('code')}")
    return data


def _resolve_short_url(url: str, options: EngineOptions) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host not in ("b23.tv", "bili2233.cn") and not tiktok.is_short_host(url) and not douyin.is_short_host(url):
        return url
    headers = {"User-Agent": USER_AGENT}
    kwargs: dict[str, Any] = {"headers": headers, "timeout": 10, "allow_redirects": True, "stream": True}
    if options.proxy:
        kwargs["proxies"] = {"http": options.proxy, "https": options.proxy}
    try:
        resp = requests.get(url, **kwargs)
        final_url = resp.url
        resp.close()
        return final_url
    except Exception:
        return url


def _bili_cover(url: str | None) -> str | None:
    if not url:
        return None
    url = str(url)
    if url.startswith("//"):
        url = "https:" + url
    return url if url.startswith(("http://", "https://")) else None


# TikTok 短剧接口不再下发剧集封面（video.cover / originCover 均为空串），
# 这里按「剧 ID + 集数」哈希生成固定的渐变封面，让封面墙看起来是有设计的，
# 而不是一整片坏掉的播放图标占位。同一部剧配色连贯，不同集之间有色相变化。
_COVER_PALETTES = (
    ("#123f36", "#2f8f7c"),
    ("#1b2f4a", "#3f6f9f"),
    ("#3a2233", "#8f5f7a"),
    ("#2c2a16", "#7d7a3a"),
    ("#1f2333", "#5a6390"),
    ("#33241c", "#8a5a3c"),
)


def _synthetic_cover(seed: str) -> str:
    digest = hashlib.sha256(str(seed).encode("utf-8")).digest()
    start, end = _COVER_PALETTES[digest[0] % len(_COVER_PALETTES)]
    angle = 20 + digest[1] % 40
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360">'
        f'<defs><linearGradient id="g" gradientTransform="rotate({angle})">'
        f'<stop offset="0" stop-color="{start}"/><stop offset="1" stop-color="{end}"/>'
        "</linearGradient></defs>"
        '<rect width="640" height="360" fill="url(#g)"/>'
        '<circle cx="470" cy="80" r="210" fill="#ffffff" opacity="0.06"/>'
        '<circle cx="150" cy="300" r="160" fill="#000000" opacity="0.10"/>'
        '<g fill="#ffffff" opacity="0.10">'
        '<rect x="0" y="252" width="640" height="2"/>'
        '<rect x="0" y="288" width="640" height="2"/>'
        "</g>"
        '<circle cx="320" cy="180" r="36" fill="#ffffff" opacity="0.14"/>'
        '<path d="M310 164 L346 180 L310 196 Z" fill="#ffffff" opacity="0.62"/>'
        "</svg>"
    )
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


def _collection_item(bvid: str, title: str, cover: str | None, duration: Any, index: int, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    try:
        dur = float(duration) if duration is not None else None
    except (TypeError, ValueError):
        dur = None
    item = {
        "bvid": bvid,
        "title": re.sub(r"\s+", " ", str(title or f"第 {index} 集")).strip(),
        "cover": _bili_cover(cover),
        "duration": dur,
        "page_url": f"https://www.bilibili.com/video/{bvid}",
        "source": "BilibiliVideoClient",
        "platform": "哔哩哔哩",
    }
    if extra:
        item.update(extra)
    return item


def _fetch_bili_season(mid: str, season_id: str, options: EngineOptions) -> tuple[str, list[dict[str, Any]], bool]:
    referer = f"https://space.bilibili.com/{mid}/lists/{season_id}"
    first = _api_get(
        "https://api.bilibili.com/x/polymer/web-space/seasons_archives_list",
        options,
        {
            "mid": mid,
            "season_id": season_id,
            "sort_reverse": "false",
            "page_num": 1,
            "page_size": 100,
        },
        referer,
    )
    data = first.get("data") or {}
    meta = data.get("meta") or {}
    title = str(meta.get("name") or meta.get("title") or f"哔哩哔哩合集 {season_id}")
    total = int(meta.get("total") or (data.get("page") or {}).get("total") or 0)
    archives = list(data.get("archives") or [])
    page = 2
    while len(archives) < min(total or config.MAX_COLLECTION_ITEMS, config.MAX_COLLECTION_ITEMS) and page <= 8:
        if total and len(archives) >= total:
            break
        resp = _api_get(
            "https://api.bilibili.com/x/polymer/web-space/seasons_archives_list",
            options,
            {
                "mid": mid,
                "season_id": season_id,
                "sort_reverse": "false",
                "page_num": page,
                "page_size": 100,
            },
            referer,
        )
        more = ((resp.get("data") or {}).get("archives")) or []
        if not more:
            break
        archives.extend(more)
        page += 1
    truncated = bool(total and total > config.MAX_COLLECTION_ITEMS)
    entries = [
        _collection_item(
            str(a.get("bvid") or ""),
            a.get("title") or "",
            a.get("cover") or a.get("pic"),
            a.get("duration"),
            i + 1,
            {"aid": a.get("aid")},
        )
        for i, a in enumerate(archives[: config.MAX_COLLECTION_ITEMS])
        if a.get("bvid")
    ]
    return title, entries, truncated


def _fetch_bili_series(mid: str, series_id: str, options: EngineOptions) -> tuple[str, list[dict[str, Any]], bool]:
    referer = f"https://space.bilibili.com/{mid}/channel/seriesdetail?sid={series_id}"
    archives: list[dict[str, Any]] = []
    title = f"哔哩哔哩系列 {series_id}"
    total = 0
    for page in range(1, 9):
        resp = _api_get(
            "https://api.bilibili.com/x/series/archives",
            options,
            {
                "mid": mid,
                "series_id": series_id,
                "only_normal": "true",
                "sort": "desc",
                "pn": page,
                "ps": 100,
            },
            referer,
        )
        data = resp.get("data") or {}
        if page == 1:
            meta = data.get("meta") or {}
            title = str(meta.get("name") or title)
            total = int((data.get("page") or {}).get("total") or 0)
        more = list(data.get("archives") or [])
        if not more:
            break
        archives.extend(more)
        if len(archives) >= min(total or config.MAX_COLLECTION_ITEMS, config.MAX_COLLECTION_ITEMS):
            break
    truncated = bool(total and total > config.MAX_COLLECTION_ITEMS)
    entries = [
        _collection_item(
            str(a.get("bvid") or ""),
            a.get("title") or "",
            a.get("cover") or a.get("pic"),
            a.get("duration"),
            i + 1,
        )
        for i, a in enumerate(archives[: config.MAX_COLLECTION_ITEMS])
        if a.get("bvid")
    ]
    return title, entries, truncated


def _fetch_bili_fav(mid: str, fid: str, options: EngineOptions) -> tuple[str, list[dict[str, Any]], bool]:
    referer = f"https://space.bilibili.com/{mid}/favlist?fid={fid}"
    entries: list[dict[str, Any]] = []
    title = f"哔哩哔哩收藏夹 {fid}"
    total = 0
    for page in range(1, 16):
        resp = _api_get(
            "https://api.bilibili.com/x/v3/fav/resource/list",
            options,
            {"media_id": fid, "pn": page, "ps": 20, "platform": "web"},
            referer,
        )
        data = resp.get("data") or {}
        info = data.get("info") or {}
        if page == 1:
            title = str(info.get("title") or title)
            total = int(info.get("media_count") or 0)
        medias = list(data.get("medias") or [])
        if not medias:
            break
        for media in medias:
            bvid = media.get("bvid")
            if not bvid:
                continue
            entries.append(
                _collection_item(
                    str(bvid),
                    media.get("title") or "",
                    media.get("cover"),
                    media.get("duration"),
                    len(entries) + 1,
                    {"aid": media.get("id")},
                )
            )
            if len(entries) >= config.MAX_COLLECTION_ITEMS:
                break
        if len(entries) >= config.MAX_COLLECTION_ITEMS or not data.get("has_more"):
            break
    truncated = bool(total and total > config.MAX_COLLECTION_ITEMS)
    return title, entries, truncated


def _resolve_collection(url: str, options: EngineOptions) -> dict[str, Any] | None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host not in ("space.bilibili.com", "www.bilibili.com", "m.bilibili.com", "bilibili.com"):
        return None
    query = parse_qs(parsed.query)
    path = parsed.path or ""

    mid = season_id = series_id = fav_id = None
    m = re.match(r"^/(\d+)/lists/(\d+)/?$", path)
    if m:
        mid, season_id = m.group(1), m.group(2)
        list_type = (query.get("type") or ["season"])[0].lower()
        if list_type == "series":
            series_id, season_id = season_id, None
    m = re.match(r"^/(\d+)/channel/collectiondetail/?$", path)
    if m:
        mid = m.group(1)
        season_id = (query.get("sid") or [None])[0]
    m = re.match(r"^/(\d+)/channel/seriesdetail/?$", path)
    if m:
        mid = m.group(1)
        series_id = (query.get("sid") or [None])[0]
    m = re.match(r"^/(\d+)/favlist/?$", path)
    if m:
        mid = m.group(1)
        fav_id = (query.get("fid") or [None])[0]
    if host.startswith("space.") and not mid:
        m = re.match(r"^/(\d+)/", path)
        if m:
            mid = m.group(1)

    if not mid or not any((season_id, series_id, fav_id)):
        return None

    try:
        if fav_id:
            title, entries, truncated = _fetch_bili_fav(mid, str(fav_id), options)
        elif series_id:
            title, entries, truncated = _fetch_bili_series(mid, str(series_id), options)
        else:
            title, entries, truncated = _fetch_bili_season(mid, str(season_id), options)
    except Exception as exc:
        raise EngineError(f"合集列表获取失败：{exc}。私密合集或收藏夹可能需要填写 Cookie。", 422, "collection_failed") from exc
    if not entries:
        raise EngineError("没有在这个合集里找到可下载的视频，可能是空列表、私密列表或链接已失效。", 422, "collection_empty")
    return {
        "title": title,
        "collection": True,
        "collection_title": title,
        "platform": "哔哩哔哩",
        "source": "BilibiliVideoClient",
        "entries": entries,
        "truncated": truncated,
        "total_hint": len(entries),
    }


def _safe_text(value: Any, fallback: str = "未命名视频") -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:300] or fallback


def _find_duration(value: Any, depth: int = 0) -> float | None:
    if depth > 4:
        return None
    if isinstance(value, dict):
        for key in ("duration", "timelength", "length"):
            candidate = value.get(key)
            if isinstance(candidate, (int, float)) and 0 < candidate < 60 * 60 * 24:
                if key == "timelength" and candidate > 10000:
                    return round(candidate / 1000, 2)
                return float(candidate)
        for key in ("x/web-interface/view", "data", "video_info", "arc", "page_info"):
            if key in value:
                found = _find_duration(value[key], depth + 1)
                if found:
                    return found
    elif isinstance(value, list) and value:
        return _find_duration(value[0], depth + 1)
    return None


def _video_meta(info: Any, index: int, fallback_title: str, page_url: str) -> dict[str, Any]:
    source = _safe_text(getattr(info, "source", "") or "videodl", "videodl")
    title = _safe_text(getattr(info, "title", "") or fallback_title or f"视频 {index + 1}", f"视频 {index + 1}")
    ext = re.sub(r"[^A-Za-z0-9]", "", str(getattr(info, "ext", "") or "mp4")).lower() or "mp4"
    cover = _bili_cover(getattr(info, "cover_url", None))
    duration = _find_duration(info.raw_data if isinstance(getattr(info, "raw_data", None), dict) else None)
    if duration is None:
        extra = getattr(info, "duration", None)
        if isinstance(extra, (int, float)):
            duration = float(extra)
    return {
        "title": title,
        "source": source,
        "platform": PLATFORM_NAMES.get(source, re.sub(r"VideoClient$", "", source) or "videodl"),
        "page_url": page_url,
        "ext": ext,
        "cover": cover,
        "duration": duration,
        "lazy": False,
    }


def _related_collection(infos: list[Any], options: EngineOptions) -> dict[str, Any] | None:
    for info in infos:
        raw = getattr(info, "raw_data", None)
        if not isinstance(raw, dict):
            continue
        view = ((raw.get("x/web-interface/view") or {}).get("data") or {}) if isinstance(raw.get("x/web-interface/view"), dict) else {}
        season = view.get("ugc_season") if isinstance(view, dict) else None
        if not isinstance(season, dict):
            continue
        episodes: list[dict[str, Any]] = []
        for section in season.get("sections") or []:
            if not isinstance(section, dict):
                continue
            for ep in section.get("episodes") or section.get("archives") or []:
                if not isinstance(ep, dict):
                    continue
                arc = ep.get("arc") if isinstance(ep.get("arc"), dict) else {}
                bvid = ep.get("bvid") or arc.get("bvid")
                if not bvid:
                    continue
                episodes.append(
                    {
                        "bvid": bvid,
                        "title": ep.get("title") or arc.get("title") or "",
                        "cover": arc.get("pic") or ep.get("cover"),
                        "duration": arc.get("duration") or ep.get("duration"),
                    }
                )
        if len(episodes) <= 1:
            continue
        season_id = season.get("id")
        mid = season.get("mid")
        if not season_id or not mid:
            continue
        return {
            "title": season.get("title") or "所属合集",
            "url": f"https://space.bilibili.com/{mid}/lists/{season_id}?type=season",
            "count": len(episodes),
            "episodes": episodes[: config.MAX_COLLECTION_ITEMS],
        }
    return None


def _cache_put(token: str, info: Any) -> None:
    now = time.time()
    with _CACHE_LOCK:
        _ITEM_CACHE[token] = (now + config.PARSE_CACHE_TTL, info)
        _ITEM_CACHE.move_to_end(token)
        while len(_ITEM_CACHE) > config.PARSE_CACHE_MAX:
            _ITEM_CACHE.popitem(last=False)


def _cache_get(token: str) -> Any | None:
    now = time.time()
    with _CACHE_LOCK:
        entry = _ITEM_CACHE.get(token)
        if not entry:
            return None
        expires, info = entry
        if expires < now:
            _ITEM_CACHE.pop(token, None)
            return None
        _ITEM_CACHE.move_to_end(token)
        return info


def _prune_cache() -> None:
    now = time.time()
    with _CACHE_LOCK:
        for token in [key for key, (expires, _) in _ITEM_CACHE.items() if expires < now]:
            _ITEM_CACHE.pop(token, None)


def _parse_tiktok_shortdrama(url: str, match: dict[str, str], options: EngineOptions, input_urls: list[str]) -> dict[str, Any]:
    try:
        catalog = tiktok.fetch_catalog(match["drama_id"], options)
    except tiktok.TikTokError as exc:
        raise EngineError(exc.message, 422, exc.code) from exc
    except Exception as exc:
        raise EngineError(f"TikTok 短剧目录获取失败：{exc}", 422, "tiktok_detail_failed") from exc
    items: list[dict[str, Any]] = []
    for episode in catalog["episodes"]:
        token = uuid.uuid4().hex
        items.append(
            {
                "id": token,
                "token": token,
                "title": episode["title"],
                "source": episode["source"],
                "platform": episode["platform"],
                "page_url": episode["page_url"],
                "ext": "mp4",
                "cover": episode.get("cover") or catalog.get("cover") or _synthetic_cover(f"{catalog['drama_id']}:{episode.get('episode')}"),
                "duration": episode.get("duration"),
                "lazy": True,
            }
        )
    warnings: list[str] = []
    if catalog.get("truncated"):
        warnings.append(
            f"该剧共 {catalog.get('total_expected') or '更多'} 集，当前最多展开前 {config.MAX_COLLECTION_ITEMS} 集。"
        )
    if catalog.get("missing"):
        shown = "、".join(str(n) for n in catalog["missing"][:12])
        warnings.append(f"目录中缺少第 {shown} 集，可能尚未上线或地区不可见。")
    if not options.cookie_tiktok:
        warnings.append("整剧目录已展开。TikTok 短剧播放需要登录：下载前请在「解析设置 → TikTok Cookie」粘贴已登录 TikTok 的浏览器 Cookie。")
    else:
        warnings.append("下载时将使用「解析设置」中已填写的 TikTok Cookie 获取每集播放地址；如提示登录失效，请重新复制 Cookie。")
    if len(input_urls) > 1:
        warnings.append("一次解析一个链接；其余链接将在输入框里按顺序继续解析。")
    # 真实总数优先用平台给的 totalEpisodeCount，绝不因为列表被安全阀截断而缩水。
    total_episodes = int(catalog.get("total_expected") or 0) or len(items)
    total_episodes = max(total_episodes, len(items))
    return {
        "input_url": input_urls[0],
        "url": url,
        "title": catalog["title"],
        "platform": "TikTok 短剧",
        "source": "TikTokShortDramaClient",
        "collection": len(items) > 1,
        "collection_title": catalog["title"],
        "items": items,
        "related_collection": None,
        "truncated": bool(catalog.get("truncated")),
        "requires_login": not bool(options.cookie_tiktok),
        "total_episodes": total_episodes,
        "loaded_episodes": len(items),
        "drama_id": catalog["drama_id"],
        "warnings": warnings,
    }


_HONGGOO_CLIENT = "HongguoShortDramaClient"
_HONGGOO_PLATFORM = "红果短剧"

_DOUYIN_CLIENT = "DouyinWebClient"
_DOUYIN_PLATFORM = "抖音"


def _douyin_payload(
    url: str,
    listing: dict[str, Any],
    options: EngineOptions,
    input_urls: list[str],
    kind: str,
) -> dict[str, Any]:
    """把抖音列表（主页 / 合集 / 短剧）统一成面板要的结构。"""
    items: list[dict[str, Any]] = []
    for entry in listing["items"]:
        token = uuid.uuid4().hex
        episode = entry.get("episode")
        title = entry["title"]
        if isinstance(episode, int) and episode > 0:
            title = f"第{episode:02d}集 {title}"[:110]
        items.append(
            {
                "id": token,
                "token": token,
                "title": title,
                "source": _DOUYIN_CLIENT,
                "platform": _DOUYIN_PLATFORM,
                "page_url": entry["page_url"],
                "ext": "mp4",
                "cover": entry.get("cover") or None,
                "duration": entry.get("duration"),
                "lazy": True,
                # jobs.py 只落库固定字段：作品 id 走 vid 列，集号走 episode 列。
                "vid": entry["aweme_id"],
                "episode": episode if isinstance(episode, int) else None,
            }
        )

    warnings: list[str] = []
    if kind == "series":
        warnings.append(
            f"已识别为抖音短剧，自动展开全部 {len(items)} 集；只要某一集的话，在下方取消勾选其余集数即可。"
        )
    if listing.get("truncated"):
        total = int(listing.get("total_count") or 0)
        reason = listing.get("reason")
        if reason == "timeout":
            warnings.append(
                f"作品较多，本次只取到 {len(items)} 条（抓取时间用完了）"
                + (f"，该主页共 {total} 条。" if total > len(items) else "。")
                + "再解析一次通常会接着往后取，或在「通用 Cookie」填好已登录 douyin.com 的 Cookie 后重试。"
            )
        elif total > len(items):
            # 页面滚到底了但总数对不上：抖音对未登录 / 低权重访问只放出前面一部分作品。
            warnings.append(
                f"该主页共 {total} 条作品，本次只取到 {len(items)} 条。"
                "抖音对未登录或权重较低的访问只放出一部分，"
                "在「解析设置 → 通用 Cookie」填好已登录 douyin.com 的 Cookie 后重新解析能取到更多。"
            )
        elif reason == "plateau":
            warnings.append(
                f"只取到 {len(items)} 条：页面已经滚到底，但平台说后面还有。"
                "这通常是未登录或访问被限流，在「解析设置 → 通用 Cookie」填好已登录 douyin.com 的 Cookie "
                "后重新解析会更完整。"
            )
        else:
            warnings.append(f"条目较多，本次只展开前 {len(items)} 条（已达到单次抓取上限）。")
    if listing.get("skipped_gallery"):
        warnings.append(f"其中 {listing['skipped_gallery']} 条是图文作品（没有 mp4 视频），已跳过。")
    if not str(getattr(options, "cookies", "") or "").strip():
        warnings.append(
            "列表是在本机浏览器里读出来的。如果内容显示不全、或打开页面时提示登录，"
            "请在「解析设置 → 通用 Cookie」粘贴已登录 douyin.com 的完整 Cookie 后重新解析。"
        )
    else:
        warnings.append("已使用「解析设置 → 通用 Cookie」里的抖音 Cookie 读取列表。")
    if len(input_urls) > 1:
        warnings.append("一次解析一个链接；其余链接将在输入框里按顺序继续解析。")

    return {
        "input_url": input_urls[0],
        "url": url,
        "title": listing["title"],
        "platform": _DOUYIN_PLATFORM,
        "source": _DOUYIN_CLIENT,
        "collection": len(items) > 1,
        "collection_title": listing["title"] if len(items) > 1 else None,
        "items": items,
        "related_collection": None,
        "truncated": bool(listing.get("truncated")),
        "requires_login": False,
        "total_episodes": max(int(listing.get("total_hint") or 0), len(items)),
        "loaded_episodes": len(items),
        "warnings": warnings,
    }


def _parse_douyin_listing(
    url: str, kind: dict[str, str], options: EngineOptions, input_urls: list[str]
) -> dict[str, Any]:
    """抖音主页 / 合集：用本机浏览器抓作品列表，下载时再逐条回单条视频链路。"""
    is_user = kind["kind"] == "user"
    target = "主页" if is_user else "合集"
    # 抖音列表不再按条数截断（原来主页借用 MAX_PROFILE_ITEMS=60，实际只出 61 条），
    # 这里只留一个安全阀，真正的收敛靠「滚到底 / has_more=0 / 时间预算」。
    limit = config.MAX_DOUYIN_LIST_ITEMS
    try:
        listing = douyin.fetch_listing(kind["kind"], kind["id"], options, limit)
    except douyin.DouyinError as exc:
        raise EngineError(exc.message, 422, exc.code) from exc
    except Exception as exc:
        raise EngineError(f"抖音{target}读取失败：{exc}", 422, "douyin_failed") from exc
    return _douyin_payload(url, listing, options, input_urls, kind="listing")


def _parse_douyin_series(
    url: str, series_id: str, options: EngineOptions, input_urls: list[str]
) -> dict[str, Any]:
    """短剧系列页：直接按 series_id 抓全集。"""
    try:
        listing = douyin.fetch_series(series_id, options, config.MAX_COLLECTION_ITEMS)
    except douyin.DouyinError as exc:
        raise EngineError(exc.message, 422, exc.code) from exc
    except Exception as exc:
        raise EngineError(f"抖音短剧读取失败：{exc}", 422, "douyin_failed") from exc
    return _douyin_payload(url, listing, options, input_urls, kind="series")


def _parse_douyin_video(
    url: str, aweme_id: str, options: EngineOptions, input_urls: list[str]
) -> dict[str, Any] | None:
    """单集视频：若它属于某部短剧，展开成全集；不是短剧返回 None 交回单条解析。"""
    try:
        listing = douyin.fetch_series_for_video(aweme_id, options, config.MAX_COLLECTION_ITEMS)
    except Exception:
        return None
    if not listing or len(listing.get("items") or []) < 2:
        return None
    return _douyin_payload(url, listing, options, input_urls, kind="series")



# ------------------------------------------------------------- 红果 App 通道
_APP_SESSION_LOCK = threading.Lock()
_APP_SESSION: "hongguo_app.HongguoAppSession | None" = None
_APP_SESSION_PROXY: str = ""


def _app_session(options: EngineOptions) -> hongguo_app.HongguoAppSession:
    """App 通道走匿名设备，和登录账号无关；设备注册一次就复用，省掉每集一次注册。"""
    global _APP_SESSION, _APP_SESSION_PROXY
    proxy = str(getattr(options, "proxy", "") or "").strip()
    with _APP_SESSION_LOCK:
        if _APP_SESSION is not None and _APP_SESSION_PROXY == proxy:
            return _APP_SESSION
        session = hongguo_app.HongguoAppSession(options)
        session.register()
        _APP_SESSION = session
        _APP_SESSION_PROXY = proxy
        return _APP_SESSION


def _cenc_key_hex(value: Any) -> str:
    """红果给的是 base64 的 16 字节 AES-128 密钥，ffmpeg 的 -decryption_key 要 32 位十六进制。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        raw = base64.b64decode(text, validate=True)
    except Exception:
        return ""
    return raw.hex() if len(raw) == 16 else ""


def _app_catalog(series_id: str, options: EngineOptions) -> dict[str, Any] | None:
    """用 App 接口取全量分集，整理成网页通道同构的目录；失败返回 None 交给网页通道兜底。"""
    try:
        detail = hongguo_app.app_detail(_app_session(options), series_id)
    except Exception as exc:
        logger.warning("红果 App 通道解析失败，将回落网页通道：%s", exc, exc_info=True)
        return None
    title = str(detail.get("title") or "").strip() or f"红果短剧 {series_id}"
    cover = detail.get("cover")
    description = str(detail.get("description") or "")
    episodes: list[dict[str, Any]] = []
    for chapter in detail.get("episodes") or []:
        number = int(chapter["index"])
        vid = str(chapter["vid"])
        episodes.append(
            {
                "episode": number,
                "title": f"第 {number:02d} 集 · {title}",
                "page_url": f"https://hongguoduanju.com/player/{series_id}/{vid}",
                "cover": chapter.get("cover") or cover,
                "duration": None,
                "vid": vid,
                "needs_login": False,
            }
        )
    if not episodes:
        return None
    return {
        "series_id": str(series_id),
        "title": title,
        "cover": cover,
        "description": description,
        "total": len(episodes),
        "playable": len(episodes),
        "unlock_all": True,
        "auth_state": "app",
        "channel": "app",
        "episodes": episodes,
    }


def _decrypt_cenc(path: Path, key_hex: str, progress_cb=None) -> Path:
    """CENC 加密的视频交给 ffmpeg 的 -decryption_key 解，解完原地替换原文件。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise EngineError(
            "这一集是 CENC 加密视频，解密需要 FFmpeg。请安装 FFmpeg 并确保 ffmpeg 在 PATH 中后重试。",
            422,
            "ffmpeg_missing",
        )
    if progress_cb:
        progress_cb(0.92, "正在解密视频")
    temp = path.with_name(f"{path.stem}.dec{path.suffix}")
    try:
        proc = subprocess.run(
            [ffmpeg, "-v", "error", "-y", "-decryption_key", key_hex, "-i", str(path), "-c", "copy", str(temp)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=900,
        )
    except Exception as exc:
        temp.unlink(missing_ok=True)
        raise EngineError(f"红果视频解密失败：{exc}", 422, "hongguo_decrypt_failed") from exc
    if proc.returncode != 0 or not temp.exists() or temp.stat().st_size <= 0:
        temp.unlink(missing_ok=True)
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        hint = lines[0][:200] if lines else "未知错误"
        raise EngineError(f"红果视频解密失败：{hint}", 422, "hongguo_decrypt_failed")
    path.unlink(missing_ok=True)
    temp.rename(path)
    if progress_cb:
        progress_cb(0.95, "解密完成")
    return path


def _parse_hongguo(url: str, match: dict[str, str], options: EngineOptions, input_urls: list[str]) -> dict[str, Any]:
    catalog = _app_catalog(match["series_id"], options)
    if catalog is None:
        try:
            catalog = hongguo.fetch_catalog(match["series_id"], options)
        except hongguo.HongguoError as exc:
            raise EngineError(exc.message, 422, exc.code) from exc
        except Exception as exc:
            raise EngineError(f"红果短剧目录获取失败：{exc}", 422, "hongguo_failed") from exc
        catalog["channel"] = "web"

    episodes = catalog["episodes"]
    items: list[dict[str, Any]] = []
    for ep in episodes:
        token = uuid.uuid4().hex
        items.append(
            {
                "id": token,
                "token": token,
                "title": ep["title"],
                "source": _HONGGOO_CLIENT,
                "platform": _HONGGOO_PLATFORM,
                "page_url": ep.get("page_url") or "",
                "ext": "mp4",
                "cover": ep.get("cover"),
                "duration": ep.get("duration"),
                "lazy": True,
                "episode": ep["episode"],
                "vid": ep.get("vid") or "",
                "series_id": catalog["series_id"],
                "needs_login": bool(ep.get("needs_login")),
            }
        )

    total = catalog["total"]
    playable = catalog["playable"]
    channel = str(catalog.get("channel") or "web")
    warnings: list[str] = []
    if channel == "app":
        warnings.append(
            f"已通过红果 App 通道读取全部 {total} 集：App 接口不受网页端「仅前几集」的限制，也不需要登录。"
            "视频是 CENC 加密的，下载完成后会自动用取流时拿到的密钥解密。"
        )
        if options.cookie_hongguo:
            warnings.append("红果 Cookie 这次没有用到：App 通道走的是匿名设备请求，与账号状态无关。")
    elif playable < total:
        if options.cookie_hongguo:
            diag = hongguo.diagnose_cookie(options.cookie_hongguo)
            if catalog.get("auth_state") == "authenticated" and catalog.get("unlock_all") is False:
                # 最常见、也最容易误判的一种：账号明明登录着，是平台把网页端的解锁开关关了。
                warnings.append(
                    f"已填写红果 Cookie，但这次仍只拿到 {playable}/{total} 集的分集 ID。"
                    "账号确实已经登录（页面标记 pcPlaybackAuthState=authenticated），"
                    "但红果把这个账号的「登录解锁全集」开关关掉了（pc_login_unlock_all_episodes=false），"
                    "所以网页端只放出前几集的分集 ID。这不是 Cookie 的问题，重新复制也没用——"
                    "红果这么做是在引导去 App（网页上会弹「App 免费高清看全集」的二维码）。"
                    "要整部剧只能换一个该开关仍为 true 的账号，或者在 App 里观看。"
                )
            elif diag["hint"]:
                warnings.append(f"已填写红果 Cookie，但这次仍只拿到 {playable}/{total} 集的分集 ID。{diag['hint']}")
            else:
                warnings.append(
                    f"已填写红果 Cookie，但这次仍只拿到 {playable}/{total} 集的分集 ID。"
                    "票据齐全，账号也确实被识别出来了（页面能读到登录用户），说明 Cookie 本身没问题，"
                    "是红果对这个账号只放开前几集的预览。常见原因是账号未完成实名认证、处在青少年模式，"
                    "或账号被风控限量。这种情况换 Cookie 没用，需要换一个已完成实名认证的账号来复制 Cookie。"
                )
        else:
            warnings.append(
                f"红果网页版仅前 {playable} 集可免登录播放，其余 {total - playable} 集需要红果账号登录；"
                f"整部剧共 {total} 集已全部列出，下载前请先在「解析设置 → 红果 Cookie」填写登录 Cookie。"
            )
    elif options.cookie_hongguo:
        diag = hongguo.diagnose_cookie(options.cookie_hongguo)
        ticket = f"（{diag['pairs']} 个字段，登录票据齐全）" if diag["ok"] else ""
        warnings.append(f"已使用红果 Cookie{ticket}，{total} 集全部可下载。")
    if catalog.get("description"):
        # Keep the description out of the item list; it is only useful as context.
        pass
    if len(input_urls) > 1:
        warnings.append("一次解析一个链接；其余链接将在输入框里按顺序继续解析。")

    return {
        "input_url": input_urls[0],
        "url": url,
        "title": catalog["title"],
        "cover": catalog.get("cover"),
        "platform": _HONGGOO_PLATFORM,
        "source": _HONGGOO_CLIENT,
        "collection": len(items) > 1,
        "collection_title": catalog["title"] if len(items) > 1 else None,
        "items": items,
        "related_collection": None,
        "truncated": False,
        "requires_login": channel != "app" and playable < total,
        "total_episodes": total,
        "loaded_episodes": len(items),
        "playable_episodes": playable,
        "drama_id": catalog["series_id"],
        "warnings": warnings,
    }


def _parse_hongguo_share(url: str, options: EngineOptions, input_urls: list[str]) -> dict[str, Any]:
    """手机分享链接（novelquickapp.com）：先把 video_id 挖出来当 series_id，再走常规红果解析。"""
    try:
        series_id = hongguo.resolve_share_series_id(url, options)
    except hongguo.HongguoError as exc:
        raise EngineError(exc.message, 422, exc.code) from exc
    if not series_id:
        raise EngineError("这个红果分享链接里没有找到剧集信息。", 422, "hongguo_share_unsupported")
    result = _parse_hongguo(url, {"series_id": series_id, "vid": ""}, options, input_urls)
    result.setdefault("warnings", []).append(
        "已识别为红果手机分享链接：用分享里的剧集 id 直接读取了整部剧，分集顺序与 App 内一致。"
    )
    return result


def _run_with_timeout(fn, timeout: float, code: str, message: str) -> Any:
    """Run fn in a daemon thread and fail fast instead of hanging the request forever."""
    result: dict[str, Any] = {}
    def target() -> None:
        try:
            result["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller thread
            result["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise EngineError(message, 504, code)
    if "error" in result:
        exc = result["error"]
        if isinstance(exc, EngineError):
            raise exc
        if isinstance(exc, Exception):
            raise EngineError(f"解析失败：{exc}", 422, "parse_failed") from exc
        raise EngineError("解析过程中出现异常，请重试。", 500, "internal_error")
    return result.get("value")


def _parse_tiktok_video(url: str, kind: dict[str, str], options: EngineOptions, input_urls: list[str]) -> dict[str, Any]:
    video_id = str(kind.get("video_id") or "")
    if not video_id:
        raise EngineError("这个 TikTok 视频链接里没有识别到视频 ID，请重新复制链接。", 422, "tiktok_bad_url")
    user = str(kind.get("user") or "")
    page_url = f"https://www.tiktok.com/{'@' + user + '/' if user else ''}video/{video_id}?item_id={video_id}"
    warnings = []
    if not options.cookie_tiktok:
        warnings.append("TikTok 视频下载通常需要登录：下载前请在「解析设置 → TikTok Cookie」粘贴已登录 TikTok 的浏览器 Cookie。")
    else:
        warnings.append("下载时将使用「解析设置」中已填写的 TikTok Cookie 获取播放地址；如提示登录失效，请重新复制 Cookie。")
    warnings.append("标题与封面会在下载时读取，这里先显示占位名称。")
    return {
        "input_url": input_urls[0],
        "url": url,
        "title": f"TikTok 视频 {video_id}",
        "platform": "TikTok",
        "source": "TikTokVideoClient",
        "collection": False,
        "collection_title": None,
        "items": [
            {
                "id": video_id,
                "token": uuid.uuid4().hex,
                "title": f"TikTok 视频 {video_id}",
                "source": "TikTokVideoClient",
                "platform": "TikTok",
                "page_url": page_url,
                "ext": "mp4",
                "cover": _synthetic_cover(video_id),
                "duration": None,
                "lazy": True,
                "video_id": video_id,
            }
        ],
        "related_collection": None,
        "truncated": False,
        "requires_login": not bool(options.cookie_tiktok),
        "warnings": warnings,
    }


def _parse_tiktok_profile(url: str, kind: dict[str, str], options: EngineOptions, input_urls: list[str]) -> dict[str, Any]:
    username = str(kind.get("user") or "").strip()
    if not username:
        raise EngineError("这个 TikTok 主页链接里没有识别到账号名，请重新复制链接。", 422, "tiktok_bad_url")
    try:
        listing = tiktok.fetch_profile_videos(username, options, limit=config.MAX_PROFILE_ITEMS)
    except tiktok.TikTokError as exc:
        raise EngineError(exc.message, 422, exc.code) from exc
    videos = listing["items"]
    items: list[dict[str, Any]] = []
    for video in videos:
        video_id = str(video["video_id"])
        items.append(
            {
                "id": video_id,
                "token": uuid.uuid4().hex,
                "title": video.get("title") or f"TikTok 视频 {video_id}",
                "source": "TikTokVideoClient",
                "platform": "TikTok",
                "page_url": f"{video['page_url']}?item_id={video_id}",
                "ext": "mp4",
                "cover": video.get("cover") or None,
                "duration": None,
                "lazy": True,
                "video_id": video_id,
            }
        )
    title = f"{listing.get('nickname') or username} 的 TikTok 主页"
    warnings: list[str] = []
    if listing.get("truncated"):
        warnings.append(f"主页视频较多，当前只展开前 {len(items)} 条。")
    if not options.cookie_tiktok:
        warnings.append("视频列表已展开。TikTok 播放地址通常需要登录：下载前请在「解析设置 → TikTok Cookie」粘贴已登录 TikTok 的浏览器 Cookie。")
    else:
        warnings.append("下载时将使用「解析设置」中已填写的 TikTok Cookie 获取每条视频的播放地址。")
    return {
        "input_url": input_urls[0],
        "url": url,
        "title": title,
        "platform": "TikTok",
        "source": "TikTokVideoClient",
        "collection": len(items) > 1,
        "collection_title": title,
        "items": items,
        "related_collection": None,
        "truncated": bool(listing.get("truncated")),
        "requires_login": not bool(options.cookie_tiktok),
        "profile_username": username,
        "warnings": warnings,
    }


def parse_url(text: str, raw_options: dict[str, Any] | None = None) -> dict[str, Any]:
    """Parse one URL (or the first URL in pasted text) and return UI metadata."""
    options = EngineOptions.from_raw(raw_options)
    urls = extract_urls(text)
    if not urls:
        raise EngineError("没有识别到链接，请粘贴以 http:// 或 https:// 开头的视频地址。", 400, "bad_request")
    url = validate_url(urls[0])
    url = _resolve_short_url(url, options)
    if tiktok.is_tiktok_url(url):
        kind = tiktok.classify_url(url)
        if kind["kind"] == "drama":
            return _parse_tiktok_shortdrama(url, kind, options, urls)
        if kind["kind"] == "video":
            return _run_with_timeout(
                lambda: _parse_tiktok_video(url, kind, options, urls),
                config.PARSE_TIMEOUT,
                "parse_timeout",
                "解析超时：TikTok 没有在这段时间内返回结果，请稍后重试或直接粘贴单条视频链接。",
            )
        if kind["kind"] == "profile":
            return _run_with_timeout(
                lambda: _parse_tiktok_profile(url, kind, options, urls),
                config.PARSE_TIMEOUT,
                "parse_timeout",
                "解析超时：读取 TikTok 主页用了太久（网络慢、页面需要验证，或视频过多）。请稍后重试，或在「解析设置」填写 Cookie 后重试。",
            )
        raise EngineError(
            "这个 TikTok 链接不是单条视频，也不是短剧或作者主页，暂时无法解析。请粘贴单条视频链接（/@账号/video/…）"
            "、短剧链接（/shortdrama/episode/…），或作者主页链接（/@账号）。",
            422,
            "tiktok_unsupported",
        )
    shortdrama = tiktok.match_shortdrama_url(url)
    if shortdrama:
        return _parse_tiktok_shortdrama(url, shortdrama, options, urls)
    # 手机 App 分享链接（novelquickapp.com）：短链要跟一次 302，放在红果正片匹配之前。
    if hongguo.is_share_url(url):
        return _run_with_timeout(
            lambda: _parse_hongguo_share(url, options, urls),
            config.PARSE_TIMEOUT,
            "parse_timeout",
            "解析超时：展开红果分享链接用了太久，请稍后重试。",
        )
    hongguo_match = hongguo.match_url(url)
    if hongguo_match:
        return _run_with_timeout(
            lambda: _parse_hongguo(url, hongguo_match, options, urls),
            config.PARSE_TIMEOUT,
            "parse_timeout",
            "解析超时：读取红果短剧目录用了太久，请稍后重试。",
        )
    # 抖音：主页 / 合集 / 短剧都要靠浏览器读接口；单条视频继续走引擎的 share 页解析。
    douyin_kind = douyin.classify_url(url)
    if douyin_kind["kind"] in ("user", "collection"):
        return _run_with_timeout(
            lambda: _parse_douyin_listing(url, douyin_kind, options, urls),
            # 抖音列表靠滚动触发翻页，抓取预算比通用解析超时更长，否则作品一多就被掐断。
            config.DOUYIN_LIST_TIMEOUT,
            "parse_timeout",
            "解析超时：读取抖音"
            + ("主页" if douyin_kind["kind"] == "user" else "合集")
            + "用了太久（作品多、网络慢，或页面弹出了安全验证）。请稍后重试，"
            "或在「解析设置 → 通用 Cookie」填写已登录 douyin.com 的 Cookie。",
        )
    if douyin_kind["kind"] == "series":
        return _run_with_timeout(
            lambda: _parse_douyin_series(url, douyin_kind["id"], options, urls),
            config.DOUYIN_LIST_TIMEOUT,
            "parse_timeout",
            "解析超时：读取抖音短剧剧集列表用了太久，请稍后重试。",
        )
    if douyin_kind["kind"] == "video":
        # 抖音短剧是按「集」发布的，粘来的往往只是某一集；能展开成全集才是用户要的。
        # 探测失败或超时都不算错，退回普通单条视频解析。
        try:
            expanded = _run_with_timeout(
                lambda: _parse_douyin_video(url, douyin_kind["id"], options, urls),
                config.PARSE_TIMEOUT,
                "parse_timeout",
                "展开抖音短剧用了太久，请稍后重试。",
            )
        except EngineError:
            expanded = None
        if expanded:
            return expanded
    if douyin_kind["kind"] in ("note", "music"):
        raise EngineError(
            "这种抖音链接暂时不支持：图集（/note/）与音乐合集（/music/）没有直接的 mp4 视频流。"
            "请粘贴单条作品链接（/video/…）、作者主页（/user/…）、合集链接（/collection/…）"
            "或短剧页（/series/…）。",
            422,
            "douyin_unsupported",
        )
    collection = _resolve_collection(url, options)

    cached_items: list[tuple[dict[str, Any], Any | None]] = []
    related = None
    truncated = False
    if collection:
        group_title = collection["title"]
        for idx, entry in enumerate(collection["entries"]):
            meta = {
                "title": entry["title"],
                "source": entry["source"],
                "platform": entry["platform"],
                "page_url": entry["page_url"],
                "ext": "mp4",
                "cover": entry.get("cover"),
                "duration": entry.get("duration"),
                "lazy": True,
            }
            cached_items.append((meta, None))
        truncated = bool(collection.get("truncated"))
    else:
        parser = _make_parser(options)
        infos = _run_with_timeout(
            lambda: parser.parsefromurl(url) or [],
            config.PARSE_TIMEOUT_GENERIC,
            "parse_timeout",
            "解析超时：这个平台没有在限定时间内返回结果，链接可能不可用，或需要登录 Cookie。可以换一个解析来源再试。",
        )
        infos = infos or []
        valid = [info for info in infos if getattr(info, "with_valid_download_url", False)]
        if not valid:
            errors = [str(getattr(info, "err_msg", "") or "") for info in infos if getattr(info, "err_msg", "")]
            hint = errors[0][:240] if errors else "解析器没有返回可下载地址，链接可能失效、需要登录 Cookie，或平台解析接口暂时不可用。"
            raise EngineError(f"解析失败：{hint}", 422, "parse_failed")
        first_meta = _video_meta(valid[0], 0, "视频", url)
        group_title = first_meta["title"]
        raw = getattr(valid[0], "raw_data", None)
        if isinstance(raw, dict):
            view = raw.get("x/web-interface/view")
            if isinstance(view, dict) and isinstance(view.get("data"), dict):
                vdata = view["data"]
                if vdata.get("title"):
                    group_title = _safe_text(vdata["title"], group_title)
                if len(valid) > 1 and vdata.get("title"):
                    group_title = _safe_text(vdata["title"], group_title)
        for idx, info in enumerate(valid):
            meta = _video_meta(info, idx, group_title, url)
            # Bilibili multi-P pages have their own titles already; keep engine titles.
            cached_items.append((meta, info))
        related = _related_collection(valid, options)

    result_items: list[dict[str, Any]] = []
    for meta, info in cached_items:
        token = uuid.uuid4().hex
        item = dict(meta)
        item["id"] = token
        item["token"] = token
        result_items.append(item)
        if info is not None:
            _cache_put(token, info)

    response = {
        "input_url": urls[0],
        "url": url,
        "title": group_title,
        "platform": result_items[0]["platform"] if result_items else "videodl",
        "source": result_items[0]["source"] if result_items else "",
        "collection": len(result_items) > 1,
        "collection_title": group_title if len(result_items) > 1 else None,
        "items": result_items,
        "related_collection": related,
        "truncated": truncated,
        # 合集的总集数取平台给出的 count，避免列表被安全阀截断后总数跟着缩水。
        "total_episodes": max(int((collection or {}).get("count") or 0), len(result_items)),
        "loaded_episodes": len(result_items),
        "warnings": [],
    }
    if truncated:
        response["warnings"].append(f"合集内容超过 {config.MAX_COLLECTION_ITEMS} 集，仅展示前 {config.MAX_COLLECTION_ITEMS} 集。")
    if len(urls) > 1:
        response["warnings"].append("一次解析一个链接；其余链接将在输入框里按顺序继续解析。")
    return response


def resolve_lazy_info(item: dict[str, Any], options: EngineOptions, work_dir: Path) -> Any:
    """Resolve one collection entry into a full VideoInfo at download time."""
    cached = _cache_get(item.get("token", ""))
    if cached is not None:
        return copy.deepcopy(cached)
    page_url = validate_url(item.get("page_url") or "")
    source_override = options.source
    if source_override and source_override != "BilibiliVideoClient":
        # The user explicitly chose another parser; respect it.
        pass
    elif item.get("source"):
        options = EngineOptions(
            source=item["source"],
            cookies=options.cookies,
            tiktok_cookies=options.tiktok_cookies,
            hongguo_cookies=options.hongguo_cookies,
            proxy=options.proxy,
            common_only=False,
        )
    parser = _make_parser(options)
    try:
        infos = parser.parsefromurl(page_url) or []
    except Exception as exc:
        raise EngineError(f"解析分集失败：{exc}", 422, "parse_failed") from exc
    valid = [info for info in infos if getattr(info, "with_valid_download_url", False)]
    if not valid:
        raise EngineError("解析分集失败：没有拿到可下载地址，可能需要 Cookie 或该分集已失效。", 422, "parse_failed")
    # A collection entry URL points to one BV; take the first valid result.
    return copy.deepcopy(valid[0])


class LazyResolver:
    """Per-job resolver. Keeps one logged-in browser session for TikTok short-drama episodes."""

    def __init__(self, options: EngineOptions):
        self.options = options
        self._tiktok_session: tiktok.TikTokPlaybackSession | None = None
        self._hongguo_catalogs: dict[str, dict[str, Any]] = {}
        # 只有 TikTok 的取流依赖一个共享的登录会话，必须串行；
        # 红果 / 抖音 每集都是独立请求（App 会话本身已全局复用），
        # 以前用同一把大锁把它们也排成队，三集光取流就多花 2~3 秒。
        self._tiktok_lock = threading.Lock()

    def resolve(self, item: dict[str, Any], work_dir: Path) -> Any:
        if item.get("source") in ("TikTokShortDramaClient", "TikTokVideoClient"):
            with self._tiktok_lock:
                return self._resolve_locked(item, work_dir)
        return self._resolve_locked(item, work_dir)

    def _resolve_locked(self, item: dict[str, Any], work_dir: Path) -> Any:
        if item.get("source") == "TikTokShortDramaClient":
            return self._resolve_tiktok(item, work_dir)
        if item.get("source") == "TikTokVideoClient":
            return self._resolve_tiktok_video(item, work_dir)
        if item.get("source") == _HONGGOO_CLIENT:
            return self._resolve_hongguo(item, work_dir)
        if item.get("source") == _DOUYIN_CLIENT:
            return self._resolve_douyin(item, work_dir)
        return resolve_lazy_info(item, self.options, work_dir)

    def _resolve_tiktok_video(self, item: dict[str, Any], work_dir: Path) -> Any:
        video_id = str(item.get("video_id") or "")
        page_url = str(item.get("page_url") or "")
        if not video_id:
            match = tiktok.VIDEO_RE.match(page_url) or tiktok.EMBED_RE.match(page_url)
            if match:
                video_id = match.group("video_id")
        if not video_id:
            raise EngineError("TikTok 条目缺少视频 ID，请重新解析链接。", 422, "tiktok_bad_item")
        if self._tiktok_session is None:
            self._tiktok_session = tiktok.TikTokPlaybackSession(self.options)
        try:
            data = self._tiktok_session.resolve_episode({**item, "item_id": video_id, "page_url": page_url})
        except tiktok.TikTokError as exc:
            raise EngineError(exc.message, 422, exc.code) from exc
        VideoInfo = _modules().VideoInfo
        episode_url = page_url or data.get("page_url") or "https://www.tiktok.com/"
        # TikTok 的 CDN 对缺少登录 Cookie 的请求直接返回 403，只带 Referer 不够。
        headers = {"User-Agent": USER_AGENT, "Referer": episode_url}
        if self.options.cookie_tiktok:
            headers["Cookie"] = self.options.cookie_tiktok
        info = VideoInfo(
            source="WebMediaGrabber",
            title=item.get("title") or data.get("title") or f"TikTok 视频 {video_id}",
            download_url=data["download_url"],
            ext="mp4",
            save_path=str(Path(work_dir) / f"{video_id}.mp4"),
            identifier=video_id,
            cover_url=item.get("cover") or data.get("cover"),
            default_download_headers=headers,
            download_with_ffmpeg=False,
            enable_nm3u8dlre=False,
            download_with_aria2c=False,
        )
        info.duration = data.get("duration") or item.get("duration")
        info.tiktok_video_id = video_id
        info.playback_urls = data.get("playback_urls") or []
        return info

    def _resolve_tiktok(self, item: dict[str, Any], work_dir: Path) -> Any:
        page_url = str(item.get("page_url") or "")
        query = parse_qs(urlparse(page_url).query)
        item_id = (query.get("item_id") or [""])[0]
        if not item_id:
            raise EngineError("短剧条目缺少视频 ID，请重新解析整部短剧。", 422, "tiktok_bad_item")
        if self._tiktok_session is None:
            self._tiktok_session = tiktok.TikTokPlaybackSession(self.options)
        try:
            data = self._tiktok_session.resolve_episode({**item, "item_id": item_id})
        except tiktok.TikTokError as exc:
            raise EngineError(exc.message, 422, exc.code) from exc
        VideoInfo = _modules().VideoInfo
        episode_url = item.get("page_url") or data.get("page_url") or "https://www.tiktok.com/"
        # 同上：短剧 CDN 必须带登录 Cookie，否则 403 导致下载器产不出文件。
        headers = {"User-Agent": USER_AGENT, "Referer": episode_url}
        if self.options.cookie_tiktok:
            headers["Cookie"] = self.options.cookie_tiktok
        info = VideoInfo(
            source="WebMediaGrabber",
            title=item.get("title") or data.get("title") or "TikTok 短剧",
            download_url=data["download_url"],
            ext="mp4",
            save_path=str(Path(work_dir) / f"{data.get('item_id') or uuid.uuid4().hex}.mp4"),
            identifier=str(data.get("item_id") or ""),
            cover_url=item.get("cover") or data.get("cover"),
            default_download_headers=headers,
            download_with_ffmpeg=False,
            enable_nm3u8dlre=False,
            download_with_aria2c=False,
        )
        info.duration = data.get("duration") or item.get("duration")
        info.tiktok_episode = item.get("episode")
        info.playback_urls = data.get("playback_urls") or []
        return info

    def _lookup_hongguo_vid(self, item: dict[str, Any], series_id: str = "") -> str:
        """Re-fetch the Hongguo catalog with the Hongguo cookie and look up one episode."""
        series_id = series_id or str(item.get("series_id") or "").strip()
        if not series_id or not self.options.cookie_hongguo:
            return ""
        try:
            episode = int(item.get("episode") or 0)
        except (TypeError, ValueError):
            episode = 0
        if episode <= 0:
            return ""
        catalog = self._hongguo_catalogs.get(series_id)
        if catalog is None:
            try:
                catalog = hongguo.fetch_catalog(series_id, self.options)
            except hongguo.HongguoError:
                catalog = {"episodes": []}
            self._hongguo_catalogs[series_id] = catalog
        for ep in catalog.get("episodes") or []:
            if ep.get("episode") == episode:
                return str(ep.get("vid") or "")
        return ""

    def _resolve_hongguo(self, item: dict[str, Any], work_dir: Path) -> Any:
        page_url = str(item.get("page_url") or "")
        series_id = str(item.get("series_id") or "").strip() or hongguo.series_id_from_url(page_url)
        # The job payload may only carry page_url; the媒体 id is always derivable from it,
        # so parse it back instead of failing when vid/episode columns are absent.
        vid = str(item.get("vid") or "").strip() or hongguo.extract_vid(page_url)
        if not vid:
            vid = self._lookup_hongguo_vid(item, series_id)
        if not vid:
            has_cookie = bool(self.options.cookie_hongguo)
            raise EngineError(
                "这一集拿不到分集媒体 ID：红果网页版对未登录访客只在页面里公开前几集的分集 ID，"
                "其余集数要登录后才拿得到。请在浏览器登录 hongguoduanju.com，把红果站的完整 Cookie 填到"
                "「解析设置 → 红果 Cookie」后重新解析该链接。"
                + ("当前下载任务里的红果 Cookie 没有换来更多集数，可能复制时漏了 sessionid 或登录已失效。"
                   if has_cookie else ""),
                422,
                "hongguo_login_required",
            )
        # 先走 App 通道：网页端对深层分集拿不到地址，App 接口会同时给出地址和 CENC 密钥。
        app_media: dict[str, Any] | None = None
        try:
            app_media = hongguo_app.app_media(_app_session(self.options), vid)
        except Exception:
            app_media = None
        cenc_key = ""
        if app_media and str(app_media.get("url") or "").strip():
            download_url = str(app_media["url"])
            referer = str(app_media.get("referer") or hongguo_app.MEDIA_REFERER)
            headers = {"User-Agent": hongguo_app.PLAYER_USER_AGENT, "Referer": referer}
            cenc_key = _cenc_key_hex(app_media.get("cencKey"))
        else:
            download_url = (
                hongguo.resolve_media_url(vid, series_id, self.options)
                or hongguo.media_url(vid)
            )
            if not page_url:
                page_url = f"https://hongguoduanju.com/player/{series_id}/{vid}"
            headers = {"User-Agent": USER_AGENT, "Referer": page_url}
        VideoInfo = _modules().VideoInfo
        info = VideoInfo(
            source="WebMediaGrabber",
            title=item.get("title") or f"红果短剧 {vid}",
            download_url=download_url,
            ext="mp4",
            save_path=str(Path(work_dir) / f"{vid}.mp4"),
            identifier=vid,
            cover_url=item.get("cover"),
            default_download_headers=headers,
            download_with_ffmpeg=False,
            enable_nm3u8dlre=False,
            download_with_aria2c=False,
        )
        info.duration = item.get("duration")
        info.hongguo_episode = item.get("episode")
        # 空字符串表示明文；非空时 download_one 会在落盘后调用 ffmpeg 解密。
        info.cenc_key = cenc_key
        return info

    def _resolve_douyin(self, item: dict[str, Any], work_dir: Path) -> Any:
        """主页 / 合集里的单条作品：先走引擎的 share 页解析，失败再回浏览器读详情接口。"""
        page_url = str(item.get("page_url") or "")
        vid = str(item.get("vid") or "").strip()
        if not page_url and vid:
            page_url = f"https://www.douyin.com/video/{vid}"
        if not page_url.startswith(("http://", "https://")):
            raise EngineError("抖音条目缺少作品链接，请重新解析链接。", 422, "douyin_bad_item")
        opts = EngineOptions(
            source="DouyinVideoClient",
            cookies=self.options.cookies,
            tiktok_cookies=self.options.tiktok_cookies,
            hongguo_cookies=self.options.hongguo_cookies,
            proxy=self.options.proxy,
            common_only=False,
        )
        infos: list[Any] = []
        try:
            infos = _make_parser(opts).parsefromurl(page_url) or []
        except Exception as exc:
            infos = []
            last_error = exc
        else:
            last_error = None
        valid = [info for info in infos if getattr(info, "with_valid_download_url", False)]
        if valid:
            info = copy.deepcopy(valid[0])
            if item.get("title"):
                info.title = item["title"]
            if item.get("cover"):
                info.cover_url = item["cover"]
            if item.get("duration"):
                info.duration = item["duration"]
            return info
        # share 页偶尔不给 ROUTER_DATA（风控或页面改版），退回浏览器读作品详情接口。
        fresh = ""
        try:
            fresh = douyin.resolve_video_url(page_url, self.options)
        except Exception:
            fresh = ""
        if not fresh:
            errors = [str(getattr(i, "err_msg", "") or "") for i in infos if getattr(i, "err_msg", "")]
            hint = errors[0][:200] if errors else str(last_error or "")[:200]
            raise EngineError(
                f"抖音作品解析失败：{hint or '没有拿到可下载地址，作品可能已删除或需要登录。'}",
                422,
                "douyin_video_failed",
            )
        VideoInfo = _modules().VideoInfo
        headers = {"User-Agent": USER_AGENT, "Referer": page_url}
        if self.options.cookies:
            headers["Cookie"] = self.options.cookies
        info = VideoInfo(
            source="WebMediaGrabber",
            title=item.get("title") or f"抖音视频 {vid or uuid.uuid4().hex}",
            download_url=fresh,
            ext="mp4",
            save_path=str(Path(work_dir) / f"{vid or uuid.uuid4().hex}.mp4"),
            identifier=vid,
            cover_url=item.get("cover"),
            default_download_headers=headers,
            download_with_ffmpeg=False,
            enable_nm3u8dlre=False,
            download_with_aria2c=False,
        )
        info.duration = item.get("duration")
        return info

    def close(self) -> None:
        if self._tiktok_session is not None:
            try:
                self._tiktok_session.close()
            finally:
                self._tiktok_session = None


def _make_download_client(source: str, cfg: dict[str, Any]):
    modules = _modules()
    if source == "WebMediaGrabber":
        local_cfg = dict(cfg)
        local_cfg.pop("type", None)
        return modules.WebMediaGrabber(**local_cfg)
    if source in modules.VideoClientBuilder.REGISTERED_MODULES:
        return modules.BuildVideoClient(module_cfg=cfg)
    if source in modules.CommonVideoClientBuilder.REGISTERED_MODULES:
        return modules.BuildCommonVideoClient(module_cfg=cfg)
    raise EngineError(f"找不到下载器：{source}", 422, "download_failed")


def _head_size(info: Any, options: EngineOptions) -> int | None:
    """Best-effort expected size for progress reporting only."""
    total = 0
    urls: list[tuple[str, Any]] = []
    if isinstance(getattr(info, "download_url", None), str) and str(info.download_url).startswith(("http://", "https://")):
        if str(getattr(info, "ext", "")).lower() not in ("m3u8", "m3u", "mpd"):
            urls.append((str(info.download_url), getattr(info, "default_download_headers", None)))
    audio_url = getattr(info, "audio_download_url", None)
    if isinstance(audio_url, str) and audio_url.startswith(("http://", "https://")):
        urls.append((str(audio_url), getattr(info, "default_audio_download_headers", None)))
    if not urls:
        return None
    for url, headers in urls:
        try:
            h = dict(headers or {})
            h.setdefault("User-Agent", USER_AGENT)
            if options.cookies:
                h.setdefault("Cookie", options.cookies)
            kwargs: dict[str, Any] = {"headers": h, "timeout": 5, "allow_redirects": True, "stream": True}
            if options.proxy:
                kwargs["proxies"] = {"http": options.proxy, "https": options.proxy}
            resp = requests.head(url, **kwargs)
            length = int(resp.headers.get("Content-Length") or 0)
            if not length:
                h["Range"] = "bytes=0-0"
                resp.close()
                resp = requests.get(url, headers=h, timeout=5, allow_redirects=True, stream=True, **({"proxies": kwargs["proxies"]} if options.proxy else {}))
                content_range = resp.headers.get("Content-Range") or ""
                m = re.search(r"/(\d+)$", content_range)
                length = int(m.group(1)) if m else int(resp.headers.get("Content-Length") or 0)
            resp.close()
            if length > 0:
                total += length
        except Exception:
            return None
    return total or None


def _directory_size(directory: Path) -> int:
    total = 0
    try:
        for path in directory.rglob("*"):
            if path.is_file():
                try:
                    total += path.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


_FAST_FETCH_EXTS = {"mp4", "m4v", "mov", "ts", "mkv", "flv"}


def _can_fast_fetch(info: Any, url: str) -> bool:
    """判断这一项能否走分片并行下载。

    只对「单条 http 直链 + 不需要二次合并」的普通视频生效；HLS、分离音轨、
    ffmpeg / aria2c 专线都留给 videodl 自己处理。
    """
    if not url.startswith(("http://", "https://")):
        return False
    if getattr(info, "audio_save_path", ""):
        return False
    if getattr(info, "download_with_ffmpeg", False) or getattr(info, "download_with_aria2c", False):
        return False
    if getattr(info, "enable_nm3u8dlre", False):
        return False
    path_part = url.split("?", 1)[0].lower()
    if path_part.endswith((".m3u8", ".mpd", ".m3u", ".txt")):
        return False
    ext = re.sub(r"[^A-Za-z0-9]", "", str(getattr(info, "ext", "") or "")).lower()
    return not ext or ext in _FAST_FETCH_EXTS


def _fast_fetch(
    info: Any,
    url: str,
    dest: Path,
    options: EngineOptions,
    progress_cb,
    cancel_check,
) -> Path | None:
    """分片并行下载；不可用时返回 None，由调用方回落 videodl。"""
    headers = dict(getattr(info, "default_download_headers", {}) or {})
    cookies = dict(getattr(info, "default_download_cookies", {}) or {})
    proxies = {"http": options.proxy, "https": options.proxy} if options.proxy else None
    connections = options.range_connections or config.RANGE_CONNECTIONS_DEFAULT

    def on_progress(value: float, text: str) -> None:
        if progress_cb is None:
            return
        # 后面的 0.9~0.99 留给解密和探片，下载阶段只报到 0.9。
        progress_cb(min(0.9, max(0.0, value) * 0.9), text)

    def on_cancel() -> bool:
        return bool(cancel_check and cancel_check())

    # 首个地址可能只是备用的 CDN 域名（部分节点 HEAD/GET 会 404），
    # 顺着 playback_urls 里的合流候选依次试，比整集失败重来稳得多。
    candidates = [url]
    for extra in (getattr(info, "playback_urls", None) or [])[:8]:
        if extra and extra not in candidates and not tiktok._is_dash_media_url(extra, "audio"):
            candidates.append(extra)
    for candidate in candidates:
        try:
            return fetcher.fetch_file(
                candidate,
                dest,
                headers=headers,
                cookies=cookies,
                proxies=proxies,
                connections=connections,
                progress_cb=on_progress,
                cancel_cb=on_cancel,
                label=str(getattr(info, "title", "")),
            )
        except fetcher.FetchCancelled as exc:
            dest.unlink(missing_ok=True)
            raise EngineError("下载已取消。", 499, "item_cancelled") from exc
        except Exception as exc:
            logger.warning("分片并行下载不可用，尝试下一个地址（%s）：%s", candidate.split("?", 1)[0][:80], exc)
            dest.unlink(missing_ok=True)
            continue
    return None


_VIDEO_EXTS = frozenset(
    ("mp4", "mkv", "webm", "flv", "mov", "m4v", "avi", "ts", "mp3", "m4a")
)


def _strip_video_ext(name: str) -> str:
    """剥掉标题末尾自带的视频扩展名，防止再拼一次后变成 xxx.mp4.mp4。"""
    clean = str(name or "").rstrip()
    for _ in range(2):
        stem, dot, ext = clean.rpartition(".")
        if dot and ext.lower() in _VIDEO_EXTS and stem.strip(" ."):
            clean = stem.strip(" .")
        else:
            break
    return clean


def download_one(
    info: Any,
    item: dict[str, Any],
    sequence: int,
    job_dir: Path,
    options: EngineOptions,
    progress_cb,
    cancel_check,
) -> Path:
    """Download one VideoInfo using videodl, returning the verified output path."""
    info = copy.deepcopy(info)
    job_dir.mkdir(parents=True, exist_ok=True)
    safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(getattr(info, "title", "") or item.get("title") or "video"))
    safe_title = re.sub(r"\s+", " ", safe_title).strip(" .")[:90] or "video"
    safe_title = _strip_video_ext(safe_title) or "video"
    prefix = f"{sequence:02d} - {safe_title}" if sequence < 100 else f"{sequence:03d} - {safe_title}"
    ext = re.sub(r"[^A-Za-z0-9]", "", str(getattr(info, "ext", "") or "mp4")).lower() or "mp4"
    if ext not in ("mp4", "mkv", "webm", "flv", "mov", "m4v", "avi", "ts", "mp3", "m4a"):
        ext = "mp4"
    info.save_path = str(job_dir / f"{prefix}.{ext}")
    if getattr(info, "audio_save_path", ""):
        audio_ext = re.sub(r"[^A-Za-z0-9]", "", str(getattr(info, "audio_ext", "") or "m4a")).lower() or "m4a"
        info.audio_save_path = str(job_dir / f"{prefix}.audio.{audio_ext}")

    source = str(getattr(info, "source", "") or "")
    if not source:
        raise EngineError("下载器信息缺失。", 422, "download_failed")
    cfg = _client_cfg(source, job_dir, options)
    client = _make_download_client(source, cfg)
    overrides = _request_overrides(options)
    expected = _head_size(info, options)
    baseline = _directory_size(job_dir)
    before_files = {p.resolve() for p in job_dir.rglob("*") if p.is_file()}

    # 先试分片并行下载：videodl 的朴素下载器只有一条连接，实测单集 1 MB/s，
    # 切成多段并发后能接近本地带宽。服务端不支持 Range 时自动回落。
    output: Path | None = None
    fast_url = str(getattr(info, "download_url", "") or "")
    if _can_fast_fetch(info, fast_url):
        output = _fast_fetch(info, fast_url, Path(info.save_path), options, progress_cb, cancel_check)

    if output is None:
        stop = threading.Event()

        def monitor():
            while not stop.wait(0.6):
                try:
                    current = max(0, _directory_size(job_dir) - baseline)
                    if expected and expected > 0:
                        progress_cb(min(0.9, current / expected * 0.9), f"正在接收 {current / 1048576:.1f} / {expected / 1048576:.1f} MB")
                    else:
                        progress_cb(-1, f"正在接收 {current / 1048576:.1f} MB")
                except Exception:
                    # Progress reporting must never break a download.
                    pass

        thread = threading.Thread(target=monitor, daemon=True)
        thread.start()
        try:
            downloaded = client.download([info], num_threadings=1, request_overrides=overrides) or []
        except Exception as exc:
            raise EngineError(f"下载器执行失败：{exc}", 422, "download_failed") from exc
        finally:
            stop.set()
            thread.join(timeout=2)

    if output is None:
        if downloaded:
            candidate = Path(str(downloaded[0].save_path))
            if candidate.exists() and candidate.is_file():
                output = candidate
    if output is None:
        # Some upstream clients return an incomplete list; find the newest real media file.
        candidates = []
        for path in job_dir.glob("*"):
            if not path.is_file() or path.stat().st_size <= 0:
                continue
            if path.resolve() in before_files:
                continue  # never mistake an earlier item's file for this download's output
            if path.suffix.lower() in (".part", ".tmp", ".txt", ".m3u8") or path.name.startswith("."):
                continue
            if ".audio." in path.name:
                continue
            candidates.append(path)
        if candidates:
            output = max(candidates, key=lambda p: p.stat().st_mtime)
    if output is None or not output.exists() or output.stat().st_size <= 0:
        raise EngineError("下载器没有生成有效文件。可能是解析地址已过期、需要 Cookie、FFmpeg 不受支持，或平台限制了下载。", 422, "download_failed")
    try:
        output.resolve().relative_to(job_dir.resolve())
    except ValueError as exc:
        raise EngineError("下载器返回了意外路径，已拒绝该文件。", 422, "download_failed") from exc
    # 红果 App 通道拿到的视频是 CENC 加密的，落盘后要就地解密成明文。
    cenc_key = str(getattr(info, "cenc_key", "") or "")
    if cenc_key:
        output = _decrypt_cenc(output, cenc_key, progress_cb)
    return output


def probe_media(path: Path) -> dict[str, Any]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {"duration": None, "width": None, "height": None}
    try:
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=30,
        )
        if proc.returncode != 0:
            return {"duration": None, "width": None, "height": None}
        data = json.loads(proc.stdout or "{}")
        streams = data.get("streams") or []
        fmt = data.get("format") or {}
        video = next((s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")), None)
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        duration = fmt.get("duration") or (video or {}).get("duration")
        return {
            "duration": float(duration) if duration not in (None, "N/A") else None,
            "width": int(video["width"]) if video and video.get("width") else None,
            "height": int(video["height"]) if video and video.get("height") else None,
            "has_video": video is not None,
            "has_audio": audio is not None,
            "video_codec": (video or {}).get("codec_name"),
            "audio_codec": (audio or {}).get("codec_name"),
            "size": int(fmt.get("size") or 0) or path.stat().st_size,
        }
    except Exception:
        return {"duration": None, "width": None, "height": None, "has_video": False, "has_audio": False}


def _tool_version(command: str) -> str | None:
    exe = shutil.which(command)
    if not exe:
        return None
    try:
        lowered = command.lower()
        if lowered in ("node", "node.exe"):
            flag = "-v"
        elif lowered in ("n_m3u8dl-re", "n_m3u8dl-re.exe"):
            flag = "--version"
        else:
            flag = "-version"
        proc = subprocess.run([exe, flag], capture_output=True, text=True, encoding="utf-8", errors="ignore", timeout=5)
        text = [line.strip() for line in (proc.stdout or proc.stderr or "").splitlines() if line.strip()]
        return text[0][:120] if text else "已安装"
    except Exception:
        return "已安装"


def engine_health() -> dict[str, Any]:
    _prune_cache()
    info: dict[str, Any] = {
        "ready": False,
        "version": None,
        "platforms": [],
        "common_sources": [],
        "ffmpeg": _tool_version("ffmpeg"),
        "ffprobe": _tool_version("ffprobe"),
        "optional": {
            "N_m3u8DL-RE": _tool_version("N_m3u8DL-RE"),
            "aria2c": _tool_version("aria2c"),
            "mp4decrypt": _tool_version("mp4decrypt"),
            "node": _tool_version("node"),
        },
    }
    try:
        _import_engine()
        import videodl as pkg
        modules = _modules()
        info["ready"] = True
        info["version"] = getattr(pkg, "__version__", None)
        info["platforms"] = [
            {"id": name, "label": PLATFORM_NAMES.get(name, re.sub(r"VideoClient$", "", name))}
            for name in modules.VideoClientBuilder.REGISTERED_MODULES.keys()
        ]
        info["common_sources"] = list(modules.CommonVideoClientBuilder.REGISTERED_MODULES.keys())
    except Exception as exc:
        info["error"] = str(exc)
    return info
