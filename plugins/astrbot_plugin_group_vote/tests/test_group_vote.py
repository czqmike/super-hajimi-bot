from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from vote_logic import (
    CronSpec,
    PollOption,
    VoteConfig,
    compute_end_from_clock,
    compute_remind_at,
    deserialize_options,
    format_poll_announcement,
    format_poll_result,
    format_vote_ack,
    next_cron_time,
    parse_create_args,
    parse_duration_minutes,
    parse_option_entries,
    parse_schedule_args,
    parse_schedule_spec,
    parse_vote_message,
    resolve_tz,
    sanitize_display_name,
)
from store import GroupVoteStore


TZ = resolve_tz("Asia/Shanghai")


class TestParserAndCron(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = VoteConfig()
        # Monday 2026-12-21 10:00 CST
        self.now = datetime(2026, 12, 21, 10, 0, tzinfo=TZ)

    def test_duration_parsing(self) -> None:
        self.assertEqual(parse_duration_minutes("90分钟"), 90)
        self.assertEqual(parse_duration_minutes("2小时"), 120)
        self.assertEqual(parse_duration_minutes("1小时30分"), 90)
        self.assertEqual(parse_duration_minutes("1.5h"), 90)
        self.assertEqual(parse_duration_minutes("1天"), 1440)
        self.assertIsNone(parse_duration_minutes("今天吃火锅"))

    def test_cron_next_after(self) -> None:
        # Daily 11:00 -> same day 11:00
        nxt = next_cron_time("0 11 * * *", self.now)
        self.assertEqual(nxt, datetime(2026, 12, 21, 11, 0, tzinfo=TZ))
        # Daily 09:00 -> next day 09:00
        nxt2 = next_cron_time("0 9 * * *", self.now)
        self.assertEqual(nxt2, datetime(2026, 12, 22, 9, 0, tzinfo=TZ))
        # Friday 17:00 from Monday 12-21 -> Friday 12-25 17:00
        nxt3 = next_cron_time("0 17 * * 5", self.now)
        self.assertEqual(nxt3, datetime(2026, 12, 25, 17, 0, tzinfo=TZ))
        # Weekend 10:00 from Monday 12-21 -> Saturday 12-26 10:00
        nxt4 = next_cron_time("0 10 * * 6,0", self.now)
        self.assertEqual(nxt4, datetime(2026, 12, 26, 10, 0, tzinfo=TZ))

    def test_schedule_spec_chinese_and_once(self) -> None:
        s1 = parse_schedule_spec("每天 11:30", self.now)
        self.assertEqual(s1.schedule_kind, "cron")
        self.assertEqual(s1.cron_expr, "30 11 * * *")
        self.assertEqual(s1.next_run_at, datetime(2026, 12, 21, 11, 30, tzinfo=TZ))

        s2 = parse_schedule_spec("每周一三五 09:30", self.now)
        self.assertEqual(s2.schedule_kind, "cron")
        self.assertEqual(s2.cron_expr, "30 9 * * 1,3,5")
        # Monday 09:30 already passed at 10:00 -> Wednesday 12-23 09:30
        self.assertEqual(s2.next_run_at, datetime(2026, 12, 23, 9, 30, tzinfo=TZ))

        s3 = parse_schedule_spec("明天 09:00", self.now)
        self.assertEqual(s3.schedule_kind, "once")
        self.assertIsNone(s3.cron_expr)
        self.assertEqual(s3.next_run_at, datetime(2026, 12, 22, 9, 0, tzinfo=TZ))

    def test_parse_create_args_single_and_multi(self) -> None:
        d1 = parse_create_args("今晚吃啥 | 火锅 | 烤肉 | 轻食", self.now, self.cfg)
        self.assertEqual(d1.title, "今晚吃啥")
        self.assertEqual(
            d1.options,
            (PollOption(1, "火锅"), PollOption(2, "烤肉"), PollOption(3, "轻食")),
        )
        self.assertFalse(d1.allow_multi)
        self.assertEqual(d1.duration_minutes, 120)
        self.assertEqual(d1.remind_before_minutes, 60)

        d2 = parse_create_args(
            "周末活动 | 1. 桌游 | 2. 密室 | 3. 剧本杀 | 多选2 | 截止 18:00 | 提醒 30分钟",
            self.now,
            self.cfg,
        )
        self.assertTrue(d2.allow_multi)
        self.assertEqual(d2.max_choices, 2)
        self.assertEqual(
            d2.options,
            (PollOption(1, "桌游"), PollOption(2, "密室"), PollOption(3, "剧本杀")),
        )
        self.assertEqual(d2.ends_at, datetime(2026, 12, 21, 18, 0, tzinfo=TZ))
        self.assertEqual(d2.remind_before_minutes, 30)

        # Custom non-contiguous option numbers (skipping 4 and 5!)
        d_custom = parse_create_args(
            "派？ | 派！ | 不派 | 待定 | 6 - 仅周六 | 7: 仅周日",
            self.now,
            self.cfg,
        )
        self.assertEqual(
            d_custom.options,
            (
                PollOption(1, "派！"),
                PollOption(2, "不派"),
                PollOption(3, "待定"),
                PollOption(6, "仅周六"),
                PollOption(7, "仅周日"),
            ),
        )

        # Do NOT misparse decimals or ranges like "3.5公里" or "1-2人" as custom keys
        opts_edge = parse_option_entries(["3.5公里", "1-2人", "0: 弃权"])
        self.assertEqual(
            opts_edge,
            (PollOption(1, "3.5公里"), PollOption(2, "1-2人"), PollOption(0, "弃权")),
        )

        # Duplicate explicit key must raise ValueError
        with self.assertRaises(ValueError):
            parse_option_entries(["6: 周六", "6 - 仅周六"])

        # Legacy string list deserialization remains backward-compatible
        self.assertEqual(
            deserialize_options(["派！", "不派"]),
            (PollOption(1, "派！"), PollOption(2, "不派")),
        )

        # Multiline + 不提醒
        d3 = parse_create_args(
            "周会时间\n上午\n下午\n多选\n不提醒", self.now, self.cfg
        )
        self.assertTrue(d3.allow_multi)
        self.assertIsNone(d3.max_choices)
        self.assertEqual(d3.remind_before_minutes, 0)

    def test_parse_schedule_args_with_end_clock(self) -> None:
        sd = parse_schedule_args(
            "工作日 11:00 | 午饭吃啥 | 盖饭 | 面条 | 轻食 | 截止 12:30",
            self.now,
            self.cfg,
        )
        self.assertEqual(sd.schedule.cron_expr, "0 11 * * 1-5")
        self.assertEqual(sd.poll.end_clock, "12:30")
        self.assertEqual(sd.poll.duration_minutes, 90)
        self.assertEqual(
            compute_end_from_clock(sd.schedule.next_run_at, "12:30"),
            datetime(2026, 12, 21, 12, 30, tzinfo=TZ),
        )

    def test_parse_vote_message_single_and_multi(self) -> None:
        # Single choice valid
        r1 = parse_vote_message("2", 3, allow_multi=False)
        self.assertEqual(r1.status, "ok")
        self.assertEqual(r1.choices, (2,))

        # Fullwidth digit
        r_fw = parse_vote_message("３", 3, allow_multi=False)
        self.assertEqual(r_fw.status, "ok")
        self.assertEqual(r_fw.choices, (3,))

        # Single choice given multi digits -> friendly error
        r_err = parse_vote_message("1 2", 3, allow_multi=False)
        self.assertEqual(r_err.status, "error")

        # Out-of-range / chat text -> ignored
        for ignored in ("0", "4", "666", "01", "今天3点", "1号不错", "/投票 结果"):
            self.assertEqual(
                parse_vote_message(ignored, 3, allow_multi=False).status,
                "ignore",
                msg=f"should ignore: {ignored}",
            )

        # Multi choice valid & deduped
        rm = parse_vote_message("1、3 1", 3, allow_multi=True, max_choices=2)
        self.assertEqual(rm.status, "ok")
        self.assertEqual(rm.choices, (1, 3))

        # Multi choice exceeds max_choices
        rm_err = parse_vote_message("1 2 3", 3, allow_multi=True, max_choices=2)
        self.assertEqual(rm_err.status, "error")

        # Multi choice with out-of-range token -> ignored
        self.assertEqual(
            parse_vote_message("1 99", 3, allow_multi=True).status, "ignore"
        )

        # Non-contiguous custom keys [1, 2, 3, 6, 7]: 6/7 valid, 4/5 ignored!
        keys = [1, 2, 3, 6, 7]
        r6 = parse_vote_message("6", keys, allow_multi=False)
        self.assertEqual(r6.status, "ok")
        self.assertEqual(r6.choices, (6,))
        self.assertEqual(parse_vote_message("4", keys, allow_multi=False).status, "ignore")
        self.assertEqual(parse_vote_message("5", keys, allow_multi=False).status, "ignore")
        r67 = parse_vote_message("6 7", keys, allow_multi=True)
        self.assertEqual(r67.status, "ok")
        self.assertEqual(r67.choices, (6, 7))
        self.assertEqual(parse_vote_message("6 4", keys, allow_multi=True).status, "ignore")

    def test_remind_at_computation(self) -> None:
        s = self.now.timestamp()
        # 2h duration, remind 60m before -> s + 3600
        self.assertEqual(compute_remind_at(s, s + 7200, 60), s + 3600)
        # 45m duration, remind 60m before -> None (no immediate spam)
        self.assertIsNone(compute_remind_at(s, s + 2700, 60))
        # disabled
        self.assertIsNone(compute_remind_at(s, s + 7200, 0))

    def test_display_name_and_result_privacy(self) -> None:
        self.assertEqual(sanitize_display_name("群名片A", "QQ昵称A"), "群名片A")
        self.assertEqual(sanitize_display_name("", "QQ昵称A"), "QQ昵称A")
        self.assertEqual(sanitize_display_name("", ""), "群成员")

        ack1 = format_vote_ack("群名片A", (1,), ("火锅", "烤肉"), changed=False, unchanged=False)
        self.assertEqual(ack1, "群名片A 已投：1. 火锅")
        ack2 = format_vote_ack("群名片A", (2,), ("火锅", "烤肉"), changed=True, unchanged=False)
        self.assertEqual(ack2, "群名片A 已改投：2. 烤肉")

        res = format_poll_result(
            poll_id=1,
            title="今晚吃啥",
            options=("火锅", "烤肉"),
            allow_multi=False,
            max_choices=1,
            ballots=[
                {"user_id": "10001", "display_name": "旧名片", "choices": (1,)},
                {"user_id": "10002", "display_name": "小红", "choices": (1,)},
            ],
            name_map={"10001": "新群名片"},
            tz=TZ,
            ends_at=(self.now + timedelta(hours=2)).timestamp(),
            is_final=True,
            now_dt=self.now,
        )
        self.assertIn("新群名片、小红", res)
        self.assertNotIn("10001", res)
        self.assertNotIn("10002", res)
        self.assertIn("最高票：1. 火锅（2 票）", res)

    def test_announcement_mentions_reminder(self) -> None:
        s = self.now.timestamp()
        text = format_poll_announcement(
            poll_id=1,
            title="团建",
            options=("火锅", "桌游", "密室"),
            allow_multi=False,
            max_choices=1,
            ends_at=s + 7200,
            remind_at=s + 3600,
            remind_before_minutes=60,
            tz=TZ,
            now_dt=self.now,
            is_scheduled=True,
        )
        self.assertIn("🗳️ 定时群投票 #1（单选）", text)
        self.assertIn("投票内容：团建", text)
        self.assertIn("选项对应：\n1. 火锅\n2. 桌游\n3. 密室", text)
        self.assertIn("1 / 2 / 3", text)
        self.assertIn("截止前 1 小时将 @ 未投票成员", text)


class TestGroupVoteStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "votes.db"
        self.store = GroupVoteStore(self.db_path)
        self.base_ts = datetime(2026, 12, 21, 10, 0, tzinfo=TZ).timestamp()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_single_vote_dedup_change_and_time_window(self) -> None:
        poll = self.store.create_poll(
            group_id="g_demo_1",
            umo="qq-napcat:GroupMessage:g_demo_1",
            platform_id="qq-napcat",
            bot_self_id="90001",
            creator_id="10001",
            creator_name="小明",
            title="午饭",
            options=("盖饭", "面条", "轻食"),
            allow_multi=False,
            max_choices=1,
            starts_at=self.base_ts,
            ends_at=self.base_ts + 7200,
            remind_before_minutes=60,
            remind_at=self.base_ts + 3600,
        )
        # Cannot open a second concurrent poll in same group
        with self.assertRaises(RuntimeError):
            self.store.create_poll(
                group_id="g_demo_1",
                umo="qq-napcat:GroupMessage:g_demo_1",
                platform_id="qq-napcat",
                bot_self_id="90001",
                creator_id="10001",
                creator_name="小明",
                title="冲突投票",
                options=("A", "B"),
                allow_multi=False,
                max_choices=1,
                starts_at=self.base_ts + 10,
                ends_at=self.base_ts + 7200,
                remind_before_minutes=60,
                remind_at=None,
            )

        # Before start -> rejected
        early = self.store.cast_vote(
            poll_id=poll.id,
            user_id="10001",
            display_name="小明",
            choices=(1,),
            now_ts=self.base_ts - 1,
        )
        self.assertFalse(early.accepted)
        self.assertEqual(early.reason, "not_started")

        # Valid first vote
        v1 = self.store.cast_vote(
            poll_id=poll.id,
            user_id="10001",
            display_name="小明",
            choices=(1,),
            now_ts=self.base_ts + 60,
        )
        self.assertTrue(v1.accepted)
        self.assertFalse(v1.changed)
        self.assertFalse(v1.unchanged)

        # Same vote again -> unchanged, still 1 ballot
        v2 = self.store.cast_vote(
            poll_id=poll.id,
            user_id="10001",
            display_name="小明",
            choices=(1,),
            now_ts=self.base_ts + 120,
        )
        self.assertTrue(v2.accepted)
        self.assertTrue(v2.unchanged)
        self.assertEqual(len(self.store.list_ballots(poll.id)), 1)

        # Change vote within time window -> updated, still 1 ballot per QQ
        v3 = self.store.cast_vote(
            poll_id=poll.id,
            user_id="10001",
            display_name="小明(新群名片)",
            choices=(2,),
            now_ts=self.base_ts + 180,
        )
        self.assertTrue(v3.accepted)
        self.assertTrue(v3.changed)
        ballots = self.store.list_ballots(poll.id)
        self.assertEqual(len(ballots), 1)
        self.assertEqual(ballots[0].choices, (2,))
        self.assertEqual(ballots[0].display_name, "小明(新群名片)")

        # After deadline -> rejected
        late = self.store.cast_vote(
            poll_id=poll.id,
            user_id="10002",
            display_name="小红",
            choices=(3,),
            now_ts=self.base_ts + 7200,
        )
        self.assertFalse(late.accepted)
        self.assertEqual(late.reason, "expired")

    def test_reminder_and_closure_atomic_once(self) -> None:
        poll = self.store.create_poll(
            group_id="g_demo_2",
            umo="qq-napcat:GroupMessage:g_demo_2",
            platform_id="qq-napcat",
            bot_self_id="90001",
            creator_id="10001",
            creator_name="小明",
            title="晚饭",
            options=("A", "B"),
            allow_multi=True,
            max_choices=2,
            starts_at=self.base_ts,
            ends_at=self.base_ts + 7200,
            remind_before_minutes=60,
            remind_at=self.base_ts + 3600,
        )
        self.assertEqual(self.store.list_due_reminders(self.base_ts + 3599), [])
        due_r = self.store.list_due_reminders(self.base_ts + 3600)
        self.assertEqual([p.id for p in due_r], [poll.id])
        self.assertTrue(self.store.mark_reminded(poll.id, self.base_ts + 3600))
        self.assertFalse(self.store.mark_reminded(poll.id, self.base_ts + 3601))
        self.assertEqual(self.store.list_due_reminders(self.base_ts + 4000), [])

        # Closure
        self.assertEqual(self.store.list_due_closures(self.base_ts + 7199), [])
        due_c = self.store.list_due_closures(self.base_ts + 7200)
        self.assertEqual([p.id for p in due_c], [poll.id])
        self.assertTrue(self.store.close_poll(poll.id, self.base_ts + 7200))
        self.assertFalse(self.store.close_poll(poll.id, self.base_ts + 7201))
        self.assertIsNone(self.store.get_open_poll("g_demo_2"))

    def test_schedule_crud_and_advance(self) -> None:
        sched = self.store.create_schedule(
            group_id="g_demo_3",
            umo="qq-napcat:GroupMessage:g_demo_3",
            platform_id="qq-napcat",
            bot_self_id="90001",
            creator_id="10001",
            creator_name="小明",
            title="每日投票",
            options=("A", "B"),
            allow_multi=False,
            max_choices=1,
            duration_minutes=120,
            end_clock="13:00",
            remind_before_minutes=60,
            schedule_kind="cron",
            cron_expr="0 11 * * *",
            schedule_label="每天 11:00",
            next_run_at=self.base_ts + 3600,
            created_at=self.base_ts,
        )
        self.assertEqual(len(self.store.list_due_schedules(self.base_ts + 3599)), 0)
        self.assertEqual(len(self.store.list_due_schedules(self.base_ts + 3600)), 1)
        ok = self.store.advance_schedule(
            sched.id,
            expected_next_run_at=sched.next_run_at,
            last_run_at=self.base_ts + 3600,
            new_next_run_at=self.base_ts + 3600 + 86400,
            enabled=True,
        )
        self.assertTrue(ok)
        # Re-advancing with stale expected_next_run_at fails atomically
        self.assertFalse(
            self.store.advance_schedule(
                sched.id,
                expected_next_run_at=sched.next_run_at,
                last_run_at=self.base_ts + 3601,
                new_next_run_at=self.base_ts + 3600 + 86400,
                enabled=True,
            )
        )
        self.assertTrue(self.store.delete_schedule(sched.id))
        self.assertEqual(self.store.list_schedules("g_demo_3"), [])


if __name__ == "__main__":
    unittest.main()
