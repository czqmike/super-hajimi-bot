from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Sequence

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import At, Plain, Reply
from astrbot.api.star import Context, Star
from astrbot.core.star.filter.command import GreedyStr
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .vote_logic import (
    PollDefinition,
    ScheduleDefinition,
    VoteConfig,
    compute_end_from_clock,
    compute_remind_at,
    format_dt_short,
    format_mode_label,
    format_options_block,
    format_poll_announcement,
    format_poll_result,
    format_reminder_text,
    format_vote_ack,
    next_cron_time,
    normalize_text,
    parse_create_args,
    parse_deadline_datetime,
    parse_duration_minutes,
    parse_option_entries,
    parse_schedule_args,
    parse_schedule_spec,
    parse_vote_message,
    sanitize_display_name,
)
from .store import GroupVoteStore, PollRecord, ScheduleRecord


# Intentionally a single minimal entry in /help (never expands subcommands).
HELP_MENU = "\n\n群投票\n/投票 群内投票与定时投票"

DETAILED_USAGE = (
    "群投票用法：\n"
    "1. 发起投票：/投票 发起 标题 | 选项1 | 选项2 [| 多选] [| 时长 2小时 / 截止 18:00] [| 提醒 60分钟 / 不提醒]\n"
    "2. 定时投票：/投票 定时 时间规则 | 标题 | 选项1 | 选项2 [| 多选] [| 时长 2小时 / 截止 18:00]\n"
    "   时间规则示例：每天 11:00、工作日 09:30、每周五 17:00、明天 09:00 或 5 段 Cron\n"
    "3. 参与投票：投票进行中直接在群内发送序号即可（如 1；多选如 1 2），截止前可改票\n"
    "4. 查看与管理：/投票 结果、/投票 结束、/投票 取消、/投票 提醒、/投票 列表、/投票 定时列表、/投票 删定时 <ID>\n"
    "说明：默认单选、时长 2 小时、截止前 1 小时 @ 未投票成员、截止后自动统计结果；选项支持自定义跳号（如 6: 仅周六 | 7: 仅周日）。"
)


def extract_sender_group_nickname(event: AstrMessageEvent) -> str:
    """Extract group nickname (card) first, then QQ nickname; never expose raw QQ."""
    card = None
    nickname = None
    sender_id = str(getattr(event, "get_sender_id", lambda: "")() or "").strip()
    msg_obj = getattr(event, "message_obj", None)
    raw_msg = getattr(msg_obj, "raw_message", None) if msg_obj is not None else None
    if isinstance(raw_msg, dict):
        sender_dict = raw_msg.get("sender")
        if isinstance(sender_dict, dict):
            card = sender_dict.get("card")
            nickname = sender_dict.get("nickname")
    sender_name = ""
    get_sender_name = getattr(event, "get_sender_name", None)
    if callable(get_sender_name):
        sender_name = str(get_sender_name() or "").strip()
    if sender_id and sender_name == sender_id and sender_id.isdigit():
        sender_name = ""
    return sanitize_display_name(card, sender_name or nickname, fallback="群成员")


def is_clean_vote_message(event: AstrMessageEvent) -> bool:
    """Only accept pure text (optionally replying to bot or @bot) as a ballot."""
    get_messages = getattr(event, "get_messages", None)
    if not callable(get_messages):
        return True
    messages = get_messages() or []
    self_id = str(getattr(event, "get_self_id", lambda: "")() or "").strip()
    has_plain = False
    for seg in messages:
        if isinstance(seg, Plain):
            if str(getattr(seg, "text", "") or "").strip():
                has_plain = True
            continue
        if isinstance(seg, At):
            target = str(getattr(seg, "qq", "") or "").strip()
            if self_id and target == self_id:
                continue
            return False
        if isinstance(seg, Reply):
            reply_sender = str(getattr(seg, "sender_id", "") or "").strip()
            if not reply_sender or (self_id and reply_sender == self_id):
                continue
            return False
        return False
    return has_plain


class GroupVotePlugin(Star):
    """Lightweight QQ group polling plugin with scheduled polls, 1/2/3 voting, and reminders."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.raw_config = config or {}
        self.cfg = VoteConfig.from_mapping(
            dict(self.raw_config) if self.raw_config else {}
        )
        db_path = (
            Path(get_astrbot_data_path())
            / "plugin_data"
            / "astrbot_plugin_group_vote"
            / "votes.db"
        )
        self.store = GroupVoteStore(db_path)
        self._tick_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        if self.cfg.enabled:
            self._task = asyncio.create_task(
                self._scheduler_loop(), name="hajimi-group-vote-scheduler"
            )
            logger.info(
                "GroupVotePlugin started (tz=%s, default_duration=%dm, remind_before=%dm)",
                self.cfg.timezone,
                self.cfg.default_duration_minutes,
                self.cfg.default_remind_before_minutes,
            )
        else:
            logger.info("GroupVotePlugin loaded in disabled state.")

    async def terminate(self):
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("GroupVotePlugin stopped cleanly.")

    def _now_local(self) -> datetime:
        return datetime.now(self.cfg.tz())

    def _is_group_event(self, event: AstrMessageEvent) -> bool:
        is_private = getattr(event, "is_private_chat", None)
        if callable(is_private) and is_private():
            return False
        return bool(str(event.get_group_id() or "").strip())

    def _can_create(self, event: AstrMessageEvent) -> bool:
        if self.cfg.allow_non_admin_create:
            return True
        return bool(event.is_admin())

    def _can_manage(self, event: AstrMessageEvent, creator_id: str) -> bool:
        if event.is_admin():
            return True
        sender_id = str(event.get_sender_id() or "").strip()
        return bool(sender_id and sender_id == str(creator_id))

    def _resolve_qq_bot(
        self, platform_id: str = "", event: AstrMessageEvent | None = None
    ) -> tuple[Any | None, str]:
        """Return ``(onebot_client, self_id)`` if an aiocqhttp adapter is available."""
        if event is not None:
            bot = getattr(event, "bot", None)
            self_id = str(getattr(event, "get_self_id", lambda: "")() or "").strip()
            if bot is not None and hasattr(bot, "call_action"):
                return bot, self_id

        platform_mgr = getattr(self.context, "platform_manager", None)
        fallback: Any | None = None
        for platform in getattr(platform_mgr, "platform_insts", ()) or ():
            meta = getattr(platform, "meta", lambda: None)()
            if getattr(meta, "name", "") != "aiocqhttp":
                continue
            get_client = getattr(platform, "get_client", None)
            client = get_client() if callable(get_client) else getattr(platform, "bot", None)
            if client is None or not hasattr(client, "call_action"):
                continue
            if platform_id and getattr(meta, "id", "") == platform_id:
                return client, ""
            if fallback is None:
                fallback = client
        return fallback, ""

    async def _fetch_group_members(
        self,
        group_id: str,
        *,
        platform_id: str = "",
        bot_self_id: str = "",
        event: AstrMessageEvent | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        """Fetch raw group member list via OneBot11 and return ``(members, resolved_self_id)``."""
        bot, resolved_self_id = self._resolve_qq_bot(platform_id=platform_id, event=event)
        effective_self_id = resolved_self_id or bot_self_id
        if bot is None:
            return [], effective_self_id

        api_group_id: int | str = int(group_id) if str(group_id).isdigit() else str(group_id)
        routing: dict[str, Any] = {}
        if effective_self_id:
            routing["self_id"] = effective_self_id

        if not effective_self_id:
            try:
                login_info = await bot.call_action("get_login_info")
                if isinstance(login_info, dict) and login_info.get("user_id") is not None:
                    effective_self_id = str(login_info["user_id"])
            except Exception as exc:
                logger.debug("GroupVote get_login_info failed: %s", exc)

        try:
            members = await bot.call_action(
                "get_group_member_list",
                group_id=api_group_id,
                **routing,
            )
            if isinstance(members, list):
                return [m for m in members if isinstance(m, dict)], effective_self_id
        except Exception as exc:
            logger.warning("GroupVote get_group_member_list failed: %s", exc)
        return [], effective_self_id

    def _build_name_map(self, members: Sequence[dict[str, Any]]) -> dict[str, str]:
        mapping: dict[str, str] = {}
        for m in members:
            uid = m.get("user_id")
            if uid is None:
                continue
            mapping[str(uid)] = sanitize_display_name(
                m.get("card"), m.get("nickname"), fallback="群成员"
            )
        return mapping

    async def _send_text(self, umo: str, text: str) -> bool:
        try:
            await self.context.send_message(umo, MessageChain([Plain(text=text)]))
            return True
        except Exception as exc:
            logger.warning("GroupVote send_message failed: %s", exc)
            return False

    async def _send_unvoted_reminder(
        self,
        poll: PollRecord,
        *,
        event: AstrMessageEvent | None = None,
        manual: bool = False,
    ) -> tuple[bool, int, str]:
        """Send @ reminder to unvoted members. Returns ``(sent, unvoted_count, note)``."""
        members, self_id = await self._fetch_group_members(
            poll.group_id,
            platform_id=poll.platform_id,
            bot_self_id=poll.bot_self_id,
            event=event,
        )
        if not members:
            return False, 0, "暂无法获取群成员列表，跳过 @ 提醒。"

        voted_ids = self.store.get_voter_ids(poll.id)
        excluded = set(self.cfg.ignored_user_ids)
        if self_id:
            excluded.add(self_id)

        unvoted_ids: list[str] = []
        seen: set[str] = set()
        for m in members:
            raw_uid = m.get("user_id")
            if raw_uid is None:
                continue
            uid = str(raw_uid).strip()
            if not uid or uid in seen or uid in voted_ids or uid in excluded:
                continue
            seen.add(uid)
            unvoted_ids.append(uid)

        if not unvoted_ids:
            return False, 0, "全员都已投票，无需提醒。"

        now_dt = self._now_local()
        remaining_minutes = max(
            1, int(round((poll.ends_at - now_dt.timestamp()) / 60.0))
        )
        body = format_reminder_text(
            poll_id=poll.id,
            title=poll.title,
            options=poll.options,
            allow_multi=poll.allow_multi,
            max_choices=poll.max_choices,
            ends_at=poll.ends_at,
            remaining_minutes=remaining_minutes,
            tz=self.cfg.tz(),
            now_dt=now_dt,
        )

        chunk_size = self.cfg.max_at_per_message
        chunks = [
            unvoted_ids[i : i + chunk_size]
            for i in range(0, len(unvoted_ids), chunk_size)
        ]

        sent_any = False
        for idx, chunk in enumerate(chunks):
            chain_parts: list[Any] = []
            for uid in chunk:
                chain_parts.append(At(qq=uid))
                chain_parts.append(Plain(text=" "))
            if idx == 0:
                chain_parts.append(Plain(text="\n" + body))
            else:
                chain_parts.append(
                    Plain(
                        text=f"\n⏰ 投票 #{poll.id}「{poll.title}」还未投票的同学请直接发送序号投票（第 {idx + 1}/{len(chunks)} 批）。"
                    )
                )
            try:
                await self.context.send_message(poll.umo, MessageChain(chain_parts))
                sent_any = True
            except Exception as exc:
                logger.warning("GroupVote reminder send failed: %s", exc)
            if idx + 1 < len(chunks):
                await asyncio.sleep(1.5)

        if not sent_any:
            return False, len(unvoted_ids), "提醒消息发送失败。"
        prefix = "已手动提醒" if manual else "已自动提醒"
        return True, len(unvoted_ids), f"{prefix} {len(unvoted_ids)} 位未投票成员。"

    async def _finalize_and_broadcast(
        self,
        poll: PollRecord,
        *,
        now_ts: float | None = None,
        event: AstrMessageEvent | None = None,
        broadcast: bool = True,
    ) -> str | None:
        """Close an open poll atomically and optionally broadcast its final tallied result."""
        ts = now_ts if now_ts is not None else self._now_local().timestamp()
        if not self.store.close_poll(poll.id, ts):
            return None
        members, _ = await self._fetch_group_members(
            poll.group_id,
            platform_id=poll.platform_id,
            bot_self_id=poll.bot_self_id,
            event=event,
        )
        name_map = self._build_name_map(members)
        ballots = [
            {
                "user_id": b.user_id,
                "display_name": b.display_name,
                "choices": b.choices,
            }
            for b in self.store.list_ballots(poll.id)
        ]
        now_dt = self._now_local()
        text = format_poll_result(
            poll_id=poll.id,
            title=poll.title,
            options=poll.options,
            allow_multi=poll.allow_multi,
            max_choices=poll.max_choices,
            ballots=ballots,
            name_map=name_map,
            tz=self.cfg.tz(),
            ends_at=poll.ends_at,
            is_final=True,
            now_dt=now_dt,
        )
        if broadcast:
            await self._send_text(poll.umo, text)
        return text

    async def _fire_schedule(self, sched: ScheduleRecord, now_dt: datetime) -> None:
        now_ts = now_dt.timestamp()
        grace_sec = self.cfg.misfire_grace_minutes * 60.0
        missed_by = now_ts - sched.next_run_at

        # Compute next trigger first and advance atomically to prevent duplicate firing.
        if sched.schedule_kind == "cron" and sched.cron_expr:
            next_dt = next_cron_time(sched.cron_expr, now_dt)
            new_next_ts = next_dt.timestamp()
            keep_enabled = True
        else:
            new_next_ts = sched.next_run_at
            keep_enabled = False

        if missed_by > grace_sec:
            self.store.advance_schedule(
                sched.id,
                expected_next_run_at=sched.next_run_at,
                last_run_at=None,
                new_next_run_at=new_next_ts,
                enabled=keep_enabled,
            )
            logger.info(
                "GroupVote skipped misfired schedule #%d (missed by %.0fs > grace %.0fs)",
                sched.id,
                missed_by,
                grace_sec,
            )
            return

        advanced = self.store.advance_schedule(
            sched.id,
            expected_next_run_at=sched.next_run_at,
            last_run_at=now_ts,
            new_next_run_at=new_next_ts,
            enabled=keep_enabled,
        )
        if not advanced:
            return

        # Close any already-expired poll in this group before opening the scheduled one.
        existing = self.store.get_open_poll(sched.group_id)
        if existing is not None and existing.ends_at <= now_ts:
            await self._finalize_and_broadcast(existing, now_ts=now_ts)
            existing = None

        if existing is not None:
            await self._send_text(
                sched.umo,
                f"定时投票「{sched.title}」到点，但本群仍有进行中的投票 #{existing.id}「{existing.title}」，本次已跳过。",
            )
            return

        if sched.end_clock:
            end_dt = compute_end_from_clock(now_dt, sched.end_clock)
        else:
            end_dt = now_dt + timedelta(minutes=sched.duration_minutes)
        ends_ts = end_dt.timestamp()
        remind_at = compute_remind_at(now_ts, ends_ts, sched.remind_before_minutes)

        try:
            poll = self.store.create_poll(
                group_id=sched.group_id,
                umo=sched.umo,
                platform_id=sched.platform_id,
                bot_self_id=sched.bot_self_id,
                creator_id=sched.creator_id,
                creator_name=sched.creator_name,
                title=sched.title,
                options=sched.options,
                allow_multi=sched.allow_multi,
                max_choices=sched.max_choices,
                starts_at=now_ts,
                ends_at=ends_ts,
                remind_before_minutes=sched.remind_before_minutes,
                remind_at=remind_at,
                schedule_id=sched.id,
                created_at=now_ts,
            )
        except RuntimeError:
            return

        announcement = format_poll_announcement(
            poll_id=poll.id,
            title=poll.title,
            options=poll.options,
            allow_multi=poll.allow_multi,
            max_choices=poll.max_choices,
            ends_at=poll.ends_at,
            remind_at=poll.remind_at,
            remind_before_minutes=poll.remind_before_minutes,
            tz=self.cfg.tz(),
            now_dt=now_dt,
            is_scheduled=True,
        )
        await self._send_text(poll.umo, announcement)

    async def _run_scheduler_tick(self) -> None:
        async with self._tick_lock:
            now_dt = self._now_local()
            now_ts = now_dt.timestamp()

            # 1. Close and tally expired polls first
            for poll in self.store.list_due_closures(now_ts):
                try:
                    await self._finalize_and_broadcast(poll, now_ts=now_ts)
                except Exception as exc:
                    logger.warning("GroupVote close poll #%d failed: %s", poll.id, exc)

            # 2. Send pre-deadline reminders for active polls
            for poll in self.store.list_due_reminders(now_ts):
                if not self.store.mark_reminded(poll.id, now_ts):
                    continue
                try:
                    await self._send_unvoted_reminder(poll, manual=False)
                except Exception as exc:
                    logger.warning("GroupVote remind poll #%d failed: %s", poll.id, exc)

            # 3. Trigger due scheduled polls
            for sched in self.store.list_due_schedules(now_ts):
                try:
                    await self._fire_schedule(sched, now_dt)
                except Exception as exc:
                    logger.warning("GroupVote fire schedule #%d failed: %s", sched.id, exc)

    async def _scheduler_loop(self) -> None:
        # Small initial delay so adapters finish connecting after startup
        await asyncio.sleep(5)
        while True:
            try:
                await self._run_scheduler_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("GroupVote scheduler tick error: %s", exc)
            await asyncio.sleep(self.cfg.scheduler_poll_seconds)

    async def _create_poll_from_def(
        self,
        event: AstrMessageEvent,
        poll_def: PollDefinition,
    ) -> tuple[bool, str]:
        group_id = str(event.get_group_id() or "").strip()
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        platform_id = str(getattr(event, "get_platform_id", lambda: "")() or "").strip()
        bot_self_id = str(getattr(event, "get_self_id", lambda: "")() or "").strip()
        creator_id = str(event.get_sender_id() or "").strip()
        creator_name = extract_sender_group_nickname(event)
        now_dt = self._now_local()
        now_ts = now_dt.timestamp()

        # Auto-close expired poll if any before checking conflict
        existing = self.store.get_open_poll(group_id)
        if existing is not None and existing.ends_at <= now_ts:
            await self._finalize_and_broadcast(existing, now_ts=now_ts, event=event)
            existing = None
        if existing is not None:
            return (
                False,
                f"本群当前已有进行中的投票 #{existing.id}「{existing.title}」，请先发送 /投票 结束 或等其截止后再发起新投票。",
            )

        ends_dt = (
            poll_def.ends_at
            if poll_def.ends_at is not None
            else now_dt + timedelta(minutes=poll_def.duration_minutes)
        )
        ends_ts = ends_dt.timestamp()
        remind_at = compute_remind_at(now_ts, ends_ts, poll_def.remind_before_minutes)

        try:
            poll = self.store.create_poll(
                group_id=group_id,
                umo=umo,
                platform_id=platform_id,
                bot_self_id=bot_self_id,
                creator_id=creator_id,
                creator_name=creator_name,
                title=poll_def.title,
                options=poll_def.options,
                allow_multi=poll_def.allow_multi,
                max_choices=poll_def.max_choices,
                starts_at=now_ts,
                ends_at=ends_ts,
                remind_before_minutes=poll_def.remind_before_minutes,
                remind_at=remind_at,
                created_at=now_ts,
            )
        except RuntimeError as exc:
            if str(exc).startswith("OPEN_POLL_EXISTS:"):
                return False, "本群已有进行中的投票，请先结束后再发起。"
            raise

        text = format_poll_announcement(
            poll_id=poll.id,
            title=poll.title,
            options=poll.options,
            allow_multi=poll.allow_multi,
            max_choices=poll.max_choices,
            ends_at=poll.ends_at,
            remind_at=poll.remind_at,
            remind_before_minutes=poll.remind_before_minutes,
            tz=self.cfg.tz(),
            now_dt=now_dt,
        )
        return True, text

    def _create_schedule_from_def(
        self,
        event: AstrMessageEvent,
        sched_def: ScheduleDefinition,
    ) -> tuple[bool, str]:
        group_id = str(event.get_group_id() or "").strip()
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        platform_id = str(getattr(event, "get_platform_id", lambda: "")() or "").strip()
        bot_self_id = str(getattr(event, "get_self_id", lambda: "")() or "").strip()
        creator_id = str(event.get_sender_id() or "").strip()
        creator_name = extract_sender_group_nickname(event)
        now_dt = self._now_local()

        sched = self.store.create_schedule(
            group_id=group_id,
            umo=umo,
            platform_id=platform_id,
            bot_self_id=bot_self_id,
            creator_id=creator_id,
            creator_name=creator_name,
            title=sched_def.poll.title,
            options=sched_def.poll.options,
            allow_multi=sched_def.poll.allow_multi,
            max_choices=sched_def.poll.max_choices,
            duration_minutes=sched_def.poll.duration_minutes,
            end_clock=sched_def.poll.end_clock,
            remind_before_minutes=sched_def.poll.remind_before_minutes,
            schedule_kind=sched_def.schedule.schedule_kind,
            cron_expr=sched_def.schedule.cron_expr,
            schedule_label=sched_def.schedule.label,
            next_run_at=sched_def.schedule.next_run_at.timestamp(),
            created_at=now_dt.timestamp(),
        )
        mode = format_mode_label(sched.allow_multi, sched.max_choices)
        next_str = sched_def.schedule.next_run_at.strftime("%Y-%m-%d %H:%M")
        dur_str = (
            f"每次截止 {sched.end_clock}"
            if sched.end_clock
            else f"时长 {sched.duration_minutes} 分钟"
        )
        rem_str = (
            f"截止前 {sched.remind_before_minutes} 分钟提醒"
            if sched.remind_before_minutes > 0
            else "不提醒"
        )
        opts_lines = "\n".join(format_options_block(sched.options))
        return (
            True,
            f"⏰ 已创建定时投票 #{sched.id}（{mode}）\n"
            f"投票内容：{sched.title}\n"
            f"触发时间：{sched.schedule_label}（下次触发：{next_str}）\n\n"
            f"选项对应：\n{opts_lines}\n\n"
            f"投票设置：{dur_str} · {rem_str}",
        )

    async def _render_status_text(
        self, event: AstrMessageEvent, target_id: int | None = None
    ) -> str:
        group_id = str(event.get_group_id() or "").strip()
        now_dt = self._now_local()
        now_ts = now_dt.timestamp()

        if target_id is not None:
            poll = self.store.get_poll(target_id)
            if poll is None or poll.group_id != group_id:
                return f"未找到本群的投票 #{target_id}。"
        else:
            poll = self.store.get_open_poll(group_id)
            if poll is not None and poll.ends_at <= now_ts:
                await self._finalize_and_broadcast(poll, now_ts=now_ts, event=event)
                poll = self.store.get_poll(poll.id)
            if poll is None:
                poll = self.store.get_latest_poll(group_id)
            if poll is None:
                return "本群暂无投票记录。发送 /投票 查看发起方式。"

        members, _ = await self._fetch_group_members(
            poll.group_id,
            platform_id=poll.platform_id,
            bot_self_id=poll.bot_self_id,
            event=event,
        )
        name_map = self._build_name_map(members)
        ballots = [
            {
                "user_id": b.user_id,
                "display_name": b.display_name,
                "choices": b.choices,
            }
            for b in self.store.list_ballots(poll.id)
        ]
        return format_poll_result(
            poll_id=poll.id,
            title=poll.title,
            options=poll.options,
            allow_multi=poll.allow_multi,
            max_choices=poll.max_choices,
            ballots=ballots,
            name_map=name_map,
            tz=self.cfg.tz(),
            ends_at=poll.ends_at,
            is_final=(poll.status != "open"),
            now_dt=now_dt,
        )

    @filter.command("投票", alias={"vote"})
    async def vote_command(self, event: AstrMessageEvent, args: GreedyStr = ""):
        """Single entry command for group polling."""
        raw = str(args or "").strip()
        if not raw or raw in ("帮助", "help", "?", "？"):
            yield event.plain_result(DETAILED_USAGE).stop_event()
            return

        if not self.cfg.enabled:
            yield event.plain_result("群投票插件当前未启用。").stop_event()
            return

        if not self._is_group_event(event):
            yield event.plain_result("请在群聊中使用 /投票 指令。").stop_event()
            return

        parts = raw.split(None, 1)
        sub = parts[0].strip().lower()
        rest = parts[1].strip() if len(parts) > 1 else ""
        group_id = str(event.get_group_id() or "").strip()
        now_dt = self._now_local()
        now_ts = now_dt.timestamp()

        if sub in ("发起", "创建", "新建", "开始", "create", "start"):
            if not self._can_create(event):
                yield event.plain_result("当前仅管理员可发起群投票。").stop_event()
                return
            try:
                poll_def = parse_create_args(rest, now_dt, self.cfg)
            except ValueError as exc:
                yield event.plain_result(f"发起失败：{exc}").stop_event()
                return
            _, msg = await self._create_poll_from_def(event, poll_def)
            yield event.plain_result(msg).stop_event()
            return

        if sub in ("定时", "计划", "schedule"):
            if not self._can_create(event):
                yield event.plain_result("当前仅管理员可创建定时投票。").stop_event()
                return
            try:
                sched_def = parse_schedule_args(rest, now_dt, self.cfg)
            except ValueError as exc:
                yield event.plain_result(f"创建定时投票失败：{exc}").stop_event()
                return
            _, msg = self._create_schedule_from_def(event, sched_def)
            yield event.plain_result(msg).stop_event()
            return

        if sub in ("定时列表", "计划列表", "schedules"):
            scheds = self.store.list_schedules(group_id)
            if not scheds:
                yield event.plain_result("本群暂无定时投票计划。").stop_event()
                return
            blocks = ["本群定时投票计划："]
            for s in scheds:
                st = "启用" if s.enabled else "已暂停"
                mode = format_mode_label(s.allow_multi, s.max_choices)
                nxt = format_dt_short(s.next_run_at, self.cfg.tz(), now_dt)
                opts_block = "\n".join(format_options_block(s.options, indent="  "))
                blocks.append(
                    f"#{s.id} [{st}] {s.title}（{mode}）\n"
                    f"触发：{s.schedule_label}（下次 {nxt}）\n"
                    f"选项对应：\n{opts_block}"
                )
            yield event.plain_result("\n\n".join(blocks)).stop_event()
            return

        if sub in ("删定时", "删除定时", "取消定时", "unschedule"):
            norm_id = normalize_text(rest).lstrip("#")
            if not norm_id.isdigit():
                yield event.plain_result("请指定定时投票 ID，例如：/投票 删定时 1").stop_event()
                return
            sched = self.store.get_schedule(int(norm_id))
            if sched is None or sched.group_id != group_id:
                yield event.plain_result(f"未找到本群的定时投票 #{norm_id}。").stop_event()
                return
            if not self._can_manage(event, sched.creator_id):
                yield event.plain_result("仅创建人或管理员可删除该定时投票。").stop_event()
                return
            self.store.delete_schedule(sched.id)
            yield event.plain_result(f"已删除定时投票 #{sched.id}「{sched.title}」。").stop_event()
            return

        if sub in ("暂停定时", "恢复定时"):
            norm_id = normalize_text(rest).lstrip("#")
            if not norm_id.isdigit():
                yield event.plain_result(f"请指定定时投票 ID，例如：/投票 {sub} 1").stop_event()
                return
            sched = self.store.get_schedule(int(norm_id))
            if sched is None or sched.group_id != group_id:
                yield event.plain_result(f"未找到本群的定时投票 #{norm_id}。").stop_event()
                return
            if not self._can_manage(event, sched.creator_id):
                yield event.plain_result("仅创建人或管理员可管理该定时投票。").stop_event()
                return
            enable = sub == "恢复定时"
            new_next = None
            if enable and sched.next_run_at <= now_ts:
                if sched.schedule_kind == "cron" and sched.cron_expr:
                    new_next = next_cron_time(sched.cron_expr, now_dt).timestamp()
                else:
                    yield event.plain_result("一次性定时投票时间已过期，请重新创建。").stop_event()
                    return
            self.store.set_schedule_enabled(sched.id, enable, next_run_at=new_next)
            verb = "恢复" if enable else "暂停"
            yield event.plain_result(f"已{verb}定时投票 #{sched.id}「{sched.title}」。").stop_event()
            return

        if sub in ("结果", "状态", "查看", "status", "result"):
            target_id = None
            if rest:
                norm_id = normalize_text(rest).lstrip("#")
                if not norm_id.isdigit():
                    yield event.plain_result("投票编号应为数字，例如：/投票 结果 1").stop_event()
                    return
                target_id = int(norm_id)
            text = await self._render_status_text(event, target_id=target_id)
            yield event.plain_result(text).stop_event()
            return

        if sub in ("列表", "list"):
            polls = self.store.list_recent_polls(group_id, limit=8)
            if not polls:
                yield event.plain_result("本群暂无投票记录。").stop_event()
                return
            status_map = {"open": "进行中", "closed": "已截止", "cancelled": "已取消"}
            lines = ["本群最近投票："]
            for p in polls:
                cnt = len(self.store.get_voter_ids(p.id))
                end_s = format_dt_short(p.ends_at, self.cfg.tz(), now_dt)
                lines.append(
                    f"#{p.id} [{status_map.get(p.status, p.status)}] {p.title}（{cnt} 人参与，截止 {end_s}）"
                )
            yield event.plain_result("\n".join(lines)).stop_event()
            return

        if sub in ("结束", "截止", "封盘", "close", "end"):
            poll = self._resolve_open_poll_arg(group_id, rest)
            if poll is None:
                yield event.plain_result("本群当前没有进行中的投票。").stop_event()
                return
            if not self._can_manage(event, poll.creator_id):
                yield event.plain_result("仅发起人或管理员可提前结束该投票。").stop_event()
                return
            res_text = await self._finalize_and_broadcast(
                poll, now_ts=now_ts, event=event, broadcast=False
            )
            if res_text:
                yield event.plain_result(res_text).stop_event()
            else:
                yield event.plain_result("该投票已结束。").stop_event()
            return

        if sub in ("取消", "作废", "cancel"):
            poll = self._resolve_open_poll_arg(group_id, rest)
            if poll is None:
                yield event.plain_result("本群当前没有进行中的投票。").stop_event()
                return
            if not self._can_manage(event, poll.creator_id):
                yield event.plain_result("仅发起人或管理员可取消该投票。").stop_event()
                return
            self.store.cancel_poll(poll.id, now_ts)
            yield event.plain_result(f"已取消投票 #{poll.id}「{poll.title}」。").stop_event()
            return

        if sub in ("提醒", "催票", "remind"):
            poll = self._resolve_open_poll_arg(group_id, rest)
            if poll is None:
                yield event.plain_result("本群当前没有进行中的投票。").stop_event()
                return
            if not self._can_manage(event, poll.creator_id):
                yield event.plain_result("仅发起人或管理员可手动发起提醒。").stop_event()
                return
            if poll.ends_at <= now_ts:
                await self._finalize_and_broadcast(poll, now_ts=now_ts, event=event)
                event.stop_event()
                return
            sent, _, note = await self._send_unvoted_reminder(poll, event=event, manual=True)
            if not sent:
                yield event.plain_result(note).stop_event()
            else:
                event.stop_event()
            return

        # Shorthand: `/投票 标题 | 选项1 | 选项2` directly starts a poll!
        if "|" in raw or "｜" in raw or "\n" in raw:
            if not self._can_create(event):
                yield event.plain_result("当前仅管理员可发起群投票。").stop_event()
                return
            try:
                poll_def = parse_create_args(raw, now_dt, self.cfg)
            except ValueError as exc:
                yield event.plain_result(f"发起失败：{exc}").stop_event()
                return
            _, msg = await self._create_poll_from_def(event, poll_def)
            yield event.plain_result(msg).stop_event()
            return

        yield event.plain_result("未识别的投票子命令，请发送 /投票 查看用法。").stop_event()

    def _resolve_open_poll_arg(self, group_id: str, rest: str) -> PollRecord | None:
        if rest:
            norm_id = normalize_text(rest).lstrip("#")
            if norm_id.isdigit():
                poll = self.store.get_poll(int(norm_id))
                if poll is not None and poll.group_id == group_id and poll.status == "open":
                    return poll
                return None
        return self.store.get_open_poll(group_id)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=20)
    async def on_group_vote_message(self, event: AstrMessageEvent):
        """Capture bare 1/2/3 messages in group chat when an active poll is open."""
        if not self.cfg.enabled or not self._is_group_event(event):
            return

        sender_id = str(event.get_sender_id() or "").strip()
        self_id = str(event.get_self_id() or "").strip()
        if not sender_id or (self_id and sender_id == self_id):
            return
        if sender_id in self.cfg.ignored_user_ids:
            return

        # Never intercept explicit commands or wake-prefix invocations
        if event.get_extra("handlers_parsed_params", {}):
            return
        if event.get_extra("_consumed_wake_prefix", ""):
            return

        group_id = str(event.get_group_id() or "").strip()
        if not group_id:
            return

        poll = self.store.get_open_poll(group_id)
        if poll is None:
            return

        if not is_clean_vote_message(event):
            return

        raw_str = str(getattr(event, "message_str", "") or "").strip()
        parsed = parse_vote_message(
            raw_str,
            valid_keys=[opt.key for opt in poll.options],
            allow_multi=poll.allow_multi,
            max_choices=poll.max_choices,
        )
        if parsed.status == "ignore":
            return

        now_ts = self._now_local().timestamp()
        if now_ts < poll.starts_at:
            return
        if now_ts >= poll.ends_at:
            await self._finalize_and_broadcast(poll, now_ts=now_ts, event=event)
            event.stop_event()
            return

        if parsed.status == "error":
            yield event.plain_result(parsed.error).stop_event()
            return

        display_name = extract_sender_group_nickname(event)
        outcome = self.store.cast_vote(
            poll_id=poll.id,
            user_id=sender_id,
            display_name=display_name,
            choices=parsed.choices,
            now_ts=now_ts,
        )
        if not outcome.accepted:
            if outcome.reason == "expired":
                await self._finalize_and_broadcast(poll, now_ts=now_ts, event=event)
                event.stop_event()
            return

        ack = format_vote_ack(
            display_name,
            outcome.current_choices,
            poll.options,
            changed=outcome.changed,
            unchanged=outcome.unchanged,
        )
        yield event.plain_result(ack).stop_event()

    @filter.on_decorating_result()
    async def append_help_menu(self, event: AstrMessageEvent):
        """Append ONLY one minimal entry to built-in /help."""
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

    @filter.llm_tool(name="group_vote_create")
    async def tool_create_poll(
        self,
        event: AstrMessageEvent,
        title: str,
        options: list[str],
        allow_multi: bool = False,
        max_choices: int = 0,
        duration_minutes: int = 0,
        deadline: str = "",
        remind_before_minutes: int = -1,
    ) -> str:
        """在当前群聊立即发起一个群投票（群友直接发送对应数字投票，QQ号去重、按群昵称统计，截止前自动提醒未投票人，截止后自动出结果）。

        Args:
            title(string): 投票标题
            options(array[string]): 投票选项列表，至少 2 项。支持自定义跳号数字编号（如 ["1: 派！", "2: 不派", "3: 待定", "6: 仅周六", "7: 仅周日"]）；未写编号的项按顺序自动分配编号。
            allow_multi(boolean): 是否允许每人多选（默认 false 单选）
            max_choices(number): 多选时最多可选几项，0 表示不限
            duration_minutes(number): 投票时长（分钟），0 表示使用默认值或 deadline
            deadline(string): 可选截止时间，如 "18:00"、"明天 10:00"、"2026-12-22 18:00"
            remind_before_minutes(number): 截止前多少分钟 @ 未投票成员；-1 用默认(60)，0 关闭提醒
        """
        if not self.cfg.enabled or not self.cfg.enable_llm_tools:
            return "群投票工具当前未启用。"
        if not self._is_group_event(event):
            return "只能在群聊中发起群投票。"
        if not self._can_create(event):
            return "当前仅管理员可发起群投票。"

        now_dt = self._now_local()
        try:
            parsed_opts = parse_option_entries([str(o) for o in (options or [])])
        except ValueError as exc:
            return f"发起失败：{exc}"

        ends_at = None
        end_clock = None
        dur = self.cfg.default_duration_minutes
        try:
            if deadline and deadline.strip():
                ends_at, end_clock = parse_deadline_datetime(deadline.strip(), now_dt)
                if ends_at <= now_dt:
                    return "发起失败：截止时间必须晚于当前时间。"
                dur = max(1, int(round((ends_at - now_dt).total_seconds() / 60.0)))
            elif duration_minutes and int(duration_minutes) > 0:
                dur = int(duration_minutes)
                ends_at = now_dt + timedelta(minutes=dur)
            else:
                ends_at = now_dt + timedelta(minutes=dur)
        except ValueError as exc:
            return f"发起失败：{exc}"

        rem_mins = (
            self.cfg.default_remind_before_minutes
            if remind_before_minutes is None or int(remind_before_minutes) < 0
            else int(remind_before_minutes)
        )
        mc = (
            (int(max_choices) if int(max_choices) >= 2 else None)
            if allow_multi
            else 1
        )
        if allow_multi and mc is not None and mc > len(parsed_opts):
            mc = len(parsed_opts)

        poll_def = PollDefinition(
            title=str(title).strip(),
            options=parsed_opts,
            allow_multi=bool(allow_multi),
            max_choices=mc,
            duration_minutes=dur,
            ends_at=ends_at,
            end_clock=end_clock,
            remind_before_minutes=rem_mins,
        )
        ok, msg = await self._create_poll_from_def(event, poll_def)
        if not ok:
            return msg
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if umo and await self._send_text(umo, msg):
            return (
                "投票已创建，且完整格式的投票公告（已列出投票内容与数字选项对应关系）已直接发送到本群。"
                "请只做一句极简确认（或提醒群友按上方公告序号投票），不要省略、改写或重复刷屏选项。"
            )
        return (
            "投票已创建。请务必原样完整展示以下投票公告（保留投票内容与所有数字选项的对应关系和换行格式）：\n"
            + msg
        )

    @filter.llm_tool(name="group_vote_schedule")
    async def tool_schedule_poll(
        self,
        event: AstrMessageEvent,
        schedule_rule: str,
        title: str,
        options: list[str],
        allow_multi: bool = False,
        max_choices: int = 0,
        duration_minutes: int = 0,
        end_clock: str = "",
        remind_before_minutes: int = -1,
    ) -> str:
        """在当前群聊创建一个定时群投票计划（一次性或周期循环）。

        Args:
            schedule_rule(string): 触发时间规则，如 "每天 11:00"、"工作日 09:30"、"每周五 17:00"、"明天 09:00" 或 5 段 Cron
            title(string): 投票标题
            options(array[string]): 投票选项列表，至少 2 项。支持自定义跳号数字编号（如 ["1: 派！", "2: 不派", "3: 待定", "6: 仅周六", "7: 仅周日"]）；未写编号的项按顺序自动分配编号。
            allow_multi(boolean): 是否允许每人多选（默认 false 单选）
            max_choices(number): 多选时最多可选几项，0 表示不限
            duration_minutes(number): 每次投票持续分钟数，0 表示默认或按 end_clock 计算
            end_clock(string): 可选每日截止时刻如 "18:00"
            remind_before_minutes(number): 截止前多少分钟 @ 未投票成员；-1 用默认(60)，0 关闭提醒
        """
        if not self.cfg.enabled or not self.cfg.enable_llm_tools:
            return "群投票工具当前未启用。"
        if not self._is_group_event(event):
            return "只能在群聊中创建定时群投票。"
        if not self._can_create(event):
            return "当前仅管理员可创建定时群投票。"

        now_dt = self._now_local()
        try:
            parsed_opts = parse_option_entries([str(o) for o in (options or [])])
        except ValueError as exc:
            return f"创建失败：{exc}"

        try:
            sched = parse_schedule_spec(schedule_rule, now_dt)
        except ValueError as exc:
            return f"创建失败：{exc}"

        resolved_clock = None
        dur = self.cfg.default_duration_minutes
        try:
            if end_clock and end_clock.strip():
                end_dt, resolved_clock = parse_deadline_datetime(
                    end_clock.strip(), sched.next_run_at
                )
                dur = max(
                    1, int(round((end_dt - sched.next_run_at).total_seconds() / 60.0))
                )
            elif duration_minutes and int(duration_minutes) > 0:
                dur = int(duration_minutes)
        except ValueError as exc:
            return f"创建失败：{exc}"

        rem_mins = (
            self.cfg.default_remind_before_minutes
            if remind_before_minutes is None or int(remind_before_minutes) < 0
            else int(remind_before_minutes)
        )
        mc = (
            (int(max_choices) if int(max_choices) >= 2 else None)
            if allow_multi
            else 1
        )
        if allow_multi and mc is not None and mc > len(parsed_opts):
            mc = len(parsed_opts)

        sched_def = ScheduleDefinition(
            schedule=sched,
            poll=PollDefinition(
                title=str(title).strip(),
                options=parsed_opts,
                allow_multi=bool(allow_multi),
                max_choices=mc,
                duration_minutes=dur,
                ends_at=None,
                end_clock=resolved_clock,
                remind_before_minutes=rem_mins,
            ),
        )
        ok, msg = self._create_schedule_from_def(event, sched_def)
        if not ok:
            return msg
        umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
        if umo and await self._send_text(umo, msg):
            return (
                "定时投票计划已创建，且完整格式的计划详情（含投票内容与数字选项对应关系）已直接发送到本群。"
                "请只做一句简短确认即可，无需重复列举。"
            )
        return (
            "定时投票计划已创建。请务必原样完整展示以下计划详情（保留投票内容与所有数字选项对应关系和换行格式）：\n"
            + msg
        )

    @filter.llm_tool(name="group_vote_manage")
    async def tool_manage_poll(
        self,
        event: AstrMessageEvent,
        action: str,
        target_id: int = 0,
    ) -> str:
        """查看或管理当前群聊的投票与定时投票计划。

        Args:
            action(string): 操作类型，可选 status(看结果)、list(历史列表)、close(提前结束并统计)、cancel(取消投票)、remind(立刻@未投票人)、list_schedules(看定时列表)、delete_schedule(删除定时)
            target_id(number): 目标投票或定时计划的编号（可选，0 表示当前进行中的投票）
        """
        if not self.cfg.enabled or not self.cfg.enable_llm_tools:
            return "群投票工具当前未启用。"
        if not self._is_group_event(event):
            return "只能在群聊中管理群投票。"

        group_id = str(event.get_group_id() or "").strip()
        act = str(action or "").strip().lower()
        now_dt = self._now_local()
        now_ts = now_dt.timestamp()
        tid = int(target_id) if target_id and int(target_id) > 0 else None

        if act in ("status", "result"):
            return await self._render_status_text(event, target_id=tid)

        if act == "list":
            polls = self.store.list_recent_polls(group_id, limit=8)
            if not polls:
                return "本群暂无投票记录。"
            status_map = {"open": "进行中", "closed": "已截止", "cancelled": "已取消"}
            return "\n".join(
                f"#{p.id} [{status_map.get(p.status, p.status)}] {p.title}（{len(self.store.get_voter_ids(p.id))}人）"
                for p in polls
            )

        if act == "list_schedules":
            scheds = self.store.list_schedules(group_id)
            if not scheds:
                return "本群暂无定时投票计划。"
            blocks = ["本群定时投票计划："]
            for s in scheds:
                st = "启用" if s.enabled else "暂停"
                mode = format_mode_label(s.allow_multi, s.max_choices)
                nxt = format_dt_short(s.next_run_at, self.cfg.tz(), now_dt)
                opts_block = "\n".join(format_options_block(s.options, indent="  "))
                blocks.append(
                    f"#{s.id} [{st}] {s.title}（{mode}）\n"
                    f"触发：{s.schedule_label}（下次 {nxt}）\n"
                    f"选项对应：\n{opts_block}"
                )
            return "\n\n".join(blocks)

        if act == "delete_schedule":
            if tid is None:
                return "请提供要删除的定时投票 ID。"
            sched = self.store.get_schedule(tid)
            if sched is None or sched.group_id != group_id:
                return f"未找到本群的定时投票 #{tid}。"
            if not self._can_manage(event, sched.creator_id):
                return "仅创建人或管理员可删除该定时投票。"
            self.store.delete_schedule(sched.id)
            return f"已删除定时投票 #{sched.id}「{sched.title}」。"

        poll = (
            self.store.get_poll(tid)
            if tid is not None
            else self.store.get_open_poll(group_id)
        )
        if poll is None or poll.group_id != group_id or poll.status != "open":
            return "本群当前没有进行中的投票。"
        if not self._can_manage(event, poll.creator_id):
            return "仅发起人或管理员可执行该操作。"

        if act == "close":
            res = await self._finalize_and_broadcast(
                poll, now_ts=now_ts, event=event, broadcast=True
            )
            return (
                "投票已提前结束，官方统计结果已直接发送到本群，请简短确认即可，勿重复播报。"
                if res
                else "投票已结束。"
            )
        if act == "cancel":
            self.store.cancel_poll(poll.id, now_ts)
            return f"已取消投票 #{poll.id}「{poll.title}」。"
        if act == "remind":
            sent, _, note = await self._send_unvoted_reminder(
                poll, event=event, manual=True
            )
            return f"{note}（提醒消息已发出，无需重复 @）" if sent else note
        return f"不支持的操作：{action}"
