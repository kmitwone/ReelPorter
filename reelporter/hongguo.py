"""Hongguo short-drama (hongguoduanju.com) catalog parsing.

The player page embeds a JSON-LD TVSeason with the drama name, cover, total
episode count and a few sample episodes, plus a short `vid_list`. Guest access
only exposes the first few episodes' media ids; the rest need a logged-in
Hongguo account, which the public page does not expose. We still list every
episode so the whole drama is visible, and mark the ones we cannot resolve.
"""
from __future__ import annotations

import json
import re
import time
from html import unescape
from typing import Any

import requests

_MEDIA_CACHE: dict[str, tuple[float, str]] = {}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

PLAYER_RE = re.compile(
    r"https?://(?:www\.)?hongguoduanju\.com/player/(?P<series_id>\d+)(?:/(?P<vid>v\d_[A-Za-z0-9_\-]+))?"
)
DETAIL_RE = re.compile(r"https?://(?:www\.)?hongguoduanju\.com/detail\?(?:[^#]*&)?series_id=(?P<series_id>\d+)")
VID_RE = re.compile(r"(v\d_[A-Za-z0-9_\-]{10,})")

MEDIA_URL_TEMPLATE = "https://hongguoduanju.com/video/public/{vid}/360p.mp4"
PLAY_INFO_API = "https://hongguoduanju.com/api/video/protected/fallback-play-info"


class HongguoError(Exception):
    def __init__(self, message: str, code: str = "hongguo_failed"):
        super().__init__(message)
        self.message = message
        self.code = code


def match_url(url: str) -> dict[str, str] | None:
    """Return {series_id, vid} for a Hongguo player/detail URL, else None."""
    url = str(url or "").strip()
    m = PLAYER_RE.match(url)
    if m:
        return {"series_id": m.group("series_id"), "vid": m.group("vid") or ""}
    m = DETAIL_RE.match(url)
    if m:
        return {"series_id": m.group("series_id"), "vid": ""}
    return None


def is_hongguo_url(url: str) -> bool:
    return match_url(url) is not None


def media_url(vid: str) -> str:
    return MEDIA_URL_TEMPLATE.format(vid=vid)


def extract_vid(text: str) -> str:
    """Public helper: pull a Hongguo media id out of a URL or page id."""
    return _extract_vid(text)


def series_id_from_url(url: str) -> str:
    match = match_url(str(url or ""))
    return match["series_id"] if match else ""


# 手机 App 分享出来的链接（novelquickapp.com）：
#   短链  https://novelquickapp.com/s/uy6hIi0yRZ0/
#   302 → https://novelquickapp.com/hongguo/ug/pages/video-animation-share?video_id=<19 位数字>&vid=<19 位数字>
# 这里的 video_id 与红果站的 series_id 是同一套 id（实测 player/{video_id} 直接返回 200 和整部剧的分集），
# 所以只要把 video_id 取出来，后面的 fetch_catalog / 下载逻辑可以原样复用。
SHARE_PAGE_RE = re.compile(r"https?://(?:www\.)?novelquickapp\.com/hongguo/ug/pages/video-animation-share", re.I)
# 这个域名只用来分发短剧分享页，路径以后可能换（真人剧和漫剧就用不同的 page_type），
# 所以识别按域名做，具体剧集 id 一律从查询串里取，取不到再跟随跳转。
SHARE_HOST_RE = re.compile(r"https?://(?:www\.)?novelquickapp\.com/", re.I)
SHARE_SHORT_RE = re.compile(r"https?://(?:www\.)?novelquickapp\.com/s/([A-Za-z0-9]+)", re.I)
SHARE_ID_RE = re.compile(r"(?:video_id|video_series_id|series_id)=(\d{8,})")

_SHARE_CACHE: dict[str, tuple[float, str]] = {}
_SHARE_CACHE_TTL = 6 * 60 * 60
# 分享页按手机 UA 正常返回；用桌面 UA 也能拿到跳转，但没有默认值更稳妥。
_SHARE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
)


def is_share_url(url: str) -> bool:
    """是否是 novelquickapp.com 的手机分享链接（短链或分享落地页）。"""
    text = str(url or "").strip()
    return bool(SHARE_HOST_RE.match(text))


def share_series_id(url: str) -> str:
    """只从 URL 自身读剧集 id，不联网。分享落地页的查询串里直接带 video_id。"""
    return _share_id_from_text(str(url or ""))


def resolve_share_series_id(url: str, options=None) -> str:
    """把手机分享链接解析成红果 series_id；短链会跟随 302 找到分享落地页。"""
    text = str(url or "").strip()
    series_id = share_series_id(text)
    if series_id:
        return series_id
    match = SHARE_SHORT_RE.match(text)
    if not match:
        raise HongguoError("这不是可识别的红果分享链接。", "hongguo_share_unsupported")
    code = match.group(1)
    cached = _SHARE_CACHE.get(code)
    if cached and cached[0] > time.time():
        return cached[1]

    headers = {
        "User-Agent": _SHARE_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    kwargs: dict[str, Any] = {"headers": headers, "timeout": 20, "allow_redirects": True}
    proxy = getattr(options, "proxy", "") if options is not None else ""
    if proxy:
        kwargs["proxies"] = {"http": proxy, "https": proxy}
    session = requests.Session()
    try:
        resp = session.get(text, **kwargs)
    except requests.RequestException as exc:
        raise HongguoError(f"红果分享链接打不开：{exc}", "hongguo_share_http") from exc
    finally:
        session.close()

    series_id = _share_id_from_text(resp.url) or _share_id_from_text(resp.text or "")
    if not series_id:
        raise HongguoError(
            "这个分享链接里没有找到剧集 id，可能是活动页或链接已失效。换一个分享链接再试。",
            "hongguo_share_unsupported",
        )
    _SHARE_CACHE[code] = (time.time() + _SHARE_CACHE_TTL, series_id)
    return series_id


def _share_id_from_text(text: str) -> str:
    match = SHARE_ID_RE.search(str(text or ""))
    return match.group(1) if match else ""


def cookie_for(options) -> str:
    """Hongguo only accepts its own login cookie; fall back to the generic slot."""
    if options is None:
        return ""
    return str(
        getattr(options, "hongguo_cookies", "")
        or getattr(options, "cookies", "")
        or ""
    ).strip()


def resolve_media_url(vid: str, series_id: str = "", options=None) -> str:
    """Ask the web player's play-info API for the signed CDN URL of one episode.

    The public /video/public/{vid}/360p.mp4 shortcut only works for preview
    episodes; locked episodes return 404 there and must go through this API,
    which returns a signed main_url. The endpoint does not require a_bogus,
    but it rate-limits: it intermittently answers 403
    {"error":"public_fallback_unavailable"} and recovers on the next call.
    """
    if not vid:
        return ""
    cached = _MEDIA_CACHE.get(vid)
    if cached and cached[0] > time.time():
        return cached[1]
    referer = f"https://hongguoduanju.com/player/{series_id}/{vid}" if series_id else "https://hongguoduanju.com/"
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Referer": referer,
    }
    cookies = cookie_for(options)
    if cookies:
        headers["Cookie"] = cookies
    proxy = getattr(options, "proxy", "") if options is not None else ""
    session = requests.Session()
    try:
        for attempt in range(3):
            if attempt:
                time.sleep(0.8 * attempt)
            kwargs: dict[str, Any] = {
                "params": {"aid": "8662"},
                "json": {"item_id": vid, "force_refresh": False},
                "headers": headers,
                "timeout": 20,
            }
            if proxy:
                kwargs["proxies"] = {"http": proxy, "https": proxy}
            try:
                resp = session.post(PLAY_INFO_API, **kwargs)
            except requests.RequestException:
                continue
            if resp.status_code != 200:
                continue
            try:
                data = resp.json()
            except ValueError:
                continue
            url = str(data.get("main_url") or "").strip()
            if url.startswith(("http://", "https://")):
                try:
                    expire = float(data.get("url_expire") or 0)
                except (TypeError, ValueError):
                    expire = 0.0
                # Cache until the signed URL is close to expiring (keep a safety margin).
                _MEDIA_CACHE[vid] = (expire - 120 if expire else time.time() + 600, url)
                return url
    finally:
        session.close()
    return ""


def _headers(options) -> dict[str, str]:
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    }
    cookies = cookie_for(options)
    if cookies:
        headers["Cookie"] = cookies
    return headers


def _get_html(url: str, options) -> str:
    session = requests.Session()
    kwargs: dict[str, Any] = {"headers": _headers(options), "timeout": 20}
    proxy = getattr(options, "proxy", "")
    if proxy:
        kwargs["proxies"] = {"http": proxy, "https": proxy}
    try:
        resp = session.get(url, **kwargs)
    except requests.RequestException as exc:
        raise HongguoError(f"红果短剧页面请求失败：{exc}", "hongguo_http") from exc
    finally:
        session.close()
    if resp.status_code != 200:
        raise HongguoError(f"红果短剧页面返回 HTTP {resp.status_code}，可能已下架或地区受限。", "hongguo_http")
    if not resp.text.strip():
        raise HongguoError("红果短剧页面返回了空内容。", "hongguo_empty")
    return resp.text


def _jsonld_season(html: str) -> dict[str, Any]:
    """Find the first TVSeries/TVSeason node in any application/ld+json block."""
    for block in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            data = json.loads(block)
        except (ValueError, TypeError):
            continue
        nodes = data.get("@graph") if isinstance(data, dict) else None
        if not nodes and isinstance(data, dict):
            nodes = [data]
        if not isinstance(nodes, list):
            continue
        for node in nodes:
            if isinstance(node, dict) and node.get("@type") in ("TVSeries", "TVSeason"):
                return node
    return {}


def _episode_numbers(html: str) -> list[int]:
    nums = {int(n) for n in re.findall(r'aria-label="第(\d+)集"', html)}
    return sorted(nums)


def _extract_vid(text: str) -> str:
    m = VID_RE.search(str(text or ""))
    return m.group(1) if m else ""


def _jsonld_seasons(html: str) -> list[dict[str, Any]]:
    """Find TVSeries/TVSeason nodes in any application/ld+json blocks."""
    seasons: list[dict[str, Any]] = []
    for block in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            data = json.loads(block)
        except (ValueError, TypeError):
            continue
        nodes = data.get("@graph") if isinstance(data, dict) else None
        if not nodes and isinstance(data, dict):
            nodes = [data]
        if not isinstance(nodes, list):
            continue
        for node in nodes:
            if isinstance(node, dict) and node.get("@type") in ("TVSeries", "TVSeason"):
                seasons.append(node)
    return seasons


def _extract_vid_list(html: str) -> list[str]:
    m = re.search(r'"vid_list"\s*:\s*\[(.*?)\]', html, re.S)
    if not m:
        return []
    return re.findall(r'"(v\d_[A-Za-z0-9_\-]+)"', m.group(1))


def fetch_catalog(series_id: str, options) -> dict[str, Any]:
    """Fetch the player page and the detail page, then merge into one episode list."""
    pages: list[str] = []
    player_html = _get_html(f"https://hongguoduanju.com/player/{series_id}", options)
    pages.append(player_html)
    try:
        # The detail page embeds a longer vid_list than the player page; merge it when reachable.
        pages.append(_get_html(f"https://hongguoduanju.com/detail?series_id={series_id}", options))
    except HongguoError:
        pass
    html = player_html
    seasons: list[dict[str, Any]] = []
    for page in pages:
        seasons.extend(_jsonld_seasons(page))

    season: dict[str, Any] = {}
    for candidate in seasons:
        if not season or len(candidate.get("episode") or []) > len(season.get("episode") or []):
            season = candidate

    title = ""
    for candidate in seasons:
        name = str(candidate.get("name") or "").strip()
        if name and not title:
            title = name
    if not title:
        m = re.search(r'<meta[^>]*property="og:title"[^>]*content="([^"]+)"', html)
        if m:
            title = re.split(r"\s*[\|｜]\s*", unescape(m.group(1)))[0].strip()
    # og:title looks like "剧名 第1集 | 在线免费观看 | 红果短剧"; normalise to the drama name.
    title = re.sub(r"\s*第\d+集\s*$", "", title).strip()
    if not title:
        title = f"红果短剧 {series_id}"

    cover = ""
    for candidate in seasons:
        image = candidate.get("image")
        if isinstance(image, str) and image.strip():
            cover = image.strip()
            break
    if not cover:
        m = re.search(r'<meta[^>]*property="og:image"[^>]*content="([^"]+)"', html)
        if m:
            cover = unescape(m.group(1)).strip()
    description = ""
    for candidate in seasons:
        desc = str(candidate.get("description") or "").strip()
        if desc and not description:
            description = desc

    episode_names: dict[int, str] = {}
    vids: dict[int, str] = {}
    for candidate in seasons:
        for ep in candidate.get("episode") or []:
            if not isinstance(ep, dict):
                continue
            try:
                num = int(ep.get("episodeNumber") or 0)
            except (TypeError, ValueError):
                continue
            if num <= 0:
                continue
            name = str(ep.get("name") or "").strip()
            if name and num not in episode_names:
                episode_names[num] = name
            vid = _extract_vid(ep.get("url") or "")
            if vid and num not in vids:
                vids[num] = vid

    # `vid_list` is positional: item i is episode i+1. Merge every page's list, longest first.
    lists = sorted((_extract_vid_list(page) for page in pages), key=len, reverse=True)
    for listed in lists:
        for index, vid in enumerate(listed, start=1):
            if index in vids:
                continue
            vids[index] = vid

    numbers = _episode_numbers(html)
    total = 0
    for candidate in seasons:
        try:
            total = max(total, int(candidate.get("numberOfEpisodes") or 0))
        except (TypeError, ValueError):
            pass
    if not total:
        total = len(numbers) or (max(vids) if vids else 0)
    total = max(total, max(vids) if vids else 0)
    if numbers:
        total = max(total, numbers[-1])
    if total <= 0:
        raise HongguoError("这部剧没有解析出任何剧集信息，可能页面结构已变化。", "hongguo_no_episodes")
    total = min(total, 5000)

    episodes: list[dict[str, Any]] = []
    playable = 0
    for num in range(1, total + 1):
        vid = vids.get(num, "")
        name = episode_names.get(num, "")
        if name:
            # "剧名 第1集" -> keep as-is; the UI already shows the episode badge.
            ep_title = name
            if not ep_title.startswith("第"):
                ep_title = f"第 {num:02d} 集 · {title}"
        else:
            ep_title = f"第 {num:02d} 集 · {title}"
        page_url = f"https://hongguoduanju.com/player/{series_id}/{vid}" if vid else ""
        if vid:
            playable += 1
        episodes.append(
            {
                "episode": num,
                "title": ep_title,
                "page_url": page_url,
                "cover": cover or None,
                "duration": None,
                "vid": vid,
                "needs_login": not bool(vid),
            }
        )

    return {
        "series_id": series_id,
        "title": title,
        "cover": cover or None,
        "description": description,
        "total": total,
        "playable": playable,
        "episodes": episodes,
    }
