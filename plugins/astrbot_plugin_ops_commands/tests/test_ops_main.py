from __future__ import annotations

import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

HAS_ASTRBOT = importlib.util.find_spec("astrbot") is not None

if HAS_ASTRBOT:
    from astrbot.core.message.message_event_result import MessageEventResult
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )
    from astrbot.core.star.filter.command import CommandFilter
    from astrbot.core.star.star_handler import (
        EventType,
        StarHandlerMetadata,
        star_handlers_registry,
    )
    from data.plugins.astrbot_plugin_ops_commands.friend_whitelist import (
        FriendWhitelistService,
        FriendWhitelistStore,
    )
    from data.plugins.astrbot_plugin_ops_commands.main import HELP_MENU, OpsCommands


def _make_plugin(tmp_path: Path, admins=None):
    plugin = object.__new__(OpsCommands)
    plugin.context = SimpleNamespace(
        get_config=lambda: {
            "admins_id": list(admins) if admins is not None else ["astrbot", "20000001"]
        },
        send_message=AsyncMock(return_value=True),
        platform_manager=SimpleNamespace(platform_insts=[]),
    )
    store = FriendWhitelistStore(tmp_path / "friend_whitelist.json")
    plugin.friend_service = FriendWhitelistService(
        store, confirm_retry_delays=(0.0,), remark_retry_delays=(0.0,)
    )
    return plugin


def _make_qq_event(
    *,
    is_private: bool = True,
    sender_id: str = "20000001",
    self_id: str = "30000001",
    raw_message=None,
    bot=None,
    platform_id: str = "qq-napcat",
):
    event = object.__new__(AiocqhttpMessageEvent)
    event.unified_msg_origin = (
        f"{platform_id}:FriendMessage:{sender_id}"
        if is_private
        else f"{platform_id}:GroupMessage:10000001"
    )
    event.message_str = ""
    event.message_obj = SimpleNamespace(raw_message=raw_message or {})
    event.bot = bot or SimpleNamespace(call_action=AsyncMock(return_value=[]))
    event.is_private_chat = lambda: is_private
    event.get_sender_id = lambda: sender_id
    event.get_self_id = lambda: self_id
    event.get_platform_id = lambda: platform_id
    event.plain_result = lambda msg: MessageEventResult().message(msg)
    event.should_call_llm = MagicMock()
    event.stop_event = MagicMock()
    return event


@unittest.skipUnless(HAS_ASTRBOT, "requires AstrBot runtime")
class OpsMainWiringTests(unittest.IsolatedAsyncioTestCase):
    def test_command_filter_preserves_multi_token_remark_and_priority(self) -> None:
        md = StarHandlerMetadata(
            event_type=EventType.AdapterMessageEvent,
            handler_full_name="OpsCommands.friend_whitelist",
            handler_name="friend_whitelist",
            handler_module_path=OpsCommands.__module__,
            handler=OpsCommands.friend_whitelist,
            event_filters=[],
            desc="",
        )
        cf = CommandFilter("friend-whitelist", alias={"好友白名单"}, handler_md=md)
        self.assertEqual(cf.validate_and_convert_params([], cf.handler_params), {"args": ""})
        self.assertEqual(
            cf.validate_and_convert_params(["10000001", "小明", "同学"], cf.handler_params),
            {"args": "10000001 小明 同学"},
        )
        matched = [
            h
            for h in star_handlers_registry.get_handlers_by_event_type(
                EventType.AdapterMessageEvent, only_activated=False
            )
            if h.handler_name == "on_friend_request"
            and h.handler_module_path == OpsCommands.__module__
        ]
        self.assertTrue(matched)
        self.assertEqual(matched[0].extras_configs.get("priority"), 20)

    async def test_group_command_rejected_for_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plugin = _make_plugin(Path(td))
            event = _make_qq_event(is_private=False)
            results = [r async for r in plugin.friend_whitelist(event, "10000001")]
            self.assertIn("私聊", results[0].get_plain_text())
            self.assertTrue(results[0].is_stopped())

    async def test_revoked_admin_does_not_receive_notification(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plugin = _make_plugin(Path(td), admins=["20000001"])
            friends: set[str] = set()

            async def call_action(action, **params):
                if action == "set_friend_add_request":
                    friends.add("10000001")
                    return None
                if action == "get_friend_list":
                    return [{"user_id": int(q)} for q in friends]
                return []

            bot = SimpleNamespace(call_action=AsyncMock(side_effect=call_action))
            admin_ev = _make_qq_event(sender_id="20000001", bot=bot)
            _ = [r async for r in plugin.friend_whitelist(admin_ev, "10000001")]

            # Admin 20000001 is revoked; 20000002 is the only active admin
            plugin.context.get_config = lambda: {"admins_id": ["20000002"]}
            req_ev = _make_qq_event(
                sender_id="10000001",
                raw_message={
                    "post_type": "request",
                    "request_type": "friend",
                    "user_id": 10000001,
                    "flag": "f1",
                    "comment": "secret",
                },
                bot=bot,
            )
            await plugin.on_friend_request(req_ev)
            sent_targets = [c.args[0] for c in plugin.context.send_message.await_args_list]
            self.assertEqual(sent_targets, ["qq-napcat:FriendMessage:20000002"])

    async def test_webchat_rejects_ambiguous_multiple_qq_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plugin = _make_plugin(Path(td))
            bot = SimpleNamespace(call_action=AsyncMock(return_value=[]))
            plugin.context.platform_manager.platform_insts = [
                SimpleNamespace(meta=lambda: SimpleNamespace(name="aiocqhttp", id="qq-1"), get_client=lambda: bot),
                SimpleNamespace(meta=lambda: SimpleNamespace(name="aiocqhttp", id="qq-2"), get_client=lambda: bot),
            ]
            web_ev = SimpleNamespace(
                unified_msg_origin="webchat:FriendMessage:astrbot",
                is_private_chat=lambda: True,
                get_sender_id=lambda: "astrbot",
                plain_result=lambda msg: MessageEventResult().message(msg),
                should_call_llm=MagicMock(),
            )
            results = [r async for r in plugin.friend_whitelist(web_ev, "10000001")]
            self.assertIn("多个在线 QQ 适配器", results[0].get_plain_text())

    async def test_on_friend_request_ignores_non_friend_and_stops_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plugin = _make_plugin(Path(td))
            for raw in (
                {"post_type": "message", "message_type": "private"},
                {"post_type": "request", "request_type": "group", "user_id": 10000001},
            ):
                ev = _make_qq_event(raw_message=raw)
                await plugin.on_friend_request(ev)
                ev.stop_event.assert_not_called()

            plugin.friend_service.handle_friend_request = AsyncMock(
                side_effect=RuntimeError("boom")
            )
            req_ev = _make_qq_event(
                raw_message={
                    "post_type": "request",
                    "request_type": "friend",
                    "user_id": 10000001,
                    "flag": "f1",
                }
            )
            await plugin.on_friend_request(req_ev)
            req_ev.stop_event.assert_called_once()

    def test_help_menu_includes_friend_whitelist(self) -> None:
        self.assertIn("/friend-whitelist", HELP_MENU)
