from sqlalchemy.exc import SQLAlchemyError

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Star

from .reports import read_usage, render_host_status, render_usage

HELP_MENU = (
    "\n\n运维指令\n"
    "/server（别名 /check-server-status）宿主机状态和流量，仅管理员\n"
    "/api（别名 /check-api-usage）日/周/月 Token 与美元折算，仅管理员"
)


class OpsCommands(Star):
    """Provide administrator-only operations reports."""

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
