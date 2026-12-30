from __future__ import annotations

import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR.parent))

from astrbot_plugin_hakimi_media import web_image_search as wis

try:
    from PIL import Image as PILImage
except ImportError:
    PILImage = None


def _make_png_bytes(width: int = 600, height: int = 800, color=(80, 120, 220)) -> bytes:
    if PILImage is not None:
        buf = io.BytesIO()
        im = PILImage.new("RGB", (width, height), color)
        im.save(buf, format="PNG")
        return buf.getvalue()
    return b"\x89PNG\r\n\x1a\n" + bytes(color) * 40


def _make_webp_bytes(width: int = 640, height: int = 480, color=(120, 60, 200)) -> bytes:
    buf = io.BytesIO()
    im = PILImage.new("RGB", (width, height), color)
    im.save(buf, format="WEBP")
    return buf.getvalue()


class WebImageSearchUnitTests(unittest.TestCase):
    def test_ssrf_guard_blocks_private_loopback_and_non_http(self):
        def _ip(*octets: int) -> str:
            return ".".join(str(x) for x in octets)

        fake_private_dns = lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (_ip(172, 18, 0, 3), port))
        ]
        fake_public_dns = lambda host, port, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (_ip(93, 184, 216, 34), port))
        ]

        blocked = [
            "",
            "file:///etc/passwd",
            "ftp://example.com/a.png",
            "http://127.0.0.1:6185/",
            "http://[::1]:6099/",
            "http://[::ffff:127.0.0.1]/a.png",
            f"http://{_ip(10, 0, 0, 5)}/a.png",
            f"http://{_ip(172, 18, 0, 2)}:6099/api",
            f"http://{_ip(169, 254, 169, 254)}/latest/meta-data/",
            "http://localhost/test.png",
            "http://napcat:6099/test.png",
            "http://astrbot.local/a.png",
        ]
        for url in blocked:
            ok, reason = wis.validate_public_http_url(url, resolver=fake_public_dns)
            self.assertFalse(ok, f"Expected blocked for {url}, got ok (reason={reason})")

        ok_priv, _ = wis.validate_public_http_url(
            "https://internal.example.com/pic.png", resolver=fake_private_dns
        )
        self.assertFalse(ok_priv)

        ok_pub, reason_pub = wis.validate_public_http_url(
            "https://cdn.example.com/art.png", resolver=fake_public_dns
        )
        self.assertTrue(ok_pub, f"Expected public URL allowed, got {reason_pub}")

    def test_infer_referer_and_normalize_bilibili_url(self):
        self.assertEqual(
            wis.infer_referer("https://i0.hdslb.com/bfs/archive/abc.jpg"),
            "https://www.bilibili.com/",
        )
        self.assertEqual(
            wis.infer_referer("https://wx1.sinaimg.cn/large/abc.jpg"),
            "https://weibo.com/",
        )
        self.assertEqual(
            wis.normalize_bilibili_image_url("//i1.hdslb.com/bfs/new_dyn/abc.png" + "@640w_360h.webp"),
            "https://i1.hdslb.com/bfs/new_dyn/abc.png",
        )

    def test_ranking_demotes_guide_banners_and_prefers_wiki_and_bilibili(self):
        cands = [
            wis.ImageCandidate(
                url="https://media.9game.cn/gamebase/banner.png",
                title="绝区零德蕾琪娜小挽昼邀约对话选择推荐",
                source_name="360_images",
                width=650,
                height=260,
            ),
            wis.ImageCandidate(
                url="https://patchwiki.biligame.com/images/zzz/4/40/wanzhou.png",
                title="文件:建模-NPC-德蕾琪娜·挽昼.png",
                source_name="biligame_zzz",
                width=720,
                height=1160,
            ),
            wis.ImageCandidate(
                url="https://i2.hdslb.com/bfs/new_dyn/wanzhou_hd.png",
                title="绝区零 德蕾琪娜 挽昼 官方立绘高清",
                source_name="bilibili_article",
                width=1440,
                height=2160,
            ),
        ]
        ranked = wis.rank_candidates(cands, "绝区零 德蕾琪娜 挽昼 官方立绘")
        self.assertNotEqual(ranked[0].source_name, "360_images")
        self.assertEqual(ranked[-1].url, "https://media.9game.cn/gamebase/banner.png")

    def test_parse_bilibili_search_and_mediawiki_and_html(self):
        bili_payload = json.dumps(
            {
                "code": 0,
                "data": {
                    "result": [
                        {
                            "title": "<em>终末地</em> 庄方宜 新皮肤旗袍立绘",
                            "image_urls": ["//i2.hdslb.com/bfs/new_dyn/zfy.png" + "@480w.webp"],
                            "arcurl": "https://www.bilibili.com/read/cv123",
                        }
                    ]
                },
            }
        ).encode("utf-8")
        bili_cands = wis.parse_bilibili_search_results(bili_payload, search_type="article")
        self.assertEqual(len(bili_cands), 1)
        self.assertEqual(bili_cands[0].url, "https://i2.hdslb.com/bfs/new_dyn/zfy.png")
        self.assertEqual(bili_cands[0].source_name, "bilibili_article")

        html_doc = (
            '<html><head><title>终末地 2.0 华法琳立绘</title>'
            '<meta property="og:image" content="/assets/warfarin-og.png"></head>'
            '<body><img src="/assets/favicon.ico">'
            '<img data-src="https://cdn.example.com/warfarin-full.jpg" alt="华法琳立绘" width="1080" height="1440">'
            "</body></html>"
        ).encode("utf-8")
        page_cands = wis.extract_images_from_html(html_doc, "https://endfield.example.com/news/1")
        urls = [c.url for c in page_cands]
        self.assertIn("https://endfield.example.com/assets/warfarin-og.png", urls)
        self.assertIn("https://cdn.example.com/warfarin-full.jpg", urls)
        self.assertNotIn("https://endfield.example.com/assets/favicon.ico", urls)

    def test_verify_and_normalize_enforces_hd_resolution(self):
        with self.assertRaises(ValueError):
            wis.verify_and_normalize_image_bytes(b"<html>403 Forbidden</html>")

        png = _make_png_bytes(600, 800)
        norm, ext, w, h, mime = wis.verify_and_normalize_image_bytes(png)
        self.assertEqual((ext, mime), ("png", "image/png"))
        if PILImage is not None:
            self.assertEqual((w, h), (600, 800))
            low_banner = _make_png_bytes(650, 260)
            with self.assertRaises(ValueError):
                wis.verify_and_normalize_image_bytes(low_banner)
            webp = _make_webp_bytes(640, 480)
            norm_w, ext_w, ww, wh, mime_w = wis.verify_and_normalize_image_bytes(webp)
            self.assertIn(ext_w, ("jpg", "png"))
            self.assertIn(mime_w, ("image/jpeg", "image/png"))
            self.assertEqual((ww, wh), (640, 480))
            self.assertGreater(len(norm_w), 64)

    def test_search_and_download_parallel_sources_dedup_and_source_url(self):
        img1 = _make_png_bytes(720, 1160, (10, 20, 30))
        img2 = _make_png_bytes(1280, 720, (200, 100, 50))
        low_banner = _make_png_bytes(650, 260, (50, 50, 50))

        def fake_get(url, *, headers=None, timeout=10.0, max_bytes=0):
            if "wiki.biligame.com/zzz/api.php" in url:
                payload = json.dumps(
                    {
                        "query": {
                            "pages": {
                                "1": {
                                    "title": "文件:建模-NPC-德蕾琪娜·挽昼.png",
                                    "imageinfo": [
                                        {
                                            "url": "https://patchwiki.biligame.com/images/zzz/wanzhou.png",
                                            "width": 720,
                                            "height": 1160,
                                            "mime": "image/png",
                                        }
                                    ],
                                }
                            }
                        }
                    }
                ).encode("utf-8")
                return 200, url, "application/json", payload
            if "api.bilibili.com/x/web-interface/search/type" in url:
                payload = json.dumps(
                    {
                        "code": 0,
                        "data": {
                            "result": [
                                {
                                    "title": "绝区零 挽昼 高清立绘",
                                    "image_urls": ["//i2.hdslb.com/bfs/new_dyn/wanzhou2.png"],
                                    "pic": "//i2.hdslb.com/bfs/new_dyn/wanzhou2.png",
                                }
                            ]
                        },
                    }
                ).encode("utf-8")
                return 200, url, "application/json", payload
            if url.startswith("https://image.so.com/j"):
                payload = json.dumps(
                    {
                        "list": [
                            {
                                "title": "绝区零挽昼邀约攻略",
                                "img": "https://media.9game.cn/banner.png",
                                "width": "650",
                                "height": "260",
                            }
                        ]
                    }
                ).encode("utf-8")
                return 200, url, "application/json", payload
            if url == "https://patchwiki.biligame.com/images/zzz/wanzhou.png":
                return 200, url, "image/png", img1
            if url == "https://i2.hdslb.com/bfs/new_dyn/wanzhou2.png":
                return 200, url, "image/png", img2
            if url == "https://media.9game.cn/banner.png":
                return 200, url, "image/png", low_banner
            if url == "https://news.example.com/post":
                page = b'<html><head><meta property="og:image" content="https://i2.hdslb.com/bfs/new_dyn/wanzhou2.png"></head></html>'
                return 200, url, "text/html; charset=utf-8", page
            raise RuntimeError(f"unexpected url: {url}")

        with tempfile.TemporaryDirectory() as tmp:
            res = wis.search_and_download_images(
                "绝区零 德蕾琪娜 挽昼 立绘",
                count=3,
                output_dir=tmp,
                http_get=fake_get,
            )
            self.assertEqual(len(res), 2)  # 650x260 banner rejected in HD pass!
            hosts = [r.source_host for r in res]
            self.assertIn("patchwiki.biligame.com", hosts)
            self.assertIn("i2.hdslb.com", hosts)
            self.assertNotIn("media.9game.cn", hosts)

            res_page = wis.search_and_download_images(
                "挽昼",
                count=1,
                source_url="https://news.example.com/post",
                output_dir=tmp,
                http_get=fake_get,
            )
            self.assertEqual(len(res_page), 1)
            self.assertEqual(res_page[0].source_name, "webpage")


if __name__ == "__main__":
    unittest.main()
