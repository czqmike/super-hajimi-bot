from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from astrbot_plugin_long_term_memory.store import (
    ASTRBOT_SUMMARY_PREFIX,
    MEMORY_PROMPT_MARKER,
    MEMORY_RULES_MARKER,
    MemoryConfig,
    MemoryStore,
    build_auto_distill_prompt,
    build_extraction_prompt,
    extract_command_arg,
    extract_compression_summary,
    extract_dialogue_excerpt,
    format_memory_list,
    is_compaction_summary_message,
    is_content_block_error,
    is_private_chat,
    message_fingerprint,
    parse_distill_operations,
    parse_extracted_memories,
    pop_failed_turn_user_messages,
    render_memory_block,
    resolve_user_key,
)


class LongTermMemoryStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store_path = Path(self._tmp.name) / "memories.json"
        self.store = MemoryStore(self.store_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_privacy_detection_blocks_groups(self) -> None:
        self.assertTrue(
            is_private_chat("", umo="qq-napcat:FriendMessage:200000001", message_type="FriendMessage")
        )
        self.assertTrue(is_private_chat(None, umo="webchat:FriendMessage:astrbot"))
        self.assertFalse(
            is_private_chat("100000002", umo="qq-napcat:GroupMessage:100000002")
        )
        self.assertFalse(is_private_chat("", umo="qq-napcat:GroupMessage:100000002"))
        self.assertFalse(is_private_chat("", umo="custom:123", message_type="GroupMessage"))

    def test_per_user_isolation_and_atomic_persistence(self) -> None:
        u1 = resolve_user_key("qq-napcat", "200000001")
        u2 = resolve_user_key("qq-napcat", "999999")
        status, item, _ = self.store.upsert_memory(
            u1, "喜欢简洁的 /help 菜单", category="偏好", source="manual", now_str="2026-12-14 22:30"
        )
        self.assertEqual(status, "added")
        self.assertIsNotNone(item)

        fresh = MemoryStore(self.store_path)
        self.assertEqual(len(fresh.list_memories(u1)), 1)
        self.assertEqual(fresh.list_memories(u1)[0].content, "喜欢简洁的 /help 菜单")
        self.assertEqual(fresh.list_memories(u2), [])

    def test_dedup_replace_and_cap_eviction(self) -> None:
        u = "qq-napcat:200000001"
        st1, it1, _ = self.store.upsert_memory(u, "平时喜欢喝拿铁", category="偏好", source="auto")
        self.assertEqual(st1, "added")
        assert it1 is not None

        st_dup, _, _ = self.store.upsert_memory(u, "  平时喜欢喝拿铁  ", category="偏好", source="auto")
        self.assertEqual(st_dup, "duplicate")
        self.assertEqual(len(self.store.list_memories(u)), 1)

        st_rep, it_rep, _ = self.store.upsert_memory(
            u, "最近改成喝冰美式了", category="偏好", source="auto", replace_id=it1.id
        )
        self.assertEqual(st_rep, "replaced")
        assert it_rep is not None
        self.assertEqual(it_rep.id, it1.id)
        self.assertEqual(self.store.list_memories(u)[0].content, "最近改成喝冰美式了")

        self.store.upsert_memory(u, "手动核心记忆", source="manual", max_items=2)
        st_ev, _, _ = self.store.upsert_memory(u, "新自动记忆", source="auto", max_items=2)
        self.assertEqual(st_ev, "evicted_and_added")
        contents = [x.content for x in self.store.list_memories(u)]
        self.assertIn("手动核心记忆", contents)
        self.assertIn("新自动记忆", contents)
        self.assertNotIn("最近改成喝冰美式了", contents)

        self.store.clear_user_memories(u)
        self.store.upsert_memory(u, "手动记忆一", source="manual", max_items=2)
        self.store.upsert_memory(u, "手动记忆二", source="manual", max_items=2)
        st_full, _, _ = self.store.upsert_memory(u, "第三条", source="manual", max_items=2)
        self.assertEqual(st_full, "full")

    def test_secret_rejection(self) -> None:
        u = "qq-napcat:200000001"
        st, it, _ = self.store.upsert_memory(u, "我的 key 是 sk-1234567890abcdef12345")
        self.assertEqual(st, "invalid")
        self.assertIsNone(it)
        self.assertEqual(self.store.list_memories(u), [])

    def test_delete_by_index_id_and_keyword(self) -> None:
        u = "qq-napcat:200000001"
        _, it1, _ = self.store.upsert_memory(u, "喜欢喝拿铁咖啡", category="偏好")
        _, it2, _ = self.store.upsert_memory(u, "喜欢喝美式咖啡", category="偏好")
        _, it3, _ = self.store.upsert_memory(u, "工作日通常八点起床", category="习惯")
        assert it1 and it2 and it3

        st, matches, msg = self.store.delete_memory(u, "咖啡")
        self.assertEqual(st, "ambiguous")
        self.assertEqual(len(matches), 2)
        self.assertIn("1.", msg)
        self.assertEqual(len(self.store.list_memories(u)), 3)

        st, _, _ = self.store.delete_memory(u, "八点起床")
        self.assertEqual(st, "deleted")
        self.assertEqual(len(self.store.list_memories(u)), 2)

        st, _, _ = self.store.delete_memory(u, it1.id)
        self.assertEqual(st, "deleted")
        self.assertEqual(len(self.store.list_memories(u)), 1)

        st, _, _ = self.store.delete_memory(u, "1")
        self.assertEqual(st, "deleted")
        self.assertEqual(self.store.list_memories(u), [])

    def test_render_memory_block_and_budget(self) -> None:
        empty_block = render_memory_block([], include_tool_rules=True)
        self.assertNotIn(MEMORY_PROMPT_MARKER, empty_block)
        self.assertIn(MEMORY_RULES_MARKER, empty_block)
        self.assertIn("后台沉淀", empty_block)

        self.assertEqual(render_memory_block([], include_tool_rules=False), "")

        u = "qq-napcat:200000001"
        for i in range(15):
            self.store.upsert_memory(
                u,
                f"这是一条测试用的长期记忆内容编号 {i:02d}，用于验证预算裁剪逻辑",
                source="manual" if i == 0 else "auto",
            )
        items = self.store.list_memories(u)
        block = render_memory_block(items, max_chars=360, include_tool_rules=False)
        self.assertIn(MEMORY_PROMPT_MARKER, block)
        self.assertIn("编号 00", block)
        self.assertLessEqual(len(block), 420)

    def test_compression_summary_detection_and_meta_tracking(self) -> None:
        u = "qq-napcat:200000001"
        msgs = [
            {"role": "system", "content": "sys"},
            {
                "role": "user",
                "content": f"{ASTRBOT_SUMMARY_PREFIX} 用户最近在做音频混音，偏好清亮少年音，工作日一般十一点半睡。",
            },
            {"role": "assistant", "content": "Acknowledged."},
            {"role": "user", "content": "今天有点累"},
        ]
        found = extract_compression_summary(msgs)
        self.assertIsNotNone(found)
        assert found is not None
        summary_text, summary_hash = found
        self.assertIn("音频混音", summary_text)
        self.assertEqual(len(summary_hash), 16)
        self.assertFalse(self.store.has_processed_summary(u, summary_hash))

        self.assertEqual(self.store.bump_turn_counter(u), 1)
        self.assertEqual(self.store.bump_turn_counter(u), 2)
        self.store.mark_summary_processed(u, summary_hash)
        self.assertTrue(self.store.has_processed_summary(u, summary_hash))
        # Marking summary resets turn counter
        self.assertEqual(self.store.bump_turn_counter(u), 1)

    def test_auto_distill_operations_add_update_delete(self) -> None:
        u = "qq-napcat:200000001"
        _, old_item, _ = self.store.upsert_memory(u, "平时爱喝拿铁", category="偏好", source="auto")
        _, stale_item, _ = self.store.upsert_memory(u, "下周准备去出差", category="近期状态", source="auto")
        assert old_item and stale_item

        raw_llm = json.dumps(
            [
                {"action": "add", "category": "习惯", "content": "通常晚上十一点半睡觉"},
                {"action": "update", "replace_id": old_item.id, "category": "偏好", "content": "最近改喝冰美式不加糖"},
                {"action": "delete", "id": stale_item.id},
                {"action": "add", "category": "一般", "content": "密码是 sk-1234567890abcdefghij"},
            ],
            ensure_ascii=False,
        )
        ops = parse_distill_operations(f"```json\n{raw_llm}\n```")
        self.assertEqual(len(ops), 3)  # secret filtered out

        stats = self.store.apply_distill_operations(
            u, ops, max_items=50, now_str="2026-12-14 22:45", summary_hash="abcd1234ef567890"
        )
        self.assertEqual(stats, {"added": 1, "updated": 1, "deleted": 1, "skipped": 0})
        self.assertTrue(self.store.has_processed_summary(u, "abcd1234ef567890"))

        items = self.store.list_memories(u)
        self.assertEqual(len(items), 2)
        by_id = {it.id: it for it in items}
        self.assertEqual(by_id[old_item.id].content, "最近改喝冰美式不加糖")
        self.assertNotIn(stale_item.id, by_id)
        self.assertTrue(any("十一点半" in it.content for it in items))

        prompt = build_auto_distill_prompt("摘要内容", items, reason="compression")
        self.assertIn("刚刚自动压缩的历史对话摘要", prompt)
        self.assertIn(old_item.id, prompt)

    def test_command_arg_and_extraction_helpers(self) -> None:
        self.assertEqual(
            extract_command_arg("/记住 我喜欢 喝冰美式 不加糖", ("记住", "remember")),
            "我喜欢 喝冰美式 不加糖",
        )
        self.assertEqual(
            extract_command_arg("/remember: prefers concise replies", ("记住", "remember")),
            "prefers concise replies",
        )
        self.assertEqual(extract_command_arg("/记住", ("记住", "remember")), "")

        raw_llm = '```json\n[{"category": "喜好", "content": "喜欢清淡口味"}, {"category": "作息", "content": "通常晚上十一点半睡"}]\n```'
        parsed = parse_extracted_memories(raw_llm)
        self.assertEqual(parsed, [("偏好", "喜欢清淡口味"), ("习惯", "通常晚上十一点半睡")])

        history = json.dumps(
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "[系统：2026-12-14 08:10 自动向铲屎官发送每日早安问好]"},
                {"role": "user", "content": [{"type": "text", "text": "我平时住在上海"}, {"type": "image_url", "image_url": {"url": "data:..."}}]},
                {"role": "assistant", "content": "记下啦"},
            ],
            ensure_ascii=False,
        )
        excerpt = extract_dialogue_excerpt(history, max_chars=1000)
        self.assertIn("用户：我平时住在上海 [图片]", excerpt)
        self.assertNotIn("每日早安问好", excerpt)
        prompt = build_extraction_prompt(excerpt, [])
        self.assertIn("我平时住在上海", prompt)
        self.assertIn("暂无", prompt)

    def test_config_and_corrupt_json_recovery(self) -> None:
        cfg = MemoryConfig.from_mapping(
            {
                "max_memories_per_user": 999,
                "timezone": "Invalid/Zone",
                "auto_extract_every_turns": 999,
                "bg_extract_delay_seconds": -3,
            }
        )
        self.assertEqual(cfg.max_memories_per_user, 200)
        self.assertEqual(cfg.timezone, "Asia/Shanghai")
        self.assertEqual(cfg.auto_extract_every_turns, 50)
        self.assertEqual(cfg.bg_extract_delay_seconds, 0.0)

        self.store_path.write_text("{broken json", encoding="utf-8")
        self.assertEqual(self.store.list_memories("qq-napcat:1"), [])
        self.assertTrue(self.store_path.with_suffix(".json.corrupt").exists())
        self.assertIn("自动在后台沉淀", format_memory_list([]))

        cfg_rb = MemoryConfig.from_mapping(
            {
                "rollback_failed_user_context": False,
                "rollback_failed_mode": "invalid_mode",
            }
        )
        self.assertFalse(cfg_rb.rollback_failed_user_context)
        self.assertEqual(cfg_rb.rollback_failed_mode, "all_unanswered_errors")
        cfg_block = MemoryConfig.from_mapping({"rollback_failed_mode": "block_only"})
        self.assertEqual(cfg_block.rollback_failed_mode, "block_only")

    def test_content_block_error_detection(self) -> None:
        self.assertTrue(
            is_content_block_error(
                "All chat models failed: Exception: Gemini request failed: candidates is empty."
            )
        )
        self.assertTrue(is_content_block_error("PROHIBITED_CONTENT blocked"))
        self.assertTrue(is_content_block_error("OpenAI 400 content_filter violation"))
        self.assertTrue(is_content_block_error("输入包含敏感内容，审核未通过"))
        self.assertTrue(is_content_block_error("400 INVALID_ARGUMENT: Unable to process input image"))
        self.assertFalse(is_content_block_error("ReadTimeout: timed out after 60s"))
        self.assertFalse(is_content_block_error("502 Bad Gateway"))
        self.assertFalse(is_content_block_error(""))

    def test_pop_failed_turn_user_messages_edge_cases(self) -> None:
        # 1. Normal conversation with blocked trailing user message (matched by id/fingerprint)
        blocked = {
            "role": "user",
            "content": [
                {"type": "text", "text": "看下这个记录 评价下"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            ],
        }
        fp = message_fingerprint(blocked)
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "喵~"},
            # Deep copy simulates compaction copying the message object
            json.loads(json.dumps(blocked)),
        ]
        removed = pop_failed_turn_user_messages(msgs, turn_user_id=id(blocked), turn_user_fingerprint=fp)
        self.assertEqual(removed, 1)
        self.assertEqual(len(msgs), 3)
        self.assertEqual(msgs[-1]["role"], "assistant")

        # 2. Brand-new conversation whose first user message fails -> leaves only system
        first_msg = {"role": "user", "content": "非法图片"}
        new_conv = [{"role": "system", "content": "sys"}, first_msg]
        self.assertEqual(
            pop_failed_turn_user_messages(new_conv, turn_user_id=id(first_msg)),
            1,
        )
        self.assertEqual(len(new_conv), 1)
        self.assertEqual(new_conv[0]["role"], "system")

        # 3. Never pop compaction summary or completed assistant/tool tails
        summary_msg = {
            "role": "user",
            "content": f"{ASTRBOT_SUMMARY_PREFIX} 用户平时喜欢写歌。",
        }
        self.assertTrue(is_compaction_summary_message(summary_msg))
        summary_only = [{"role": "system", "content": "sys"}, summary_msg]
        self.assertEqual(pop_failed_turn_user_messages(summary_only), 0)
        self.assertEqual(len(summary_only), 2)

        completed = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
        self.assertEqual(pop_failed_turn_user_messages(completed), 0)
        self.assertEqual(len(completed), 2)

        # 4. Compaction-then-block preserves summary & recent turns, pops blocked + continuation
        cont_msg = {"role": "user", "content": "补充一句", "_turn_continuation": True}
        compacted_then_blocked = [
            {"role": "system", "content": "sys"},
            summary_msg,
            {"role": "assistant", "content": "Acknowledged the summary of our previous conversation history."},
            {"role": "user", "content": "今天有点累"},
            {"role": "assistant", "content": "早点休息喵"},
            blocked,
            cont_msg,
        ]
        removed2 = pop_failed_turn_user_messages(
            compacted_then_blocked, turn_user_id=id(blocked), turn_user_fingerprint=fp
        )
        self.assertEqual(removed2, 2)
        self.assertEqual(len(compacted_then_blocked), 5)
        self.assertEqual(compacted_then_blocked[-1]["content"], "早点休息喵")
        self.assertTrue(is_compaction_summary_message(compacted_then_blocked[1]))

        # 5. Fingerprint mismatch protects unrelated earlier orphaned user message
        older_user = {"role": "user", "content": "旧消息"}
        mismatched = [{"role": "system", "content": "sys"}, older_user]
        self.assertEqual(
            pop_failed_turn_user_messages(mismatched, turn_user_id=999999999, turn_user_fingerprint="0000000000000000"),
            0,
        )
        self.assertEqual(len(mismatched), 2)

    def test_excerpt_strips_quoted_logs_system_tags_and_trailing_unanswered_user(self) -> None:
        history = [
            {"role": "system", "content": "sys"},
            {
                "role": "user",
                "content": f"{ASTRBOT_SUMMARY_PREFIX} 用户最近在练琴和减脂。",
            },
            {
                "role": "assistant",
                "content": "Acknowledged the summary of our previous conversation history.",
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "我平时住在上海"},
                    {"type": "text", "text": "<Quoted Message>\n(陌生人): 乱七八糟的转发群聊内容"},
                    {"type": "text", "text": "<system_reminder>Current datetime: 2026-12-14 22:51</system_reminder>"},
                    {"type": "text", "text": "[Image 1 in quoted message: original path /AstrBot/data/temp/a.png]"},
                    {"type": "text", "text": "<system_notice>Images labeled as animation montages</system_notice>"},
                ],
            },
            {"role": "assistant", "content": "记下啦，上海挺好的"},
            # Trailing unanswered blocked user message must be excluded!
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "看下这个记录 评价下"},
                    {"type": "text", "text": "<Quoted Message>\n(甲): 违规内容"},
                ],
            },
        ]
        excerpt = extract_dialogue_excerpt(history, max_chars=2000)
        self.assertIn("[历史对话摘要]：用户最近在练琴和减脂。", excerpt)
        self.assertIn("用户：我平时住在上海", excerpt)
        self.assertIn("助手：记下啦，上海挺好的", excerpt)
        self.assertNotIn("Acknowledged", excerpt)
        self.assertNotIn("乱七八糟的转发群聊内容", excerpt)
        self.assertNotIn("system_reminder", excerpt)
        self.assertNotIn("original path", excerpt)
        self.assertNotIn("animation montages", excerpt)
        self.assertNotIn("看下这个记录", excerpt)
        self.assertNotIn("违规内容", excerpt)

    def test_private_distill_provider_id_config_and_routing(self):
        import asyncio
        from types import SimpleNamespace

        cfg = MemoryConfig.from_mapping(
            {
                "private_distill_provider_id": "google_gemini/gemini-flash-latest",
                "group_distill_provider_id": "google_gemini/gemini-flash-latest",
                "auto_extract_every_turns": 10,
                "group_icl_max_messages": 24,
            }
        )
        self.assertEqual(cfg.private_distill_provider_id, "google_gemini/gemini-flash-latest")
        self.assertEqual(cfg.group_distill_provider_id, "google_gemini/gemini-flash-latest")
        self.assertEqual(cfg.auto_extract_every_turns, 10)
        self.assertEqual(cfg.group_icl_max_messages, 24)

        try:
            import astrbot  # noqa: F401
        except ImportError:
            return

        from astrbot_plugin_long_term_memory.main import LongTermMemoryPlugin

        async def _curr_pid(umo=None):
            return "google_gemini/gemini-helium"

        ctx = SimpleNamespace(
            get_provider_by_id=lambda pid: object() if pid == "google_gemini/gemini-flash-latest" else None,
            get_current_chat_provider_id=_curr_pid,
        )
        plugin = LongTermMemoryPlugin(
            ctx,
            {
                "private_distill_provider_id": "google_gemini/gemini-flash-latest",
                "group_distill_provider_id": "google_gemini/gemini-flash-latest",
            },
        )
        resolved = asyncio.run(plugin._resolve_private_distill_provider_id("qq-napcat:FriendMessage:10001"))
        self.assertEqual(resolved, "google_gemini/gemini-flash-latest")


if __name__ == "__main__":
    unittest.main()
