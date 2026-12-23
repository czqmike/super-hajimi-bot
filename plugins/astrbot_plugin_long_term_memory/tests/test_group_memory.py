from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock

from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.components import Image, Json, Plain, Reply
from astrbot.core.message.message_event_result import MessageEventResult
from astrbot.core.star.filter.command import CommandFilter, GreedyStr

from astrbot_plugin_long_term_memory import main as ltm_main
from astrbot_plugin_long_term_memory.main import (
    ADMIN_ONLY_NOTICE,
    DELETE_TOOL_NAME,
    GROUP_USE_GROUP_CMD_NOTICE,
    HELP_MENU,
    LongTermMemoryPlugin,
    SAVE_TOOL_NAME,
    format_ambient_group_message,
)
from astrbot_plugin_long_term_memory.native_sync import (
    GROUP_MEMORY_PROFILE_NAME,
    build_group_memory_profile_config,
    sync_native_group_memory,
    whitelist_entry_to_umop,
)
from astrbot_plugin_long_term_memory.store import (
    GROUP_MEMORY_PROMPT_MARKER,
    MEMORY_PROMPT_MARKER,
    GroupBufferStore,
    MemoryConfig,
    MemoryStore,
    build_group_distill_prompt,
    parse_group_distill_response,
    render_group_memory_block,
    resolve_group_key,
)


class _FakeConf(dict):
    def __init__(self, data: dict):
        super().__init__(data)
        self.saved_count = 0

    def save_config(self, replace_config: dict | None = None, *, indent: int = 2) -> None:
        if replace_config:
            self.update(replace_config)
        self.saved_count += 1

    async def save_config_async(
        self, replace_config: dict | None = None, *, indent: int = 2
    ) -> bool:
        self.save_config(replace_config=replace_config, indent=indent)
        return True


class _FakeUCR:
    def __init__(self, initial: dict[str, str] | None = None):
        self.umop_to_conf_id: dict[str, str] = dict(initial or {})

    async def update_routing_data(self, new_routing: dict[str, str]) -> None:
        self.umop_to_conf_id = dict(new_routing)


class _FakeACM:
    def __init__(self, default_conf: dict):
        self.default_conf = _FakeConf(default_conf)
        self.confs: dict[str, _FakeConf] = {"default": self.default_conf}
        self._meta: dict[str, dict[str, str]] = {}
        self.ucr = _FakeUCR()
        self.created_count = 0

    def get_conf_list(self) -> list[dict[str, str]]:
        out = [{"id": cid, "name": m["name"], "path": m["path"]} for cid, m in self._meta.items()]
        out.append({"id": "default", "name": "default", "path": "cmd_config.json"})
        return out

    async def create_conf(self, config: dict, name: str | None = None) -> str:
        self.created_count += 1
        cid = f"prof-{self.created_count}"
        self.confs[cid] = _FakeConf(config)
        self._meta[cid] = {"name": name or cid, "path": f"abconf_{cid}.json"}
        return cid


class _FakeToolSet:
    def __init__(self):
        self.tools = {SAVE_TOOL_NAME, DELETE_TOOL_NAME, "other_tool"}

    def remove_tool(self, name: str) -> None:
        self.tools.discard(name)


def _make_event(
    *,
    is_group: bool,
    group_id: str = "",
    sender_id: str = "200000001",
    sender_name: str = "小明",
    text: str = "",
    chain: list | None = None,
    is_admin: bool = True,
    extras: dict | None = None,
):
    umo = (
        f"qq-napcat:GroupMessage:{group_id}"
        if is_group
        else f"qq-napcat:FriendMessage:{sender_id}"
    )
    extra_map = dict(extras or {})
    msg_chain = chain if chain is not None else ([Plain(text)] if text else [])
    ev = SimpleNamespace(
        unified_msg_origin=umo,
        message_str=text,
        message_obj=SimpleNamespace(
            group_id=group_id if is_group else "",
            sender=SimpleNamespace(nickname=sender_name),
            raw_message={"group_id": int(group_id)} if (is_group and group_id.isdigit()) else {},
        ),
        get_group_id=lambda: group_id if is_group else "",
        get_sender_id=lambda: sender_id,
        get_sender_name=lambda: sender_name,
        get_self_id=lambda: "300000001",
        get_platform_id=lambda: "qq-napcat",
        get_platform_name=lambda: "aiocqhttp",
        get_message_type=lambda: "GroupMessage" if is_group else "FriendMessage",
        get_messages=lambda: list(msg_chain),
        is_admin=lambda: is_admin,
        get_extra=lambda k, d=None: extra_map.get(k, d),
        set_extra=lambda k, v: extra_map.__setitem__(k, v),
        plain_result=lambda msg: MessageEventResult().message(msg),
        should_call_llm=MagicMock(),
    )
    return ev


class GroupLongTermMemoryTests(unittest.IsolatedAsyncioTestCase):
    def _make_plugin(
        self,
        tmp_dir: Path,
        config_overrides: dict | None = None,
        llm_response_text: str = "",
    ) -> tuple[LongTermMemoryPlugin, _FakeACM, SimpleNamespace]:
        schema_path = Path(ltm_main.__file__).parent / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        conf_path = tmp_dir / "astrbot_plugin_long_term_memory_config.json"
        raw = {k: v["default"] for k, v in schema.items() if "default" in v}
        if config_overrides:
            raw.update(config_overrides)
        conf_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8-sig")
        astr_cfg = AstrBotConfig(config_path=str(conf_path), schema=schema)

        acm = _FakeACM(
            {
                "agent": {"config": {"model": {"provider_id": "google_gemini/gemini-4-hydrogen"}}},
                "provider_ltm_settings": {
                    "group_icl_enable": False,
                    "group_message_max_cnt": 1000,
                    "group_message_history_enable": False,
                    "group_message_history_max_cnt": 700,
                    "active_reply": {"enable": False},
                },
                "platform": [{"id": "qq-napcat", "enable": True}],
            }
        )
        ctx = SimpleNamespace(
            astrbot_config_mgr=acm,
            get_config=lambda umo=None: acm.default_conf,
            get_current_chat_provider_id=AsyncMock(return_value="google_gemini/gemini-4-hydrogen"),
            get_provider_by_id=lambda pid: SimpleNamespace(id=pid),
            llm_generate=AsyncMock(
                return_value=SimpleNamespace(completion_text=llm_response_text)
            ),
            conversation_manager=None,
            message_history_manager=None,
        )

        orig_data_path = ltm_main.get_astrbot_data_path
        ltm_main.get_astrbot_data_path = lambda: str(tmp_dir)
        try:
            plugin = LongTermMemoryPlugin(ctx, astr_cfg)
        finally:
            ltm_main.get_astrbot_data_path = orig_data_path
        return plugin, acm, ctx

    def test_store_group_buffer_and_response_parser(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = MemoryStore(root / "memories.json")
            gkey = resolve_group_key("100000001")
            self.assertEqual(gkey, "group:100000001")

            raw_llm = """```json
            {
              "compressed_summary": "大家正在讨论周五晚上八点一起打怪猎荒野，小明负责建房。",
              "memory_ops": [
                {"action": "add", "category": "群友画像", "content": "小明常玩怪物猎人，习惯当房主"},
                {"action": "add", "category": "重要约定", "content": "本群每周五晚八点固定联机开黑"},
                {"action": "add", "category": "一般", "content": "密码是 sk-1234567890abcdef123456"}
              ]
            }
            ```"""
            summary, ops = parse_group_distill_response(raw_llm)
            self.assertIn("周五晚上八点", summary or "")
            # Secret entry must be rejected
            self.assertEqual(len(ops), 2)
            stats = store.apply_group_distill_result(
                gkey,
                ops=ops,
                compressed_summary=summary,
                max_items=60,
                now_str="2026-12-15 15:10",
                now_ts=1797318600.0,
            )
            self.assertEqual(stats["added"], 2)
            self.assertEqual(store.get_rolling_summary(gkey)[0], summary)
            items = store.list_memories(gkey)
            self.assertEqual([i.category for i in items], ["群友画像", "重要约定"])

            # Buffer store atomic snapshot & consume preserves messages added mid-flight
            buf = GroupBufferStore(root / "group_buffers.json")
            buf.append_message("100000001", "[小明 15:01]: 第一条", umo="qq-napcat:GroupMessage:100000001", ts=100.0)
            buf.append_message("100000001", "[小红 15:02]: 第二条", umo="qq-napcat:GroupMessage:100000001", ts=101.0)
            umo, snap = buf.snapshot_messages("100000001")
            self.assertEqual(umo, "qq-napcat:GroupMessage:100000001")
            self.assertEqual(len(snap), 2)
            buf.append_message("100000001", "[小刚 15:03]: 并发新消息", ts=102.0)
            remaining = buf.consume_messages("100000001", len(snap))
            self.assertEqual(remaining, 1)
            _, snap2 = buf.snapshot_messages("100000001")
            self.assertEqual(snap2[0]["text"], "[小刚 15:03]: 并发新消息")

    async def test_strict_private_group_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plugin, _, _ = self._make_plugin(
                Path(td),
                config_overrides={"group_memory_whitelist": ["100000001"]},
            )
            # Seed private memory for user 200000001 and group memory for 100000001
            plugin.store.upsert_memory(
                "qq-napcat:200000001",
                "私聊秘密偏好：喜欢半糖乌龙茶",
                category="偏好",
                source="manual",
            )
            plugin.store.apply_group_distill_result(
                "group:100000001",
                ops=[{"action": "add", "category": "群友画像", "content": "阿强最爱发猫猫表情包"}],
                compressed_summary="群里刚聊完周末聚餐地点。",
                now_str="2026-12-15 15:15",
                now_ts=time.time(),
            )

            # 1. In whitelisted group: ONLY group memory & rolling summary injected, NEVER private!
            g_ev = _make_event(is_group=True, group_id="100000001", sender_id="200000001", text="聊啥呢")
            g_req = SimpleNamespace(system_prompt="base", func_tool=_FakeToolSet())
            await plugin.inject_long_term_memory(g_ev, g_req)
            self.assertIn(GROUP_MEMORY_PROMPT_MARKER, g_req.system_prompt)
            self.assertIn("阿强最爱发猫猫表情包", g_req.system_prompt)
            self.assertIn("周末聚餐地点", g_req.system_prompt)
            self.assertNotIn("私聊秘密偏好", g_req.system_prompt)
            self.assertIn(SAVE_TOOL_NAME, g_req.func_tool.tools)

            # 2. In private chat: ONLY private memory injected, NEVER group memory!
            p_ev = _make_event(is_group=False, sender_id="200000001", text="你好")
            p_req = SimpleNamespace(system_prompt="base", func_tool=_FakeToolSet())
            await plugin.inject_long_term_memory(p_ev, p_req)
            self.assertIn(MEMORY_PROMPT_MARKER, p_req.system_prompt)
            self.assertIn("私聊秘密偏好", p_req.system_prompt)
            self.assertNotIn("阿强最爱发猫猫表情包", p_req.system_prompt)
            self.assertNotIn("周末聚餐地点", p_req.system_prompt)

            # 3. In non-whitelisted group: NOTHING injected and tools stripped!
            other_ev = _make_event(is_group=True, group_id="999999", sender_id="200000001", text="hello")
            other_req = SimpleNamespace(system_prompt="base", func_tool=_FakeToolSet())
            await plugin.inject_long_term_memory(other_ev, other_req)
            self.assertEqual(other_req.system_prompt, "base")
            self.assertNotIn(SAVE_TOOL_NAME, other_req.func_tool.tools)
            self.assertNotIn(DELETE_TOOL_NAME, other_req.func_tool.tools)

            # 4. LLM save tool in enabled group writes ONLY to group bucket
            save_msg = await plugin.save_memory_tool(g_ev, "本群约好周六看电影", category="重要约定")
            self.assertIn("已记住", save_msg)
            self.assertEqual(len(plugin.store.list_memories("qq-napcat:200000001")), 1)
            self.assertEqual(len(plugin.store.list_memories("group:100000001")), 2)

            # 5. Private /记忆 command in enabled group redirects to /群记忆 without leaking
            replies = [
                "".join(c.text for c in r.chain if isinstance(c, Plain))
                async for r in plugin.cmd_list_memories(g_ev)
            ]
            self.assertEqual("\n".join(replies), GROUP_USE_GROUP_CMD_NOTICE)

    async def test_ambient_capture_threshold_and_periodic_auto_compression(self) -> None:
        llm_json = json.dumps(
            {
                "compressed_summary": "大家讨论了周五开黑计划并定下晚上八点集合。",
                "memory_ops": [
                    {"action": "add", "category": "重要约定", "content": "群里定好周五晚八点集合开黑"}
                ],
            },
            ensure_ascii=False,
        )
        with tempfile.TemporaryDirectory() as td:
            plugin, _, ctx = self._make_plugin(
                Path(td),
                config_overrides={
                    "group_memory_whitelist": ["100000001"],
                    "group_auto_distill_every_messages": 3,
                    "group_auto_distill_interval_minutes": 30,
                    "group_periodic_min_messages": 2,
                    "group_ignore_sender_ids": ["300000002"],
                    "bg_extract_delay_seconds": 0.0,
                },
                llm_response_text=llm_json,
            )

            # Non-whitelisted group ignored
            await plugin.capture_group_ambient_message(
                _make_event(is_group=True, group_id="888888", text="普通闲聊")
            )
            self.assertEqual(plugin.group_buffers.get_pending_count("888888"), 0)

            # Slash commands, ignored bot sender, and image-only noise skipped
            await plugin.capture_group_ambient_message(
                _make_event(is_group=True, group_id="100000001", text="/群记忆 查看")
            )
            await plugin.capture_group_ambient_message(
                _make_event(is_group=True, group_id="100000001", sender_id="300000002", text="机器人播报")
            )
            await plugin.capture_group_ambient_message(
                _make_event(is_group=True, group_id="100000001", chain=[Image.fromURL("https://x/a.png")])
            )
            self.assertEqual(plugin.group_buffers.get_pending_count("100000001"), 0)

            # 3 substantive ordinary group messages hit threshold -> auto background compress & distill!
            await plugin.capture_group_ambient_message(
                _make_event(is_group=True, group_id="100000001", sender_name="小明", text="周五晚上开黑吗")
            )
            await plugin.capture_group_ambient_message(
                _make_event(is_group=True, group_id="100000001", sender_name="小红", text="可以啊，八点集合")
            )
            await plugin.capture_group_ambient_message(
                _make_event(is_group=True, group_id="100000001", sender_name="阿强", text="我也来，不见不散")
            )
            if plugin._bg_tasks:
                await asyncio.gather(*list(plugin._bg_tasks))

            ctx.llm_generate.assert_awaited_once()
            self.assertEqual(plugin.group_buffers.get_pending_count("100000001"), 0)
            self.assertIn("周五开黑", plugin.store.get_rolling_summary("group:100000001")[0])
            self.assertEqual(len(plugin.store.list_memories("group:100000001")), 1)

            # Periodic sweep: add 2 messages -> too soon -> does not trigger; advance time -> triggers!
            plugin.group_buffers.append_message("100000001", "[小明 16:00]: 明天去吃火锅", ts=time.time())
            plugin.group_buffers.append_message("100000001", "[小红 16:01]: 好耶吃辣锅", ts=time.time())
            fired_early = await plugin.run_periodic_group_sweep(now_ts=time.time() + 60)
            self.assertEqual(fired_early, [])

            fired_due = await plugin.run_periodic_group_sweep(now_ts=time.time() + 3600)
            self.assertEqual(fired_due, ["100000001"])
            if plugin._bg_tasks:
                await asyncio.gather(*list(plugin._bg_tasks))
            self.assertEqual(ctx.llm_generate.await_count, 2)
            self.assertEqual(plugin.group_buffers.get_pending_count("100000001"), 0)

    async def test_native_sync_and_group_commands(self) -> None:
        llm_json = json.dumps(
            {
                "compressed_summary": "本群正在整理群规与周末活动。",
                "memory_ops": [
                    {"action": "add", "category": "群内共识", "content": "发图剧透需折叠提醒"}
                ],
            },
            ensure_ascii=False,
        )
        with tempfile.TemporaryDirectory() as td:
            plugin, acm, _ = self._make_plugin(Path(td), llm_response_text=llm_json)
            acm.ucr.umop_to_conf_id["qq-napcat:FriendMessage:12345"] = "unrelated-prof"

            async def run_cmd(ev, args=""):
                out = []
                async for r in plugin.cmd_group_memory(ev, args):
                    out.append("".join(c.text for c in r.chain if isinstance(c, Plain)))
                return "\n".join(out)

            admin_priv = _make_event(is_group=False, sender_id="200000001", is_admin=True)
            member_grp = _make_event(is_group=True, group_id="100000001", sender_id="999", is_admin=False)

            # Empty whitelist sync creates NO extra profile
            info0 = await plugin._sync_native_routes()
            self.assertTrue(info0["synced"])
            self.assertEqual(acm.created_count, 0)

            # Non-admin blocked from enabling
            deny = await run_cmd(member_grp, "开启")
            self.assertEqual(deny, ADMIN_ONLY_NOTICE)

            # Admin enables group 100000001 remotely from private chat
            r_on = await run_cmd(admin_priv, "开启 100000001")
            self.assertIn("群 100000001", r_on)
            self.assertIn("已同步开启原生群聊感知/历史", r_on)
            self.assertEqual(acm.created_count, 1)
            self.assertIn(":GroupMessage:100000001", acm.ucr.umop_to_conf_id)
            prof_id = acm.ucr.umop_to_conf_id[":GroupMessage:100000001"]
            self.assertTrue(acm.confs[prof_id]["provider_ltm_settings"]["group_icl_enable"])
            self.assertTrue(acm.confs[prof_id]["provider_ltm_settings"]["group_message_history_enable"])
            self.assertEqual(acm.confs[prof_id]["provider_ltm_settings"]["group_message_max_cnt"], 60)
            # Unrelated route untouched
            self.assertEqual(acm.ucr.umop_to_conf_id["qq-napcat:FriendMessage:12345"], "unrelated-prof")

            # Sync after default model change updates profile in place without creating duplicates
            acm.default_conf["agent"]["config"]["model"]["provider_id"] = "google_gemini/gemini-4-neon-high"
            await plugin._sync_native_routes()
            self.assertEqual(acm.created_count, 1)
            self.assertEqual(
                acm.confs[prof_id]["agent"]["config"]["model"]["provider_id"],
                "google_gemini/gemini-4-neon-high",
            )

            # Admin manually adds a memory and runs manual compress/sync
            r_add = await run_cmd(admin_priv, "记住 100000001 每周一晚上十点讨论新番")
            self.assertIn("已记住", r_add)
            plugin.group_buffers.append_message(
                "100000001", "[小明 15:20]: 大家以后发剧透图记得折叠提醒一下哈", ts=time.time()
            )
            r_sync = await run_cmd(admin_priv, "整理 100000001")
            self.assertIn("记忆压缩整理完成", r_sync)
            self.assertIn("新增 1 条", r_sync)

            # Regular group member can view current group's memories
            r_view = await run_cmd(member_grp, "")
            self.assertIn("发图剧透需折叠提醒", r_view)
            self.assertIn("每周一晚上十点讨论新番", r_view)

            # List & delete & disable
            r_list = await run_cmd(admin_priv, "列表")
            self.assertIn("群 100000001", r_list)

            r_del = await run_cmd(admin_priv, "忘掉 100000001 新番")
            self.assertIn("已忘掉", r_del)

            r_off = await run_cmd(admin_priv, "关闭 100000001")
            self.assertIn("已关闭群 100000001", r_off)
            self.assertNotIn(":GroupMessage:100000001", acm.ucr.umop_to_conf_id)
            self.assertEqual(acm.ucr.umop_to_conf_id["qq-napcat:FriendMessage:12345"], "unrelated-prof")
            # Existing group memories preserved after disabling until explicit clear
            self.assertEqual(len(plugin.store.list_memories("group:100000001")), 1)

            r_clear = await run_cmd(admin_priv, "清空 100000001")
            self.assertIn("已清空群 100000001", r_clear)
            self.assertEqual(len(plugin.store.list_memories("group:100000001")), 0)

    def test_ambient_formatter_handles_reply_and_json_card(self) -> None:
        card = Json(data={"meta": {"news": {"title": "周六爬山路线", "desc": "上午九点地铁口集合"}}})
        reply = Reply(id="1", sender_nickname="小红", message_str="几点出发？")
        ev = _make_event(
            is_group=True,
            group_id="100000001",
            sender_name="小明",
            chain=[reply, Plain("看这个路线"), card],
        )
        line = format_ambient_group_message(ev, "15:30")
        self.assertIn("[小明 15:30]:", line)
        self.assertIn("回复小红:几点出发", line)
        self.assertIn("看这个路线", line)
        self.assertIn("周六爬山路线", line)


    async def test_native_sync_registers_pipeline_scheduler_before_routing(self) -> None:
        class _FakeCoreLifecycle:
            def __init__(self, star_context, acm):
                self.star_context = star_context
                self.astrbot_config_mgr = acm
                self.pipeline_scheduler_mapping = {"default": object()}
                self.reloaded_ids = []
                self.order = []

            async def reload_pipeline_scheduler(self, conf_id: str) -> None:
                self.reloaded_ids.append(conf_id)
                self.order.append(("reload", conf_id))
                self.pipeline_scheduler_mapping[conf_id] = object()

        with tempfile.TemporaryDirectory() as td:
            plugin, acm, _ = self._make_plugin(Path(td))
            lifecycle = _FakeCoreLifecycle(plugin.context, acm)
            orig_update = acm.ucr.update_routing_data

            async def _tracked_update(new_routing):
                lifecycle.order.append(("route", dict(new_routing)))
                await orig_update(new_routing)

            acm.ucr.update_routing_data = _tracked_update
            cfg = MemoryConfig.from_mapping({"group_memory_enabled": True, "group_memory_whitelist": ["100000001"]})

            info = await sync_native_group_memory(plugin.context, cfg)
            self.assertTrue(info["synced"])
            self.assertTrue(info["scheduler_reloaded"])
            prof_id = info["profile_id"]
            self.assertIn(prof_id, lifecycle.pipeline_scheduler_mapping)
            self.assertEqual(lifecycle.reloaded_ids, [prof_id])
            self.assertEqual(lifecycle.order[0], ("reload", prof_id))
            self.assertEqual(lifecycle.order[1][0], "route")

    async def test_native_sync_blocks_routing_when_scheduler_reload_fails(self) -> None:
        class _FailingCoreLifecycle:
            def __init__(self, star_context, acm):
                self.star_context = star_context
                self.astrbot_config_mgr = acm
                self.pipeline_scheduler_mapping = {"default": object()}

            async def reload_pipeline_scheduler(self, conf_id: str) -> None:
                raise RuntimeError("boom")

        with tempfile.TemporaryDirectory() as td:
            plugin, acm, _ = self._make_plugin(Path(td))
            _lifecycle = _FailingCoreLifecycle(plugin.context, acm)
            cfg = MemoryConfig.from_mapping({"group_memory_enabled": True, "group_memory_whitelist": ["100000001"]})

            info = await sync_native_group_memory(plugin.context, cfg)
            self.assertFalse(info["synced"])
            self.assertEqual(info["reason"], "scheduler_not_registered")
            self.assertNotIn(":GroupMessage:100000001", acm.ucr.umop_to_conf_id)



    def test_classify_and_compute_distill_backoff(self) -> None:
        self.assertEqual(
            ltm_main.classify_distill_error(
                RuntimeError("ClientError: 429 RESOURCE_EXHAUSTED: exceeded monthly spending cap")
            ),
            "quota",
        )
        self.assertEqual(
            ltm_main.classify_distill_error(
                Exception("Gemini API rate limit reached or API key issue detected.")
            ),
            "quota",
        )
        self.assertEqual(
            ltm_main.classify_distill_error(TimeoutError("504 DEADLINE_EXCEEDED")),
            "transient",
        )
        # Quota backoff: 900 -> 1800 -> 3600 (capped)
        self.assertEqual(ltm_main.compute_distill_backoff_seconds(1, "quota"), 900.0)
        self.assertEqual(ltm_main.compute_distill_backoff_seconds(2, "quota"), 1800.0)
        self.assertEqual(ltm_main.compute_distill_backoff_seconds(3, "quota"), 3600.0)
        self.assertEqual(ltm_main.compute_distill_backoff_seconds(5, "quota"), 3600.0)
        # Transient backoff: 300 -> 600 -> 1200 -> 1800 (capped)
        self.assertEqual(ltm_main.compute_distill_backoff_seconds(1, "transient"), 300.0)
        self.assertEqual(ltm_main.compute_distill_backoff_seconds(2, "transient"), 600.0)
        self.assertEqual(ltm_main.compute_distill_backoff_seconds(3, "transient"), 1200.0)
        self.assertEqual(ltm_main.compute_distill_backoff_seconds(4, "transient"), 1800.0)

    async def test_periodic_group_distill_backs_off_on_429_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plugin, _, ctx = self._make_plugin(
                root,
                config_overrides={
                    "group_memory_enabled": True,
                    "group_memory_whitelist": ["100000001", "100000002"],
                    "group_auto_distill_every_messages": 2,
                    "group_auto_distill_interval_minutes": 10,
                    "group_periodic_min_messages": 2,
                    "bg_extract_delay_seconds": 0,
                },
            )
            base_ts = 1_800_000_000.0
            for gid in ("100000001", "100000002"):
                plugin.group_buffers.append_message(
                    gid, "[A 10:00]: 消息一", umo=f"qq-napcat:GroupMessage:{gid}", ts=base_ts - 1200
                )
                plugin.group_buffers.append_message(
                    gid, "[B 10:01]: 消息二", umo=f"qq-napcat:GroupMessage:{gid}", ts=base_ts - 1100
                )

            ctx.llm_generate = AsyncMock(
                side_effect=RuntimeError(
                    "429 RESOURCE_EXHAUSTED: Your project has exceeded its monthly spending cap."
                )
            )
            # Trigger first group failure via background distill
            res1 = await plugin._bg_distill_group_memories(
                group_id="100000001",
                group_key="group:100000001",
                umo="qq-napcat:GroupMessage:100000001",
                reason="periodic_timer",
            )
            self.assertFalse(res1["ok"])
            self.assertEqual(res1["error_kind"], "quota")
            self.assertEqual(res1["backoff_seconds"], 900.0)
            self.assertEqual(ctx.llm_generate.await_count, 1)

            # Immediate sweep 60s later must NOT re-trigger group 100000001
            triggered_1 = await plugin.run_periodic_group_sweep(now_ts=time.time() + 60.0)
            self.assertNotIn("100000001", triggered_1)
            # Even if group 100000002 spawns, provider-level quota backoff skips LLM call
            if plugin._bg_tasks:
                await asyncio.gather(*list(plugin._bg_tasks), return_exceptions=True)
            self.assertEqual(ctx.llm_generate.await_count, 1)

            # Incoming ambient message over threshold must also be suppressed during backoff
            spawned = plugin._spawn_bg_group_distill(
                group_id="100000001",
                umo="qq-napcat:GroupMessage:100000001",
                reason="ambient_threshold",
            )
            self.assertIsNone(spawned)

            # Manual distill (respect_provider_backoff=False) works and clears backoff on success
            ctx.llm_generate = AsyncMock(
                return_value=SimpleNamespace(
                    completion_text='{"compressed_summary": "已恢复正常整理。", "memory_ops": []}'
                )
            )
            manual_res = await plugin._run_group_distill(
                group_id="100000001",
                group_key="group:100000001",
                umo="qq-napcat:GroupMessage:100000001",
                reason="manual",
            )
            self.assertTrue(manual_res["ok"])
            self.assertEqual(
                plugin._get_distill_backoff_remaining(
                    "group:100000001", provider_id="google_gemini/gemini-4-hydrogen"
                ),
                0.0,
            )


class PlaceholderMemoryGuardTests(unittest.TestCase):
    def test_rejects_placeholder_auto_memory_but_allows_real_sentence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = MemoryStore(Path(td) / "memories.json")
            status, item, msg = store.upsert_memory(
                "group:100000001",
                "dummy",
                category="一般",
                source="auto",
                is_group=True,
            )
            self.assertEqual(status, "invalid")
            self.assertIsNone(item)
            self.assertIn("占位符", msg)
            self.assertEqual(store.list_memories("group:100000001"), [])

            # Real sentence containing "测试" must still succeed
            status2, item2, _ = store.upsert_memory(
                "group:100000001",
                "群友A正在做客户端性能测试",
                category="近期动态",
                source="auto",
                is_group=True,
            )
            self.assertEqual(status2, "added")
            self.assertIsNotNone(item2)

            # Manual /remember keeps working even for short keywords like "test"
            status3, item3, _ = store.upsert_memory(
                "group:100000001",
                "test",
                category="一般",
                source="manual",
                is_group=True,
            )
            self.assertEqual(status3, "added")
            self.assertIsNotNone(item3)


    def test_group_profile_caps_max_steps(self) -> None:
        from astrbot_plugin_long_term_memory.native_sync import build_group_memory_profile_config

        base = {"agent": {"config": {"misc": {"max_steps": 24}}}, "provider_ltm_settings": {}}
        merged = build_group_memory_profile_config(base)
        self.assertEqual(merged["agent"]["config"]["misc"]["max_steps"], 16)
        self.assertEqual(base["agent"]["config"]["misc"]["max_steps"], 24)



class ContentBlockDistillRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def _make_plugin(self, root: Path, llm_side_effect):
        cfg = _FakeConf(
            {
                "enabled": True,
                "private_only": True,
                "group_memory_enabled": True,
                "group_memory_whitelist": ["100000001"],
                "group_auto_distill_every_messages": 40,
                "group_auto_distill_interval_minutes": 60,
                "group_periodic_min_messages": 2,
                "bg_extract_delay_seconds": 0,
            }
        )
        ctx = MagicMock()
        ctx.get_current_chat_provider_id = AsyncMock(return_value="google_gemini/gemini-helium")
        ctx.llm_generate = AsyncMock(side_effect=llm_side_effect)
        plugin = LongTermMemoryPlugin.__new__(LongTermMemoryPlugin)
        plugin.context = ctx
        plugin.raw_config = cfg
        plugin.cfg = MemoryConfig.from_mapping(dict(cfg))
        plugin.store_path = root / "memories.json"
        plugin.buffer_path = root / "group_buffers.json"
        plugin.store = MemoryStore(plugin.store_path)
        plugin.group_buffers = GroupBufferStore(plugin.buffer_path)
        plugin._lock = asyncio.Lock()
        plugin._sync_lock = asyncio.Lock()
        plugin._bg_tasks = set()
        plugin._inflight_users = set()
        plugin._distill_backoff = {}
        plugin._last_distill_providers = {}
        plugin._last_group_distill_snapshots = {}
        plugin._group_content_block_heads = {}
        plugin._periodic_task = None
        return plugin

    def test_gemini_platform_safety_check_classified_as_content_block(self) -> None:
        exc = Exception("The model output failed Gemini platform safety checks.")
        self.assertEqual(ltm_main.classify_distill_error(exc), "content_block")
        self.assertEqual(ltm_main.compute_distill_backoff_seconds(1, "content_block"), 300.0)
        self.assertEqual(ltm_main.compute_distill_backoff_seconds(5, "content_block"), 3600.0)

    async def test_group_content_block_isolates_provider_and_drops_poison_half(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            calls = []

            async def fake_llm(**kwargs):
                prompt = kwargs.get("prompt", "")
                calls.append(prompt)
                if "POISON_LINE" in prompt:
                    raise Exception("The model output failed Gemini platform safety checks.")
                return SimpleNamespace(
                    completion_text=json.dumps(
                        {
                            "summary": "群友正常聊了动漫与游戏。",
                            "operations": [
                                {"op": "add", "category": "近期动态", "content": "群友讨论了动漫观影顺序。"}
                            ],
                        },
                        ensure_ascii=False,
                    )
                )

            plugin = self._make_plugin(root, fake_llm)
            base_ts = time.time() - 4000
            for i in range(4):
                txt = f"[用户A 10:0{i}]: POISON_LINE {i}" if i == 1 else f"[用户A 10:0{i}]: 正常聊天 {i}"
                plugin.group_buffers.append_message(
                    "100000001", txt, umo="qq-napcat:GroupMessage:100000001", ts=base_ts + i
                )

            res1 = await plugin._bg_distill_group_memories(
                group_id="100000001",
                group_key="group:100000001",
                umo="qq-napcat:GroupMessage:100000001",
                reason="periodic_timer",
            )
            self.assertFalse(res1["ok"])
            self.assertEqual(res1["error_kind"], "content_block")
            self.assertEqual(res1["dropped_blocked"], 0)
            self.assertEqual(plugin.group_buffers.get_pending_count("100000001"), 4)
            self.assertEqual(
                plugin._get_distill_backoff_remaining(
                    "group:200000002", provider_id="google_gemini/gemini-helium"
                ),
                0.0,
            )

            plugin._distill_backoff.pop("group:100000001", None)
            res2 = await plugin._bg_distill_group_memories(
                group_id="100000001",
                group_key="group:100000001",
                umo="qq-napcat:GroupMessage:100000001",
                reason="periodic_timer",
            )
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["dropped_blocked"], 2)
            self.assertEqual(plugin.group_buffers.get_pending_count("100000001"), 2)

            plugin._distill_backoff.pop("group:100000001", None)
            res3 = await plugin._bg_distill_group_memories(
                group_id="100000001",
                group_key="group:100000001",
                umo="qq-napcat:GroupMessage:100000001",
                reason="periodic_timer",
            )
            self.assertTrue(res3["ok"])
            self.assertEqual(res3["consumed"], 2)
            self.assertEqual(plugin.group_buffers.get_pending_count("100000001"), 0)


class TestGroupCommandParsingAndGreedyStr(unittest.IsolatedAsyncioTestCase):
    def _make_plugin(self, root: Path, llm_response_text: str = "{}"):
        cfg_data = {
            "enabled": True,
            "private_only": True,
            "group_memory_enabled": True,
            "group_memory_whitelist": ["100000001"],
            "group_enable_llm_tools": True,
            "group_auto_distill_every_messages": 40,
            "group_auto_distill_interval_minutes": 60,
            "group_periodic_min_messages": 5,
            "group_icl_max_messages": 60,
            "group_history_max_messages": 700,
            "max_memories_per_group": 60,
            "max_memories_per_user": 50,
            "max_inject_items": 30,
            "max_inject_chars": 2400,
        }
        default_conf = {
            "agent": {"config": {"model": {"provider_id": "google_gemini/gemini-4-hydrogen"}}},
            "provider_ltm_settings": {
                "group_icl_enable": False,
                "group_message_history_enable": False,
                "group_message_max_cnt": 20,
            },
            "platform": [{"id": "qq-napcat", "enable": True}],
        }
        acm = _FakeACM(default_conf)
        ctx = SimpleNamespace(
            astrbot_config_mgr=acm,
            get_config=lambda umo=None: acm.default_conf,
            get_current_chat_provider_id=AsyncMock(return_value="google_gemini/gemini-4-hydrogen"),
            llm_generate=AsyncMock(return_value=SimpleNamespace(completion_text=llm_response_text)),
            conversation_manager=None,
        )
        raw_cfg = _FakeConf(cfg_data)
        orig_get_data_path = ltm_main.get_astrbot_data_path
        ltm_main.get_astrbot_data_path = lambda: str(root)
        try:
            plugin = LongTermMemoryPlugin(ctx, config=raw_cfg)
        finally:
            ltm_main.get_astrbot_data_path = orig_get_data_path
        return plugin

    def test_greedy_str_commands_have_no_default_and_preserve_multi_token(self) -> None:
        cases = [
            (LongTermMemoryPlugin.cmd_group_memory, "args", "群记忆", ["忘掉", "11"], "忘掉 11"),
            (
                LongTermMemoryPlugin.cmd_group_memory,
                "args",
                "群记忆",
                ["100000001", "忘掉", "11"],
                "100000001 忘掉 11",
            ),
            (LongTermMemoryPlugin.cmd_remember, "content", "记住", ["平时喜欢", "喝冰美式"], "平时喜欢 喝冰美式"),
            (LongTermMemoryPlugin.cmd_forget, "selector", "忘掉", ["喜欢", "冰美式"], "喜欢 冰美式"),
        ]
        for method, param_name, cmd_name, tokens, expected in cases:
            sig = inspect.signature(method, eval_str=True)
            param = sig.parameters[param_name]
            self.assertIs(
                param.annotation,
                GreedyStr,
                f"{method.__name__}.{param_name} must be annotated as GreedyStr",
            )
            self.assertIs(
                param.default,
                inspect.Parameter.empty,
                f"{method.__name__}.{param_name} must not define a default value (AstrBot drops GreedyStr)",
            )
            cf = CommandFilter(cmd_name)

            class _MD:
                def __init__(self, handler):
                    self.handler = handler

            cf.init_handler_md(_MD(method))
            self.assertIs(cf.handler_params[param_name], GreedyStr)
            self.assertEqual(cf.validate_and_convert_params([], cf.handler_params)[param_name], "")
            self.assertEqual(
                cf.validate_and_convert_params(tokens, cf.handler_params)[param_name],
                expected,
            )

    async def test_group_chat_in_group_forget_aliases_five_digit_text_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plugin = self._make_plugin(Path(td))

            async def run_cmd(ev, args=""):
                out = []
                async for r in plugin.cmd_group_memory(ev, args):
                    out.append("".join(c.text for c in r.chain if isinstance(c, Plain)))
                return "\n".join(out)

            admin_grp = _make_event(is_group=True, group_id="100000001", sender_id="200000001", is_admin=True)

            # 5-digit text in group chat stays bound to current group (NOT parsed as group 10000)
            r_add_5d = await run_cmd(admin_grp, "记住 10000 块预算买新显卡")
            self.assertIn("群 100000001：已记住", r_add_5d)
            self.assertEqual(len(plugin.store.list_memories("group:10000")), 0)
            self.assertEqual(len(plugin.store.list_memories("group:100000001")), 1)
            self.assertIn("10000 块预算买新显卡", plugin.store.list_memories("group:100000001")[0].content)

            await run_cmd(admin_grp, "记住 周五晚八点一起打团")
            await run_cmd(admin_grp, "记住 周六下午一起打团")
            await run_cmd(admin_grp, "记住 小明最喜欢喝冰美式")

            # Out-of-range and ambiguous delete hints should point to /群记忆 rather than /记忆
            r_oob = await run_cmd(admin_grp, "忘掉 99")
            self.assertIn("/群记忆", r_oob)
            self.assertNotIn("/记忆 查看", r_oob)

            r_amb = await run_cmd(admin_grp, "忘掉 打团")
            self.assertIn("示例：/群记忆 忘掉 编号", r_amb)

            # Delete in-group without group ID using 5-digit keyword
            r_del_5d = await run_cmd(admin_grp, "忘掉 10000 块预算")
            self.assertIn("群 100000001：已忘掉", r_del_5d)
            self.assertIn("10000 块预算买新显卡", r_del_5d)

            # Delete in-group without group ID using `忘记` alias + index
            r_del_alias = await run_cmd(admin_grp, "忘记 1")
            self.assertIn("群 100000001：已忘掉 #1", r_del_alias)

            # Redundant current group ID (both orders) still operates cleanly on current group
            r_del_redundant = await run_cmd(admin_grp, "忘掉 100000001 1")
            self.assertIn("群 100000001：已忘掉 #1", r_del_redundant)

            # Fallback via event.message_str when args is empty
            ev_fallback = _make_event(
                is_group=True,
                group_id="100000001",
                sender_id="200000001",
                text="/群记忆 忘记 冰美式",
                is_admin=True,
            )
            r_del_fallback = await run_cmd(ev_fallback, "")
            self.assertIn("群 100000001：已忘掉", r_del_fallback)
            self.assertEqual(len(plugin.store.list_memories("group:100000001")), 0)

            # Cross-group mutation inside a group chat is safely refused without mutating current group
            await run_cmd(admin_grp, "记住 保留条目不要误删")
            r_cross = await run_cmd(admin_grp, "200000002 忘掉 1")
            self.assertIn("仅操作当前群（100000001）", r_cross)
            self.assertEqual(len(plugin.store.list_memories("group:100000001")), 1)

    async def test_private_chat_leading_group_id_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plugin = self._make_plugin(Path(td))

            async def run_cmd(ev, args=""):
                out = []
                async for r in plugin.cmd_group_memory(ev, args):
                    out.append("".join(c.text for c in r.chain if isinstance(c, Plain)))
                return "\n".join(out)

            admin_priv = _make_event(is_group=False, sender_id="200000001", is_admin=True)

            # Leading group ID + 记住 with 5-digit content must not hijack 10000 as group ID
            r_add = await run_cmd(admin_priv, "100000001 记住 10000 块预算买显示器")
            self.assertIn("群 100000001：已记住", r_add)
            self.assertEqual(len(plugin.store.list_memories("group:10000")), 0)
            self.assertEqual(len(plugin.store.list_memories("group:100000001")), 1)

            r_add2 = await run_cmd(admin_priv, "100000001 记住 周日中午聚餐")
            self.assertIn("群 100000001：已记住", r_add2)

            # Leading group ID + 查看
            r_view = await run_cmd(admin_priv, "100000001 查看")
            self.assertIn("10000 块预算买显示器", r_view)
            self.assertIn("周日中午聚餐", r_view)

            # Leading group ID + 忘掉 by index (reproduces `/群记忆 <群号> 忘掉 11`)
            r_del1 = await run_cmd(admin_priv, "100000001 忘掉 1")
            self.assertIn("群 100000001：已忘掉 #1", r_del1)
            self.assertIn("10000 块预算买显示器", r_del1)

            # Leading group ID + 忘记 by keyword
            r_del2 = await run_cmd(admin_priv, "100000001 忘记 聚餐")
            self.assertIn("群 100000001：已忘掉 #1", r_del2)
            self.assertEqual(len(plugin.store.list_memories("group:100000001")), 0)

            # Private chat missing selector vs missing group ID
            r_no_sel = await run_cmd(admin_priv, "忘掉 100000001")
            self.assertIn("用法：/群记忆 忘掉", r_no_sel)
            r_no_gid = await run_cmd(admin_priv, "忘掉 1")
            self.assertIn("私聊中请指定群号", r_no_gid)

            # Private chat /记住 and /忘掉 multi-word + fallback
            ev_rem = _make_event(
                is_group=False,
                sender_id="200000001",
                text="/记住 喜欢 拿铁和美式",
                is_admin=True,
            )
            rem_out = []
            async for r in plugin.cmd_remember(ev_rem, ""):
                rem_out.append("".join(c.text for c in r.chain if isinstance(c, Plain)))
            self.assertIn("已记住", "\n".join(rem_out))

            ev_fgt = _make_event(
                is_group=False,
                sender_id="200000001",
                text="/忘掉 拿铁和美式",
                is_admin=True,
            )
            fgt_out = []
            async for r in plugin.cmd_forget(ev_fgt, ""):
                fgt_out.append("".join(c.text for c in r.chain if isinstance(c, Plain)))
            self.assertIn("已忘掉", "\n".join(fgt_out))


if __name__ == "__main__":
    unittest.main()
