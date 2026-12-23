from __future__ import annotations

from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.persona_error_reply import (
    extract_persona_custom_error_message_from_event,
    set_persona_custom_error_message_on_event,
)
from astrbot.core.star.filter.command import GreedyStr

from .commands import HELP_MENU, extract_mentioned_ids, handle_safe_mode_command
from .config import GuardConfig
from .provider_guards import (
    install_context_compression_guard,
    install_gemini_guards,
    install_xai_web_search_guard,
    uninstall_context_compression_guard,
    uninstall_gemini_guards,
    uninstall_xai_web_search_guard,
)
from .safety_bypass import (
    install_content_safety_bypass_guard,
    is_safety_bypass_event,
    relax_safe_mode_prompt,
    strip_safety_instructions,
    uninstall_content_safety_bypass_guard,
)
from .turn_monitor import (
    TurnMonitor,
    install_runner_fallback_hook,
    uninstall_runner_fallback_hook,
)


async def _send_plain_message(event: AstrMessageEvent, text: str) -> None:
    await event.send(MessageChain().message(text))


class ResilienceGuardPlugin(Star):
    """Provider resilience guards, xAI native search, admin safety whitelist, and backup notices."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.guard_cfg = GuardConfig.from_mapping(dict(self.config) if self.config else {})
        self.monitor = TurnMonitor(self.guard_cfg)

        self._gemini_cls: Any = None
        self._responses_cls: Any = None
        self._context_manager_cls: Any = None
        self._runner_cls: Any = None
        self._content_safety_cls: Any = None

        self._install_runtime_hooks()

    def _get_admin_ids(self) -> tuple[str, ...]:
        try:
            global_cfg = self.context.get_config()
            if isinstance(global_cfg, dict):
                raw = global_cfg.get("admins_id") or []
                return tuple(str(x).strip() for x in raw if str(x).strip())
        except Exception:
            pass
        return ()

    def _is_safety_bypass_event(self, event: Any) -> bool:
        return is_safety_bypass_event(
            event,
            self.guard_cfg,
            admin_ids=self._get_admin_ids(),
        )

    def _apply_and_save_config(self, updates: dict[str, Any]) -> GuardConfig:
        prev_values: dict[str, tuple[bool, Any]] = {}
        for k, v in updates.items():
            prev_values[k] = (k in self.config, self.config.get(k))
            self.config[k] = v

        new_cfg = GuardConfig.from_mapping(dict(self.config))
        save_fn = getattr(self.config, "save_config", None)
        if callable(save_fn):
            try:
                save_fn()
            except Exception:
                for k, (existed, old_val) in prev_values.items():
                    if existed:
                        self.config[k] = old_val
                    else:
                        self.config.pop(k, None)
                raise

        self.guard_cfg = new_cfg
        self.monitor.config = new_cfg
        if self._gemini_cls is not None:
            install_gemini_guards(self._gemini_cls, self.guard_cfg)
        if self._responses_cls is not None:
            install_xai_web_search_guard(self._responses_cls, self.guard_cfg)
        if self._context_manager_cls is not None:
            install_context_compression_guard(self._context_manager_cls, self.guard_cfg)
        if self._content_safety_cls is not None:
            install_content_safety_bypass_guard(
                self._content_safety_cls,
                self.guard_cfg,
                admin_ids_getter=self._get_admin_ids,
            )
        return new_cfg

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
            logger.warning("ResilienceGuard failed to install xAI search guard: %s", exc)

        try:
            from astrbot.core.agent.context.manager import ContextManager

            self._context_manager_cls = ContextManager
            install_context_compression_guard(ContextManager, self.guard_cfg)
        except Exception as exc:
            logger.warning(
                "ResilienceGuard failed to install context compression guard: %s", exc
            )

        try:
            from astrbot.core.pipeline.content_safety_check.stage import (
                ContentSafetyCheckStage,
            )

            self._content_safety_cls = ContentSafetyCheckStage
            install_content_safety_bypass_guard(
                ContentSafetyCheckStage,
                self.guard_cfg,
                admin_ids_getter=self._get_admin_ids,
            )
        except Exception as exc:
            logger.warning(
                "ResilienceGuard failed to install ContentSafety bypass guard: %s", exc
            )

        try:
            from astrbot.core.agent.runners.tool_loop_agent_runner import (
                ToolLoopAgentRunner,
            )

            self._runner_cls = ToolLoopAgentRunner
            install_runner_fallback_hook(
                ToolLoopAgentRunner,
                self.monitor,
                safety_bypass_checker=lambda ev: (
                    self.guard_cfg.admin_bypass_gemini_safety
                    and self._is_safety_bypass_event(ev)
                ),
            )
        except Exception as exc:
            logger.warning("ResilienceGuard failed to install runner hook: %s", exc)

        logger.info(
            "ResilienceGuard initialized: enabled=%s gemini_sig=%s gemini_sp_retry=%s "
            "xai_web_search=%s xai_x_search=%s xai_agent_search=%s "
            "admin_safety_bypass=%s safe_mode_remove_sexual=%s whitelist=%d slow_notice=%s(%.1fs)",
            self.guard_cfg.enabled,
            self.guard_cfg.gemini_signature_guard,
            self.guard_cfg.gemini_server_parts_retry,
            self.guard_cfg.xai_native_web_search,
            self.guard_cfg.xai_native_x_search,
            self.guard_cfg.xai_search_in_agent_turns,
            self.guard_cfg.admin_safety_bypass,
            self.guard_cfg.safe_mode_remove_sexual,
            len(self.guard_cfg.safety_bypass_whitelist),
            self.guard_cfg.slow_notice_enabled,
            self.guard_cfg.slow_notice_delay_sec,
        )

    @filter.on_llm_request(priority=99)
    async def on_llm_request_guard(
        self,
        event: AstrMessageEvent,
        req: ProviderRequest,
    ) -> None:
        if not self.guard_cfg.enabled:
            return
        if self.guard_cfg.admin_bypass_safe_mode_prompt and self._is_safety_bypass_event(
            event
        ):
            cleaned, removed = strip_safety_instructions(getattr(req, "system_prompt", None))
            if removed:
                req.system_prompt = cleaned
                logger.info(
                    "ResilienceGuard bypassed Safe Mode prompt for whitelisted user (platform=%s private=%s)",
                    event.get_platform_name(),
                    event.is_private_chat(),
                )
            return

        if self.guard_cfg.safe_mode_remove_sexual:
            updated, changed = relax_safe_mode_prompt(
                getattr(req, "system_prompt", None),
                remove_sexual=True,
            )
            if changed:
                req.system_prompt = updated
                logger.debug(
                    "ResilienceGuard removed sexual rule from Safe Mode prompt (platform=%s private=%s)",
                    event.get_platform_name(),
                    event.is_private_chat(),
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

    @filter.command("safe_mode")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def safe_mode_command(self, event: AstrMessageEvent, args: GreedyStr):
        """Manage safety bypass whitelist and Safe Mode toggles (admin only)."""
        event.should_call_llm(False)
        reply = handle_safe_mode_command(
            str(args or ""),
            cfg=self.guard_cfg,
            admin_ids=self._get_admin_ids(),
            mentioned_ids=extract_mentioned_ids(event),
            apply_and_save=self._apply_and_save_config,
        )
        yield event.plain_result(reply).stop_event()

    @filter.on_decorating_result()
    async def append_help_menu(self, event: AstrMessageEvent) -> None:
        """Append ONLY one minimal /safe_mode entry to built-in /help."""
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
        if self._context_manager_cls is not None:
            try:
                uninstall_context_compression_guard(self._context_manager_cls)
            except Exception as exc:
                logger.warning(
                    "ResilienceGuard failed to uninstall context compression guard: %s",
                    exc,
                )
        if self._content_safety_cls is not None:
            try:
                uninstall_content_safety_bypass_guard(self._content_safety_cls)
            except Exception as exc:
                logger.warning(
                    "ResilienceGuard failed to uninstall ContentSafety bypass guard: %s",
                    exc,
                )
        if self._runner_cls is not None:
            try:
                uninstall_runner_fallback_hook(self._runner_cls)
            except Exception as exc:
                logger.warning("ResilienceGuard failed to uninstall runner hook: %s", exc)
        logger.info("ResilienceGuard terminated cleanly.")
