import asyncio
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.api.all import MessageChain
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.components import Image, Plain, Reply, Video
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from data.plugins.astrbot_plugin_parserurl.core import config as config_module
from data.plugins.astrbot_plugin_parserurl.core.config import PluginConfig
from data.plugins.astrbot_plugin_parserurl.core.data import (
    Author,
    DynamicContent,
    GraphicsContent,
    ImageContent,
    ParseResult,
    Platform,
    SendGroup,
    TextContent,
    VideoContent,
)
from data.plugins.astrbot_plugin_parserurl.core.download import Downloader
from data.plugins.astrbot_plugin_parserurl.core.exception import VideoDownloadSkippedException
from data.plugins.astrbot_plugin_parserurl.core.forward_level import (
    ForwardLevel,
    parse_forward_level,
    parse_target_key,
    should_skip_video_download,
    skip_video_downloads,
)
from data.plugins.astrbot_plugin_parserurl.core.parsers.bilibili import BilibiliParser
from data.plugins.astrbot_plugin_parserurl.core.sender import MessageSender
from data.plugins.astrbot_plugin_parserurl.main import HELP_MENU, ParserPlugin


def _make_plugin_config(monkeypatch, tmp_path: Path, overrides: dict | None = None):
    schema_path = Path(__file__).parents[1] / "_conf_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    raw = {k: v["default"] for k, v in schema.items() if "default" in v}
    bili_defaults = {
        k: v["default"]
        for k, v in schema["parsers_template"]["templates"]["bilibili"]["items"].items()
        if "default" in v
    }
    bili_defaults.update(__template_key="bilibili", enable=True, show_preview_detail=True)
    raw["parsers_template"] = [bili_defaults]
    if overrides:
        raw.update(overrides)

    conf_file = tmp_path / "astrbot_plugin_parserurl_config.json"
    conf_file.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8-sig")
    astr_cfg = AstrBotConfig(config_path=str(conf_file), schema=schema)

    monkeypatch.setattr(config_module.StarTools, "get_data_dir", lambda _: tmp_path)
    monkeypatch.setattr(config_module, "get_astrbot_plugin_path", lambda: str(tmp_path))
    context = MagicMock()
    context.get_config.return_value = {}
    return PluginConfig(astr_cfg, context), conf_file, schema


def _make_qq_group_event(
    group_id: str = "100000001",
    sender_id: str = "200000001",
    message_id: str = "987654",
    text: str = "https://www.bilibili.com/video/BV1xx411c7mD",
):
    event = object.__new__(AiocqhttpMessageEvent)
    event.unified_msg_origin = f"qq-napcat:GroupMessage:{group_id}"
    event.message_str = text
    event.message_obj = SimpleNamespace(
        message_id=message_id,
        group_id=group_id,
        raw_message={
            "message_id": int(message_id),
            "time": 1700000000,
            "self_id": 300000001,
            "group_id": int(group_id),
        },
    )
    event.bot = SimpleNamespace(set_msg_emoji_like=AsyncMock())
    event.get_messages = lambda: [Plain(text)]
    event.get_sender_id = lambda: sender_id
    event.get_self_id = lambda: "300000001"
    event.get_group_id = lambda: group_id
    event.is_private_chat = lambda: False
    event.send = AsyncMock()
    event.chain_result = lambda segs: MessageChain(list(segs))
    event.plain_result = lambda msg: MessageEventResult().message(msg)
    event.should_call_llm = MagicMock()
    return event


def _make_private_event(sender_id: str = "200000001", text: str = ""):
    event = SimpleNamespace(
        unified_msg_origin=f"qq-napcat:FriendMessage:{sender_id}",
        message_str=text,
        message_obj=SimpleNamespace(message_id="12345", group_id="", raw_message={}),
        get_messages=lambda: [Plain(text)],
        get_sender_id=lambda: sender_id,
        get_self_id=lambda: "300000001",
        get_group_id=lambda: "",
        is_private_chat=lambda: True,
        send=AsyncMock(),
        chain_result=lambda segs: MessageChain(list(segs)),
        plain_result=lambda msg: MessageEventResult().message(msg),
        should_call_llm=MagicMock(),
    )
    return event


def _make_plugin_instance(cfg: PluginConfig) -> ParserPlugin:
    plugin = object.__new__(ParserPlugin)
    plugin.cfg = cfg
    plugin.renderer = MagicMock()
    plugin.renderer.render_card = AsyncMock(return_value=None)
    plugin.downloader = MagicMock()
    plugin.debouncer = SimpleNamespace(
        hit_link=lambda *_: False,
        hit_resource=lambda *_: False,
    )
    plugin.arbiter = SimpleNamespace(compete=AsyncMock(return_value=True))
    plugin.sender = MessageSender(cfg, plugin.renderer)
    plugin.parser_map = {}
    plugin.key_pattern_list = []
    plugin._plugin_config_lock = asyncio.Lock()
    return plugin


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("all", ForwardLevel.ALL),
        ("3", ForwardLevel.ALL),
        ("视频+简介", ForwardLevel.ALL),
        ("视频 + 简介", ForwardLevel.ALL),
        ("视频＋简介", ForwardLevel.ALL),
        ("同时搬视频+简介", ForwardLevel.ALL),
        ("video_only", ForwardLevel.VIDEO_ONLY),
        ("2", ForwardLevel.VIDEO_ONLY),
        ("只搬视频", ForwardLevel.VIDEO_ONLY),
        ("仅视频", ForwardLevel.VIDEO_ONLY),
        ("intro_only", ForwardLevel.INTRO_ONLY),
        ("1", ForwardLevel.INTRO_ONLY),
        ("只搬简介", ForwardLevel.INTRO_ONLY),
        ("仅卡片", ForwardLevel.INTRO_ONLY),
        ("off", ForwardLevel.OFF),
        ("0", ForwardLevel.OFF),
        ("不搬运", ForwardLevel.OFF),
        ("关闭", ForwardLevel.OFF),
        ("unknown_mode", None),
        ("", None),
    ],
)
def test_parse_forward_level_aliases(raw, expected):
    assert parse_forward_level(raw) == expected


def test_parse_target_key():
    assert parse_target_key("100000001") == "100000001"
    assert parse_target_key("g100000001") == "100000001"
    assert parse_target_key("qq-napcat:GroupMessage:100000001") == "qq-napcat:GroupMessage:100000001"
    assert parse_target_key("2") is None
    assert parse_target_key("只搬视频") is None


def test_config_resolution_and_persistence(monkeypatch, tmp_path):
    cfg, conf_file, schema = _make_plugin_config(monkeypatch, tmp_path)
    assert cfg.get_default_forward_level() == ForwardLevel.ALL
    assert cfg.get_forward_level("qq-napcat:GroupMessage:100000001", "100000001") == ForwardLevel.ALL

    # Setting by group_id persists and takes effect
    cfg.set_forward_level("100000001", "只搬视频")
    assert cfg.get_forward_level_detail("qq-napcat:GroupMessage:100000001", "100000001") == (
        ForwardLevel.VIDEO_ONLY,
        "group",
    )

    # Reload from disk verifies AstrBotConfig persistence
    reloaded = AstrBotConfig(config_path=str(conf_file), schema=schema)
    assert reloaded["group_video_forward_levels"] == {"100000001": "video_only"}

    # Blacklist still yields OFF, and setting an active level clears blacklist automatically
    cfg.add_blacklist("qq-napcat:GroupMessage:100000001")
    assert cfg.get_forward_level_detail("qq-napcat:GroupMessage:100000001", "100000001") == (
        ForwardLevel.OFF,
        "blacklist",
    )
    cfg.set_forward_level("100000001", "intro_only")
    assert "qq-napcat:GroupMessage:100000001" not in cfg.blacklist
    assert cfg.get_forward_level("qq-napcat:GroupMessage:100000001", "100000001") == ForwardLevel.INTRO_ONLY

    # Global default applies to other unconfigured groups
    cfg.set_default_forward_level("intro_only")
    assert cfg.get_forward_level("qq-napcat:GroupMessage:999999", "999999") == ForwardLevel.INTRO_ONLY

    # Reset restores global default
    assert cfg.reset_forward_level("100000001") is True
    assert cfg.get_forward_level_detail("qq-napcat:GroupMessage:100000001", "100000001") == (
        ForwardLevel.INTRO_ONLY,
        "default",
    )


@pytest.mark.asyncio
async def test_sender_all_video_only_intro_only_off(monkeypatch, tmp_path):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    card_img = tmp_path / "card.png"
    card_img.write_bytes(b"png")
    video_file = tmp_path / "demo.mp4"
    video_file.write_bytes(b"mp4")

    # --- 1. ALL ---
    renderer = SimpleNamespace(render_card=AsyncMock(return_value=card_img))
    sender = MessageSender(cfg, renderer)
    event = _make_qq_group_event()
    done_cb = AsyncMock()
    res = ParseResult(
        platform=Platform(name="bilibili", display_name="哔哩哔哩"),
        title="测试标题",
        text="简介: 测试内容",
        url="https://bilibili.com/BV1xx411c7mD",
        author=Author(name="测试UP"),
        contents=[VideoContent(path_task=video_file, duration=30)],
    )
    ok = await sender.send_parse_result(event, res, on_completion=done_cb, forward_level=ForwardLevel.ALL)
    assert ok is True
    assert event.send.await_count == 2
    first_chain = event.send.await_args_list[0].args[0].chain
    second_chain = event.send.await_args_list[1].args[0].chain
    assert any(isinstance(c, Image) for c in first_chain)
    assert any(isinstance(c, Plain) for c in first_chain)
    assert isinstance(second_chain[0], Reply)
    assert isinstance(second_chain[1], Video)
    done_cb.assert_awaited_once()

    # --- 2. VIDEO_ONLY (video post) ---
    renderer2 = SimpleNamespace(render_card=AsyncMock(return_value=card_img))
    sender2 = MessageSender(cfg, renderer2)
    event2 = _make_qq_group_event()
    done_cb2 = AsyncMock()

    async def slow_unused():
        await asyncio.sleep(60)
        return tmp_path / "unused.jpg"

    cover_task = asyncio.create_task(slow_unused())
    avatar_task = asyncio.create_task(slow_unused())
    res2 = ParseResult(
        platform=Platform(name="bilibili", display_name="哔哩哔哩"),
        title="测试标题",
        text="简介: 测试内容",
        url="https://bilibili.com/BV1xx411c7mD",
        author=Author(name="测试UP", avatar=avatar_task),
        contents=[VideoContent(path_task=video_file, cover=cover_task, duration=30)],
    )
    ok2 = await sender2.send_parse_result(
        event2, res2, on_completion=done_cb2, forward_level=ForwardLevel.VIDEO_ONLY
    )
    await asyncio.sleep(0)
    assert ok2 is True
    renderer2.render_card.assert_not_awaited()
    assert event2.send.await_count == 1
    sent_chain = event2.send.await_args_list[0].args[0].chain
    assert isinstance(sent_chain[0], Reply)
    assert isinstance(sent_chain[1], Video)
    assert not any(isinstance(c, (Image, Plain)) for c in sent_chain)
    done_cb2.assert_awaited_once()
    assert cover_task.cancelled()
    assert avatar_task.cancelled()

    # --- 3. VIDEO_ONLY (non-video post skipped cleanly) ---
    renderer3 = SimpleNamespace(render_card=AsyncMock(return_value=card_img))
    sender3 = MessageSender(cfg, renderer3)
    event3 = _make_qq_group_event()
    done_cb3 = AsyncMock()
    img_task = asyncio.create_task(slow_unused())
    res3 = ParseResult(
        platform=Platform(name="xhs", display_name="小红书"),
        title="纯图文笔记",
        text="正文",
        contents=[ImageContent(path_task=img_task)],
    )
    ok3 = await sender3.send_parse_result(
        event3, res3, on_completion=done_cb3, forward_level=ForwardLevel.VIDEO_ONLY
    )
    await asyncio.sleep(0)
    assert ok3 is False
    renderer3.render_card.assert_not_awaited()
    event3.send.assert_not_awaited()
    done_cb3.assert_not_awaited()
    assert img_task.cancelled()

    # --- 4. INTRO_ONLY (video post sends ONLY card + intro, cancels video task) ---
    renderer4 = SimpleNamespace(render_card=AsyncMock(return_value=card_img))
    sender4 = MessageSender(cfg, renderer4)
    event4 = _make_qq_group_event()
    done_cb4 = AsyncMock()
    video_dl_task = asyncio.create_task(slow_unused())
    res4 = ParseResult(
        platform=Platform(name="bilibili", display_name="哔哩哔哩"),
        title="测试标题",
        text="简介: 测试内容",
        url="https://bilibili.com/BV1xx411c7mD",
        author=Author(name="测试UP"),
        contents=[VideoContent(path_task=video_dl_task, duration=30)],
    )
    ok4 = await sender4.send_parse_result(
        event4, res4, on_completion=done_cb4, forward_level=ForwardLevel.INTRO_ONLY
    )
    await asyncio.sleep(0)
    assert ok4 is True
    renderer4.render_card.assert_awaited_once_with(res4)
    assert event4.send.await_count == 1
    chain4 = event4.send.await_args_list[0].args[0].chain
    assert any(isinstance(c, Image) for c in chain4)
    assert any(isinstance(c, Plain) for c in chain4)
    assert not any(isinstance(c, Video) for c in chain4)
    done_cb4.assert_awaited_once()
    assert video_dl_task.cancelled()

    # --- 5. OFF ---
    renderer5 = SimpleNamespace(render_card=AsyncMock(return_value=card_img))
    sender5 = MessageSender(cfg, renderer5)
    event5 = _make_qq_group_event()
    t5 = asyncio.create_task(slow_unused())
    res5 = ParseResult(
        platform=Platform(name="bilibili", display_name="哔哩哔哩"),
        title="测试",
        contents=[VideoContent(path_task=t5)],
    )
    ok5 = await sender5.send_parse_result(event5, res5, forward_level=ForwardLevel.OFF)
    await asyncio.sleep(0)
    assert ok5 is False
    renderer5.render_card.assert_not_awaited()
    event5.send.assert_not_awaited()
    assert t5.cancelled()


@pytest.mark.asyncio
async def test_video_only_with_mixed_send_groups(monkeypatch, tmp_path):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"mp4")
    renderer = SimpleNamespace(render_card=AsyncMock(return_value=None))
    sender = MessageSender(cfg, renderer)
    event = _make_qq_group_event()

    async def never_finish():
        await asyncio.sleep(60)
        return tmp_path / "img.jpg"

    img_task = asyncio.create_task(never_finish())
    res = ParseResult(
        platform=Platform(name="xiaoheihe", display_name="小黑盒"),
        title="图文+视频贴",
        send_groups=[
            SendGroup(contents=[ImageContent(img_task), TextContent("正文文本")]),
            SendGroup(contents=[VideoContent(video_file)], force_merge=False),
        ],
    )
    ok = await sender.send_parse_result(
        event, res, forward_level=ForwardLevel.VIDEO_ONLY, on_completion=AsyncMock()
    )
    await asyncio.sleep(0)
    assert ok is True
    assert event.send.await_count == 1
    sent_chain = event.send.await_args_list[0].args[0].chain
    assert isinstance(sent_chain[0], Reply)
    assert isinstance(sent_chain[1], Video)
    assert img_task.cancelled()


@pytest.mark.asyncio
async def test_skip_video_downloads_context_skips_downloader_and_bilibili(monkeypatch, tmp_path):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    dl = Downloader(cfg)
    dl.streamd = MagicMock(side_effect=AssertionError("streamd should not be called for video"))
    try:
        with skip_video_downloads(True):
            t1 = dl.download_video("https://example.invalid/a.mp4")
            t2 = dl.download_av_and_merge(
                "https://example.invalid/v.m4s",
                "https://example.invalid/a.m4s",
                output_path=tmp_path / "out.mp4",
            )
            t3 = dl.ytdlp_download_video("https://example.invalid/watch")
            t4 = dl.ytdlp_download_video_relaxed("https://example.invalid/watch2")
            for t in (t1, t2, t3, t4):
                with pytest.raises(VideoDownloadSkippedException):
                    await t
        dl.streamd.assert_not_called()

        # Verify BilibiliParser.parse_video skips extract_download_urls when intro_only
        parser = object.__new__(BilibiliParser)
        parser.cfg = cfg
        parser.downloader = dl
        parser.headers = {}
        parser.mycfg = cfg.parser.bilibili
        parser.login = SimpleNamespace(_credential=None)
        fake_video = SimpleNamespace(
            get_info=AsyncMock(
                return_value={
                    "bvid": "BV1xx411c7mD",
                    "title": "B站测试视频",
                    "desc": "这是简介",
                    "pic": "",
                    "duration": 120,
                    "pubdate": 1700000000,
                    "ctime": 1700000000,
                    "owner": {"mid": 12345, "name": "UP主", "face": ""},
                    "stat": {"view": 100, "danmaku": 1, "reply": 2, "favorite": 3, "coin": 4, "share": 5, "like": 6},
                    "pages": [],
                }
            )
        )
        parser._get_video = AsyncMock(return_value=fake_video)
        parser.extract_download_urls = AsyncMock(
            side_effect=AssertionError("extract_download_urls must not run in intro_only")
        )
        with skip_video_downloads(True):
            result = await parser.parse_video(bvid="BV1xx411c7mD")
        await asyncio.sleep(0)
        assert result.title == "B站测试视频"
        assert result.text == "简介: 这是简介"
        assert len(result.video_contents) == 1
        parser.extract_download_urls.assert_not_called()
        with pytest.raises(VideoDownloadSkippedException):
            await result.video_contents[0].get_path()
    finally:
        await dl.close()


@pytest.mark.asyncio
async def test_on_message_enforces_per_group_levels(monkeypatch, tmp_path):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    cfg.set_forward_level("10001", ForwardLevel.OFF)
    cfg.set_forward_level("10002", ForwardLevel.INTRO_ONLY)
    cfg.set_forward_level("10003", ForwardLevel.VIDEO_ONLY)

    plugin = _make_plugin_instance(cfg)
    observed_skip_flags = []

    async def fake_parse(kw, searched):
        observed_skip_flags.append(should_skip_video_download())
        return ParseResult(
            platform=Platform(name="xhs", display_name="小红书"),
            title="纯图",
            contents=[],
        )

    fake_parser = SimpleNamespace(parse=AsyncMock(side_effect=fake_parse))
    plugin.parser_map = {"bilibili.com": fake_parser}
    plugin.key_pattern_list = [("bilibili.com", re.compile(r"https://www\.bilibili\.com/video/\w+"))]
    plugin.sender.send_parse_result = AsyncMock(return_value=False)

    # Group 10001 = OFF -> blocked before arbitration/emoji/parse
    ev_off = _make_qq_group_event(group_id="10001")
    await plugin.on_message(ev_off)
    plugin.arbiter.compete.assert_not_awaited()
    ev_off.bot.set_msg_emoji_like.assert_not_awaited()
    fake_parser.parse.assert_not_awaited()
    plugin.sender.send_parse_result.assert_not_awaited()

    # Group 10002 = INTRO_ONLY -> skip_video_downloads is True during parse(), forward_level passed
    ev_intro = _make_qq_group_event(group_id="10002")
    await plugin.on_message(ev_intro)
    assert observed_skip_flags[-1] is True
    assert plugin.sender.send_parse_result.await_args.kwargs["forward_level"] == ForwardLevel.INTRO_ONLY

    # Group 10003 = VIDEO_ONLY with non-video (returns False) -> withdraws resolving emoji
    ev_vid = _make_qq_group_event(group_id="10003")
    await plugin.on_message(ev_vid)
    assert observed_skip_flags[-1] is False
    assert plugin.sender.send_parse_result.await_args.kwargs["forward_level"] == ForwardLevel.VIDEO_ONLY
    # Called twice: first set=True (424), then set=False (424)
    assert ev_vid.bot.set_msg_emoji_like.await_count == 2
    assert ev_vid.bot.set_msg_emoji_like.await_args_list[0].kwargs["set"] is True
    assert ev_vid.bot.set_msg_emoji_like.await_args_list[1].kwargs["set"] is False


@pytest.mark.asyncio
async def test_manage_forward_level_commands_and_help(monkeypatch, tmp_path):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    plugin = _make_plugin_instance(cfg)

    async def run_cmd(event, args=""):
        replies = []
        async for res in plugin.manage_forward_level(event, args):
            replies.append("".join(c.text for c in res.chain if isinstance(c, Plain)))
        return "\n".join(replies)

    group_ev = _make_qq_group_event(group_id="100000001")
    priv_ev = _make_private_event()

    # In-group set
    r = await run_cmd(group_ev, "只搬视频")
    assert "只搬视频" in r
    assert cfg.get_forward_level("qq-napcat:GroupMessage:100000001", "100000001") == ForwardLevel.VIDEO_ONLY

    # Private remote set (normal order & reverse order)
    r = await run_cmd(priv_ev, "100000003 只搬简介")
    assert "100000003" in r and "只搬简介" in r
    assert cfg.get_forward_level("", "100000003") == ForwardLevel.INTRO_ONLY

    r = await run_cmd(priv_ev, "不搬运 100000002")
    assert "100000002" in r and "不搬运" in r
    assert cfg.get_forward_level("", "100000002") == ForwardLevel.OFF

    # Query specific group & list
    r = await run_cmd(priv_ev, "100000002")
    assert "不搬运" in r
    r_list = await run_cmd(priv_ev, "列表")
    assert "100000001" in r_list and "100000003" in r_list and "100000002" in r_list

    # Private without group ID gives guidance instead of mutating
    r_priv_guide = await run_cmd(priv_ev, "只搬视频")
    assert "请指定群号" in r_priv_guide

    # Global default
    r_global = await run_cmd(priv_ev, "全局 只搬简介")
    assert "全局默认" in r_global and "只搬简介" in r_global
    assert cfg.get_default_forward_level() == ForwardLevel.INTRO_ONLY

    # Reset target group
    r_reset = await run_cmd(priv_ev, "100000001 恢复默认")
    assert "已恢复" in r_reset
    assert cfg.get_forward_level_detail("", "100000001") == (ForwardLevel.INTRO_ONLY, "default")

    # open_parser also unblocks explicit OFF
    ev_off_group = _make_qq_group_event(group_id="100000002")
    open_replies = [
        "".join(c.text for c in res.chain if isinstance(c, Plain))
        async for res in plugin.open_parser(ev_off_group)
    ]
    assert "已开启" in "\n".join(open_replies)
    assert cfg.get_forward_level(ev_off_group.unified_msg_origin, "100000002") != ForwardLevel.OFF

    # Help menu hook
    help_result = MessageChain([Plain("帮助菜单")])
    help_ev = SimpleNamespace(
        get_extra=lambda k, d=None: [
            SimpleNamespace(
                handler_module_path="astrbot.builtin_stars.builtin_commands.main",
                handler_name="help",
            )
        ],
        get_result=lambda: help_result,
    )
    await plugin.append_help_menu(help_ev)
    await plugin.append_help_menu(help_ev)  # idempotent
    full_help = "".join(c.text for c in help_result.chain if isinstance(c, Plain))
    assert full_help.count(HELP_MENU) == 1
