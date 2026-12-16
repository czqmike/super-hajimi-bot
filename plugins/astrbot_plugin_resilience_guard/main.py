from __future__ import annotations

from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.provider import LLMResponse
from astrbot.api.star import Context, Star
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.persona_error_reply import (
    extract_persona_custom_error_message_from_event,
    set_persona_custom_error_message_on_event,
)

from .config import GuardConfig
from .provider_guards import (
    install_gemini_guards,
    install_xai_web_search_guard,
    uninstall_gemini_guards,
    uninstall_xai_web_search_guard,
)
from .turn_monitor import (
    TurnMonitor,
    install_runner_fallback_hook,
    uninstall_runner_fallback_hook,
)


async def _send_plain_message(event: AstrMessageEvent, text: str) -> None:
    await event.send(MessageChain().message(text))


class ResilienceGuardPlugin(Star):
    """Provider resilience guards and slow/fallback/error user-facing backup notices."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.guard_cfg = GuardConfig.from_mapping(dict(self.config) if self.config else {})
        self.monitor = TurnMonitor(self.guard_cfg)

        self._gemini_cls: Any = None
        self._responses_cls: Any = None
        self._runner_cls: Any = None

        self._install_runtime_hooks()

    def _install_runtime_hooks(self) -> None:
        try:
            from astrbot.core.provider.sources.gemini_source import ProviderGoogleGenAI

            self._gemini_cls = ProviderGoogleGenAI
            install_gemini_guards(ProviderGoogleGenAI, self.guard_cfg)
        except Exception as exc:
            logger.warning("ResilienceGuard failed to install Gemini guards: %s", exc)

        try:
            from astrbot.core.provider.sources.openai_responses_source import (
                ProviderOpenAIResponses,
            )

            self._responses_cls = ProviderOpenAIResponses
            install_xai_web_search_guard(ProviderOpenAIResponses, self.guard_cfg)
        except Exception as exc:
            logger.warning("ResilienceGuard failed to install xAI web_search guard: %s", exc)

        try:
            from astrbot.core.agent.runners.tool_loop_agent_runner import (
                ToolLoopAgentRunner,
            )

            self._runner_cls = ToolLoopAgentRunner
            install_runner_fallback_hook(ToolLoopAgentRunner, self.monitor)
        except Exception as exc:
            logger.warning("ResilienceGuard failed to install runner fallback hook: %s", exc)

        logger.info(
            "ResilienceGuard initialized: enabled=%s gemini_sig=%s gemini_sp_retry=%s xai_web_search=%s slow_notice=%s(%.1fs)",
            self.guard_cfg.enabled,
            self.guard_cfg.gemini_signature_guard,
            self.guard_cfg.gemini_server_parts_retry,
            self.guard_cfg.xai_native_web_search,
            self.guard_cfg.slow_notice_enabled,
            self.guard_cfg.slow_notice_delay_sec,
        )

    @filter.on_agent_begin(priority=95)
    async def on_agent_begin_guard(
        self,
        event: AstrMessageEvent,
        run_context: ContextWrapper,
    ) -> None:
        has_existing = bool(extract_persona_custom_error_message_from_event(event))
        self.monitor.begin_turn(
            event,
            send_fn=_send_plain_message,
            set_custom_error_fn=set_persona_custom_error_message_on_event,
            has_existing_custom_error=has_existing,
        )

    @filter.on_decorating_result(priority=95)
    async def on_decorating_result_guard(self, event: AstrMessageEvent) -> None:
        result = event.get_result()
        if result is not None and getattr(result, "chain", None):
            self.monitor.mark_output_emitted(event)

    @filter.on_agent_done(priority=90)
    async def on_agent_done_guard(
        self,
        event: AstrMessageEvent,
        run_context: ContextWrapper,
        response: LLMResponse,
    ) -> None:
        end_reason = getattr(run_context, "run_end_reason", None)
        has_existing = bool(extract_persona_custom_error_message_from_event(event))
        await self.monitor.finish_turn(
            event,
            end_reason=end_reason,
            response=response,
            has_existing_custom_error=has_existing,
            set_custom_error_fn=set_persona_custom_error_message_on_event,
            send_fn=_send_plain_message,
        )

    async def terminate(self) -> None:
        self.monitor.cancel_all()
        if self._gemini_cls is not None:
            try:
                uninstall_gemini_guards(self._gemini_cls)
            except Exception as exc:
                logger.warning("ResilienceGuard failed to uninstall Gemini guards: %s", exc)
        if self._responses_cls is not None:
            try:
                uninstall_xai_web_search_guard(self._responses_cls)
            except Exception as exc:
                logger.warning("ResilienceGuard failed to uninstall xAI guard: %s", exc)
        if self._runner_cls is not None:
            try:
                uninstall_runner_fallback_hook(self._runner_cls)
            except Exception as exc:
                logger.warning("ResilienceGuard failed to uninstall runner hook: %s", exc)
        logger.info("ResilienceGuard terminated cleanly.")
