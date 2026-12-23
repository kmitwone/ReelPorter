"""抖音合集 / 主页作品列表抓取。

抖音的网页接口（`/aweme/v1/web/aweme/post/`、`/aweme/v1/web/mix/aweme/`）需要 a_bogus 签名，
用 requests 直接请求一律被拦：

    403 Blocked by ArgusSecurityPlugin Uifid Not Found

所以列表只能靠真实浏览器打开页面，拦截页面自己发出的接口响应，再靠滚动触发翻页。
单条视频不走这里：引擎的 `iesdouyin.com/share/video/{vid}` 页面直接带 `window._ROUTER_DATA`，
解析更快也更稳，保持原样。
"""
from __future__ import annotations

import json
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import config

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)

# 列表接口只认这两个路径；别的 aweme 接口（表情、热搜、点赞数）都是噪音。
POST_PATH = "/aweme/v1/web/aweme/post/"
MIX_PATH = "/aweme/v1/web/mix/aweme/"
# 抖音短剧（playlet）既不是 post 也不是 mix，而是独立挂在 series 下。
SERIES_PATH = "/aweme/v1/web/series/aweme/"
DETAIL_PATH = "/aweme/v1/web/aweme/detail/"

# 空壳响应的长度阈值：抖音在没权限 / 没数据时回 `{"status_code":0}`，只有几十字节。
_MIN_BODY = 400

_SHORT_HOST = "v.douyin.com"
# iesdouyin.com 是抖音的分享域名（短链 302 就落在这里），必须一起识别。
_DOUYIN_HOST_RE = re.compile(r"(?:^|\.)(?:ies)?douyin\.com$", re.I)

_DESC_WS = re.compile(r"\s+")

# 抖音主页的作品区和合集弹层都不是 window 在滚，而是内层容器在滚。
# 这里按「已知选择器 → 高度最大的可滚动容器 → window」三级兜底，返回 [top, height, client]。
_SCROLL_JS = """(step) => {
  const known = ['.parent-route-container', '#sliderContainer', 'main'];
  const pick = (el) => el && el.scrollHeight - el.clientHeight > 40
    && ['auto', 'scroll'].includes(getComputedStyle(el).overflowY);
  for (const sel of known) {
    const el = document.querySelector(sel);
    if (pick(el)) {
      el.scrollTop = Math.min(el.scrollHeight, el.scrollTop + step);
      return [Math.round(el.scrollTop), el.scrollHeight, el.clientHeight];
    }
  }
  let best = null;
  for (const el of document.querySelectorAll('div,ul,section,main')) {
    if (pick(el) && (!best || el.scrollHeight > best.scrollHeight)) best = el;
  }
  if (best) {
    best.scrollTop = Math.min(best.scrollHeight, best.scrollTop + step);
    return [Math.round(best.scrollTop), best.scrollHeight, best.clientHeight];
  }
  window.scrollTo(0, window.scrollY + step);
  return [Math.round(window.scrollY), document.body.scrollHeight, window.innerHeight];
}"""

# 在已打开的抖音页面里同源请求接口：签名与 cookie 都由页面自己带，绕过 Argus 的 403。
_FETCH_JS = """async (url) => {
  try {
    const r = await fetch(url, {credentials: 'include', headers: {'referer': location.href}});
    const t = await r.text();
    return [r.status, t];
  } catch (e) {
    return [-1, ''];
  }
}"""

_DETAIL_URL = (
    "https://www.douyin.com" + DETAIL_PATH
    + "?device_platform=webapp&aid=6383&channel=channel_pc_web&aweme_id={aid}"
    "&request_source=600&origin_type=video_page&pc_client_type=1"
    "&version_code=170400&version_name=17.4.0&cookie_enabled=true&platform=PC"
)
_SERIES_URL = (
    "https://www.douyin.com" + SERIES_PATH
    + "?device_platform=webapp&aid=6383&channel=channel_pc_web&series_id={sid}"
    "&pull_type=2&cursor={cursor}&count={count}&source=playlet_homepage_hot"
    "&pc_client_type=1&version_code=170400&version_name=17.4.0"
    "&cookie_enabled=true&platform=PC&downlink=10"
)
# 短剧列表一页最多 50 条；再多也拿不到，反而更容易被判异常。
_SERIES_PAGE = 50

# 合集走接口翻页：合集弹层在页面上只渲染前几条，靠滚动根本滚不出后面的作品。
_MIX_URL = (
    "https://www.douyin.com" + MIX_PATH
    + "?device_platform=webapp&aid=6383&channel=channel_pc_web&mix_id={mid}"
    "&cursor={cursor}&count=20&pc_client_type=1&version_code=170400&version_name=17.4.0"
    "&cookie_enabled=true&platform=PC&downlink=10"
)

# 主页作品总数：列表接口（post/）不带这个字段，只有资料接口的 user.aweme_count 有。
_USER_COUNT_URL = (
    "https://www.douyin.com/aweme/v1/web/user/profile/other/"
    "?sec_user_id={sec}&publish_video_strategy_type=2&personal_center_strategy=1"
    "&device_platform=webapp&aid=6383&channel=channel_pc_web&pc_client_type=1"
    "&version_code=170400&version_name=17.4.0&cookie_enabled=true&platform=PC&downlink=10"
)


class DouyinError(Exception):
    """抖音抓取失败，message 直接给界面看。"""

    def __init__(self, message: str, code: str = "douyin_failed"):
        super().__init__(message)
        self.message = message
        self.code = code


def is_douyin_url(url: str) -> bool:
    host = (urlparse(str(url or "").strip()).hostname or "").lower()
    return bool(_DOUYIN_HOST_RE.search(host))


def is_short_host(url: str) -> bool:
    return (urlparse(str(url or "").strip()).hostname or "").lower() == _SHORT_HOST


def classify_url(url: str) -> dict[str, str]:
    """把抖音链接分成 video / user / collection / note / music / unsupported。

    只做字符串判断，不联网；短链先由调用方跟随 302 换成真实地址再进来。
    """
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    if host == _SHORT_HOST:
        code = (parsed.path or "").strip("/").split("/")[0]
        return {"kind": "short", "id": code}
    if not _DOUYIN_HOST_RE.search(host):
        return {"kind": "unsupported", "id": ""}

    parts = [p for p in (parsed.path or "").strip("/").split("/") if p]
    # iesdouyin 的分享页统一挂在 /share/ 下，去掉这一层再分类。
    if parts[:1] == ["share"]:
        parts = parts[1:]
    query = parse_qs(parsed.query)
    modal = (query.get("modal_id") or [""])[0]
    if modal:
        # /user/{sec_uid}?modal_id={vid} 是「主页里点开某条作品」，按单条视频处理。
        return {"kind": "video", "id": modal}
    if not parts:
        return {"kind": "unsupported", "id": ""}

    head = parts[0]
    tail = parts[1] if len(parts) > 1 else ""
    if head == "video" and tail:
        return {"kind": "video", "id": tail}
    if head == "note" and tail:
        return {"kind": "note", "id": tail}
    if head == "user" and tail:
        return {"kind": "user", "id": tail}
    if head == "collection" and tail:
        return {"kind": "collection", "id": tail}
    if head == "music" and tail:
        return {"kind": "music", "id": tail}
    if head in ("series", "playlet") and tail:
        # 抖音短剧的系列页：/series/{series_id} 或 /playlet/{series_id}
        return {"kind": "series", "id": tail}
    if head == "mix" and parts:
        # /share/mix/detail/{mix_id}
        return {"kind": "collection", "id": parts[-1]}
    return {"kind": "unsupported", "id": ""}


def _clean(text: Any, limit: int = 120) -> str:
    value = _DESC_WS.sub(" ", str(text or "")).strip()
    return value[:limit]


def _first_url(node: Any) -> str:
    if not isinstance(node, dict):
        return ""
    urls = node.get("url_list") or []
    if not isinstance(urls, list):
        return ""
    for url in urls:
        if isinstance(url, str) and url.startswith("http"):
            return url
    return ""


def _entry_from_aweme(aweme: dict[str, Any]) -> dict[str, Any] | None:
    """把一条 aweme 拆成界面 + 下载需要的字段；纯图集没有 mp4，返回 None。"""
    vid = str(aweme.get("aweme_id") or "").strip()
    if not vid:
        return None
    video = aweme.get("video") if isinstance(aweme.get("video"), dict) else {}
    play = _first_url(video.get("play_addr"))
    if not play:
        # aweme_type 68 之类的图文作品只有 images，没有视频流，跳过。
        return None
    title = _clean(aweme.get("desc")) or f"抖音视频 {vid}"
    cover = _first_url(video.get("cover")) or _first_url(video.get("origin_cover"))
    duration = aweme.get("duration")
    seconds = None
    if isinstance(duration, (int, float)) and duration > 0:
        seconds = round(float(duration) / 1000.0, 2)
    author = aweme.get("author") if isinstance(aweme.get("author"), dict) else {}
    # 合集 / 短剧的名字只挂在作品上：mix_info.mix_name 是干净的剧名，
    # series_info.series_name 常带「合集 · 」前缀，real_name 才是裸名，三个都留着按优先级取。
    mix = aweme.get("mix_info") if isinstance(aweme.get("mix_info"), dict) else {}
    series = aweme.get("series_info") if isinstance(aweme.get("series_info"), dict) else {}
    return {
        "aweme_id": vid,
        "title": title,
        "cover": cover,
        "duration": seconds,
        "play_url": play,
        "author": _clean(author.get("nickname"), 60),
        "mix_name": _clean(mix.get("mix_name"), 80),
        "series_name": _clean(series.get("series_name"), 80),
        "series_real_name": _clean(series.get("real_name"), 80),
        "page_url": f"https://www.douyin.com/video/{vid}",
    }


class DouyinBrowser:
    """一个复用同一套浏览器的抖音列表抓取器。线程内自建自关。"""

    def __init__(self, options: Any = None):
        self.options = options
        self._pw = None
        self._browser = None
        self._context = None
        self._started = False

    # --- 浏览器生命周期 -------------------------------------------------
    def _cookies(self) -> str:
        if self.options is None:
            return ""
        return str(getattr(self.options, "cookies", "") or "").strip()

    def _ensure_started(self) -> None:
        if self._started:
            return
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # pragma: no cover - 依赖缺失时给明确指引
            raise DouyinError(
                "缺少浏览器自动化依赖 playwright，请重新安装 requirements.txt。",
                "douyin_browser_missing",
            ) from exc
        self._pw = sync_playwright().start()
        last_error: Exception | None = None
        args = [
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-first-run",
        ]
        for channel in ("chrome", "msedge", None):
            try:
                kwargs: dict[str, Any] = {"headless": True, "args": args}
                if channel:
                    kwargs["channel"] = channel
                self._browser = self._pw.chromium.launch(**kwargs)
                break
            except Exception as exc:
                last_error = exc
                self._browser = None
        if self._browser is None:
            self._stop()
            raise DouyinError(
                f"无法启动浏览器来读取抖音页面（需要 Chrome 或 Edge）：{last_error}",
                "douyin_browser_failed",
            )
        context = self._browser.new_context(
            user_agent=UA,
            locale="zh-CN",
            viewport={"width": 1366, "height": 900},
            timezone_id="Asia/Shanghai",
        )
        raw = self._cookies()
        if raw:
            if raw.lower().startswith("cookie:"):
                raw = raw.split(":", 1)[1].strip()
            items: list[dict[str, Any]] = []
            for part in raw.split(";"):
                if "=" not in part:
                    continue
                name, value = part.split("=", 1)
                name, value = name.strip(), value.strip()
                if not name:
                    continue
                items.append({"name": name, "value": value, "domain": ".douyin.com", "path": "/"})
            if items:
                try:
                    context.add_cookies(items)
                except Exception:
                    # Cookie 格式怪异不应该阻断整次解析，页面自带的匿名态通常够用。
                    pass
        self._context = context
        self._started = True

    def _stop(self) -> None:
        for obj, closer in ((self._context, "close"), (self._browser, "close")):
            if obj is None:
                continue
            try:
                getattr(obj, closer)()
            except Exception:
                pass
        self._context = None
        self._browser = None
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._started = False

    def close(self) -> None:
        self._stop()

    def __enter__(self) -> "DouyinBrowser":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # --- 列表抓取 -------------------------------------------------------
    def _collect(
        self,
        page_url: str,
        limit: int,
        budget: float,
    ) -> dict[str, Any]:
        """打开页面 → 拦截列表接口 → 滚动翻页，返回去重后的作品集合。"""
        self._ensure_started()
        assert self._context is not None
        page = self._context.new_page()
        captures: list[dict[str, Any]] = []

        def on_response(resp) -> None:
            try:
                url = resp.url
                if POST_PATH not in url and MIX_PATH not in url:
                    return
                if resp.status != 200:
                    return
                body = resp.text()
                if not body or len(body) < _MIN_BODY:
                    return
                data = json.loads(body)
            except Exception:
                return
            items = data.get("aweme_list")
            if not isinstance(items, list) or not items:
                return
            captures.append(
                {
                    "items": items,
                    "has_more": data.get("has_more"),
                    "cursor": data.get("max_cursor") or data.get("cursor"),
                }
            )

        page.on("response", on_response)
        collected: dict[str, dict[str, Any]] = {}
        skipped_gallery = 0
        last_cursor: Any = None
        has_more: Any = True
        deadline = time.time() + budget
        try:
            page.goto(page_url, timeout=int(min(45.0, max(15.0, budget)) * 1000), wait_until="domcontentloaded")
        except Exception as exc:
            page.close()
            raise DouyinError(f"打开抖音页面失败：{exc}", "douyin_open_failed") from exc

        try:
            # 首屏接口通常 3–6 秒才回来，先等它先出数据，别一上来就判空。
            warmup = time.time() + min(12.0, max(4.0, budget / 3))
            while time.time() < warmup and not captures:
                time.sleep(0.6)

            idle = 0
            stuck = 0
            last_height = 0
            reason = "timeout"
            while time.time() < deadline and len(collected) < limit:
                before = len(collected)
                absorbed = False
                for capture in captures:
                    for aweme in capture["items"]:
                        if not isinstance(aweme, dict):
                            continue
                        vid = str(aweme.get("aweme_id") or "").strip()
                        if not vid or vid in collected:
                            continue
                        entry = _entry_from_aweme(aweme)
                        if entry is None:
                            skipped_gallery += 1
                        else:
                            collected[vid] = entry
                        if len(collected) >= limit:
                            break
                    if capture.get("cursor"):
                        last_cursor = capture["cursor"]
                    if capture.get("has_more") is not None:
                        has_more = capture["has_more"]
                # 只有真的进了新条目才算「有新数据」。抖音会把同一页数据反复推回来，
                # 要是把重复响应也当进展，idle 永远归零，页面早就滚到底了还得空转到时间耗尽。
                absorbed = len(collected) > before
                captures.clear()
                if len(collected) >= limit:
                    reason = "limit"
                    break
                if has_more == 0 and absorbed:
                    reason = "completed"
                    break
                if absorbed:
                    idle = 0
                else:
                    idle += 1
                    # 连续 6 次没有任何新响应，基本就是到底了，或落到了验证页。
                    if idle >= 6 and collected:
                        reason = "completed"
                        break
                    if idle >= 10 and not collected:
                        reason = "empty"
                        break
                # 先滚动、再等待，让页面有机会请求下一页（只滚不等的顺序会漏掉响应）。
                pos = self._scroll(page)
                if pos:
                    height = int(pos[1])
                    if height > last_height:
                        last_height, stuck = height, 0
                    elif pos[0] >= height - int(pos[2]) - 2:
                        # 已经在底部且高度不再增长，说明列表真的到底了。
                        stuck += 1
                        if stuck >= 3 and idle >= 2:
                            reason = "completed"
                            break
                time.sleep(0.9)
            # 收尾再吸收一次，避免最后一批响应落在 break 之后。
            for capture in captures:
                for aweme in capture["items"]:
                    if not isinstance(aweme, dict):
                        continue
                    vid = str(aweme.get("aweme_id") or "").strip()
                    if not vid or vid in collected:
                        continue
                    entry = _entry_from_aweme(aweme)
                    if entry is None:
                        skipped_gallery += 1
                    else:
                        collected[vid] = entry
                if capture.get("has_more") is not None:
                    has_more = capture["has_more"]
            captures.clear()
            # 主页作品总数：列表接口没有这个字段，得单独问资料接口，才知道有没有取全。
            total_count = 0
            if "/user/" in page_url:
                sec_uid = page_url.split("/user/", 1)[-1].split("?")[0].strip("/")
                total_count = self._fetch_user_count(page, sec_uid)
            # limit 挡住 = 确定没取完；时间预算用完且页面仍说还有下一页 = 可能没取完。
            # 页面滚到底但接口仍说 has_more，多半是未登录 / 新号被平台限量，也按「没取全」处理，
            # 否则界面会把 21 条当成这个账号的全部作品。
            # 滚到底了但接口仍说 has_more：多半是未登录 / 低权重被平台限量。单独标一个原因，
            # 界面才能给出「需要 Cookie」的准确提示，而不是笼统地说达到了单次上限。
            if reason == "completed" and bool(has_more) and bool(collected):
                reason = "plateau"
            truncated = (
                reason == "limit"
                or (reason == "timeout" and bool(has_more) and bool(collected))
                or reason == "plateau"
            )
            if total_count > len(collected):
                truncated = True
            return {
                "items": list(collected.values()),
                "truncated": truncated,
                "has_more": has_more,
                "cursor": last_cursor,
                "skipped_gallery": skipped_gallery,
                "reason": reason,
                "total_count": total_count,
                # 合集名 / 作者名只出现在作品对象里，取第一个非空的当标题。
                "mix_name": next(
                    (e["mix_name"] for e in collected.values() if e.get("mix_name")), ""
                ),
                "author": next(
                    (e["author"] for e in collected.values() if e.get("author")), ""
                ),
            }
        finally:
            try:
                page.close()
            except Exception:
                pass

    def _scroll(self, page, step: int = 1800) -> list[int] | None:
        """在作品的滚动容器里前进一屏，返回 [top, height, client] 供判断是否到底。

        步长给大一些：主页一屏只有几条作品，滚 900px 要滚好多次才触发下一页，
        在时间预算里翻不了几页，作品多的账号就会被卡在几十条。
        """
        try:
            return page.evaluate(_SCROLL_JS, step)
        except Exception:
            return None

    def _fetch_json(self, page, url: str) -> dict[str, Any]:
        """借页面上下文请求同源接口，签名与登录 cookie 都由页面自己带。"""
        try:
            status, body = page.evaluate(_FETCH_JS, url)
        except Exception:
            return {}
        if status != 200 or not isinstance(body, str) or len(body) < 32:
            return {}
        try:
            data = json.loads(body)
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _fetch_user_count(self, page, sec_uid: str) -> int:
        """主页作品总数（aweme_count）。拿不到就返回 0，不影响列表本身。"""
        if not sec_uid:
            return 0
        data = self._fetch_json(page, _USER_COUNT_URL.format(sec=sec_uid))
        user = data.get("user") if isinstance(data.get("user"), dict) else {}
        try:
            return max(0, int(user.get("aweme_count") or 0))
        except (TypeError, ValueError):
            return 0

    def _open_video_page(self, aweme_id: str, budget: float) -> Any:
        """打开视频页并等页面脚本就绪，返回可复用的 page。"""
        self._ensure_started()
        assert self._context is not None
        page = self._context.new_page()
        page.goto(
            f"https://www.douyin.com/video/{aweme_id}",
            timeout=int(min(45.0, max(15.0, budget)) * 1000),
            wait_until="domcontentloaded",
        )
        # 页面内的签名模块要一会儿才挂上，太早 fetch 会拿到空壳。
        time.sleep(1.5)
        return page

    def list_series(
        self, aweme_id: str, limit: int, budget: float = 45.0
    ) -> dict[str, Any] | None:
        """单集视频若属于短剧，展开成全集；不是短剧返回 None。"""
        page = None
        try:
            page = self._open_video_page(aweme_id, budget)
            detail = self._fetch_json(page, _DETAIL_URL.format(aid=aweme_id))
            if not detail:
                time.sleep(1.5)
                detail = self._fetch_json(page, _DETAIL_URL.format(aid=aweme_id))
            aweme = detail.get("aweme_detail") or {}
            series_basic = aweme.get("series_basic_info") or {}
            series_id = str(series_basic.get("series_id") or "").strip()
            if not series_id:
                return None
            return self._walk_series(page, series_id, series_basic, limit, budget)
        except Exception:
            return None
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass

    def list_series_by_id(
        self, series_id: str, limit: int, budget: float = 45.0
    ) -> dict[str, Any] | None:
        """直接从 series_id 抓全集（短剧页链接走这条）。"""
        page = None
        try:
            self._ensure_started()
            assert self._context is not None
            page = self._context.new_page()
            # 只有同源页面才能发同源请求，随便开个抖音页就够。
            page.goto("https://www.douyin.com/", timeout=30000, wait_until="domcontentloaded")
            time.sleep(1.5)
            return self._walk_series(page, series_id, {}, limit, budget)
        except Exception:
            return None
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass

    def _walk_series(
        self,
        page,
        series_id: str,
        series_basic: dict[str, Any],
        limit: int,
        budget: float,
    ) -> dict[str, Any] | None:
        """按 cursor 递增翻完整个短剧；cursor 就是「从第几集开始」的 0 基下标。"""
        entries: dict[str, dict[str, Any]] = {}
        deadline = time.time() + budget
        cursor = 0
        while time.time() < deadline and len(entries) < limit:
            data = self._fetch_json(
                page, _SERIES_URL.format(sid=series_id, cursor=cursor, count=_SERIES_PAGE)
            )
            batch = data.get("aweme_list") or []
            if not batch:
                break
            added = 0
            for offset, aweme in enumerate(batch):
                if not isinstance(aweme, dict):
                    continue
                entry = _entry_from_aweme(aweme)
                if entry is None:
                    continue
                vid = entry["aweme_id"]
                if vid in entries:
                    continue
                entry["episode"] = cursor + offset + 1
                entries[vid] = entry
                added += 1
                if len(entries) >= limit:
                    break
            cursor += len(batch)
            if not data.get("has_more") or added == 0:
                break
            time.sleep(0.5)
        if len(entries) < 2:
            return None
        # 剧名只能从作品对象里拿：series_basic_info 实测只有 series_id / series_author_id，
        # 直接拼 series_id 显示出来就是「抖音短剧 7534587659486758958」。
        first = next(iter(entries.values()), {})
        name = str(
            first.get("mix_name")
            or first.get("series_real_name")
            or first.get("series_name")
            or series_basic.get("series_name")
            or ""
        ).strip()
        # series_name 常见形态是「合集 · 反派今天破防了吗」，这层前缀不属于剧名。
        name = re.sub(r"^(?:合集|短剧|系列)\s*[·•]\s*", "", name).strip()
        return {
            "series_id": series_id,
            "items": list(entries.values()),
            "title": name or f"抖音短剧 {series_id}",
            "series_name": name,
            "total_hint": len(entries),
            "truncated": len(entries) >= limit,
        }

    def _walk_mix(
        self, page, mix_id: str, limit: int, budget: float
    ) -> dict[str, Any] | None:
        """按 cursor 翻完整个合集。

        合集弹层在页面上只渲染前几条，滚到底也不会再请求下一页，所以不能靠滚动，
        得直接打 `mix/aweme/` 接口：cursor 是「已经拿到第几条」，has_more 为 0 即到底。
        """
        entries: dict[str, dict[str, Any]] = {}
        deadline = time.time() + budget
        cursor = 0
        has_more: Any = 0
        mix_name = ""
        author = ""
        while time.time() < deadline and len(entries) < limit:
            data = self._fetch_json(page, _MIX_URL.format(mid=mix_id, cursor=cursor))
            batch = data.get("aweme_list") or []
            if not batch:
                break
            added = 0
            for aweme in batch:
                if not isinstance(aweme, dict):
                    continue
                entry = _entry_from_aweme(aweme)
                if entry is None:
                    continue
                vid = entry["aweme_id"]
                if vid in entries:
                    continue
                entries[vid] = entry
                added += 1
                if not mix_name and entry.get("mix_name"):
                    mix_name = entry["mix_name"]
                if not author and entry.get("author"):
                    author = entry["author"]
                if len(entries) >= limit:
                    break
            has_more = data.get("has_more")
            nxt = data.get("cursor")
            try:
                nxt = int(nxt)
            except (TypeError, ValueError):
                nxt = cursor + len(batch)
            cursor = max(nxt, cursor + len(batch)) if nxt < cursor else nxt
            if not has_more or added == 0:
                break
            time.sleep(0.4)
        if not entries:
            return None
        return {
            "items": list(entries.values()),
            "truncated": bool(has_more),
            "has_more": has_more,
            "reason": "limit" if len(entries) >= limit else "completed",
            "mix_name": mix_name,
            "author": author,
            "total_count": 0,
            "skipped_gallery": 0,
        }

    def list_user(self, sec_uid: str, limit: int, budget: float = config.DOUYIN_LIST_BUDGET) -> dict[str, Any]:
        result = self._collect(f"https://www.douyin.com/user/{sec_uid}", limit=limit, budget=budget)
        nickname = str(result.get("author") or "").strip()
        result["title"] = f"{nickname} 的抖音主页" if nickname else f"抖音主页 {sec_uid}"
        result["nickname"] = nickname
        return result

    def list_collection(
        self, mix_id: str, limit: int, budget: float = config.DOUYIN_LIST_BUDGET
    ) -> dict[str, Any]:
        result: dict[str, Any] | None = None
        page = None
        try:
            self._ensure_started()
            assert self._context is not None
            page = self._context.new_page()
            # 只要一个同源页面就能发同源请求，合集页本身不必打开（弹层滚不出全部）。
            page.goto("https://www.douyin.com/", timeout=30000, wait_until="domcontentloaded")
            time.sleep(1.5)
            result = self._walk_mix(page, mix_id, limit, budget)
        except Exception:
            result = None
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
        if not result or not result.get("items"):
            # 接口翻页失败（限流 / 签名脚本未就绪）就回退到页面拦截，慢但能用。
            result = self._collect(
                f"https://www.douyin.com/collection/{mix_id}", limit=limit, budget=budget
            )
        result["mix_id"] = mix_id
        # 合集名藏在每条作品的 mix_info.mix_name 里，接口本身不返回合集信息。
        result["title"] = str(result.get("mix_name") or "").strip() or f"抖音合集 {mix_id}"
        return result


def _hint_for_empty(kind: str, options: Any) -> str:
    has_cookie = bool(str(getattr(options, "cookies", "") or "").strip())
    base = (
        "抖音这次返回的是空列表，通常是页面触发了安全验证、作品已删除，或该合集 / 主页不公开。"
    )
    if not has_cookie:
        base += "可以打开「解析设置 → 通用 Cookie」，把在 douyin.com 登录后的完整 Cookie 粘贴进来再重试。"
    else:
        base += "已填写的通用 Cookie 可能不是 douyin.com 的登录 Cookie（例如填成了别的站），或登录状态已失效。"
    if kind == "user":
        base += "主页链接请确认形如 https://www.douyin.com/user/MS4wLjABAAAA…，不是作品链接。"
    if kind == "collection":
        base += "合集链接请确认形如 https://www.douyin.com/collection/7…（纯数字 id）。"
    return base


def fetch_listing(kind: str, ident: str, options: Any, limit: int) -> dict[str, Any]:
    """抓取主页 / 合集作品列表。kind 只接受 user / collection。"""
    if not ident:
        raise DouyinError("这个抖音链接里没有识别到主页或合集 ID，请重新复制链接。", "douyin_bad_url")
    if kind == "user":
        limit = max(1, min(limit, config.MAX_DOUYIN_LIST_ITEMS))
        budget = config.DOUYIN_LIST_BUDGET
    elif kind == "collection":
        limit = max(1, min(limit, config.MAX_DOUYIN_LIST_ITEMS))
        budget = config.DOUYIN_LIST_BUDGET
    else:
        raise DouyinError(f"暂不支持这种抖音链接（{kind}）。", "douyin_unsupported")

    with DouyinBrowser(options) as browser:
        if kind == "user":
            listing = browser.list_user(ident, limit=limit, budget=budget)
        else:
            listing = browser.list_collection(ident, limit=limit, budget=budget)

    if not listing["items"]:
        raise DouyinError(_hint_for_empty(kind, options), f"douyin_{kind}_empty")
    # 面板上的「共 N 条」用真实总数（主页来自 aweme_count），而不是这次取到的条数。
    listing["total_hint"] = int(listing.get("total_count") or 0) or len(listing["items"])
    return listing


def fetch_series_for_video(
    aweme_id: str, options: Any, limit: int
) -> dict[str, Any] | None:
    """单集视频 → 所属短剧全集。不是短剧返回 None（调用方回退到单条解析）。"""
    if not aweme_id:
        return None
    limit = max(2, min(limit, config.MAX_DOUYIN_LIST_ITEMS))
    with DouyinBrowser(options) as browser:
        return browser.list_series(aweme_id, limit=limit, budget=60.0)


def fetch_series(series_id: str, options: Any, limit: int) -> dict[str, Any]:
    """直接从 series_id 抓短剧全集（短剧 / 系列页链接走这条）。"""
    if not series_id:
        raise DouyinError("这个短剧链接里没有识别到系列 ID，请重新复制链接。", "douyin_bad_url")
    limit = max(2, min(limit, config.MAX_DOUYIN_LIST_ITEMS))
    with DouyinBrowser(options) as browser:
        listing = browser.list_series_by_id(series_id, limit=limit, budget=60.0)
    if not listing or not listing.get("items"):
        raise DouyinError(
            "这个短剧没能读出剧集列表：可能是系列已下架、地区受限，或页面触发了安全验证。"
            "可以稍后重试，并在「解析设置 → 通用 Cookie」填写已登录 douyin.com 的 Cookie。",
            "douyin_series_empty",
        )
    return listing


def resolve_video_url(page_url: str, options: Any) -> str:
    """下载阶段兜底：用浏览器打开单条作品页，读出最新一条播放地址。"""
    with DouyinBrowser(options) as browser:
        browser._ensure_started()
        assert browser._context is not None
        page = browser._context.new_page()
        found: list[str] = []

        def on_response(resp) -> None:
            try:
                if "/aweme/v1/web/aweme/detail/" not in resp.url:
                    return
                data = json.loads(resp.text())
            except Exception:
                return
            detail = data.get("aweme_detail")
            if isinstance(detail, dict):
                entry = _entry_from_aweme(detail)
                if entry and entry.get("play_url"):
                    found.append(entry["play_url"])

        page.on("response", on_response)
        try:
            page.goto(page_url, timeout=40000, wait_until="domcontentloaded")
            deadline = time.time() + 20
            while time.time() < deadline and not found:
                time.sleep(0.6)
        except Exception:
            pass
        finally:
            try:
                page.close()
            except Exception:
                pass
    return found[0] if found else ""


__all__ = [
    "DouyinBrowser",
    "DouyinError",
    "classify_url",
    "fetch_listing",
    "fetch_series",
    "fetch_series_for_video",
    "is_douyin_url",
    "is_short_host",
    "resolve_video_url",
]
