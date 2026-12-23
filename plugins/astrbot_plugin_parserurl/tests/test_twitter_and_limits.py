import asyncio
import base64
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from bs4 import BeautifulSoup

from astrbot.api.all import MessageChain
from astrbot.core.message.components import Nodes, Plain, Reply, Video
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from data.plugins.astrbot_plugin_parserurl.core.data import (
    ParseResult,
    Platform,
    VideoContent,
)
from data.plugins.astrbot_plugin_parserurl.core.download import Downloader
from data.plugins.astrbot_plugin_parserurl.core.exception import (
    DurationLimitException,
    SizeLimitException,
    VideoDownloadSkippedException,
)
from data.plugins.astrbot_plugin_parserurl.core.forward_level import (
    ForwardLevel,
    skip_video_downloads,
)
from data.plugins.astrbot_plugin_parserurl.core.parsers.twitter import (
    TwitterParser,
    TwitterVideoCandidate,
    _extract_direct_twimg_url,
    _format_trim_notice,
    _parse_duration_seconds,
)
from data.plugins.astrbot_plugin_parserurl.core.sender import (
    MessageSender,
    format_duration_limit_tip,
    format_size_limit_tip,
)
from data.plugins.astrbot_plugin_parserurl.tests.test_forward_level import (
    _make_plugin_config,
    _make_plugin_instance,
)


def _make_twitter_config(monkeypatch, tmp_path: Path, overrides: dict | None = None):
    merged = {
        "parsers_template": [
            {
                "__template_key": "twitter",
                "enable": True,
                "use_proxy": False,
                "cookies": "",
                "show_preview_detail": False,
            }
        ]
    }
    if overrides:
        merged.update(overrides)
    return _make_plugin_config(monkeypatch, tmp_path, merged)


def _fake_snapcdn_url(direct_url: str) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"url": direct_url}).encode()
    ).decode().rstrip("=")
    return f"https://dl.snapcdn.app/get?token=hdr.{payload}.sig"


def _make_html_block(
    duration: str,
    resolutions: list[tuple[str, str]],
    title: str = "测试推特视频",
) -> str:
    btns = "\n".join(
        f'<p><a href="{url}" class="tw-button-dl button dl-success">下载 MP4 ({res})</a></p>'
        for res, url in resolutions
    )
    return f"""
    <div class="tw-video">
      <div class="thumbnail"><img src="https://pbs.twimg.com/thumb/test.jpg"></div>
      <div class="dl-action">{btns}</div>
      <div class="content"><h3>{title}</h3><p>{duration}</p></div>
    </div>
    """


def _make_group_event(message_id: str = "98765"):
    event = object.__new__(AiocqhttpMessageEvent)
    event.unified_msg_origin = "qq-napcat:GroupMessage:100000001"
    event.message_str = "https://x.com/demo/status/123456"
    event.message_obj = SimpleNamespace(
        message_id=message_id,
        group_id="100000001",
        raw_message={
            "message_id": int(message_id),
            "time": 1700000000,
            "self_id": 200000001,
            "group_id": 100000001,
        },
    )
    event.get_messages = lambda: [Plain(event.message_str)]
    event.get_sender_id = lambda: "300000001"
    event.get_self_id = lambda: "200000001"
    event.get_group_id = lambda: "100000001"
    event.is_private_chat = lambda: False
    event.is_at_or_wake_command = False
    event.should_call_llm = MagicMock()
    event.stop_event = MagicMock()
    event.send = AsyncMock()
    event.plain_result = lambda text: MessageEventResult().message(text)
    event.chain_result = lambda segs: MessageChain(list(segs))
    event.bot = SimpleNamespace(set_msg_emoji_like=AsyncMock())
    return event


def _assert_hajimi_persona(text: str):
    assert "本咪" in text
    assert "您" not in text
    assert "（" not in text and "）" not in text
    assert "*" not in text
    assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", text)


def test_persona_limit_messages():
    msgs = [
        format_size_limit_tip(SizeLimitException(110.68, 90), 90),
        format_size_limit_tip(SizeLimitException(max_size_mb=90), 90),
        format_size_limit_tip(SizeLimitException(), None),
        format_duration_limit_tip(DurationLimitException(1205, 15), 15),
        format_duration_limit_tip(DurationLimitException(max_minutes=15), 15),
        format_duration_limit_tip(DurationLimitException(), None),
        _format_trim_notice(
            reason="no_720p",
            limit_mb=90,
            actual_trim_mb=84.5,
            source_size_mb=130.2,
            source_duration=469,
            kept_duration=305,
        ),
        _format_trim_notice(
            reason="720p_still_over",
            limit_mb=90,
            actual_trim_mb=85.1,
            source_size_mb=115.0,
            source_duration=900,
            kept_duration=650,
        ),
        _format_trim_notice(
            reason="720p_still_over",
            limit_mb=90,
            actual_trim_mb=84.0,
        ),
    ]
    for msg in msgs:
        _assert_hajimi_persona(msg)
    assert "110.7 MB" in msgs[0] and "90 MB" in msgs[0]
    assert "20分05秒" in msgs[3] and "15 分钟" in msgs[3]
    assert "没有 720p" in msgs[6] and "5分05秒" in msgs[6]
    assert "720p" in msgs[7] and "10分50秒" in msgs[7]
    assert "  " not in msgs[8]


def test_extract_direct_twimg_url_and_duration_parsing():
    good = "https://video.twimg.com/amplify_video/1/vid/avc1/1280x720/a.mp4?tag=21"
    assert _extract_direct_twimg_url(_fake_snapcdn_url(good)) == good
    evil = "https://evil.example.com/a.mp4"
    assert _extract_direct_twimg_url(_fake_snapcdn_url(evil)) is None
    assert _extract_direct_twimg_url(_fake_snapcdn_url("http://video.twimg.com/a.mp4")) is None
    assert _extract_direct_twimg_url("https://example.com/no-token") is None

    assert _parse_duration_seconds(BeautifulSoup("<p>7:49</p>", "html.parser")) == 469.0
    assert _parse_duration_seconds(BeautifulSoup("<p>1:02:03</p>", "html.parser")) == 3723.0
    assert _parse_duration_seconds(BeautifulSoup("<p><a href='#'>1:23</a></p>", "html.parser")) == 0.0


@pytest.mark.asyncio
async def test_sender_video_only_size_and_duration_tips(monkeypatch, tmp_path):
    cfg, _, _ = _make_twitter_config(monkeypatch, tmp_path)
    renderer = SimpleNamespace(render_card=AsyncMock(return_value=None))
    sender = MessageSender(cfg, renderer)

    async def fail_size():
        raise SizeLimitException(110.68, 90)

    ev1 = _make_group_event("111")
    res1 = ParseResult(
        platform=Platform(name="twitter", display_name="推特"),
        contents=[VideoContent(asyncio.create_task(fail_size()))],
    )
    completed1 = await sender.send_parse_result(
        ev1, res1, on_completion=AsyncMock(), forward_level=ForwardLevel.VIDEO_ONLY
    )
    assert completed1 is False
    assert ev1.send.await_count == 1
    segs1 = ev1.send.await_args.args[0].chain
    assert isinstance(segs1[0], Reply) and segs1[0].id == "111"
    assert isinstance(segs1[1], Plain)
    _assert_hajimi_persona(segs1[1].text)
    assert "110.7 MB" in segs1[1].text

    async def fail_dur():
        raise DurationLimitException(1200, 15)

    ev2 = _make_group_event("222")
    res2 = ParseResult(
        platform=Platform(name="bilibili", display_name="哔哩哔哩"),
        contents=[VideoContent(asyncio.create_task(fail_dur()))],
    )
    completed2 = await sender.send_parse_result(
        ev2, res2, on_completion=AsyncMock(), forward_level=ForwardLevel.VIDEO_ONLY
    )
    assert completed2 is False
    assert ev2.send.await_count == 1
    segs2 = ev2.send.await_args.args[0].chain
    assert isinstance(segs2[0], Reply) and segs2[0].id == "222"
    assert isinstance(segs2[1], Plain)
    assert "此项媒体下载失败" not in segs2[1].text
    _assert_hajimi_persona(segs2[1].text)
    assert "20分钟" in segs2[1].text

    async def skipped():
        raise VideoDownloadSkippedException()

    ev3 = _make_group_event("333")
    res3 = ParseResult(
        platform=Platform(name="twitter", display_name="推特"),
        contents=[VideoContent(asyncio.create_task(skipped()))],
    )
    completed3 = await sender.send_parse_result(
        ev3, res3, on_completion=AsyncMock(), forward_level=ForwardLevel.VIDEO_ONLY
    )
    assert completed3 is False
    assert ev3.send.await_count == 0


@pytest.mark.asyncio
async def test_sender_trimmed_video_notice_and_merge(monkeypatch, tmp_path):
    cfg, _, _ = _make_twitter_config(monkeypatch, tmp_path)
    video_file = tmp_path / "trimmed.mp4"
    video_file.write_bytes(b"mp4")
    renderer = SimpleNamespace(render_card=AsyncMock(return_value=None))
    sender = MessageSender(cfg, renderer)

    notice = _format_trim_notice(
        reason="720p_still_over",
        limit_mb=90,
        actual_trim_mb=84.2,
        source_size_mb=120.5,
        source_duration=600,
        kept_duration=420,
    )

    async def ready():
        return video_file

    ev1 = _make_group_event("444")
    done_cb = AsyncMock()
    vc1 = VideoContent(asyncio.create_task(ready()), notice=notice)
    res1 = ParseResult(platform=Platform(name="twitter", display_name="推特"), contents=[vc1])
    completed1 = await sender.send_parse_result(
        ev1, res1, on_completion=done_cb, forward_level=ForwardLevel.VIDEO_ONLY
    )
    assert completed1 is True
    done_cb.assert_awaited_once()
    assert ev1.send.await_count == 2
    first_chain = ev1.send.await_args_list[0].args[0].chain
    second_chain = ev1.send.await_args_list[1].args[0].chain
    assert isinstance(first_chain[0], Reply) and isinstance(first_chain[1], Plain)
    assert first_chain[1].text == notice
    assert isinstance(second_chain[0], Reply) and isinstance(second_chain[1], Video)

    # ALL mode with preview card + oversized video failure still sends persona tip
    ev_all = _make_group_event("445")
    card_img = tmp_path / "card.png"
    card_img.write_bytes(b"png")
    renderer_card = SimpleNamespace(render_card=AsyncMock(return_value=card_img))
    sender_card = MessageSender(cfg, renderer_card)

    async def fail_big():
        raise SizeLimitException(145.0, 90)

    res_all = ParseResult(
        platform=Platform(name="twitter", display_name="推特"),
        contents=[VideoContent(asyncio.create_task(fail_big()))],
    )
    await sender_card.send_parse_result(
        ev_all, res_all, on_completion=AsyncMock(), forward_level=ForwardLevel.ALL
    )
    assert ev_all.send.await_count == 2
    tip_chain = ev_all.send.await_args_list[1].args[0].chain
    assert isinstance(tip_chain[0], Reply) and isinstance(tip_chain[1], Plain)
    _assert_hajimi_persona(tip_chain[1].text)
    assert "145.0 MB" in tip_chain[1].text

    # force_merge=True puts notice inside Nodes
    cfg.forward_threshold = 1
    ev2 = _make_group_event("555")
    vc2 = VideoContent(asyncio.create_task(ready()), notice=notice)
    res2 = ParseResult(platform=Platform(name="twitter", display_name="推特"), contents=[vc2])
    completed2 = await sender.send_parse_result(
        ev2, res2, on_completion=AsyncMock(), forward_level=ForwardLevel.ALL
    )
    assert completed2 is True
    assert ev2.send.await_count == 1
    merged = ev2.send.await_args.args[0].chain[0]
    assert isinstance(merged, Nodes)
    texts = [
        seg.text
        for node in merged.nodes
        for seg in node.content
        if isinstance(seg, Plain)
    ]
    assert notice in texts


@pytest.mark.asyncio
async def test_main_on_message_direct_limit_exception_in_group(monkeypatch, tmp_path):
    cfg, _, _ = _make_twitter_config(monkeypatch, tmp_path)
    plugin = _make_plugin_instance(cfg)

    class _FakeParser:
        async def parse(self, keyword, searched):
            raise DurationLimitException(1500, 15)

    plugin.parser_map = {"x.com": _FakeParser()}
    plugin.key_pattern_list = [("x.com", re.compile(r"https?://x\.com/\w+/status/\d+"))]

    ev = _make_group_event("777")
    await plugin.on_message(ev)
    ev.send.assert_awaited_once()
    sent_chain = ev.send.await_args.args[0].chain
    assert isinstance(sent_chain[0], Reply) and sent_chain[0].id == "777"
    assert isinstance(sent_chain[1], Plain)
    _assert_hajimi_persona(sent_chain[1].text)
    assert "25分钟" in sent_chain[1].text
    ev.should_call_llm.assert_called_once_with(False)
    ev.stop_event.assert_called_once()


@pytest.mark.asyncio
async def test_twitter_prefers_720p_when_1080p_exceeds_limit(monkeypatch, tmp_path):
    cfg, _, _ = _make_twitter_config(monkeypatch, tmp_path, {"source_max_size": 90})
    downloader = Downloader(cfg)
    try:
        parser = TwitterParser(cfg, downloader)
        u1080 = _fake_snapcdn_url("https://video.twimg.com/amplify_video/1/vid/avc1/1920x1080/a.mp4")
        u720 = _fake_snapcdn_url("https://video.twimg.com/amplify_video/1/vid/avc1/1280x720/b.mp4")
        u360 = _fake_snapcdn_url("https://video.twimg.com/amplify_video/1/vid/avc1/640x360/c.mp4")

        html = _make_html_block("7:49", [("1080p", u1080), ("720p", u720), ("360p", u360)])
        called_urls = []

        async def fake_streamd(url, *, file_name=None, headers=None, proxy=None):
            called_urls.append((url, file_name))
            if url == u1080:
                raise SizeLimitException(actual_size_mb=110.68, max_size_mb=90)
            out = cfg.cache_dir / file_name
            out.write_bytes(b"720p-ok")
            return out

        monkeypatch.setattr(downloader, "streamd", fake_streamd)
        monkeypatch.setattr(downloader, "download_img", lambda *a, **k: asyncio.sleep(0, result=tmp_path / "c.jpg"))

        res = parser.parse_twitter_html(html, tweet_id="1900000000000000001", video_index=0)
        vc = res.video_contents[0]
        assert vc.duration == 469.0
        path = await vc.get_path()
        assert path.name == "twitter_1900000000000000001_v1_720p.mp4"
        assert vc.notice is None
        assert [u for u, _ in called_urls] == [u1080, u720]
    finally:
        await downloader.close()


@pytest.mark.asyncio
async def test_twitter_trims_720p_when_still_over_and_caches_notice(monkeypatch, tmp_path):
    cfg, _, _ = _make_twitter_config(monkeypatch, tmp_path, {"source_max_size": 90})
    downloader = Downloader(cfg)
    try:
        parser = TwitterParser(cfg, downloader)
        u1080 = _fake_snapcdn_url("https://video.twimg.com/amplify_video/2/vid/avc1/1920x1080/a.mp4")
        u720 = _fake_snapcdn_url("https://video.twimg.com/amplify_video/2/vid/avc1/1280x720/b.mp4")
        html = _make_html_block("15:00", [("1080p", u1080), ("720p", u720)])

        async def fake_streamd(url, *, file_name=None, headers=None, proxy=None):
            if url == u1080:
                raise SizeLimitException(actual_size_mb=210.0, max_size_mb=90)
            raise SizeLimitException(actual_size_mb=125.4, max_size_mb=90)

        trim_calls = []

        async def fake_trim(candidate, out_path, max_bytes):
            trim_calls.append((candidate.height, out_path.name, max_bytes))
            out_path.write_bytes(b"trimmed-720p")
            return out_path, 84.3, 620.0

        monkeypatch.setattr(downloader, "streamd", fake_streamd)
        monkeypatch.setattr(downloader, "download_img", lambda *a, **k: asyncio.sleep(0, result=tmp_path / "c.jpg"))
        monkeypatch.setattr(parser, "_trim_to_size", fake_trim)

        res1 = parser.parse_twitter_html(html, tweet_id="222", video_index=0)
        vc1 = res1.video_contents[0]
        p1 = await vc1.get_path()
        assert p1.name == "twitter_222_v1_720p_trim90m.mp4"
        assert len(trim_calls) == 1 and trim_calls[0][0] == 720
        assert vc1.notice is not None
        _assert_hajimi_persona(vc1.notice)
        assert "720p" in vc1.notice and "125.4 MB" in vc1.notice and "10分20秒" in vc1.notice

        res2 = parser.parse_twitter_html(html, tweet_id="222", video_index=0)
        vc2 = res2.video_contents[0]
        p2 = await vc2.get_path()
        assert p2 == p1
        assert len(trim_calls) == 1
        assert vc2.notice == vc1.notice
    finally:
        await downloader.close()


@pytest.mark.asyncio
async def test_twitter_trims_best_when_no_720p_and_raises_on_trim_fail(monkeypatch, tmp_path):
    cfg, _, _ = _make_twitter_config(monkeypatch, tmp_path, {"source_max_size": 90})
    downloader = Downloader(cfg)
    try:
        parser = TwitterParser(cfg, downloader)
        u1080 = _fake_snapcdn_url("https://video.twimg.com/amplify_video/3/vid/avc1/1920x1080/a.mp4")
        u360 = _fake_snapcdn_url("https://video.twimg.com/amplify_video/3/vid/avc1/640x360/c.mp4")
        html = _make_html_block("8:10", [("1080p", u1080), ("360p", u360)])

        async def fake_streamd(url, *, file_name=None, headers=None, proxy=None):
            raise SizeLimitException(actual_size_mb=132.7, max_size_mb=90)

        trim_heights = []

        async def fake_trim(candidate, out_path, max_bytes):
            trim_heights.append(candidate.height)
            out_path.write_bytes(b"trimmed-1080p")
            return out_path, 83.9, 310.0

        monkeypatch.setattr(downloader, "streamd", fake_streamd)
        monkeypatch.setattr(downloader, "download_img", lambda *a, **k: asyncio.sleep(0, result=tmp_path / "c.jpg"))
        monkeypatch.setattr(parser, "_trim_to_size", fake_trim)

        res = parser.parse_twitter_html(html, tweet_id="333", video_index=0)
        vc = res.video_contents[0]
        p = await vc.get_path()
        assert p.name == "twitter_333_v1_1080p_trim90m.mp4"
        assert trim_heights == [1080]
        assert vc.notice is not None
        _assert_hajimi_persona(vc.notice)
        assert "没有 720p" in vc.notice and "132.7 MB" in vc.notice and "5分10秒" in vc.notice

        # When trimming fails, propagates SizeLimitException with actual size
        async def fail_trim(candidate, out_path, max_bytes):
            raise RuntimeError("boom")

        monkeypatch.setattr(parser, "_trim_to_size", fail_trim)
        res_fail = parser.parse_twitter_html(html, tweet_id="334", video_index=0)
        with pytest.raises(SizeLimitException) as exc_info:
            await res_fail.video_contents[0].get_path()
        assert exc_info.value.actual_size_mb == pytest.approx(132.7)
        assert exc_info.value.max_size_mb == 90
    finally:
        await downloader.close()


@pytest.mark.asyncio
async def test_twitter_multi_video_index_and_intro_only_skip(monkeypatch, tmp_path):
    cfg, _, _ = _make_twitter_config(monkeypatch, tmp_path)
    downloader = Downloader(cfg)
    try:
        parser = TwitterParser(cfg, downloader)
        b0 = _make_html_block("7:49", [("1080p", _fake_snapcdn_url("https://video.twimg.com/v1_1080.mp4"))], "视频1")
        b1 = _make_html_block("1:00", [("1080p", _fake_snapcdn_url("https://video.twimg.com/v2_1080.mp4"))], "视频2")
        html = b0 + b1

        monkeypatch.setattr(downloader, "download_img", lambda *a, **k: asyncio.sleep(0, result=tmp_path / "c.jpg"))
        with skip_video_downloads(True):
            res = parser.parse_twitter_html(html, tweet_id="999", video_index=1)
        vc = res.video_contents[0]
        assert res.title == "视频2"
        assert vc.duration == 60.0
        with pytest.raises(VideoDownloadSkippedException):
            await vc.get_path()
    finally:
        await downloader.close()


@pytest.mark.asyncio
async def test_twitter_real_ffmpeg_trim_respects_size_limit(monkeypatch, tmp_path):
    cfg, _, _ = _make_twitter_config(monkeypatch, tmp_path, {"source_max_size": 1})
    downloader = Downloader(cfg)
    try:
        parser = TwitterParser(cfg, downloader)
        src = tmp_path / "src.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=12",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=12",
                "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "2000k", "-maxrate", "2000k", "-bufsize", "4000k",
                "-c:a", "aac", "-b:a", "96k",
                str(src),
            ],
            check=True,
        )
        assert src.stat().st_size > 1 * 1024 * 1024

        cand = TwitterVideoCandidate(url=str(src), label="下载 MP4 (720p)", height=720)
        out = tmp_path / "out_trim.mp4"
        final_path, actual_mb, kept_dur = await parser._trim_to_size(cand, out, 1 * 1024 * 1024)
        assert final_path.exists()
        assert 0 < final_path.stat().st_size <= 1 * 1024 * 1024
        assert actual_mb <= 1.0
        assert kept_dur is not None and 0 < kept_dur < 12.0
    finally:
        await downloader.close()
