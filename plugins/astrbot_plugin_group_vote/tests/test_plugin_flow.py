from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import importlib
from pathlib import Path
import sys
import tempfile
import types
import unittest


def _install_astrbot_stubs(temp_data_dir: str) -> None:
    """Install lightweight AstrBot module stubs for offline plugin flow tests."""
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    comp_mod = types.ModuleType("astrbot.api.message_components")
    star_mod = types.ModuleType("astrbot.api.star")
    core_mod = types.ModuleType("astrbot.core")
    core_star_mod = types.ModuleType("astrbot.core.star")
    core_filter_mod = types.ModuleType("astrbot.core.star.filter")
    core_cmd_mod = types.ModuleType("astrbot.core.star.filter.command")
    core_utils_mod = types.ModuleType("astrbot.core.utils")
    core_path_mod = types.ModuleType("astrbot.core.utils.astrbot_path")

    class _Logger:
        def info(self, *a, **kw): pass
        def warning(self, *a, **kw): pass
        def debug(self, *a, **kw): pass
        def error(self, *a, **kw): pass

    class Plain:
        def __init__(self, text: str = ""):
            self.text = text

    class At:
        def __init__(self, qq: str | int = "", name: str = ""):
            self.qq = str(qq)
            self.name = name

    class Reply:
        def __init__(self, sender_id: str = ""):
            self.sender_id = str(sender_id)

    class Image:
        pass

    class MessageChain:
        def __init__(self, chain=None):
            self.chain = list(chain or [])

    class _EventResult:
        def __init__(self, text: str = ""):
            self.chain = [Plain(text=text)] if text else []
            self.stopped = False

        def stop_event(self):
            self.stopped = True
            return self

    class AstrMessageEvent:
        pass

    class _Filter:
        class EventMessageType:
            GROUP_MESSAGE = "group"

        @staticmethod
        def command(*a, **kw):
            return lambda fn: fn

        @staticmethod
        def event_message_type(*a, **kw):
            return lambda fn: fn

        @staticmethod
        def on_decorating_result(*a, **kw):
            return lambda fn: fn

        @staticmethod
        def llm_tool(*a, **kw):
            return lambda fn: fn

    class Context:
        pass

    class Star:
        def __init__(self, context):
            self.context = context

    api_mod.AstrBotConfig = dict
    api_mod.logger = _Logger()
    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.MessageChain = MessageChain
    event_mod.filter = _Filter
    comp_mod.Plain = Plain
    comp_mod.At = At
    comp_mod.Reply = Reply
    comp_mod.Image = Image
    star_mod.Context = Context
    star_mod.Star = Star
    core_cmd_mod.GreedyStr = str
    core_path_mod.get_astrbot_data_path = lambda: temp_data_dir

    for name, mod in (
        ("astrbot", astrbot_mod),
        ("astrbot.api", api_mod),
        ("astrbot.api.event", event_mod),
        ("astrbot.api.message_components", comp_mod),
        ("astrbot.api.star", star_mod),
        ("astrbot.core", core_mod),
        ("astrbot.core.star", core_star_mod),
        ("astrbot.core.star.filter", core_filter_mod),
        ("astrbot.core.star.filter.command", core_cmd_mod),
        ("astrbot.core.utils", core_utils_mod),
        ("astrbot.core.utils.astrbot_path", core_path_mod),
    ):
        sys.modules[name] = mod


class _FakeBot:
    def __init__(self, members):
        self.members = members
        self.calls = []

    async def call_action(self, action, **kwargs):
        self.calls.append((action, kwargs))
        if action == "get_group_member_list":
            return self.members
        if action == "get_login_info":
            return {"user_id": 90001}
        return None


class _FakePlatform:
    def __init__(self, bot):
        self._bot = bot

    def meta(self):
        return types.SimpleNamespace(name="aiocqhttp", id="qq-napcat")

    def get_client(self):
        return self._bot


class _FakeContext:
    def __init__(self, bot):
        self.sent = []
        self.platform_manager = types.SimpleNamespace(
            platform_insts=[_FakePlatform(bot)]
        )

    async def send_message(self, umo, chain):
        self.sent.append((umo, chain))
        return True


class _FakeEvent:
    def __init__(
        self,
        *,
        group_id="g_demo_1",
        sender_id="10001",
        card="群名片一",
        nickname="昵称一",
        text="",
        is_admin=False,
        bot=None,
        messages=None,
        extras=None,
        result=None,
    ):
        from astrbot.api.message_components import Plain

        self._group_id = group_id
        self._sender_id = sender_id
        self._self_id = "90001"
        self._is_admin = is_admin
        self.bot = bot
        self.unified_msg_origin = f"qq-napcat:GroupMessage:{group_id}"
        self.message_str = text
        self._messages = (
            list(messages) if messages is not None else ([Plain(text=text)] if text else [])
        )
        self._extras = dict(extras or {})
        self._result = result
        self.stopped = False
        self.message_obj = types.SimpleNamespace(
            raw_message={"sender": {"card": card, "nickname": nickname}}
        )

    def is_private_chat(self):
        return not bool(self._group_id)

    def get_group_id(self):
        return self._group_id

    def get_platform_id(self):
        return "qq-napcat"

    def get_sender_id(self):
        return self._sender_id

    def get_sender_name(self):
        sender = self.message_obj.raw_message["sender"]
        return sender.get("card") or sender.get("nickname") or ""

    def get_self_id(self):
        return self._self_id

    def is_admin(self):
        return self._is_admin

    def get_messages(self):
        return self._messages

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def get_result(self):
        return self._result

    def plain_result(self, text: str):
        from astrbot.api.message_components import Plain

        ev = self

        class _Res:
            def __init__(self, t):
                self.chain = [Plain(text=t)]
                self.text = t

            def stop_event(self):
                ev.stopped = True
                return self

        return _Res(text)

    def stop_event(self):
        self.stopped = True


async def _collect_gen(agen):
    out = []
    async for item in agen:
        out.append(item)
    return out


class TestPluginFlow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self._saved_modules = {
            k: v
            for k, v in sys.modules.items()
            if k == "astrbot" or k.startswith("astrbot.") or k.startswith("astrbot_plugin_group_vote")
        }
        _install_astrbot_stubs(self.tmpdir.name)
        plugin_parent = str(Path(__file__).resolve().parents[2])
        if plugin_parent not in sys.path:
            sys.path.insert(0, plugin_parent)
        for mod_name in list(sys.modules):
            if mod_name.startswith("astrbot_plugin_group_vote"):
                sys.modules.pop(mod_name, None)
        self.main_mod = importlib.import_module("astrbot_plugin_group_vote.main")

        self.members = [
            {"user_id": 90001, "card": "哈基米", "nickname": "哈基米"},
            {"user_id": 10001, "card": "阿明", "nickname": "Ming"},
            {"user_id": 10002, "card": "", "nickname": "小红"},
            {"user_id": 10003, "card": "老张", "nickname": "Zhang"},
            {"user_id": 88888, "card": "其他机器人", "nickname": "Bot2"},
        ]
        self.bot = _FakeBot(self.members)
        self.ctx = _FakeContext(self.bot)

    def tearDown(self) -> None:
        for mod_name in list(sys.modules):
            if (
                mod_name == "astrbot"
                or mod_name.startswith("astrbot.")
                or mod_name.startswith("astrbot_plugin_group_vote")
            ):
                sys.modules.pop(mod_name, None)
        sys.modules.update(self._saved_modules)
        self.tmpdir.cleanup()

    def test_help_is_single_minimal_entry(self) -> None:
        async def _run():
            from astrbot.api.message_components import Plain

            plugin = self.main_mod.GroupVotePlugin(self.ctx, {"enabled": True})
            try:
                result = types.SimpleNamespace(chain=[Plain(text="内置帮助")])
                ev = _FakeEvent(
                    extras={
                        "activated_handlers": [
                            types.SimpleNamespace(
                                handler_module_path="astrbot.builtin_stars.builtin_commands.main",
                                handler_name="help",
                            )
                        ]
                    },
                    result=result,
                )
                await plugin.append_help_menu(ev)
                self.assertEqual(len(result.chain), 2)
                appended = result.chain[1].text
                self.assertIn("/投票", appended)
                self.assertEqual(len([l for l in appended.splitlines() if l.strip()]), 2)
                # Must NOT expand subcommands in /help
                for sub in ("发起", "定时列表", "删定时", "取消", "提醒", "结束"):
                    self.assertNotIn(sub, appended)
            finally:
                await plugin.terminate()

        asyncio.run(_run())

    def test_full_vote_change_remind_and_close_flow(self) -> None:
        async def _run():
            from astrbot.api.message_components import At, Plain

            plugin = self.main_mod.GroupVotePlugin(
                self.ctx,
                {
                    "enabled": True,
                    "ignored_user_ids": ["88888"],
                    "default_duration_minutes": 120,
                    "default_remind_before_minutes": 60,
                    "scheduler_poll_seconds": 60,
                },
            )
            try:
                tz = plugin.cfg.tz()
                t0 = datetime(2026, 12, 21, 10, 0, tzinfo=tz)
                current_time = [t0]
                plugin._now_local = lambda: current_time[0]

                # 1. Create single-choice poll via command
                ev_create = _FakeEvent(
                    sender_id="10001", card="阿明", nickname="Ming", bot=self.bot
                )
                res = await _collect_gen(
                    plugin.vote_command(ev_create, "发起 今晚吃啥 | 火锅 | 烤肉 | 轻食")
                )
                self.assertEqual(len(res), 1)
                self.assertIn("今晚吃啥", res[0].text)
                self.assertIn("截止前 1 小时将 @ 未投票成员", res[0].text)

                # 2. User 10001 votes "1"
                ev_v1 = _FakeEvent(sender_id="10001", card="阿明", text="1", bot=self.bot)
                r1 = await _collect_gen(plugin.on_group_vote_message(ev_v1))
                self.assertEqual(len(r1), 1)
                self.assertEqual(r1[0].text, "阿明 已投：1. 火锅")
                self.assertTrue(ev_v1.stopped)

                # 3. User 10001 changes vote to "2"
                ev_v1b = _FakeEvent(sender_id="10001", card="阿明", text="2", bot=self.bot)
                r1b = await _collect_gen(plugin.on_group_vote_message(ev_v1b))
                self.assertEqual(r1b[0].text, "阿明 已改投：2. 烤肉")

                # 4. Random chat / out-of-range / @other_user ignored
                ev_chat = _FakeEvent(sender_id="10002", card="", nickname="小红", text="666")
                self.assertEqual(await _collect_gen(plugin.on_group_vote_message(ev_chat)), [])
                self.assertFalse(ev_chat.stopped)

                ev_at_other = _FakeEvent(
                    sender_id="10002",
                    card="",
                    nickname="小红",
                    text="1",
                    messages=[At(qq="10003"), Plain(text=" 1")],
                )
                self.assertEqual(
                    await _collect_gen(plugin.on_group_vote_message(ev_at_other)), []
                )

                # 5. One hour before deadline (11:00) -> scheduler tick @s unvoted (10002, 10003),
                #    excluding 10001 (voted), 90001 (bot), 88888 (ignored)
                current_time[0] = t0 + timedelta(hours=1)
                await plugin._run_scheduler_tick()
                self.assertEqual(len(self.ctx.sent), 1)
                _, rem_chain = self.ctx.sent[0]
                at_qqs = [c.qq for c in rem_chain.chain if isinstance(c, At)]
                self.assertEqual(at_qqs, ["10002", "10003"])

                # 6. User 10002 votes "2" after reminder
                ev_v2 = _FakeEvent(
                    sender_id="10002", card="", nickname="小红", text="2", bot=self.bot
                )
                r2 = await _collect_gen(plugin.on_group_vote_message(ev_v2))
                self.assertEqual(r2[0].text, "小红 已投：2. 烤肉")

                # 7. After deadline (12:00) -> scheduler tick closes poll & outputs group nicknames only
                current_time[0] = t0 + timedelta(hours=2)
                await plugin._run_scheduler_tick()
                self.assertEqual(len(self.ctx.sent), 2)
                _, final_chain = self.ctx.sent[1]
                final_text = "".join(
                    c.text for c in final_chain.chain if isinstance(c, Plain)
                )
                self.assertIn("参与人数：2 人", final_text)
                self.assertIn("2. 烤肉：2 票 (100%) — 阿明、小红", final_text)
                self.assertNotIn("10001", final_text)
                self.assertNotIn("10002", final_text)

                # 8. Late vote after deadline is ignored
                ev_late = _FakeEvent(sender_id="10003", card="老张", text="1", bot=self.bot)
                self.assertEqual(await _collect_gen(plugin.on_group_vote_message(ev_late)), [])
            finally:
                await plugin.terminate()

        asyncio.run(_run())

    def test_scheduled_poll_triggers_and_supports_multi(self) -> None:
        async def _run():
            from astrbot.api.message_components import Plain

            plugin = self.main_mod.GroupVotePlugin(
                self.ctx, {"enabled": True, "scheduler_poll_seconds": 60}
            )
            try:
                tz = plugin.cfg.tz()
                t0 = datetime(2026, 12, 21, 10, 50, tzinfo=tz)
                current_time = [t0]
                plugin._now_local = lambda: current_time[0]

                ev_sched = _FakeEvent(sender_id="10001", card="阿明", bot=self.bot)
                r = await _collect_gen(
                    plugin.vote_command(
                        ev_sched,
                        "定时 每天 11:00 | 午饭 | 盖饭 | 面条 | 轻食 | 多选2 | 截止 13:00",
                    )
                )
                self.assertIn("已创建定时投票 #1", r[0].text)

                # Trigger at 11:00
                current_time[0] = datetime(2026, 12, 21, 11, 0, tzinfo=tz)
                await plugin._run_scheduler_tick()
                self.assertEqual(len(self.ctx.sent), 1)
                ann = "".join(
                    c.text for c in self.ctx.sent[0][1].chain if isinstance(c, Plain)
                )
                self.assertIn("🗳️ 定时群投票 #1（多选·最多2项）", ann)
                self.assertIn("投票内容：午饭", ann)
                self.assertIn("选项对应：\n1. 盖饭\n2. 面条\n3. 轻食", ann)
                self.assertIn("1 / 2 / 3", ann)

                # Multi vote "1 3"
                ev_m = _FakeEvent(sender_id="10003", card="老张", text="1 3", bot=self.bot)
                rm = await _collect_gen(plugin.on_group_vote_message(ev_m))
                self.assertEqual(rm[0].text, "老张 已投：1. 盖饭、3. 轻食")

                # Exceeding max_choices "1 2 3"
                ev_m_err = _FakeEvent(sender_id="10003", card="老张", text="1 2 3", bot=self.bot)
                rm_err = await _collect_gen(plugin.on_group_vote_message(ev_m_err))
                self.assertIn("最多选 2 项", rm_err[0].text)

                # Schedule advanced to next day
                scheds = plugin.store.list_schedules("g_demo_1")
                self.assertEqual(len(scheds), 1)
                self.assertTrue(scheds[0].enabled)
                self.assertEqual(
                    datetime.fromtimestamp(scheds[0].next_run_at, tz=tz),
                    datetime(2026, 12, 22, 11, 0, tzinfo=tz),
                )
            finally:
                await plugin.terminate()

        asyncio.run(_run())

    def test_reply_filter_permissions_and_llm_tools(self) -> None:
        async def _run():
            from astrbot.api.message_components import Plain, Reply

            plugin = self.main_mod.GroupVotePlugin(
                self.ctx, {"enabled": True, "scheduler_poll_seconds": 60}
            )
            try:
                tz = plugin.cfg.tz()
                t0 = datetime(2026, 12, 21, 14, 0, tzinfo=tz)
                plugin._now_local = lambda: t0

                # Create via LLM tool -> broadcasts full formatted card directly to group
                ev_creator = _FakeEvent(sender_id="10001", card="阿明", bot=self.bot)
                msg = await plugin.tool_create_poll(
                    ev_creator,
                    title="下午茶",
                    options=["奶茶", "咖啡"],
                    allow_multi=False,
                    duration_minutes=120,
                )
                self.assertIn("已直接发送到本群", msg)
                self.assertEqual(len(self.ctx.sent), 1)
                sent_ann = "".join(
                    c.text for c in self.ctx.sent[0][1].chain if isinstance(c, Plain)
                )
                self.assertIn("投票内容：下午茶", sent_ann)
                self.assertIn("选项对应：\n1. 奶茶\n2. 咖啡", sent_ann)
                self.assertIn("1 / 2", sent_ann)

                # Replying to ANOTHER user with "1" is ignored
                ev_reply_other = _FakeEvent(
                    sender_id="10002",
                    card="",
                    nickname="小红",
                    text="1",
                    messages=[Reply(sender_id="10003"), Plain(text="1")],
                )
                self.assertEqual(
                    await _collect_gen(plugin.on_group_vote_message(ev_reply_other)), []
                )

                # Replying to BOT with "1" is accepted
                ev_reply_bot = _FakeEvent(
                    sender_id="10002",
                    card="",
                    nickname="小红",
                    text="1",
                    messages=[Reply(sender_id="90001"), Plain(text="1")],
                )
                rb = await _collect_gen(plugin.on_group_vote_message(ev_reply_bot))
                self.assertEqual(rb[0].text, "小红 已投：1. 奶茶")

                # Non-creator non-admin cannot close
                ev_other = _FakeEvent(sender_id="10003", card="老张", is_admin=False, bot=self.bot)
                r_deny = await _collect_gen(plugin.vote_command(ev_other, "结束"))
                self.assertIn("仅发起人或管理员", r_deny[0].text)

                # Admin can close and gets group-nickname result directly
                ev_admin = _FakeEvent(sender_id="10003", card="老张", is_admin=True, bot=self.bot)
                r_close = await _collect_gen(plugin.vote_command(ev_admin, "结束"))
                self.assertIn("1. 奶茶：1 票 (100%) — 小红", r_close[0].text)
                self.assertNotIn("10002", r_close[0].text)
            finally:
                await plugin.terminate()

        asyncio.run(_run())

    def test_custom_non_contiguous_option_keys_end_to_end(self) -> None:
        async def _run():
            from astrbot.api.message_components import Plain

            plugin = self.main_mod.GroupVotePlugin(
                self.ctx, {"enabled": True, "scheduler_poll_seconds": 60}
            )
            try:
                tz = plugin.cfg.tz()
                t0 = datetime(2026, 12, 24, 14, 50, tzinfo=tz)  # Thursday
                current_time = [t0]
                plugin._now_local = lambda: current_time[0]

                ev_creator = _FakeEvent(sender_id="10001", card="阿明", bot=self.bot)
                res = await plugin.tool_schedule_poll(
                    ev_creator,
                    schedule_rule="每周四 15:00",
                    title="派？",
                    options=["1: 派！", "2: 不派", "3: 待定", "6 - 仅周六", "7 - 仅周日"],
                    duration_minutes=1680,
                )
                self.assertIn("已直接发送到本群", res)
                sched_card = "".join(
                    c.text for c in self.ctx.sent[0][1].chain if isinstance(c, Plain)
                )
                self.assertIn("1. 派！\n2. 不派\n3. 待定\n6. 仅周六\n7. 仅周日", sched_card)

                # Trigger Thursday 15:00
                current_time[0] = datetime(2026, 12, 24, 15, 0, tzinfo=tz)
                await plugin._run_scheduler_tick()
                ann = "".join(
                    c.text for c in self.ctx.sent[1][1].chain if isinstance(c, Plain)
                )
                self.assertIn("1 / 2 / 3 / 6 / 7", ann)
                self.assertIn("6. 仅周六\n7. 仅周日", ann)

                # Sending skipped number "4" or "5" is completely ignored
                ev_skip = _FakeEvent(sender_id="10002", card="", nickname="小红", text="4", bot=self.bot)
                self.assertEqual(await _collect_gen(plugin.on_group_vote_message(ev_skip)), [])

                # Sending "6" votes for 仅周六
                ev_v6 = _FakeEvent(sender_id="10002", card="", nickname="小红", text="6", bot=self.bot)
                r6 = await _collect_gen(plugin.on_group_vote_message(ev_v6))
                self.assertEqual(r6[0].text, "小红 已投：6. 仅周六")

                # Close and verify tally preserves keys 1, 2, 3, 6, 7
                ev_close = _FakeEvent(sender_id="10001", card="阿明", bot=self.bot)
                r_end = await _collect_gen(plugin.vote_command(ev_close, "结束"))
                self.assertIn("6. 仅周六：1 票 (100%) — 小红", r_end[0].text)
                self.assertIn("🏆 最高票：6. 仅周六（1 票）", r_end[0].text)
                self.assertNotIn("4.", r_end[0].text)
                self.assertNotIn("5.", r_end[0].text)
            finally:
                await plugin.terminate()

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
