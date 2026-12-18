from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sqlalchemy.exc import SQLAlchemyError

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .friend_whitelist import (
    FriendWhitelistService,
    FriendWhitelistStore,
    OneBotClient,
    format_error_brief,
    normalize_qq,
)
from .reports import read_usage, render_host_status, render_usage

PLUGIN_NAME = "astrbot_plugin_ops_commands"

HELP_MENU = (
    "\n\n运维指令\n"
    "/server（别名 /check-server-status）宿主机状态和流量，仅管理员\n"
    "/api（别名 /check-api-usage）日/周/月 Token 与美元折算，仅管理员\n"
    "/friend-whitelist（别名 /好友白名单）私聊管理好友预授权自动通过，仅管理员"
)


class OpsCommands(Star):
    """Provide administrator-only operations reports and friend allowlist."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None):
        super().__init__(context, config)
        state_path = (
            Path(get_astrbot_data_path())
            / "plugin_data"
            / PLUGIN_NAME
            / "friend_whitelist.json"
        )
        store = FriendWhitelistStore(state_path, warn=logger.warning)
        self.friend_service = FriendWhitelistService(
            store, warn=logger.warning, info=logger.info
        )

    def _resolve_qq_bot(
        self, event: AstrMessageEvent
    ) -> tuple[OneBotClient | None, str, str, str]:
        """Return ``(bot, platform_id, self_id, warning_msg)``."""
        if isinstance(event, AiocqhttpMessageEvent):
            bot = getattr(event, "bot", None)
            platform_id = str(event.get_platform_id() or "").strip()
            self_id = str(event.get_self_id() or "").strip()
            if bot is not None and hasattr(bot, "call_action"):
                return bot, platform_id, self_id, ""
        platform_mgr = getattr(self.context, "platform_manager", None)
        matches: list[tuple[OneBotClient, str]] = []
        for platform in getattr(platform_mgr, "platform_insts", ()) or ():
            meta = platform.meta()
            if getattr(meta, "name", "") == "aiocqhttp":
                get_client = getattr(platform, "get_client", None)
                client = (
                    get_client() if callable(get_client) else getattr(platform, "bot", None)
                )
                if client is not None and hasattr(client, "call_action"):
                    matches.append((client, str(getattr(meta, "id", "") or "").strip()))
        if len(matches) == 1:
            return matches[0][0], matches[0][1], "", ""
        if len(matches) > 1:
            return (
                None,
                "",
                "",
                "检测到多个在线 QQ 适配器，请直接私聊目标机器人 QQ 执行 /friend-whitelist。",
            )
        return None, "", "", ""

    def _admin_qq_ids(self) -> list[str]:
        try:
            cfg = self.context.get_config() or {}
        except Exception:
            return []
        raw_admins = cfg.get("admins_id", [])
        if not isinstance(raw_admins, list):
            return []
        seen: set[str] = set()
        result: list[str] = []
        for item in raw_admins:
            qq = normalize_qq(item)
            if qq and qq not in seen:
                seen.add(qq)
                result.append(qq)
        return result

    async def _notify_admins(
        self,
        preferred_umo: str | None,
        platform_id: str,
        message: str,
    ) -> None:
        if not platform_id:
            return
        admin_qqs = self._admin_qq_ids()
        if not admin_qqs:
            logger.warning("[friend-whitelist] 未配置有效的 QQ 管理员，跳过通知")
            return
        chain = MessageChain([Plain(text=message)])
        prefix = f"{platform_id}:FriendMessage:"
        if preferred_umo and preferred_umo.startswith(prefix):
            preferred_qq = normalize_qq(preferred_umo[len(prefix) :])
            if preferred_qq and preferred_qq in admin_qqs:
                try:
                    if await self.context.send_message(preferred_umo, chain):
                        return
                except Exception as exc:
                    logger.warning(
                        f"[friend-whitelist] 发送通知至原管理员会话失败: {format_error_brief(exc)}"
                    )
        for admin_qq in admin_qqs:
            target_umo = f"{prefix}{admin_qq}"
            if target_umo == preferred_umo:
                continue
            try:
                await self.context.send_message(target_umo, chain)
            except Exception as exc:
                logger.warning(
                    f"[friend-whitelist] 发送管理员通知失败: {format_error_brief(exc)}"
                )

    @filter.command("check-api-usage", alias={"api"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def check_api_usage(self, event: AstrMessageEvent):
        """Reply with local token usage and standard-price USD estimates.

        Args:
            event: Matching administrator command event.
        """
        event.should_call_llm(False)
        try:
            message = render_usage(await read_usage(self.context.get_db()))
        except SQLAlchemyError:
            logger.warning("Cannot read the AstrBot chat request ledger")
            message = "API 用量暂不可用：无法读取 AstrBot 请求记录。"
        yield event.plain_result(message).stop_event()

    @filter.command("check-server-status", alias={"server"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def check_server_status(self, event: AstrMessageEvent):
        """Reply with the latest published host snapshot.

        Args:
            event: Matching administrator command event.
        """
        event.should_call_llm(False)
        yield event.plain_result(render_host_status()).stop_event()

    @filter.command("friend-whitelist", alias={"好友白名单"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def friend_whitelist(self, event: AstrMessageEvent, args: GreedyStr):
        """Manage the pre-authorized friend-request allowlist via private chat.

        Note: ``args`` intentionally has no default value because AstrBot's
        ``CommandFilter.init_handler_md`` stores the default value instead of
        the ``GreedyStr`` annotation when a default is provided, which would
        silently truncate multi-token remarks.
        """
        event.should_call_llm(False)
        if not event.is_private_chat():
            yield event.plain_result(
                "为保护隐私，请私聊机器人使用 /friend-whitelist。"
            ).stop_event()
            return
        bot, platform_id, self_id, bot_warning = self._resolve_qq_bot(event)
        reply = await self.friend_service.handle_command(
            str(args or ""),
            bot=bot,
            admin_id=str(event.get_sender_id() or "").strip(),
            admin_umo=str(getattr(event, "unified_msg_origin", "") or "").strip(),
            platform_id=platform_id,
            self_id=self_id,
            is_qq_sender=isinstance(event, AiocqhttpMessageEvent),
            bot_warning=bot_warning,
        )
        yield event.plain_result(reply).stop_event()

    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.OTHER_MESSAGE,
        priority=20,
    )
    async def on_friend_request(self, event: AstrMessageEvent):
        """Intercept OneBot 11 ``request/friend`` events for allowlist approval."""
        if not isinstance(event, AiocqhttpMessageEvent):
            return
        raw = getattr(event.message_obj, "raw_message", None)
        if not isinstance(raw, Mapping):
            return
        if raw.get("post_type") != "request" or raw.get("request_type") != "friend":
            return

        event.should_call_llm(False)
        event.stop_event()
        bot = getattr(event, "bot", None)
        if bot is None or not hasattr(bot, "call_action"):
            logger.warning("[friend-whitelist] 收到好友申请事件但缺少 aiocqhttp bot 客户端")
            return
        platform_id = str(event.get_platform_id() or "").strip()
        try:
            await self.friend_service.handle_friend_request(
                bot=bot,
                qq_raw=raw.get("user_id"),
                flag_raw=raw.get("flag"),
                comment_raw=raw.get("comment"),
                platform_id=platform_id,
                notify=self._notify_admins,
            )
        except Exception as exc:
            logger.warning(
                f"[friend-whitelist] 处理好友申请事件异常: {format_error_brief(exc)}"
            )

    @filter.on_decorating_result()
    async def append_help_menu(self, event: AstrMessageEvent):
        """Append operations entries to the built-in help result."""
        handlers = event.get_extra("activated_handlers", [])
        if not any(
            handler.handler_module_path
            == "astrbot.builtin_stars.builtin_commands.main"
            and handler.handler_name == "help"
            for handler in handlers
        ):
            return
        result = event.get_result()
        if result is None or not result.chain:
            return
        if any(
            isinstance(component, Plain) and HELP_MENU in component.text
            for component in result.chain
        ):
            return
        result.chain.append(Plain(text=HELP_MENU))
