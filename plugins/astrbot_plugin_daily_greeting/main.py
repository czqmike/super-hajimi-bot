from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
import random

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .styles import (
    GreetingConfig,
    GreetingStyle,
    build_greeting_prompt,
    clean_greeting_text,
    compute_next_run,
    load_state,
    pick_next_style,
    save_state,
    should_trigger_now,
)

HELP_MENU = (
    "\n\n每日早安（仅管理员）\n"
    "/早安状态 查看计划 · /早安预览 试看 · /早安发送 立即发"
)


class DailyGreetingPlugin(Star):
    """Send a varied in-character morning greeting to the owner at 08:10 CST daily."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.raw_config = config or {}
        self.cfg = GreetingConfig.from_mapping(
            dict(self.raw_config) if self.raw_config else {}
        )
        self.state_path = (
            Path(get_astrbot_data_path())
            / "plugin_data"
            / "astrbot_plugin_daily_greeting"
            / "state.json"
        )
        self._send_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._next_run_planned: datetime | None = None
        self._planned_jitter_date: str = ""
        self._planned_jitter_sec: int = 0
        if self.cfg.enabled and not self.cfg.target_umo:
            logger.warning(
                "DailyGreetingPlugin enabled but target_umo is empty; scheduler paused until configured."
            )
        elif self.cfg.enabled:
            self._task = asyncio.create_task(
                self._scheduler_loop(), name="hajimi-daily-greeting"
            )
            logger.info(
                "DailyGreetingPlugin started: target=%s time=%02d:%02d (%s) jitter=0-%ds",
                self.cfg.target_umo,
                self.cfg.hour,
                self.cfg.minute,
                self.cfg.timezone,
                self.cfg.jitter_max_seconds,
            )
        else:
            logger.info("DailyGreetingPlugin loaded in disabled state.")

    async def terminate(self):
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("DailyGreetingPlugin stopped cleanly.")

    def _now_local(self) -> datetime:
        return datetime.now(self.cfg.tz())

    async def _resolve_persona_prompt(self, target_umo: str) -> str:
        try:
            persona_mgr = getattr(self.context, "persona_manager", None)
            if persona_mgr is not None:
                p = await persona_mgr.get_default_persona_v3(umo=target_umo)
                if isinstance(p, dict) and p.get("prompt"):
                    return str(p["prompt"])
                if hasattr(p, "prompt") and getattr(p, "prompt"):
                    return str(getattr(p, "prompt"))
        except Exception as exc:
            logger.warning("DailyGreeting failed to load live persona: %s", exc)
        return (
            "你是哈基米，一只机灵可爱、嘴甜又带点小傲娇的猫猫伙伴，平时和铲屎官私聊自然亲切，"
            "自称本咪或我，不用客服腔。"
        )

    async def _generate_greeting(
        self,
        now_local: datetime,
        style: GreetingStyle,
        history: list[dict[str, str]],
    ) -> tuple[str, str]:
        """Generate a greeting via the active LLM provider; fall back cleanly on error."""
        prompt = build_greeting_prompt(now_local, style, history)
        system_prompt = await self._resolve_persona_prompt(self.cfg.target_umo)

        try:
            provider_id = await self.context.get_current_chat_provider_id(
                umo=self.cfg.target_umo
            )
            if provider_id:
                resp = await asyncio.wait_for(
                    self.context.llm_generate(
                        chat_provider_id=provider_id,
                        system_prompt=system_prompt,
                        prompt=prompt,
                    ),
                    timeout=45.0,
                )
                raw_text = (
                    getattr(resp, "completion_text", None)
                    or getattr(resp, "text", None)
                    or ""
                )
                cleaned = clean_greeting_text(str(raw_text))
                if len(cleaned) >= 8:
                    return cleaned, f"llm:{provider_id}"
                logger.warning(
                    "DailyGreeting LLM output too short (%r); using fallback.", raw_text
                )
        except Exception as exc:
            logger.warning(
                "DailyGreeting LLM generation failed (%s: %s); using fallback.",
                type(exc).__name__,
                exc,
            )

        return style.fallback, "fallback"

    async def _record_to_conversation(
        self, now_local: datetime, greeting_text: str
    ) -> bool:
        if not self.cfg.record_in_conversation:
            return False
        try:
            conv_mgr = getattr(self.context, "conversation_manager", None)
            if conv_mgr is None:
                return False
            cid = await conv_mgr.get_curr_conversation_id(self.cfg.target_umo)
            if not cid:
                return False
            date_label = now_local.strftime("%Y-%m-%d %H:%M")
            await conv_mgr.add_message_pair(
                cid,
                user_message={
                    "role": "user",
                    "content": f"[系统：{date_label} 自动向铲屎官发送每日早安问好]",
                },
                assistant_message={
                    "role": "assistant",
                    "content": greeting_text,
                },
            )
            return True
        except Exception as exc:
            logger.warning(
                "DailyGreeting failed to append message to conversation history: %s",
                exc,
            )
            return False

    async def _dispatch_once(self, *, force: bool = False) -> dict[str, str | bool]:
        async with self._send_lock:
            now_local = self._now_local()
            today = now_local.strftime("%Y-%m-%d")
            state = load_state(self.state_path)

            if not self.cfg.target_umo:
                return {"sent": False, "reason": "target_umo_not_configured", "date": today}

            if not force and state.last_sent_date == today:
                return {"sent": False, "reason": "already_sent_today", "date": today}

            style = pick_next_style(state.history)
            greeting_text, source = await self._generate_greeting(
                now_local, style, state.history
            )

            state.last_attempt_date = today
            state.last_attempt_at = now_local.strftime("%Y-%m-%d %H:%M:%S CST")

            try:
                ok = await self.context.send_message(
                    self.cfg.target_umo,
                    MessageChain([Plain(text=greeting_text)]),
                )
            except Exception as exc:
                state.last_attempt_status = f"send_error:{type(exc).__name__}"
                save_state(state, self.state_path, self.cfg.max_history_entries)
                logger.warning(
                    "DailyGreeting failed to deliver to %s: %s",
                    self.cfg.target_umo,
                    exc,
                )
                return {
                    "sent": False,
                    "reason": state.last_attempt_status,
                    "style": style.label,
                    "source": source,
                }

            if not ok:
                state.last_attempt_status = "platform_not_found"
                save_state(state, self.state_path, self.cfg.max_history_entries)
                logger.warning(
                    "DailyGreeting platform not found for %s", self.cfg.target_umo
                )
                return {
                    "sent": False,
                    "reason": "platform_not_found",
                    "style": style.label,
                    "source": source,
                }

            recorded = await self._record_to_conversation(now_local, greeting_text)
            state.last_sent_date = today
            state.last_attempt_status = "sent"
            state.history.append(
                {
                    "date": today,
                    "sent_at": now_local.strftime("%Y-%m-%d %H:%M:%S CST"),
                    "style_id": style.style_id,
                    "style_label": style.label,
                    "source": source,
                    "recorded": str(recorded).lower(),
                    "text": greeting_text,
                }
            )
            save_state(state, self.state_path, self.cfg.max_history_entries)
            logger.info(
                "DailyGreeting sent to %s [%s/%s] recorded=%s: %s",
                self.cfg.target_umo,
                style.style_id,
                source,
                recorded,
                greeting_text[:60],
            )
            return {
                "sent": True,
                "date": today,
                "style": style.label,
                "source": source,
                "recorded": recorded,
                "text": greeting_text,
            }

    async def _scheduler_loop(self) -> None:
        try:
            # Give platform adapters a short moment to connect after container boot
            await asyncio.sleep(15)
            while True:
                now_local = self._now_local()
                state = load_state(self.state_path)

                if should_trigger_now(now_local, self.cfg, state):
                    # If waking up right at 08:10:00, apply small natural jitter inside 08:10
                    if (
                        now_local.hour == self.cfg.hour
                        and now_local.minute == self.cfg.minute
                        and now_local.second < 3
                        and self.cfg.jitter_max_seconds > 0
                    ):
                        await asyncio.sleep(
                            random.randint(3, max(3, self.cfg.jitter_max_seconds))
                        )
                    await self._dispatch_once(force=False)
                    await asyncio.sleep(5)
                    continue

                base_next = compute_next_run(now_local, self.cfg, state, 0)
                target_day = base_next.strftime("%Y-%m-%d")
                if target_day != self._planned_jitter_date:
                    self._planned_jitter_date = target_day
                    self._planned_jitter_sec = (
                        random.randint(0, self.cfg.jitter_max_seconds)
                        if self.cfg.jitter_max_seconds > 0
                        else 0
                    )
                next_run = compute_next_run(
                    now_local, self.cfg, state, self._planned_jitter_sec
                )
                self._next_run_planned = next_run
                wait_seconds = max(5.0, (next_run - now_local).total_seconds())
                # Wake periodically (max 10 min) to stay resilient against clock adjustments
                await asyncio.sleep(min(wait_seconds, 600.0))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("DailyGreeting scheduler loop error: %s", exc)

    @filter.command("早安状态", alias={"morning-status"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def morning_status(self, event: AstrMessageEvent):
        event.should_call_llm(False)
        now_local = self._now_local()
        state = load_state(self.state_path)
        next_run = self._next_run_planned or compute_next_run(
            now_local, self.cfg, state, 0
        )
        lines = [
            "每日早安状态",
            f"- 开关：{'已启用' if self.cfg.enabled else '已停用'}",
            f"- 目标：{self.cfg.target_umo}",
            f"- 时间：每天 {self.cfg.hour:02d}:{self.cfg.minute:02d}（{self.cfg.timezone}，随机抖动 0–{self.cfg.jitter_max_seconds}s）",
            f"- 下次预计：{next_run.strftime('%Y-%m-%d %H:%M:%S CST')}",
            f"- 最近状态：{state.last_attempt_status or '尚未触发'}（{state.last_attempt_at or '-'}）",
        ]
        if state.history:
            lines.append("- 最近记录：")
            for item in state.history[-5:]:
                lines.append(
                    f"  · {item.get('date')} [{item.get('style_label')}] {str(item.get('text', ''))[:32]}"
                )
        yield event.plain_result("\n".join(lines)).stop_event()

    @filter.command("早安预览", alias={"morning-preview"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def morning_preview(self, event: AstrMessageEvent):
        event.should_call_llm(False)
        now_local = self._now_local()
        state = load_state(self.state_path)
        style = pick_next_style(state.history)
        text, source = await self._generate_greeting(now_local, style, state.history)
        msg = f"【早安预览 · {style.label}（{source}，未发送/未记入历史）】\n{text}"
        yield event.plain_result(msg).stop_event()

    @filter.command("早安发送", alias={"morning-send"})
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def morning_send(self, event: AstrMessageEvent, mode: str = ""):
        event.should_call_llm(False)
        force = mode.strip().lower() in {"force", "强制", "f"}
        result = await self._dispatch_once(force=force)
        if result.get("sent"):
            yield event.plain_result(
                f"已发送今日早安 [{result.get('style')}]（{result.get('source')}）：\n{result.get('text')}"
            ).stop_event()
        elif result.get("reason") == "already_sent_today":
            yield event.plain_result(
                "今天已经发送过早安啦（如需强制再发一条，请用 /早安发送 force）。"
            ).stop_event()
        else:
            yield event.plain_result(
                f"早安发送未完成：{result.get('reason')}"
            ).stop_event()

    @filter.on_decorating_result()
    async def append_help_menu(self, event: AstrMessageEvent):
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
