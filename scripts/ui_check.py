"""Browser-level checks for ReelPorter: parse, select, batch, merge, library, preview, settings."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = os.environ.get("STUDIO_URL", "http://127.0.0.1:8765")
SHOTS = Path(__file__).resolve().parent.parent / "data" / "ui-shots"
SHOTS.mkdir(parents=True, exist_ok=True)
VIDEO_A = "https://www.bilibili.com/video/BV1ogUxz3Eoi"
COLLECTION = "https://space.bilibili.com/94558176/lists/6054918?type=season"


def log(*args):
    print(*args, flush=True)


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    console_errors = []
    page_errors = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        ctx = browser.new_context(viewport={"width": 1440, "height": 1000}, locale="zh-CN")
        page = ctx.new_page()
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.goto(BASE, wait_until="networkidle")
        page.evaluate("localStorage.clear()")
        page.goto("about:blank")
        page.goto(BASE, wait_until="networkidle")
        page.wait_for_selector("#engineChip:not(.is-error)")
        log("engine label:", page.inner_text("#engineLabel"), "|", page.inner_text("#engineVersion"))
        page.screenshot(path=str(SHOTS / "01-desktop-home.png"), full_page=True)

        # 1. Single video parse via UI
        page.fill("#urlInput", VIDEO_A)
        page.click("#parseBtn")
        page.wait_for_selector("#resultArea:not([hidden])", timeout=60000)
        log("single parse:", page.inner_text("#resultTitle")[:40], "|", page.inner_text("#resultSummary"))
        assert page.locator("#videoGrid .video-card").count() == 1
        assert "已选 1 / 1" in page.inner_text("#selectionSummary")
        page.screenshot(path=str(SHOTS / "02-single-result.png"), full_page=True)

        # 2. Collection expansion via UI (fresh parsed state, as when a user clears and pastes again)
        page.click("#clearResult")
        page.fill("#urlInput", COLLECTION)
        page.click("#parseBtn")
        deadline = time.time() + 60
        while page.locator("#videoGrid .video-card").count() <= 50 and time.time() < deadline:
            page.wait_for_timeout(250)
        count = page.locator("#videoGrid .video-card").count()
        log("collection cards:", count, "|", page.inner_text("#resultSummary"))
        assert count == 200, count
        assert "已选 200 / 200" in page.inner_text("#selectionSummary")
        page.screenshot(path=str(SHOTS / "03-collection.png"), full_page=False)

        # 3. Merge mode: deselect all, select two cards, verify order badges
        page.click("#clearSelection")
        cards = page.locator("#videoGrid .video-card")
        cards.nth(0).click()
        cards.nth(1).click()
        page.click('#mergeSwitch button[data-merge="on"]')
        log("merge labels:", page.inner_text("#actionCount"), "|", page.inner_text("#submitLabel"))
        assert "合并为 1 部" in page.inner_text("#actionCount")
        assert page.locator(".thumb-order:not([hidden])").count() == 2
        page.screenshot(path=str(SHOTS / "04-merge-mode.png"), full_page=False)
        page.click('#mergeSwitch button[data-merge="off"]')

        # 4. Submit single-item batch and observe tasks view
        page.click("#clearSelection")
        cards.nth(0).click()
        page.click("#submitBtn")
        page.wait_for_selector("#view-tasks.is-active", timeout=5000)
        page.wait_for_selector(".job-card", timeout=5000)
        log("job card created:", page.inner_text(".job-title"), "|", page.inner_text(".job-percent"))
        page.screenshot(path=str(SHOTS / "05-tasks-running.png"), full_page=False)

        # 5. Settings drawer
        page.click("#openSettings")
        page.wait_for_selector("#settingsDrawer.is-open")
        env_rows = page.locator("#envList li").all_inner_texts()
        log("env rows:", len(env_rows))
        assert any("videodl v0.9.1" in r for r in env_rows)
        page.screenshot(path=str(SHOTS / "06-settings.png"))
        page.select_option("#optSource", "WebMediaGrabber")
        page.fill("#optProxy", "")
        page.click("#saveOptions")
        page.wait_for_selector("#settingsDrawer:not(.is-open)", state="attached")
        assert page.evaluate("JSON.parse(localStorage.getItem('reelporter-options-v1')).source") == "WebMediaGrabber"
        page.click("#openSettings")
        page.click("#resetOptions")
        page.click("#closeSettings")

        # 6. Mobile layout
        mobile = browser.new_context(viewport={"width": 390, "height": 844}, locale="zh-CN", is_mobile=True)
        mp = mobile.new_page()
        mp.on("pageerror", lambda e: page_errors.append("mobile: " + str(e)))
        mp.goto(BASE, wait_until="networkidle")
        mp.wait_for_timeout(500)
        assert "is-error" not in (mp.get_attribute("#engineChip", "class") or "")
        overflow = mp.evaluate("document.documentElement.scrollWidth - window.innerWidth")
        log("mobile horizontal overflow px:", overflow)
        assert overflow <= 1, overflow
        mp.screenshot(path=str(SHOTS / "07-mobile-home.png"), full_page=True)
        mobile.close()
        ctx.close()
        browser.close()

    log("console errors:", json.dumps(console_errors, ensure_ascii=False))
    log("page errors:", json.dumps(page_errors, ensure_ascii=False))
    assert not page_errors, page_errors
    log("UI_CHECK_OK")


if __name__ == "__main__":
    main()
