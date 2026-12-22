"""Integration tests for ReelPorter (offline, isolated data directory)."""
from __future__ import annotations

import http.server
import io
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class StudioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="reelporter-test-")
        os.environ["REELPORTER_DATA"] = cls.tmp.name
        import importlib

        from reelporter import config

        importlib.reload(config)
        from reelporter import db

        importlib.reload(db)
        cls.config = config
        cls.db = db
        cls.media_dir = Path(cls.tmp.name) / "media"
        cls.media_dir.mkdir(parents=True, exist_ok=True)
        cls._make_clips()
        cls._start_media_server()
        from reelporter.server import create_app

        cls.app = create_app()
        cls.app.config["TESTING"] = True
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    @classmethod
    def _make_clips(cls):
        ffmpeg = "ffmpeg"
        specs = [
            ("clip-a.mp4", "red", "640x360", "30", "2", "440", None),
            ("clip-b.mp4", "blue", "640x360", "30", "2", "440", None),
            # Different resolution + frame rate + audio rate to force the normalize/re-encode path.
            ("clip-c.mp4", "green", "480x640", "24", "2", "22050", "mono"),
        ]
        for name, color, size, fps, dur, rate, layout in specs:
            out = cls.media_dir / name
            cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"color=c={color}:s={size}:r={fps}:d={dur}"]
            if layout:
                cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={rate}:duration={dur}", "-ac", "1"]
            else:
                cmd += ["-f", "lavfi", "-i", f"sine=frequency=660:sample_rate={rate}:duration={dur}", "-ac", "2"]
            cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out)]
            subprocess.run(cmd, check=True, timeout=60)
        # No-audio clip for the silent-track fallback.
        out = cls.media_dir / "clip-silent.mp4"
        subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=yellow:s=640x360:r=30:d=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)],
            check=True,
            timeout=60,
        )

    @classmethod
    def _start_media_server(cls):
        directory = str(cls.media_dir)

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=directory, **kwargs)

            def log_message(self, *args):
                pass

        cls.httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        cls.httpd.daemon_threads = True
        cls.media_port = cls.httpd.server_address[1]
        cls.http_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.http_thread.start()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.media_port}/{name}"

    def parse_and_get_info(self, name: str) -> tuple[dict, object]:
        resp = self.client.post("/api/parse", json={"url": self.url(name), "options": {}})
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        data = resp.get_json()
        item = data["items"][0]
        from reelporter import engine

        info = engine._cache_get(item["token"])
        self.assertIsNotNone(info, "parsed item should be cached for submission")
        return item, info

    def wait_job(self, job_id: str, timeout: float = 90) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            resp = self.client.get(f"/api/jobs/{job_id}")
            job = resp.get_json()["job"]
            if job["status"] not in ("queued", "running", "cancelling"):
                return job
            time.sleep(0.25)
        self.fail(f"job {job_id} did not finish in {timeout}s: {job}")

    # ------------------------------------------------------------------ tests
    def test_01_health_and_static(self):
        data = self.client.get("/api/health").get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["engine"]["ready"])
        self.assertEqual(len(data["engine"]["platforms"]), 70)
        self.assertEqual(len(data["engine"]["common_sources"]), 37)
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("ReelPorter", page.get_data(as_text=True))

    def test_02_parse_direct_url_and_validation(self):
        resp = self.client.post("/api/parse", json={"url": self.url("clip-a.mp4"), "options": {}})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertFalse(data["collection"])
        self.assertEqual(len(data["items"]), 1)
        self.assertEqual(data["items"][0]["source"], "WebMediaGrabber")
        # invalid / empty / non-http inputs
        for body in ({}, {"url": "  "}, {"url": "ftp://example.com/a.mp4"}, {"url": "not a url"}):
            r = self.client.post("/api/parse", json=body)
            self.assertEqual(r.status_code, 400, body)
            self.assertFalse(r.get_json()["ok"])
        # bad parser source and proxy rejected
        r = self.client.post("/api/parse", json={"url": self.url("clip-a.mp4"), "options": {"source": "BadSource;drop"}})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/parse", json={"url": self.url("clip-a.mp4"), "options": {"proxy": "socks9://evil"}})
        self.assertEqual(r.status_code, 400)
        # explicit valid source works
        r = self.client.post("/api/parse", json={"url": self.url("clip-a.mp4"), "options": {"source": "WebMediaGrabber"}})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

    def test_03_batch_download_and_archive_download(self):
        items = []
        for name in ("clip-a.mp4", "clip-b.mp4"):
            item, _ = self.parse_and_get_info(name)
            items.append({k: item.get(k) for k in ("token", "title", "source", "page_url", "duration", "cover", "lazy")})
        resp = self.client.post("/api/jobs", json={"mode": "download", "title": "批量测试", "items": items, "options": {}})
        self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
        job = self.wait_job(resp.get_json()["job"]["id"])
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(job["progress"], 100)
        self.assertEqual(len(job["items"]), 2)
        self.assertTrue(all(it["status"] == "completed" and it["file_id"] for it in job["items"]))
        self.assertEqual(len(job["files"]), 2)
        self.assertTrue(job["has_archive"])
        for f in job["files"]:
            stream = self.client.get(f"/api/files/{f['id']}/stream")
            self.assertEqual(stream.status_code, 200)
            self.assertEqual(stream.headers.get("Accept-Ranges"), "bytes")
            stream.close()
            ranged = self.client.get(f"/api/files/{f['id']}/stream", headers={"Range": "bytes=0-99"})
            self.assertEqual(ranged.status_code, 206)
            self.assertEqual(len(ranged.data), 100)
            ranged.close()
            dl = self.client.get(f["download_url"])
            self.assertEqual(dl.status_code, 200)
            self.assertIn("attachment", dl.headers.get("Content-Disposition", ""))
            self.assertEqual(len(dl.data), f["size"])
            dl.close()
        # Archive endpoint returns a valid zip containing both files.
        arc = self.client.get(f"/api/jobs/{job['id']}/archive")
        self.assertEqual(arc.status_code, 200)
        zf = zipfile.ZipFile(io.BytesIO(arc.data))
        names = zf.namelist()
        self.assertEqual(len(names), 2)
        self.assertTrue(all(zf.read(n) for n in names))
        arc.close()
        # Library batch archive via POST
        ids = [f["id"] for f in job["files"]]
        arc2 = self.client.post("/api/files/archive", json={"ids": ids})
        self.assertEqual(arc2.status_code, 200)
        self.assertEqual(len(zipfile.ZipFile(io.BytesIO(arc2.data)).namelist()), 2)
        arc2.close()
        # Delete one file from disk + DB; the record and endpoint disappear.
        target = job["files"][0]
        dele = self.client.delete(f"/api/files/{target['id']}")
        self.assertEqual(dele.status_code, 200)
        self.assertEqual(self.client.get(target["download_url"]).status_code, 404)
        self.assertFalse(Path(target["path"]).exists())
        self.assertTrue(Path(job["files"][1]["path"]).exists())

    def test_04_rejects_bad_job_payloads(self):
        item, _ = self.parse_and_get_info("clip-a.mp4")
        slim = {k: item.get(k) for k in ("token", "title", "source", "page_url", "duration", "cover", "lazy")}
        cases = [
            {"mode": "download", "items": [], "options": {}},
            {"mode": "merge", "items": [slim], "options": {}},
            {"mode": "weird", "items": [slim], "options": {}},
            {"mode": "download", "items": [dict(slim, token="missing-token", page_url="")], "options": {}},
            {"mode": "download", "items": "not-a-list", "options": {}},
        ]
        for body in cases:
            r = self.client.post("/api/jobs", json=body)
            self.assertGreaterEqual(r.status_code, 400, body)
            self.assertFalse(r.get_json()["ok"])
        # a duplicate token is collapsed into a single item
        r = self.client.post("/api/jobs", json={"mode": "download", "items": [slim, slim], "options": {}})
        self.assertEqual(r.status_code, 201)
        job = self.wait_job(r.get_json()["job"]["id"])
        self.assertEqual(len(job["items"]), 1)
        self.assertEqual(job["status"], "completed")

    def test_05_merge_same_format_copy(self):
        items = []
        for name in ("clip-a.mp4", "clip-b.mp4"):
            item, _ = self.parse_and_get_info(name)
            items.append({k: item.get(k) for k in ("token", "title", "source", "page_url", "duration", "cover", "lazy")})
        resp = self.client.post("/api/jobs", json={"mode": "merge", "title": "无损合并", "items": items, "options": {}})
        self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
        job = self.wait_job(resp.get_json()["job"]["id"], timeout=120)
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(job["progress"], 100)
        self.assertEqual([f["kind"] for f in job["files"]], ["merged"])
        merged = job["files"][0]
        self.assertEqual(merged["id"], job["output_file_id"])
        self.assertTrue(merged["name"].startswith("无损合并") and merged["name"].endswith(".mp4"))
        self.assertAlmostEqual(merged["duration"], 4.0, delta=0.35)
        self.assertEqual((merged["width"], merged["height"]), (640, 360))
        self.assertTrue(Path(merged["path"]).exists())
        dl = self.client.get(merged["download_url"])
        self.assertEqual(dl.status_code, 200)
        self.assertGreater(len(dl.data), 1000)
        dl.close()
        from reelporter import engine

        meta = engine.probe_media(Path(merged["path"]))
        self.assertTrue(meta["has_video"] and meta["has_audio"])
        # A lossless stream-copy merge is much faster than a re-encode and keeps the exact input streams.
        self.assertEqual(meta["video_codec"], "h264")
        self.assertEqual(meta["audio_codec"], "aac")
        # parts directory is cleaned up after a successful merge
        self.assertFalse((Path(merged["path"]).parent.parent / "parts").exists())

    def test_06_merge_mixed_formats_reencode_and_silent_clip(self):
        items = []
        for name in ("clip-a.mp4", "clip-c.mp4", "clip-silent.mp4"):
            item, _ = self.parse_and_get_info(name)
            items.append({k: item.get(k) for k in ("token", "title", "source", "page_url", "duration", "cover", "lazy")})
        resp = self.client.post("/api/jobs", json={"mode": "merge", "title": "混合合并", "items": items, "options": {}})
        self.assertEqual(resp.status_code, 201)
        job = self.wait_job(resp.get_json()["job"]["id"], timeout=150)
        self.assertEqual(job["status"], "completed", job)
        self.assertEqual(len(job["files"]), 1)
        merged = job["files"][0]
        self.assertAlmostEqual(merged["duration"], 6.0, delta=0.6)
        # The 480x640 portrait clip is fitted (letterboxed, never cropped) into a 640x640 canvas.
        self.assertEqual((merged["width"], merged["height"]), (640, 640))
        from reelporter import engine

        meta = engine.probe_media(Path(merged["path"]))
        self.assertTrue(meta["has_video"])
        self.assertTrue(meta["has_audio"], "silent input must be padded with an audio track")
        self.assertEqual(meta["audio_codec"], "aac")

    def test_07_merge_partial_failure_keeps_parts(self):
        item_ok, _ = self.parse_and_get_info("clip-a.mp4")
        slim = {k: item_ok.get(k) for k in ("token", "title", "source", "page_url", "duration", "cover", "lazy")}
        bad = dict(slim, token="lazy-bad-token", page_url=self.url("does-not-exist.mp4"), lazy=True, title="失效分集")
        resp = self.client.post("/api/jobs", json={"mode": "merge", "title": "部分失败", "items": [slim, bad], "options": {}})
        self.assertEqual(resp.status_code, 201)
        job = self.wait_job(resp.get_json()["job"]["id"])
        self.assertEqual(job["status"], "failed", job)
        self.assertIn("至少需要 2 集", job["error"])
        self.assertEqual(len(job["files"]), 1, "successfully downloaded part must remain available")
        self.assertEqual(job["files"][0]["kind"], "video")
        # 2 good + 1 bad still merges the good ones and marks partial
        item2, _ = self.parse_and_get_info("clip-b.mp4")
        slim2 = {k: item2.get(k) for k in ("token", "title", "source", "page_url", "duration", "cover", "lazy")}
        resp = self.client.post("/api/jobs", json={"mode": "merge", "title": "两好一坏", "items": [slim, bad, slim2], "options": {}})
        job = self.wait_job(resp.get_json()["job"]["id"], timeout=120)
        self.assertEqual(job["status"], "partial", job)
        self.assertEqual(len(job["files"]), 1)
        self.assertEqual(job["files"][0]["kind"], "merged")
        self.assertAlmostEqual(job["files"][0]["duration"], 4.0, delta=0.4)

    def test_08_cancel_job(self):
        item, _ = self.parse_and_get_info("clip-a.mp4")
        slim = {k: item.get(k) for k in ("token", "title", "source", "page_url", "duration", "cover", "lazy")}
        created = self.client.post("/api/jobs", json={"mode": "download", "items": [slim], "options": {}}).get_json()["job"]
        r = self.client.post(f"/api/jobs/{created['id']}/cancel")
        self.assertEqual(r.status_code, 200)
        job = self.wait_job(created["id"])
        self.assertIn(job["status"], ("cancelled", "completed"), job)
        # Cancelling an already-finished job is an idempotent no-op.
        r2 = self.client.post(f"/api/jobs/{created['id']}/cancel")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["job"]["status"], job["status"])
        # nonexistent job -> 404
        self.assertEqual(self.client.post("/api/jobs/nope/cancel").status_code, 404)
        self.assertEqual(self.client.get("/api/jobs/nope").status_code, 404)

    def test_09_request_guards(self):
        self.assertEqual(self.client.post("/api/jobs", data="bad", content_type="application/json").status_code, 400)
        self.assertEqual(self.client.post("/api/files/archive", json={"ids": "x"}).status_code, 400)
        self.assertEqual(self.client.post("/api/files/archive", json={"ids": ["missing"]}).status_code, 404)
        self.assertEqual(self.client.get("/api/files/missing/download").status_code, 404)
        self.assertEqual(self.client.get("/api/nope").status_code, 404)
        too_many = [{"token": str(i)} for i in range(301)]
        self.assertEqual(self.client.post("/api/jobs", json={"mode": "download", "items": too_many, "options": {}}).status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
