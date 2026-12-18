from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from friend_whitelist import (
    MAX_PENDING,
    MAX_REMARK_LEN,
    MAX_WHITELIST,
    PENDING_TTL_SECONDS,
    FriendWhitelistService,
    FriendWhitelistStore,
    PendingRequest,
    WhitelistEntry,
    clean_single_line,
    format_error_brief,
    normalize_qq,
    parse_command,
)

PID = "qq-napcat"


class FakeBot:
    def __init__(self, handler=None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._handler = handler

    async def call_action(self, action: str, **params):
        self.calls.append((action, dict(params)))
        if self._handler is None:
            return []
        result = self._handler(action, params)
        if asyncio.iscoroutine(result):
            return await result
        return result


class FakeClock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class ParserTests(unittest.TestCase):
    def test_normalize_qq_ascii_only(self) -> None:
        self.assertEqual(normalize_qq("10001"), "10001")
        self.assertEqual(normalize_qq(123456789012), "123456789012")
        for bad in ("", "012345", "1234", "1234567890123", "12345a", "1２３４５", True, None, "10001 2"):
            self.assertIsNone(normalize_qq(bad), repr(bad))

    def test_parse_command_variants(self) -> None:
        self.assertEqual(parse_command("").action, "help")
        self.assertEqual(parse_command("list").action, "list")
        self.assertEqual(parse_command("待处理").action, "pending")
        self.assertEqual(parse_command("sync").action, "scan")
        self.assertEqual(parse_command("清空").action, "clear")
        p1 = parse_command("10000001 小明 同学")
        self.assertEqual((p1.action, p1.qq, p1.remark), ("add", "10000001", "小明 同学"))
        p2 = parse_command("添加 10000002  a\nb\tc ")
        self.assertEqual((p2.action, p2.qq, p2.remark), ("add", "10000002", "a b c"))
        for bad in ("1234", "012345", "1２３４５", "add", "del", "del 10000001 x", "list x", "unknown"):
            self.assertEqual(parse_command(bad).action, "error", bad)
        self.assertEqual(parse_command("10000001 " + "x" * (MAX_REMARK_LEN + 1)).action, "error")

    def test_format_error_brief_sanitizes_structured(self) -> None:
        samples = [
            "Authorization: Bearer DEMO_BEARER_TOK",
            '{"token":"DEMO_JSON","ok":false}',
            "{'comment': 'DEMO_PRIVATE', 'flag': '123'}",
            "token = 'DEMO_SPACED' https://a.example/x?buvid=1",
        ]
        for s in samples:
            out = format_error_brief(RuntimeError(s))
            for secret in ("DEMO_BEARER_TOK", "DEMO_JSON", "DEMO_PRIVATE", "DEMO_SPACED", "buvid=1", "'123'"):
                self.assertNotIn(secret, out)

    def test_clean_single_line(self) -> None:
        self.assertEqual(clean_single_line("a\r\nb\x00c", 20), "a b c")
        self.assertEqual(clean_single_line("abcdef", 5), "abcd…")


class StoreTests(unittest.TestCase):
    def test_save_reload_permissions_and_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sub" / "friend_whitelist.json"
            store = FriendWhitelistStore(path)
            store.state.whitelist[(PID, "10000001")] = WhitelistEntry(
                qq="10000001", remark="好友A", added_by_id="20000001",
                added_by_umo=f"{PID}:FriendMessage:20000001", created_at=100.0,
                expires_at=200.0, platform_id=PID, awaiting_confirm=True,
            )
            store.state.pending[(PID, "10000002")] = PendingRequest(
                qq="10000002", flag="1700000000", comment="hi", received_at=100.0, platform_id=PID,
            )
            store.save()
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

            reloaded = FriendWhitelistStore(path)
            self.assertTrue(reloaded.state.whitelist[(PID, "10000001")].awaiting_confirm)
            self.assertTrue(reloaded.prune(200.0))
            self.assertNotIn((PID, "10000001"), reloaded.state.whitelist)
            self.assertTrue(reloaded.prune(100.0 + PENDING_TTL_SECONDS))
            self.assertNotIn((PID, "10000002"), reloaded.state.pending)

    def test_corrupt_utf8_overflow_and_overcap_load(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "bad_utf8.json"
            p1.write_bytes(b"\xff\xfeinvalid")
            s1 = FriendWhitelistStore(p1)
            self.assertEqual(s1.state.whitelist, {})
            self.assertTrue(any(f.name.startswith("bad_utf8.json.corrupt.") for f in Path(td).iterdir()))

            p2 = Path(td) / "overflow.json"
            payload = {
                "whitelist": [
                    {"qq": "10000001", "created_at": 10**400, "expires_at": 10**400},
                    {"qq": "10000002", "created_at": True, "expires_at": 999},
                ] + [
                    {"qq": str(10010000 + i), "created_at": 1, "expires_at": 100 + i}
                    for i in range(MAX_WHITELIST + 5)
                ]
            }
            p2.write_text(json.dumps(payload), encoding="utf-8")
            s2 = FriendWhitelistStore(p2)
            self.assertEqual(len(s2.state.whitelist), MAX_WHITELIST)

    def test_pending_cap_evicts_oldest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = FriendWhitelistStore(Path(td) / "state.json")
            for i in range(MAX_PENDING + 5):
                qq = str(10000000 + i)
                store.state.pending[(PID, qq)] = PendingRequest(
                    qq=qq, flag=str(i), comment="", received_at=1000.0 + i, platform_id=PID
                )
            store.prune(2000.0)
            self.assertEqual(len(store.state.pending), MAX_PENDING)


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "friend_whitelist.json"
        self.clock = FakeClock()
        self.store = FriendWhitelistStore(self.path)
        self.svc = FriendWhitelistService(
            self.store,
            clock=self.clock,
            confirm_retry_delays=(0.0,),
            remark_retry_delays=(0.0, 0.0),
        )
        self.notifications: list[tuple[str | None, str, str]] = []

    def tearDown(self) -> None:
        self._td.cleanup()

    async def _notify(self, umo: str | None, platform_id: str, msg: str) -> None:
        self.notifications.append((umo, platform_id, msg))

    async def test_webchat_add_blocked_in_get_login_info_revoked_by_clear(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        self.store.state.whitelist[(PID, "10000001")] = WhitelistEntry(
            "10000001", "", "20000001", "", self.clock.now, self.clock.now + 3600, platform_id=PID
        )

        async def handler(action, _p):
            if action == "get_login_info":
                entered.set()
                await release.wait()
                return {"user_id": 30000001}
            return []

        bot = FakeBot(handler)
        add_task = asyncio.create_task(
            self.svc.handle_command(
                "10000001", bot=bot, admin_id="astrbot", admin_umo="", platform_id=PID, self_id="", is_qq_sender=False
            )
        )
        await entered.wait()
        clear_msg = await self.svc.handle_command(
            "clear", bot=bot, admin_id="20000001", admin_umo="", platform_id=PID
        )
        self.assertIn("正在执行", clear_msg)
        await self.svc.handle_friend_request(
            bot=bot, qq_raw="10000001", flag_raw="f_new", comment_raw="hi", platform_id=PID, notify=self._notify
        )
        release.set()
        add_msg = await add_task
        self.assertIn("已取消", add_msg)
        self.assertNotIn((PID, "10000001"), self.store.state.whitelist)
        self.assertFalse(any(a == "set_friend_add_request" for a, _ in bot.calls))

    async def test_multi_adapter_isolation_and_ambiguity_blocks_clear(self) -> None:
        self.store.state.whitelist[("botA", "10000001")] = WhitelistEntry(
            "10000001", "", "20000001", "", self.clock.now, self.clock.now + 3600, platform_id="botA"
        )
        warn_msg = await self.svc.handle_command(
            "clear", bot=None, admin_id="astrbot", admin_umo="", bot_warning="检测到多个在线 QQ 适配器"
        )
        self.assertIn("多个", warn_msg)
        self.assertIn(("botA", "10000001"), self.store.state.whitelist)

        entered = asyncio.Event()
        release = asyncio.Event()

        async def handler_a(action, params):
            if action == "set_friend_add_request":
                self.assertEqual(params["flag"], "flagA")
                entered.set()
                await release.wait()
                raise RuntimeError("No such request")
            return []

        bot_a = FakeBot(handler_a)
        bot_b = FakeBot()
        t_a = asyncio.create_task(
            self.svc.handle_friend_request(
                bot=bot_a, qq_raw="10000001", flag_raw="flagA", comment_raw="", platform_id="botA", notify=self._notify
            )
        )
        await entered.wait()
        await self.svc.handle_friend_request(
            bot=bot_b, qq_raw="10000001", flag_raw="flagB", comment_raw="", platform_id="botB", notify=self._notify
        )
        release.set()
        await t_a
        self.assertEqual(sum(1 for a, _ in bot_a.calls if a == "set_friend_add_request"), 1)
        self.assertEqual(self.store.state.pending[("botB", "10000001")].flag, "flagB")

    async def test_flag_collision_persists_across_restart(self) -> None:
        self.store.state.whitelist[(PID, "10000002")] = WhitelistEntry(
            "10000002", "", "20000001", f"{PID}:FriendMessage:20000001", self.clock.now, self.clock.now + 3600, platform_id=PID
        )
        self.store.save()
        bot = FakeBot()
        await self.svc.handle_friend_request(
            bot=bot, qq_raw="10000001", flag_raw="SAME_TS", comment_raw="", platform_id=PID, notify=self._notify
        )
        await self.svc.handle_friend_request(
            bot=bot, qq_raw="10000002", flag_raw="SAME_TS", comment_raw="", platform_id=PID, notify=self._notify
        )
        self.assertEqual(bot.calls, [])
        # A sends a newer flag, overwriting A's pending entry
        await self.svc.handle_friend_request(
            bot=bot, qq_raw="10000001", flag_raw="NEW_TS", comment_raw="", platform_id=PID, notify=self._notify
        )
        # Simulate restart
        reloaded = FriendWhitelistStore(self.path)
        svc2 = FriendWhitelistService(reloaded, clock=self.clock, confirm_retry_delays=(0.0,))
        scan_out = await svc2.handle_command("scan", bot=bot, admin_id="20000001", admin_umo="", platform_id=PID)
        self.assertIn("冲突", scan_out)
        self.assertFalse(any(a == "set_friend_add_request" for a, _ in bot.calls))

    async def test_dirty_flag_retries_save_on_repeated_clear(self) -> None:
        self.store.state.whitelist[(PID, "10000001")] = WhitelistEntry(
            "10000001", "", "20000001", "", self.clock.now, self.clock.now + 3600, platform_id=PID
        )
        self.store.save()
        with patch.object(self.store, "save", side_effect=OSError("disk full")):
            r1 = await self.svc.handle_command("clear", bot=None, admin_id="20000001", admin_umo="", platform_id=PID)
            self.assertIn("警告", r1)
        # Disk recovers; repeated clear flushes empty state to disk
        r2 = await self.svc.handle_command("clear", bot=None, admin_id="20000001", admin_umo="", platform_id=PID)
        self.assertIn("补写完成", r2)
        self.assertEqual(FriendWhitelistStore(self.path).state.whitelist, {})

    async def test_submitted_preserves_newer_flag_and_scan_applies_remark_later(self) -> None:
        self.store.state.whitelist[(PID, "10000001")] = WhitelistEntry(
            "10000001", "延迟备注", "20000001", "", self.clock.now, self.clock.now + 3600, platform_id=PID
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        friends: set[str] = set()
        remarks: list[str] = []

        async def handler(action, params):
            if action == "set_friend_add_request":
                entered.set()
                await release.wait()
                return None
            if action == "get_friend_list":
                return [{"user_id": int(q)} for q in friends]
            if action == "set_friend_remark":
                remarks.append(params["remark"])
                return None
            return []

        bot = FakeBot(handler)
        t1 = asyncio.create_task(
            self.svc.handle_friend_request(
                bot=bot, qq_raw="10000001", flag_raw="f_old", comment_raw="", platform_id=PID, notify=self._notify
            )
        )
        await entered.wait()
        await self.svc.handle_friend_request(
            bot=bot, qq_raw="10000001", flag_raw="f_new", comment_raw="", platform_id=PID, notify=self._notify
        )
        release.set()
        await t1
        # Newer flag must NOT be deleted when f_old ends in submitted
        self.assertEqual(self.store.state.pending[(PID, "10000001")].flag, "f_new")
        self.assertTrue(self.store.state.whitelist[(PID, "10000001")].awaiting_confirm)

        # Later friend relationship syncs -> scan confirms & applies remark
        friends.add("10000001")
        scan_out = await self.svc.handle_command("scan", bot=bot, admin_id="20000001", admin_umo="", platform_id=PID)
        self.assertIn("延迟确认", scan_out)
        self.assertEqual(remarks, ["延迟备注"])

    async def test_doubt_dedup_on_consecutive_scans(self) -> None:
        now = self.clock.now
        self.store.state.whitelist[(PID, "10000001")] = WhitelistEntry(
            "10000001", "", "20000001", "", now, now + 3600, platform_id=PID
        )
        self.store.state.pending[(PID, "10000001")] = PendingRequest(
            "10000001", "normal_keep", "", now, platform_id=PID
        )
        submits = 0

        def handler(action, _p):
            nonlocal submits
            if action == "set_friend_add_request":
                # Simulate normal_keep missing -> only doubt exists; then re-insert pending below
                raise RuntimeError("No such request")
            if action == "get_doubt_friends_add_request":
                return [{"flag": "d1", "uin": 10000001, "time": now}]
            if action == "set_doubt_friends_add_request":
                submits += 1
                return None
            return []

        bot = FakeBot(handler)
        await self.svc.handle_command("scan", bot=bot, admin_id="20000001", admin_umo="", platform_id=PID)
        await self.svc.handle_command("scan", bot=bot, admin_id="20000001", admin_umo="", platform_id=PID)
        self.assertEqual(submits, 1)

    async def test_global_stranger_notify_rate_limit(self) -> None:
        svc = FriendWhitelistService(self.store, clock=self.clock, global_notify_limit=2, global_notify_window=600)
        bot = FakeBot()
        for i in range(4):
            await svc.handle_friend_request(
                bot=bot, qq_raw=str(10000000 + i), flag_raw=f"f{i}", comment_raw="", platform_id=PID, notify=self._notify
            )
        self.assertEqual(len(self.notifications), 2)
        self.assertIn("频率上限", self.notifications[1][2])
        self.clock.now += 601
        await svc.handle_friend_request(
            bot=bot, qq_raw="10000099", flag_raw="f99", comment_raw="", platform_id=PID, notify=self._notify
        )
        self.assertIn("2 条陌生人申请已静默缓存", self.notifications[2][2])

    async def test_doubt_submit_keeps_normal_pending_and_add_fail_throttles_replay(self) -> None:
        now = self.clock.now
        self.store.state.whitelist[(PID, "10000001")] = WhitelistEntry(
            "10000001", "", "20000001", "", now, now + 3600, platform_id=PID
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def handler(action, _p):
            if action == "get_doubt_friends_add_request":
                return [{"flag": "d1", "uin": 10000001, "time": now}]
            if action == "set_doubt_friends_add_request":
                entered.set()
                await release.wait()
                return None
            return []

        bot = FakeBot(handler)
        t_scan = asyncio.create_task(
            self.svc.handle_command("scan", bot=bot, admin_id="20000001", admin_umo="", platform_id=PID)
        )
        await entered.wait()
        await self.svc.handle_friend_request(
            bot=bot, qq_raw="10000001", flag_raw="normal_mid_doubt", comment_raw="", platform_id=PID, notify=self._notify
        )
        release.set()
        await t_scan
        self.assertEqual(self.store.state.pending[(PID, "10000001")].flag, "normal_mid_doubt")

        # add fails on normal pending -> immediate replay of same flag is throttled
        self.store.state.pending[(PID, "10000002")] = PendingRequest(
            "10000002", "f_fail", "", now, platform_id=PID
        )
        fail_calls = 0

        def fail_handler(action, _p):
            nonlocal fail_calls
            if action == "set_friend_add_request":
                fail_calls += 1
                raise TimeoutError()
            return []

        fbot = FakeBot(fail_handler)
        await self.svc.handle_command("10000002", bot=fbot, admin_id="20000001", admin_umo="", platform_id=PID, self_id="30000001")
        await self.svc.handle_friend_request(
            bot=fbot, qq_raw="10000002", flag_raw="f_fail", comment_raw="", platform_id=PID, notify=self._notify
        )
        self.assertEqual(fail_calls, 1)

    async def test_save_failure_rolls_back_add_and_scan_skips_expired(self) -> None:
        with patch.object(self.store, "save", side_effect=OSError("disk full")):
            r = await self.svc.handle_command("10000001", bot=None, admin_id="20000001", admin_umo="", platform_id=PID)
            self.assertIn("写入状态文件失败", r)
            self.assertNotIn((PID, "10000001"), self.store.state.whitelist)

        self.store.state.whitelist[(PID, "10000001")] = WhitelistEntry(
            "10000001", "", "20000001", "", self.clock.now, self.clock.now + 1, platform_id=PID
        )
        self.store.state.whitelist[(PID, "10000002")] = WhitelistEntry(
            "10000002", "", "20000001", "", self.clock.now, self.clock.now + 3600, platform_id=PID
        )

        def handler(action, _p):
            if action == "get_friend_list":
                self.clock.now += 5
                return []
            if action == "get_doubt_friends_add_request":
                raise TimeoutError()
            return None

        s = await self.svc.handle_command("scan", bot=FakeBot(handler), admin_id="20000001", admin_umo="", platform_id=PID)
        self.assertIn("未能确认 1", s)


if __name__ == "__main__":
    unittest.main()
