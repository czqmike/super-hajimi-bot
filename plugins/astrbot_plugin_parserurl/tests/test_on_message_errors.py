import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from astrbot.core.message.components import Json, Plain
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from data.plugins.astrbot_plugin_parserurl import main as main_module
from data.plugins.astrbot_plugin_parserurl.core.debounce import Debouncer
from data.plugins.astrbot_plugin_parserurl.core.exception import (
    ParseException,
    RedirectException,
)
from data.plugins.astrbot_plugin_parserurl.core.parsers.base import BaseParser
from data.plugins.astrbot_plugin_parserurl.core.parsers.bilibili import BilibiliParser
from data.plugins.astrbot_plugin_parserurl.core.utils import sanitize_error_message
from data.plugins.astrbot_plugin_parserurl.tests.test_forward_level import (
    _make_plugin_config,
    _make_plugin_instance,
)


def _make_private_event(text: str, *, is_at: bool = False, chain=None):
    return SimpleNamespace(
        unified_msg_origin="qq-napcat:FriendMessage:200000001",
        message_str=text,
        message_obj=SimpleNamespace(message_id="12345", group_id="", raw_message={}),
        get_messages=lambda: chain if chain is not None else [Plain(text)],
        get_sender_id=lambda: "200000001",
        get_self_id=lambda: "300000001",
        get_group_id=lambda: "",
        is_private_chat=lambda: True,
        is_at_or_wake_command=is_at,
        send=AsyncMock(),
        plain_result=lambda msg: MessageEventResult().message(msg),
        should_call_llm=MagicMock(),
        stop_event=MagicMock(),
    )


def _make_group_event(text: str, *, is_at: bool = False, message_id: str = "987654"):
    event = object.__new__(AiocqhttpMessageEvent)
    event.unified_msg_origin = "qq-napcat:GroupMessage:100000001"
    event.message_str = text
    event.message_obj = SimpleNamespace(
        message_id=message_id,
        group_id="100000001",
        raw_message={
            "message_id": int(message_id),
            "time": 1700000000,
            "self_id": 300000001,
            "group_id": 100000001,
        },
    )
    event.bot = SimpleNamespace(set_msg_emoji_like=AsyncMock())
    event.get_messages = lambda: [Plain(text)]
    event.get_sender_id = lambda: "200000001"
    event.get_self_id = lambda: "300000001"
    event.get_group_id = lambda: "100000001"
    event.is_private_chat = lambda: False
    event.is_at_or_wake_command = is_at
    event.send = AsyncMock()
    event.plain_result = lambda msg: MessageEventResult().message(msg)
    event.should_call_llm = MagicMock()
    event.stop_event = MagicMock()
    return event


def _bind_real_bili_routes(plugin, bili_stub):
    for kw, pat in BilibiliParser._key_patterns:
        plugin.parser_map[kw] = bili_stub
    plugin.key_pattern_list = list(BilibiliParser._key_patterns)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (
            "无法匹配 https://www.bilibili.com/foo/bar?buvid=SECRET&mid=TOK#frag",
            "无法匹配 https://www.bilibili.com/foo/bar",
        ),
        (
            "无法匹配 bilibili.com/unknown?buvid=S1&mid=S2",
            "无法匹配 bilibili.com/unknown",
        ),
        (
            "无法匹配 user:pass@example.com/unknown?buvid=S1",
            "无法匹配 example.com/unknown",
        ),
        (
            "无法匹配 /other?buvid=S1&mid=S2",
            "无法匹配 /other",
        ),
        (
            "url=/other?buvid=S1&mid=S2",
            "url=/other",
        ),
        (
            "无法匹配 https://example.com/a(foo)?mid=S2",
            "无法匹配 https://example.com/a(foo)",
        ),
        (
            "(https://example.com/a(foo)?mid=S2)",
            "(https://example.com/a(foo))",
        ),
        (
            "error(https://example.com/a?x=1)",
            "error(https://example.com/a)",
        ),
        (
            "无法匹配 https://example.com/x?a=(foo)&mid=S2",
            "无法匹配 https://example.com/x",
        ),
        (
            "无法匹配 https://[::1]/test?mid=S2",
            "无法匹配 https://[::1]/test",
        ),
        (
            "无法匹配 //www.bilibili.com/foo?token=123.",
            "无法匹配 //www.bilibili.com/foo.",
        ),
        (
            "失败 https://user:pass@example.com/path?a=1",
            "失败 https://example.com/path",
        ),
        ("a//b 保持不变", "a//b 保持不变"),
        ("媒体链接重定向时出现异常", "媒体链接重定向时出现异常"),
        ("   ", "未知解析错误"),
        (
            "bad https://user:pass@[invalid/path?secret=1",
            "bad <redacted-url>",
        ),
        (
            "无法匹配 /other?buvid=S1&next=https://x.example/path",
            "无法匹配 /other",
        ),
        (
            "无法匹配 //example.com/x?buvid=S1&next=https://abc.example/j",
            "无法匹配 //example.com/x",
        ),
        (
            "post https://api.example.com/send?name=O'Neil&token=LEAK",
            "post https://api.example.com/send",
        ),
        (
            "url='https://api.example.com/send?name=abc&token=LEAK'",
            "url='https://api.example.com/send'",
        ),
        (
            'url="https://api.example.com/send?name=O\'Neil&token=LEAK"',
            'url="https://api.example.com/send"',
        ),
        (
            "无法匹配 other?mid=SECRET",
            "无法匹配 other",
        ),
        (
            "无法匹配 user:demo@127.0.0.1/other?mid=S2",
            "无法匹配 127.0.0.1/other",
        ),
        (
            "无法匹配 user:demo@[invalid/other?mid=S2",
            "无法匹配 <redacted-url>",
        ),
        (
            "what? 保持不变",
            "what? 保持不变",
        ),
    ],
)
def test_sanitize_error_message(raw, expected):
    assert sanitize_error_message(raw) == expected


@pytest.mark.asyncio
async def test_base_parser_sanitizes_urls_in_exceptions():
    with pytest.raises(ParseException) as exc_info:
        BilibiliParser.search_url("/other?buvid=S1&mid=S2")
    assert str(exc_info.value) == "无法匹配 /other"

    parser = object.__new__(BaseParser)
    parser.headers = {}
    parser.get_redirect_url = AsyncMock(
        return_value="https://b23.tv/same?buvid=S1&mid=S2"
    )
    with pytest.raises(ParseException) as exc_info2:
        await parser.parse_with_redirect("https://b23.tv/same?buvid=S1&mid=S2")
    assert str(exc_info2.value) == "无法重定向 URL: https://b23.tv/same"


@pytest.mark.asyncio
async def test_on_message_catches_parse_exception_in_private_chat_even_without_wake(
    monkeypatch, tmp_path
):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    plugin = _make_plugin_instance(cfg)
    fake_parser = SimpleNamespace(
        parse=AsyncMock(
            side_effect=ParseException(
                "无法匹配 https://www.bilibili.com/unknown?buvid=SECRET&mid=TOK"
            )
        )
    )
    plugin.parser_map = {"b23.tv": fake_parser}
    plugin.key_pattern_list = [("b23.tv", re.compile(r"b23\.tv/\w+"))]

    event = _make_private_event("https://b23.tv/demo123", is_at=False)
    await plugin.on_message(event)

    event.should_call_llm.assert_called_once_with(False)
    event.stop_event.assert_called_once()
    event.send.assert_awaited_once()
    sent_text = event.send.await_args.args[0].get_plain_text()
    assert sent_text == "链接解析失败：无法匹配 https://www.bilibili.com/unknown"
    assert "SECRET" not in sent_text
    assert "TOK" not in sent_text


@pytest.mark.asyncio
async def test_on_message_group_at_replies_clears_emoji_and_stops(
    monkeypatch, tmp_path
):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    plugin = _make_plugin_instance(cfg)
    fake_parser = SimpleNamespace(
        parse=AsyncMock(side_effect=ParseException("无法匹配 /other?mid=SECRET"))
    )
    plugin.parser_map = {"b23.tv": fake_parser}
    plugin.key_pattern_list = [("b23.tv", re.compile(r"b23\.tv/\w+"))]

    event = _make_group_event("https://b23.tv/demo123", is_at=True, message_id="445566")
    await plugin.on_message(event)

    event.should_call_llm.assert_called_once_with(False)
    event.stop_event.assert_called_once()
    event.send.assert_awaited_once()
    assert event.send.await_args.args[0].get_plain_text() == "链接解析失败：无法匹配 /other"
    assert event.bot.set_msg_emoji_like.await_count == 2
    first, second = event.bot.set_msg_emoji_like.await_args_list
    assert first.kwargs == {
        "message_id": 445566,
        "emoji_id": 424,
        "emoji_type": "1",
        "set": True,
    }
    assert second.kwargs == {
        "message_id": 445566,
        "emoji_id": 424,
        "emoji_type": "1",
        "set": False,
    }


@pytest.mark.asyncio
async def test_on_message_clears_emoji_silently_on_group_parse_exception(
    monkeypatch, tmp_path
):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    plugin = _make_plugin_instance(cfg)
    fake_parser = SimpleNamespace(parse=AsyncMock(side_effect=RedirectException()))
    plugin.parser_map = {"b23.tv": fake_parser}
    plugin.key_pattern_list = [("b23.tv", re.compile(r"b23\.tv/\w+"))]

    event = _make_group_event("https://b23.tv/demo123", is_at=False, message_id="987654")
    await plugin.on_message(event)

    event.send.assert_not_awaited()
    event.stop_event.assert_not_called()
    assert event.bot.set_msg_emoji_like.await_count == 2
    assert event.bot.set_msg_emoji_like.await_args_list[0].kwargs == {
        "message_id": 987654,
        "emoji_id": 424,
        "emoji_type": "1",
        "set": True,
    }
    assert event.bot.set_msg_emoji_like.await_args_list[1].kwargs == {
        "message_id": 987654,
        "emoji_id": 424,
        "emoji_type": "1",
        "set": False,
    }


@pytest.mark.asyncio
async def test_on_message_send_error_still_stops_and_sanitizes_log(
    monkeypatch, tmp_path
):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    plugin = _make_plugin_instance(cfg)
    fake_parser = SimpleNamespace(parse=AsyncMock(side_effect=ParseException("坏了")))
    plugin.parser_map = {"b23.tv": fake_parser}
    plugin.key_pattern_list = [("b23.tv", re.compile(r"b23\.tv/\w+"))]

    warnings = []
    monkeypatch.setattr(main_module.logger, "warning", lambda msg: warnings.append(msg))

    event = _make_private_event("https://b23.tv/demo123")
    event.send.side_effect = RuntimeError("post https://api.example.com/send?token=LEAK")
    await plugin.on_message(event)

    event.stop_event.assert_called_once()
    assert any(
        "RuntimeError" in w and "https://api.example.com/send" in w for w in warnings
    )
    assert all("LEAK" not in w for w in warnings)


@pytest.mark.asyncio
async def test_on_message_unexpected_exception_clears_emoji_and_reraises(
    monkeypatch, tmp_path
):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    plugin = _make_plugin_instance(cfg)
    fake_parser = SimpleNamespace(parse=AsyncMock(side_effect=ValueError("boom")))
    plugin.parser_map = {"b23.tv": fake_parser}
    plugin.key_pattern_list = [("b23.tv", re.compile(r"b23\.tv/\w+"))]

    event = _make_group_event("https://b23.tv/demo123", is_at=False, message_id="778899")
    with pytest.raises(ValueError, match="boom"):
        await plugin.on_message(event)

    assert event.bot.set_msg_emoji_like.await_count == 2
    assert event.bot.set_msg_emoji_like.await_args_list[1].kwargs["emoji_id"] == 424
    assert event.bot.set_msg_emoji_like.await_args_list[1].kwargs["set"] is False


@pytest.mark.asyncio
async def test_bili_debounce_ignores_tracking_params_and_distinguishes_pages(
    monkeypatch, tmp_path
):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path, {"debounce_interval": 300})
    plugin = _make_plugin_instance(cfg)
    plugin.debouncer = Debouncer(cfg)

    bili_stub = object.__new__(BilibiliParser)
    bili_stub.parse = AsyncMock(
        side_effect=[
            MagicMock(get_resource_id=lambda: "rid-p2"),
            MagicMock(get_resource_id=lambda: "rid-p3"),
        ]
    )
    _bind_real_bili_routes(plugin, bili_stub)
    plugin.sender.send_parse_result = AsyncMock(return_value=True)

    logs = []
    monkeypatch.setattr(main_module.logger, "debug", lambda msg: logs.append(msg))
    monkeypatch.setattr(main_module.logger, "warning", lambda msg: logs.append(msg))

    ev1 = _make_private_event(
        "https://www.bilibili.com/video/BV1yGmUzLEK7?buvid=TRACK_A&mid=MID_A&p=2"
    )
    ev2 = _make_private_event(
        "https://www.bilibili.com/zh-Hans/video/BV1yGmUzLEK7?buvid=TRACK_B&mid=MID_B&p=2"
    )
    ev3 = _make_private_event(
        "https://www.bilibili.com/zh-Hans/video/BV1yGmUzLEK7?buvid=TRACK_C&p=3"
    )

    await plugin.on_message(ev1)
    await plugin.on_message(ev2)
    await plugin.on_message(ev3)

    assert bili_stub.parse.await_count == 2
    first_kw, first_match = bili_stub.parse.await_args_list[0].args
    second_kw, second_match = bili_stub.parse.await_args_list[1].args
    assert (first_kw, first_match.group("page_num")) == ("/BV", "2")
    assert (second_kw, second_match.group("page_num")) == ("/BV", "3")
    joined = "\n".join(logs)
    for secret in ("TRACK_A", "TRACK_B", "TRACK_C", "MID_A", "MID_B"):
        assert secret not in joined


@pytest.mark.asyncio
async def test_json_card_debug_log_strips_query(monkeypatch, tmp_path):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path)
    plugin = _make_plugin_instance(cfg)
    logs = []
    monkeypatch.setattr(main_module.logger, "debug", lambda msg: logs.append(msg))

    card = Json(
        json.dumps(
            {"meta": {"detail_1": {"qqdocurl": "https://b23.tv/abc?buvid=CARD_SECRET"}}}
        )
    )
    ev = _make_private_event("", chain=[card])
    await plugin.on_message(ev)

    assert any("https://b23.tv/abc" in msg for msg in logs)
    assert all("CARD_SECRET" not in msg for msg in logs)


@pytest.mark.asyncio
async def test_resource_debounce_clears_resolving_emoji(monkeypatch, tmp_path):
    cfg, _, _ = _make_plugin_config(monkeypatch, tmp_path, {"debounce_interval": 300})
    plugin = _make_plugin_instance(cfg)
    plugin.debouncer = Debouncer(cfg)
    fake_parser = SimpleNamespace(
        parse=AsyncMock(return_value=MagicMock(get_resource_id=lambda: "same-rid"))
    )
    plugin.parser_map = {"b23.tv": fake_parser}
    plugin.key_pattern_list = [("b23.tv", re.compile(r"b23\.tv/\w+"))]
    plugin.sender.send_parse_result = AsyncMock(return_value=True)
    plugin.sender._cancel_all_media_tasks = MagicMock()
    plugin.sender._cancel_card_asset_tasks = MagicMock()

    ev1 = _make_group_event("https://b23.tv/one", message_id="101")
    ev2 = _make_group_event("https://b23.tv/two", message_id="102")
    await plugin.on_message(ev1)
    await plugin.on_message(ev2)

    assert plugin.sender.send_parse_result.await_count == 1
    assert ev2.bot.set_msg_emoji_like.await_count == 2
    assert ev2.bot.set_msg_emoji_like.await_args_list[0].kwargs == {
        "message_id": 102,
        "emoji_id": 424,
        "emoji_type": "1",
        "set": True,
    }
    assert ev2.bot.set_msg_emoji_like.await_args_list[1].kwargs == {
        "message_id": 102,
        "emoji_id": 424,
        "emoji_type": "1",
        "set": False,
    }


def test_bili_non_video_debounce_keys_normalized():
    parser = object.__new__(BilibiliParser)
    cases = [
        [
            "https://www.bilibili.com/opus/123",
            "https://m.bilibili.com/zh-Hans/opus/123",
            "bilibili.com/opus/123",
        ],
        [
            "https://www.bilibili.com/dynamic/456",
            "https://m.bilibili.com/en/dynamic/456",
            "bilibili.com/dynamic/456",
        ],
        [
            "https://www.bilibili.com/read/cv789",
            "https://m.bilibili.com/ja/read/cv789",
            "bilibili.com/read/cv789",
        ],
    ]
    for group in cases:
        keys = {parser.get_debounce_key(*BilibiliParser.search_url(u)) for u in group}
        assert len(keys) == 1
