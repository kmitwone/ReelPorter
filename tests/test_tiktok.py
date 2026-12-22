"""Unit tests for TikTok short-drama catalog expansion and playback URL extraction."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class TikTokTests(unittest.TestCase):
    def setUp(self):
        from reelporter import tiktok

        self.tiktok = tiktok

    def test_match_shortdrama_url(self):
        self.assertEqual(
            self.tiktok.match_shortdrama_url("https://www.tiktok.com/shortdrama/episode/7717675823189791765/1"),
            {"drama_id": "7717675823189791765", "episode": "1"},
        )
        self.assertEqual(
            self.tiktok.match_shortdrama_url("https://www.tiktok.com/shortdrama/episode/7717675823189791765/74?item_id=1"),
            {"drama_id": "7717675823189791765", "episode": "74"},
        )
        self.assertIsNone(self.tiktok.match_shortdrama_url("https://www.tiktok.com/@user/video/123"))
        self.assertIsNone(self.tiktok.match_shortdrama_url("https://www.bilibili.com/video/BV1xx"))

    def test_extract_playback_urls_prefers_highest_bitrate(self):
        item = {
            "itemInfo": {
                "itemStruct": {
                    "id": "1",
                    "video": {
                        "playAddr": "https://cdn.example/default.mp4",
                        "downloadAddr": "https://cdn.example/download.mp4",
                        "bitrateInfo": [
                            {"Bitrate": 1000, "PlayAddr": {"DataSize": 500, "UrlList": ["https://cdn.example/low.mp4"]}},
                            {"Bitrate": 5000, "PlayAddr": {"DataSize": 9000, "UrlList": ["https://cdn.example/high.mp4"]}},
                        ],
                    },
                }
            }
        }
        urls = self.tiktok.extract_playback_urls(item["itemInfo"]["itemStruct"])
        self.assertEqual(urls[0], "https://cdn.example/high.mp4")
        self.assertIn("https://cdn.example/default.mp4", urls)
        self.assertIn("https://cdn.example/download.mp4", urls)
        self.assertEqual(len(urls), len(set(urls)))

    def test_extract_item_struct_variants(self):
        self.assertEqual(self.tiktok.extract_item_struct({"itemInfo": {"itemStruct": {"id": "1"}}})["id"], "1")
        self.assertEqual(self.tiktok.extract_item_struct({"itemInfo": {"item": {"id": "2"}}})["id"], "2")
        self.assertIsNone(self.tiktok.extract_item_struct({"itemInfo": {}}))

    def test_parse_cookie_header(self):
        cookies = self.tiktok.parse_cookie_header("Cookie: sessionid=abc; tt_chain_token=xyz=1; empty=")
        self.assertEqual([c["name"] for c in cookies], ["sessionid", "tt_chain_token", "empty"])
        self.assertEqual(cookies[1]["value"], "xyz=1")
        self.assertEqual(cookies[0]["domain"], ".tiktok.com")

    def test_engine_catalog_expansion_without_login(self):
        from reelporter import engine

        fake = {
            "drama_id": "7717675823189791765",
            "title": "My Lottery Prize, Not My Brother's",
            "cover": None,
            "unique_id": "zebrafilm1",
            "episodes": [
                {
                    "item_id": f"item-{n}",
                    "episode": n,
                    "title": f"第 {n:02d} 集 · My Lottery Prize, Not My Brother's",
                    "description": f"My Lottery Prize, Not My Brother's EP{n}",
                    "duration": 60.0,
                    "cover": None,
                    "page_url": f"https://www.tiktok.com/shortdrama/episode/7717675823189791765/{n}?item_id=item-{n}",
                    "source": "TikTokShortDramaClient",
                    "platform": "TikTok 短剧",
                }
                for n in range(1, 5)
            ],
            "total_expected": 4,
            "truncated": False,
            "missing": [],
        }
        with mock.patch.object(self.tiktok, "fetch_catalog", return_value=fake):
            parsed = engine.parse_url(
                "https://www.tiktok.com/shortdrama/episode/7717675823189791765/1", {}
            )
        self.assertEqual(len(parsed["items"]), 4)
        self.assertEqual(parsed["title"], "My Lottery Prize, Not My Brother's")
        self.assertEqual(parsed["source"], "TikTokShortDramaClient")
        self.assertTrue(parsed["requires_login"])
        self.assertTrue(any("Cookie" in warning for warning in parsed["warnings"]))
        self.assertEqual(parsed["items"][0]["page_url"].split("?")[1], "item_id=item-1")

    def test_lazy_tiktok_requires_login_cookie(self):
        from reelporter import engine

        item = {
            "source": "TikTokShortDramaClient",
            "page_url": "https://www.tiktok.com/shortdrama/episode/7717675823189791765/1?item_id=item-1",
            "title": "EP1",
        }
        with self.assertRaises(engine.EngineError) as ctx:
            engine.LazyResolver(engine.EngineOptions()).resolve(item, Path("data/tmp"))
        self.assertEqual(ctx.exception.code, "tiktok_login_required")
        self.assertIn("Cookie", ctx.exception.message)

    def test_shortdrama_browser_download_end_to_end(self):
        """A logged-in TikTok episode must resolve through the browser adapter and download as MP4."""
        from reelporter import engine
        from reelporter import tiktok as tiktok_mod

        sample_url = "https://cdn.example.test/episode-1.mp4"
        fake_node = {
            "itemInfo": {
                "itemStruct": {
                    "id": "item-1",
                    "video": {
                        "playAddr": sample_url,
                        "duration": 72,
                        "cover": "https://cdn.example.test/cover.jpg",
                    },
                }
            }
        }

        class FakeSession:
            def __init__(self, options):
                self.options = options

            def resolve_episode(self, item):
                return {
                    "download_url": sample_url,
                    "title": item.get("title") or "第 01 集",
                    "cover": None,
                    "duration": 72,
                    "item_id": item["item_id"],
                    "page_url": item["page_url"],
                    "playback_urls": [sample_url],
                }

            def close(self):
                pass

        item = {
            "source": "TikTokShortDramaClient",
            "page_url": "https://www.tiktok.com/shortdrama/episode/7717675823189791765/1?item_id=item-1",
            "title": "第 01 集 · My Lottery Prize",
            "cover": None,
            "duration": 72,
            "episode": 1,
            "token": "",
        }
        captured = []

        class FakeDownloadClient:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def download(self, video_infos, num_threadings=1, request_overrides=None):
                info = video_infos[0]
                captured.append(info)
                Path(info.save_path).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 4096)
                return [info]

        with tempfile.TemporaryDirectory(prefix="tiktok-e2e-") as tmp:
            out_dir = Path(tmp)
            resolver = engine.LazyResolver(engine.EngineOptions(cookies="sessionid=fake"))
            resolver._tiktok_session = FakeSession(resolver.options)
            info = resolver.resolve(item, out_dir)
            self.assertEqual(info.download_url, sample_url)
            self.assertEqual(info.default_download_headers.get("Referer"), item["page_url"])
            self.assertEqual(info.download_with_ffmpeg, False)
            with mock.patch.object(engine, "_make_download_client", return_value=FakeDownloadClient()):
                path = engine.download_one(info, item, 1, out_dir, engine.EngineOptions(), lambda v, t: None, lambda: False)
            self.assertTrue(path.exists())
            self.assertEqual(path.suffix, ".mp4")
            self.assertTrue(path.name.startswith("01 - 第 01 集"))
            self.assertEqual(captured[0].download_url, sample_url)

    def test_catalog_pagination_and_dedupe(self):
        from reelporter import tiktok as tk

        pages = [
            {
                "statusCode": 0,
                "cursor": "24",
                "hasMore": True,
                "totalEpisodeCount": 74,
                "itemList": [
                    {"id": f"i{n}", "desc": f"My Drama EP{n}", "dramaInfo": {"DramaVideoData": {"EpisodeNumber": n}}, "video": {"duration": 60 + n, "cover": f"https://img/{n}.jpg"}} for n in range(1, 49)
                ],
            },
            {
                "statusCode": 0,
                "cursor": "48",
                "hasMore": False,
                "totalEpisodeCount": 74,
                "itemList": [
                    {"id": f"i{n}", "desc": f"My Drama EP{n}", "dramaInfo": {"DramaVideoData": {"EpisodeNumber": n}}, "video": {"duration": 60 + n, "cover": f"https://img/{n}.jpg"}} for n in range(49, 75)
                ],
            },
        ]

        def fake_get(self, path, params, options, referer):
            if "/api/drama/detail/" in path:
                return {"statusCode": 0, "dramaInfo": {"dramaID": "777", "dramaName": "My Drama", "numVideos": 74, "cover": {"urlList": ["https://img/cover.jpg"]}}}
            if params.get("cursor") == "0":
                return pages[0]
            if params.get("cursor") == "24":
                return pages[1]
            return {"statusCode": 0, "itemList": [], "hasMore": False}

        with mock.patch.object(tk, "_get_json", fake_get):
            catalog = tk.fetch_catalog("777", mock.Mock(cookies="", proxy=""))
        eps = [e["episode"] for e in catalog["episodes"]]
        self.assertEqual(eps, list(range(1, 75)))
        self.assertEqual(catalog["total_expected"], 74)
        self.assertEqual(catalog["missing"], [])
        self.assertFalse(catalog["truncated"])
        self.assertEqual(catalog["episodes"][0]["title"], "第 01 集 · My Drama")
        self.assertEqual(catalog["episodes"][0]["duration"], 61.0)
        self.assertIn("item_id=i1", catalog["episodes"][0]["page_url"])

    def test_catalog_missing_episode_reported(self):
        from reelporter import tiktok as tk

        def fake_get(self, path, params, options, referer):
            if "/detail/" in path:
                return {"dramaInfo": {"dramaName": "X", "numVideos": 5}}
            return {
                "itemList": [
                    {"id": f"i{n}", "desc": f"X EP{n}", "dramaInfo": {"DramaVideoData": {"EpisodeNumber": n}}, "video": {"duration": 10}}
                    for n in (1, 3, 4)
                ],
                "cursor": "3",
                "hasMore": False,
                "totalEpisodeCount": 5,
            }

        with mock.patch.object(tk, "_get_json", fake_get):
            catalog = tk.fetch_catalog("9", mock.Mock(cookies="", proxy=""))
        self.assertEqual([e["episode"] for e in catalog["episodes"]], [1, 3, 4])
        self.assertEqual(catalog["missing"], [2, 5])
        self.assertFalse(catalog["truncated"])